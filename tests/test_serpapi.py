"""SerpAPI 图搜：响应归一化、上传压缩与额度安全的缓存回放。"""

from __future__ import annotations

from io import BytesIO

import pytest
from app.config import settings
from app.tools import base, serpapi, websearch
from PIL import Image


def test_normalize_marks_brand_official_domain_from_guess_labels():
    payload = {
        "visual_matches": [
            {"link": "https://vn.chagee.com/menu", "title": "茶姬菜单"},
            {"link": "https://weibo.com/1", "title": "微博"},
        ],
        "knowledge_graph": [{"title": "霸王茶姬"}],
    }
    normalized = serpapi.normalize_response(payload)
    kinds = {match["url"]: match["domain_kind"] for match in normalized["matches"]}
    assert kinds["https://vn.chagee.com/menu"] == "official"
    assert kinds["https://weibo.com/1"] == "social"
    official = next(
        match for match in normalized["matches"] if match["url"].endswith("chagee.com/menu")
    )
    assert "品牌官网域名" in official["note"]


def test_normalize_marks_official_from_result_titles_when_labels_missing():
    payload = {
        "exact_matches": [
            {
                "link": "https://consumer.huawei.com/cn/press/events/2026/demo",
                "title": "HUAWEI Mate 90 series press event",
            },
            {
                "link": "https://www.notebookcheck.net/Xiaomi-17.html",
                "title": "Xiaomi 17 review",
            },
        ],
    }
    normalized = serpapi.normalize_response(payload, search_type="exact_matches")
    kinds = {match["url"]: match["domain_kind"] for match in normalized["matches"]}
    assert (
        kinds["https://consumer.huawei.com/cn/press/events/2026/demo"] == "official"
    )
    assert kinds["https://www.notebookcheck.net/Xiaomi-17.html"] == "unknown"


def test_normalize_serpapi_response_maps_matches_and_dedupes():
    payload = {
        "exact_matches": [
            {
                "link": "https://www.shutterstock.com/image-photo/1",
                "title": "Stock photo",
                "source": "Shutterstock",
                "thumbnail": "https://img.example/t.jpg",
            }
        ],
        "visual_matches": [
            {
                "link": "https://www.shutterstock.com/image-photo/1",
                "title": "duplicate",
            },
            {
                "link": "https://www.instagram.com/p/abc",
                "title": "Instagram post",
            },
        ],
        "products": [
            {
                "link": "https://www.amazon.com/dp/B000",
                "title": "Product page",
            }
        ],
        "knowledge_graph": [{"title": "Cosmetics"}],
        "text_results": [{"text": "brand campaign"}],
    }
    normalized = serpapi.normalize_response(payload)
    assert normalized["provider"] == "serpapi_google_lens"
    assert normalized["best_guess_labels"] == ["Cosmetics", "brand campaign"]
    by_url = {match["url"]: match for match in normalized["matches"]}
    assert len(by_url) == 3
    assert by_url["https://www.shutterstock.com/image-photo/1"]["match_type"] == "full"
    assert by_url["https://www.shutterstock.com/image-photo/1"]["domain_kind"] == "stock"
    assert by_url["https://www.instagram.com/p/abc"]["match_type"] == "similar"
    assert by_url["https://www.instagram.com/p/abc"]["domain_kind"] == "social"
    assert by_url["https://www.amazon.com/dp/B000"]["domain_kind"] == "ecommerce"


def test_prepare_upload_limits_size_and_long_side(tmp_path):
    image = Image.new("RGBA", (2400, 1600), (120, 40, 40, 180))
    path = tmp_path / "large.png"
    image.save(path)
    data = serpapi.prepare_upload(path)
    assert len(data) <= serpapi.MAX_UPLOAD_BYTES
    decoded = Image.open(BytesIO(data))
    assert max(decoded.size) <= serpapi.MAX_SIDE
    assert decoded.format == "JPEG"


def test_cache_only_replays_without_network(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "serpapi_cache_dir", tmp_path / "cache")
    image = tmp_path / "query.png"
    Image.new("RGB", (128, 128), (240, 240, 240)).save(image)
    serpapi.save_cached(
        image,
        {
            "provider": "serpapi_google_lens",
            "matches": [
                {
                    "url": "https://www.gettyimages.com/detail/1",
                    "title": "Getty",
                    "match_type": "full",
                    "domain_kind": "stock",
                }
            ],
            "best_guess_labels": [],
        },
    )

    def boom(*_args, **_kwargs):
        raise AssertionError("cache_only 不允许发起网络请求")

    monkeypatch.setattr(serpapi.httpx, "get", boom)
    monkeypatch.setattr(serpapi.httpx, "post", boom)
    data = serpapi.search_cached(image, allow_live=False)
    assert data["matches"][0]["url"] == "https://www.gettyimages.com/detail/1"


