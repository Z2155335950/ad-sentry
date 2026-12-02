"""批量上传：一次提交多文件，逐项追踪 Job，汇总风险并导出批量 CSV。

设计要点：

- ``Batch`` / ``BatchItem`` 是独立新表，不动既有表结构（SQLite ``create_all``
  不会 ALTER 旧表）；文件级失败（类型/大小）也保留一行并写 ``error``。
- 批量页轮询 ``GET /api/batch/{id}``：一次查询 jobs / findings / elements 三张表，
  按素材分组，再拼出逐项状态，避免 50 项 × N 次小查询。
- 批量 CSV 与单素材导出同列（文件名/等级/可疑元素/来源链接/相似度/判定依据/
  元信息线索/bbox/元素ID）；有元素用逐元素风险，没有元素用 Finding 摘要，
  失败项给一行「失败」。CSV 不触发重新拆分，只导出已有结果。
"""

from __future__ import annotations

import csv
import io
from pathlib import Path

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, Response
from fastapi.templating import Jinja2Templates
from sqlmodel import Session, select

from app.api.review import DISCLAIMER
from app.config import settings
from app.db import get_session
from app.models import (
    CATEGORY_LABELS,
    LEVEL_ORDER,
    Asset,
    Batch,
    BatchItem,
    Element,
    Evidence,
    Finding,
    Job,
    JobStatus,
)
from app.pipeline import asset_review, asset_risk, extract
from app.pipeline import elements as elements_pipeline
from app.pipeline.ingest import UnsupportedMedia, store_asset

BASE_DIR = Path(__file__).resolve().parents[2]
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

router = APIRouter()

LEVELS = ("P0", "P1", "P2", "P3")
FINDING_LEVEL_LABELS = {"P0": "高", "P1": "高", "P2": "中", "P3": "低"}


def _batch_or_404(session: Session, batch_id: int) -> Batch:
    batch = session.get(Batch, batch_id)
    if batch is None:
        raise HTTPException(status_code=404, detail="批次不存在")
    return batch


def _items(session: Session, batch_id: int) -> list[BatchItem]:
    return list(
        session.exec(
            select(BatchItem)
            .where(BatchItem.batch_id == batch_id)
            .order_by(BatchItem.position)
        ).all()
    )


def _findings_by_asset(session: Session, asset_ids: list[int]) -> dict[int, list[Finding]]:
    if not asset_ids:
        return {}
    rows = session.exec(select(Finding).where(Finding.asset_id.in_(asset_ids))).all()
    grouped: dict[int, list[Finding]] = {}
    for row in rows:
        grouped.setdefault(row.asset_id, []).append(row)
    return grouped


def _element_counts(session: Session, asset_ids: list[int]) -> dict[int, int]:
    if not asset_ids:
        return {}
    rows = session.exec(select(Element).where(Element.asset_id.in_(asset_ids))).all()
    counts: dict[int, int] = {}
    for row in rows:
        counts[row.asset_id] = counts.get(row.asset_id, 0) + 1
    return counts


def _top_level(findings: list[Finding]) -> str | None:
    if not findings:
        return None
    return min(
        (finding.level for finding in findings),
        key=lambda level: LEVEL_ORDER.get(level, 9),
    )


def _iso(value) -> str | None:
    return value.isoformat() if value is not None else None


@router.get("/batch", response_class=HTMLResponse)
def batch_page(request: Request):
    return templates.TemplateResponse(
        request,
        "batch.html",
        {
            "disclaimer": DISCLAIMER,
            "max_upload_mb": settings.max_upload_mb,
            "batch_max_files": settings.batch_max_files,
        },
    )


@router.get("/batch/{batch_id}", response_class=HTMLResponse)
def batch_status_page(
    batch_id: int,
    request: Request,
    session: Session = Depends(get_session),
):
    batch = _batch_or_404(session, batch_id)
    return templates.TemplateResponse(
        request,
        "batch_status.html",
        {
            "disclaimer": DISCLAIMER,
            "batch": batch,
        },
    )


