"""元素拆分页面与逐元素反查 API（FDE-01）。"""

from __future__ import annotations

import base64
import binascii
import csv
import io
import logging
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, Response
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from sqlmodel import Session, select

from app.api.review import DISCLAIMER
from app.config import settings
from app.db import get_session
from app.models import ELEMENT_KIND_LABELS, Asset, Element, ElementOutline
from app.pipeline import (
    asset_review,
    asset_risk,
    elements,
    extract,
    official_check,
    planner,
)
from app.tools import brand_domains, features, fetch, official_site, websearch
from app.workers import postprocess

BASE_DIR = Path(__file__).resolve().parents[2]
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

logger = logging.getLogger(__name__)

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


def _plan_for(session: Session, asset: Asset, items: list[Element]) -> dict:
    """读本素材的调度计划；旧素材没有计划时按当前规则补建一条。"""
    plan = planner.load(session, asset.id)
    if plan is not None:
        return plan
    try:
        plan = planner.build(session, asset, None, None, items)
        planner.save(session, asset, None, plan)
        return plan
    except Exception:  # noqa: BLE001 - 计划只用于解释，失败不拖垮页面
        logger.warning("asset %s 调度计划补建失败", asset.id, exc_info=True)
        return {}


def _summary(session: Session, asset: Asset, items: list[Element]) -> dict:
    summary = asset_risk.assess_summary(session, asset.id, elements=items)
    calls_per_element = 2 if websearch.exact_pass_enabled("element") else 1
    suggestions = [
        elements.suggestion_payload(element)
        for element in elements.search_suggestions(items)
    ]
    return {
        "asset_id": asset.id,
        "search_mode": elements.element_search_mode(),
        "search_hint": elements.search_mode_hint(),
        "search_strategy": elements.search_strategy(),
        "manual_mode": elements.manual_mode(),
        "suggestions": suggestions,
        "paid_calls_per_element": calls_per_element,
        "recent_search_count": websearch.recent_search_count(),
        "search_hourly_limit": settings.serpapi_hourly_limit,
        "plan": _plan_for(session, asset, items),
        "count": len(items),
        "risk_summary": summary,
        "review": asset_review.payload(
            asset_review.get_review(session, asset.id), summary
        ),
        "elements": _payloads(session, items),
    }


def _refresh_summary(session: Session, asset: Asset, items: list[Element] | None = None) -> dict:
    """人工补搜后重算并落库汇总，保证批次页/CSV 与元素页口径一致。"""
    items = items if items is not None else elements.list_elements(session, asset.id)
    summary = asset_risk.assess_summary(session, asset.id, elements=items)
    job_id = next((item.job_id for item in items if item.job_id is not None), None)
    asset_risk.store_summary(session, asset, job_id, summary)
    return summary


@router.get("/assets/{asset_id}/elements", response_class=HTMLResponse)
def element_page(
    asset_id: int,
    request: Request,
    session: Session = Depends(get_session),
):
    asset = _asset_or_404(session, asset_id)
    items = _ensure(session, asset)
    postprocess.schedule(asset.id)
    extraction = extract.load_extraction(asset.sha256) or {}
    metadata = extraction.get("metadata") or {}
    data = _summary(session, asset, items)
    return templates.TemplateResponse(
        request,
        "elements.html",
        {
            "asset": asset,
            "elements": data["elements"],
            "risk_summary": data["risk_summary"],
            "review": data["review"],
            "kind_labels": ELEMENT_KIND_LABELS,
            "search_mode": data["search_mode"],
            "search_hint": data["search_hint"],
            "search_strategy": data["search_strategy"],
            "manual_mode": data["manual_mode"],
            "suggestions": data["suggestions"],
            "paid_calls_per_element": data["paid_calls_per_element"],
            "recent_search_count": data["recent_search_count"],
            "search_hourly_limit": data["search_hourly_limit"],
            "plan": data["plan"],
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
    postprocess.schedule(asset.id)
    return _summary(session, asset, items)


@router.get("/api/assets/{asset_id}/plan")
def asset_plan(
    asset_id: int,
    session: Session = Depends(get_session),
):
    """本素材的规则版调度决策（只读；旧素材缺失时补建）。"""
    asset = _asset_or_404(session, asset_id)
    items = _ensure(session, asset)
    return _plan_for(session, asset, items)


class ElementIn(BaseModel):
    kind: str
    bbox: str
    frame_index: int = 0
    label: str = ""


class ElementSearchIn(BaseModel):
    element_ids: list[int] | None = None


class BrushIn(BaseModel):
    kind: str
    mask: str
    frame_index: int = 0
    label: str = ""


class BrushRefineIn(BaseModel):
    mask: str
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


class OfficialCheckIn(BaseModel):
    brand: str = ""
    terms: str = ""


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


def _decode_brush_mask(value: str) -> bytes:
    encoded = (value or "").strip()
    if encoded.startswith("data:"):
        if "," not in encoded:
            raise HTTPException(status_code=400, detail="画笔蒙版不是有效的 data URL")
        encoded = encoded.split(",", 1)[1]
    try:
        mask_png = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(
            status_code=400, detail="画笔蒙版不是有效的 base64 PNG"
        ) from exc
    if not mask_png:
        raise HTTPException(status_code=400, detail="画笔蒙版为空")
    if len(mask_png) > 8 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="画笔蒙版超过 8MB")
    return mask_png


@router.post("/api/assets/{asset_id}/elements/brush")
def add_brush_element(
    asset_id: int,
    payload: BrushIn,
    session: Session = Depends(get_session),
):
    """按画笔蒙版新增元素；蒙版是透明底 PNG data URL。"""
    asset = _asset_or_404(session, asset_id)
    mask_png = _decode_brush_mask(payload.mask)
    try:
        element = elements.add_brush(
            session,
            asset,
            kind=payload.kind,
            mask_png=mask_png,
            frame_index=payload.frame_index,
            label=payload.label,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"画笔新增失败：{exc}") from exc
    return elements.element_payload(session, element)


@router.post("/api/elements/{element_id}/brush")
def refine_brush_element(
    element_id: int,
    payload: BrushRefineIn,
    session: Session = Depends(get_session),
):
    """用画笔蒙版修边已有元素：更新 bbox/抠图/轮廓并重检。"""
    element = _element_or_404(session, element_id)
    mask_png = _decode_brush_mask(payload.mask)
    try:
        element = elements.refine_brush(session, element, mask_png=mask_png)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"画笔修边失败：{exc}") from exc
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
    postprocess.schedule(asset.id)
    return _summary(session, asset, items)


