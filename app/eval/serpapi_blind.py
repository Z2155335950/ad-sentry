"""SerpAPI Google Lens 公开图盲测：按已知来源页统计 Top-N 命中。

真值来自盲测集 ``sources.json`` 里的来源页与原图 URL。命中分三档：

- **严格主机命中**：Top-N 任一来源的主机等于来源页或原图 URL 的主机（去掉 www.）；
- **品牌官网域名族命中**：Top-N 任一来源属于来源品牌的主域/子域/地区站
  （``brand_domains``，如 ``chagee.us``、``vn.chagee.com`` 对 ``chagee.com``）；
- **页面命中**：主机相同，且命中 URL 的路径等于来源页路径、或位于其路径之下
  （更严格，主页不算页面命中）。

Google Lens 的 ``visual_matches`` 在本项目里映射为 ``similar`` → P2，
``exact_matches`` 映射为 ``full``；因此本盲测天然不产出 P0/P1，报告会写清这一点。
"""

from __future__ import annotations

import json
import math
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path
from urllib.parse import urlparse

from app.tools import brand_domains

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SOURCES = ROOT / "fixtures" / "eval_blind" / "china_public_ads" / "sources.json"


def host_of(url: str | None) -> str:
    if not url:
        return ""
    host = (urlparse(str(url)).netloc or "").casefold()
    return host[4:] if host.startswith("www.") else host


def path_of(url: str | None) -> str:
    if not url:
        return ""
    return (urlparse(str(url)).path or "").rstrip("/").casefold()


def page_matches(match_url: str | None, source_url: str | None) -> bool:
    """命中 URL 与来源页是否在「同一页」：主机相同且路径从来源页向下延伸。"""
    if not match_url or not source_url:
        return False
    if host_of(match_url) != host_of(source_url):
        return False
    match_path, source_path = path_of(match_url), path_of(source_url)
    if not match_path or not source_path:
        return True
    return match_path == source_path or match_path.startswith(source_path + "/")


def load_sources(path: str | Path) -> list[dict]:
    """兼容两种来源格式：china（name/source_page）与 digitaling（file/page_url）。"""
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(payload, dict):
        items = payload.get("items") or payload.get("images") or payload.get("samples")
        if items is None:
            items = list(payload.values())
    else:
        items = payload
    entries: list[dict] = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        image = item.get("path")
        if not image:
            continue
        if item.get("file"):
            ident = Path(str(item["file"])).stem
        else:
            ident = item.get("name") or f"item-{index + 1}"
        entries.append(
            {
                "id": str(ident),
                "title": str(item.get("title") or item.get("page_title") or ""),
                "path": str(image),
                "source_page": str(item.get("source_page") or item.get("page_url") or ""),
                "image_url": str(item.get("image_url") or ""),
            }
        )
    return entries


@dataclass
class EntryResult:
    id: str
    title: str
    path: str
    source_page: str
    recorded: bool
    matches: int = 0
    exact: int = 0
    visual: int = 0
    latency_s: float | None = None
    host_hit: bool = False
    page_hit: bool = False
    hit_rank: int | None = None
    family_hit: bool = False
    family_rank: int | None = None
    first_url: str = ""
    first_host: str = ""
    top_domains: dict = field(default_factory=dict)
    error: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)


