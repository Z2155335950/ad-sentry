"""演示回放接口（PROMPT §16）。仅在 DEMO_MODE=true 时开放。"""

from __future__ import annotations

import csv
import io
from functools import lru_cache
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, Response
from fastapi.templating import Jinja2Templates
from sqlmodel import Session

from app.api.review import DISCLAIMER, make_review_url
from app.config import settings
from app.db import get_session
from app.demo import aggregate, ensure_scenario, get_scenario, load_scenarios, public_scenarios
from app.models import CATEGORY_LABELS
from app.pipeline.report import build_card

BASE_DIR = Path(__file__).resolve().parents[2]
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
HOLDOUT_PATH = BASE_DIR / "fixtures" / "demo" / "holdout_30.json"

router = APIRouter()


def _require_demo() -> None:
    if not settings.demo_mode:
        raise HTTPException(status_code=404, detail="演示模式未开启（设置 DEMO_MODE=true）")


def _ledger_summary(ledger: dict) -> dict:
    campaign = ledger.get("campaign")
    return {
        "campaign": campaign.model_dump() if campaign else None,
        "campaign_missing": ledger.get("campaign_missing", True),
        "items": [
            {
                "license_id": item["record"].id,
                "scope_type": item["record"].scope_type,
                "start": item["record"].start,
                "end": item["record"].end,
                "status": item["result"].status,
                "status_label": item["status_label"],
                "reasons": item["result"].reasons,
            }
            for item in ledger.get("items") or []
        ],
    }


def _csv_source(evidence: list[dict]) -> str:
    for item in evidence:
        if item.get("kind") == "license":
            note = item.get("note") or ""
            record = item.get("ref_record_id") or ""
            if record and note:
                return f"{record} · {note}"
            if record:
                return str(record)
            if note:
                return str(note)
    for item in evidence:
        for key in ("ref_url", "ref_record_id", "clause_id"):
            if item.get(key):
                value = str(item[key])
                if key == "ref_url" and value.startswith("/"):
                    # 演示快照是站内路径，CSV 里补成可点击的绝对地址
                    return f"{settings.public_base_url.rstrip('/')}{value}"
                return value
    for item in evidence:
        if item.get("note"):
            return str(item["note"])
    return ""


def _csv_element(finding: dict) -> str:
    evidence = finding.get("evidence") or []
    element = CATEGORY_LABELS.get(finding["category"], finding["category"])
    has_license = any(item.get("kind") == "license" for item in evidence)
    notes = " ".join(str(item.get("note") or "") for item in evidence)
    if finding["category"] == "bgm" and has_license:
        element = f"{element} · 授权过期"
    if finding["category"] == "policy" and ("水印" in notes or "AI" in notes):
        element = "AI 生成水印 · " + element
    bbox = next((item.get("bbox") for item in evidence if item.get("bbox")), "")
    if bbox:
        element = f"{element} · bbox({bbox})"
    return element


def _csv_response(session: Session, scenario_id: str | None) -> Response:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(["文件名", "风险等级", "可疑元素", "来源链接", "置信度"])
    scenarios = [item for item in load_scenarios() if item.get("kind") != "batch"]
    if scenario_id is not None:
        scenarios = [item for item in scenarios if item["id"] == scenario_id]
    for scenario in scenarios:
        seeded = ensure_scenario(session, scenario)
        filename = Path(scenario["media"]).name
        for finding in seeded["findings"]:
            evidence = finding.get("evidence") or []
            confidence = finding.get("confidence")
            writer.writerow(
                [
                    filename,
                    finding["level"],
                    _csv_element(finding),
                    _csv_source(evidence),
                    "" if confidence is None else f"{confidence:.2f}",
                ]
            )
    body = "﻿" + buffer.getvalue()
    return Response(
        content=body,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="adsentry-risk-list.csv"'},
    )


@router.get("/demo/export.csv")
def demo_export_all(session: Session = Depends(get_session)):
    _require_demo()
    return _csv_response(session, None)


@router.get("/demo/replay/{scenario_id}/export.csv")
def demo_export_scenario(scenario_id: str, session: Session = Depends(get_session)):
    _require_demo()
    scenario = get_scenario(scenario_id)
    if scenario is None:
        raise HTTPException(status_code=404, detail="演示场景不存在")
    return _csv_response(session, None if scenario.get("kind") == "batch" else scenario_id)


