"""FastSAM 实例提案：输出解码、失败回退与元素拆分接入。"""

from __future__ import annotations

import numpy as np
from app.config import settings
from app.pipeline import elements, fastsam
from PIL import Image

COEFFS = fastsam.MASK_COEFFS


def _output0(boxes: list[tuple[float, float, float, float, float]]) -> np.ndarray:
    """boxes: (cx, cy, w, h, score)，返回 (1, 4+1+32, N) 的 YOLO-seg 输出。"""
    anchors = len(boxes)
    out = np.zeros((1, 4 + 1 + COEFFS, anchors), dtype=np.float32)
    for index, (cx, cy, w, h, score) in enumerate(boxes):
        out[0, 0, index] = cx
        out[0, 1, index] = cy
        out[0, 2, index] = w
        out[0, 3, index] = h
        out[0, 4, index] = score
    return out


def test_decode_normalizes_boxes_and_nms():
    output0 = _output0(
        [
            (512, 512, 512, 512, 0.90),
            (514, 510, 500, 500, 0.80),  # 与第一个几乎重合，NMS 去掉
            (100, 100, 100, 100, 0.10),  # 低于阈值
        ]
    )
    proposals = fastsam.decode(output0, None, conf=0.3, iou=0.6, max_props=10)
    assert len(proposals) == 1
    x1, y1, x2, y2 = proposals[0].bbox
    assert abs(x1 - 0.25) < 1e-4 and abs(y1 - 0.25) < 1e-4
    assert abs(x2 - 0.75) < 1e-4 and abs(y2 - 0.75) < 1e-4
    assert abs(proposals[0].score - 0.90) < 1e-5


def test_decode_area_filter_drops_tiny_and_full_frame():
    output0 = _output0(
        [
            (512, 512, 1020, 1020, 0.9),  # 几乎整图，超过 max_ratio
            (512, 512, 30, 30, 0.9),  # 过小
            (512, 512, 500, 500, 0.9),
        ]
    )
    proposals = fastsam.decode(output0, None, conf=0.3, iou=0.6, max_props=10)
    assert len(proposals) == 1


def test_decode_masks_from_prototypes():
    output0 = _output0([(512, 512, 512, 512, 0.9)])
    output0[0, 5, 0] = 1.0  # 只激活原型 0（系数从第 5 行开始）
    output1 = np.zeros((1, COEFFS, 256, 256), dtype=np.float32)
    output1[0, 0] = 1.0  # 原型 0 全图正响应
    proposal = fastsam.decode(output0, output1, conf=0.3, iou=0.6, max_props=10, with_masks=True)[0]
    assert proposal.mask is not None and proposal.mask.shape == (256, 256)
    assert bool(proposal.mask.all())


def test_decode_reads_score_from_row_4_not_last_row():
    output0 = np.zeros((1, 4 + 1 + COEFFS, 1), dtype=np.float32)
    output0[0, 2:4, 0] = 512  # 整图框
    output0[0, 4 + COEFFS, 0] = 0.99  # 最后一行的系数，不是置信度
    assert fastsam.decode(output0, None, conf=0.3) == []

    output0[0, 4, 0] = 0.99  # 第 5 行才是置信度
    assert len(fastsam.decode(output0, None, conf=0.3)) == 1


def test_decode_does_not_use_score_as_mask_coefficient():
    output0 = _output0([(512, 512, 512, 512, 0.9)])
    output0[0, 4 + COEFFS, 0] = 1.0  # 最后一个系数激活原型 31
    output1 = np.zeros((1, COEFFS, 256, 256), dtype=np.float32)
    output1[0, 0] = 1.0  # 只有原型 0 正响应
    proposal = fastsam.decode(
        output0, output1, conf=0.3, iou=0.6, max_props=10, with_masks=True
    )[0]
    # 如果置信度被当成第 0 个系数，原型 0 会被点亮，mask 全真
    assert proposal.mask is not None and not bool(proposal.mask.any())


def test_unavailable_without_model(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "element_fastsam_mode", "refine")
    monkeypatch.setattr(settings, "element_fastsam_model", tmp_path / "missing.onnx")
    fastsam.reset()
    assert not fastsam.available()
    assert fastsam.propose(Image.new("RGB", (64, 64), (255, 255, 255))) == []
    assert fastsam.warmup() is None


def _proposal(box, label_score, mask=None):
    return fastsam.Proposal(bbox=box, score=label_score, mask=mask)


