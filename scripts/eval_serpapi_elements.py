#!/usr/bin/env python3
"""SerpAPI Google Lens 元素级盲测（研究 + 产品链路验证）。

把 ``split_frame`` 拆出的产品/logo/人物元素裁剪送 Google Lens，回答
「整图搜不到官方来源时，元素裁剪能不能搜到」以及「官方来源是否需要
ORB 同一性核验」。元素级命中口径与整图一致：Top-N 内出现来源品牌主机
（严格）或品牌官网域名族；图片级命中 = 任一元素命中。

额度保护：默认只回放 ``fixtures/cache/serpapi/<sha256>.json``；显式
``--live`` 才录制缺失裁剪，每张元素 1 次额度，开跑前先查账户余额。

    python scripts/eval_serpapi_elements.py --ids anta_shoe_a,anta_shoe_b
    python scripts/eval_serpapi_elements.py --ids anta_shoe_a --live --cutout

报告写 ``eval_blind_serpapi_elements_report.md/json``（gitignore），
裁剪落 ``data/serpapi_element_crops/``，原始响应落 ``data/serpapi_element_raw/``。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from app.eval.serpapi_blind import (
    DEFAULT_SOURCES,
    EntryResult,
    evaluate_entry,
    load_sources,
    percentile,
    wilson,
)
from app.pipeline import elements as element_pipeline
from app.pipeline import ocr
from app.tools import serpapi
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
CROP_DIR = ROOT / "data" / "serpapi_element_crops"
RAW_DIR = ROOT / "data" / "serpapi_element_raw"
WHOLE_REPORT = ROOT / "serpapi_blind_report.json"
KIND_ORDER = {"product": 0, "logo": 1, "person": 2}


def _select(candidates, allowed: set[str], limit: int):
    picked = [candidate for candidate in candidates if candidate.kind in allowed]
    picked.sort(
        key=lambda candidate: (
            KIND_ORDER.get(candidate.kind, 9),
            -(
                (candidate.bbox[2] - candidate.bbox[0])
                * (candidate.bbox[3] - candidate.bbox[1])
            ),
        )
    )
    return picked[:limit]


def _render(
    image_results: list[dict],
    *,
    dataset: str,
    top_n: int,
    whole: dict[str, dict],
    credits_spent: int,
) -> str:
    def pct(value: float) -> str:
        return f"{value * 100:.1f}%"

    elements = [item for image in image_results for item in image["elements"]]
    image_hits = [image for image in image_results if image["host_hit"]]
    element_hits = [item for item in elements if item["host_hit"]]
    family_images = [image for image in image_results if image["family_hit"]]
    family_elements = [item for item in elements if item["family_hit"]]
    latencies = [
        item["latency_s"]
        for item in elements
        if isinstance(item.get("latency_s"), (int, float))
    ]
    image_low, image_high = wilson(len(image_hits), len(image_results))
    element_low, element_high = wilson(len(element_hits), len(elements))
    family_low, family_high = wilson(len(family_images), len(image_results))
    per_kind: dict[str, dict] = {}
    for item in elements:
        bucket = per_kind.setdefault(item["kind"], {"n": 0, "strict": 0, "family": 0})
        bucket["n"] += 1
        bucket["strict"] += int(item["host_hit"])
        bucket["family"] += int(item["family_hit"])
    lines = [
        "# SerpAPI Google Lens 元素级盲测",
        "",
        f"- 数据集：{dataset}（{len(image_results)} 张，仅失败图）",
        f"- 元素：`split_frame`（OCR + 启发式），每张最多 4 个 product/logo/person，"
        f"Top-{top_n} 判定",
        f"- **图片级严格主机命中：{len(image_hits)}/{len(image_results)}"
        f"（{pct(len(image_hits) / len(image_results) if image_results else 0)}，"
        f"Wilson {pct(image_low)}–{pct(image_high)}）**",
        f"- 元素级严格主机命中：{len(element_hits)}/{len(elements)}"
        f"（{pct(len(element_hits) / len(elements) if elements else 0)}，"
        f"Wilson {pct(element_low)}–{pct(element_high)}）",
        f"- 图片级品牌域名族命中：{len(family_images)}/{len(image_results)}"
        f"（Wilson {pct(family_low)}–{pct(family_high)}）；"
        f"元素级域名族：{len(family_elements)}/{len(elements)}",
        f"- 本轮消耗额度：{credits_spent}",
        f"- 单元素耗时 p50 / p90：{percentile(latencies, 0.5):.2f}s / "
        f"{percentile(latencies, 0.9):.2f}s",
        "",
        "## 分类型",
        "",
        "| 类型 | 搜索 | 严格命中 | 域名族命中 |",
        "| --- | --- | --- | --- |",
    ]
    for kind in ("product", "logo", "person"):
        bucket = per_kind.get(kind)
        if not bucket:
            continue
        lines.append(f"| {kind} | {bucket['n']} | {bucket['strict']} | {bucket['family']} |")
    lines += [
        "",
        "## 逐图",
        "",
        "| 图片 | 元素数 | 整图严格 | 元素严格 | 元素域名族 | 命中元素 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for image in image_results:
        best = image.get("best") or {}
        best_text = (
            f"{best.get('kind')} #{best.get('hit_rank')} {best.get('first_host')}"
            if best
            else "—"
        )
        whole_item = whole.get(image["id"]) or {}
        lines.append(
            f"| {image['id']} | {len(image['elements'])} "
            f"| {'是' if whole_item.get('host_hit') else '否'} "
            f"| {'是' if image['host_hit'] else '否'} "
            f"| {'是' if image['family_hit'] else '否'} | {best_text} |"
        )
    lines += [
        "",
        "> 元素级命中不是侵权判定；同图/相似结果按项目规则只作 P2 线索。"
        "品牌域名族命中未做 ORB 图片同一性核验。",
        "",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="SerpAPI 元素级盲测")
    parser.add_argument("--sources", default=str(DEFAULT_SOURCES))
    parser.add_argument("--ids", required=True, help="逗号分隔的图片 id")
    parser.add_argument("--max-elements", type=int, default=4)
    parser.add_argument(
        "--element-kinds", default="product,logo,person", help="参与搜索的元素类型"
    )
    parser.add_argument("--cutout", action="store_true", help="产品/人物用透明抠图")
    parser.add_argument("--top", type=int, default=10)
    parser.add_argument("--live", action="store_true", help="录制缺失裁剪（每张 1 次额度）")
    parser.add_argument("--report-prefix", default="eval_blind_serpapi_elements_report")
    args = parser.parse_args(argv)

    allowed = {
        part.strip().lower()
        for part in args.element_kinds.split(",")
        if part.strip().lower() in KIND_ORDER
    }
    if not allowed:
        print("--element-kinds 至少包含 product / logo / person 之一")
        return 2

    wanted = {part.strip() for part in args.ids.split(",") if part.strip()}
    entries = [entry for entry in load_sources(args.sources) if entry["id"] in wanted]
    if not entries:
        print(f"没有匹配的 id：{args.ids}")
        return 2

    # 先生成裁剪并检查缓存，统计缺多少张
    plan: list[dict] = []
    for entry in entries:
        path = Path(entry["path"])
        with Image.open(path) as source:
            image = source.convert("RGB")
        ocr_result = ocr.ocr_image(path)
        candidates = element_pipeline.split_frame(
            path,
            ocr_lines=[line.to_dict() for line in ocr_result.lines],
            signals=[],
            frame_meta={"index": 0, "timestamp": 0.0},
        )
        picked = _select(candidates, allowed, max(1, args.max_elements))
        for index, candidate in enumerate(picked):
            payload = element_pipeline._crop(image, candidate.bbox)
            if args.cutout and candidate.cutout is not None:
                payload = element_pipeline._crop(candidate.cutout, candidate.bbox)
            crop_dir = CROP_DIR / entry["id"]
            crop_dir.mkdir(parents=True, exist_ok=True)
            suffix = "_cut" if args.cutout and candidate.cutout is not None else ""
            crop_path = crop_dir / f"{index:02d}_{candidate.kind}{suffix}.png"
            payload.save(crop_path)
            plan.append(
                {
                    "entry": entry,
                    "candidate": candidate,
                    "crop_path": crop_path,
                    "cached": serpapi.load_cached(crop_path) is not None,
                }
            )

    missing = [item for item in plan if not item["cached"]]
    print(f"元素计划 {len(plan)} 个（已缓存 {len(plan) - len(missing)}，缺 {len(missing)}）")
    credits_spent = 0
    credits_left: int | None = None
    if missing:
        acct = serpapi.account()
        left = acct.get("total_searches_left")
        print(f"账户剩余额度：{left}")
        if not args.live:
            print("未加 --live：只回放已缓存元素，缺失元素跳过。")
        else:
            if isinstance(left, int) and left < len(missing):
                print(f"额度不足：需要 {len(missing)} 次，剩余 {left}")
                return 2
            credits_left = left if isinstance(left, int) else None

    image_results: list[dict] = []
    raw_all: dict[str, list] = {}
    for entry in entries:
        items = [item for item in plan if item["entry"]["id"] == entry["id"]]
        element_payloads: list[dict] = []
        raw_items: list[dict] = []
        for item in items:
            candidate = item["candidate"]
            crop_path = item["crop_path"]
            data = None
            error = None
            if item["cached"]:
                data = serpapi.load_cached(crop_path)
            elif args.live:
                try:
                    data = serpapi.search_cached(crop_path, allow_live=True)
                    credits_spent += 1
                    if credits_left is not None:
                        credits_left -= 1
                    print(
                        f"[录制] {entry['id']}#{candidate.kind} "
                        f"{data.get('_meta', {}).get('latency_s', '?')}s "
                        f"剩余约 {credits_left}"
                    )
                except Exception as exc:  # 单元素失败不影响整组
                    error = f"{type(exc).__name__}: {exc}"
            if data is None:
                error = error or "缺少录制样例"
            pseudo = {
                "id": f"{entry['id']}#{candidate.kind}",
                "title": candidate.label,
                "path": str(crop_path),
                "source_page": entry.get("source_page", ""),
                "image_url": entry.get("image_url", ""),
            }
            result: EntryResult = evaluate_entry(pseudo, data, top_n=args.top)
            if error:
                result.error = error
            payload_item = {
                "id": pseudo["id"],
                "kind": candidate.kind,
                "label": candidate.label,
                "bbox": [round(value, 4) for value in candidate.bbox],
                "match_count": result.matches,
                "host_hit": result.host_hit,
                "page_hit": result.page_hit,
                "hit_rank": result.hit_rank,
                "family_hit": result.family_hit,
                "family_rank": result.family_rank,
                "first_url": result.first_url,
                "first_host": result.first_host,
                "latency_s": result.latency_s,
                "error": result.error,
            }
            element_payloads.append(payload_item)
            raw_items.append(
                {
                    "id": pseudo["id"],
                    "error": result.error,
                    "matches": (data or {}).get("matches", []),
                }
            )
            print(
                f"  {pseudo['id']}: matches={result.matches} "
                f"strict={'Y' if result.host_hit else 'N'} "
                f"family={'Y' if result.family_hit else 'N'} "
                f"rank={result.hit_rank or result.family_rank or '—'} "
                f"first={result.first_host or '—'}"
            )
        strict_hits = [item for item in element_payloads if item["host_hit"]]
        family_hits = [item for item in element_payloads if item["family_hit"]]
        best_pool = strict_hits or family_hits
        best = (
            min(best_pool, key=lambda item: (item["hit_rank"] or item["family_rank"] or 99))
            if best_pool
            else None
        )
        image_results.append(
            {
                "id": entry["id"],
                "elements": element_payloads,
                "host_hit": bool(strict_hits),
                "family_hit": bool(family_hits),
                "best": best,
            }
        )
        raw_all[entry["id"]] = raw_items

    whole: dict[str, dict] = {}
    if WHOLE_REPORT.exists():
        payload = json.loads(WHOLE_REPORT.read_text(encoding="utf-8"))
        whole = {str(item.get("id")): item for item in payload.get("items") or []}

    markdown = _render(
        image_results,
        dataset=args.sources,
        top_n=args.top,
        whole=whole,
        credits_spent=credits_spent,
    )
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    for item_id, payload in raw_all.items():
        (RAW_DIR / f"{item_id.replace('#', '_')}.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    report = {
        "dataset": args.sources,
        "top_n": args.top,
        "cutout": args.cutout,
        "credits_spent": credits_spent,
        "images": image_results,
    }
    md_path = ROOT / f"{args.report_prefix}.md"
    json_path = ROOT / f"{args.report_prefix}.json"
    md_path.write_text(markdown, encoding="utf-8")
    json_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(markdown)
    print(f"报告：{md_path.name} / {json_path.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
