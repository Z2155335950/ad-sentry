"""可选 CLIP 视觉复核：候选提案、假会话打分、元素接入与默认关闭。"""

from __future__ import annotations

import numpy as np
import pytest
from app.config import settings
from app.pipeline import elements, logo_clip
from PIL import Image, ImageDraw


def test_off_mode_is_unavailable(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "logo_clip_mode", "off")
    monkeypatch.setattr(settings, "logo_clip_model", tmp_path / "missing.onnx")
    logo_clip.reset()
    assert not logo_clip.available()
    assert logo_clip.score(Image.new("RGB", (64, 64)), [(0.0, 0.0, 1.0, 1.0)]) == []
    assert logo_clip.warmup() is None


def test_proposals_keep_edge_band_marks_only():
    image = Image.new("RGB", (800, 600), (245, 245, 245))
    draw = ImageDraw.Draw(image)
    draw.rectangle((80, 30, 260, 75), fill=(20, 20, 20))  # 顶部带
    draw.rectangle((400, 250, 700, 350), fill=(200, 40, 40))  # 中部，应被过滤
    boxes = logo_clip.proposals(image)
    assert boxes
    assert any(b[1] < 0.2 and b[0] < 0.2 for b in boxes)
    assert all(not (0.2 <= (b[1] + b[3]) / 2 <= 0.65) for b in boxes)


def test_score_restricts_labels_to_subset(monkeypatch, tmp_path):
    model = tmp_path / "clip.onnx"
    model.write_bytes(b"stub")
    monkeypatch.setattr(settings, "logo_clip_model", model)
    logo_clip.reset()
    monkeypatch.setattr(logo_clip, "load_session", lambda: _FakeSession(1))
    monkeypatch.setattr(
        logo_clip,
        "_load_prompts",
        lambda: (
            ["watermark", "product"],
            np.array([[1.0, 0.0], [0.0, 1.0]], np.float32),
        ),
    )
    image = Image.new("RGB", (200, 200), (240, 240, 240))
    full = logo_clip.score(image, [(0.0, 0.0, 0.5, 0.5)])
    assert full[0][0] == "watermark"
    restricted = logo_clip.score(
        image, [(0.0, 0.0, 0.5, 0.5)], labels=["product"]
    )
    assert restricted[0][0] == "product"
    assert logo_clip.score(image, [(0.0, 0.0, 0.5, 0.5)], labels=["unknown"]) == []


def test_classify_kinds_uses_kind_subset(monkeypatch):
    captured: dict = {}

    def fake_score(_image, _boxes, *, labels=None):
        captured["labels"] = labels
        return [("product", 0.7)]

    monkeypatch.setattr(logo_clip, "score", fake_score)
    image = Image.new("RGB", (200, 200), (240, 240, 240))
    result = logo_clip.classify_kinds(image, [(0.0, 0.0, 0.5, 0.5)])
    assert result == [("product", 0.7)]
    assert set(captured["labels"]) == set(logo_clip.KIND_LABELS)


class _FakeInput:
    name = "pixel_values"


class _FakeSession:
    def __init__(self, batch_size: int):
        self.calls = 0
        self.batch_size = batch_size

    def get_inputs(self):
        return [_FakeInput()]

    def run(self, _names, feed):
        self.calls += 1
        n = feed["pixel_values"].shape[0]
        self.batch_size = n
        embeds = np.zeros((n, 2), dtype=np.float32)
        embeds[:, 0] = 1.0  # 与 logo 文本向量一致
        return [embeds]


def test_score_prefers_logo_with_fake_session(monkeypatch, tmp_path):
    model = tmp_path / "clip.onnx"
    model.write_bytes(b"stub")
    monkeypatch.setattr(settings, "logo_clip_mode", "candidates")
    monkeypatch.setattr(settings, "logo_clip_model", model)
    logo_clip.reset()
    fake = _FakeSession(2)
    monkeypatch.setattr(logo_clip, "load_session", lambda: fake)
    monkeypatch.setattr(
        logo_clip,
        "_load_prompts",
        lambda: (["logo", "text"], np.array([[1.0, 0.0], [0.0, 1.0]], np.float32)),
    )
    image = Image.new("RGB", (400, 300), (240, 240, 240))
    results = logo_clip.score(image, [(0.0, 0.0, 0.3, 0.2), (0.5, 0.5, 0.9, 0.9)])
    assert len(results) == 2
    assert results[0][0] == "logo" and results[0][1] > 0.9
    assert fake.batch_size == 2


def test_elements_append_clip_logo_above_threshold(monkeypatch):
    monkeypatch.setattr(settings, "logo_clip_mode", "candidates")
    monkeypatch.setattr(logo_clip, "available", lambda: True)
    monkeypatch.setattr(logo_clip, "mode", lambda: "candidates")
    monkeypatch.setattr(
        logo_clip, "proposals", lambda _image, limit=None: [(0.05, 0.03, 0.3, 0.09)]
    )
    monkeypatch.setattr(logo_clip, "score", lambda _image, _boxes: [("logo", 0.82)])
    image = Image.new("RGB", (400, 300), (240, 240, 240))

    found = elements._logo_clip_candidates(image, [])
    assert len(found) == 1
    assert found[0].kind == "logo"
    assert found[0].source == "auto:clip"
    assert found[0].confidence == pytest.approx(0.82)


def test_clip_logo_skipped_below_threshold_or_overlapping(monkeypatch):
    monkeypatch.setattr(settings, "logo_clip_mode", "candidates")
    monkeypatch.setattr(logo_clip, "available", lambda: True)
    monkeypatch.setattr(logo_clip, "mode", lambda: "candidates")
    monkeypatch.setattr(
        logo_clip, "proposals", lambda _image, limit=None: [(0.05, 0.03, 0.3, 0.09)]
    )
    monkeypatch.setattr(logo_clip, "score", lambda _image, _boxes: [("logo", 0.3)])
    image = Image.new("RGB", (400, 300), (240, 240, 240))
    assert elements._logo_clip_candidates(image, []) == []

    monkeypatch.setattr(logo_clip, "score", lambda _image, _boxes: [("logo", 0.9)])
    occupied = [
        elements.ElementCandidate(
            kind="product",
            bbox=(0.0, 0.0, 0.32, 0.12),
            label="产品主体",
            confidence=0.6,
            source="auto",
        )
    ]
    assert elements._logo_clip_candidates(image, occupied) == []