@router.post("/api/upload/batch")
async def upload_batch(
    files: list[UploadFile] = File(...),
    session: Session = Depends(get_session),
):
    if not files:
        raise HTTPException(status_code=400, detail="没有收到文件")
    if len(files) > settings.batch_max_files:
        raise HTTPException(
            status_code=413,
            detail=f"单次最多 {settings.batch_max_files} 个文件",
        )

    batch = Batch(total=len(files))
    session.add(batch)
    session.flush()

    items: list[BatchItem] = []
    limit = settings.max_upload_mb * 1024 * 1024
    for position, file in enumerate(files):
        filename = Path(file.filename or "").name or f"file-{position + 1}"
        try:
            data = await file.read()
            if not data:
                raise ValueError("空文件")
            if len(data) > limit:
                raise ValueError(f"文件超过 {settings.max_upload_mb}MB 上限")
            asset, job = store_asset(data, filename, file.content_type, session)
        except (UnsupportedMedia, ValueError, OSError) as exc:
            item = BatchItem(
                batch_id=batch.id,
                filename=filename,
                position=position,
                error=str(exc) or exc.__class__.__name__,
            )
        else:
            item = BatchItem(
                batch_id=batch.id,
                job_id=job.id,
                asset_id=asset.id,
                filename=filename,
                position=position,
            )
        session.add(item)
        session.flush()
        items.append(item)

    batch.total = len(items)
    session.add(batch)
    session.commit()

    return {
        "batch_id": batch.id,
        "total": len(items),
        "items": [
            {
                "position": item.position,
                "filename": item.filename,
                "job_id": item.job_id,
                "asset_id": item.asset_id,
                "error": item.error,
            }
            for item in items
        ],
    }


def _backfill_summaries(
    session: Session,
    items: list[BatchItem],
    jobs: dict[int, Job],
    summaries: dict[int, dict],
) -> None:
    """旧任务没有落过汇总结论时补算一次，保证批次页与元素页口径一致。"""
    for item in items:
        if item.asset_id is None or item.asset_id in summaries or item.job_id is None:
            continue
        job = jobs.get(item.job_id)
        if job is None or job.status != JobStatus.done.value:
            continue
        asset = session.get(Asset, item.asset_id)
        if asset is None:
            continue
        try:
            summary = asset_risk.assess_summary(session, asset.id)
            asset_risk.store_summary(session, asset, job.id, summary)
        except Exception:  # 汇总失败时保留 Finding 兜底，不影响批次页
            continue
        summaries[asset.id] = summary


