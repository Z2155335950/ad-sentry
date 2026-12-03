"""规则版调度计划：离线/人工/快速/额度/整图判高的决策与落库。"""

from __future__ import annotations

from app.config import settings
from app.db import engine, init_db
from app.models import Asset, Element
from app.pipeline import elements, planner
from app.tools import base, websearch
from sqlmodel import Session


def _asset(session: Session, media_type: str = "image") -> Asset:
    asset = Asset(
        sha256="plan-test",
        media_type=media_type,
        path="fixtures/media/sample_image.png",
    )
    session.add(asset)
    session.commit()
    session.refresh(asset)
    return asset


def _element(
    session: Session,
    asset: Asset,
    *,
    kind: str = "product",
    bbox: str = "0.1,0.1,0.4,0.4",
) -> Element:
    element = Element(
        asset_id=asset.id,
        kind=kind,
        bbox=bbox,
        source="auto",
        search_status="pending",
    )
    session.add(element)
    session.commit()
    session.refresh(element)
    return element


def _live(monkeypatch) -> None:
    monkeypatch.setattr(elements, "element_search_mode", lambda: "live")
    monkeypatch.setattr(base, "image_search_provider", lambda: "serpapi")
    monkeypatch.setattr(settings, "serpapi_cache_only", False)


def test_offline_plan_uses_local_full_search(monkeypatch):
    init_db()
    with Session(engine) as session:
        asset = _asset(session)
        item = _element(session, asset)
        monkeypatch.setattr(elements, "element_search_mode", lambda: "local")
        monkeypatch.setattr(base, "image_search_provider", lambda: "local_library")
        plan = planner.build(session, asset, None, [], [item])

    assert plan["live"] is False
    assert plan["strategy"] == "element"
    assert plan["max_element_searches"] == 1
    assert plan["skip_paid_elements"] is False
    assert any(reason["rule"] == "offline" for reason in plan["reasons"])


def test_manual_live_plan_keeps_auto_search_off(monkeypatch):
    init_db()
    with Session(engine) as session:
        asset = _asset(session)
        item = _element(session, asset)
        _live(monkeypatch)
        monkeypatch.setattr(settings, "element_search_strategy", "manual")
        monkeypatch.setattr(websearch, "recent_search_count", lambda: 3)
        plan = planner.build(session, asset, None, [], [item])

    assert plan["strategy"] == "manual"
    assert plan["max_element_searches"] == 0
    assert plan["paid"] is True
    assert plan["quota"]["remaining"] == settings.serpapi_hourly_limit - 3
    assert any(reason["rule"] == "manual_mode" for reason in plan["reasons"])


def test_fast_plan_caps_targets_by_hourly_quota(monkeypatch):
    init_db()
    with Session(engine) as session:
        asset = _asset(session)
        for index in range(3):
            _element(session, asset, bbox=f"0.1,0.1,{0.2 + index * 0.1},0.4")
        items = elements.list_elements(session, asset.id)
        _live(monkeypatch)
        monkeypatch.setattr(settings, "element_search_strategy", "fast")
        monkeypatch.setattr(settings, "element_fast_targeted", 3)
        monkeypatch.setattr(settings, "serpapi_hourly_limit", 50)
        monkeypatch.setattr(websearch, "recent_search_count", lambda: 49)
        plan = planner.build(session, asset, None, [], items)

    assert plan["max_element_searches"] == 1
    assert plan["paid_calls_estimate"] == 1
    assert any(reason["rule"] == "quota" for reason in plan["reasons"])


def test_whole_stock_high_skips_paid_element_search(monkeypatch):
    init_db()
    with Session(engine) as session:
        asset = _asset(session)
        item = _element(session, asset)
        _live(monkeypatch)
        monkeypatch.setattr(settings, "element_search_strategy", "fast")
        monkeypatch.setattr(websearch, "recent_search_count", lambda: 0)
        plan = planner.build(
            session,
            asset,
            None,
            [{"tool": "image_search", "level": "P0"}],
            [item],
        )

    assert plan["skip_paid_elements"] is True
    assert plan["max_element_searches"] == 0
    assert plan["paid_calls_estimate"] == 0
    assert plan["decision_summary"].startswith("跳过自动补搜")
    assert any(reason["rule"] == "whole_high" for reason in plan["reasons"])


