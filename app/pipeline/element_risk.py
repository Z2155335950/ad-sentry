"""元素风险评级：多元素、多链路证据合成。

单个元素的风险不是按“产品/背景/文字”拍脑袋，而是把四条链路合在一起：

1. 图搜链路：该元素自己的来源命中（域名类型、match_type、相似度）；
2. 类型链路：同位置的 logo / 人物 / 商标 / 政策 Finding；
3. 水印链路：OCR 识别出的图库水印文本；
4. 授权链路：素材挂接的授权记录状态（过期 / 地域不符 / 范围不符会升级）。

高/中风险必须至少有一条可点来源 URL；没有来源的图库水印线索标为“待确认”，
不硬凑高风险。资产级汇总取元素最高等级，并按来源 URL 去重。
"""

from __future__ import annotations

import re

from sqlmodel import Session, select

from app.config import settings
from app.ledger import gate
from app.ledger import status as license_status
from app.models import (
    ELEMENT_KIND_LABELS,
    Element,
    ElementKind,
    ElementMatch,
    Evidence,
    Finding,
    LicenseStatus,
)

STOCK_WATERMARK_RE = re.compile(
    r"(getty|shutterstock|视觉中国|vcg|adobe\s*stock|istock|dreamstime|123rf|"
    r"alamy|depositphotos|©|copyright)",
    re.IGNORECASE,
)
AI_WATERMARK_RE = re.compile(
    r"(ai\s*生成|ai[- ]?generated|midjourney|stable\s*diffusion|豆包)", re.IGNORECASE
)

RISK_LABELS = {
    "high": "高",
    "medium": "中",
    "review": "待确认",
    "low": "低",
}
RISK_SCORES = {"high": 3, "medium": 2, "review": 1, "low": 0}
RISK_SORT = {"high": 0, "medium": 1, "review": 2, "low": 3}
RISK_ACTIONS = {
    "high": "建议上线前替换该元素，或补充可核验的授权。",
    "medium": "建议人工确认来源与授权范围，再决定是否上线。",
    "review": "存在相似线索待核验，或缺可点来源/授权信息，建议人工补证后再定级。",
    "low": "未发现明确公开来源，保留记录即可。",
}
DOMAIN_LABELS = {
    "stock": "版权图库",
    "official": "品牌官网",
    "social": "社交媒体",
    "news": "新闻网站",
    "ecommerce": "电商",
    "blog": "博客",
    "unknown": "其他/未知",
}
KIND_CATEGORY = {
    ElementKind.product.value: "copyright_image",
    ElementKind.background.value: "copyright_image",
    ElementKind.person.value: "celebrity",
    ElementKind.logo.value: "logo",
    ElementKind.watermark.value: "copyright_image",
    ElementKind.decoration.value: "copyright_image",
    ElementKind.text.value: "copyright_image",
    ElementKind.other.value: "copyright_image",
}
FINDING_KINDS = {
    "logo": {"logo"},
    "celebrity": {"person"},
    "trademark_text": {"text", "logo"},
    "copyright_image": {
        "product",
        "background",
        "person",
        "logo",
        "watermark",
        "decoration",
        "text",
        "other",
    },
    "policy": {"text", "watermark"},
    "ai_generated": {"watermark", "person"},
}


def _parse_bbox(value) -> tuple[float, float, float, float] | None:
    if value is None:
        return None
    try:
        parts = [float(part) for part in str(value).replace(";", ",").split(",")]
    except (TypeError, ValueError):
        return None
    if len(parts) != 4:
        return None
    x1, y1, x2, y2 = parts
    x1, x2 = sorted((x1, x2))
    y1, y2 = sorted((y1, y2))
    return (max(0.0, x1), max(0.0, y1), min(1.0, x2), min(1.0, y2))


def _iou(left, right) -> float:
    left = _parse_bbox(left)
    right = _parse_bbox(right)
    if left is None or right is None:
        return 0.0
    x1 = max(left[0], right[0])
    y1 = max(left[1], right[1])
    x2 = min(left[2], right[2])
    y2 = min(left[3], right[3])
    if x2 <= x1 or y2 <= y1:
        return 0.0
    intersection = (x2 - x1) * (y2 - y1)
    union = (
        (left[2] - left[0]) * (left[3] - left[1])
        + (right[2] - right[0]) * (right[3] - right[1])
        - intersection
    )
    return intersection / union if union > 0 else 0.0


