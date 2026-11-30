"""元素拆分页面与逐元素反查 API（FDE-01）。"""

from __future__ import annotations

import csv
import io
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, Response
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from sqlmodel import Session, select

from app.api.review import DISCLAIMER
from app.db import get_session
from app.models import ELEMENT_KIND_LABELS, Asset, Element, ElementOutline
from app.pipeline import element_risk, elements, extract

BASE_DIR = Path(__file__).resolve().parents[2]
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

router = APIRouter()


def _asset_or_404(session: Session, asset_id: int) -> Asset:
    asset = session.get(Asset, asset_id)
    if asset is None:
        raise HTTPException(status_code=404, detail="素材不存在")
    return asset


def _element_or_404(session: Session, element_id: int) -> Element:
    element = session.get(Element, element_id)
    if element is None:
        raise HTTPException(status_code=404, detail="元素不存在")
    return element


def _ensure(session: Session, asset: Asset, *, force: bool = False) -> list[Element]:
    try:
        return elements.ensure_for_asset(session, asset, force=force)
    except Exception as exc:  # 拆分失败给前端明确错误，不返回半成品
        raise HTTPException(status_code=500, detail=f"元素拆分失败：{exc}") from exc


def _payloads(session: Session, items: list[Element]) -> list[dict]:
    return [elements.element_payload(session, element) for element in items]


def _summary(session: Session, asset: Asset, items: list[Element]) -> dict:
    return {
        "asset_id": asset.id,
        "search_mode": elements.element_search_mode(),
        "search_hint": elements.search_mode_hint(),
        "count": len(items),
        "risk_summary": element_risk.assess_asset(session, asset.id, items),
        "elements": _payloads(session, items),
    }


@router.get("/assets/{asset_id}/elements", response_class=HTMLResponse)
def element_page(
    asset_id: int,
    request: Request,
    session: Session = Depends(get_session),
):
    asset = _asset_or_404(session, asset_id)
    items = _ensure(session, asset)
    extraction = extract.load_extraction(asset.sha256) or {}
    metadata = extraction.get("metadata") or {}
    return templates.TemplateResponse(
        request,
        "elements.html",
        {
            "asset": asset,
            "elements": _payloads(session, items),
            "risk_summary": element_risk.assess_asset(session, asset.id, items),
            "kind_labels": ELEMENT_KIND_LABELS,
            "search_mode": elements.element_search_mode(),
            "search_hint": elements.search_mode_hint(),
            "metadata": metadata,
            "metadata_summary": metadata.get("summary") or "",
            "disclaimer": DISCLAIMER,
        },
    )


@router.get("/api/assets/{asset_id}/elements")
def list_asset_elements(
    asset_id: int,
    session: Session = Depends(get_session),
):
    asset = _asset_or_404(session, asset_id)
    items = _ensure(session, asset)
    return _summary(session, asset, items)


class ElementIn(BaseModel):
    kind: str
    bbox: str
    frame_index: int = 0
    label: str = ""


class ElementPatch(BaseModel):
    kind: str | None = None
    bbox: str | None = None
    label: str | None = None


class MergeIn(BaseModel):
    element_ids: list[int]
    kind: str | None = None
    label: str | None = None


class SplitIn(BaseModel):
    bbox: str
    kind: str | None = None
    label: str | None = None


@router.post("/api/assets/{asset_id}/elements")
def add_element(
    asset_id: int,
    payload: ElementIn,
    session: Session = Depends(get_session),
):
    asset = _asset_or_404(session, asset_id)
    try:
        element = elements.add_manual(
            session,
            asset,
            kind=payload.kind,
            bbox=payload.bbox,
            frame_index=payload.frame_index,
            label=payload.label,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"新增元素失败：{exc}") from exc
    return elements.element_payload(session, element)


@router.post("/api/assets/{asset_id}/elements/merge")
def merge_asset_elements(
    asset_id: int,
    payload: MergeIn,
    session: Session = Depends(get_session),
):
    asset = _asset_or_404(session, asset_id)
    try:
        element = elements.merge_elements(
            session,
            asset,
            payload.element_ids,
            kind=payload.kind,
            label=payload.label,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"合并元素失败：{exc}") from exc
    return elements.element_payload(session, element)


@router.post("/api/elements/{element_id}/split")
def split_one_element(
    element_id: int,
    payload: SplitIn,
    session: Session = Depends(get_session),
):
    element = _element_or_404(session, element_id)
    try:
        created = elements.split_element(
            session,
            element,
            bbox=payload.bbox,
            kind=payload.kind,
            label=payload.label,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"拆分元素失败：{exc}") from exc
    return elements.element_payload(session, created)