@router.get("/api/batch/{batch_id}")
def batch_status(batch_id: int, session: Session = Depends(get_session)):
    batch = _batch_or_404(session, batch_id)
    items = _items(session, batch_id)

    job_ids = [item.job_id for item in items if item.job_id is not None]
    jobs: dict[int, Job] = {}
    if job_ids:
        for job in session.exec(select(Job).where(Job.id.in_(job_ids))).all():
            jobs[job.id] = job

    asset_ids = sorted({item.asset_id for item in items if item.asset_id is not None})
    findings_by_asset = _findings_by_asset(session, asset_ids)
    element_counts = _element_counts(session, asset_ids)
    summaries = asset_risk.latest_summaries(session, asset_ids)
    _backfill_summaries(session, items, jobs, summaries)
    reviews = asset_review.latest_reviews(session, asset_ids)

    payload: list[dict] = []
    progress = {"queued": 0, "running": 0, "done": 0, "failed": 0}
    totals = {"high": 0, "medium": 0, "review": 0, "low": 0, "unchecked": 0}
    review_totals = {"reviewed": 0, "todo": 0}
    needs_action = 0

    for item in items:
        job = jobs.get(item.job_id) if item.job_id is not None else None
        if item.error and job is None:
            status = JobStatus.failed.value
            stage = None
            error = item.error
        elif job is None:
            status = JobStatus.failed.value
            stage = None
            error = item.error or "任务不存在"
        else:
            status = job.status
            stage = job.stage
            error = job.error
        progress[status] = progress.get(status, 0) + 1

        findings = findings_by_asset.get(item.asset_id, []) if item.asset_id else []
        counts = {level: 0 for level in LEVELS}
        for finding in findings:
            counts[finding.level] = counts.get(finding.level, 0) + 1
        summary = summaries.get(item.asset_id) if item.asset_id else None
        review = reviews.get(item.asset_id) if item.asset_id else None
        review_pending = (
            asset_review.unresolved(
                asset_review.merge_items(summary, review.items)
            )
            if review is not None and summary is not None
            else 0
        )
        if status == JobStatus.done.value and summary is not None:
            summary_level = summary.get("level") or "review"
            top = {"high": "P0", "medium": "P2", "review": "P3", "low": None}.get(
                summary_level
            )
            if summary_level == "high":
                needs_action += 1
        else:
            summary_level = None
            top = _top_level(findings)
            if status == JobStatus.done.value and top in {"P0", "P1"}:
                needs_action += 1
        if status == JobStatus.done.value:
            key = summary_level or ("high" if top in {"P0", "P1"} else "low")
            totals[key] = totals.get(key, 0) + 1
            if review is not None:
                review_totals["reviewed"] += 1
            else:
                review_totals["todo"] += 1

        payload.append(
            {
                "position": item.position,
                "filename": item.filename,
                "asset_id": item.asset_id,
                "job_id": item.job_id,
                "status": status,
                "stage": stage,
                "error": error,
                "top_level": top,
                "counts": counts,
                "finding_count": len(findings),
                "element_count": element_counts.get(item.asset_id, 0) if item.asset_id else 0,
                "thumb_url": (
                    f"/api/assets/{item.asset_id}/thumb" if item.asset_id else None
                ),
                "summary_level": summary_level,
                "summary_label": (summary or {}).get("label"),
                "verdict": (summary or {}).get("verdict"),
                "reasons": (summary or {}).get("reasons", [])[:2],
                "complete": (summary or {}).get("complete"),
                "unchecked": (summary or {}).get("unchecked", [])[:3],
                "unchecked_count": len((summary or {}).get("unchecked") or []),
                "review_decision": review.decision if review else None,
                "review_short": (
                    asset_review.DECISION_SHORT.get(review.decision) if review else None
                ),
                "review_label": (
                    asset_review.DECISION_LABELS.get(review.decision) if review else None
                ),
                "review_reviewer": review.reviewer if review else "",
                "review_note": (review.note or "")[:120] if review else "",
                "review_updated_at": _iso(review.updated_at) if review else None,
                "review_unresolved": review_pending,
                "ready_for_review": status == JobStatus.done.value and review is None,
                "started_at": _iso(job.started_at) if job else None,
                "finished_at": _iso(job.finished_at) if job else None,
            }
        )

    finished = progress.get(JobStatus.done.value, 0) + progress.get(JobStatus.failed.value, 0)
    return {
        "batch": {
            "id": batch.id,
            "name": batch.name,
            "total": batch.total,
            "created_at": _iso(batch.created_at),
        },
        "progress": {
            "total": len(items),
            "finished": finished,
            "queued": progress.get(JobStatus.queued.value, 0),
            "running": progress.get(JobStatus.running.value, 0),
            "done": progress.get(JobStatus.done.value, 0),
            "failed": progress.get(JobStatus.failed.value, 0),
        },
        "totals": totals,
        "review_totals": review_totals,
        "needs_action": needs_action,
        "items": payload,
    }


