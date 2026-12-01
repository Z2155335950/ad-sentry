#!/usr/bin/env python3
"""FastSAM-s 类别无关提案在数英代理集上的覆盖率盲测（研究用）。

模型：``data/models/fastsam_s.onnx``（FastSAM-s，47MB，AGPL-3.0，仅比赛演示用；
权重可用 ``scripts/fetch_fastsam_model.py`` 从 HF 镜像下载）。

只回答一个问题：把 FastSAM 当作「先提案」的类无关分割器，单图 ~0.3s，
它的 proposal 能覆盖多少人工标注的前景元素（product/person/logo/decoration/
watermark，IoU ≥ 0.3，不区分类别）？文字/背景不参与统计（文字继续走 OCR）。

用法：
    python -I scripts/eval_fastsam_proposals.py
    python -I scripts/eval_fastsam_proposals.py --conf 0.25 --limit 5
"""

from __future__ import annotations

import argparse
import json
import statistics
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
MODEL = ROOT / "data" / "models" / "fastsam_s.onnx"
MANIFEST = ROOT / "fixtures" / "eval_blind" / "digitaling_public_ads" / "manifest_reviewed.jsonl"
FOREGROUND = {"product", "person", "logo", "decoration", "watermark"}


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


def iou(a: list[float], b: list[float]) -> float:
    xx1, yy1 = max(a[0], b[0]), max(a[1], b[1])
    xx2, yy2 = min(a[2], b[2]), min(a[3], b[3])
    inter = max(0.0, xx2 - xx1) * max(0.0, yy2 - yy1)
    area_a = (a[2] - a[0]) * (a[3] - a[1])
    area_b = (b[2] - b[0]) * (b[3] - b[1])
    return inter / max(area_a + area_b - inter, 1e-9)


def proposals(sess, image_path: Path, conf: float, iou_thr: float):
    import onnxruntime as ort  # noqa: F401  (类型提示用)
    from PIL import Image

    image = Image.open(image_path).convert("RGB")
    x = np.asarray(image.resize((1024, 1024)), dtype=np.float32)
    x = x.transpose(2, 0, 1)[None] / 255.0
    t0 = time.time()
    out0, out1 = sess.run(None, {"images": x})
    latency = time.time() - t0
    pred = out0[0]  # (37, 21504)
    boxes_xywh = pred[:4].T  # (N,4)
    scores = pred[36]
    mask = scores >= conf
    boxes_xywh, scores = boxes_xywh[mask], scores[mask]
    cx, cy, w, h = boxes_xywh.T
    boxes = np.stack([cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2], axis=1)
    boxes = boxes / 1024.0
    boxes = np.clip(boxes, 0.0, 1.0)
    keep = nms(boxes, scores, iou_thr)
    return [(boxes[i].tolist(), float(scores[i])) for i in keep], latency


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--conf", type=float, default=0.4)
    parser.add_argument("--iou", type=float, default=0.9)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--save", default="")
    args = parser.parse_args()

    import onnxruntime as ort

    sess = ort.InferenceSession(str(MODEL), providers=["CPUExecutionProvider"])
    entries = [
        json.loads(line)
        for line in MANIFEST.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    if args.limit:
        entries = entries[: args.limit]

    total_truth = covered_truth = 0
    total_props = 0
    latencies: list[float] = []
    per_item = []
    for entry in entries:
        path = ROOT / entry["path"]
        props, latency = proposals(sess, path, args.conf, args.iou)
        latencies.append(latency)
        truth = [e for e in entry.get("elements") or [] if e.get("kind") in FOREGROUND]
        covered = 0
        for element in truth:
            if any(iou(element["bbox"], box) >= 0.3 for box, _ in props):
                covered += 1
        total_truth += len(truth)
        covered_truth += covered
        total_props += len(props)
        per_item.append(
            {
                "id": entry["id"],
                "truth_foreground": len(truth),
                "covered": covered,
                "proposals": len(props),
                "latency_s": round(latency, 3),
            }
        )
        print(f"{entry['id']}: truth {covered}/{len(truth)} proposals {len(props)} {latency:.2f}s")

    recall = covered_truth / total_truth if total_truth else 0.0
    summary = {
        "provider": "fastsam_s_onnx",
        "conf": args.conf,
        "iou": args.iou,
        "items": len(entries),
        "truth_foreground": total_truth,
        "covered": covered_truth,
        "recall": round(recall, 4),
        "proposals_total": total_props,
        "proposals_per_image": round(total_props / max(len(entries), 1), 1),
        "latency_p50": round(statistics.median(latencies), 3),
        "latency_p90": round(
            sorted(latencies)[int(len(latencies) * 0.9) - 1]
            if len(latencies) > 1
            else latencies[0],
            3,
        ),
        "per_item": per_item,
    }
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
