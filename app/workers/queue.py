"""Job 队列：认领任务 → 抽取层（Phase 1）→ 工具层（Phase 2）→ 融合 → 完成。

真实工具适配器在 Phase 2 接入；`TOOLS_ENABLED=false` 时回退到 Phase 0 的
fixtures/fake_findings.json，用于骨架验收与不需要外部信号的测试。
"""

from __future__ import annotations

import asyncio
import json
import logging

from sqlalchemy import update
from sqlmodel import Session, select

from app.config import settings
from app.db import engine
from app.models import (
    Asset,
    Detection,
    Evidence,
    Finding,
    Job,
    JobStatus,
    ReviewStatus,
    utcnow,
)
from app.pipeline import asset_risk, detect, elements, extract, fuse, metadata, prefetch
from app.tools import websearch
from app.tools.base import ToolRuntime
from app.workers import postprocess

logger = logging.getLogger(__name__)

# SQLite 在长任务里“先读后写”会撞快照升级（database is locked），busy_timeout 等不到。
# 单进程多 worker 下偶发；录屏/演示不能出现失败行，这里对锁冲突做有限次自动重排队。
MAX_LOCK_RETRIES = 2
_LOCK_RETRIES: dict[int, int] = {}


def _is_db_locked(exc: Exception) -> bool:
    return "database is locked" in str(exc).lower()


def _load_fixture() -> dict:
    path = settings.fixtures_dir / "fake_findings.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _set_stage(job_id: int, stage: str) -> None:
    with Session(engine) as session:
        job = session.get(Job, job_id)
        if job is not None:
            job.stage = stage
            session.add(job)
            session.commit()


def _dedupe_key(item: dict) -> str:
    if item.get("dedupe_key"):
        return str(item["dedupe_key"])
    for ev in item.get("evidence", []):
        for field in ("ref_record_id", "clause_id", "ref_url"):
            if ev.get(field):
                return f"{item['category']}:{ev[field]}"
    return f"{item['category']}:{item.get('suggestion', '')[:40]}"


def _apply_fixture(session: Session, job: Job, asset: Asset, fixture: dict) -> None:
    _persist_signals(session, job, asset, fixture.get("findings", []), default_tool="fixture")


def _persist_signals(
    session: Session,
    job: Job,
    asset: Asset,
    items: list[dict],
    *,
    default_tool: str,
) -> None:
    for item in items:
        key = _dedupe_key(item)
        existing = session.exec(
            select(Finding).where(Finding.asset_id == asset.id, Finding.dedupe_key == key)
        ).first()
        if existing is not None:
            continue

        level, downgraded = fuse.cap_level_without_anchor(item["level"], item.get("evidence", []))
        suggestion = item.get("suggestion", "")
        if downgraded:
            suggestion = f"{suggestion}（缺少参照物证据，按红线最高 P2）"

        session.add(
            Detection(
                job_id=job.id,
                asset_id=asset.id,
                tool=item.get("tool", default_tool),
                raw=item,
                confidence=item.get("confidence"),
                cost_usd=float(item.get("cost_usd") or 0.0),
            )
        )
        finding = Finding(
            asset_id=asset.id,
            category=item["category"],
            level=level,
            confidence=item.get("confidence"),
            suggestion=suggestion,
            review_status=ReviewStatus.pending.value,
            dedupe_key=key,
        )
        session.add(finding)
        session.flush()

        for ev in item.get("evidence", []):
            session.add(
                Evidence(
                    finding_id=finding.id,
                    kind=ev["kind"],
                    ref_url=ev.get("ref_url"),
                    ref_record_id=ev.get("ref_record_id"),
                    bbox=ev.get("bbox"),
                    t_start=ev.get("t_start"),
                    t_end=ev.get("t_end"),
                    clause_id=ev.get("clause_id"),
                    note=ev.get("note"),
                )
            )