def test_cache_replay_is_not_paid(monkeypatch):
    init_db()
    with Session(engine) as session:
        asset = _asset(session)
        item = _element(session, asset)
        monkeypatch.setattr(elements, "element_search_mode", lambda: "live")
        monkeypatch.setattr(base, "image_search_provider", lambda: "serpapi")
        monkeypatch.setattr(settings, "serpapi_cache_only", True)
        monkeypatch.setattr(settings, "element_search_strategy", "fast")
        monkeypatch.setattr(settings, "element_fast_targeted", 2)
        plan = planner.build(session, asset, None, [], [item])

    assert plan["live"] is True
    assert plan["paid"] is False
    assert plan["cache_replay"] is True
    assert plan["max_element_searches"] == 1
    assert plan["paid_calls_estimate"] == 0


def test_plan_save_and_load_roundtrip(monkeypatch):
    init_db()
    with Session(engine) as session:
        asset = _asset(session)
        item = _element(session, asset)
        monkeypatch.setattr(elements, "element_search_mode", lambda: "local")
        monkeypatch.setattr(base, "image_search_provider", lambda: "local_library")
        plan = planner.build(session, asset, None, [], [item])
        planner.save(session, asset, None, plan)
        loaded = planner.load(session, asset.id)

    assert loaded is not None
    assert loaded["decision_summary"] == plan["decision_summary"]
    assert loaded["strategy"] == "element"


def test_plan_invalidated_after_element_change(monkeypatch):
    init_db()
    with Session(engine) as session:
        asset = _asset(session)
        item = _element(session, asset)
        monkeypatch.setattr(elements, "element_search_mode", lambda: "local")
        monkeypatch.setattr(base, "image_search_provider", lambda: "local_library")
        plan = planner.build(session, asset, None, [], [item])
        planner.save(session, asset, None, plan)
        planner.invalidate(session, asset.id)
        assert planner.load(session, asset.id) is None


def test_skipped_plan_marks_elements_not_searched(monkeypatch):
    init_db()
    with Session(engine) as session:
        asset = _asset(session)
        item = _element(session, asset)
        monkeypatch.setattr(
            elements,
            "_search_elements_full",
            lambda *args, **kwargs: (_ for _ in ()).throw(
                AssertionError("跳过的计划不应触发元素检索")
            ),
        )
        elements._search_elements(
            session,
            [item],
            plan={"strategy": "element", "live": True, "skip_paid_elements": True},
        )
        session.refresh(item)

    assert item.search_status == "not_searched"
    assert "跳过" in item.search_note


def test_fast_targets_respects_plan_limit(monkeypatch):
    init_db()
    with Session(engine) as session:
        asset = _asset(session)
        for index in range(3):
            _element(session, asset, bbox=f"0.1,0.1,{0.2 + index * 0.1},0.4")
        items = elements.list_elements(session, asset.id)
        assert len(elements._fast_targets(items, limit=1)) == 1
        assert len(elements._fast_targets(items, limit=0)) == 0


def test_element_plan_caps_search_by_quota(monkeypatch):
    init_db()
    with Session(engine) as session:
        asset = _asset(session)
        for index in range(3):
            _element(session, asset, bbox=f"0.1,0.1,{0.2 + index * 0.1},0.4")
        items = elements.list_elements(session, asset.id)
        _live(monkeypatch)
        monkeypatch.setattr(settings, "element_search_strategy", "element")
        monkeypatch.setattr(settings, "serpapi_hourly_limit", 50)
        monkeypatch.setattr(websearch, "recent_search_count", lambda: 48)
        plan = planner.build(session, asset, None, [], items)

    assert plan["max_element_searches"] == 2
    assert any(reason["rule"] == "quota" for reason in plan["reasons"])


def test_element_plan_marks_elements_beyond_quota(monkeypatch):
    init_db()
    with Session(engine) as session:
        asset = _asset(session)
        for index in range(3):
            _element(session, asset, bbox=f"0.1,0.1,{0.2 + index * 0.1},0.4")
        items = elements.list_elements(session, asset.id)
        searched: list[int] = []
        monkeypatch.setattr(
            elements,
            "_search_elements_full",
            lambda session, targets, runtime=None, on_stage=None: searched.extend(
                target.id for target in targets
            ),
        )
        elements._search_elements(
            session,
            items,
            plan={
                "strategy": "element",
                "live": True,
                "skip_paid_elements": False,
                "max_element_searches": 1,
            },
        )
        statuses = [item.search_status for item in items]

    assert len(searched) == 1
    assert statuses.count("not_searched") == 2
