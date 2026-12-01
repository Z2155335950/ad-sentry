#!/usr/bin/env python3
"""干净广告误报测试：整图 SerpAPI -> websearch.finding_level -> 产品风险映射。

对 fixtures/eval_blind/clean_real_ads/sources.json 的每张图取整图 Google Lens
结果（可选叠加 exact），按与元素风险链同一口径的 Finding 定级映射产品风险：
图库 full/partial → 高，公开网络同图 → 中，仅品牌官网/弱视觉 → 待确认，
无命中 → 低。只覆盖整图 Finding 路径，不做元素级检索。

默认只回放缓存；--live 才为缺失图片上传搜索（每张 1 次额度，--exact 再加 1 次）。
报告写 data/clean_real_ads/<prefix>.md/json。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from app.pipeline.element_risk import _finding_level
from app.tools import serpapi, websearch

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SOURCES = ROOT / "fixtures/eval_blind/clean_real_ads/sources.json"
OUT_DIR = ROOT / "data/clean_real_ads"


def _items(path: Path) -> list[dict]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    items = payload.get("items") if isinstance(payload, dict) else payload
    return [item for item in items or [] if item.get("path")]


def _domain_counts(matches: list[dict]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for match in matches:
        url = str(match.get("url") or "")
        domain = str(match.get("domain_kind") or websearch.classify_domain(url))
        counts[domain] = counts.get(domain, 0) + 1
    return counts


def _type_counts(matches: list[dict]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for match in matches:
        kind = str(match.get("match_type") or "unknown").lower()
        counts[kind] = counts.get(kind, 0) + 1
    return counts


def _pct(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round((len(ordered) - 1) * q)))
    return round(float(ordered[index]), 2)


def _credits_left() -> int | None:
    try:
        value = serpapi.account().get("total_searches_left")
        return int(value) if isinstance(value, (int, float)) else None
    except Exception:  # noqa: BLE001 - 账户查询失败不应中断评测
        return None


def _risk_for(finding: str | None) -> str:
    """Finding 等级 -> 产品风险：P3（弱视觉/仅官网）映射「待确认」。"""
    if not finding:
        return "low"
    if finding == "P3":
        return "review"
    return _finding_level(finding)


def _search(path: Path, *, live: bool, exact: bool = False) -> dict:
    try:
        data = serpapi.search_cached(path, allow_live=live)
    except Exception:  # noqa: BLE001 - live 网络抖动重试一次
        if not live:
            raise
        time.sleep(2)
        data = serpapi.search_cached(path, allow_live=True)
    if exact:
        try:
            exact_data = serpapi.search_exact_cached(path, allow_live=live)
        except Exception:  # noqa: BLE001 - exact 未录制/失败时保留 visual
            exact_data = None
        if exact_data:
            data = serpapi.merge_exact(data, exact_data)
    return data


def run(source: Path, *, live: bool, limit: int, sleep: float, exact: bool = False) -> dict:
    items = _items(source)
    if limit:
        items = items[:limit]
    before = _credits_left()
    credits_before = before
    rows: list[dict] = []
    for index, item in enumerate(items, 1):
        path = ROOT / str(item["path"])
        cached = serpapi.load_cached(path) is not None
        row = {
            "name": item.get("name") or path.stem,
            "brand": item.get("brand") or "",
            "origin": item.get("origin") or "",
            "no_person_visual": item.get("no_person_visual"),
            "cached": cached,
        }
        try:
            data = _search(path, live=live, exact=exact)
            assessed = websearch.assess(data)
            level = assessed.get("level")
            finding = websearch.finding_level(data)
            matches = data.get("matches") or []
            best = (assessed.get("matches") or [{}])[0]
            meta = data.get("_meta") or {}
            row.update(
                {
                    "level": level or "none",
                    "finding": finding or "none",
                    "risk": _risk_for(finding),
                    "match_count": len(matches),
                    "types": _type_counts(matches),
                    "domains": _domain_counts(matches),
                    "best_url": best.get("url") or "",
                    "best_domain": best.get("domain_kind") or "",
                    "best_type": best.get("match_type") or "",
                    "exact": meta.get("exact_matches"),
                    "visual": meta.get("visual_matches"),
                    "latency_s": meta.get("latency_s"),
                    "error": "",
                }
            )
            print(
                f"[{index}/{len(items)}] {row['name']} cached={cached} "
                f"level={row['level']} risk={row['risk']} "
                f"matches={row['match_count']} best={row['best_domain']}/{row['best_type']}",
                flush=True,
            )
        except Exception as exc:  # noqa: BLE001 - 单图失败不中断整批评测
            row.update(
                {
                    "level": "error",
                    "finding": "error",
                    "risk": "error",
                    "match_count": 0,
                    "types": {},
                    "domains": {},
                    "best_url": "",
                    "best_domain": "",
                    "best_type": "",
                    "exact": None,
                    "visual": None,
                    "latency_s": None,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
            print(f"[{index}/{len(items)}] {row['name']} ERROR {row['error']}", flush=True)
        rows.append(row)
        if live and not cached:
            time.sleep(max(0.0, sleep))

    after = _credits_left()
    credits_after = after
    levels = [row["level"] for row in rows if row["level"] != "error"]
    risks = [row["risk"] for row in rows if row["risk"] != "error"]
    strict = [row for row in rows if row["no_person_visual"] is True and row["level"] != "error"]
    latencies = [
        float(row["latency_s"])
        for row in rows
        if isinstance(row["latency_s"], (int, float))
    ]
    summary = {
        "total": len(rows),
        "errors": sum(1 for row in rows if row["level"] == "error"),
        "p0_p1": sum(1 for level in levels if level in {"P0", "P1"}),
        "p2": sum(1 for level in levels if level == "P2"),
        "none": sum(1 for level in levels if level == "none"),
        "risk_high": risks.count("high"),
        "risk_medium": risks.count("medium"),
        "risk_review": risks.count("review"),
        "risk_low": risks.count("low"),
        "strict_total": len(strict),
        "strict_p0_p1": sum(1 for row in strict if row["level"] in {"P0", "P1"}),
        "strict_p2": sum(1 for row in strict if row["level"] == "P2"),
        "strict_review": sum(1 for row in strict if row["risk"] == "review"),
        "strict_none": sum(1 for row in strict if row["level"] == "none"),
        "credits_before": credits_before,
        "credits_after": credits_after,
        "latency_p50": _pct(latencies, 0.5),
        "latency_p90": _pct(latencies, 0.9),
    }
    return {"sources": str(source), "summary": summary, "rows": rows}


def _markdown(report: dict) -> str:
    s = report["summary"]
    lines = [
        "# 干净广告误报测试（整图 SerpAPI）",
        "",
        f"- 数据集：`{report['sources']}`",
        f"- 总数：{s['total']}；错误 {s['errors']}；严格无人物子集 {s['strict_total']}",
        f"- 整图 assess：P0/P1 **{s['p0_p1']}**、P2 **{s['p2']}**、无命中 **{s['none']}**",
        f"- 产品映射：高 **{s['risk_high']}**、中 **{s['risk_medium']}**、"
        f"待确认 **{s['risk_review']}**、低 **{s['risk_low']}**",
        f"- 严格子集：P0/P1 **{s['strict_p0_p1']}**、P2 **{s['strict_p2']}**、"
        f"待确认 **{s['strict_review']}**、无命中 **{s['strict_none']}**",
        f"- 额度：{s['credits_before']} -> {s['credits_after']}",
        f"- 耗时 p50 / p90：{s['latency_p50']}s / {s['latency_p90']}s",
        "",
        "> Finding 定级与元素风险链同一口径：图库 full/partial → P0（高），"
        "公开网络同图 → P2（中，需确认授权），仅品牌官网或弱视觉相似 → P3（待确认）；"
        "无 bbox 的 Finding 会应用到所有元素。不是元素级检索，也不是侵权结论。",
        "",
        "| # | 图片 | 品牌 | 来源 | assess | finding | 产品风险 | 命中 | 最佳来源 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for index, row in enumerate(report["rows"], 1):
        best = f"{row['best_domain'] or '—'} / {row['best_type'] or '—'}"
        lines.append(
            f"| {index} | {row['name']} | {row['brand']} | {row['origin'][:4]} | "
            f"{row['level']} | {row.get('finding', '—')} | {row['risk']} | "
            f"{row['match_count']} | {best} |"
        )
    lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="干净广告整图误报测试")
    parser.add_argument("--sources", type=Path, default=DEFAULT_SOURCES)
    parser.add_argument(
        "--live", action="store_true", help="缺失图片真实调用 SerpAPI（每张 1 次额度）"
    )
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--sleep", type=float, default=1.0)
    parser.add_argument(
        "--exact",
        action="store_true",
        help="叠加精确匹配：优先回放 .exact.json；--live 时每张多消耗 1 次额度",
    )
    parser.add_argument("--report-prefix", default="live_report")
    args = parser.parse_args(argv)

    report = run(
        args.sources,
        live=args.live,
        limit=args.limit,
        sleep=args.sleep,
        exact=args.exact,
    )
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    json_path = OUT_DIR / f"{args.report_prefix}.json"
    md_path = OUT_DIR / f"{args.report_prefix}.md"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    md_path.write_text(_markdown(report), encoding="utf-8")
    s = report["summary"]
    print(
        f"完成：{s['total']} 张，高 {s['risk_high']} / 中 {s['risk_medium']} / "
        f"待确认 {s['risk_review']} / 低 {s['risk_low']}；"
        f"额度 {s['credits_before']}->{s['credits_after']}；报告 {md_path}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