def test_cache_miss_in_cache_only_is_unavailable(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "serpapi_cache_dir", tmp_path / "cache")
    image = tmp_path / "missing.png"
    Image.new("RGB", (64, 64), "white").save(image)
    with pytest.raises(base.ToolUnavailable):
        serpapi.search_cached(image, allow_live=False)


def test_websearch_live_search_dispatches_to_serpapi(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "image_search_provider", "serpapi")
    monkeypatch.setattr(settings, "serpapi_cache_only", False)
    monkeypatch.setattr(
        serpapi,
        "search_cached",
        lambda path, allow_live: {
            "provider": "serpapi_google_lens",
            "matches": [{"url": "https://example.org/a"}],
            "allow_live": allow_live,
        },
    )
    result = websearch.live_search(tmp_path / "crop.png")
    assert result["provider"] == "serpapi_google_lens"
    assert result["allow_live"] is True


def test_serpapi_cost_used_for_element_search(monkeypatch):
    monkeypatch.setattr(settings, "image_search_provider", "serpapi")
    assert websearch.search_cost_usd() == serpapi.COST_PER_SEARCH_USD


def test_upload_and_search_use_serpapi_timeout(monkeypatch):
    monkeypatch.setattr(settings, "serpapi_api_key", "test-key")
    monkeypatch.setattr(settings, "serpapi_timeout", 20.0)
    calls: dict[str, float | None] = {}

    class FakeResponse:
        def __init__(self, payload: dict) -> None:
            self._payload = payload

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return self._payload

    def fake_post(_url, **kwargs):
        calls["post_timeout"] = kwargs.get("timeout")
        return FakeResponse({"image_id": "img-1"})

    def fake_get(_url, **kwargs):
        calls["get_timeout"] = kwargs.get("timeout")
        return FakeResponse({"visual_matches": []})

    monkeypatch.setattr(serpapi.httpx, "post", fake_post)
    monkeypatch.setattr(serpapi.httpx, "get", fake_get)

    assert serpapi.upload_image(b"x") == "img-1"
    assert serpapi.search_image_id("img-1") == {"visual_matches": []}
    assert calls == {"post_timeout": 20.0, "get_timeout": 20.0}


def test_normalize_exact_matches_marks_note_and_ignores_visual():
    payload = {
        "exact_matches": [
            {"link": "https://www.gettyimages.com/detail/1", "title": "Getty"}
        ],
        "visual_matches": [{"link": "https://instagram.com/p/1", "title": "ig"}],
    }
    normalized = serpapi.normalize_response(payload, search_type="exact_matches")
    assert [match["url"] for match in normalized["matches"]] == [
        "https://www.gettyimages.com/detail/1"
    ]
    match = normalized["matches"][0]
    assert match["match_type"] == "full"
    assert "精确匹配" in match["note"]


def test_search_image_id_uses_search_type(monkeypatch):
    monkeypatch.setattr(settings, "serpapi_api_key", "test-key")
    captured: dict = {}

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return {"exact_matches": []}

    def fake_get(_url, **kwargs):
        captured.update(kwargs.get("params") or {})
        return FakeResponse()

    monkeypatch.setattr(serpapi.httpx, "get", fake_get)
    serpapi.search_image_id("img-1", search_type="exact_matches")
    assert captured["type"] == "exact_matches"
    assert captured["image_id"] == "img-1"


def test_exact_cache_is_separate_and_replays_without_network(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "serpapi_cache_dir", tmp_path / "cache")
    image = tmp_path / "query.png"
    Image.new("RGB", (128, 128), "white").save(image)
    assert serpapi.exact_cache_path(image) != serpapi.cache_path(image)
    serpapi.save_cached_exact(
        image,
        {
            "provider": "serpapi_google_lens",
            "matches": [
                {
                    "url": "https://www.shutterstock.com/image-photo/1",
                    "title": "Stock",
                    "match_type": "full",
                    "domain_kind": "stock",
                    "note": "Google Lens 精确匹配（像素级重复）",
                }
            ],
            "best_guess_labels": [],
        },
    )

    def boom(*_args, **_kwargs):
        raise AssertionError("精确匹配回放不允许联网")

    monkeypatch.setattr(serpapi.httpx, "get", boom)
    monkeypatch.setattr(serpapi.httpx, "post", boom)
    data = serpapi.search_exact_cached(image, allow_live=False)
    assert data["matches"][0]["match_type"] == "full"


def test_exact_cache_miss_in_cache_only_is_unavailable(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "serpapi_cache_dir", tmp_path / "cache")
    image = tmp_path / "missing.png"
    Image.new("RGB", (64, 64), "white").save(image)
    with pytest.raises(base.ToolUnavailable):
        serpapi.search_exact_cached(image, allow_live=False)


