#!/usr/bin/env python3
"""FastSAM-s 提案 + CLIP 分类 vs 现有拆分管线：17 条代理集盲测（研究用）。

回答：把 FastSAM 当作「先提案」、现有 CLIP 六类 prompt 当「后分类」，
作为现有 ``split_frame`` 的补充，能否提升前景召回且精确率不明显下降。

模型：
- ``data/models/fastsam_s.onnx``（FastSAM-s，AGPL-3.0，仅比赛演示用）
- ``data/models/clip_vit_b32_vision_quantized.onnx``（现有 CLIP，MIT）

用法：
    python -I scripts/eval_fastsam_clip.py
    python -I scripts/eval_fastsam_clip.py --conf 0.3 --clip-thr 0.5
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.eval import metrics  # noqa: E402
from app.pipeline import elements as element_pipeline  # noqa: E402
from app.pipeline import logo_clip, ocr  # noqa: E402

MANIFEST = ROOT / "fixtures" / "eval_blind" / "digitaling_public_ads" / "manifest_reviewed.jsonl"
MODEL = ROOT / "data" / "models" / "fastsam_s.onnx"
BACKGROUND = "background"


def nms(boxes: np.ndarray, scores: np.ndarray, iou_thr: float) -> list[int]:
    order = scores.argsort()[::-1]
    keep: list[int] = []
    while order.size:
        i = int(order[0])
        keep.append(i)
        if order.size == 1:
            break
        rest = order[1:]
        xx1 = np.maximum(boxes[i, 0], boxes[rest, 0])
        yy1 = np.maximum(boxes[i, 1], boxes[rest, 1])
        xx2 = np.minimum(boxes[i, 2], boxes[rest, 2])
        yy2 = np.minimum(boxes[i, 3], boxes[rest, 3])
        inter = np.clip(xx2 - xx1, 0, None) * np.clip(yy2 - yy1, 0, None)
        area_i = (boxes[i, 2] - boxes[i, 0]) * (boxes[i, 3] - boxes[i, 1])
        area_r = (boxes[rest, 2] - boxes[rest, 0]) * (boxes[rest, 3] - boxes[rest, 1])
        iou = inter / np.maximum(area_i + area_r - inter, 1e-9)
        order = rest[iou <= iou_thr]
    return keep


def fastsam_boxes(sess, image, conf: float, iou_thr: float) -> list[tuple[list[float], float]]:
    x = np.asarray(image.resize((1024, 1024)), dtype=np.float32).transpose(2, 0, 1)[None] / 255.0
    out0, _ = sess.run(None, {"images": x})
    pred = out0[0]
    boxes_xywh = pred[:4].T
    scores = pred[36]
    mask = scores >= conf
    boxes_xywh, scores = boxes_xywh[mask], scores[mask]
    cx, cy, w, h = boxes_xywh.T
    boxes = np.stack([cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2], axis=1) / 1024.0
    boxes = np.clip(boxes, 0.0, 1.0)
    keep = nms(boxes, scores, iou_thr)
    ordered = sorted(((boxes[i].tolist(), float(scores[i])) for i in keep), key=lambda t: -t[1])
    return ordered


def area_ok(box: list[float]) -> bool:
    w, h = box[2] - box[0], box[3] - box[1]
    area = w * h
    return 0.002 <= area <= 0.85 and w >= 0.02 and h >= 0.02


def bbox_iou(a, b) -> float:
    return metrics.bbox_iou(a, b)


def evaluate(entries, *, conf: float, nms_iou: float, clip_thr: float, max_props: int,
             allowed: set[str], supplement_iou: float) -> dict:
    import onnxruntime as ort
    from PIL import Image

    sess = ort.InferenceSession(str(MODEL), providers=["CPUExecutionProvider"])
    stats = {name: {"truth": 0, "pred": 0, "hit": 0} for name in ("baseline", "fastclip", "union")}
    per_item = []
    latencies = []
    clip_scores_hit = []
    for entry in entries:
        path = ROOT / entry["path"]
        image = Image.open(path).convert("RGB")
        t0 = time.time()
        ocr_result = ocr.ocr_image(path)
        ocr_lines = [line.to_dict() for line in ocr_result.lines]
        base = element_pipeline.split_frame(
            path, ocr_lines=ocr_lines, signals=[], frame_meta={"index": 0, "timestamp": 0.0}
        )
        base_preds = [
            {"kind": c.kind, "bbox": [round(v, 4) for v in c.bbox], "label": c.label}
            for c in base
        ]
        props = fastsam_boxes(sess, image, conf, nms_iou)
        candidates = [box for box, _ in props if area_ok(box)]
        # 去掉与现有元素重叠的提案；再按面积从大到小截断
        candidates = [
            box for box in candidates
            if all(bbox_iou(box, p["bbox"]) < supplement_iou for p in base_preds)
        ]
        candidates.sort(key=lambda b: -((b[2] - b[0]) * (b[3] - b[1])))
        candidates = candidates[:max_props]
        scored = logo_clip.score(image, candidates)
        fast_preds = []
        for box, (label, prob) in zip(candidates, scored, strict=False):
            if prob >= clip_thr and label in allowed:
                fast_preds.append({"kind": label, "bbox": [round(v, 4) for v in box],
                                   "label": f"clip:{label}", "prob": round(prob, 3)})
        latency = time.time() - t0
        latencies.append(latency)

        truth = [e for e in entry.get("elements") or [] if e.get("kind") != BACKGROUND]

        def score(preds, name, truth=truth):
            matched = 0
            used = set()
            for item in truth:
                best = None
                for idx, pred in enumerate(preds):
                    if idx in used or pred["kind"] != item["kind"]:
                        continue
                    iou = bbox_iou(item["bbox"], pred["bbox"])
                    if iou >= 0.3 and (best is None or iou > best[0]):
                        best = (iou, idx)
                if best:
                    used.add(best[1])
                    matched += 1
            fg_preds = [p for p in preds if p["kind"] != BACKGROUND]
            stats[name]["truth"] += len(truth)
            stats[name]["pred"] += len(fg_preds)
            stats[name]["hit"] += matched
            return matched, len(fg_preds)

        b_hit, b_pred = score(base_preds, "baseline")
        f_hit, f_pred = score(fast_preds, "fastclip")
        u_hit, u_pred = score(base_preds + fast_preds, "union")
        # CLIP 对「能匹配真值」的提案的分类正确率
        for fp in fast_preds:
            for item in truth:
                if fp["kind"] == item["kind"] and bbox_iou(fp["bbox"], item["bbox"]) >= 0.3:
                    clip_scores_hit.append(fp["prob"])
                    break
        per_item.append({
            "id": entry["id"], "truth": len(truth),
            "baseline_hit": b_hit, "baseline_pred": b_pred,
            "fastclip_hit": f_hit, "fastclip_pred": f_pred,
            "union_hit": u_hit, "union_pred": u_pred,
            "candidates": len(candidates), "latency_s": round(latency, 2),
        })
        print(f"{entry['id']}: truth {len(truth)} | base {b_hit}/{b_pred} | "
              f"fast {f_hit}/{f_pred} | union {u_hit}/{u_pred} | "
              f"cand {len(candidates)} {latency:.1f}s")

    def agg(name):
        s = stats[name]
        return {
            "recall": round(s["hit"] / s["truth"], 4) if s["truth"] else 0.0,
            "precision": round(s["hit"] / s["pred"], 4) if s["pred"] else 0.0,
            "hit": s["hit"], "truth": s["truth"], "pred": s["pred"],
        }

    summary = {
        "conf": conf, "nms_iou": nms_iou, "clip_thr": clip_thr,
        "max_props": max_props, "allowed": sorted(allowed), "supplement_iou": supplement_iou,
        "baseline": agg("baseline"), "fastclip": agg("fastclip"), "union": agg("union"),
        "latency_p50": round(statistics.median(latencies), 2),
        "latency_p90": round(sorted(latencies)[int(len(latencies) * 0.9) - 1], 2),
        "per_item": per_item,
    }
    return summary


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--conf", type=float, default=0.3)
    parser.add_argument("--nms-iou", type=float, default=0.6)
    parser.add_argument("--clip-thr", type=float, default=0.5)
    parser.add_argument("--max-props", type=int, default=40)
    parser.add_argument("--allowed", default="person,product,logo,decoration")
    parser.add_argument("--supplement-iou", type=float, default=0.3)
    parser.add_argument("--save", default="")
    args = parser.parse_args()
    entries = [
        json.loads(line)
        for line in MANIFEST.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    summary = evaluate(
        entries, conf=args.conf, nms_iou=args.nms_iou, clip_thr=args.clip_thr,
        max_props=args.max_props, allowed=set(args.allowed.split(",")),
        supplement_iou=args.supplement_iou,
    )
    print(json.dumps(
        {k: v for k, v in summary.items() if k != "per_item"},
        ensure_ascii=False, indent=1,
    ))
    if args.save:
        Path(args.save).write_text(
            json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
