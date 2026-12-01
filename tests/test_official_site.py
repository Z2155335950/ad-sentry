"""官网文本通道：图片 URL 抽取、文本检索缓存与查询构造。"""

from __future__ import annotations

import hashlib
import json

import pytest
from app.config import settings
from app.tools import base, brand_domains, official_site


def test_extract_image_urls_from_meta_img_and_srcset():
    html = """
    <html><head>
      <meta property="og:image" content="/og.jpg">
    </head><body>
      <img src="a.png" srcset="b.png 2x, c.png 3x">
      <img data-src="//cdn.example.com/d.jpg">
      <img src="data:image/png;base64,AAAA">
      <img src="/a.png">
    </body></html>
    """
    urls = official_site.extract_image_urls(
        html, "https://example.com/news/1", limit=10
    )
    assert urls[0] == "https://example.com/og.jpg"
    assert "https://example.com/news/a.png" in urls
    assert "https://example.com/news/b.png" in urls
    assert "https://cdn.example.com/d.jpg" in urls
    assert all(not url.startswith("data:") for url in urls)
    assert len(urls) == len(set(urls))


def test_extract_image_urls_respects_limit():
    html = "".join(f'<img src="/{index}.jpg">' for index in range(20))
    urls = official_site.extract_image_urls(html, "https://example.com/", limit=5)
    assert len(urls) == 5


def test_search_text_cache_replay_and_unavailable(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "serpapi_text_cache_dir", tmp_path / "text")
    query = "site:anta.com 安踏"
    official_site.save_cached(
        query,
        {
            "engine": "google",
            "query": query,
            "results": [
                {"position": 1, "link": "https://anta.com/news/detail?id=1"}
            ],
            "_meta": {},
        },
    )
    data = official_site.search_text(query)
    assert data["results"][0]["link"].startswith("https://anta.com/")

    with pytest.raises(base.ToolUnavailable):
        official_site.search_text("site:anta.com 不存在")


def test_search_text_without_key_is_unavailable(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "serpapi_text_cache_dir", tmp_path / "text")
    monkeypatch.setattr(settings, "serpapi_api_key", "")
    with pytest.raises(base.ToolUnavailable):
        official_site.search_text("site:anta.com 安踏", allow_live=True)


def _write_legacy_cache(tmp_path, query: str, engine: str, link: str) -> None:
    directory = tmp_path / "text"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{hashlib.sha256(query.encode('utf-8')).hexdigest()}.json"
    payload = {
        "engine": engine,
        "query": query,
        "results": [{"position": 1, "link": link}],
        "_meta": {},
    }
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def test_load_cached_reads_legacy_query_only_key(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "serpapi_text_cache_dir", tmp_path / "text")
    query = "site:mi.com 小米 Xiaomi 17"
    _write_legacy_cache(tmp_path, query, "google", "https://www.mi.com/tw/product/xiaomi-17/")
    data = official_site.load_cached(query)
    assert data is not None
    assert data["results"][0]["link"] == "https://www.mi.com/tw/product/xiaomi-17/"


def test_load_cached_legacy_key_checks_engine(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "serpapi_text_cache_dir", tmp_path / "text")
    query = "site:anta.com 安踏"
    _write_legacy_cache(tmp_path, query, "baidu", "https://www.anta.cn/")
    assert official_site.load_cached(query, engine="google") is None
    assert official_site.load_cached(query, engine="baidu") is not None


def test_build_query_uses_primary_root():
    assert official_site.build_query("霸王茶姬") == "site:chagee.com 霸王茶姬"
    assert official_site.build_query("安踏", "跑鞋") == "site:anta.com 跑鞋"
    assert official_site.build_query("不存在的品牌") == ""


def test_brands_for_hosts_maps_regional_and_subdomains():
    assert brand_domains.brands_for_hosts({"https://vn.chagee.com/menu"}) == frozenset(
        {"霸王茶姬"}
    )
    assert brand_domains.brands_for_hosts({"https://consumer.huawei.com/cn/"}) == frozenset(
        {"华为"}
    )
    assert brand_domains.brands_for_hosts({"https://example.com/"}) == frozenset()


def test_cached_query_for_brand_prefers_most_results(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "serpapi_text_cache_dir", tmp_path / "text")
    best_query = "霸王茶姬 原叶鲜奶茶"
    other_query = "site:chagee.com 原叶鲜奶茶"
    official_site.save_cached(
        best_query,
        {
            "engine": "google",
            "query": best_query,
            "results": [{"link": "https://www.chagee.com.sg/a"}] * 8,
            "_meta": {},
        },
    )
    official_site.save_cached(
        other_query,
        {
            "engine": "google",
            "query": other_query,
            "results": [{"link": "https://www.chagee.com.sg/b"}] * 2,
            "_meta": {},
        },
    )
    best = official_site.cached_query_for_brand("霸王茶姬")
    assert best is not None
    assert best["query"] == best_query
    assert best["engine"] == "google"
    assert best["unscoped"] is True


def test_infer_brand_from_matches_single_official_domain():
    matches = [
        {
            "url": "https://www.chagee.us/product/Tea-Lattes",
            "title": "CHAGEE official website – About Products",
        }
    ]
    assert brand_domains.infer_brand_from_matches(matches) == "霸王茶姬"


def test_infer_brand_from_matches_uses_title_consensus():
    matches = [
        {
            "url": "https://www.mi.com/nl/product/xiaomi-17/",
            "title": f"Xiaomi 17 listing {index}",
        }
        for index in range(4)
    ]
    matches.append(
        {
            "url": "https://store.oppo.com/cn/app/product/index",
            "title": "OPPO Find X9",
        }
    )
    assert brand_domains.infer_brand_from_matches(matches) == "小米"


def test_infer_brand_from_matches_skips_competitor_noise():
    matches = [
        {"url": "https://www.nike.com/my/jordan", "title": "Nike Air"}
        for _ in range(3)
    ]
    matches += [
        {"url": "https://www.adidas.com/us/adizero", "title": "adidas Adizero"}
        for _ in range(2)
    ]
    matches += [
        {"url": "https://example.com/runner", "title": "running shoe"}
        for _ in range(15)
    ]
    assert brand_domains.infer_brand_from_matches(matches) == ""


def test_build_query_unscoped_uses_brand_and_terms():
    assert official_site.build_query("安踏", "跑鞋", unscoped=True) == "安踏 跑鞋"
    assert official_site.build_query("霸王茶姬", unscoped=True) == "霸王茶姬"
