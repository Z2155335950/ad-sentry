"""SerpAPI 盲测：URL 命中规则、来源格式兼容与汇总统计。"""

from __future__ import annotations

import json
from pathlib import Path

from app.eval import serpapi_blind as blind


def test_host_and_page_matching():
    assert blind.host_of("https://www.Example.com/a") == "example.com"
    assert blind.host_of("") == ""
    assert blind.page_matches(
        "https://example.com/cn/press/events/1/",
        "https://example.com/cn/press/events/1",
    )
    assert blind.page_matches(
        "https://example.com/cn/press/events/1/detail",
        "https://example.com/cn/press/events/1",
    )
    # 主页 / 上层目录不算页面命中
    assert not blind.page_matches(
        "https://example.com/cn/", "https://example.com/cn/press/events/1"
    )
    assert not blind.page_matches(
        "https://other.com/cn/press/events/1", "https://example.com/cn/press/events/1"
    )


def test_evaluate_entry_ranks_and_domains():
    entry = {
        "id": "x",
        "title": "",
        "path": "a.jpg",
        "source_page": "https://brand.com/cn/press/a",
        "image_url": "https://cdn.brand.com/img.jpg",
    }
    data = {
        "matches": [
            {"url": "https://other.com/x", "match_type": "similar", "domain_kind": "social"},
            {
                "url": "https://brand.com/cn/press/a/deep",
                "match_type": "similar",
                "domain_kind": "news",
            },
            {
                "url": "https://cdn.brand.com/img.jpg",
                "match_type": "similar",
                "domain_kind": "unknown",
            },
        ],
        "_meta": {"exact_matches": 0, "visual_matches": 3, "latency_s": 3.2},
    }
    result = blind.evaluate_entry(entry, data, top_n=5)
    assert result.recorded
    assert result.host_hit and result.page_hit
    assert result.hit_rank == 2  # 第 1 名是 other.com
    assert result.visual == 3
    assert result.top_domains == {"social": 1, "news": 1, "unknown": 1}
    assert result.latency_s == 3.2


def test_evaluate_entry_image_host_is_truth_but_not_page():
    entry = {
        "id": "y",
        "title": "",
        "path": "b.jpg",
        "source_page": "https://brand.com/press/b",
        "image_url": "https://cdn.brand.net/b.jpg",
    }
    data = {
        "matches": [
            {
                "url": "https://cdn.brand.net/b.jpg",
                "match_type": "similar",
                "domain_kind": "unknown",
            }
        ],
        "_meta": {"visual_matches": 1},
    }
    result = blind.evaluate_entry(entry, data)
    assert result.host_hit
    assert not result.page_hit
    assert result.hit_rank == 1


def test_evaluate_entry_family_hit_uses_brand_subdomain_or_region():
    entry = {
        "id": "c",
        "title": "",
        "path": "d.jpg",
        "source_page": "https://www.chagee.com/zh-cn/product/fresh-milk-tea-series",
        "image_url": "https://img-official-prod-cn.chagee.com/x.jpg",
    }
    data = {
        "matches": [
            {"url": "https://baijiahao.baidu.com/s?id=1", "match_type": "similar"},
            {"url": "https://vn.chagee.com/menu", "match_type": "similar"},
        ],
        "_meta": {"visual_matches": 2},
    }
    result = blind.evaluate_entry(entry, data, top_n=5)
    assert not result.host_hit
    assert result.family_hit
    assert result.family_rank == 2
    assert not result.page_hit


def test_evaluate_entry_without_cache():
    entry = {
        "id": "z",
        "title": "",
        "path": "c.jpg",
        "source_page": "https://brand.com/c",
        "image_url": "",
    }
    result = blind.evaluate_entry(entry, None)
    assert not result.recorded
    assert result.error is None


def test_load_sources_supports_both_schemas(tmp_path: Path):
    payload = {
        "items": [
            {
                "name": "a",
                "title": "A",
                "path": "x/a.jpg",
                "source_page": "https://brand.com/a",
                "image_url": "https://brand.com/a.jpg",
            },
            {
                "file": "b.jpg",
                "page_title": "B",
                "path": "x/b.jpg",
                "page_url": "https://site.com/b",
                "image_url": "https://site.com/b.jpg",
            },
        ]
    }
    source = tmp_path / "sources.json"
    source.write_text(json.dumps(payload), encoding="utf-8")
    entries = blind.load_sources(source)
    assert [entry["id"] for entry in entries] == ["a", "b"]
    assert entries[0]["source_page"] == "https://brand.com/a"
    assert entries[1]["source_page"] == "https://site.com/b"
    assert entries[1]["title"] == "B"


def test_summarize_rates_wilson_and_latency():
    base = {
        "title": "",
        "path": "",
        "source_page": "https://brand.com/x",
        "recorded": True,
        "matches": 3,
        "exact": 0,
        "visual": 3,
        "top_domains": {"social": 2},
        "first_url": "https://other.com/x",
        "first_host": "other.com",
    }
    hit = blind.EntryResult(
        id="hit",
        host_hit=True,
        page_hit=True,
        hit_rank=1,
        latency_s=4.0,
        **base,
    )
    miss = blind.EntryResult(
        id="miss",
        host_hit=False,
        page_hit=False,
        hit_rank=None,
        latency_s=6.0,
        **base,
    )
    summary = blind.summarize([hit, miss])
    assert summary["recorded"] == 2
    assert summary["host_hits"] == 1
    assert summary["host_rate"] == 0.5
    assert summary["family_hits"] == 0
    assert summary["family_rate"] == 0.0
    low, high = summary["host_wilson"]
    assert 0.0 <= low < 0.5 < high <= 1.0
    assert summary["latency_p50"] == 5.0
    assert summary["domains"] == {"social": 4}