def _enable_fastsam(monkeypatch, tmp_path, mode="refine", proposals=None, labels=None):
    model = tmp_path / "fastsam.onnx"
    model.write_bytes(b"stub")
    monkeypatch.setattr(settings, "element_fastsam_mode", mode)
    monkeypatch.setattr(settings, "element_fastsam_model", model)
    fastsam.reset()
    monkeypatch.setattr(elements.logo_clip, "available", lambda: True)
    monkeypatch.setattr(
        elements.fastsam,
        "propose",
        lambda image, with_masks=False: proposals or [],
    )
    monkeypatch.setattr(
        elements.logo_clip, "score", lambda image, boxes: labels or []
    )


def test_refine_replaces_same_kind_coarse_box(monkeypatch, tmp_path):
    coarse = elements.ElementCandidate(
        kind="product", bbox=(0.10, 0.10, 0.90, 0.90), label="产品主体",
        confidence=0.55, source="auto:cutout",
    )
    _enable_fastsam(
        monkeypatch, tmp_path, "refine",
        proposals=[_proposal((0.25, 0.25, 0.75, 0.75), 0.9)],
        labels=[("product", 0.8)],
    )
    image = Image.new("RGB", (320, 240), (240, 240, 240))
    updated = elements._fastsam_candidates(image, [coarse])
    assert len(updated) == 1
    assert updated[0].source == "auto:fastsam:refine"
    assert updated[0].bbox == (0.25, 0.25, 0.75, 0.75)


def test_supplement_fills_empty_slot_but_skips_same_kind_overlap(monkeypatch, tmp_path):
    product = elements.ElementCandidate(
        kind="product", bbox=(0.10, 0.10, 0.90, 0.90), label="产品主体",
        confidence=0.55, source="auto:cutout",
    )
    _enable_fastsam(
        monkeypatch, tmp_path, "supplement",
        proposals=[
            _proposal((0.20, 0.20, 0.70, 0.70), 0.9),  # product，与现有产品重叠 → 跳过
            _proposal((0.05, 0.05, 0.40, 0.60), 0.9),  # person，空槽 → 补入
        ],
        labels=[("product", 0.8), ("person", 0.7)],
    )
    image = Image.new("RGB", (320, 240), (240, 240, 240))
    updated = elements._fastsam_candidates(image, [product])
    kinds = [candidate.kind for candidate in updated]
    assert kinds.count("product") == 1
    assert kinds.count("person") == 1
    person = next(candidate for candidate in updated if candidate.kind == "person")
    assert person.source == "auto:fastsam"


def test_clip_below_threshold_is_ignored(monkeypatch, tmp_path):
    _enable_fastsam(
        monkeypatch, tmp_path, "refine",
        proposals=[_proposal((0.2, 0.2, 0.6, 0.6), 0.9)],
        labels=[("logo", 0.1)],
    )
    image = Image.new("RGB", (320, 240), (240, 240, 240))
    updated = elements._fastsam_candidates(image, [])
    assert updated == []


def test_mask_for_bbox_picks_overlapping_instance(monkeypatch, tmp_path):
    model = tmp_path / "fastsam.onnx"
    model.write_bytes(b"stub")
    monkeypatch.setattr(settings, "element_fastsam_mode", "refine")
    monkeypatch.setattr(settings, "element_fastsam_model", model)
    fastsam.reset()
    mask = np.zeros((256, 256), dtype=bool)
    mask[64:192, 64:192] = True
    proposal = fastsam.Proposal(bbox=(0.25, 0.25, 0.75, 0.75), score=0.9, mask=mask)
    monkeypatch.setattr(
        fastsam, "propose", lambda image, with_masks=False: [proposal]
    )

    image = Image.new("RGB", (200, 200), (255, 255, 255))
    picked = fastsam.mask_for_bbox(image, (0.2, 0.2, 0.8, 0.8))
    assert picked is not None and picked.shape == (200, 200)
    assert (picked > 0).any()
    # 框与实例完全不重叠 → 不硬凑 mask
    assert fastsam.mask_for_bbox(image, (0.85, 0.85, 1.0, 1.0)) is None


def test_budget_caps_supplement_additions(monkeypatch, tmp_path):
    _enable_fastsam(
        monkeypatch, tmp_path, "supplement",
        proposals=[
            _proposal((0.02, 0.02, 0.30, 0.55), 0.9),
            _proposal((0.60, 0.05, 0.95, 0.60), 0.8),
        ],
        labels=[("person", 0.8), ("person", 0.7)],
    )
    monkeypatch.setattr(settings, "element_fastsam_max_elements", 1)
    image = Image.new("RGB", (320, 240), (240, 240, 240))
    updated = elements._fastsam_candidates(image, [])
    assert [candidate.kind for candidate in updated] == ["person"]