@router.post("/api/assets/{asset_id}/elements/search")
def search_asset_elements(
    asset_id: int,
    payload: ElementSearchIn | None = None,
    session: Session = Depends(get_session),
):
    asset = _asset_or_404(session, asset_id)
    items = elements.list_elements(session, asset.id)
    if payload is not None and payload.element_ids:
        wanted = set(payload.element_ids)
        selected = [item for item in items if item.id in wanted]
        if not selected:
            raise HTTPException(status_code=400, detail="没有匹配到要补搜的元素")
        elements.search_selected(session, selected)
        _refresh_summary(session, asset)
        return _summary(session, asset, elements.list_elements(session, asset.id))
    if elements.manual_mode():
        raise HTTPException(
            status_code=400,
            detail="manual 模式下请传入 element_ids，或在元素页勾选后补搜",
        )
    if not items or not any(item.source != "manual" for item in items):
        items = _ensure(session, asset)
    else:
        items = elements.search_all(session, asset)
    _refresh_summary(session, asset, items)
    postprocess.schedule(asset.id)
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
    asset = session.get(Asset, element.asset_id)
    if asset is not None:
        _refresh_summary(session, asset)
    session.refresh(element)
    return elements.element_payload(session, element)


@router.post("/api/elements/{element_id}/official-check")
def official_check_endpoint(
    element_id: int,
    payload: OfficialCheckIn,
    session: Session = Depends(get_session),
):
    """元素页「官网复核」：文本检索 + 页面图片 ORB；命中写入来源列表。"""
    element = _element_or_404(session, element_id)
    crop = elements.stored_path(element.crop_path) if element.crop_path else None
    if crop is None or not crop.is_file():
        raise HTTPException(status_code=400, detail="元素裁剪文件不存在，请重新拆分或检索")
    brand = official_check.normalize_brand(
        official_check.detect_brand(session, element, payload.brand)
    )
    if not brand:
        raise HTTPException(
            status_code=400,
            detail="未识别出品牌；请在「品牌」里填写（如 霸王茶姬 / CHAGEE）",
        )
    if brand not in brand_domains.BRAND_DOMAINS:
        raise HTTPException(
            status_code=400,
            detail=f"品牌「{brand}」没有收录官网域名，暂不能做文本检索",
        )
    return official_check.run(
        session,
        element,
        crop,
        brand=brand,
        terms=(payload.terms or "").strip(),
        unscoped=True,
        allow_live=settings.official_site_allow_live,
        max_pages=5,
        max_images=48,
    )