@router.post("/api/assets/{asset_id}/elements/rebuild")
def rebuild_elements(
    asset_id: int,
    session: Session = Depends(get_session),
):
    asset = _asset_or_404(session, asset_id)
    items = _ensure(session, asset, force=True)
    return _summary(session, asset, items)


@router.post("/api/assets/{asset_id}/elements/search")
def search_asset_elements(
    asset_id: int,
    session: Session = Depends(get_session),
):
    asset = _asset_or_404(session, asset_id)
    items = elements.list_elements(session, asset.id)
    if not items or not any(item.source != "manual" for item in items):
        items = _ensure(session, asset)
    else:
        items = elements.search_all(session, asset)
    return _summary(session, asset, items)


@router.patch("/api/elements/{element_id}")
def patch_element(
    element_id: int,
    payload: ElementPatch,
    session: Session = Depends(get_session),
):
    element = _element_or_404(session, element_id)
    try:
        element = elements.update_element(
            session,
            element,
            kind=payload.kind,
            bbox=payload.bbox,
            label=payload.label,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"更新元素失败：{exc}") from exc
    return elements.element_payload(session, element)


@router.delete("/api/elements/{element_id}")
def remove_element(
    element_id: int,
    session: Session = Depends(get_session),
):
    element = _element_or_404(session, element_id)
    elements.delete_element(session, element)
    return {"ok": True, "id": element_id}


@router.post("/api/elements/{element_id}/search")
def search_one_element(
    element_id: int,
    session: Session = Depends(get_session),
):
    element = _element_or_404(session, element_id)
    elements.search_element(session, element)
    session.refresh(element)
    return elements.element_payload(session, element)


@router.get("/api/assets/{asset_id}/export.csv")
def export_elements_csv(
    asset_id: int,
    session: Session = Depends(get_session),
):
    asset = _asset_or_404(session, asset_id)
    items = _ensure(session, asset)
    extraction = extract.load_extraction(asset.sha256) or {}
    metadata = extraction.get("metadata") or {}
    metadata_text = metadata.get("summary") or "未检测到元信息"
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
        ]
    )
    filename = Path(asset.path).name
    for element in items:
        payload = elements.element_payload(session, element)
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
        element_text = f"{payload['kind_label']} · {payload['label']} · bbox({payload['bbox']})"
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
            ]
        )
    body = "﻿" + buffer.getvalue()
    return Response(
        content=body,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="adsentry-elements-{asset.id}.csv"'
        },
    )


@router.get("/api/elements/{element_id}/cutout")
def element_cutout(
    element_id: int,
    session: Session = Depends(get_session),
):
    element = _element_or_404(session, element_id)
    outline = session.exec(
        select(ElementOutline).where(ElementOutline.element_id == element.id)
    ).first()
    if outline is None or not outline.cutout_path:
        raise HTTPException(status_code=404, detail="元素没有透明裁剪")
    path = elements.stored_path(outline.cutout_path)
    if not path.is_file() or not elements.allowed_path(path):
        raise HTTPException(status_code=404, detail="透明裁剪文件不存在")
    return FileResponse(path)


@router.get("/api/elements/{element_id}/crop")
def element_crop(
    element_id: int,
    session: Session = Depends(get_session),
):
    element = _element_or_404(session, element_id)
    path = elements.stored_path(element.crop_path)
    if not path.is_file() or not elements.allowed_path(path):
        raise HTTPException(status_code=404, detail="元素裁剪文件不存在")
    return FileResponse(path)


@router.get("/api/elements/{element_id}/frame")
def element_frame(
    element_id: int,
    session: Session = Depends(get_session),
):
    element = _element_or_404(session, element_id)
    path = elements.stored_path(element.frame_path)
    if not path.is_file() or not elements.allowed_path(path):
        raise HTTPException(status_code=404, detail="元素所在帧不存在")
    return FileResponse(path)


@router.get("/api/assets/{asset_id}/frame")
def asset_frame(
    asset_id: int,
    index: int = Query(default=0, ge=0),
    session: Session = Depends(get_session),
):
    asset = _asset_or_404(session, asset_id)
    try:
        path, _meta = elements.frame_info_for_asset(asset, index)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"读取素材帧失败：{exc}") from exc
    if not path.is_file() or not elements.allowed_path(path):
        raise HTTPException(status_code=404, detail="素材帧不存在")
    return FileResponse(path)
