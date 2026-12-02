"""OCR 适配器。

PROMPT 锁定 PaddleOCR；本机依赖装不上时退到 rapidocr-onnxruntime（同样是 PP-OCR
模型的 ONNX 分发），两者都不可用则返回 status=unavailable，让上层降级而不是抛断流水线。
不同版本/后端的返回结构差异都收敛在这里。
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from app.config import settings

logger = logging.getLogger(__name__)


@dataclass
class OcrLine:
    text: str
    confidence: float
    bbox: tuple[float, float, float, float] | None = None  # 归一化 x1,y1,x2,y2

    def to_dict(self) -> dict:
        payload = {"text": self.text, "confidence": round(self.confidence, 4)}
        if self.bbox is not None:
            payload["bbox"] = [round(v, 4) for v in self.bbox]
        return payload


@dataclass
class OcrResult:
    status: str  # ok | unavailable | error
    engine: str | None
    lines: list[OcrLine] = field(default_factory=list)
    elapsed_ms: int = 0
    error: str | None = None

    @property
    def text(self) -> str:
        return "\n".join(line.text for line in self.lines if line.text)

    def to_dict(self) -> dict:
        return {
            "status": self.status,
            "engine": self.engine,
            "text": self.text,
            "elapsed_ms": self.elapsed_ms,
            "line_count": len(self.lines),
            "lines": [line.to_dict() for line in self.lines],
            "error": self.error,
        }


class _Engine:
    name = "base"

    def run(self, image_path: str) -> list[tuple[object, str, float]]:
        raise NotImplementedError


class PaddleEngine(_Engine):
    name = "paddleocr"

    def __init__(self, lang: str, threads: int = 0) -> None:
        from paddleocr import PaddleOCR

        last_error: Exception | None = None
        variants = []
        if threads > 0:
            variants.append(
                {
                    "use_angle_cls": True,
                    "lang": lang,
                    "show_log": False,
                    "cpu_threads": threads,
                }
            )
        variants += [
            {"use_angle_cls": True, "lang": lang, "show_log": False},
            {"use_angle_cls": True, "lang": lang},
            {"lang": lang},
        ]
        for kwargs in variants:
            try:
                self._ocr = PaddleOCR(**kwargs)
                return
            except Exception as exc:  # 不同版本的参数差异
                last_error = exc
        raise RuntimeError(f"PaddleOCR 初始化失败: {last_error}")

    def run(self, image_path: str) -> list[tuple[object, str, float]]:
        predict = getattr(self._ocr, "predict", None)
        try:
            if callable(predict):
                raw = predict(image_path)
            else:
                raw = self._ocr.ocr(image_path, cls=True)
        except TypeError:
            raw = self._ocr.ocr(image_path)
        items: list[tuple[object, str, float]] = []
        _raw_items(raw, items)
        return items


class RapidOcrEngine(_Engine):
    name = "rapidocr"

    # rapidocr 自带中英模型，lang 仅保留接口
    def __init__(self, lang: str, threads: int = 0) -> None:
        from rapidocr_onnxruntime import RapidOCR

        kwargs: dict[str, int] = {}
        if threads > 0:
            kwargs["intra_op_num_threads"] = threads
        self._ocr = RapidOCR(**kwargs)

    def run(self, image_path: str) -> list[tuple[object, str, float]]:
        raw = self._ocr(image_path)
        if isinstance(raw, tuple):  # 旧版返回 (result, elapse)
            raw = raw[0]
        items: list[tuple[object, str, float]] = []
        _raw_items(raw, items)
        return items


def _safe_float(value) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _is_box(value) -> bool:
    if hasattr(value, "tolist"):
        value = value.tolist()
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        return False
    first = value[0]
    if isinstance(first, (list, tuple)) and len(first) >= 2:
        return True
    return all(isinstance(v, (int, float)) for v in value)


def _normalize_box(box, width: int, height: int):
    if box is None or width <= 0 or height <= 0:
        return None
    try:
        if hasattr(box, "tolist"):
            box = box.tolist()
        if not isinstance(box, (list, tuple)) or not box:
            return None
        if not isinstance(box[0], (list, tuple)):
            if len(box) != 4:
                return None
            x1, y1, x2, y2 = (float(v) for v in box)
        else:
            xs = [float(point[0]) for point in box]
            ys = [float(point[1]) for point in box]
            x1, y1, x2, y2 = min(xs), min(ys), max(xs), max(ys)
        return (
            round(max(0.0, min(1.0, x1 / width)), 4),
            round(max(0.0, min(1.0, y1 / height)), 4),
            round(max(0.0, min(1.0, x2 / width)), 4),
            round(max(0.0, min(1.0, y2 / height)), 4),
        )
    except Exception:
        return None


def _raw_items(node, out: list[tuple[object, str, float]]) -> None:
    """把各后端的结果结构拍平成 (box, text, score)。"""
    if node is None:
        return
    if hasattr(node, "json"):  # Paddle 3.x Result
        try:
            node = node.json() if callable(node.json) else node.json
        except Exception:
            node = None
    if node is None:
        return
    if hasattr(node, "txts") and hasattr(node, "boxes"):  # RapidOCR 新版输出对象
        boxes = node.boxes if node.boxes is not None else []
        txts = node.txts if node.txts is not None else []
        scores = node.scores if node.scores is not None else []
        for index, text in enumerate(txts):
            box = boxes[index] if index < len(boxes) else None
            score = scores[index] if index < len(scores) else 0.0
            out.append((box, str(text), _safe_float(score)))
        return
    if isinstance(node, dict):
        payload = node.get("res", node)
        if isinstance(payload, dict) and "rec_texts" in payload:
            texts = payload.get("rec_texts") or []
            scores = payload.get("rec_scores") or []
            boxes = (
                payload.get("rec_polys")
                or payload.get("dt_polys")
                or payload.get("rec_boxes")
                or []
            )
            for index, text in enumerate(texts):
                box = boxes[index] if index < len(boxes) else None
                score = scores[index] if index < len(scores) else 0.0
                out.append((box, str(text), _safe_float(score)))
            return
        for value in node.values():
            _raw_items(value, out)
        return
    if isinstance(node, (list, tuple)):
        if len(node) >= 2 and _is_box(node[0]) and isinstance(node[1], str):
            score = node[2] if len(node) > 2 else 0.0
            out.append((node[0], node[1], _safe_float(score)))
            return
        if (
            len(node) >= 2
            and _is_box(node[0])
            and isinstance(node[1], (list, tuple))
            and node[1]
            and isinstance(node[1][0], str)
        ):
            score = node[1][1] if len(node[1]) > 1 else 0.0
            out.append((node[0], node[1][0], _safe_float(score)))
            return
        for value in node:
            _raw_items(value, out)


def _image_size(image_path: str) -> tuple[int, int]:
    try:
        from PIL import Image

        with Image.open(image_path) as image:
            return image.size
    except Exception:
        return (0, 0)


_pool_lock = threading.Lock()
_pool_idle: list[_Engine] = []
_pool_sem: threading.BoundedSemaphore | None = None
_pool_disabled = False
_backend_failures: set[str] = set()


def _configured_concurrency() -> int:
    try:
        value = int(settings.ocr_concurrency)
    except (TypeError, ValueError):
        value = 1
    return max(1, min(8, value))


def _build_engine() -> _Engine | None:
    choice = (settings.ocr_engine or "auto").lower()
    if choice == "none":
        return None
    order = ["paddle", "rapidocr"] if choice == "auto" else [choice]
    try:
        threads = max(0, int(settings.ocr_intra_threads or 0))
    except (TypeError, ValueError):
        threads = 0
    for name in order:
        if name in _backend_failures:
            continue
        try:
            if name == "paddle":
                engine: _Engine = PaddleEngine(settings.ocr_lang, threads=threads)
            elif name == "rapidocr":
                engine = RapidOcrEngine(settings.ocr_lang, threads=threads)
            else:
                logger.warning("未知 OCR_ENGINE=%s，忽略", name)
                continue
            logger.info("OCR 引擎已加载: %s", engine.name)
            return engine
        except Exception as exc:
            _backend_failures.add(name)
            logger.warning("OCR 引擎 %s 不可用: %s", name, exc)
    return None


def _semaphore() -> threading.BoundedSemaphore:
    global _pool_sem
    with _pool_lock:
        if _pool_sem is None:
            _pool_sem = threading.BoundedSemaphore(_configured_concurrency())
        return _pool_sem


def _acquire_engine() -> _Engine | None:
    """取一个引擎；最多 OCR_CONCURRENCY 个同时在用，用完归还池里复用。"""
    global _pool_disabled
    sem = _semaphore()
    sem.acquire()
    with _pool_lock:
        if _pool_idle:
            return _pool_idle.pop()
        if _pool_disabled:
            sem.release()
            return None
        engine = _build_engine()
        if engine is None:
            _pool_disabled = True
            sem.release()
            return None
        return engine


def _release_engine(engine: _Engine) -> None:
    with _pool_lock:
        _pool_idle.append(engine)
    _semaphore().release()


def _reset_pool() -> None:
    """丢弃池内引擎与失败标记；仅供测试与配置热重载。"""
    global _pool_sem, _pool_disabled
    with _pool_lock:
        _pool_idle.clear()
        _pool_sem = None
        _pool_disabled = False
        _backend_failures.clear()


def warmup() -> None:
    """预建并发数量的引擎，避免首批任务各自承担模型加载。"""
    if (settings.ocr_engine or "auto").lower() == "none":
        return
    engines: list[_Engine] = []
    for _ in range(_configured_concurrency()):
        engine = _build_engine()
        if engine is None:
            break
        engines.append(engine)
    if not engines:
        return
    with _pool_lock:
        _pool_idle.extend(engines)


def ocr_image(image_path: str | Path, engine: _Engine | None = None) -> OcrResult:
    borrowed = engine is None
    if borrowed:
        engine = _acquire_engine()
        if engine is None:
            return OcrResult(status="unavailable", engine=None, error="未找到可用的 OCR 引擎")
    started = time.perf_counter()
    try:
        raw_items = engine.run(str(image_path))
    except Exception as exc:
        logger.exception("OCR 失败 %s", image_path)
        return OcrResult(
            status="error",
            engine=engine.name,
            elapsed_ms=int((time.perf_counter() - started) * 1000),
            error=str(exc)[:300],
        )
    finally:
        if borrowed:
            _release_engine(engine)

    width, height = _image_size(str(image_path))
    lines = [
        OcrLine(text=text.strip(), confidence=score, bbox=_normalize_box(box, width, height))
        for box, text, score in raw_items
        if (text or "").strip()
    ]
    return OcrResult(
        status="ok",
        engine=engine.name,
        lines=lines,
        elapsed_ms=int((time.perf_counter() - started) * 1000),
    )
