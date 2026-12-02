"""素材级汇总风险：元素证据只是输入，最终给一个可解释的结论。

和元素页的区别：
- 同一来源 URL 只算一次，元素再多也不放大；
- 硬规则定级，不取平均、不投票；
- 关键权利没查（整图反查未运行、人脸检测未启用等）时，结论至少「待确认」，
  不允许在“没查完”的情况下报低风险；
- 认不出品牌的 logo 会拉高到「待确认」，如实反映“未识别”；
- 结论文字由模板生成，可复现、可审计。

结果同时落一条 ``Detection(tool='asset_risk')``，供卡片、批次页和 CSV 复用，
避免每次轮询都重算 50 个素材。
"""

from __future__ import annotations

from urllib.parse import urlsplit

from sqlmodel import Session, select

from app.config import settings
from app.ledger import gate
from app.ledger import status as license_status
from app.models import (
    Asset,
    Detection,
    Element,
    ElementMatch,
    Evidence,
    Finding,
    Job,
    ReviewStatus,
    ToolCall,
)
from app.pipeline import element_risk, extract

LEVEL_ORDER = {"high": 0, "medium": 1, "review": 2, "low": 3}
LEVEL_SCORES = {"high": 3, "medium": 2, "review": 1, "low": 0}
RIGHT_PRIORITY = {
    "portrait": 0,
    "copyright": 1,
    "trademark": 2,
    "ad_compliance": 3,
    "music": 4,
}

SUMMARY_TOOL = "asset_risk"

HIGH_VERDICTS = {
    "portrait": "画面出现可识别的公众人物，肖像授权需确认后才能投放。",
    "copyright": "检测到疑似版权图库同图，建议上线前替换该素材或补充可核验授权。",
    "trademark": "检测到带注册信息的商标标识，建议核实使用授权与投放品类。",
    "ad_compliance": "文案存在高风险禁用表述，建议按平台规则修改后再投放。",
    "music": "背景音乐授权需确认后才能投放。",
}
MEDIUM_VERDICT = "发现中风险线索（来源或授权待确认），建议人工复核后再投放。"
REVIEW_VERDICT = "存在待核实的线索或未识别品牌元素，建议人工补证后再定级。"
LOW_VERDICT = "在已完成的检查范围内未发现风险证据。"
INCOMPLETE_NOTE = "结论不完整：存在未检查项。"

COVERAGE_LABELS = {
    "copyright": "著作权（整图反查）",
    "portrait": "肖像权（人脸检测）",
    "trademark": "商标权（OCR 词表）",
    "ad_compliance": "广告合规（OCR 词表）",
}
ELEMENT_UNCHECKED_LABELS = {
    "copyright": "元素级著作权",
    "trademark": "元素级商标权",
    "portrait": "元素肖像",
    "ad_compliance": "元素合规",
    "font": "字体",
}


def _max_level(levels: list[str]) -> str:
    valid = [level for level in levels if level in LEVEL_SCORES]
    if not valid:
        return "low"
    return max(valid, key=LEVEL_SCORES.__getitem__)


def _domain(url: str) -> str:
    try:
        host = urlsplit(url).hostname or ""
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def _reason_items(evidence: list[dict], limit: int = 5) -> list[dict]:
    """把证据整理成可逐条展示的依据：同一段文字只出现一次，来源合并。"""
    merged: dict[str, dict] = {}
    for item in evidence:
        detail = str(item.get("detail") or "").strip()
        if not detail:
            continue
        entry = merged.get(detail)
        if entry is None:
            entry = {
                "detail": detail,
                "level": item.get("level") or "review",
                "right": item.get("right") or "",
                "right_label": element_risk.RIGHT_LABELS.get(
                    item.get("right"), item.get("right") or ""
                ),
                "sources": [],
            }
            merged[detail] = entry
        elif LEVEL_SCORES.get(item.get("level"), 0) > LEVEL_SCORES.get(
            entry["level"], 0
        ):
            entry["level"] = item["level"]
        for source in item.get("sources") or []:
            url = str(source.get("url") or "")
            ref = str(source.get("ref") or source.get("clause_id") or "")
            key = url or ref
            if not key:
                continue
            if any((s.get("url") or s.get("ref")) == key for s in entry["sources"]):
                continue
            entry["sources"].append(
                {
                    "url": url,
                    "domain": _domain(url) if url else "",
                    "ref": ref if not url else "",
                    "provider": source.get("provider") or "",
                }
            )
    ordered = sorted(
        merged.values(),
        key=lambda item: (
            LEVEL_ORDER.get(item["level"], 9),
            RIGHT_PRIORITY.get(item["right"], 9),
        ),
    )
    for entry in ordered:
        entry["sources"] = entry["sources"][:3]
    return ordered[:limit]


