"""SerpAPI 图搜：响应归一化、上传压缩与额度安全的缓存回放。"""

from __future__ import annotations

from io import BytesIO

import pytest
from app.config import settings
from app.tools import base, serpapi, websearch
from PIL import Image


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
