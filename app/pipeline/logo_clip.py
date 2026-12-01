"""可选 CLIP 视觉能力：logo 候选复核 + 元素类型纠正。

- logo 复核：从强梯度区域提案，零样本判断是否为品牌 logo；
- 类型纠正：对自动产出的元素组件在 logo/product/decoration 里重新归类（只改类型不改框）。
- 模型：Xenova/clip-vit-base-patch32 的 int8 量化视觉编码器（约 89MB，MIT），不进仓库；
  用 ``make fetch-logo-clip`` 下载到 ``data/models/clip_vit_b32_vision_quantized.onnx``；
  fp32 版约 351MB 可选（``--fp32``），但 prompt 嵌入由 int8 文本编码器生成，实测配 fp32
  视觉模型误报明显增多，默认用 int8；
- 固定 prompt 集与文本嵌入随仓库（``app/resources/clip_logo_prompts.json``，约 80KB），
  运行时只加载视觉编码器，不依赖 torch / open_clip，也不调用任何外部服务；
- 两者默认都 off；模型缺失、加载或推理失败一律返回空结果，不影响原有链路；
- logo 候选提案：Sobel 梯度 → 水平膨胀合并字块 → 连通域，取顶部/底部带的紧凑区域；
  CLIP 的 logo 概率 ≥ ``LOGO_CLIP_THRESHOLD`` 才升级成 logo 元素。
  17 条代理集标定：阈值 0.6 + 边缘带过滤 → 净新增 4 个 logo 真值、2 个误报。
- 类型纠正标定：真值裁剪 top-1 product 85%、logo 78%、decoration 67%、person 33%，
  所以 person 不交给 CLIP；17 条代理集 +2 命中、不新增预测框。
"""

from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path

import numpy as np
from PIL import Image

from app.config import settings

logger = logging.getLogger(__name__)

PROMPTS_PATH = Path(__file__).resolve().parents[1] / "resources" / "clip_logo_prompts.json"
MEAN = np.array([0.48145466, 0.4578275, 0.40821073], dtype=np.float32)
STD = np.array([0.26862954, 0.26130258, 0.27577711], dtype=np.float32)
INPUT_SIDE = 224
CANDIDATE_CAP = 10
EDGE_BAND = 0.2  # 中心点在上 20% / 下 35% 之外不收
LOWER_BAND = 0.65

_session = None
_session_failed = False
_lock = threading.Lock()
_prompts: tuple[list[str], np.ndarray] | None = None


KIND_LABELS = ("logo", "product", "decoration")


def mode() -> str:
    value = (settings.logo_clip_mode or "off").strip().lower()
    return value if value in {"off", "candidates"} else "off"


def kind_mode() -> str:
    value = (settings.element_clip_kind_mode or "off").strip().lower()
    return value if value in {"off", "candidates"} else "off"


def enabled() -> bool:
    """任一 CLIP 用途开启；worker 预热和模型加载都看这个。"""
    return mode() != "off" or kind_mode() != "off"


def available() -> bool:
    """模型文件存在即可加载；用途开关由调用方（logo 复核 / 类型纠正）各自判断。"""
    return Path(settings.logo_clip_model).is_file()


def reset() -> None:
    global _session, _session_failed, _prompts
    _session = None
    _session_failed = False
    _prompts = None


def load_session():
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
            threads = int(settings.logo_clip_threads or 0)
            if threads > 0:
                options.intra_op_num_threads = threads
                options.inter_op_num_threads = 1
            started = time.perf_counter()
            _session = ort.InferenceSession(
                str(settings.logo_clip_model),
                sess_options=options,
                providers=["CPUExecutionProvider"],
            )
            logger.info(
                "CLIP logo 模型已加载（%.2fs）", time.perf_counter() - started
            )
        except Exception as exc:
            _session_failed = True
            logger.warning("CLIP logo 模型加载失败，跳过视觉复核: %s", exc)
            return None
    return _session


def _load_prompts() -> tuple[list[str], np.ndarray] | None:
    global _prompts
    if _prompts is not None:
        return _prompts
    try:
        payload = json.loads(PROMPTS_PATH.read_text(encoding="utf-8"))
        order = payload.get("label_order") or list((payload.get("labels") or {}).keys())
        vectors = np.array(
            [payload["labels"][label] for label in order], dtype=np.float32
        )
        vectors /= np.maximum(np.linalg.norm(vectors, axis=1, keepdims=True), 1e-6)
        _prompts = (list(order), vectors)
    except Exception as exc:
        logger.warning("CLIP prompt 嵌入读取失败: %s", exc)
        _prompts = None
    return _prompts