def _max_level(levels: list[str]) -> str:
    valid = [level for level in levels if level in RISK_SCORES]
    if not valid:
        return "low"
    return max(valid, key=RISK_SCORES.__getitem__)


def _upgrade(level: str) -> str:
    if level == "low":
        return "medium"
    if level in {"review", "medium"}:
        return "high" if level == "medium" else "medium"
    return level


def _finding_level(level: str) -> str:
    if level in {"P0", "P1"}:
        return "high"
    if level == "P2":
        return "medium"
    return "low"


def _source(url: str | None, ref: str | None, **extra) -> dict:
    payload = {"url": url or None, "ref": ref or None}
    payload.update(extra)
    return payload


def _dedupe_sources(sources: list[dict]) -> list[dict]:
    seen: set[tuple[str, str]] = set()
    result: list[dict] = []
    for item in sources:
        key = (str(item.get("url") or ""), str(item.get("ref") or ""))
        if key in seen:
            continue
        seen.add(key)
        result.append(item)
    return result


def _match_chain(matches: list[ElementMatch]) -> dict | None:
    if not matches:
        return None
    best_level = "low"
    best_detail = ""
    sources: list[dict] = []
    for match in matches:
        url = (match.url or "").strip()
        if not url:
            continue
        similarity = match.similarity
        if similarity is None:
            similarity = 0.0
        domain = match.domain_kind or "unknown"
        match_type = (match.match_type or "").lower()
        if domain == "stock":
            if (
                match_type in {"full", "partial"}
                and similarity >= settings.element_high_stock_similarity
            ):
                level = "high"
            elif match_type == "page" or similarity >= settings.element_medium_similarity:
                level = "medium"
            elif match_type in {"similar", "visually_similar"}:
                level = "review"
            else:
                level = "low"
        elif domain == "official":
            # 品牌官网是本品牌自己发布的来源：不按「公开网络同图」判高风险，
            # 只提示确认是否为本品牌授权素材。
            if (
                match_type in {"full", "partial", "page", "similar", "visually_similar"}
                and similarity >= settings.element_medium_similarity
            ):
                level = "medium"
            elif match_type in {"similar", "visually_similar"}:
                level = "review"
            else:
                level = "low"
        else:
            # 非图库、非品牌官网：公开网络同图只是「来源线索」，不直接判高；
            # 像素级同图（full/partial）与页面命中都落中风险，交人工确认授权。
            if (
                match_type in {"full", "partial", "page", "similar", "visually_similar"}
                and similarity >= settings.element_medium_similarity
            ):
                level = "medium"
            elif match_type in {"similar", "visually_similar"}:
                level = "review"
            else:
                level = "low"
        detail = (
            f"{DOMAIN_LABELS.get(domain, domain)}命中「{match.title or url}」"
            f"（{match_type or '匹配'}，相似度 {similarity:.2f}）"
        )
        if match_type in {"similar", "visually_similar"}:
            detail += "；仅视觉相似，未做同图核验，建议人工核验或开启 ORB"
        elif domain not in {"stock", "official"} and match_type in {"full", "partial"}:
            detail += "；公开网络同图，需确认是否为授权来源"
        if match.note:
            detail += f"；{match.note}"
        if domain == "official":
            detail += "；来源为品牌官网，确认是否为本品牌授权素材"
        sources.append(
            _source(
                url,
                match.title,
                domain_kind=domain,
                similarity=round(float(similarity), 3) if similarity is not None else None,
                provider=match.provider,
                match_type=match.match_type,
            )
        )
        if RISK_SCORES[level] > RISK_SCORES[best_level]:
            best_level = level
            best_detail = detail
    if not sources:
        return None
    return {
        "name": "image_search",
        "level": best_level,
        "detail": best_detail or sources[0].get("ref") or "图搜命中",
        "sources": sources,
    }


def _finding_applies(
    finding: Finding, evidences: list[Evidence], element: Element
) -> bool:
    if element.kind not in FINDING_KINDS.get(finding.category, set()):
        return False
    stamps = [ev.t_start for ev in evidences if ev.t_start is not None]
    if stamps and element.timestamp is not None:
        if min(abs(float(stamp) - float(element.timestamp)) for stamp in stamps) > 1.0:
            return False
    bboxes = [ev.bbox for ev in evidences if ev.bbox]
    if bboxes:
        return any(_iou(element.bbox, bbox) > 0.05 for bbox in bboxes)
    return True


