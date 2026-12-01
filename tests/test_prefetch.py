"""整图预取：只对 live 图片启用，且与抽取重叠。"""

from __future__ import annotations

import time

from app.db import engine, init_db
from app.models import Asset
from app.pipeline import prefetch
from app.tools import base
from sqlmodel import Session


def test_should_prefetch_only_live_images(monkeypatch):
    image = Asset(
        sha256="a" * 64,
        media_type="image",
        path="fixtures/media/sample_image.png",
    )
    video = Asset(
        sha256="b" * 64,
        media_type="video",
        path="fixtures/media/risk_ad_10s.mp4",
    )
    monkeypatch.setattr(prefetch.settings, "prefetch_image_search", True)
    monkeypatch.setattr(prefetch.settings, "tools_enabled", True)
    monkeypatch.setattr(prefetch.settings, "extract_enabled", True)
    monkeypatch.setattr(prefetch.base, "resolve_mode", lambda _tool: "live")
    assert prefetch.should_prefetch(image)
    assert not prefetch.should_prefetch(video)

    monkeypatch.setattr(prefetch.base, "resolve_mode", lambda _tool: "local")
    assert not prefetch.should_prefetch(image)

    monkeypatch.setattr(prefetch.base, "resolve_mode", lambda _tool: "live")
    monkeypatch.setattr(prefetch.settings, "prefetch_image_search", False)
    assert not prefetch.should_prefetch(image)


def test_prefetch_overlaps_extraction(monkeypatch):
    init_db()
    with Session(engine) as session:
        asset = Asset(
            sha256="c" * 64,
            media_type="image",
            path="fixtures/media/sample_image.png",
        )
        session.add(asset)
        session.commit()
        session.refresh(asset)
        asset_id = asset.id

    def slow_search(*_args, **_kwargs):
        time.sleep(0.3)
        return base.ToolResult(
            tool="image_search",
            status="ok",
            data={"matches": []},
            mode="live",
        )

    monkeypatch.setattr(prefetch.websearch, "search_image", slow_search)
    monkeypatch.setattr(prefetch, "should_prefetch", lambda _asset: True)

    class _AssetRef:
        id = asset_id

    started = time.perf_counter()
    future = prefetch.submit(_AssetRef(), None)
    time.sleep(0.3)  # 模拟 OCR/拆帧
    prefetch.wait(future, timeout=2.0)
    elapsed = time.perf_counter() - started

    assert elapsed < 0.55  # 串行约 0.6s；重叠后约 0.3s
