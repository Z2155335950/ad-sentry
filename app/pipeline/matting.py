"""可选 BiRefNet 抠图：给元素拆分提供前景/背景概率与贴边 alpha。

- 模型不进仓库（约 224MB）；用 ``make fetch-matter`` 或
  ``python scripts/fetch_matter_model.py`` 下载到 ``data/models/birefnet_lite.onnx``；
- 未启用 / 没有模型 / 没装 onnxruntime / 推理失败时一律返回 ``None``，
  调用方（``app/pipeline/elements.py``）回退原有 GrabCut，不打断流水线；
- 单进程内 ONNX 会话只建一次；概率图按内容摘要做 4 张的 LRU 缓存，
  避免同图的人工框选/多人脸重复推理；
- 模型：BiRefNet（MIT，ZhengPeng7/BiRefNet，swin_v1_tiny 轻量权重，
  ONNX 导出见 https://huggingface.co/onnx-community/BiRefNet_lite-ONNX ）。
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from collections import OrderedDict
from pathlib import Path

import numpy as np
from PIL import Image

from app.config import settings

logger = logging.getLogger(__name__)

MEAN = np.array([0.485, 0.456, 0.406], dtype=np.float32)
STD = np.array([0.229, 0.224, 0.225], dtype=np.float32)
_CACHE_MAX = 4

_session = None
_session_failed = False
_cache: OrderedDict[str, np.ndarray] = OrderedDict()
_lock = threading.Lock()
_cache_lock = threading.Lock()


def model_path() -> Path:
    return Path(settings.element_matter_model)


def mode() -> str:
    value = (settings.element_matter_mode or "off").strip().lower()
    return value if value in {"off", "cutout", "split"} else "off"


def available() -> bool:
    """已启用（cutout/split）且模型文件存在才算可用；不触发加载。"""
    if mode() == "off":
        return False
    return model_path().is_file()


def load_session():
    """懒加载 ONNX 会话；失败后不再重试（避免每张图都卡在加载上）。"""
    global _session, _session_failed
    if _session is not None:
        return _session
    if _session_failed:
        return None
    with _lock:
        if _session is not None:
            return _session
        try:
            import onnxruntime as ort

            options = ort.SessionOptions()
            threads = int(settings.element_matter_threads or 0)
            if threads > 0:
                options.intra_op_num_threads = threads
                options.inter_op_num_threads = 1
            started = time.perf_counter()
            _session = ort.InferenceSession(
                str(model_path()),
                sess_options=options,
                providers=["CPUExecutionProvider"],
            )
            logger.info(
                "BiRefNet 抠图模型已加载（%.2fs，%s）",
                time.perf_counter() - started,
                model_path(),
            )
        except Exception as exc:
            _session_failed = True
            logger.warning("BiRefNet 抠图模型加载失败，回退 GrabCut: %s", exc)
            return None
    return _session


def reset() -> None:
    """清空会话与缓存（单测与模型热替换用）。"""
    global _session, _session_failed
    _session = None
    _session_failed = False
    with _cache_lock:
        _cache.clear()


def _digest(image: Image.Image) -> str:
    hasher = hashlib.sha1()
    hasher.update(f"{image.width}x{image.height}".encode())
    hasher.update(image.tobytes())
    return hasher.hexdigest()


def predict(image: Image.Image, *, session=None) -> np.ndarray | None:
    """返回原图尺寸的 float32 前景概率图（0–1）；不可用或失败返回 None。"""
    if not available():
        return None
    sess = session if session is not None else load_session()
    if sess is None:
        return None
    key = _digest(image)
    with _cache_lock:
        cached = _cache.get(key)
        if cached is not None:
            _cache.move_to_end(key)
            return cached
    try:
        import cv2

        side = max(256, int(settings.element_matter_input_side or 1024))
        rgb = np.asarray(image.convert("RGB"))
        sample = np.asarray(
            Image.fromarray(rgb).resize((side, side), Image.BILINEAR), dtype=np.float32
        )
        batch = ((sample / 255.0 - MEAN) / STD).transpose(2, 0, 1)[None]
        started = time.perf_counter()
        input_name = sess.get_inputs()[0].name
        logits = sess.run(None, {input_name: batch})[0][0, 0]
        prob = 1.0 / (1.0 + np.exp(-logits))
        prob = cv2.resize(prob, (image.width, image.height), interpolation=cv2.INTER_LINEAR)
        prob = np.clip(prob.astype(np.float32), 0.0, 1.0)
        logger.debug(
            "BiRefNet 抠图完成 %.2fs %sx%s",
            time.perf_counter() - started,
            image.width,
            image.height,
        )
    except Exception as exc:
        logger.warning("BiRefNet 推理失败，回退 GrabCut: %s", exc)
        return None
    with _cache_lock:
        _cache[key] = prob
        while len(_cache) > _CACHE_MAX:
            _cache.popitem(last=False)
    return prob


def warmup() -> float | None:
    """启动预热：跑一次小图，避免首个真实请求承担图优化与内存分配。"""
    if not available():
        return None
    sess = load_session()
    if sess is None:
        return None
    started = time.perf_counter()
    try:
        predict(Image.new("RGB", (64, 64), (240, 240, 240)), session=sess)
    except Exception as exc:
        logger.warning("BiRefNet 预热失败: %s", exc)
        return None
    elapsed = time.perf_counter() - started
    logger.info("BiRefNet 预热完成 %.2fs", elapsed)
    return elapsed
