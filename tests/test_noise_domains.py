"""技术噪声域名表：跳转包装、代理缩略图、缓存页不进入证据与定级。"""

from __future__ import annotations

from pathlib import Path

import pytest
from app.config import settings
from app.tools import noise_domains, websearch

ROOT = Path(__file__).resolve().parents[1]
WATCHLISTS = ROOT / "data" / "watchlists"


@pytest.fixture(autouse=True)
def _repo_watchlists(monkeypatch):
    monkeypatch.setattr(settings, "watchlists_dir", WATCHLISTS)
    noise_domains.reset_cache()
    yield
    noise_domains.reset_cache()


def test_flags_redirects_proxies_and_cache_pages():
    noise = [
        "https://www.google.com/goto?url=CAESabc&gsessionid=x",
        "https://www.google.com/url?q=https://example.com/x",
        "https://encrypted-tbn0.gstatic.com/images?q=tbn:x",
        "https://lh3.googleusercontent.com/abc",
        "https://th.bing.com/th/id/OIP.x",
        "https://tse1.mm.bing.net/th?id=x",
        "https://cc.bingj.com/cache.aspx?q=x",
        "https://img1.baidu.com/it/u=1,2&fm=253",
        "https://gimg2.baidu.com/image_search/src=http:x",
        "https://cache.baiducontent.com/c?m=x",
        "https://nourl.ubs.baidu.com/57071",
        "https://avatars.mds.yandex.net/i?id=x",
        "https://im0-tub-ru.yandex.net/i?id=x",
        "https://images.weserv.nl/?url=example.com/x.jpg",
    ]
    for url in noise:
        assert noise_domains.is_noise_url(url), url


def test_keeps_real_source_pages():
    real = [
        "https://www.google.com/chromebook/",
        "https://www.google.com/store/apps/details?id=com.example",
        "https://baike.baidu.com/item/x",
        "https://market.yandex.ru/product/1",
        "https://www.shutterstock.com/image-photo/x",
        "https://www.pexels.com/photo/x-123/",
        "https://pixabay.com/photos/x-1/",
        "https://images.unsplash.com/photo-1",
        "https://www.instagram.com/p/abc",
        "https://www.sohu.com/a/1",
        "https://www.honor.com/cn/phones/honor-700/",
        "/evidence/demo-stock-page.html",
        "not a url",
    ]
    for url in real:
        assert not noise_domains.is_noise_url(url), url


def test_split_matches_keeps_order_and_counts():
    matches = [
        {"url": "https://www.google.com/goto?url=x"},
        {"url": "https://example.com/a"},
        {"url": "https://encrypted-tbn0.gstatic.com/x"},
        {"url": "https://example.com/b"},
    ]
    kept, dropped = noise_domains.split_matches(matches)
    assert [item["url"] for item in kept] == [
        "https://example.com/a",
        "https://example.com/b",
    ]
    assert dropped == 2


def test_missing_table_disables_filter(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "watchlists_dir", tmp_path)
    noise_domains.reset_cache()
    assert not noise_domains.is_noise_url("https://www.google.com/goto?url=x")


def test_classify_domain_marks_noise():
    assert (
        websearch.classify_domain("https://www.google.com/goto?url=x") == "noise"
    )
    assert (
        websearch.classify_domain("https://encrypted-tbn0.gstatic.com/x") == "noise"
    )
    assert (
        websearch.classify_domain("https://www.shutterstock.com/image-photo/x")
        == "stock"
    )


def test_assess_ignores_noise_only_matches():
    data = {
        "matches": [
            {
                "url": "https://www.google.com/goto?url=x",
                "match_type": "full",
                "domain_kind": "unknown",
            }
        ]
    }
    assert websearch.assess(data)["level"] is None
    assert websearch.finding_level(data) is None


def test_noise_does_not_mask_real_stock_match():
    data = {
        "matches": [
            {
                "url": "https://www.google.com/goto?url=x",
                "match_type": "full",
                "domain_kind": "unknown",
            },
            {
                "url": "https://www.shutterstock.com/image-photo/x",
                "match_type": "full",
                "domain_kind": "stock",
            },
        ]
    }
    assessed = websearch.assess(data)
    assert assessed["level"] == "P0"
    assert [item["url"] for item in assessed["matches"]] == [
        "https://www.shutterstock.com/image-photo/x"
    ]
    assert websearch.finding_level(data) == "P0"


def test_strip_noise_records_count():
    data = {
        "matches": [
            {"url": "https://www.google.com/goto?url=x"},
            {"url": "https://example.com/a"},
        ]
    }
    stripped = websearch._strip_noise(data)
    assert [item["url"] for item in stripped["matches"]] == ["https://example.com/a"]
    assert stripped["_meta"]["noise_filtered"] == 1
