"""官网文本通道的产品化封装：品牌识别、整图/元素复核与自动触发。

自动复核只在「图搜没有官方命中、且能从结果/标签识别出品牌」时运行：
- 品牌候选来自图搜全量结果的官网根域命中，再用标题提及占比消歧；
  竞品结果（安踏鞋返回 Nike/adidas）占比低时直接放弃，交人工兜底。
- 文本查询优先复用已录制的同品牌缓存（``cached_query_for_brand``），
  没有缓存时只有 ``OFFICIAL_SITE_ALLOW_LIVE=true`` 才联网检索。
"""

from __future__ import annotations

import logging

from sqlmodel import Session, delete, select

from app.config import settings
from app.models import Asset, Element, ElementKind, ElementMatch
from app.tools import brand_domains, official_site, serpapi

logger = logging.getLogger(__name__)

OFFICIAL_MATCH = {"same": ("full", 0.90), "partial": ("partial", 0.80)}


def detect_brand(session: Session, element: Element, raw: str = "") -> str:
    """品牌来自表单或元素/同素材标签；返回能查到官网根域的品牌名。"""
    value = (raw or "").strip()
    if value:
        found = brand_domains.find_brands(value)
        return sorted(found)[0] if found else value
    labels = session.exec(
        select(Element.label).where(Element.asset_id == element.asset_id)
    ).all()
    text = " ".join(part for part in [element.label or "", *labels] if part)
    found = brand_domains.find_brands(text)
    return sorted(found)[0] if found else ""


def normalize_brand(value: str) -> str:
    value = (value or "").strip()
    if value in brand_domains.BRAND_DOMAINS:
        return value
    found = brand_domains.find_brands(value)
    return sorted(found)[0] if found else value


def _has_official_match(session: Session, elements: list[Element]) -> bool:
    ids = [element.id for element in elements if element.id is not None]
    if not ids:
        return False
    for condition in (
        ElementMatch.provider == "official_site",
        ElementMatch.domain_kind == "official",
    ):
        row = session.exec(
            select(ElementMatch.id).where(
                ElementMatch.element_id.in_(ids), condition
            )
        ).first()
        if row is not None:
            return True
    return False


def _cached_matches(
    session: Session, asset: Asset, elements: list[Element]
) -> list[dict]:
    """优先用整图/抽帧的图搜缓存，其次退到元素已入库的 Top-N 命中。"""
    best: list[dict] = []
    seen: set[str] = set()
    paths = [asset.path, *(element.frame_path for element in elements if element.frame_path)]
    for path in paths:
        if not path or path in seen:
            continue
        seen.add(path)
        cached = serpapi.load_cached(path)
        if not cached:
            continue
        matches = cached.get("matches") or []
        if len(matches) > len(best):
            best = matches
    if best:
        return best
    ids = [element.id for element in elements if element.id is not None]
    if not ids:
        return []
    rows = session.exec(
        select(ElementMatch).where(ElementMatch.element_id.in_(ids))
    ).all()
    return [{"url": row.url, "title": row.title} for row in rows]


def _bbox_area(element: Element) -> float:
    try:
        parts = [
            float(part)
            for part in str(element.bbox or "").replace(";", ",").split(",")
        ]
    except (TypeError, ValueError):
        return 0.0
    if len(parts) != 4:
        return 0.0
    x1, y1, x2, y2 = parts
    return max(0.0, x2 - x1) * max(0.0, y2 - y1)


def _primary_element(elements: list[Element]) -> Element | None:
    foreground = [
        element
        for element in elements
        if element.kind != ElementKind.background.value
    ]
    pool = foreground or elements
    return max(pool, key=_bbox_area) if pool else None


