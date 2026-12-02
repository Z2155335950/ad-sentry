"""元素拆分盲测：在独立合成广告上跑 split_frame，统计边界/粒度指标。

与 `app.eval.live` 的分工：live 评测看风险信号（P0/P1），这里只看「元素拆分」本身：
真值元素类型 + bbox，预测元素类型 + bbox，按同类型且 IoU ≥ 0.3 一对一匹配。

运行：`make eval-blind`（先跑 `make blind-set` 生成种子集）。
真实合成广告请按 `fixtures/eval_blind/README.md` 追加 manifest；本脚本不区分
合成/真实，只读 manifest 的 `elements`。
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from app.eval import metrics
from app.pipeline import elements, ocr

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = ROOT / "fixtures" / "eval_blind" / "manifest.jsonl"
IOU_MIN = 0.3
BACKGROUND = "background"


@dataclass
class CaseResult:
    case_id: str
    truth: list[dict]
    preds: list[dict]
    pairs: list[dict] = field(default_factory=list)
    missed: list[dict] = field(default_factory=list)
    extra: list[dict] = field(default_factory=list)
    latency_s: float = 0.0
    ocr_status: str = "skipped"
    ocr_lines: int = 0


def load_manifest(path: Path = MANIFEST) -> list[dict]:
    cases: list[dict] = []
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line:
                cases.append(json.loads(line))
    return cases


def match_elements(
    truth: list[dict], preds: list[dict], *, iou_min: float = IOU_MIN
) -> dict:
    """同类型 + bbox IoU ≥ 阈值，一对一贪心匹配。"""
    used: set[int] = set()
    pairs: list[dict] = []
    missed: list[dict] = []
    for item in truth:
        best: tuple[float, int] | None = None
        for index, pred in enumerate(preds):
            if index in used or pred.get("kind") != item.get("kind"):
                continue
            iou = metrics.bbox_iou(item.get("bbox"), pred.get("bbox"))
            if iou >= iou_min and (best is None or iou > best[0]):
                best = (iou, index)
        if best is None:
            missed.append(item)
        else:
            used.add(best[1])
            pairs.append(
                {"truth": item, "pred": preds[best[1]], "iou": round(best[0], 3)}
            )
    extra = [pred for index, pred in enumerate(preds) if index not in used]
    return {"pairs": pairs, "missed": missed, "extra": extra}


def _warmup_ocr() -> None:
    from PIL import Image

    try:
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as handle:
            path = Path(handle.name)
        Image.new("RGB", (32, 32), "white").save(path)
        ocr.ocr_image(path)
        path.unlink(missing_ok=True)
    except Exception:
        pass


def run_case(case: dict, *, use_ocr: bool = True) -> CaseResult:
    path = ROOT / case["path"]
    started = time.perf_counter()
    ocr_status = "skipped"
    ocr_lines: list[dict] = []
    if use_ocr:
        result = ocr.ocr_image(path)
        ocr_status = result.status
        ocr_lines = [line.to_dict() for line in result.lines]
    candidates = elements.split_frame(
        path,
        ocr_lines=ocr_lines,
        signals=[],
        frame_meta={"index": 0, "timestamp": 0.0},
    )
    latency = time.perf_counter() - started
    preds = [
        {
            "kind": candidate.kind,
            "bbox": [round(value, 4) for value in candidate.bbox],
            "label": candidate.label,
            "source": candidate.source,
        }
        for candidate in candidates
    ]
    truth = case.get("elements") or []
    matched = match_elements(truth, preds)
    return CaseResult(
        case_id=case["id"],
        truth=truth,
        preds=preds,
        pairs=matched["pairs"],
        missed=matched["missed"],
        extra=matched["extra"],
        latency_s=round(latency, 3),
        ocr_status=ocr_status,
        ocr_lines=len(ocr_lines),
    )


def _pct(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(ordered[0], 3)
    index = (len(ordered) - 1) * pct / 100
    low, high = int(index), min(int(index) + 1, len(ordered) - 1)
    weight = index - low
    return round(ordered[low] * (1 - weight) + ordered[high] * weight, 3)


def summarize(results: list[CaseResult], cases: list[dict]) -> dict:
    clean_by_id = {case["id"]: bool(case.get("clean")) for case in cases}
    truth_total = hit_total = pred_total = pred_hit = 0
    fg_truth_total = fg_hit = fg_pred_total = 0
    nontext_truth = nontext_hit = nontext_pred = 0
    background_truth = background_hit = 0
    clean_cases = 0
    clean_false_elements = 0
    count_abs_error = 0
    per_kind: dict[str, dict] = {}
    missed_cases: list[str] = []
    extra_cases: list[str] = []

    for result in results:
        pairs = result.pairs
        truth_total += len(result.truth)
        pred_total += len(result.preds)
        hit_total += len(pairs)
        pred_hit += len(pairs)

        truth_fg = [item for item in result.truth if item.get("kind") != BACKGROUND]
        pred_fg = [pred for pred in result.preds if pred.get("kind") != BACKGROUND]
        matched_fg = [
            pair for pair in pairs if pair["truth"].get("kind") != BACKGROUND
        ]
        fg_truth_total += len(truth_fg)
        fg_hit += len(matched_fg)
        fg_pred_total += len(pred_fg)
        count_abs_error += abs(len(truth_fg) - len(pred_fg))

        truth_nontext = [
            item for item in truth_fg if item.get("kind") != "text"
        ]
        pred_nontext = [pred for pred in pred_fg if pred.get("kind") != "text"]
        matched_nontext = [
            pair
            for pair in matched_fg
            if pair["truth"].get("kind") != "text"
        ]
        nontext_truth += len(truth_nontext)
        nontext_pred += len(pred_nontext)
        nontext_hit += len(matched_nontext)

        background_truth += sum(
            1 for item in result.truth if item.get("kind") == BACKGROUND
        )
        background_hit += sum(
            1 for pair in pairs if pair["truth"].get("kind") == BACKGROUND
        )

        kinds = set()
        for item in result.truth:
            kinds.add(item.get("kind") or "unknown")
        for pred in result.preds:
            kinds.add(pred.get("kind") or "unknown")
        for kind in kinds:
            stat = per_kind.setdefault(
                kind, {"truth": 0, "hit": 0, "pred": 0, "pred_hit": 0}
            )
            stat["truth"] += sum(1 for item in result.truth if item.get("kind") == kind)
            stat["pred"] += sum(1 for pred in result.preds if pred.get("kind") == kind)
            stat["hit"] += sum(
                1 for pair in pairs if pair["truth"].get("kind") == kind
            )
            stat["pred_hit"] += sum(
                1 for pair in pairs if pair["pred"].get("kind") == kind
            )

        if clean_by_id.get(result.case_id):
            clean_cases += 1
            clean_false_elements += len(
                [
                    pred
                    for pred in result.extra
                    if pred.get("kind") != BACKGROUND
                ]
            )
        if any(item.get("kind") != BACKGROUND for item in result.missed):
            missed_cases.append(result.case_id)
        if any(pred.get("kind") != BACKGROUND for pred in result.extra):
            extra_cases.append(result.case_id)

    latencies = [result.latency_s for result in results]
    recall = fg_hit / fg_truth_total if fg_truth_total else 0.0
    precision = fg_hit / fg_pred_total if fg_pred_total else 0.0
    return {
        "cases": len(results),
        "manifest_cases": len(cases),
        "truth_elements": truth_total,
        "predicted_elements": pred_total,
        "matched": hit_total,
        "foreground_truth": fg_truth_total,
        "foreground_predicted": fg_pred_total,
        "foreground_matched": fg_hit,
        "foreground_recall": round(recall, 4),
        "foreground_recall_wilson": metrics.wilson(fg_hit, fg_truth_total),
        "foreground_precision": round(precision, 4),
        "foreground_precision_wilson": metrics.wilson(fg_hit, fg_pred_total),
        "nontext_truth": nontext_truth,
        "nontext_predicted": nontext_pred,
        "nontext_matched": nontext_hit,
        "nontext_recall": round(
            nontext_hit / nontext_truth if nontext_truth else 0.0, 4
        ),
        "nontext_precision": round(
            nontext_hit / nontext_pred if nontext_pred else 0.0, 4
        ),
        "background_truth": background_truth,
        "background_hit": background_hit,
        "clean_cases": clean_cases,
        "clean_false_elements": clean_false_elements,
        "count_abs_error": count_abs_error,
        "latency_p50_s": _pct(latencies, 50),
        "latency_p90_s": _pct(latencies, 90),
        "per_kind": per_kind,
        "missed_cases": missed_cases,
        "extra_cases": extra_cases,
    }


def _display_path(path: Path) -> str:
    try:
        return path.resolve().relative_to(ROOT).as_posix()
    except ValueError:
        return str(path)


def _report_markdown(
    summary: dict, results: list[CaseResult], cases: list[dict], manifest: Path
) -> str:
    clean_by_id = {case["id"]: bool(case.get("clean")) for case in cases}
    lines = [
        "# 元素拆分盲测报告",
        "",
        f"- 生成时间：{datetime.now().isoformat(timespec='seconds')}",
        f"- 数据集：`{_display_path(manifest)}`，{summary['manifest_cases']} 条",
        "- 运行模式：本地 OCR + `elements.split_frame`；不调用外部图搜，不使用 mock 缓存",
        f"- 匹配规则：同类型 + bbox IoU ≥ {IOU_MIN}，一对一贪心匹配",
        "",
        "## 汇总",
        "",
        "| 用例 | 前景真值 | 前景预测 | 前景命中 | 前景召回（Wilson） | "
        "前景精确（Wilson） | 干净图误报元素 | 数量绝对误差 | p50 | p90 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
        (
            f"| {summary['cases']} | {summary['foreground_truth']} | "
            f"{summary['foreground_predicted']} | {summary['foreground_matched']} | "
            f"{summary['foreground_recall']:.0%} "
            f"({summary['foreground_recall_wilson'][0]:.0%}–"
            f"{summary['foreground_recall_wilson'][1]:.0%}) | "
            f"{summary['foreground_precision']:.0%} "
            f"({summary['foreground_precision_wilson'][0]:.0%}–"
            f"{summary['foreground_precision_wilson'][1]:.0%}) | "
            f"{summary['clean_false_elements']} | {summary['count_abs_error']} | "
            f"{summary['latency_p50_s']}s | {summary['latency_p90_s']}s |"
        ),
        "",
        "背景元素单独统计：真值 "
        f"{summary['background_truth']}，命中 {summary['background_hit']}；"
        "不计入前景召回/精确，避免全图背景把指标抬高。",
        "",
        "非文字前景（产品/人物/logo/装饰/水印）：真值 "
        f"{summary['nontext_truth']}，预测 {summary['nontext_predicted']}，"
        f"命中 {summary['nontext_matched']}；召回 "
        f"{summary['nontext_recall']:.0%}，精确 "
        f"{summary['nontext_precision']:.0%}。文字单独看下方分类型，"
        "产品包装上的文字可能被 OCR 额外拆成 text，造成文字精确率偏低。",
        "",
        "## 分类型",
        "",
        "| 类型 | 真值 | 命中 | 预测 | 预测命中 | 召回 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for kind, stat in sorted(summary["per_kind"].items()):
        recall = stat["hit"] / stat["truth"] if stat["truth"] else 0.0
        lines.append(
            f"| {kind} | {stat['truth']} | {stat['hit']} | {stat['pred']} | "
            f"{stat['pred_hit']} | {recall:.0%} |"
        )
    lines += [
        "",
        "## 逐条结果",
        "",
        "| 用例 | 干净 | 真值 | 预测 | 命中 | 漏检 | 多余 | 延迟 | OCR | 备注 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for result in results:
        truth_fg = [item for item in result.truth if item.get("kind") != BACKGROUND]
        pred_fg = [pred for pred in result.preds if pred.get("kind") != BACKGROUND]
        matched_fg = [
            pair for pair in result.pairs if pair["truth"].get("kind") != BACKGROUND
        ]
        missed_fg = [item for item in result.missed if item.get("kind") != BACKGROUND]
        extra_fg = [pred for pred in result.extra if pred.get("kind") != BACKGROUND]
        notes = []
        if missed_fg:
            notes.append("漏：" + "、".join(str(item.get("kind")) for item in missed_fg))
        if extra_fg:
            notes.append("多：" + "、".join(str(pred.get("kind")) for pred in extra_fg))
        lines.append(
            f"| {result.case_id} | {'是' if clean_by_id.get(result.case_id) else '否'} | "
            f"{len(truth_fg)} | {len(pred_fg)} | {len(matched_fg)} | "
            f"{len(missed_fg)} | {len(extra_fg)} | {result.latency_s}s | "
            f"{result.ocr_status}/{result.ocr_lines} | {'；'.join(notes) or '—'} |"
        )
    lines += [
        "",
        "## 局限（必须如实说明）",
        "",
        "- 当前 12 条是**可复现的合成种子集**，不是真实客户广告；它先验证指标、真值格式和流水线。",
        "- 真值由生成脚本给出；真实图需要人工标注 `elements`（类型 + bbox 或多边形）。",
        "- 匹配只看 bbox IoU，不看 mask IoU；边界贴合质量需要真实图 + 多边形真值再测。",
        "- 当前拆分有类型上限（产品 2、装饰 4、文字 4 等）；多产品/多装饰用例仍可能因上限漏检。",
        "- 文字精确率包含产品包装文字（如 AURA）被 OCR 额外拆分的情况；"
        "看「非文字前景」指标更接近边界能力。",
        "- OCR 结果随字体/清晰度变化；文字/水印漏检会直接影响对应类型召回。",
    ]
    return "\n".join(lines) + "\n"


def write_reports(
    summary: dict,
    results: list[CaseResult],
    cases: list[dict],
    manifest: Path,
    *,
    prefix: str = "eval_blind_report",
) -> tuple[Path, Path]:
    report_md = ROOT / f"{prefix}.md"
    report_json = ROOT / f"{prefix}.json"
    report_md.write_text(
        _report_markdown(summary, results, cases, manifest), encoding="utf-8"
    )
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "manifest": _display_path(manifest),
        "summary": summary,
        "cases": [
            {
                "id": result.case_id,
                "latency_s": result.latency_s,
                "ocr_status": result.ocr_status,
                "ocr_lines": result.ocr_lines,
                "truth": result.truth,
                "preds": result.preds,
                "pairs": result.pairs,
                "missed": result.missed,
                "extra": result.extra,
            }
            for result in results
        ],
    }
    report_json.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return report_md, report_json


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="元素拆分盲测")
    parser.add_argument("--limit", type=int, default=0, help="只跑前 N 条")
    parser.add_argument("--no-ocr", action="store_true", help="不跑 OCR（只测视觉拆分）")
    parser.add_argument("--manifest", default=str(MANIFEST))
    parser.add_argument(
        "--report-prefix",
        default="eval_blind_report",
        help="报告文件名前缀（默认 eval_blind_report）",
    )
    args = parser.parse_args(argv)

    manifest = Path(args.manifest)
    cases = load_manifest(manifest)
    if args.limit:
        cases = cases[: args.limit]
    if not cases:
        print(f"manifest 为空：{manifest}")
        return 1
    if not args.no_ocr:
        _warmup_ocr()
    results = [run_case(case, use_ocr=not args.no_ocr) for case in cases]
    summary = summarize(results, cases)
    if not summary["truth_elements"]:
        print(
            "警告：manifest 没有元素真值，召回/精确恒为 0；"
            "请改用带标注的 manifest（如 manifest_reviewed.jsonl）。"
        )
    report_md, report_json = write_reports(
        summary,
        results,
        cases,
        manifest,
        prefix=args.report_prefix,
    )
    print(
        f"盲测完成：{summary['cases']} 条，前景召回 "
        f"{summary['foreground_recall']:.0%}，精确 "
        f"{summary['foreground_precision']:.0%}，p50 {summary['latency_p50_s']}s，"
        f"p90 {summary['latency_p90_s']}s"
    )
    print(f"报告：{report_md.name} / {report_json.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
