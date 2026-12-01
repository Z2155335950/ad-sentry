"""Job 完成后的后台元素来源调度。"""

from __future__ import annotations

from app.db import engine, init_db
from app.models import Asset, Element
from app.workers import postprocess
from sqlmodel import Session


def test_postprocess_runs_only_pending_elements(monkeypatch):
    init_db()
    with Session(engine) as session:
        asset = Asset(
            sha256="7c" * 32,
            media_type="image",
            path="fixtures/media/sample_image.png",
        )
        session.add(asset)
        session.commit()
        session.refresh(asset)
        logo = Element(
            asset_id=asset.id,
            kind="logo",
            bbox="0.10,0.10,0.20,0.20",
            label="品牌标识",
            search_status="pending",
            crop_path="unused.jpg",
        )
        text = Element(
            asset_id=asset.id,
            kind="text",
            bbox="0.20,0.20,0.40,0.40",
            label="文案",
            search_status="empty",
            crop_path="unused.jpg",
        )
        session.add_all([logo, text])
        session.commit()
        session.refresh(logo)
        asset_id = asset.id
        logo_id = logo.id

    called: list[int | None] = []

    def fake_run(_session, items, runtime=None, *, on_stage=None, asset):
        called.extend(item.id for item in items)
        for item in items:
            item.search_status = "ok"
            _session.add(item)
        _session.commit()

    monkeypatch.setattr(postprocess.elements, "run_fast_element_search", fake_run)
    postprocess.run(asset_id, None)

    assert called == [logo_id]
    with Session(engine) as session:
        assert session.get(Element, logo_id).search_status == "ok"