def claim_next_job() -> int | None:
    """认领一个 queued 任务；条件更新保证多 worker 不会抢到同一个。

    先选候选再带 ``WHERE status='queued'`` 更新，rowcount=0 说明被别的 worker
    抢先，直接返回 None 等下一轮轮询，不会重复执行。
    """
    with Session(engine) as session:
        job = session.exec(
            select(Job).where(Job.status == JobStatus.queued.value).order_by(Job.id)
        ).first()
        if job is None:
            return None
        stage = "extract" if settings.extract_enabled else "fuse"
        result = session.execute(
            update(Job)
            .where(Job.id == job.id, Job.status == JobStatus.queued.value)
            .values(
                status=JobStatus.running.value,
                stage=stage,
                started_at=utcnow(),
            )
        )
        session.commit()
        if result.rowcount != 1:
            return None
        return job.id


def process_job(job_id: int) -> None:
    try:
        # 不在 commit 后过期 ORM 对象：抽帧/OCR 期间读属性会开启只读事务，
        # 多 worker 并发时随后第一次写会撞上 SQLite 快照升级（database is locked）。
        with Session(engine, expire_on_commit=False) as session:
            job = session.get(Job, job_id)
            if job is None:
                return
            asset = session.get(Asset, job.asset_id)
            if asset is None:
                raise RuntimeError(f"asset {job.asset_id} 不存在")

            extraction_result = None
            prefetch_future = None
            if settings.extract_enabled:
                job.stage = "extract"
                session.add(job)
                session.commit()

                # 图片整图反查只依赖原图，先和 OCR/拆帧并行跑；检测阶段吃缓存
                prefetch_future = prefetch.submit(asset, job.id)
                extraction_result = extract.extract_asset(
                    asset,
                    on_stage=lambda stage: _set_stage(job_id, f"extract:{stage}"),
                )
                prefetch.wait(
                    prefetch_future,
                    timeout=websearch.search_timeout() + 5,
                )
                media = extraction_result.get("media") or {}
                if media.get("duration") is not None:
                    asset.duration = float(media["duration"])
                if media.get("width") and media.get("height"):
                    asset.width = int(media["width"])
                    asset.height = int(media["height"])
                session.add(asset)
                session.add(
                    Detection(
                        job_id=job.id,
                        asset_id=asset.id,
                        tool="extract",
                        raw=extract.summary(extraction_result),
                    )
                )
                session.commit()

                # 元信息线索是本地抽取产物，不依赖外部工具开关，单独落库。
                metadata_items = metadata.metadata_signals(
                    extraction_result.get("metadata") or {}
                )
                if metadata_items:
                    _persist_signals(
                        session, job, asset, metadata_items, default_tool="metadata"
                    )
                    session.commit()
                    logger.info("job %s 元信息线索 %d 条", job_id, len(metadata_items))

            if settings.tools_enabled and extraction_result is not None:
                job.stage = "tools"
                session.add(job)
                session.commit()

                runtime = ToolRuntime(session, job.id)
                signals = detect.run(
                    asset,
                    extraction_result,
                    runtime,
                    on_stage=lambda stage: _set_stage(job_id, f"tools:{stage}"),
                )
                _persist_signals(session, job, asset, signals, default_tool="tool")
                logger.info(
                    "job %s 工具层产出 %d 条信号，成本 $%.4f",
                    job_id,
                    len(signals),
                    runtime.budget.spent_usd,
                )
            else:
                signals = []
                runtime = None
                _apply_fixture(session, job, asset, _load_fixture())

            if settings.elements_enabled and extraction_result is not None:
                job.stage = "elements"
                session.add(job)
                session.commit()
                try:
                    elements.build_for_job(
                        session,
                        asset,
                        job.id,
                        extraction_result,
                        signals,
                        runtime,
                        on_stage=lambda stage: _set_stage(job_id, f"elements:{stage}"),
                    )
                    logger.info("job %s 元素拆分完成", job_id)
                except Exception:  # 元素拆分失败不拖垮主任务
                    logger.warning("job %s 元素拆分失败", job_id, exc_info=True)

            job.status = JobStatus.done.value
            job.stage = "done"
            job.finished_at = utcnow()
            session.add(job)
            session.commit()
            _LOCK_RETRIES.pop(job_id, None)

            # 素材级汇总结论：元素证据+资产级 Finding 去重后给一个结论，
            # 卡片/批次/CSV 都以它为准；后台补搜完成后由 postprocess 重算。
            try:
                summary = asset_risk.assess_summary(session, asset.id)
                asset_risk.store_summary(session, asset, job.id, summary)
            except Exception:  # 汇总失败不拖垮主任务，页面会现场重算
                logger.warning("job %s 汇总风险失败", job_id, exc_info=True)

            # 快速模式的元素级来源在卡片可用后后台补齐（元素页轮询刷新）
            postprocess.schedule(asset.id, job.id)

        # 飞书来源的任务把卡片推回原会话；通知失败不影响任务状态
        try:
            from app.feishu.notify import notify_job_done

            notify_job_done(job_id)
        except Exception:
            logger.warning("飞书通知失败 job=%s", job_id, exc_info=True)
    except Exception as exc:  # 单任务失败不拖垮 worker
        logger.exception("job %s failed", job_id)
        _handle_job_failure(job_id, exc)