@router.post("/api/batch/{batch_id}/retry")
def retry_batch(batch_id: int, session: Session = Depends(get_session)):
    """把批次里失败的任务重新排队；素材文件已被 TTL 清理时如实跳过。"""
    _batch_or_404(session, batch_id)
    requeued = 0
    skipped = 0
    for item in _items(session, batch_id):
        if item.job_id is None:
            skipped += 1
            continue
        job = session.get(Job, item.job_id)
        if job is None or job.status != JobStatus.failed.value:
            continue
        asset = session.get(Asset, item.asset_id) if item.asset_id else None
        if asset is None or not Path(asset.path).exists():
            item.error = "素材文件已被清理，无法重试，请重新上传"
            session.add(item)
            skipped += 1
            continue
        job.status = JobStatus.queued.value
        job.stage = None
        job.error = None
        job.started_at = None
        job.finished_at = None
        session.add(job)
        requeued += 1
    session.commit()
    return {"requeued": requeued, "skipped": skipped}


def _metadata_text(asset: Asset | None) -> str:
    if asset is None:
        return "未检测到元信息"
    extraction = extract.load_extraction(asset.sha256) or {}
    return (extraction.get("metadata") or {}).get("summary") or "未检测到元信息"


def _first_source(session: Session, finding: Finding) -> str:
    evidence = session.exec(
        select(Evidence).where(Evidence.finding_id == finding.id).order_by(Evidence.id)
    ).all()
    for item in evidence:
        for value in (item.ref_url, item.ref_record_id, item.clause_id):
            if value:
                return str(value)
    return ""


@router.get("/api/assets/{asset_id}/thumb")
def asset_thumb(
    asset_id: int,
    session: Session = Depends(get_session),
):
    """批次表用的轻量缩略图：图片缩到 160px，视频取首帧；不返回原图。"""
    asset = session.get(Asset, asset_id)
    if asset is None:
        raise HTTPException(status_code=404, detail="素材不存在")
    try:
        path, _meta = elements_pipeline.frame_info_for_asset(asset, 0)
    except Exception as exc:  # noqa: BLE001 - 视频抽帧等失败按无缩略图处理
        raise HTTPException(status_code=404, detail=f"缩略图不可用：{exc}") from exc
    if not path.is_file() or not elements_pipeline.allowed_path(path):
        raise HTTPException(status_code=404, detail="缩略图不可用")
    from PIL import Image

    try:
        with Image.open(path) as image:
            image = image.convert("RGB")
            image.thumbnail((160, 160))
            buffer = io.BytesIO()
            image.save(buffer, format="JPEG", quality=80)
    except Exception as exc:  # noqa: BLE001 - 损坏文件不拖垮批次页
        raise HTTPException(status_code=404, detail=f"缩略图不可用：{exc}") from exc
    return Response(
        content=buffer.getvalue(),
        media_type="image/jpeg",
        headers={"Cache-Control": "public, max-age=3600"},
    )