@router.get("/demo", response_class=HTMLResponse)
def demo_index(request: Request):
    _require_demo()
    return templates.TemplateResponse(
        request,
        "demo.html",
        {
            "scenarios": public_scenarios(),
            "disclaimer": DISCLAIMER,
            "holdout_available": HOLDOUT_PATH.is_file(),
        },
    )


@lru_cache(maxsize=1)
def _load_holdout() -> dict | None:
    if not HOLDOUT_PATH.is_file():
        return None
    import json

    return json.loads(HOLDOUT_PATH.read_text(encoding="utf-8"))


@router.get("/demo/holdout", response_class=HTMLResponse)
def demo_holdout(request: Request):
    _require_demo()
    dataset = _load_holdout()
    if dataset is None:
        raise HTTPException(status_code=404, detail="30 张回放数据未生成")
    return templates.TemplateResponse(
        request,
        "demo_holdout.html",
        {"dataset": dataset, "items": dataset.get("items") or [], "disclaimer": DISCLAIMER},
    )


@router.get("/demo/replay30", response_class=HTMLResponse)
def demo_replay30(request: Request):
    """30 张真实检测入口：直接复用批量上传页，走完整链路，不做预录回放。

    注意：结果是否真实取决于启动配置——需要 ``TOOLS_MODE=live``（离线可用
    ``--env-file .env.offline-real``），默认的 ``make run`` 是 mock。
    """
    return templates.TemplateResponse(
        request,
        "batch.html",
        {
            "disclaimer": DISCLAIMER,
            "max_upload_mb": settings.max_upload_mb,
            "batch_max_files": settings.batch_max_files,
        },
    )


@router.get("/demo/holdout/thumb/{index}")
def demo_holdout_thumb(index: int):
    _require_demo()
    dataset = _load_holdout()
    items = (dataset or {}).get("items") or []
    if index < 0 or index >= len(items):
        raise HTTPException(status_code=404, detail="素材不存在")
    item = items[index]
    source = (BASE_DIR / str(item.get("image") or "")).resolve()
    if not source.is_file() or not source.is_relative_to(BASE_DIR.resolve()):
        raise HTTPException(status_code=404, detail="本地图片缺失")

    cache_dir = Path(settings.data_dir) / "demo_holdout_thumbs"
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache = cache_dir / f"{item.get('sha256') or index}.jpg"
    if not cache.is_file():
        from PIL import Image

        with Image.open(source) as image:
            image = image.convert("RGB")
            image.thumbnail((560, 560), Image.Resampling.LANCZOS)
            image.save(cache, format="JPEG", quality=82)
    return FileResponse(
        cache,
        media_type="image/jpeg",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@router.get("/demo/replay/{scenario_id}")
def demo_replay(
    scenario_id: str,
    request: Request,
    fmt: str = Query(default="html", alias="format"),
    session: Session = Depends(get_session),
):
    _require_demo()
    scenario = get_scenario(scenario_id)
    if scenario is None:
        raise HTTPException(status_code=404, detail="演示场景不存在")

    if scenario.get("kind") == "batch":
        data = aggregate(session)
        if fmt == "json":
            return {"scenario": scenario, "batch": data}
        return templates.TemplateResponse(
            request,
            "demo_batch.html",
            {
                "scenario": scenario,
                "batch": data,
                "disclaimer": DISCLAIMER,
            },
        )

    seeded = ensure_scenario(session, scenario)
    findings = seeded["findings"]
    for finding in findings:
        finding["category_label"] = CATEGORY_LABELS.get(
            finding["category"], finding["category"]
        )
    review_urls = {item["id"]: make_review_url(request, item["id"]) for item in findings}
    card = build_card(findings, review_urls) if findings else None
    ledger = _ledger_summary(seeded["ledger"])

    if fmt == "json":
        return {
            "scenario": {
                "id": scenario["id"],
                "title": scenario["title"],
                "summary": scenario.get("summary", ""),
                "expected": scenario.get("expected", ""),
            },
            "asset": seeded["asset"].model_dump(),
            "job": seeded["job"].model_dump(),
            "findings": findings,
            "card": card,
            "review_urls": review_urls,
            "ledger": ledger,
        }

    return templates.TemplateResponse(
        request,
        "demo_result.html",
        {
            "scenario": scenario,
            "asset": seeded["asset"],
            "job": seeded["job"],
            "findings": findings,
            "card": card,
            "review_urls": review_urls,
            "ledger": ledger,
            "disclaimer": DISCLAIMER,
        },
    )
