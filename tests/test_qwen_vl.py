"""千问 VL 元素提案：坐标归一化、类型映射与额度安全的缓存回放。"""

from __future__ import annotations

import json

import pytest
from app.config import settings
from app.tools import base, qwen_vl
from PIL import Image


def test_normalize_elements_parses_grid_boxes_and_drops_background():
    content = (
        "```json\n"
        '[{"type": "person", "label": "模特", "bbox": [100, 50, 400, 750]},'
        ' {"type": "logo", "label": "品牌", "bbox": "600,20,900,120"},'
        ' {"type": "background", "label": "背景", "bbox": [0, 0, 1000, 800]},'
        ' {"type": "unknown", "bbox": [1, 2, 3, 4]}]\n'
        "```"
    )
    elements = qwen_vl.normalize_elements(content, 1000, 800)
    assert [item["kind"] for item in elements] == ["person", "logo"]
    assert elements[0]["bbox"] == pytest.approx((0.1, 0.05, 0.4, 0.75))
    assert elements[1]["bbox"] == pytest.approx((0.6, 0.02, 0.9, 0.12))


def test_normalize_elements_handles_grid_on_wide_image():
    # 实测 qwen3-vl-plus 在 1024x576 图上返回 0–1000 网格，y 可超过 576
    content = (
        '[{"type": "person", "bbox": [93, 12, 386, 986]},'
        ' {"type": "watermark", "bbox": [817, 912, 989, 978]}]'
    )
    elements = qwen_vl.normalize_elements(content, 1024, 576)
    assert elements[0]["bbox"] == pytest.approx((0.093, 0.012, 0.386, 0.986))
    assert elements[1]["bbox"] == pytest.approx((0.817, 0.912, 0.989, 0.978))


def test_normalize_elements_scales_grid_and_unit_coordinates():
    grid = qwen_vl.normalize_elements(
        '[{"type": "product", "bbox": [0, 0, 500, 1000]}]', 800, 600
    )
    assert grid[0]["bbox"] == pytest.approx((0.0, 0.0, 0.5, 1.0))
    unit = qwen_vl.normalize_elements(
        '[{"type": "person", "bbox": [0.1, 0.1, 0.5, 0.6]}]', 1000, 800
    )
    assert unit[0]["bbox"] == pytest.approx((0.1, 0.1, 0.5, 0.6))


def test_normalize_elements_rejects_degenerate_and_oversized_boxes():
    content = (
        '[{"type": "product", "bbox": [0, 0, 0, 0]},'
        ' {"type": "person", "bbox": [-50, -50, 2000, 2000]}]'
    )
    assert qwen_vl.normalize_elements(content, 1000, 800) == []


def test_cache_only_replays_without_network(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "element_vlm_cache_dir", tmp_path / "cache")
    image = tmp_path / "frame.png"
    Image.new("RGB", (128, 128), (240, 240, 240)).save(image)
    qwen_vl.save_cached(
        image,
        {
            "provider": "qwen_vl",
            "model": "test",
            "elements": [
                {"kind": "person", "label": "人物", "bbox": (0.1, 0.1, 0.5, 0.9)}
            ],
        },
    )

    def boom(*_args, **_kwargs):
        raise AssertionError("cache_only 不允许发起网络请求")

    monkeypatch.setattr(qwen_vl.httpx, "post", boom)
    elements = qwen_vl.detect_elements(image)
    assert elements[0]["kind"] == "person"


def test_cache_miss_in_cache_only_is_unavailable(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "element_vlm_cache_dir", tmp_path / "cache")
    image = tmp_path / "missing.png"
    Image.new("RGB", (64, 64), "white").save(image)
    with pytest.raises(base.ToolUnavailable):
        qwen_vl.detect_elements(image)


def test_live_call_parses_and_caches(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "element_vlm_cache_dir", tmp_path / "cache")
    image = tmp_path / "frame.png"
    Image.new("RGB", (400, 300), "white").save(image)
    calls = {"count": 0}

    def fake_chat(_data_uri, prompt):
        calls["count"] += 1
        assert "400x300" in prompt
        return '[{"type": "logo", "label": "NEWMARK", "bbox": [10, 20, 100, 60]}]'

    monkeypatch.setattr(qwen_vl, "chat", fake_chat)
    first = qwen_vl.detect_elements(image, allow_live=True)
    assert first == [
        {"kind": "logo", "label": "NEWMARK", "bbox": [0.01, 0.02, 0.1, 0.06]}
    ]
    cached = json.loads(qwen_vl.cache_path(image).read_text(encoding="utf-8"))
    assert cached["elements"] == first
    assert cached["_meta"]["element_count"] == 1
    second = qwen_vl.detect_elements(image, allow_live=True)
    assert second == first
    assert calls["count"] == 1
