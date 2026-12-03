"""元素风险评级：按权利类型给出证据，而不是给元素拍一个总分。

每个元素只评它可能涉及的权利：

- 肖像权：人脸/人物（人脸落在哪个元素里，哪个元素就有肖像链）；
- 著作权：产品/背景/人物/logo/水印/装饰等视觉元素；
- 商标权：logo 与文字商标；
- 广告合规：文字里的违禁词/绝对化用语；
- 外观设计、字体：当前没有自动检测能力，如实标「未检查」。

证据链仍然只有四条来源：元素图搜、资产级 Finding（只认带 bbox 的证据）、
水印文本、授权台账。**没有 bbox 的资产级 Finding 不再广播到每个元素**，
它们由 asset_risk 汇总层消费。高/中风险必须带可点 URL（肖像、合规、授权
这类本地证据除外），否则降「待确认」。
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
from app.tools import trademark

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
UNCHECKED_LABEL = "未检查"
UNCHECKED_ACTION = "存在未检查项，建议补查或人工确认后再定级。"

DOMAIN_LABELS = {
    "stock": "版权图库",
    "free_stock": "免费图库",
    "official": "品牌官网",
    "social": "社交媒体",
    "news": "新闻网站",
    "ecommerce": "电商",
    "blog": "博客",
    "unknown": "其他/未知",
}

RIGHT_LABELS = {
    "portrait": "肖像权",
    "copyright": "著作权",
    "trademark": "商标权",
    "ad_compliance": "广告合规",
    "appearance": "外观设计",
    "font": "字体",
}
RIGHT_ORDER = ("portrait", "copyright", "trademark", "ad_compliance", "appearance", "font")

# 元素类型 → 默认适用的权利；肖像权按“是否有人脸框落在元素内”动态追加。
KIND_RIGHTS = {
    ElementKind.product.value: {"copyright", "appearance"},
    ElementKind.background.value: {"copyright"},
    ElementKind.person.value: {"portrait", "copyright"},
    ElementKind.logo.value: {"trademark", "copyright"},
    ElementKind.watermark.value: {"copyright"},
    ElementKind.decoration.value: {"copyright"},
    ElementKind.text.value: {"trademark", "ad_compliance", "font"},
    ElementKind.other.value: {"copyright"},
}
FINDING_RIGHT = {
    "copyright_image": "copyright",
    "celebrity": "portrait",
    "logo": "trademark",
    "trademark_text": "trademark",
    "ad_claim": "ad_compliance",
    "policy": "ad_compliance",
    "ai_generated": "ad_compliance",
    "bgm": "music",
}
# 元素/授权类型 → 授权台账类别（与 ledger/status.py 的 scope_type 对齐）
KIND_CATEGORY = {
    ElementKind.product.value: "copyright_image",
    ElementKind.background.value: "copyright_image",
    ElementKind.person.value: "celebrity",
    ElementKind.logo.value: "logo",
    ElementKind.watermark.value: "copyright_image",
    ElementKind.decoration.value: "copyright_image",
    ElementKind.text.value: "trademark_text",
    ElementKind.other.value: "copyright_image",
}
LICENSE_RIGHT = {
    "celebrity": "portrait",
    "copyright_image": "copyright",
    "logo": "trademark",
    "trademark_text": "trademark",
    "font": "font",
}
# 兼容旧的 Finding 挂载表；带 bbox 的证据才允许挂到元素。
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
    "ad_claim": {"text"},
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


def _center_inside(outer, inner) -> bool:
    outer = _parse_bbox(outer)
    inner = _parse_bbox(inner)
    if outer is None or inner is None:
        return False
    cx = (inner[0] + inner[2]) / 2
    cy = (inner[1] + inner[3]) / 2
    return outer[0] <= cx <= outer[2] and outer[1] <= cy <= outer[3]


def _face_intersects(element_bbox, face_bbox) -> bool:
    """人脸落在元素框内（中心点）或与元素框有明显重叠。"""
    return _center_inside(element_bbox, face_bbox) or _iou(element_bbox, face_bbox) > 0.05


def _max_level(levels: list[str]) -> str:
    valid = [level for level in levels if level in RISK_SCORES]
    if not valid:
        return "low"
    return max(valid, key=RISK_SCORES.__getitem__)


def _upgrade(level: str | None) -> str:
    if level is None:
        return "review"
    if level == "low":
        return "medium"
    if level in {"review", "medium"}:
        return "high" if level == "medium" else "medium"
    return level


def _finding_level(level: str, category: str | None = None) -> str:
    if level in {"P0", "P1"}:
        return "high"
    if level == "P2":
        return "medium"
    if category in {"copyright_image", "ad_claim", "policy"}:
        # 弱视觉相似/擦边用语不直接算低，交人工确认。
        return "review"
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
            # 品牌官网是本品牌自己发布的来源：命中只作为归属线索，不构成
            # 公开网络同图风险。与整图 finding_level 的 official-only → P3
            # 对齐：有官方命中也最多「待确认」，等授权台账/第三段上下文再升降。
            level = "review"
        elif domain == "free_stock":
            # 免费图库是真实来源线索，但免费许可不等于无风险；只定中风险，
            # 不按付费图库抬到风险最高档。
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
        elif domain == "free_stock" and match_type in {"full", "partial"}:
            detail += "；免费图库来源，免费许可仍需核对署名、肖像与商标条款"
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
    """元素级只认带 bbox 的 Finding；没有 bbox 的资产级证据交给汇总层。

    肖像权是例外：人脸框落在哪个元素里，哪个元素就有肖像链，不要求它被
    拆成「人物」。
    """
    if finding.category == "celebrity":
        kind_ok = True
    else:
        kind_ok = element.kind in FINDING_KINDS.get(finding.category, set())
    if not kind_ok:
        return False
    stamps = [ev.t_start for ev in evidences if ev.t_start is not None]
    if stamps and element.timestamp is not None:
        if min(abs(float(stamp) - float(element.timestamp)) for stamp in stamps) > 1.0:
            return False
    bboxes = [ev.bbox for ev in evidences if ev.bbox]
    if not bboxes:
        return False
    if finding.category == "celebrity":
        return any(_face_intersects(element.bbox, bbox) for bbox in bboxes)
    return any(_iou(element.bbox, bbox) > 0.05 for bbox in bboxes)


def _finding_sources(
    finding: Finding, evidences: list[Evidence], *, right: str
) -> list[dict]:
    sources = []
    for ev in evidences:
        if ev.ref_url or ev.ref_record_id or ev.clause_id:
            sources.append(
                _source(
                    ev.ref_url,
                    ev.ref_record_id or ev.clause_id,
                    domain_kind=(
                        "registry" if finding.category in {"logo", "trademark_text"} else "unknown"
                    ),
                    provider="finding",
                )
            )
        elif ev.bbox:
            sources.append(_source(None, "bbox", provider="finding", kind="bbox"))
    return sources


def _finding_chain(finding: Finding, evidences: list[Evidence]) -> dict:
    return {
        "name": finding.category,
        "level": _finding_level(finding.level, finding.category),
        "detail": finding.suggestion or finding.category,
        "sources": _dedupe_sources(_finding_sources(finding, evidences, right="")),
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


def _right_entry(
    right: str,
    *,
    state: str,
    level: str | None = None,
    detail: str = "",
    sources: list[dict] | None = None,
) -> dict:
    return {
        "right": right,
        "label": RIGHT_LABELS[right],
        "state": state,
        "level": level,
        "label_text": RISK_LABELS.get(level or "", UNCHECKED_LABEL),
        "detail": detail,
        "sources": _dedupe_sources(sources or []),
    }


def _apply_url_red_line(entry: dict) -> dict:
    """高/中风险必须带可点 URL；肖像、合规、授权这类本地证据不受此限。"""
    if entry["right"] not in {"copyright", "trademark"}:
        return entry
    if entry["level"] in {"high", "medium"} and not any(
        source.get("url") for source in entry["sources"]
    ):
        entry["level"] = "review"
        entry["label_text"] = RISK_LABELS["review"]
        entry["detail"] = (
            entry["detail"] + "；缺少可点来源 URL，按证据红线降为待确认。"
        )
    return entry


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

    applicable_findings: dict[str, list[tuple[Finding, list[Evidence]]]] = {}
    for finding in findings:
        if finding.category not in FINDING_RIGHT:
            continue
        evidences = evidence_by_finding.get(finding.id, [])
        if not _finding_applies(finding, evidences, element):
            continue
        applicable_findings.setdefault(finding.category, []).append((finding, evidences))

    portrait_findings = applicable_findings.get("celebrity", [])
    applies_portrait = element.kind == ElementKind.person.value or bool(portrait_findings)
    applies = set(KIND_RIGHTS.get(element.kind, {"copyright"}))
    if applies_portrait:
        applies.add("portrait")

    match_chain = _match_chain(matches)
    watermark_chain = _watermark_chain(element)
    rights: list[dict] = []
    chains: list[dict] = []
    reasons: list[str] = []
    sources: list[dict] = []
    license_upgraded: set[str] = set()

    for right in RIGHT_ORDER:
        if right not in applies:
            rights.append(
                _right_entry(right, state="not_applicable", detail="不适用")
            )
            continue

        if right == "portrait":
            if portrait_findings:
                level = _max_level(
                    [
                        _finding_level(finding.level, finding.category)
                        for finding, _ in portrait_findings
                    ]
                )
                detail = "；".join(
                    finding.suggestion or finding.category
                    for finding, _ in portrait_findings[:2]
                )
                right_sources: list[dict] = []
                for finding, evidences in portrait_findings:
                    right_sources.extend(
                        _finding_sources(finding, evidences, right=right)
                    )
                entry = _right_entry(
                    right, state="evidence", level=level, detail=detail, sources=right_sources
                )
            else:
                entry = _right_entry(
                    right,
                    state="unchecked",
                    detail="人物元素未检测到可识别人脸；肖像授权需人工确认。",
                )
        elif right == "copyright":
            right_sources = []
            if match_chain:
                level = match_chain["level"]
                detail = match_chain["detail"]
                right_sources.extend(match_chain.get("sources") or [])
                entry = _right_entry(
                    right, state="evidence", level=level, detail=detail, sources=right_sources
                )
            elif watermark_chain:
                entry = _right_entry(
                    right,
                    state="evidence",
                    level=watermark_chain["level"],
                    detail=watermark_chain["detail"],
                )
            elif element.search_status == "pending":
                entry = _right_entry(
                    right, state="unchecked", detail="元素级来源检索中（后台补查）。"
                )
            elif element.search_status in {
                "error",
                "unavailable",
                "off",
                "not_searched",
                "manual",
            }:
                detail = (
                    "元素待人工补搜；结果待补。"
                    if element.search_status == "manual"
                    else f"元素未检索（{element.search_status}）；结果待补。"
                )
                entry = _right_entry(
                    right,
                    state="unchecked",
                    detail=detail,
                )
            else:
                entry = _right_entry(
                    right, state="checked", level="low", detail="未命中公开来源。"
                )
        elif right == "trademark":
            pairs = applicable_findings.get("logo", []) + applicable_findings.get(
                "trademark_text", []
            )
            right_sources = []
            if pairs:
                level = _max_level(
                    [_finding_level(finding.level, finding.category) for finding, _ in pairs]
                )
                # P3 商标词默认落 low；自有品牌候选要保留待确认，不能被低风险吞掉。
                if any(
                    "自有品牌候选" in (evidence.note or "")
                    for _finding, evidences in pairs
                    for evidence in evidences
                ):
                    level = _max_level([level, "review"])
                detail = "；".join(
                    finding.suggestion or finding.category for finding, _ in pairs[:2]
                )
                for finding, evidences in pairs:
                    right_sources.extend(_finding_sources(finding, evidences, right=right))
                entry = _right_entry(
                    right, state="evidence", level=level, detail=detail, sources=right_sources
                )
            elif (
                element.kind in {ElementKind.logo.value, ElementKind.text.value}
                and element.label
                and (label_matches := trademark.match_text(element.label))
            ):
                # 元素页可能还没重跑检测（例如人工重拆后），直接用 OCR 标签
                # 查词表；单元素命中无法确认广告主身份，按待确认而非中风险。
                match = label_matches[0]
                brand = match.brand
                method = {"exact": "精确", "fuzzy": "模糊", "cjk": "中文"}.get(
                    match.method, match.method
                )
                if brand.tier == "generic":
                    entry = _right_entry(
                        right,
                        state="checked",
                        level="low",
                        detail=f"命中通用词「{match.matched_text}」，通常不构成商标风险。",
                    )
                else:
                    sources = (
                        [_source(brand.source_url, None, note=f"商标词表：{brand.mark}")]
                        if brand.source_url
                        else []
                    )
                    entry = _right_entry(
                        right,
                        state="evidence",
                        level="review",
                        detail=(
                            f"命中品牌词「{match.matched_text}」（{brand.mark}，{method}匹配）；"
                            "需确认是否广告主自有品牌，未确认前按待确认。"
                        ),
                        sources=sources,
                    )
            elif element.kind == ElementKind.logo.value:
                # 纯图形标识/词表外品牌：如实标未识别，不静默当低风险。
                entry = _right_entry(
                    right,
                    state="evidence",
                    level="review",
                    detail="标识未识别出品牌，建议人工确认是否为品牌商标。",
                )
            elif element.label:
                entry = _right_entry(
                    right, state="checked", level="low", detail="文字未命中商标词表。"
                )
            else:
                entry = _right_entry(
                    right, state="unchecked", detail="文字内容未知，未做商标核验。"
                )
        elif right == "ad_compliance":
            pairs = applicable_findings.get("ad_claim", [])
            if pairs:
                level = _max_level(
                    [_finding_level(finding.level, finding.category) for finding, _ in pairs]
                )
                detail = "；".join(
                    finding.suggestion or finding.category for finding, _ in pairs[:2]
                )
                right_sources = []
                for finding, evidences in pairs:
                    right_sources.extend(_finding_sources(finding, evidences, right=right))
                entry = _right_entry(
                    right, state="evidence", level=level, detail=detail, sources=right_sources
                )
            elif element.label or "ocr" in (element.source or ""):
                entry = _right_entry(
                    right, state="checked", level="low", detail="未命中广告合规词表。"
                )
            else:
                entry = _right_entry(
                    right, state="unchecked", detail="文字内容未知，未做合规检查。"
                )
        elif right == "appearance":
            entry = _right_entry(
                right,
                state="unchecked",
                detail="暂无外观设计/装潢自动检测能力，建议人工或专利检索。",
            )
        else:  # font
            entry = _right_entry(
                right,
                state="unchecked",
                detail="暂无字体自动识别能力，建议人工确认商用授权。",
            )

        if entry["detail"]:
            reasons.append(f"{entry['label']}：{entry['detail']}")
        rights.append(entry)

    # 授权台账：风险记录按元素类别升级对应权利
    positive_licenses, risk_licenses, review_licenses = _license_chains(
        session, element, ledger
    )
    if risk_licenses:
        license_right = LICENSE_RIGHT.get(KIND_CATEGORY.get(element.kind, "copyright_image"))
        for entry in rights:
            if entry["right"] == license_right and entry["state"] != "not_applicable":
                entry["level"] = _upgrade(entry["level"])
                entry["state"] = "evidence"
                entry["label_text"] = RISK_LABELS.get(entry["level"] or "", UNCHECKED_LABEL)
                entry["detail"] = (
                    (entry["detail"] + "；" if entry["detail"] else "")
                    + "授权台账风险："
                    + "；".join(risk_licenses)
                )
                license_upgraded.add(entry["right"])
        chains.append(
            {
                "name": "license",
                "level": "review",
                "detail": "；".join(risk_licenses),
                "sources": [],
            }
        )
    for detail in positive_licenses:
        reasons.append(f"授权台账：{detail}（需人工核对范围）")
    for detail in review_licenses:
        reasons.append(f"授权台账：{detail}")
    for detail in risk_licenses:
        reasons.append(f"授权台账：{detail}")

    # 目录里可能没有对应的权利（例如人物授权的类别映射）；此时把风险并入总级。
    license_extra = None
    if risk_licenses and not license_upgraded:
        license_extra = "review"

    for entry in rights:
        if entry["state"] == "not_applicable":
            continue
        if entry["right"] not in license_upgraded:
            _apply_url_red_line(entry)
        sources.extend(entry.get("sources") or [])

    if match_chain:
        chains.insert(0, match_chain)
    for _category, pairs in applicable_findings.items():
        for finding, evidences in pairs:
            chains.append(_finding_chain(finding, evidences))
    if watermark_chain and watermark_chain not in chains:
        chains.append(watermark_chain)

    checked_levels = [entry["level"] for entry in rights if entry.get("level")]
    unchecked = [
        entry["label"]
        for entry in rights
        if entry["state"] == "unchecked"
    ]
    level = _max_level(checked_levels) if checked_levels else None
    if license_extra:
        level = _max_level([level or "low", license_extra])
    if level is None:
        label = UNCHECKED_LABEL
        action = UNCHECKED_ACTION
        state = "unchecked"
    else:
        label = RISK_LABELS[level]
        action = RISK_ACTIONS[level]
        state = "checked"

    if not reasons:
        reasons.append("未命中公开来源，也没有可用的授权或水印线索。")

    sources = _dedupe_sources(sources)
    return {
        "level": level,
        "label": label,
        "state": state,
        "score": RISK_SCORES.get(level or "", 0),
        "rights": rights,
        "unchecked": unchecked,
        "reasons": reasons,
        "chains": chains,
        "sources": sources,
        "action": action,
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

    counts = {"high": 0, "medium": 0, "review": 0, "low": 0, "unchecked": 0}
    source_urls: set[str] = set()
    with_source = 0
    for _element, risk in items:
        key = risk["level"] or "unchecked"
        counts[key] = counts.get(key, 0) + 1
        urls = {
            source["url"]
            for source in risk.get("sources") or []
            if source.get("url")
        }
        if urls:
            with_source += 1
            source_urls.update(urls)

    checked_levels = [risk["level"] for _element, risk in items if risk.get("level")]
    level = _max_level(checked_levels) if checked_levels else None
    top_items = sorted(
        items,
        key=lambda pair: (
            RISK_SORT.get(pair[1]["level"], 9) if pair[1]["level"] else 9,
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
        f"待确认 {counts['review']} / 低 {counts['low']} / 未检查 {counts['unchecked']}。"
    ]
    if source_urls:
        reasons.append(
            f"{len(source_urls)} 个独立来源，{with_source}/{len(items)} 个元素有可点来源。"
        )
    else:
        reasons.append("没有元素命中可点来源。")

    return {
        "level": level,
        "label": RISK_LABELS.get(level or "", UNCHECKED_LABEL),
        "score": RISK_SCORES.get(level or "", 0),
        "counts": counts,
        "elements": len(items),
        "with_source": with_source,
        "unique_sources": len(source_urls),
        "top": top,
        "reasons": reasons,
        "action": RISK_ACTIONS.get(level or "", UNCHECKED_ACTION),
    }
