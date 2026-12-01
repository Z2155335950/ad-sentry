#!/usr/bin/env python3
"""品牌官网文本通道盲测：site: 官网检索 + 页面图片 ORB 同图核验。

对给定图片，从来源页/原图 URL 反推已知品牌（真值，仅用于评测通道路径），
然后执行 ``official_site.search_official``：文本检索 → 抓官网结果页 →
抽图片 → ORB 比对。图片级命中 = 页面上有图片达到同图/部分同图阈值。

    python scripts/eval_official_site.py --ids anta_shoe_a,anta_shoe_b --live
    python scripts/eval_official_site.py --ids anta_shoe_a --max-pages 3

文本检索每次 1 次 SerpAPI 额度，按查询词缓存（同一品牌多张图只花 1 次）；
不加 ``--live`` 只回放。报告写 ``eval_blind_official_site_report.md/json``。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from app.eval.serpapi_blind import DEFAULT_SOURCES, load_sources
from app.tools import brand_domains, official_site

ROOT = Path(__file__).resolve().parents[1]


def _brand_for(entry: dict) -> str:
    brands = brand_domains.brands_for_hosts(
        [entry.get("source_page", ""), entry.get("image_url", "")]
    )
    return sorted(brands)[0] if brands else ""


def _parse_terms(text: str) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for part in (text or "").split(";"):
        if "=" in part:
            key, value = part.split("=", 1)
            key = key.strip()
            if key:
                mapping[key] = value.strip()
    return mapping


def _render(
    rows: list[dict], *, dataset: str, live: bool, engine: str, unscoped: bool
) -> str:
    same = sum(1 for row in rows if row.get("level") == "same")
    partial = sum(1 for row in rows if row.get("level") == "partial")
    searched = sum(1 for row in rows if row.get("query"))
    lines = [
        "# 品牌官网文本通道盲测",
        "",
        f"- 数据集：{dataset}（{len(rows)} 张）",
        f"- 通道：SerpAPI {engine} 文本检索"
        f"（{'自然查询 + 域名族过滤' if unscoped else 'site: 官网检索'}）"
        " → 抓页面图片 → ORB；品牌来自真值来源主机（自动识别是前置条件）",
        f"- 检索图片：{searched}；缓存新增额度：{sum(1 for row in rows if row.get('recorded'))}",
        f"- **同图命中：{same}/{len(rows)}；部分同图：{partial}/{len(rows)}**",
        "",
        "## 逐图",
        "",
        "| # | 图片 | 品牌 | 查询 | 页面/图片 | 最佳内点 | 等级 | 最佳页面 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for index, row in enumerate(rows, start=1):
        best = row.get("best") or {}
        pages = len(row.get("pages") or [])
        images = sum(int(page.get("images") or 0) for page in row.get("pages") or [])
        lines.append(
            f"| {index} | {row['id']} | {row.get('brand') or '—'} "
            f"| `{row.get('query') or '—'}` | {pages}/{images} "
            f"| {best.get('inliers', 0)}/{best.get('good', 0)} "
            f"({best.get('ratio', 0):.0%}) | {row.get('level') or '—'} "
            f"| {(best.get('page') or '—')[:90]} |"
        )
    lines += [
        "",
        "> 同图阈值：内点 ≥30 且内点率 ≥30%；部分同图：≥12 且 ≥15%。"
        "文本检索只覆盖官网域名族的结果页，页面抓取失败会如实记录。",
        "",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="品牌官网文本通道盲测")
    parser.add_argument("--sources", default=str(DEFAULT_SOURCES))
    parser.add_argument("--ids", required=True, help="逗号分隔的图片 id")
    parser.add_argument("--live", action="store_true", help="录制缺失文本检索（每次 1 次额度）")
    parser.add_argument("--max-pages", type=int, default=5)
    parser.add_argument("--max-images", type=int, default=16)
    parser.add_argument(
        "--engine",
        choices=["google", "baidu"],
        default="google",
        help="文本索引：google 或 baidu（中文品牌官网常只在百度有索引）",
    )
    parser.add_argument(
        "--terms",
        default="",
        help="每张图的查询词：id=词;id=词（模拟用户/OCR 提供的活动关键词）",
    )
    parser.add_argument(
        "--unscoped",
        action="store_true",
        help="自然查询（不带 site:），结果再按品牌官网域名族过滤",
    )
    parser.add_argument("--report-prefix", default="eval_blind_official_site_report")
    args = parser.parse_args(argv)

    wanted = {part.strip() for part in args.ids.split(",") if part.strip()}
    entries = [entry for entry in load_sources(args.sources) if entry["id"] in wanted]
    if not entries:
        print(f"没有匹配的 id：{args.ids}")
        return 2

    rows: list[dict] = []
    terms_map = _parse_terms(args.terms)
    for entry in entries:
        brand = _brand_for(entry)
        if not brand:
            rows.append({"id": entry["id"], "level": "none", "skipped": "未识别出品牌"})
            print(f"{entry['id']}: 未识别出品牌，跳过")
            continue
        query_terms = terms_map.get(entry["id"], "")
        query = official_site.build_query(brand, query_terms, unscoped=args.unscoped)
        recorded = (
            args.live
            and query
            and official_site.load_cached(query, engine=args.engine) is None
        )
        result = official_site.search_official(
            brand,
            entry["path"],
            query_terms=query_terms,
            engine=args.engine,
            unscoped=args.unscoped,
            allow_live=args.live,
            max_pages=max(1, args.max_pages),
            max_images=max(1, args.max_images),
        )
        result["id"] = entry["id"]
        result["recorded"] = recorded
        rows.append(result)
        best = result.get("best") or {}
        pages = len(result.get("pages") or [])
        images = sum(int(page.get("images") or 0) for page in result.get("pages") or [])
        print(
            f"{entry['id']}: brand={brand} query={result.get('query')} "
            f"pages={pages} images={images} "
            f"best={best.get('inliers', 0)}/{best.get('good', 0)} "
            f"level={result.get('level')} err={result.get('error') or '—'}"
        )

    markdown = _render(
        rows,
        dataset=args.sources,
        live=args.live,
        engine=args.engine,
        unscoped=args.unscoped,
    )
    md_path = ROOT / f"{args.report_prefix}.md"
    json_path = ROOT / f"{args.report_prefix}.json"
    md_path.write_text(markdown, encoding="utf-8")
    json_path.write_text(
        json.dumps({"dataset": args.sources, "rows": rows}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(markdown)
    print(f"报告：{md_path.name} / {json_path.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