def store_match(
    session: Session,
    element: Element,
    brand: str,
    result: dict,
    *,
    scope: str = "element",
) -> bool:
    """官网复核命中写成 ElementMatch（provider=official_site），刷新后进风险链/CSV。"""
    session.execute(
        delete(ElementMatch).where(
            ElementMatch.element_id == element.id,
            ElementMatch.provider == "official_site",
        )
    )
    level = str(result.get("level") or "none")
    best = result.get("best") or {}
    if level not in OFFICIAL_MATCH or not best:
        session.commit()
        return False
    page = str(best.get("page") or "")
    image = str(best.get("url") or "")
    url = page or image
    if not url:
        session.commit()
        return False
    match_type, similarity = OFFICIAL_MATCH[level]
    title = f"{brand} 官网"
    for page_item in result.get("pages") or []:
        if page and str(page_item.get("final_url") or "") == page:
            title = str(page_item.get("title") or title)
            break
    scope_label = "整图" if scope == "asset" else "元素"
    note = (
        f"{scope_label}官网复核（{brand}）：ORB 内点 {best.get('inliers', 0)}/"
        f"{best.get('good', 0)}（{float(best.get('ratio') or 0):.0%}），"
        f"命中图片 {image}；查询 {result.get('query') or ''}"
    )
    session.add(
        ElementMatch(
            element_id=element.id,
            provider="official_site",
            url=url,
            title=title,
            domain_kind="official",
            match_type=match_type,
            similarity=similarity,
            note=note,
        )
    )
    session.commit()
    return True


def run(
    session: Session,
    element: Element,
    image_path,
    *,
    brand: str,
    terms: str = "",
    engine: str = "google",
    unscoped: bool = True,
    allow_live: bool | None = None,
    query_override: str | None = None,
    max_pages: int = 5,
    max_images: int = 16,
    scope: str = "element",
) -> dict:
    """执行一次官网复核并把命中写回元素；返回原 search_official 结果。"""
    if allow_live is None:
        allow_live = bool(settings.official_site_allow_live)
    result = official_site.search_official(
        brand,
        image_path,
        query_terms=(terms or "").strip(),
        engine=engine,
        unscoped=unscoped,
        allow_live=allow_live,
        query_override=query_override,
        max_pages=max_pages,
        max_images=max_images,
    )
    result["element_id"] = element.id
    if scope != "element":
        result["scope"] = scope
    if result.get("error") or result.get("skipped"):
        result["persisted"] = False
        return result
    result["persisted"] = store_match(
        session, element, brand, result, scope=scope
    )
    return result


def auto_run(
    session: Session, asset: Asset, elements: list[Element]
) -> list[dict]:
    """图搜无官方命中时，自动做一次整图官网复核。

    只在 SerpAPI 回放/实搜且能识别品牌时运行；其余情况保持静默，
    元素页仍有手动「官网复核」兜底。
    """
    if not settings.official_site_auto_check:
        return []
    if asset.media_type != "image":
        return []
    if (settings.image_search_provider or "").lower() != "serpapi":
        return []
    matches = _cached_matches(session, asset, elements)
    if not matches:
        return []
    brand = brand_domains.infer_brand_from_matches(matches)
    if not brand:
        for element in elements:
            brand = normalize_brand(detect_brand(session, element))
            if brand:
                break
    brand = normalize_brand(brand)
    if brand not in brand_domains.BRAND_DOMAINS:
        return []
    if _has_official_match(session, elements):
        return []
    target = _primary_element(elements)
    if target is None:
        return []
    cached_query = official_site.cached_query_for_brand(brand)
    allow_live = bool(settings.official_site_allow_live)
    if cached_query is None and not allow_live:
        return []
    try:
        result = run(
            session,
            target,
            asset.path,
            brand=brand,
            engine=cached_query["engine"] if cached_query else "google",
            unscoped=bool(cached_query["unscoped"]) if cached_query else True,
            query_override=cached_query["query"] if cached_query else None,
            allow_live=allow_live,
            max_pages=settings.official_site_auto_max_pages,
            max_images=settings.official_site_auto_max_images,
            scope="asset",
        )
    except Exception as exc:  # noqa: BLE001 - 自动复核不能打断主流水线
        logger.warning("自动官网复核失败：%s", exc)
        return []
    return [result]
