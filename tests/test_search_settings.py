"""图搜 provider 切换与 key 记忆：设置文件、掩码、provider 映射。"""

from __future__ import annotations

import json

import pytest
from app import search_settings
from app.config import settings
from app.main import app
from app.pipeline import elements
from app.tools import baidu_image_search, baidu_qianfan, base, websearch
from fastapi.testclient import TestClient


@pytest.fixture
def settings_file(tmp_path, monkeypatch):
    path = tmp_path / "image_search_settings.json"
    monkeypatch.setattr(settings, "image_search_settings_file", path)
    return path


def test_update_and_mask(settings_file):
    search_settings.update("serpapi", {"serpapi_api_key": "secret-1234"})
    assert search_settings.provider() == "serpapi"
    assert search_settings.key("serpapi_api_key") == "secret-1234"
    assert search_settings.masked()["serpapi_api_key"].endswith("1234")
    assert "secret-1234" in settings_file.read_text(encoding="utf-8")

    search_settings.update("local_library", clear=["serpapi_api_key"])
    assert search_settings.key("serpapi_api_key") == ""
    assert search_settings.provider() == "local_library"


def test_invalid_and_yandex_provider_rejected(settings_file):
    with pytest.raises(ValueError):
        search_settings.update("unknown")
    with pytest.raises(ValueError):
        search_settings.update("yandex")


def test_runtime_provider_overrides_env(settings_file, monkeypatch):
    monkeypatch.setattr(settings, "tools_enabled", True)
    monkeypatch.setattr(settings, "tools_mode", "live")
    monkeypatch.setattr(settings, "elements_enabled", True)
    monkeypatch.setattr(settings, "element_search_enabled", True)
    search_settings.update("baidu_qianfan", {"qianfan_api_key": "bce-v3/ALTAK-test"})
    assert base.image_search_provider() == "baidu_qianfan"
    assert elements.element_search_mode() == "live"
    assert "百度千帆" in elements.search_mode_hint()


def test_api_roundtrip_masks_keys(settings_file):
    with TestClient(app) as client:
        put = client.put(
            "/api/settings/image-search",
            json={
                "provider": "serpapi",
                "keys": {"serpapi_api_key": "abc-secret-9876"},
            },
        )
        assert put.status_code == 200
        body = put.json()
        assert body["provider"] == "serpapi"
        assert body["masks"]["serpapi_api_key"].endswith("9876")
        assert "abc-secret-9876" not in json.dumps(body, ensure_ascii=False)

        got = client.get("/api/settings/image-search")
        assert got.status_code == 200
        assert got.json()["provider"] == "serpapi"

        page = client.get("/")
        assert page.status_code == 200
        assert "image-search-dialog" in page.text
        assert "图搜设置" in page.text


def test_api_rejects_yandex(settings_file):
    with TestClient(app) as client:
        response = client.put(
            "/api/settings/image-search", json={"provider": "yandex"}
        )
        assert response.status_code == 400


def test_qianfan_normalize():
    payload = {
        "code": "0",
        "data": {
            "rag_data": {
                "search_results": [
                    {
                        "fromurl": "https://official.example/ad",
                        "title": "官方广告",
                        "item_cate": "CATE_SAME",
                        "objurl": "https://img.example/a.jpg",
                    },
                    {
                        "fromurl": "https://news.example/a",
                        "title": "相似",
                        "item_cate": "CATE_SIMILAR",
                    },
                ]
            },
            "query_context": {"guesswords": [{"word": "品牌A"}]},
        },
    }
    data = baidu_qianfan.normalize(payload)
    assert data["provider"] == "qianfan_image_general"
    assert [match["match_type"] for match in data["matches"]] == ["full", "similar"]
    assert data["best_guess_labels"] == ["品牌A"]


def test_baidu_image_search_normalize():
    brief = json.dumps({"url": "https://stock.example/a", "title": "入库图"})
    payload = {"result": [{"score": 0.95, "brief": brief}]}
    data = baidu_image_search.normalize(payload)
    assert data["provider"] == "baidu_image_search"
    assert data["matches"][0]["url"] == "https://stock.example/a"
    assert data["matches"][0]["match_type"] == "full"


def test_live_search_dispatches_baidu(settings_file, monkeypatch):
    search_settings.update("baidu_qianfan", {"qianfan_api_key": "bce-v3/ALTAK-test"})
    monkeypatch.setattr(
        baidu_qianfan,
        "search",
        lambda _path: {"provider": "qianfan_image_general", "matches": []},
    )
    data = websearch.live_search("fixtures/media/composite_ad.jpg")
    assert data["provider"] == "qianfan_image_general"