def _preprocess(image: Image.Image, bbox) -> np.ndarray | None:
    width, height = image.size
    x1, y1, x2, y2 = bbox
    left = max(0, min(width - 2, int(x1 * width)))
    top = max(0, min(height - 2, int(y1 * height)))
    right = max(left + 2, min(width, int(x2 * width)))
    bottom = max(top + 2, min(height, int(y2 * height)))
    crop = image.convert("RGB").crop((left, top, right, bottom))
    side = max(crop.size)
    canvas = Image.new("RGB", (side, side), (127, 127, 127))
    canvas.paste(crop, ((side - crop.width) // 2, (side - crop.height) // 2))
    arr = np.asarray(canvas.resize((INPUT_SIDE, INPUT_SIDE), Image.BICUBIC), dtype=np.float32)
    arr = (arr / 255.0 - MEAN) / STD
    return arr.transpose(2, 0, 1)


def proposals(
    image: Image.Image, limit: int | None = None
) -> list[tuple[float, float, float, float]]:
    """强梯度连通域提案：只收顶部/底部带的紧凑区域，返回归一化 bbox。"""
    try:
        import cv2

        arr = cv2.cvtColor(np.array(image.convert("RGB")), cv2.COLOR_RGB2BGR)
    except Exception:
        return []
    gray = cv2.cvtColor(arr, cv2.COLOR_BGR2GRAY)
    gx = cv2.Sobel(gray, cv2.CV_32F, 1, 0)
    gy = cv2.Sobel(gray, cv2.CV_32F, 0, 1)
    magnitude = cv2.magnitude(gx, gy)
    if magnitude.size == 0 or float(magnitude.max()) <= 0:
        return []
    mask = (magnitude > np.percentile(magnitude, 92)).astype(np.uint8) * 255
    mask = cv2.dilate(mask, cv2.getStructuringElement(cv2.MORPH_RECT, (15, 3)), 1)
    mask = cv2.morphologyEx(
        mask, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (9, 5))
    )
    count, _labels, stats, _ = cv2.connectedComponentsWithStats(mask, 8)
    height, width = gray.shape
    found: list[tuple[float, int]] = []
    for index in range(1, count):
        x, y, w, h, area = stats[index]
        if w < 0.03 * width or h < 0.012 * height:
            continue
        ratio = area / float(width * height)
        if ratio < 0.0015 or ratio > 0.25:
            continue
        if w / h < 0.3 or w / h > 12:
            continue
        center_y = (y + h / 2) / height
        if EDGE_BAND <= center_y <= LOWER_BAND:
            continue
        norm_w, norm_h = w / width, h / height
        if norm_w < 0.02 or norm_w > 0.5 or norm_h < 0.008 or norm_h > 0.3:
            continue
        found.append(
            (
                (x / width, y / height, (x + w) / width, (y + h) / height),
                int(area),
            )
        )
    found.sort(key=lambda item: item[1], reverse=True)
    limit = max(1, int(limit or settings.logo_clip_max_candidates or CANDIDATE_CAP))
    return [bbox for bbox, _ in found[:limit]]


def score(
    image: Image.Image,
    boxes: list[tuple[float, float, float, float]],
    *,
    labels: list[str] | tuple[str, ...] | None = None,
) -> list[tuple[str, float]]:
    """对每个候选返回 (最可能的标签, 概率)；不可用或失败返回空列表。

    ``labels`` 限定比较的标签子集（如类型纠正只看 logo/product/decoration）；
    子集里没有的标签不参与 softmax，避免 watermark/text prompt 抢走组件框。
    """
    if not boxes or not available():
        return []
    session = load_session()
    prompts = _load_prompts()
    if session is None or prompts is None:
        return []
    names, text_vectors = prompts
    if labels:
        wanted = [label for label in labels if label in names]
        if not wanted:
            return []
        indices = [names.index(label) for label in wanted]
        names = wanted
        text_vectors = text_vectors[indices]
    try:
        prepared = [
            (index, _preprocess(image, bbox)) for index, bbox in enumerate(boxes)
        ]
        batch = [(index, item) for index, item in prepared if item is not None]
        if not batch:
            return []
        tensor = np.stack([item for _index, item in batch]).astype(np.float32)
        started = time.perf_counter()
        embeds = session.run(None, {session.get_inputs()[0].name: tensor})[0]
        embeds = embeds / np.maximum(np.linalg.norm(embeds, axis=1, keepdims=True), 1e-6)
        logits = 100.0 * embeds @ text_vectors.T
        logits -= logits.max(axis=1, keepdims=True)
        probs = np.exp(logits)
        probs /= probs.sum(axis=1, keepdims=True)
        logger.debug(
            "CLIP 复核 %d 个候选 %.2fs", len(batch), time.perf_counter() - started
        )
    except Exception as exc:
        logger.warning("CLIP 推理失败，跳过视觉复核: %s", exc)
        return []
    # 预处理失败的框保留占位，保证返回值与输入 boxes 一一对应
    results: list[tuple[str, float]] = [("", 0.0) for _ in boxes]
    for (index, _item), row in zip(batch, probs, strict=True):
        results[index] = (names[int(row.argmax())], float(row.max()))
    return results


def classify_kinds(
    image: Image.Image, boxes: list[tuple[float, float, float, float]]
) -> list[tuple[str, float]]:
    """元素类型纠正：只在 logo / product / decoration 三选一里取最高分。"""
    return score(image, boxes, labels=KIND_LABELS)


def warmup() -> float | None:
    if not available():
        return None
    session = load_session()
    if session is None:
        return None
    started = time.perf_counter()
    result = score(Image.new("RGB", (64, 64), (240, 240, 240)), [(0.0, 0.0, 1.0, 1.0)])
    if not result:
        return None
    elapsed = time.perf_counter() - started
    logger.info("CLIP logo 预热完成 %.2fs", elapsed)
    return elapsed