def _level_at_least(level: str, floor: str) -> str:
    return level if LEVEL_SCORES.get(level, 0) >= LEVEL_SCORES.get(floor, 0) else floor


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
    grouped: dict[int, list[Evidence]] = {}
    for row in rows:
        grouped.setdefault(row.finding_id, []).append(row)
    return grouped


def _load_elements(session: Session, asset_id: int) -> list[Element]:
    return list(
        session.exec(select(Element).where(Element.asset_id == asset_id)).all()
    )


def _load_matches(
    session: Session, element_ids: list[int]
) -> dict[int, list[ElementMatch]]:
    if not element_ids:
        return {}
    rows = session.exec(
        select(ElementMatch).where(ElementMatch.element_id.in_(element_ids))
    ).all()
    grouped: dict[int, list[ElementMatch]] = {}
    for row in rows:
        grouped.setdefault(row.element_id, []).append(row)
    return grouped


def _finding_sources(finding: Finding, evidences: list[Evidence]) -> list[dict]:
    sources: list[dict] = []
    for ev in evidences:
        if ev.ref_url or ev.ref_record_id or ev.clause_id:
            sources.append(
                {
                    "url": ev.ref_url,
                    "ref": ev.ref_record_id or ev.clause_id,
                    "provider": "finding",
                }
            )
    return sources


def _finding_evidence(finding: Finding, evidences: list[Evidence]) -> dict | None:
    if finding.review_status == ReviewStatus.rejected.value:
        return None
    right = element_risk.FINDING_RIGHT.get(finding.category)
    if right is None:
        return None
    # 广告合规的词表命中是本地证据，没有 URL 也保留；其余弱线索按 finding 级别映射。
    level = element_risk._finding_level(finding.level, finding.category)
    return {
        "right": right,
        "level": level,
        "detail": finding.suggestion or finding.category,
        "sources": _finding_sources(finding, evidences),
        "key": f"finding:{finding.id}",
    }


def _element_match_evidence(
    elements: list[Element],
    matches_by_element: dict[int, list[ElementMatch]],
) -> list[dict]:
    """元素图搜命中按 URL 去重；同一 URL 取最高等级，不按元素数量放大。"""
    best: dict[str, dict] = {}
    for element in elements:
        chain = element_risk._match_chain(matches_by_element.get(element.id, []))
        if not chain:
            continue
        for source in chain.get("sources") or []:
            url = str(source.get("url") or "")
            if not url:
                continue
            current = best.get(url)
            level = chain["level"]
            if current is None or LEVEL_SCORES.get(level, 0) > LEVEL_SCORES.get(
                current["level"], 0
            ):
                best[url] = {
                    "right": "copyright",
                    "level": level,
                    "detail": (
                        f"{element_risk.ELEMENT_KIND_LABELS.get(element.kind, element.kind)}："
                        + chain["detail"]
                    ),
                    "sources": [source],
                    "key": f"match:{url}",
                }
    return list(best.values())


def _watermark_evidence(elements: list[Element]) -> list[dict]:
    items: list[dict] = []
    for element in elements:
        chain = element_risk._watermark_chain(element)
        if not chain:
            continue
        items.append(
            {
                "right": "copyright",
                "level": chain["level"],
                "detail": chain["detail"],
                "sources": [],
                "key": f"watermark:{element.id}",
            }
        )
    return items