def evaluate_entry(entry: dict, data: dict | None, *, top_n: int = 5) -> EntryResult:
    result = EntryResult(
        id=entry["id"],
        title=entry.get("title", ""),
        path=entry["path"],
        source_page=entry.get("source_page", ""),
        recorded=data is not None,
    )
    if data is None:
        return result

    matches = [item for item in data.get("matches") or [] if isinstance(item, dict)]
    meta = data.get("_meta") or {}
    result.matches = len(matches)
    result.exact = int(
        meta.get("exact_matches")
        or sum(1 for item in matches if item.get("match_type") == "full")
    )
    result.visual = int(
        meta.get("visual_matches")
        or sum(1 for item in matches if item.get("match_type") == "similar")
    )
    latency = meta.get("latency_s")
    if isinstance(latency, (int, float)):
        result.latency_s = round(float(latency), 2)

    top = matches[:top_n]
    result.top_domains = dict(
        Counter(str(item.get("domain_kind") or "unknown") for item in top)
    )
    if top:
        result.first_url = str(top[0].get("url") or "")
        result.first_host = host_of(result.first_url)

    truth_hosts = {
        host
        for host in (host_of(entry.get("source_page")), host_of(entry.get("image_url")))
        if host
    }
    family_labels = brand_domains.family_for_hosts(truth_hosts)
    for rank, item in enumerate(top, start=1):
        url = str(item.get("url") or "")
        if url and host_of(url) in truth_hosts:
            result.host_hit = True
            if result.hit_rank is None:
                result.hit_rank = rank
        if url and not result.family_hit:
            if brand_domains.host_in_family(host_of(url), family_labels):
                result.family_hit = True
                result.family_rank = rank
        if page_matches(url, entry.get("source_page")):
            result.page_hit = True
    return result


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n <= 0:
        return (0.0, 0.0)
    p = k / n
    denominator = 1 + z * z / n
    centre = p + z * z / (2 * n)
    margin = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return (max(0.0, (centre - margin) / denominator), min(1.0, (centre + margin) / denominator))


