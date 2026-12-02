"""素材级人工复核：审核员逐项确认，再给出最终定级。

``asset_risk`` 只回答「机器查到了什么」；审核员要的是「哪些项要我看、
看完怎么定级」。本模块把汇总结论里的未检查项、能力边界和风险权利项
转成确认清单（items），并把人工定级落 ``AssetReview``。

约定：
- 人工定级覆盖展示层的最终结论，但系统结论仍保留，二者不一致时如实展示；
- 清单项状态只有待确认 / 已核实 / 不适用，逐项可回溯；
- 定级低于系统结论、或仍有待确认项却选「低风险」时，必须写备注。
"""

from __future__ import annotations

from datetime import UTC
from hashlib import sha1

from sqlmodel import Session, select

from app.models import AssetReview, utcnow
from app.pipeline import asset_risk

DECISION_LABELS = {
    "high": "高风险 · 不建议投放",
    "medium": "中风险 · 需补证/修改",
    "low": "低风险 · 可投放",
    "review": "待确认 · 无法判定",
}
DECISION_SHORT = {
    "high": "高风险",
    "medium": "中风险",
    "low": "低风险",
    "review": "待确认",
}
DECISION_SCORES = {"high": 3, "medium": 2, "review": 1, "low": 0}
ITEM_STATES = {"open": "待确认", "ok": "已核实", "na": "不适用"}
RISK_STATES = {"high", "medium", "review"}
MAX_ITEMS = 40
MAX_ITEM_LABEL = 240
MAX_NOTE = 2000
MAX_REVIEWER = 40
MIN_NOTE_FOR_LOWERING = 4


def _right_label(right: dict) -> str:
    return str(right.get("label") or right.get("right") or "权利项")


def build_items(summary: dict) -> list[dict]:
    """从汇总结论生成审核员要确认的清单。

    - 有证据但级别到「待确认/中/高」的权利项：确认授权或同一素材；
    - 未检查的权利项：确认是否接受当前检查范围；
    - 其余未检查项（未识别 logo、元素级未检查）：确认是否补查；
    - 能力边界（外观设计/字体）：请人工判断。
    """
    items: list[dict] = []
    seen: set[str] = set()

    def add(key: str, label: str) -> None:
        text = " ".join(str(label or "").split())
        if not text or key in seen:
            return
        seen.add(key)
        items.append({"key": key, "label": text[:MAX_ITEM_LABEL], "state": "open"})

    coverage_labels = tuple(asset_risk.COVERAGE_LABELS.values())
    for right in summary.get("rights") or []:
        key = f"right:{right.get('right') or ''}"
        label = _right_label(right)
        state = right.get("state")
        level = right.get("level")
        if state == "unchecked":
            add(key, f"{label}未检查：确认是否接受当前检查范围，或补充检查。")
        elif level in RISK_STATES:
            detail = str(right.get("detail") or "").strip()
            text = f"{label}：{detail}" if detail else f"{label}存在待核实线索"
            add(key, f"{text} 请确认是否已获授权、是否为同一素材。")

    for text in summary.get("unchecked") or []:
        text = str(text or "").strip()
        if not text or text.startswith(coverage_labels):
            continue  # 权利级未检查已由上面生成，避免重复
        key = "unchecked:" + sha1(text.encode("utf-8")).hexdigest()[:10]
        add(key, f"{text}：确认是否需要补查。")

    for gap in summary.get("capability_gaps") or []:
        # 未检查项里已经点了这个能力（如「字体 2 个元素未检查」）时不再重复
        if any(str(gap) in str(item.get("label") or "") for item in items):
            continue
        add(f"gap:{gap}", f"{gap}暂无自动检测能力，请人工判断。")

    return items[:MAX_ITEMS]


def normalize_items(items: list | None) -> list[dict]:
    """校验前端提交的清单；未知状态按待确认处理。"""
    merged: list[dict] = []
    seen: set[str] = set()
    for item in items or []:
        if not isinstance(item, dict):
            continue
        key = str(item.get("key") or "").strip()
        if not key or key in seen:
            continue
        state = str(item.get("state") or "open")
        if state not in ITEM_STATES:
            state = "open"
        label = " ".join(str(item.get("label") or "").split())[:MAX_ITEM_LABEL]
        seen.add(key)
        merged.append({"key": key, "label": label, "state": state})
        if len(merged) >= MAX_ITEMS:
            break
    return merged


