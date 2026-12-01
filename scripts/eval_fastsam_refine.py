#!/usr/bin/env python3
"""FastSAM 提案「替换现有粗框 / 填空槽」模拟（研究用）。

思路（吸收 FastSAM「先提案、再分类」的用法，但不照搬整条流水线）：
1. 现有管线先产出元素（baseline）；
2. FastSAM-s 0.35s 产出类别无关的实例框；
3. 用现有 CLIP 六类 prompt 给每个提案分类；
4. 对每个类别：
   - 若已有同类元素与此提案 IoU ≥ 0.3 → 用提案框替换现有粗框（refine）；
   - 否则若同类元素数量未达上限 → 追加（fill）。
5. 只采纳 person/product/logo/decoration，且 CLIP 概率 ≥ 阈值。

对比 baseline / refine / refine+fill 的召回与精确。

用法：
    python -I scripts/eval_fastsam_refine.py --clip-thr 0.4
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from app.eval import metrics  # noqa: E402
from app.pipeline import elements as element_pipeline  # noqa: E402
from app.pipeline import logo_clip, ocr  # noqa: E402

from eval_fastsam_clip import area_ok, fastsam_boxes  # noqa: E402

MANIFEST = ROOT / "fixtures" / "eval_blind" / "digitaling_public_ads" / "manifest_reviewed.jsonl"
KIND_LIMITS = {"product": 1, "background": 1, "person": 4, "logo": 3,
               "watermark": 4, "text": 4, "decoration": 2}


def propose(image, sess, conf=0.3, nms_iou=0.6, max_props=60):
    boxes = [box for box, _score in fastsam_boxes(sess, image, conf, nms_iou) if area_ok(box)]
    boxes.sort(key=lambda b: -((b[2] - b[0]) * (b[3] - b[1])))
    boxes = boxes[:max_props]
    scored = logo_clip.score(image, boxes)
    return [(box, label, prob) for box, (label, prob) in zip(boxes, scored, strict=False)]


def score_preds(truth, preds):
    used = set()
    hit = 0
    for item in truth:
        best = None
        for index, pred in enumerate(preds):
            if index in used or pred["kind"] != item["kind"]:
                continue
            iou = metrics.bbox_iou(item["bbox"], pred["bbox"])
            if iou >= 0.3 and (best is None or iou > best[0]):
                best = (iou, index)
        if best:
            used.add(best[1])
            hit += 1
    return hit


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--clip-thr", type=float, default=0.4)
    parser.add_argument("--supplement-iou", type=float, default=0.3)
    parser.add_argument("--max-props", type=int, default=60)
    parser.add_argument("--save", default="")
    args = parser.parse_args()

    import onnxruntime as ort
    from PIL import Image

    sess = ort.InferenceSession(
        str(ROOT / "data" / "models" / "fastsam_s.onnx"),
        providers=["CPUExecutionProvider"],
    )
    entries = [
        json.loads(line)
        for line in MANIFEST.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    totals = {
        name: {"truth": 0, "pred": 0, "hit": 0}
        for name in ("baseline", "refine", "refine_fill")
    }
    per_item = []
    latencies = []
    for entry in entries:
        path = ROOT / entry["path"]
        image = Image.open(path).convert("RGB")
        t0 = time.time()
        ocr_lines = [line.to_dict() for line in ocr.ocr_image(path).lines]
        base = element_pipeline.split_frame(path, ocr_lines=ocr_lines, signals=[],
                                            frame_meta={"index": 0, "timestamp": 0.0})
        base_preds = [{"kind": c.kind, "bbox": [round(v, 4) for v in c.bbox], "label": c.label}
                      for c in base if c.kind != "background"]
        truth = [e for e in entry.get("elements") or [] if e.get("kind") != "background"]

        props = propose(image, sess, max_props=args.max_props)
        props = [(b, label, prob) for b, label, prob in props
                 if prob >= args.clip_thr and label in {"person", "product", "logo", "decoration"}]
        props.sort(key=lambda t: -t[2])

        refine_preds = [dict(p, src="base") for p in base_preds]
        fill_preds = [dict(p, src="base") for p in base_preds]
        for box, label, _prob in props:
            same = [p for p in refine_preds if p["kind"] == label]
            best = None
            for pred in same:
                iou = metrics.bbox_iou(box, pred["bbox"])
                if iou >= args.supplement_iou and (best is None or iou > best[0]):
                    best = (iou, pred)
            if best:
                best[1]["bbox"] = [round(v, 4) for v in box]
                best[1]["label"] = f"{best[1]['label']}·fastsam"
                best[1]["src"] = "refine"
        for box, label, _prob in props:
            same = [p for p in fill_preds if p["kind"] == label]
            if any(metrics.bbox_iou(box, p["bbox"]) >= args.supplement_iou for p in same):
                continue
            if len(same) >= KIND_LIMITS.get(label, 2):
                continue
            fill_preds.append({"kind": label, "bbox": [round(v, 4) for v in box],
                               "label": f"clip:{label}", "src": "fill"})
        latency = time.time() - t0
        latencies.append(latency)

        b_hit = score_preds(truth, base_preds)
        r_hit = score_preds(truth, refine_preds)
        f_hit = score_preds(truth, fill_preds)
        for name, preds, hit in (("baseline", base_preds, b_hit),
                                 ("refine", refine_preds, r_hit),
                                 ("refine_fill", fill_preds, f_hit)):
            totals[name]["truth"] += len(truth)
            totals[name]["pred"] += len(preds)
            totals[name]["hit"] += hit
        per_item.append({"id": entry["id"], "truth": len(truth), "base_hit": b_hit,
                         "refine_hit": r_hit, "fill_hit": f_hit,
                         "base_pred": len(base_preds), "fill_pred": len(fill_preds),
                         "props": len(props), "latency_s": round(latency, 2)})
        print(
            f"{entry['id']}: truth {len(truth)} | base {b_hit} | "
            f"refine {r_hit} | fill {f_hit} | "
            f"pred {len(base_preds)}->{len(fill_preds)} | "
            f"props {len(props)} {latency:.1f}s",
            flush=True,
        )

    def agg(name):
        s = totals[name]
        return {"hit": s["hit"], "truth": s["truth"], "pred": s["pred"],
                "recall": round(s["hit"] / s["truth"], 4),
                "precision": round(s["hit"] / s["pred"], 4)}

    summary = {
        "clip_thr": args.clip_thr,
        "supplement_iou": args.supplement_iou,
        "max_props": args.max_props,
        "baseline": agg("baseline"),
        "refine": agg("refine"),
        "refine_fill": agg("refine_fill"),
        "latency_p50": round(statistics.median(latencies), 2),
        "latency_p90": round(
            sorted(latencies)[int(len(latencies) * 0.9) - 1], 2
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