@router.post("/api/assets/{asset_id}/official-check")
def asset_official_check_endpoint(
    asset_id: int,
    payload: OfficialCheckIn,
    session: Session = Depends(get_session),
):
    """整图官网复核：用源图而不是元素裁剪做文本检索 + ORB。

    元素级复核适合单产品/logo 裁剪；合成海报的官方 KV 往往是整图，
    元素裁剪特征不足时，用整图兜底。品牌留空时从元素标签推断。
    """
    asset = _asset_or_404(session, asset_id)
    if asset.media_type != "image":
        raise HTTPException(status_code=400, detail="整图官网复核只支持图片物料")
    items = _ensure(session, asset)
    brand = official_check.normalize_brand((payload.brand or "").strip())
    if not brand:
        for item in items:
            brand = official_check.normalize_brand(
                official_check.detect_brand(session, item)
            )
            if brand:
                break
    if not brand:
        raise HTTPException(
            status_code=400,
            detail="未识别出品牌；请在「品牌」里填写（如 霸王茶姬 / CHAGEE）",
        )
    if brand not in brand_domains.BRAND_DOMAINS:
        raise HTTPException(
            status_code=400,
            detail=f"品牌「{brand}」没有收录官网域名，暂不能做文本检索",
        )
    target = official_check._primary_element(items)
    if target is None:
        raise HTTPException(status_code=400, detail="素材还没有元素，无法做整图官网复核")
    terms = (payload.terms or "").strip()
    query_override = None
    engine = "google"
    unscoped = True
    if not terms and not settings.official_site_allow_live:
        cached = official_site.cached_query_for_brand(brand)
        if cached:
            query_override = cached["query"]
            engine = cached["engine"]
            unscoped = bool(cached["unscoped"])
    result = official_check.run(
        session,
        target,
        asset.path,
        brand=brand,
        terms=terms,
        engine=engine,
        unscoped=unscoped,
        query_override=query_override,
        allow_live=settings.official_site_allow_live,
        max_pages=5,
        max_images=48,
        scope="asset",
    )
    result["asset_id"] = asset.id
    return result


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
    summary = asset_risk.assess_summary(session, asset.id, elements=items)
    review = asset_review.get_review(session, asset.id)
    review_columns = [
        asset_review.DECISION_SHORT.get(review.decision, "") if review else "",
        review.reviewer if review else "",
        asset_review.local_time(review.updated_at) if review else "",
        (review.note or "").replace("\n", " ") if review else "",
    ]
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
    summary_reasons = "；".join(summary.get("reasons") or [])
    summary_unchecked = "；".join(summary.get("unchecked") or [])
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
                summary.get("label", ""),
                summary_reasons,
                summary_unchecked,
                "是" if summary.get("complete") else "否",
                *review_columns,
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


@router.get("/api/elements/{element_id}/match-visual")
def element_match_visual(
    element_id: int,
    url: str = Query(..., min_length=8, description="命中的来源页或图片 URL"),
    session: Session = Depends(get_session),
):
    """ORB 内点连线图：元素裁剪 vs 来源页图片，用于人工复核相似性。

    来源列表存的是页面 URL，这里先抓页面、抽 og:image/`<img>`，再逐张与
    元素裁剪做 ORB 比对，取内点最多的一张画连线图。
    """
    element = _element_or_404(session, element_id)
    path = elements.stored_path(element.crop_path) if element.crop_path else None
    if path is None or not path.is_file() or not elements.allowed_path(path):
        raise HTTPException(status_code=404, detail="元素裁剪文件不存在")
    image_urls = _candidate_image_urls(url)
    query = features.query_array(path)
    if query is None:
        raise HTTPException(status_code=404, detail="元素裁剪无法读取")
    best: tuple[int, bytes] | None = None
    for image_url in image_urls[:5]:
        try:
            data = features.load_candidate(
                image_url, timeout=float(settings.orb_verify_fetch_timeout)
            )
        except Exception:
            continue
        candidate = features.candidate_array(data)
        if candidate is None:
            continue
        result = features.compare(query, candidate)
        inliers = int(result.get("inliers") or 0)
        if inliers and (best is None or inliers > best[0]):
            best = (inliers, data)
    if best is None:
        raise HTTPException(
            status_code=404, detail="来源页图片没有足够的 ORB 匹配点，无法生成连线图"
        )
    canvas = features.match_visualization(path, best[1])
    if canvas is None:
        raise HTTPException(
            status_code=404, detail="没有足够的 ORB 特征点，无法生成连线图"
        )
    import cv2

    ok, buffer = cv2.imencode(".png", canvas)
    if not ok:
        raise HTTPException(status_code=500, detail="连线图编码失败")
    return Response(
        content=buffer.tobytes(),
        media_type="image/png",
        headers={
            "Cache-Control": "public, max-age=3600",
            "X-ORB-Inliers": str(best[0]),
        },
    )


def _candidate_image_urls(url: str) -> list[str]:
    """来源页 → 页面图片列表；直接给图片 URL 时原样返回。"""
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"}:
        return []
    if parsed.path.lower().endswith((".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp")):
        return [url]
    try:
        html, final_url = fetch.fetch_text(
            url, timeout=float(settings.orb_verify_fetch_timeout)
        )
    except Exception:
        # 抓不到页面时仍尝试按图片处理，由调用方统一报错
        return [url]
    return official_site.extract_image_urls(html, final_url or url, limit=6)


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