def test_merge_exact_puts_exact_first_and_dedupes():
    visual = {
        "provider": "serpapi_google_lens",
        "matches": [
            {"url": "https://a.example/x", "match_type": "similar"},
            {"url": "https://b.example/y", "match_type": "similar"},
        ],
        "best_guess_labels": ["label"],
        "_meta": {"search_type": "all"},
    }
    exact = {
        "provider": "serpapi_google_lens",
        "matches": [
            {
                "url": "https://b.example/y",
                "match_type": "full",
                "note": "Google Lens 精确匹配（像素级重复）",
            },
            {"url": "https://c.example/z", "match_type": "full"},
        ],
        "best_guess_labels": [],
        "_meta": {"recorded_at": "2026-12-01T00:00:00"},
    }
    merged = serpapi.merge_exact(visual, exact)
    assert [match["url"] for match in merged["matches"]] == [
        "https://b.example/y",
        "https://c.example/z",
        "https://a.example/x",
    ]
    assert merged["matches"][0]["match_type"] == "full"
    assert merged["_meta"]["exact_pass"]["matches"] == 2


def test_merge_exact_limits_bulk_matches_and_keeps_visual(monkeypatch):
    monkeypatch.setattr(serpapi, "EXACT_MERGE_LIMIT", 3)
    visual = {
        "provider": "serpapi_google_lens",
        "matches": [{"url": "https://visual.example/x", "match_type": "similar"}],
        "best_guess_labels": [],
        "_meta": {},
    }
    exact = {
        "provider": "serpapi_google_lens",
        "matches": [
            {"url": f"https://exact.example/{index}", "match_type": "full"}
            for index in range(10)
        ],
        "best_guess_labels": [],
        "_meta": {},
    }
    merged = serpapi.merge_exact(visual, exact)
    urls = [match["url"] for match in merged["matches"]]
    assert len(urls) == 4
    assert urls[-1] == "https://visual.example/x"
    assert merged["_meta"]["exact_pass"]["matches"] == 10
    assert merged["_meta"]["exact_pass"]["merged"] == 3


def test_exact_pass_enabled_modes(monkeypatch):
    monkeypatch.setattr(settings, "serpapi_exact_pass", "off")
    assert not serpapi.exact_pass_enabled("whole")
    assert not serpapi.exact_pass_enabled("element")
    monkeypatch.setattr(settings, "serpapi_exact_pass", "whole")
    assert serpapi.exact_pass_enabled("whole")
    assert not serpapi.exact_pass_enabled("element")
    monkeypatch.setattr(settings, "serpapi_exact_pass", "all")
    assert serpapi.exact_pass_enabled("whole")
    assert serpapi.exact_pass_enabled("element")


def test_live_search_merges_exact_only_for_whole(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "image_search_provider", "serpapi")
    monkeypatch.setattr(settings, "serpapi_exact_pass", "whole")
    visual = {
        "provider": "serpapi_google_lens",
        "matches": [{"url": "https://a.example/x", "match_type": "similar"}],
        "best_guess_labels": [],
        "_meta": {"search_type": "all"},
    }
    exact = {
        "provider": "serpapi_google_lens",
        "matches": [
            {
                "url": "https://b.example/y",
                "match_type": "full",
                "note": "Google Lens 精确匹配（像素级重复）",
            }
        ],
        "best_guess_labels": [],
        "_meta": {"recorded_at": "2026-12-01T00:00:00"},
    }
    calls = {"exact": 0}
    monkeypatch.setattr(serpapi, "search_cached", lambda *_a, **_k: dict(visual))
    monkeypatch.setattr(
        serpapi,
        "search_exact_cached",
        lambda *_a, **_k: calls.__setitem__("exact", calls["exact"] + 1) or dict(exact),
    )
    path = tmp_path / "crop.png"

    whole = websearch.live_search(path, scope="whole")
    assert [match["url"] for match in whole["matches"]] == [
        "https://b.example/y",
        "https://a.example/x",
    ]
    assert whole["_meta"]["exact_pass"]["status"] == "applied"
    assert calls["exact"] == 1

    element = websearch.live_search(path, scope="element")
    assert [match["url"] for match in element["matches"]] == ["https://a.example/x"]
    assert calls["exact"] == 1


def test_recent_search_counter_tracks_live_searches_only():
    serpapi.reset_recent_searches()
    assert serpapi.recent_search_count() == 0
    serpapi._note_search()
    serpapi._note_search()
    assert serpapi.recent_search_count() == 2
    assert serpapi.recent_search_count(window=0.0) == 0
    serpapi.reset_recent_searches()