def merge_items(summary: dict, stored: list | None) -> list[dict]:
    """以当前结论重新生成问题，保留同一 key 的确认状态。"""
    saved = {
        str(item.get("key")): item
        for item in stored or []
        if isinstance(item, dict) and item.get("key")
    }
    items = build_items(summary)
    for item in items:
        old = saved.get(item["key"])
        if not old:
            continue
        state = str(old.get("state") or "open")
        if state in ITEM_STATES:
            item["state"] = state
    return items


def unresolved(items: list[dict]) -> int:
    return sum(1 for item in items if item.get("state", "open") == "open")


def local_time(value) -> str:
    """CSV 用本地时间；库里存 UTC，避免审核员看到 8 小时时差。"""
    if value is None:
        return ""
    if getattr(value, "tzinfo", None) is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone().strftime("%Y-%m-%d %H:%M")


def get_review(session: Session, asset_id: int) -> AssetReview | None:
    return session.exec(
        select(AssetReview).where(AssetReview.asset_id == asset_id)
    ).first()


def latest_reviews(
    session: Session, asset_ids: list[int]
) -> dict[int, AssetReview]:
    if not asset_ids:
        return {}
    rows = session.exec(
        select(AssetReview).where(AssetReview.asset_id.in_(asset_ids))
    ).all()
    return {row.asset_id: row for row in rows}


def payload(review: AssetReview | None, summary: dict) -> dict:
    items = merge_items(summary, review.items if review else None)
    decision = review.decision if review else None
    return {
        "decision": decision,
        "decision_label": DECISION_LABELS.get(decision or ""),
        "decision_short": DECISION_SHORT.get(decision or ""),
        "reviewer": review.reviewer if review else "",
        "note": review.note if review else "",
        "items": items,
        "unresolved": unresolved(items),
        "updated_at": review.updated_at.isoformat() if review else None,
        "system_level": summary.get("level"),
        "system_label": summary.get("label"),
        "reviewed_system_level": review.system_level if review else None,
        "stale": bool(
            review and review.system_level != (summary.get("level") or "")
        ),
    }


def save_review(
    session: Session,
    asset_id: int,
    *,
    decision: str,
    reviewer: str,
    note: str,
    items: list[dict],
    system_level: str,
) -> AssetReview:
    review = get_review(session, asset_id)
    now = utcnow()
    if review is None:
        review = AssetReview(asset_id=asset_id, created_at=now)
    review.decision = decision
    review.reviewer = reviewer
    review.note = note
    review.items = items
    review.system_level = system_level
    review.updated_at = now
    session.add(review)
    session.commit()
    session.refresh(review)
    return review


def delete_review(session: Session, asset_id: int) -> bool:
    review = get_review(session, asset_id)
    if review is None:
        return False
    session.delete(review)
    session.commit()
    return True


def validate(
    *,
    decision: str,
    reviewer: str,
    note: str,
    items: list[dict],
    summary_level: str,
) -> None:
    """人工定级的审核规则；不满足时由调用方转成 400。"""
    if decision not in DECISION_LABELS:
        raise ValueError("人工定级只能是 高/中/低/待确认 之一")
    if not reviewer:
        raise ValueError("请填写审核人（姓名或工号）")
    pending = unresolved(items)
    if decision == "low" and pending and len(note) < MIN_NOTE_FOR_LOWERING:
        raise ValueError(
            f"还有 {pending} 项待确认；选「低风险/可投放」前请逐项确认，"
            "或在备注里写明依据。"
        )
    if (
        DECISION_SCORES[decision] < DECISION_SCORES.get(summary_level, 0)
        and len(note) < MIN_NOTE_FOR_LOWERING
    ):
        raise ValueError("人工定级低于系统结论，请在备注里写明依据。")