def _finding_chain(finding: Finding, evidences: list[Evidence]) -> dict:
    sources = []
    for ev in evidences:
        if ev.ref_url or ev.ref_record_id or ev.clause_id:
            sources.append(
                _source(
                    ev.ref_url,
                    ev.ref_record_id or ev.clause_id,
                    domain_kind=(
                        "registry"
                        if finding.category in {"logo", "trademark_text"}
                        else "unknown"
                    ),
                    provider="finding",
                )
            )
    level = _finding_level(finding.level)
    if finding.category == "copyright_image" and finding.level == "P3":
        # 整图只有 visually similar 的弱线索：P3 不直接算低，按「待确认」交给人工。
        level = "review"
    return {
        "name": finding.category,
        "level": level,
        "detail": finding.suggestion or finding.category,
        "sources": _dedupe_sources(sources),
    }


def _watermark_chain(element: Element) -> dict | None:
    if element.kind != ElementKind.watermark.value:
        return None
    text = element.label or element.search_note or "水印"
    if STOCK_WATERMARK_RE.search(text):
        return {
            "name": "watermark",
            "level": "review",
            "detail": f"检测到疑似图库/版权水印「{text}」，但未定位来源 URL，需人工补证。",
            "sources": [],
        }
    if AI_WATERMARK_RE.search(text):
        return {
            "name": "watermark",
            "level": "low",
            "detail": f"检测到 AI 生成水印「{text}」，属于平台标注提示，不按版权高风险处理。",
            "sources": [],
        }
    return {
        "name": "watermark",
        "level": "review",
        "detail": f"检测到水印文本「{text}」，来源待人工确认。",
        "sources": [],
    }


def _license_chains(
    session: Session, element: Element, ledger: dict
) -> tuple[list[str], list[str], list[str]]:
    category = KIND_CATEGORY.get(element.kind, "copyright_image")
    campaign = ledger.get("campaign")
    positive: list[str] = []
    risks: list[str] = []
    reviews: list[str] = []
    for item in ledger.get("items") or []:
        record = item["record"]
        result = license_status.compute_status(record, campaign, category=category)
        label = gate.STATUS_LABELS.get(result.status, result.status)
        detail = f"{label}（{record.scope_type or '未标注范围'}）"
        if result.reasons:
            detail += "：" + "；".join(result.reasons)
        if result.is_risk:
            risks.append(detail)
        elif result.status == LicenseStatus.needs_review.value:
            reviews.append(detail)
        else:
            positive.append(detail)
    return positive, risks, reviews


def _load_findings(session: Session, asset_id: int) -> list[Finding]:
    return list(
        session.exec(select(Finding).where(Finding.asset_id == asset_id)).all()
    )


def _load_evidence(session: Session, finding_ids: list[int]) -> dict[int, list[Evidence]]:
    if not finding_ids:
        return {}
    rows = session.exec(
        select(Evidence).where(Evidence.finding_id.in_(finding_ids))
    ).all()
    result: dict[int, list[Evidence]] = {}
    for row in rows:
        result.setdefault(row.finding_id, []).append(row)
    return result


def _load_matches(session: Session, element_ids: list[int]) -> dict[int, list[ElementMatch]]:
    if not element_ids:
        return {}
    rows = session.exec(
        select(ElementMatch).where(ElementMatch.element_id.in_(element_ids))
    ).all()
    result: dict[int, list[ElementMatch]] = {}
    for row in rows:
        result.setdefault(row.element_id, []).append(row)
    return result