@router.get("/api/batch/{batch_id}/export.csv")
def export_batch_csv(batch_id: int, session: Session = Depends(get_session)):
    batch = _batch_or_404(session, batch_id)
    items = _items(session, batch_id)

    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(
        [
            "文件名",
            "风险等级",
            "可疑元素",
            "来源链接",
            "相似度",
            "判定依据",
            "元信息线索",
            "bbox",
            "元素ID",
            "汇总结论",
            "主要依据",
            "未检查项",
            "结论完整",
            "人工定级",
            "复核人",
            "复核时间",
            "复核备注",
        ]
    )

    reviews = asset_review.latest_reviews(
        session, [item.asset_id for item in items if item.asset_id is not None]
    )

    for item in items:
        asset = session.get(Asset, item.asset_id) if item.asset_id else None
        filename = item.filename or (
            Path(asset.path).name if asset is not None else f"item-{item.position + 1}"
        )
        metadata_text = _metadata_text(asset)
        job = session.get(Job, item.job_id) if item.job_id else None
        summary = (
            asset_risk.latest_summary(session, asset.id) if asset is not None else None
        )
        summary_label = (summary or {}).get("label", "")
        summary_reasons = "；".join((summary or {}).get("reasons") or [])
        summary_unchecked = "；".join((summary or {}).get("unchecked") or [])
        summary_complete = (
            ("是" if summary.get("complete") else "否") if summary else ""
        )
        review = reviews.get(asset.id) if asset is not None else None
        review_columns = [
            asset_review.DECISION_SHORT.get(review.decision, "") if review else "",
            review.reviewer if review else "",
            asset_review.local_time(review.updated_at) if review else "",
            (review.note or "").replace("\n", " ") if review else "",
        ]

        if asset is None or job is None:
            writer.writerow(
                [
                    filename, "失败", "", "", "", item.error or "任务不存在",
                    metadata_text, "", "", summary_label, summary_reasons,
                    summary_unchecked, summary_complete, *review_columns,
                ]
            )
            continue
        if job.status == JobStatus.failed.value:
            writer.writerow(
                [
                    filename, "失败", "", "", "", job.error or "任务失败",
                    metadata_text, "", "", summary_label, summary_reasons,
                    summary_unchecked, summary_complete, *review_columns,
                ]
            )
            continue

        # 只导出已有元素，不在 CSV 请求里重新拆分（50 张重跑会卡住页面）
        elements = list(
            session.exec(select(Element).where(Element.asset_id == asset.id)).all()
        )
        if elements:
            for element in elements:
                payload = elements_pipeline.element_payload(session, element)
                risk = payload.get("risk") or {}
                source_values: list[str] = []
                similarities: list[float] = []
                for source in risk.get("sources") or []:
                    value = source.get("url") or source.get("ref")
                    if value and value not in source_values:
                        source_values.append(str(value))
                    similarity = source.get("similarity")
                    if isinstance(similarity, (int, float)):
                        similarities.append(float(similarity))
                element_text = (
                    f"{payload['kind_label']} · {payload['label']} · bbox({payload['bbox']})"
                )
                writer.writerow(
                    [
                        filename,
                        risk.get("label", "—"),
                        element_text,
                        "; ".join(source_values) or "未找到公开来源",
                        f"{max(similarities):.2f}" if similarities else "",
                        "；".join(risk.get("reasons") or []),
                        metadata_text,
                        payload["bbox"],
                        element.id,
                        summary_label,
                        summary_reasons,
                        summary_unchecked,
                        summary_complete,
                        *review_columns,
                    ]
                )
            continue

        findings = list(
            session.exec(select(Finding).where(Finding.asset_id == asset.id)).all()
        )
        if summary is not None:
            source = (summary.get("sources") or ["未找到公开来源"])[0]
            right_label = next(
                (
                    right.get("label")
                    for right in summary.get("rights") or []
                    if right.get("level")
                ),
                "汇总结论",
            )
            writer.writerow(
                [
                    filename,
                    summary_label or "—",
                    right_label,
                    source,
                    "",
                    summary_reasons or "；".join(summary.get("reasons") or []),
                    metadata_text,
                    "",
                    "",
                    summary_label,
                    summary_reasons,
                    summary_unchecked,
                    summary_complete,
                    *review_columns,
                ]
            )
            continue

        if findings:
            top = min(
                findings, key=lambda finding: LEVEL_ORDER.get(finding.level, 9)
            )
            source = _first_source(session, top) or "未找到公开来源"
            writer.writerow(
                [
                    filename,
                    FINDING_LEVEL_LABELS.get(top.level, top.level),
                    CATEGORY_LABELS.get(top.category, top.category),
                    source,
                    "",
                    top.suggestion,
                    metadata_text,
                    "",
                    "",
                    summary_label,
                    summary_reasons,
                    summary_unchecked,
                    summary_complete,
                    *review_columns,
                ]
            )
            continue

        writer.writerow(
            [
                filename, "通过", "未发现风险信号", "未找到公开来源", "", "",
                metadata_text, "", "", summary_label, summary_reasons,
                summary_unchecked, summary_complete, *review_columns,
            ]
        )

    body = "﻿" + buffer.getvalue()
    return Response(
        content=body,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="adsentry-batch-{batch.id}.csv"'
        },
    )
