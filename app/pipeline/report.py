"""输出层：Finding → 飞书消息卡片 JSON（card 1.0 结构，与 PROMPT.md §12 示例一致）。"""

from __future__ import annotations

from app.models import CATEGORY_LABELS, LEVEL_ORDER

LEVEL_CARD_COLORS = {"P0": "red", "P1": "orange", "P2": "yellow", "P3": "blue"}
LEVEL_LABELS = {"P0": "高风险信号", "P1": "高风险信号", "P2": "中风险信号", "P3": "提示"}
SUMMARY_COLORS = {
    "high": "red",
    "medium": "orange",
    "review": "grey",
    "low": "green",
}
SUMMARY_LABELS = {
    "high": "高风险",
    "medium": "中风险",
    "review": "待确认",
    "low": "低风险",
}
DISCLAIMER = "本结果为风险提示，不构成法律意见。"


def _ref_line(evidences: list[dict]) -> str | None:
    for ev in evidences:
        if ev.get("kind") in ("reference", "clause", "license"):
            parts = [
                p
                for p in (ev.get("ref_record_id"), ev.get("clause_id"), ev.get("ref_url"))
                if p
            ]
            if parts:
                return " · ".join(parts)
            if ev.get("note"):
                return ev["note"]
    return None


def _loc_line(evidences: list[dict]) -> str | None:
    for ev in evidences:
        if ev.get("bbox") or ev.get("t_start") is not None:
            parts = []
            if ev.get("bbox"):
                parts.append(f"bbox({ev['bbox']})")
            if ev.get("t_start") is not None:
                parts.append(f"t={ev['t_start']:.1f}s")
            if parts:
                return " ".join(parts)
    return None


def _confidence_text(confidence: float | None) -> str:
    if isinstance(confidence, (int, float)):
        return f"{confidence:.2f}"
    return "—"


def build_card(
    findings: list[dict],
    review_urls: dict[int, str],
    summary: dict | None = None,
    fallback_url: str | None = None,
    elements_url: str | None = None,
) -> dict:
    ordered = sorted(findings, key=lambda f: LEVEL_ORDER[f["level"]])
    top = ordered[0] if ordered else None

    elements: list[dict] = []
    if summary is not None:
        lines = [f"**{summary['verdict']}**"]
        for reason in (summary.get("reasons") or [])[:3]:
            lines.append(f"· {reason}")
        unchecked = summary.get("unchecked") or []
        if unchecked:
            lines.append("未检查：" + "；".join(unchecked[:3]))
        if summary.get("sources"):
            lines.append("来源：" + " · ".join(summary["sources"][:2]))
        elements.append(
            {"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(lines)}}
        )

    for finding in ordered:
        label = CATEGORY_LABELS.get(finding["category"], finding["category"])
        lines = [
            f"**{label}** · {finding['suggestion']}"
            f"（置信 {_confidence_text(finding.get('confidence'))}）"
        ]
        ref = _ref_line(finding.get("evidence", []))
        if ref:
            lines.append(f"参照物：{ref}")
        loc = _loc_line(finding.get("evidence", []))
        if loc:
            lines.append(f"位置：{loc}")
        elements.append({"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(lines)}})

    target_url = ""
    if top is not None:
        target_url = review_urls.get(top["id"]) or ""
    if not target_url:
        target_url = next(iter(review_urls.values()), "") or (fallback_url or "")
    if target_url or elements_url:
        actions = []
        if target_url:
            actions.append(
                {
                    "tag": "button",
                    "type": "primary",
                    "text": {"tag": "plain_text", "content": "查看证据链"},
                    "url": target_url,
                }
            )
        if elements_url and elements_url != target_url:
            actions.append(
                {
                    "tag": "button",
                    "type": "default",
                    "text": {"tag": "plain_text", "content": "进网站复核"},
                    "url": elements_url,
                }
            )
        elements.append({"tag": "action", "actions": actions})
    elements.append({"tag": "note", "elements": [{"tag": "plain_text", "content": DISCLAIMER}]})

    if summary is not None:
        level = summary.get("level") or "review"
        count = summary.get("evidence_count", len(ordered))
        title = (
            f"{SUMMARY_LABELS.get(level, '待确认')} · "
            f"{count} 条证据 | {summary.get('verdict', '')[:40]}"
        )
        return {
            "config": {"wide_screen_mode": True},
            "header": {
                "template": SUMMARY_COLORS.get(level, "grey"),
                "title": {"tag": "plain_text", "content": title},
            },
            "elements": elements,
        }

    if top is None:
        title = "通过 · 未发现风险信号"
    else:
        label = LEVEL_LABELS.get(top["level"], "风险信号")
        title = f"{top['level']} · {label} | {len(ordered)} 条信号"
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": LEVEL_CARD_COLORS.get(top["level"] if top else "P3", "blue"),
            "title": {"tag": "plain_text", "content": title},
        },
        "elements": elements,
    }
