"""OCR 结果归一化：不同后端/版本的返回结构都要拍平成统一行。"""

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from app.pipeline import ocr
from app.pipeline.ocr import _normalize_box, _raw_items


def _collect(raw):
    items: list = []
    _raw_items(raw, items)
    return [(text, round(score, 2)) for _, text, score in items]


def test_rapidocr_style_rows():
    box = [[10, 20], [110, 20], [110, 60], [10, 60]]
    raw = [[box, "SALE 50% OFF", 0.97], [box, "NIKE", 0.9]]
    assert _collect(raw) == [("SALE 50% OFF", 0.97), ("NIKE", 0.9)]


def test_paddleocr_2x_nested_rows():
    box = [[10, 20], [110, 20], [110, 60], [10, 60]]
    raw = [[[box, ("限时优惠", 0.93)]]]
    assert _collect(raw) == [("限时优惠", 0.93)]


def test_paddleocr_3x_dict_result():
    raw = {
        "res": {
            "rec_texts": ["NEW ARRIVAL", "立即购买"],
            "rec_scores": [0.95, 0.88],
            "rec_polys": [
                [[0, 0], [10, 0], [10, 5], [0, 5]],
                [[20, 20], [30, 20], [30, 25], [20, 25]],
            ],
        }
    }
    assert _collect(raw) == [("NEW ARRIVAL", 0.95), ("立即购买", 0.88)]


def test_normalize_box_from_polygon_and_flat():
    box = [[10, 20], [110, 20], [110, 60], [10, 60]]
    assert _normalize_box(box, 200, 100) == (0.05, 0.2, 0.55, 0.6)
    assert _normalize_box([0, 0, 20, 50], 200, 100) == (0.0, 0.0, 0.1, 0.5)
    assert _normalize_box(None, 200, 100) is None
    assert _normalize_box(box, 0, 0) is None


class _Tracker:
    def __init__(self) -> None:
        self.active = 0
        self.peak = 0
        self.lock = threading.Lock()


class _FakeEngine:
    name = "fake"

    def __init__(self, tracker: _Tracker, delay: float) -> None:
        self.tracker = tracker
        self.delay = delay

    def run(self, _path: str):
        with self.tracker.lock:
            self.tracker.active += 1
            self.tracker.peak = max(self.tracker.peak, self.tracker.active)
        try:
            if self.delay:
                time.sleep(self.delay)
            return [(None, "TEXT", 0.99)]
        finally:
            with self.tracker.lock:
                self.tracker.active -= 1


@pytest.fixture(autouse=True)
def _pool_reset():
    ocr._reset_pool()
    yield
    ocr._reset_pool()


def _install(monkeypatch, concurrency: int, delay: float = 0.15):
    tracker = _Tracker()
    created: list[_FakeEngine] = []

    def factory():
        engine = _FakeEngine(tracker, delay)
        created.append(engine)
        return engine

    monkeypatch.setattr(ocr, "_build_engine", factory)
    monkeypatch.setattr(ocr.settings, "ocr_concurrency", concurrency)
    return tracker, created


def test_pool_reaches_configured_concurrency(monkeypatch):
    tracker, created = _install(monkeypatch, 3)
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(lambda _: ocr.ocr_image("fake.jpg"), range(3)))
    assert [result.status for result in results] == ["ok"] * 3
    assert tracker.peak == 3
    assert len(created) == 3


def test_single_slot_reuses_one_engine(monkeypatch):
    tracker, created = _install(monkeypatch, 1, delay=0.05)
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(lambda _: ocr.ocr_image("fake.jpg"), range(3)))
    assert [result.status for result in results] == ["ok"] * 3
    assert tracker.peak == 1
    assert len(created) == 1


def test_warmup_prebuilds_engines(monkeypatch):
    _, created = _install(monkeypatch, 2, delay=0)
    ocr.warmup()
    assert len(created) == 2
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: ocr.ocr_image("fake.jpg"), range(2)))
    assert [result.status for result in results] == ["ok"] * 2
    assert len(created) == 2


def test_explicit_engine_bypasses_pool(monkeypatch):
    monkeypatch.setattr(
        ocr,
        "_build_engine",
        lambda: (_ for _ in ()).throw(AssertionError("显式引擎不应建池")),
    )
    result = ocr.ocr_image("fake.jpg", engine=_FakeEngine(_Tracker(), 0))
    assert result.status == "ok"
    assert result.lines[0].text == "TEXT"


def test_unavailable_when_engine_cannot_build(monkeypatch):
    monkeypatch.setattr(ocr, "_build_engine", lambda: None)
    monkeypatch.setattr(ocr.settings, "ocr_concurrency", 2)
    result = ocr.ocr_image("fake.jpg")
    assert result.status == "unavailable"


def test_concurrency_is_clamped(monkeypatch):
    monkeypatch.setattr(ocr.settings, "ocr_concurrency", 0)
    assert ocr._configured_concurrency() == 1
    monkeypatch.setattr(ocr.settings, "ocr_concurrency", 99)
    assert ocr._configured_concurrency() == 8
    monkeypatch.setattr(ocr.settings, "ocr_concurrency", "bad")
    assert ocr._configured_concurrency() == 1
