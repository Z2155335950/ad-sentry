"""FastSAM-s 类别无关实例提案（ONNX，CPU，可选增强）。

吸收 FastSAM「先提案、后分类」的思路：模型本身不判断类别，只给出「图里有
哪些独立物体」；类型交给现有规则与 CLIP（``logo_clip.score``）。与本项目原有
GrabCut 管线互补：

- ``refine``：FastSAM 框与现有同类元素重叠时，用更贴合的实例框替换粗框，
  并用实例 mask 重出轮廓/透明抠图；
- ``supplement``：只把现有元素没覆盖的实例按 CLIP 分类补进空槽。

模型：``SpatialHub/fastsam-onnx`` 的 FastSAM-s ONNX（47MB，权重来自
Ultralytics FastSAM，AGPL-3.0，仅比赛演示/研究用，商用需评估许可）。
下载：``make fetch-fastsam``。默认 off，模型缺失/推理失败一律静默返回空，
不影响原有链路；单图约 0.3s（本机 CPU，16 线程）。
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from PIL import Image

from app.config import settings

logger = logging.getLogger(__name__)

INPUT_SIDE = 1024
MASK_SIDE = 256
MASK_COEFFS = 32

_session = None
_session_failed = False
_lock = threading.Lock()


@dataclass
class Proposal:
    bbox: tuple[float, float, float, float]
    score: float
    mask: np.ndarray | None = None  # bool (MASK_SIDE, MASK_SIDE)，整图坐标


def mode() -> str:
    value = (settings.element_fastsam_mode or "off").strip().lower()
    return value if value in {"off", "refine", "supplement"} else "off"


def available() -> bool:
    return Path(settings.element_fastsam_model).is_file()


def reset() -> None:
    global _session, _session_failed, _cached_image, _cached_proposals
    _session = None
    _session_failed = False
    _cached_image = None
    _cached_proposals = None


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
            threads = int(settings.element_fastsam_threads or 0)
            if threads > 0:
                options.intra_op_num_threads = threads
                options.inter_op_num_threads = 1
            started = time.perf_counter()
            _session = ort.InferenceSession(
                str(settings.element_fastsam_model),
                sess_options=options,
                providers=["CPUExecutionProvider"],
            )
            logger.info("FastSAM 模型已加载（%.2fs）", time.perf_counter() - started)
        except Exception as exc:
            _session_failed = True
            logger.warning("FastSAM 模型加载失败，跳过实例提案: %s", exc)
            return None
    return _session


def _nms(boxes: np.ndarray, scores: np.ndarray, iou_thr: float) -> list[int]:
    order = scores.argsort()[::-1]
    keep: list[int] = []
    while order.size:
        index = int(order[0])
        keep.append(index)
        if order.size == 1:
            break
        rest = order[1:]
        xx1 = np.maximum(boxes[index, 0], boxes[rest, 0])
        yy1 = np.maximum(boxes[index, 1], boxes[rest, 1])
        xx2 = np.minimum(boxes[index, 2], boxes[rest, 2])
        yy2 = np.minimum(boxes[index, 3], boxes[rest, 3])
        inter = np.clip(xx2 - xx1, 0, None) * np.clip(yy2 - yy1, 0, None)
        area_i = (boxes[index, 2] - boxes[index, 0]) * (boxes[index, 3] - boxes[index, 1])
        area_r = (boxes[rest, 2] - boxes[rest, 0]) * (boxes[rest, 3] - boxes[rest, 1])
        iou = inter / np.maximum(area_i + area_r - inter, 1e-9)
        order = rest[iou <= iou_thr]
    return keep


def decode(
    output0: np.ndarray,
    output1: np.ndarray | None = None,
    *,
    conf: float = 0.3,
    iou: float = 0.6,
    max_props: int = 40,
    with_masks: bool = False,
) -> list[Proposal]:
    """YOLOv8-seg 风格输出 → 归一化实例框（可选实例 mask）。

    ``output0`` 形状 ``(1, 4 + 1 + 32, N)``：前 4 行是框，第 5 行（索引 4）
    是前景置信度，第 6–37 行（索引 5–36）是 32 个 mask 系数；``output1`` 为
    ``(1, 32, 256, 256)`` 的 mask 原型。框坐标为 1024 输入像素，输出前统一
    归一化并做面积过滤/NMS。
    """
    pred = np.asarray(output0)[0]
    scores = pred[4]
    boxes_xywh = pred[:4].T
    keep = scores >= conf
    if not keep.any():
        return []
    boxes_xywh, scores = boxes_xywh[keep], scores[keep]
    indexes = np.nonzero(keep)[0]
    cx, cy, w, h = boxes_xywh.T
    boxes = np.stack([cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2], axis=1) / INPUT_SIDE
    boxes = np.clip(boxes, 0.0, 1.0)
    widths = np.clip(boxes[:, 2] - boxes[:, 0], 0, None)
    heights = np.clip(boxes[:, 3] - boxes[:, 1], 0, None)
    areas = widths * heights
    size_ok = (
        (areas >= settings.element_fastsam_min_ratio)
        & (areas <= settings.element_fastsam_max_ratio)
        & (widths >= 0.02)
        & (heights >= 0.02)
    )
    if not size_ok.any():
        return []
    boxes, scores, indexes = boxes[size_ok], scores[size_ok], indexes[size_ok]
    nms_keep = _nms(boxes, scores, iou)
    boxes = boxes[nms_keep]
    scores = scores[nms_keep]
    indexes = indexes[nms_keep]
    # 先大后小：大物体优先占用各类别槽位
    order = np.argsort(-(boxes[:, 2] - boxes[:, 0]) * (boxes[:, 3] - boxes[:, 1]))
    boxes = boxes[order]
    scores = scores[order]
    indexes = indexes[order]
    limit = max(1, int(max_props or 1))
    boxes = boxes[:limit]
    scores = scores[:limit]
    indexes = indexes[:limit]

    masks = None
    if with_masks and output1 is not None:
        protos = np.asarray(output1)[0].reshape(MASK_COEFFS, -1)  # (32, 65536)
        coeffs = pred[5:5 + MASK_COEFFS][:, indexes].T  # (K, 32)
        logits = coeffs @ protos  # (K, 65536)
        masks = (logits.reshape(-1, MASK_SIDE, MASK_SIDE) > 0.0)

    proposals: list[Proposal] = []
    for position, (box, score) in enumerate(zip(boxes, scores, strict=False)):
        mask = masks[position] if masks is not None else None
        proposals.append(
            Proposal(
                bbox=(float(box[0]), float(box[1]), float(box[2]), float(box[3])),
                score=float(score),
                mask=mask,
            )
        )
    return proposals


def propose(
    image: Image.Image, *, with_masks: bool = False, force: bool = False
) -> list[Proposal]:
    """对整图产出实例提案；失败返回空列表（增强项，不打断主链路）。

    ``force=True`` 时忽略 ``ELEMENT_FASTSAM_MODE=off``，供「产品框精修」这类
    只借用实例提案、不启用全局 FastSAM 增强的路径使用。
    """
    if (not force and mode() == "off") or not available():
        return []
    session = load_session()
    if session is None:
        return []
    try:
        side = INPUT_SIDE
        array = np.asarray(image.convert("RGB").resize((side, side)), dtype=np.float32)
        tensor = array.transpose(2, 0, 1)[None] / 255.0
        started = time.perf_counter()
        outputs = session.run(None, {session.get_inputs()[0].name: tensor})
        proposals = decode(
            outputs[0],
            outputs[1] if len(outputs) > 1 else None,
            conf=float(settings.element_fastsam_conf),
            iou=float(settings.element_fastsam_iou),
            max_props=settings.element_fastsam_max_props,
            with_masks=with_masks,
        )
        logger.debug(
            "FastSAM 提案 %d 个 %.2fs", len(proposals), time.perf_counter() - started
        )
        return proposals
    except Exception as exc:  # 提案失败不影响原有拆分
        logger.warning("FastSAM 推理失败，跳过实例提案: %s", exc)
        return []


def full_size_mask(proposal: Proposal, size: tuple[int, int]) -> np.ndarray | None:
    """把 256×256 实例 mask 放到原图尺寸（uint8 0/255），供轮廓/抠图使用。"""
    if proposal.mask is None:
        return None
    try:
        import cv2

        width, height = size
        mask = cv2.resize(
            proposal.mask.astype(np.uint8) * 255,
            (width, height),
            interpolation=cv2.INTER_LINEAR,
        )
        return (mask > 127).astype(np.uint8) * 255
    except Exception:
        return None


def _iou(left, right) -> float:
    xx1, yy1 = max(left[0], right[0]), max(left[1], right[1])
    xx2, yy2 = min(left[2], right[2]), min(left[3], right[3])
    inter = max(0.0, xx2 - xx1) * max(0.0, yy2 - yy1)
    area_l = (left[2] - left[0]) * (left[3] - left[1])
    area_r = (right[2] - right[0]) * (right[3] - right[1])
    return inter / max(area_l + area_r - inter, 1e-9)


_cached_image = None
_cached_proposals: list[Proposal] | None = None
_cache_lock = threading.Lock()


def proposals_for(image: Image.Image, *, force: bool = False) -> list[Proposal]:
    """同一张图在一次拆分里只推理一次（提案与人工框贴边共用）。

    ``force`` 允许在全局 FastSAM 模式关闭时复用/触发实例提案（产品框精修）。
    缓存里有非空提案时优先复用，避免同一张图推理两次。
    """
    global _cached_image, _cached_proposals
    with _cache_lock:
        if _cached_image is image and (_cached_proposals or not force):
            return _cached_proposals or []
    proposals = (
        propose(image, with_masks=True, force=True)
        if force
        else propose(image, with_masks=True)
    )
    with _cache_lock:
        if proposals or not force:
            _cached_image = image
            _cached_proposals = proposals
    return proposals


def mask_for_bbox(
    image: Image.Image, bbox: tuple[float, float, float, float]
) -> np.ndarray | None:
    """人工框选贴边：选出与该框最贴合的实例 mask，并裁到框内。

    吸收 SAM 系「box prompt」用法（FastSAM 没有 prompt 接口，用实例框 IoU 匹配
    近似）；IoU 不足或实例 mask 在框内覆盖过小时返回 None，由调用方回退 GrabCut。
    """
    if mode() == "off" or not available():
        return None
    proposals = proposals_for(image)
    if not proposals:
        return None
    threshold = float(settings.element_fastsam_supplement_iou)
    best: tuple[float, Proposal] | None = None
    for proposal in proposals:
        overlap = _iou(proposal.bbox, bbox)
        if overlap >= threshold and (best is None or overlap > best[0]):
            best = (overlap, proposal)
    if best is None:
        return None
    mask = full_size_mask(best[1], image.size)
    if mask is None:
        return None
    width, height = image.size
    x1 = max(0, min(width - 2, int(bbox[0] * width)))
    y1 = max(0, min(height - 2, int(bbox[1] * height)))
    x2 = max(x1 + 2, min(width, int(bbox[2] * width)))
    y2 = max(y1 + 2, min(height, int(bbox[3] * height)))
    cropped = np.zeros_like(mask)
    cropped[y1:y2, x1:x2] = mask[y1:y2, x1:x2]
    coverage = float((cropped > 0).sum()) / max(1, (x2 - x1) * (y2 - y1))
    if coverage < 0.10:
        return None
    return cropped


def warmup() -> float | None:
    if mode() == "off" or not available():
        return None
    session = load_session()
    if session is None:
        return None
    started = time.perf_counter()
    image = Image.new("RGB", (64, 64), (240, 240, 240))
    propose(image)
    elapsed = time.perf_counter() - started
    logger.info("FastSAM 预热完成 %.2fs", elapsed)
    return elapsed
