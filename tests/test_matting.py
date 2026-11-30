"""可选 BiRefNet 抠图：会话注入、概率缓存、失败回退与元素拆分接入。"""

from __future__ import annotations

import numpy as np
from app.config import settings
from app.pipeline import elements, matting
from PIL import Image, ImageDraw

SIDE = 1024


class _FakeInput:
    name = "input_image"


class _FakeSession:
    def __init__(self, logits):
        self.logits = logits
        self.calls = 0

    def get_inputs(self):
        return [_FakeInput()]

    def run(self, _names, _feed):
        self.calls += 1
        return [self.logits]


def _rect_logits(box=(200, 200, 824, 824), fill=6.0, bg=-6.0):
    logits = np.full((1, 1, SIDE, SIDE), bg, dtype=np.float32)
    x1, y1, x2, y2 = box
    logits[0, 0, y1:y2, x1:x2] = fill
    return logits


def _enable_matter(monkeypatch, tmp_path, mode="split"):
    model = tmp_path / "matter.onnx"
    model.write_bytes(b"stub")
    monkeypatch.setattr(settings, "element_matter_mode", mode)
    monkeypatch.setattr(settings, "element_matter_model", model)
    matting.reset()
    return model


def _prob_for(image: Image.Image, box) -> np.ndarray:
    prob = np.zeros((image.height, image.width), dtype=np.float32)
    x1, y1, x2, y2 = box
    prob[y1:y2, x1:x2] = 0.95
    return prob


def test_unavailable_without_model(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "element_matter_mode", "cutout")
    monkeypatch.setattr(settings, "element_matter_model", tmp_path / "missing.onnx")
    matting.reset()
    assert not matting.available()
    assert matting.predict(Image.new("RGB", (64, 64), (255, 255, 255))) is None
    assert matting.warmup() is None


def test_predict_caches_probability(monkeypatch, tmp_path):
    _enable_matter(monkeypatch, tmp_path)
    fake = _FakeSession(_rect_logits())
    monkeypatch.setattr(matting, "load_session", lambda: fake)

    image = Image.new("RGB", (320, 240), (255, 255, 255))
    first = matting.predict(image)
    second = matting.predict(image)

    assert first is not None and second is first
    assert first.shape == (240, 320) and first.dtype == np.float32
    assert 0.0 <= float(first.min()) and float(first.max()) <= 1.0
    # 624x624 / 1024² ≈ 0.371，缩放后前景占比应接近
    assert 0.25 < float((first > 0.5).mean()) < 0.45
    assert fake.calls == 1


def test_refine_mask_uses_matter(monkeypatch, tmp_path):
    image = Image.new("RGB", (400, 300), (240, 240, 240))
    ImageDraw.Draw(image).rectangle((100, 80, 300, 220), fill=(180, 40, 40))
    prob = _prob_for(image, (100, 80, 300, 220))
    monkeypatch.setattr(elements.matting, "predict", lambda _image: prob)

    points, cutout = elements._refine_mask(image, (0.2, 0.2, 0.8, 0.8))

    assert points is not None and len(points) >= 3
    assert cutout is not None and "A" in cutout.getbands()
    alpha = np.array(cutout.getchannel("A"))
    assert alpha[0, 0] == 0  # 框外透明
    assert alpha[150, 200] > 200  # 框内前景


def test_split_frame_uses_matter_mask(monkeypatch, tmp_path):
    image = Image.new("RGB", (640, 480), (238, 236, 230))
    ImageDraw.Draw(image).rectangle((180, 120, 460, 360), fill=(180, 40, 40))
    path = tmp_path / "matter_ad.png"
    image.save(path)

    prob = _prob_for(image, (180, 120, 460, 360))
    monkeypatch.setattr(settings, "element_matter_mode", "split")
    monkeypatch.setattr(elements.matting, "predict", lambda _image: prob)
    monkeypatch.setattr(elements, "_component_is_flat", lambda *_args, **_kwargs: False)

    candidates = elements.split_frame(path, frame_meta={"index": 0, "timestamp": 0.0})
    product = next(c for c in candidates if c.kind == "product")
    assert product.outline_method == "birefnet"
    assert product.cutout is not None
    alpha = np.array(product.cutout.getchannel("A"))
    assert alpha.max() > 200
    # 软边 alpha：不应只有 0/255 两档
    assert len(np.unique(alpha)) > 2
    background = next(c for c in candidates if c.kind == "background")
    assert background.outline_method == "birefnet-inverse"


def test_split_frame_falls_back_without_matter(monkeypatch, tmp_path):
    image = Image.new("RGB", (640, 480), (238, 236, 230))
    ImageDraw.Draw(image).rectangle((180, 120, 460, 360), fill=(180, 40, 40))
    path = tmp_path / "plain_ad.png"
    image.save(path)

    monkeypatch.setattr(settings, "element_matter_mode", "split")
    monkeypatch.setattr(elements.matting, "predict", lambda _image: None)
    candidates = elements.split_frame(path, frame_meta={"index": 0, "timestamp": 0.0})
    assert candidates
    assert all(
        c.outline_method not in {"birefnet", "birefnet-inverse"} for c in candidates
    )


def test_cutout_mode_keeps_grabcut_boxes_and_softens_alpha(monkeypatch, tmp_path):
    import numpy as np

    image = Image.new("RGB", (640, 480), (238, 236, 230))
    ImageDraw.Draw(image).rectangle((180, 120, 460, 360), fill=(180, 40, 40))
    path = tmp_path / "cutout_ad.png"
    image.save(path)

    grabcut = np.zeros((480, 640), np.uint8)
    grabcut[120:360, 180:460] = 255
    prob = _prob_for(image, (180, 120, 460, 360))
    monkeypatch.setattr(settings, "element_matter_mode", "cutout")
    monkeypatch.setattr(elements.matting, "predict", lambda _image: prob)
    monkeypatch.setattr(elements, "_grabcut_mask", lambda _image, _seeds: grabcut)
    monkeypatch.setattr(elements, "_component_is_flat", lambda *_args, **_kwargs: False)

    candidates = elements.split_frame(path, frame_meta={"index": 0, "timestamp": 0.0})
    product = next(c for c in candidates if c.kind == "product")
    # cutout 模式不改发现结果：仍是 GrabCut 的框与边界方法
    assert product.outline_method == "grabcut"
    assert abs(product.bbox[0] - 180 / 640) < 0.01
    assert product.cutout is not None
    alpha = np.array(product.cutout.getchannel("A"))
    assert len(np.unique(alpha)) > 2  # 概率图软边生效
