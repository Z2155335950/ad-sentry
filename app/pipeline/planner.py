"""每张素材的规则版调度计划（无 LLM）。

Planner 在元素检索前回答三个问题，并把答案落成可复现的决策日志：

- 这张素材的图搜是本地、样例回放还是按次计费？
- 整图反查是否已经足够定高，元素补搜还有没有增量？
- 本小时额度还剩多少，最多自动补搜几个元素？

规则只读配置、素材和已有信号，不发起网络请求；同一输入必然得到同一计划，
因此演示、评测和证据链都能复现。人工补搜不受计划限制，仍由审核员显式触发。
"""

from __future__ import annotations

from sqlmodel import Session, select

from app.config import settings
from app.models import Asset, AssetPlan, Element, Finding, utcnow
from app.tools import base, websearch

STRATEGIES = {"manual", "fast", "element"}


def _strategy() -> str:
    strategy = (settings.element_search_strategy or "").strip().lower()
    return strategy if strategy in STRATEGIES else "manual"


def _quota(provider: str) -> dict:
    if provider != "serpapi":
        return {
            "provider": provider,
            "limit": None,
            "used_last_hour": 0,
            "remaining": None,
        }
    limit = max(0, int(settings.serpapi_hourly_limit or 0))
    used = max(0, int(websearch.recent_search_count()))
    return {
        "provider": provider,
        "limit": limit,
        "used_last_hour": used,
        "remaining": max(0, limit - used),
    }


def _whole_level(signals: list[dict] | None) -> str | None:
    """整图反查信号里的最高等级；只认 image_search / copyright_image。"""
    levels: list[str] = []
    for signal in signals or []:
        if signal.get("tool") != "image_search" and signal.get("category") != "copyright_image":
            continue
        level = str(signal.get("level") or "").upper()
        if level:
            levels.append(level)
    for level in ("P0", "P1", "P2", "P3"):
        if level in levels:
            return level
    return None


def _findings_signals(session: Session, asset: Asset) -> list[dict]:
    """从已落库的 Finding 还原整图等级，供页面按需补建计划。"""
    rows = session.exec(select(Finding).where(Finding.asset_id == asset.id)).all()
    return [
        {"tool": "image_search", "category": row.category, "level": row.level}
        for row in rows
        if row.category == "copyright_image"
    ]


