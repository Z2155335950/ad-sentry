"""演示回放接口：六个场景可离线打开，结果幂等且符合预置预期。"""

from __future__ import annotations

from app.config import settings
from app.main import app
from fastapi.testclient import TestClient


def _client(monkeypatch) -> TestClient:
    monkeypatch.setattr(settings, "demo_mode", True)
    monkeypatch.setattr(settings, "worker_in_app", False)
    return TestClient(app)


def test_demo_index_lists_scenarios(monkeypatch):
    with _client(monkeypatch) as client:
        response = client.get("/demo")
        assert response.status_code == 200
        titles = (
            "高风险视频全链路",
            "证据链与授权到期",
            "图库同图：Alamy 素材",
            "干净占位素材",
            "AI 球鞋素材",
            "历史素材批量巡检",
        )
        for title in titles:
            assert title in response.text
        assert "图库同图 → 高" in response.text
        assert "授权到期 → 高" in response.text


def test_replay_is_idempotent_and_keeps_evidence(monkeypatch):
    with _client(monkeypatch) as client:
        first = client.get("/demo/replay/risk_video?format=json").json()
        second = client.get("/demo/replay/risk_video?format=json").json()

        assert first["job"]["id"] == second["job"]["id"]
        assert [f["id"] for f in first["findings"]] == [f["id"] for f in second["findings"]]
        assert {f["level"] for f in first["findings"]} == {"P0", "P2"}
        assert "P0" in first["card"]["header"]["title"]["content"]
        assert first["review_urls"]
        assert first["findings"][0]["evidence"]
        review_url = next(iter(first["review_urls"].values()))
        assert client.get(review_url).status_code == 200


def test_license_expiry_raises_bgm_with_license_evidence(monkeypatch):
    with _client(monkeypatch) as client:
        data = client.get("/demo/replay/license_expiry?format=json").json()

        bgm = next(f for f in data["findings"] if f["category"] == "bgm")
        assert bgm["level"] == "P1"
        license_evidence = [ev for ev in bgm["evidence"] if ev["kind"] == "license"]
        assert license_evidence
        assert "过期" in (license_evidence[0].get("note") or "")
        assert data["ledger"]["items"][0]["status"] == "expired"


def test_stock_alamy_scenario_is_high(monkeypatch):
    with _client(monkeypatch) as client:
        data = client.get("/demo/replay/stock_alamy?format=json").json()
        finding = next(
            f for f in data["findings"] if f["category"] == "copyright_image"
        )
        assert finding["level"] == "P0"
        assert any("Alamy" in (ev.get("note") or "") for ev in finding["evidence"])
        assert data["card"] is not None
        assert "P0" in data["card"]["header"]["title"]["content"]


def test_recheck_pass_and_clean_ai_levels(monkeypatch):
    with _client(monkeypatch) as client:
        passed = client.get("/demo/replay/recheck_pass?format=json").json()
        clean = client.get("/demo/replay/clean_ai?format=json").json()

        assert passed["findings"] == []
        assert passed["card"] is None
        levels = {f["level"] for f in clean["findings"]}
        assert levels == {"P2", "P3"}


def test_batch_scan_totals(monkeypatch):
    with _client(monkeypatch) as client:
        batch = client.get("/demo/replay/batch_scan?format=json").json()["batch"]

        assert batch["assets"] == 5
        assert batch["totals"] == {"P0": 3, "P1": 1, "P2": 3, "P3": 1}
        assert batch["needs_action"] == 4


def test_csv_export_contains_required_columns_and_sources(monkeypatch):
    with _client(monkeypatch) as client:
        response = client.get("/demo/export.csv")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/csv")
        text = response.content.decode("utf-8-sig")
        header = text.splitlines()[0].split(",")
        assert header == ["文件名", "风险等级", "可疑元素", "来源链接", "置信度"]
        assert "/evidence/demo-stock-page.html" in text
        assert "shutterstock.com/image-photo/demo" not in text
        assert "P3" in text

        single = client.get("/demo/replay/clean_ai/export.csv")
        assert single.status_code == 200
        assert "干扰1.png" in single.content.decode("utf-8-sig")


def test_holdout_replay_page(monkeypatch):
    with _client(monkeypatch) as client:
        index = client.get("/demo")
        assert index.status_code == 200
        assert "打开 30 张回放" in index.text

        response = client.get("/demo/holdout")
        assert response.status_code == 200
        assert "一次看完 30 张素材的检测结果" in response.text
        assert "avatr_07_kv_person.jpg" in response.text
        assert "/demo/holdout/thumb/0" in response.text
        assert "公开品牌官网留出集" in response.text


def test_holdout_real_intake(monkeypatch):
    with _client(monkeypatch) as client:
        page = client.get("/demo/replay30")
        assert page.status_code == 200
        assert "开始批量检测" in page.text
        assert "/api/upload/batch" in page.text


def test_demo_disabled_returns_404(monkeypatch):
    monkeypatch.setattr(settings, "demo_mode", False)
    monkeypatch.setattr(settings, "worker_in_app", False)
    with TestClient(app) as client:
        assert client.get("/demo").status_code == 404
        assert client.get("/demo/replay/risk_video").status_code == 404