def percentile(values: list[float], ratio: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    position = (len(ordered) - 1) * ratio
    low, high = math.floor(position), math.ceil(position)
    if low == high:
        return ordered[int(position)]
    return ordered[low] * (high - position) + ordered[high] * (position - low)


def summarize(results: list[EntryResult]) -> dict:
    recorded = [item for item in results if item.recorded and item.error is None]
    total = len(results)
    n = len(recorded)
    host_hits = sum(1 for item in recorded if item.host_hit)
    page_hits = sum(1 for item in recorded if item.page_hit)
    family_hits = sum(1 for item in recorded if item.family_hit)
    top1 = sum(1 for item in recorded if item.hit_rank == 1)
    ranks = [item.hit_rank for item in recorded if item.hit_rank is not None]
    latencies = [
        item.latency_s for item in recorded if isinstance(item.latency_s, (int, float))
    ]
    domains: Counter = Counter()
    for item in recorded:
        domains.update(item.top_domains)
    host_low, host_high = wilson(host_hits, n)
    page_low, page_high = wilson(page_hits, n)
    family_low, family_high = wilson(family_hits, n)
    return {
        "total": total,
        "recorded": n,
        "not_recorded": total - n,
        "errors": sum(1 for item in results if item.error),
        "host_hits": host_hits,
        "host_rate": round(host_hits / n, 4) if n else 0.0,
        "host_wilson": [round(host_low, 4), round(host_high, 4)],
        "page_hits": page_hits,
        "page_rate": round(page_hits / n, 4) if n else 0.0,
        "page_wilson": [round(page_low, 4), round(page_high, 4)],
        "family_hits": family_hits,
        "family_rate": round(family_hits / n, 4) if n else 0.0,
        "family_wilson": [round(family_low, 4), round(family_high, 4)],
        "top1_hits": top1,
        "hit_ranks": ranks,
        "exact": sum(item.exact for item in recorded),
        "visual": sum(item.visual for item in recorded),
        "latency_p50": round(percentile(latencies, 0.5), 2),
        "latency_p90": round(percentile(latencies, 0.9), 2),
        "domains": dict(domains.most_common()),
    }


def render_markdown(
    results: list[EntryResult],
    summary: dict,
    *,
    dataset: str,
    top_n: int,
    credits_spent: int | None = None,
    credits_left: int | None = None,
) -> str:
    def pct(value: float) -> str:
        return f"{value * 100:.1f}%"

    low, high = summary["host_wilson"]
    page_low, page_high = summary["page_wilson"]
    fam_low, fam_high = summary["family_wilson"]
    lines = [
        "# SerpAPI Google Lens 盲测报告",
        "",
        f"- 数据集：{dataset}（{summary['total']} 张）",
        f"- provider：Google Lens（SerpAPI），Top {top_n}，已录制样例回放",
        f"- 录制：{summary['recorded']}/{summary['total']}"
        + (f"，本轮消耗 {credits_spent} 次额度" if credits_spent else "")
        + (f"，账户剩余 {credits_left}" if credits_left is not None else ""),
        f"- **Top-{top_n} 来源主机命中：{summary['host_hits']}/{summary['recorded']}"
        f"（{pct(summary['host_rate'])}，Wilson {pct(low)}–{pct(high)}）**",
        f"- Top-{top_n} 来源页面路径命中：{summary['page_hits']}/{summary['recorded']}"
        f"（{pct(summary['page_rate'])}，Wilson {pct(page_low)}–{pct(page_high)}）",
        f"- Top-{top_n} 品牌官网域名族命中（主域/子域/地区站）："
        f"{summary['family_hits']}/{summary['recorded']}"
        f"（{pct(summary['family_rate'])}，Wilson {pct(fam_low)}–{pct(fam_high)}）",
        f"- 第 1 名命中：{summary['top1_hits']}；"
        f"exact / visual 命中：{summary['exact']} / {summary['visual']}",
        f"- 单图耗时 p50 / p90：{summary['latency_p50']}s / {summary['latency_p90']}s",
        f"- Top-{top_n} 域名分布：{summary['domains'] or '无'}",
        "",
        "> 本盲测只统计「公开来源页是否出现在 Top-N」，不是侵权判定。"
        "严格主机命中按来源页/原图主机逐字比较；品牌官网域名族命中把同品牌的"
        "子域与地区站也算官方来源，口径更宽，两个数分开报告。"
        "visual_matches 在本项目映射为 similar（P2）；exact_matches 映射为 full，"
        "可以参与 P0/P1 定级（仍要求可点来源 URL）。",
    ]
    if summary["errors"]:
        lines.append(
            f"> 录制失败 {summary['errors']} 张（多为客户端超时）；超时的搜索请求"
            "可能仍被计费，额度以账户差额为准。"
        )
    lines += [
        "",
        f"## 逐图结果（Top {top_n}）",
        "| # | 图片 | 主机命中 | 品牌族命中 | 页面命中 | 命中名次 "
        "| 品牌族名次 | 首个来源主机 | exact/visual | 耗时 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for index, item in enumerate(results, start=1):
        if item.error:
            lines.append(
                f"| {index} | {item.id} | — | — | — | — | — | 录制失败：{item.error} | — | — |"
            )
            continue
        if not item.recorded:
            lines.append(
                f"| {index} | {item.id} | — | — | — | — | — | 未录制 | — | — |"
            )
            continue
        lines.append(
            f"| {index} | {item.id} | {'是' if item.host_hit else '否'} "
            f"| {'是' if item.family_hit else '否'} "
            f"| {'是' if item.page_hit else '否'} "
            f"| {item.hit_rank or '—'} | {item.family_rank or '—'} "
            f"| {item.first_host or '—'} "
            f"| {item.exact}/{item.visual} "
            f"| {item.latency_s if item.latency_s is not None else '—'}s |"
        )
    lines.append("")
    return "\n".join(lines)


def build_report(
    results: list[EntryResult],
    *,
    dataset: str,
    top_n: int,
    credits_spent: int | None = None,
    credits_left: int | None = None,
) -> tuple[dict, str]:
    summary = summarize(results)
    payload = {
        "dataset": dataset,
        "top_n": top_n,
        "credits_spent": credits_spent,
        "credits_left": credits_left,
        "summary": summary,
        "items": [item.to_dict() for item in results],
    }
    markdown = render_markdown(
        results,
        summary,
        dataset=dataset,
        top_n=top_n,
        credits_spent=credits_spent,
        credits_left=credits_left,
    )
    return payload, markdown