def _handle_job_failure(job_id: int, exc: Exception) -> None:
    """失败落库；SQLite 锁冲突先有限次重排队，避免演示批次出现失败行。"""
    locked = _is_db_locked(exc)
    attempts = _LOCK_RETRIES.get(job_id, 0) + 1 if locked else 0
    try:
        with Session(engine) as session:
            job = session.get(Job, job_id)
            if job is not None:
                if locked and attempts <= MAX_LOCK_RETRIES:
                    _LOCK_RETRIES[job_id] = attempts
                    job.status = JobStatus.queued.value
                    job.stage = None
                    job.error = None
                    job.started_at = None
                    job.finished_at = None
                    session.add(job)
                    session.commit()
                    logger.warning(
                        "job %s 数据库锁冲突，第 %d 次重排队", job_id, attempts
                    )
                    return
                _LOCK_RETRIES.pop(job_id, None)
                job.status = JobStatus.failed.value
                job.error = str(exc)[:500]
                job.finished_at = utcnow()
                session.add(job)
                session.commit()
    except Exception:  # 状态回写也撞锁时保持 running，需人工处理
        logger.exception("job %s 状态回写失败", job_id)


async def warmup_tools() -> None:
    """进程级预热：只在启动时跑一次，避免每个 worker 循环重复加载模型。"""
    if settings.extract_enabled and (settings.ocr_engine or "auto").lower() != "none":
        from app.pipeline import ocr

        await asyncio.to_thread(ocr.warmup)
    if settings.element_matter_warmup:
        from app.pipeline import matting

        if matting.available():
            # 预热在 worker 线程里做：首个真实任务不再承担 ONNX 图优化与内存分配
            await asyncio.to_thread(matting.warmup)
    from app.pipeline import logo_clip

    if logo_clip.enabled() and logo_clip.available():
        await asyncio.to_thread(logo_clip.warmup)
    from app.pipeline import fastsam

    if fastsam.mode() != "off" and fastsam.available():
        await asyncio.to_thread(fastsam.warmup)


async def worker_loop(stop: asyncio.Event, poll_seconds: float = 0.5) -> None:
    logger.info("worker started")
    while not stop.is_set():
        job_id = await asyncio.to_thread(claim_next_job)
        if job_id is None:
            try:
                await asyncio.wait_for(stop.wait(), timeout=poll_seconds)
            except TimeoutError:
                pass
            continue
        await asyncio.to_thread(process_job, job_id)
    logger.info("worker stopped")


async def run_workers(stop: asyncio.Event, concurrency: int | None = None) -> None:
    """启动 N 个并发 worker 循环；认领是条件更新，任务不会被重复执行。"""
    count = max(1, int(settings.worker_concurrency if concurrency is None else concurrency))
    await warmup_tools()
    await asyncio.gather(*(worker_loop(stop) for _ in range(count)))
