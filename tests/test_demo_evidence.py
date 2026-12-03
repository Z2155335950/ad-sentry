"""演示证据链：fixture 里的 ref_url 必须指向本地快照或真实来源，不允许示例死链。"""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import urlsplit

from app.config import settings
from app.main import app
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "fixtures"
# 这些是真实可访问的官方页面，允许出现在 fixture 里；其余外部域名一律改用本地快照
ALLOWED_EXTERNAL_HOSTS = {
    "ads.tiktok.com",
    "tmsearch.uspto.gov",
    "tsdr.uspto.gov",
}


def _load(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _walk_urls(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if key in {"ref_url", "url"} and isinstance(item, str):
                yield item
            else:
                yield from _walk_urls(item)
    elif isinstance(value, list):
        for item in value:
            yield from _walk_urls(item)


def _fixture_files():
    yield FIXTURES / "demo" / "scenarios.json"
    yield FIXTURES / "fake_findings.json"
    yield FIXTURES / "cache" / "image_search.json"
    yield from sorted((FIXTURES / "cache" / "image_search").glob("*.json"))


def test_fixture_urls_are_local_snapshots_or_real_sources():
    seen = 0
    for path in _fixture_files():
        for url in _walk_urls(_load(path)):
            seen += 1
            if url.startswith("/evidence/"):
                target = FIXTURES / url.lstrip("/")
                assert target.is_file(), f"{path.name}: 本地证据快照不存在 {url}"
                assert "演示数据" in target.read_text(encoding="utf-8"), (
                    f"{url} 缺少演示标识"
                )
                continue
            parsed = urlsplit(url)
            assert parsed.scheme == "https", (
                f"{path.name}: 证据链接必须是 https 或本地快照: {url}"
            )
            assert parsed.hostname in ALLOWED_EXTERNAL_HOSTS, (
                f"{path.name}: 未登记的外部证据来源 {url}；"
                "演示数据请改用 /evidence/ 本地快照"
            )
    assert seen > 0


def test_evidence_snapshots_are_served_and_marked_demo():
    with TestClient(app) as client:
        for name in (
            "demo-stock-page.html",
            "demo-blog-page.html",
            "demo-gallery-page.html",
            "demo-alamy-stock-page.html",
        ):
            response = client.get(f"/evidence/{name}")
            assert response.status_code == 200, name
            assert "演示数据" in response.text, name
            assert "不是真实来源页" in response.text, name


def test_demo_review_links_to_local_snapshot(monkeypatch):
    monkeypatch.setattr(settings, "demo_mode", True)
    monkeypatch.setattr(settings, "worker_in_app", False)
    with TestClient(app) as client:
        data = client.get("/demo/replay/risk_video?format=json").json()
        finding = next(f for f in data["findings"] if f["category"] == "copyright_image")
        review_url = data["review_urls"][str(finding["id"])]
        page = client.get(review_url)
        assert page.status_code == 200
        assert "/evidence/demo-stock-page.html" in page.text
        assert "查看演示快照" in page.text
        assert "shutterstock.com/image-photo/demo" not in page.text

        demo_page = client.get("/demo/replay/risk_video")
        assert "/evidence/demo-stock-page.html" in demo_page.text
        assert "演示快照" in demo_page.text
