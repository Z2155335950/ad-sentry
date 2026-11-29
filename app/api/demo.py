"""演示回放接口（PROMPT §16）。仅在 DEMO_MODE=true 时开放。"""

from __future__ import annotations

import csv
import io
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, Response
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
        {"scenarios": public_scenarios(), "disclaimer": DISCLAIMER},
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