def build(
    session: Session,
    asset: Asset,
    job_id: int | None,
    signals: list[dict] | None,
    elements: list[Element],
) -> dict:
    """生成确定性计划；不写库，由调用方决定是否 ``save``。"""
    from app.pipeline import elements as elements_module

    mode = elements_module.element_search_mode()
    provider = base.image_search_provider()
    live = mode == "live"
    cache_replay = live and provider == "serpapi" and bool(settings.serpapi_cache_only)
    paid = live and not cache_replay
    strategy = _strategy() if live else "element"
    if mode in {"off", "unavailable"}:
        strategy = "off"

    quota = _quota(provider)
    whole = _whole_level(signals if signals is not None else _findings_signals(session, asset))
    candidates = elements_module.search_candidates(elements)
    exact_whole = websearch.exact_pass_enabled("whole")
    exact_element = websearch.exact_pass_enabled("element")

    reasons: list[dict] = [
        {
            "rule": "provider",
            "detail": (
                f"provider={provider}，元素检索模式={mode}"
                + ("（样例回放，不消耗额度）" if cache_replay else "")
                + ("（按次计费）" if paid else "")
            ),
        }
    ]
    skip_paid = False
    max_targets = 0

    if strategy == "off":
        reasons.append(
            {
                "rule": "unavailable",
                "detail": "图搜 provider 未启用或未配置，本素材不发起元素检索。",
            }
        )
    elif not live:
        max_targets = len(elements)
        reasons.append(
            {
                "rule": "offline",
                "detail": "当前为本地/离线图搜，不消耗外部额度；元素按全量本地检索。",
            }
        )
    elif paid and whole == "P0":
        skip_paid = True
        reasons.append(
            {
                "rule": "whole_high",
                "detail": (
                    "整图已命中图库同图（高风险），元素补搜不再改变素材级结论，"
                    "暂停自动付费补搜。"
                ),
            }
        )
    elif strategy == "manual":
        reasons.append(
            {
                "rule": "manual_mode",
                "detail": "省额度模式：整图反查与本地归属自动，外部元素补搜由人工确认。",
            }
        )
    elif strategy == "fast":
        cap = max(0, int(settings.element_fast_targeted or 0))
        if paid and quota["remaining"] is not None:
            cap = min(cap, quota["remaining"])
        max_targets = min(cap, len(candidates))
        reasons.append(
            {
                "rule": "fast_mode",
                "detail": f"快速模式最多自动补搜 {max_targets} 个关键元素。",
            }
        )
        if paid and quota["remaining"] is not None:
            reasons.append(
                {
                    "rule": "quota",
                    "detail": (
                        f"最近一小时已发起 {quota['used_last_hour']} 次 SerpAPI 搜索，"
                        f"剩余 {quota['remaining']} 次；本素材自动补搜上限已按余额收紧。"
                    ),
                }
            )
    else:  # element
        max_targets = len(elements)
        if paid and quota["remaining"] is not None and quota["remaining"] < max_targets:
            reasons.append(
                {
                    "rule": "quota",
                    "detail": (
                        f"最近一小时已发起 {quota['used_last_hour']} 次 SerpAPI 搜索，"
                        f"剩余 {quota['remaining']} 次；本素材只自动检索前 "
                        f"{quota['remaining']} 个元素。"
                    ),
                }
            )
            max_targets = quota["remaining"]
        reasons.append(
            {
                "rule": "element_mode",
                "detail": f"逐元素检索：计划检索 {max_targets}/{len(elements)} 个元素。",
            }
        )

    if live and whole == "P2" and not skip_paid:
        reasons.append(
            {
                "rule": "whole_medium",
                "detail": (
                    "整图命中公开网络同图（中风险线索），元素补搜可帮助确认来源；"
                    "结论仍以授权核对为准。"
                ),
            }
        )
    if not candidates:
        reasons.append(
            {
                "rule": "no_candidates",
                "detail": "没有符合补搜条件的关键元素（产品/人物/logo 且面积在限值内）。",
            }
        )
    if live and provider == "serpapi":
        reasons.append(
            {
                "rule": "exact_pass",
                "detail": (
                    "整图 exact 第二遍已开启（每图 +1 次额度）。"
                    if exact_whole
                    else "整图 exact 第二遍未开启。"
                ),
            }
        )

    estimate = 0
    if paid and not skip_paid and strategy in {"fast", "element"}:
        estimate = max_targets * (2 if exact_element else 1)

    if strategy == "off":
        decision = "图搜不可用"
    elif skip_paid:
        decision = "跳过自动补搜（整图已判高）"
    elif not live:
        decision = "本地全量检索"
    elif strategy == "manual":
        decision = "人工确认补搜"
    elif strategy == "fast":
        decision = f"自动补搜 ≤{max_targets} 个"
    else:
        decision = f"逐元素检索 {max_targets} 个"

    headline_parts = [f"provider={provider}", f"模式={mode}"]
    if whole:
        headline_parts.append(f"整图={whole}")
    headline_parts.extend([f"策略={strategy}", f"自动补搜={max_targets}"])
    if paid:
        headline_parts.append(f"预计付费调用={estimate}")
    if paid and quota["remaining"] is not None:
        headline_parts.append(f"额度剩余={quota['remaining']}/{quota['limit']}")
    if cache_replay:
        headline_parts.append("样例回放")

    return {
        "asset_id": asset.id,
        "job_id": job_id,
        "media_type": asset.media_type,
        "provider": provider,
        "mode": mode,
        "live": live,
        "paid": paid,
        "cache_replay": cache_replay,
        "strategy": strategy,
        "whole_level": whole,
        "skip_paid_elements": skip_paid,
        "max_element_searches": max_targets,
        "candidate_count": len(candidates),
        "element_count": len(elements),
        "paid_calls_estimate": estimate,
        "quota": quota,
        "exact_pass": exact_whole,
        "decision_summary": decision,
        "headline": " · ".join(headline_parts),
        "reasons": reasons,
        "created_at": utcnow().isoformat(),
    }


def save(
    session: Session,
    asset: Asset,
    job_id: int | None,
    plan: dict,
) -> dict:
    """按素材 upsert 一条计划；页面与后台补搜读同一份决策。"""
    row = session.exec(
        select(AssetPlan).where(AssetPlan.asset_id == asset.id)
    ).first()
    now = utcnow()
    if row is None:
        row = AssetPlan(
            asset_id=asset.id,
            job_id=job_id,
            payload=plan,
            created_at=now,
            updated_at=now,
        )
    else:
        if job_id is not None:
            row.job_id = job_id
        row.payload = plan
        row.updated_at = now
    session.add(row)
    session.commit()
    return plan


def load(session: Session, asset_id: int) -> dict | None:
    row = session.exec(
        select(AssetPlan).where(AssetPlan.asset_id == asset_id)
    ).first()
    return row.payload if row is not None else None


def invalidate(session: Session, asset_id: int) -> None:
    """元素被人工新增/修改/删除后，旧计划的元素计数与目标已失真，删掉重算。"""
    row = session.exec(
        select(AssetPlan).where(AssetPlan.asset_id == asset_id)
    ).first()
    if row is not None:
        session.delete(row)
        session.commit()