def assess_element(
    session: Session,
    element: Element,
    *,
    matches: list[ElementMatch] | None = None,
    findings: list[Finding] | None = None,
    evidence_by_finding: dict[int, list[Evidence]] | None = None,
    ledger: dict | None = None,
) -> dict:
    matches = (
        matches
        if matches is not None
        else list(
            session.exec(
                select(ElementMatch).where(ElementMatch.element_id == element.id)
            ).all()
        )
    )
    findings = findings if findings is not None else _load_findings(session, element.asset_id)
    if evidence_by_finding is None:
        evidence_by_finding = _load_evidence(
            session, [finding.id for finding in findings if finding.id is not None]
        )
    ledger = ledger if ledger is not None else gate.ledger_context(session, element.asset_id)

    chains: list[dict] = []
    reasons: list[str] = []
    sources: list[dict] = []
    levels: list[str] = []

    match_chain = _match_chain(matches)
    if match_chain:
        chains.append(match_chain)
        levels.append(match_chain["level"])
        reasons.append(match_chain["detail"])
        sources.extend(match_chain.get("sources") or [])

    for finding in findings:
        if finding.category not in FINDING_KINDS:
            continue
        evidences = evidence_by_finding.get(finding.id, [])
        if not _finding_applies(finding, evidences, element):
            continue
        chain = _finding_chain(finding, evidences)
        chains.append(chain)
        levels.append(chain["level"])
        reasons.append(f"{finding.category}：{chain['detail']}")
        sources.extend(chain.get("sources") or [])

    watermark_chain = _watermark_chain(element)
    if watermark_chain:
        chains.append(watermark_chain)
        levels.append(watermark_chain["level"])
        reasons.append(watermark_chain["detail"])

    positive_licenses, risk_licenses, review_licenses = _license_chains(
        session, element, ledger
    )
    for detail in positive_licenses:
        reasons.append(f"授权台账：{detail}（需人工核对范围）")
    for detail in review_licenses:
        reasons.append(f"授权台账：{detail}")
    license_upgrade = bool(risk_licenses)
    for detail in risk_licenses:
        reasons.append(f"授权台账：{detail}")
    if license_upgrade:
        chains.append(
            {
                "name": "license",
                "level": "review",
                "detail": "；".join(risk_licenses),
                "sources": [],
            }
        )

    level = _max_level(levels)
    if license_upgrade:
        level = _upgrade(level)
    if not reasons:
        reasons.append("未命中公开来源，也没有可用的授权或水印线索。")

    sources = _dedupe_sources(sources)
    if level in {"high", "medium"} and not any(item.get("url") for item in sources):
        level = "review"
        reasons.append("高风险/中风险缺少可点来源 URL，按证据红线降为待确认。")

    return {
        "level": level,
        "label": RISK_LABELS[level],
        "score": RISK_SCORES[level],
        "reasons": reasons,
        "chains": chains,
        "sources": sources,
        "action": RISK_ACTIONS[level],
    }


def assess_asset(
    session: Session,
    asset_id: int,
    elements: list[Element] | None = None,
) -> dict:
    if elements is None:
        elements = list(
            session.exec(select(Element).where(Element.asset_id == asset_id)).all()
        )
    findings = _load_findings(session, asset_id)
    evidence_by_finding = _load_evidence(
        session, [finding.id for finding in findings if finding.id is not None]
    )
    ledger = gate.ledger_context(session, asset_id)
    matches_by_element = _load_matches(
        session, [element.id for element in elements if element.id is not None]
    )

    items: list[tuple[Element, dict]] = []
    for element in elements:
        risk = assess_element(
            session,
            element,
            matches=matches_by_element.get(element.id, []),
            findings=findings,
            evidence_by_finding=evidence_by_finding,
            ledger=ledger,
        )
        items.append((element, risk))

    counts = {"high": 0, "medium": 0, "review": 0, "low": 0}
    source_urls: set[str] = set()
    with_source = 0
    for _element, risk in items:
        counts[risk["level"]] = counts.get(risk["level"], 0) + 1
        urls = {
            source["url"]
            for source in risk.get("sources") or []
            if source.get("url")
        }
        if urls:
            with_source += 1
            source_urls.update(urls)

    level = _max_level([risk["level"] for _element, risk in items])
    top_items = sorted(
        items,
        key=lambda pair: (
            RISK_SORT.get(pair[1]["level"], 9),
            -(pair[1].get("score") or 0),
            pair[0].id or 0,
        ),
    )[:5]
    top = [
        {
            "element_id": element.id,
            "kind": element.kind,
            "kind_label": ELEMENT_KIND_LABELS.get(element.kind, element.kind),
            "label": element.label,
            "level": risk["level"],
            "risk_label": risk["label"],
            "reason": (risk.get("reasons") or [""])[0],
        }
        for element, risk in top_items
    ]
    reasons = [
        f"{len(items)} 个元素：高 {counts['high']} / 中 {counts['medium']} / "
        f"待确认 {counts['review']} / 低 {counts['low']}。"
    ]
    if source_urls:
        reasons.append(
            f"{len(source_urls)} 个独立来源，{with_source}/{len(items)} 个元素有可点来源。"
        )
    else:
        reasons.append("没有元素命中可点来源。")

    return {
        "level": level,
        "label": RISK_LABELS[level],
        "score": RISK_SCORES[level],
        "counts": counts,
        "elements": len(items),
        "with_source": with_source,
        "unique_sources": len(source_urls),
        "top": top,
        "reasons": reasons,
        "action": RISK_ACTIONS[level],
    }