def _coverage(
    session: Session, asset: Asset, extraction: dict
) -> dict[str, dict]:
    job_ids = [
        row
        for row in session.exec(select(Job.id).where(Job.asset_id == asset.id)).all()
        if row is not None
    ]
    tools_run: set[str] = set()
    if job_ids:
        calls = session.exec(
            select(ToolCall).where(ToolCall.job_id.in_(job_ids))
        ).all()
        tools_run = {row.tool for row in calls if row.ok}
    tools_on = bool(settings.tools_enabled)
    # mock/demo 是 fixture 回放，不是真实反查；覆盖状态如实标未检查。
    real_run = tools_on and not settings.demo_mode and (
        (settings.tools_mode or "").lower() != "mock"
    )
    ocr_status = str((extraction.get("ocr") or {}).get("status") or "")
    ocr_checked = ocr_status == "ok"
    return {
        "copyright": {
            "checked": real_run and "image_search" in tools_run,
            "note": "整图反查已完成" if "image_search" in tools_run else "图搜未运行",
        },
        "portrait": {
            "checked": real_run
            and settings.celebrity_provider != "off"
            and "celebrity" in tools_run,
            "note": "人脸检测已完成" if "celebrity" in tools_run else "人脸检测未运行",
        },
        "trademark": {
            "checked": tools_on and ocr_checked,
            "note": "OCR 词表已检查" if ocr_checked else "OCR 未运行",
        },
        "ad_compliance": {
            "checked": tools_on and ocr_checked,
            "note": "违禁词表已检查" if ocr_checked else "OCR 未运行",
        },
    }


def _unrecognized_logos(
    elements: list[Element],
    findings: list[Finding],
    evidence_by_finding: dict[int, list[Evidence]],
) -> int:
    trademark_findings = [
        finding
        for finding in findings
        if finding.category in {"logo", "trademark_text"}
    ]
    count = 0
    for element in elements:
        if element.kind != "logo":
            continue
        if element.label and "ocr" in (element.source or ""):
            continue  # OCR 读出的品牌行已验证过词表
        identified = any(
            element_risk._finding_applies(
                finding, evidence_by_finding.get(finding.id, []), element
            )
            for finding in trademark_findings
        )
        if not identified:
            count += 1
    return count


CATEGORY_RIGHT = {
    "bgm": "music",
    "copyright_image": "copyright",
    "logo": "trademark",
    "trademark_text": "trademark",
    "celebrity": "portrait",
    "font": "font",
}


def _license_right(scope_type: str | None) -> str:
    for category, right in CATEGORY_RIGHT.items():
        if license_status.covers_category(scope_type, category):
            return right
    return "copyright"


def _license_risk(session: Session, asset_id: int) -> list[tuple[str, str]]:
    ledger = gate.ledger_context(session, asset_id)
    campaign = ledger.get("campaign")
    risks: list[tuple[str, str]] = []
    for item in ledger.get("items") or []:
        record = item["record"]
        result = license_status.compute_status(record, campaign)
        if result.is_risk:
            label = gate.STATUS_LABELS.get(result.status, result.status)
            detail = f"{label}（{record.scope_type or '未标注范围'}）"
            if result.reasons:
                detail += "：" + "；".join(result.reasons)
            risks.append((_license_right(record.scope_type), detail))
    return risks


def _rights_summary(
    evidence: list[dict], coverage: dict[str, dict]
) -> list[dict]:
    rows: list[dict] = []
    for right in ("portrait", "copyright", "trademark", "ad_compliance"):
        items = [item for item in evidence if item["right"] == right]
        level = _max_level([item["level"] for item in items]) if items else None
        if items:
            state = "evidence"
        elif coverage.get(right, {}).get("checked"):
            state = "checked"
        else:
            state = "unchecked"
        details: list[str] = []
        for item in items:
            text = str(item.get("detail") or "")
            if text and text not in details:
                details.append(text)
        rows.append(
            {
                "right": right,
                "label": element_risk.RIGHT_LABELS[right],
                "state": state,
                "level": level,
                "detail": "；".join(details[:3]),
            }
        )
    music_items = [item for item in evidence if item["right"] == "music"]
    if music_items:
        rows.append(
            {
                "right": "music",
                "label": "背景音乐",
                "state": "evidence",
                "level": _max_level([item["level"] for item in music_items]),
                "detail": "；".join(item["detail"] for item in music_items[:2]),
            }
        )
    font_items = [item for item in evidence if item["right"] == "font"]
    if font_items:
        rows.append(
            {
                "right": "font",
                "label": element_risk.RIGHT_LABELS["font"],
                "state": "evidence",
                "level": _max_level([item["level"] for item in font_items]),
                "detail": "；".join(item["detail"] for item in font_items[:2]),
            }
        )
    return rows


def _verdict(level: str, evidence: list[dict], incomplete: bool) -> str:
    if level == "high":
        top = min(
            (item for item in evidence if item["level"] == "high"),
            key=lambda item: RIGHT_PRIORITY.get(item["right"], 9),
            default=None,
        )
        text = HIGH_VERDICTS.get(top["right"], MEDIUM_VERDICT) if top else MEDIUM_VERDICT
    elif level == "medium":
        text = MEDIUM_VERDICT
    elif level == "review":
        text = REVIEW_VERDICT
    else:
        text = LOW_VERDICT
    if incomplete:
        text += " " + INCOMPLETE_NOTE
    return text


def assess_summary(
    session: Session,
    asset_id: int,
    *,
    elements: list[Element] | None = None,
) -> dict:
    asset = session.get(Asset, asset_id)
    if asset is None:
        raise ValueError(f"asset {asset_id} 不存在")
    elements = elements if elements is not None else _load_elements(session, asset_id)
    findings = _load_findings(session, asset_id)
    evidence_by_finding = _load_evidence(
        session, [finding.id for finding in findings if finding.id is not None]
    )
    matches_by_element = _load_matches(
        session, [element.id for element in elements if element.id is not None]
    )
    extraction = extract.load_extraction(asset.sha256) or {}
    coverage = _coverage(session, asset, extraction)

    evidence: list[dict] = []
    for finding in findings:
        item = _finding_evidence(finding, evidence_by_finding.get(finding.id, []))
        if item is not None:
            evidence.append(item)
    finding_urls = {
        str(source.get("url") or "")
        for item in evidence
        for source in item.get("sources") or []
        if source.get("url")
    }
    evidence.extend(
        item
        for item in _element_match_evidence(elements, matches_by_element)
        if not any(
            str(source.get("url") or "") in finding_urls
            for source in item.get("sources") or []
        )
    )
    evidence.extend(_watermark_evidence(elements))

    licence_risks = _license_risk(session, asset_id)
    for right, detail in licence_risks:
        evidence.append(
            {
                "right": right,
                "level": "high",
                "detail": "授权台账风险：" + detail,
                "sources": [],
                "key": f"license:{right}:{detail[:24]}",
            }
        )

    # 元素级风险只用于计数/未检查清单和“未识别 logo”提示，不直接决定结论。
    ledger = gate.ledger_context(session, asset_id)
    element_risks: list[tuple[Element, dict]] = []
    for element in elements:
        element_risks.append(
            (
                element,
                element_risk.assess_element(
                    session,
                    element,
                    matches=matches_by_element.get(element.id, []),
                    findings=findings,
                    evidence_by_finding=evidence_by_finding,
                    ledger=ledger,
                ),
            )
        )

    checked_levels = [item["level"] for item in evidence]
    level = _max_level(checked_levels) if checked_levels else "low"

    missing = [
        COVERAGE_LABELS[key]
        for key, value in coverage.items()
        if not value["checked"]
    ]
    incomplete = bool(missing)
    if settings.tools_enabled and missing:
        level = _level_at_least(level, "review")

    unrecognized = _unrecognized_logos(elements, findings, evidence_by_finding)
    if unrecognized:
        level = _level_at_least(level, "review")

    counts = {"high": 0, "medium": 0, "review": 0, "low": 0, "unchecked": 0}
    unchecked_by_right: dict[str, int] = {}
    for _element, risk in element_risks:
        key = risk["level"] or "unchecked"
        counts[key] = counts.get(key, 0) + 1
        for _right, label in (
            (entry["right"], entry["label"])
            for entry in risk.get("rights") or []
            if entry.get("state") == "unchecked"
        ):
            unchecked_by_right[label] = unchecked_by_right.get(label, 0) + 1

    unique_urls: list[str] = []
    for item in evidence:
        for source in item.get("sources") or []:
            url = str(source.get("url") or "")
            if url and url not in unique_urls:
                unique_urls.append(url)

    reason_items = _reason_items(evidence)
    reasons = [item["detail"] for item in reason_items][:3]
    source_links: list[dict] = []
    seen_domains: set[str] = set()
    for url in unique_urls:
        domain = _domain(url)
        if not domain or domain in seen_domains:
            continue
        seen_domains.add(domain)
        source_links.append({"url": url, "domain": domain})
    unchecked: list[str] = []
    if missing:
        unchecked.extend(f"{label}未检查" for label in missing)
    if unrecognized:
        unchecked.append(f"{unrecognized} 个 logo 未识别出品牌")
    for label, count in sorted(unchecked_by_right.items()):
        unchecked.append(f"{label} {count} 个元素未检查")
    if not reasons:
        reasons = ["在已完成的检查范围内没有命中公开来源或合规线索。"]

    return {
        "level": level,
        "label": element_risk.RISK_LABELS.get(level, element_risk.UNCHECKED_LABEL),
        "score": LEVEL_SCORES.get(level, 0),
        "verdict": _verdict(level, evidence, incomplete),
        "complete": not incomplete,
        "reasons": reasons,
        "reason_items": reason_items,
        "sources": unique_urls[:5],
        "source_links": source_links[:8],
        "unique_sources": len(unique_urls),
        "evidence_count": len(evidence),
        "rights": _rights_summary(evidence, coverage),
        "coverage": coverage,
        "unchecked": unchecked,
        "capability_gaps": [
            label
            for label, needed in (
                ("外观设计", any(element.kind == "product" for element in elements)),
                ("字体", any(element.kind == "text" for element in elements)),
            )
            if needed
        ],
        "counts": counts,
        "elements": len(elements),
        "with_source": sum(
            1
            for _element, risk in element_risks
            if any(source.get("url") for source in risk.get("sources") or [])
        ),
        "top": [
            {
                "element_id": element.id,
                "kind": element.kind,
                "kind_label": element_risk.ELEMENT_KIND_LABELS.get(
                    element.kind, element.kind
                ),
                "label": element.label,
                "level": risk["level"],
                "risk_label": risk["label"],
                "reason": (risk.get("reasons") or [""])[0],
            }
            for element, risk in sorted(
                element_risks,
                key=lambda pair: (
                    LEVEL_ORDER.get(pair[1]["level"], 9)
                    if pair[1].get("level")
                    else 9,
                    pair[0].id or 0,
                ),
            )[:5]
        ],
        "action": (
            element_risk.RISK_ACTIONS.get(level, element_risk.UNCHECKED_ACTION)
            if level
            else element_risk.UNCHECKED_ACTION
        ),
    }


def store_summary(
    session: Session,
    asset: Asset,
    job_id: int | None,
    summary: dict,
) -> None:
    if asset.id is None or job_id is None:
        return
    session.add(
        Detection(
            job_id=job_id,
            asset_id=asset.id,
            tool=SUMMARY_TOOL,
            raw=summary,
        )
    )
    session.commit()


def latest_summary(session: Session, asset_id: int) -> dict | None:
    row = session.exec(
        select(Detection)
        .where(
            Detection.asset_id == asset_id,
            Detection.tool == SUMMARY_TOOL,
        )
        .order_by(Detection.id.desc())
    ).first()
    return dict(row.raw) if row is not None and row.raw else None


def latest_summaries(
    session: Session, asset_ids: list[int]
) -> dict[int, dict]:
    if not asset_ids:
        return {}
    rows = session.exec(
        select(Detection)
        .where(
            Detection.asset_id.in_(asset_ids),
            Detection.tool == SUMMARY_TOOL,
        )
        .order_by(Detection.id)
    ).all()
    latest: dict[int, dict] = {}
    for row in rows:
        if row.raw:
            latest[row.asset_id] = dict(row.raw)
    return latest
