"""素材级人工复核：确认清单、定级规则与批次/CSV 闭环。"""

from __future__ import annotations

import io
import time

import pytest
from app.db import engine
from app.main import app
from app.models import AssetReview
from app.pipeline import asset_review
from fastapi.testclient import TestClient
from PIL import Image
from sqlmodel import Session, select


def _png_bytes(color: str = "navy") -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (64, 48), color).save(buffer, format="PNG")
    return buffer.getvalue()


def _wait_batch(client: TestClient, batch_id: int, timeout: float = 20.0) -> dict:
    deadline = time.time() + timeout
    data: dict = {}
    while time.time() < deadline:
        data = client.get(f"/api/batch/{batch_id}").json()
        progress = data["progress"]
        if progress["finished"] >= progress["total"]:
            return data
        time.sleep(0.1)
    return data


def test_build_items_covers_unchecked_evidence_and_gaps():
    summary = {
        "rights": [
            {
                "right": "portrait",
                "label": "肖像权",
                "state": "unchecked",
                "level": None,
                "detail": "",
            },
            {
                "right": "copyright",
                "label": "著作权",
                "state": "evidence",
                "level": "medium",
                "detail": "产品主体：与公开来源相似",
            },
        ],
        "unchecked": [
            "肖像权（人脸检测）未检查",
            "2 个 logo 未识别出品牌",
        ],
        "capability_gaps": ["字体"],
    }
    items = asset_review.build_items(summary)
    keys = [item["key"] for item in items]
    labels = "；".join(item["label"] for item in items)

    assert "right:portrait" in keys
    assert "right:copyright" in keys
    assert "gap:字体" in keys
    assert "2 个 logo 未识别出品牌" in labels
    # 权利级未检查已在 right:portrait 里覆盖，不再重复
    assert "肖像权（人脸检测）未检查" not in labels
    assert all(item["state"] == "open" for item in items)


def test_merge_items_keeps_confirmed_state_and_adds_new_items():
    summary = {
        "rights": [
            {"right": "portrait", "label": "肖像权", "state": "unchecked"}
        ],
        "unchecked": ["2 个 logo 未识别出品牌"],
        "capability_gaps": [],
    }
    stored = [{"key": "right:portrait", "label": "旧文案", "state": "ok"}]
    items = asset_review.merge_items(summary, stored)
    portrait = next(item for item in items if item["key"] == "right:portrait")
    assert portrait["state"] == "ok"
    assert portrait["label"] != "旧文案"  # 文案随当前结论更新
    assert asset_review.unresolved(items) == len(items) - 1


def test_validate_requires_reviewer_and_note_when_lowering():
    items = [
        {"key": "right:portrait", "label": "肖像权", "state": "open"},
        {"key": "right:copyright", "label": "著作权", "state": "ok"},
    ]
    with pytest.raises(ValueError, match="审核人"):
        asset_review.validate(
            decision="high", reviewer="", note="", items=items, summary_level="review"
        )
    with pytest.raises(ValueError, match="待确认"):
        asset_review.validate(
            decision="low", reviewer="张审核", note="", items=items, summary_level="review"
        )
    asset_review.validate(
        decision="low",
        reviewer="张审核",
        note="已核对授权书附件 3",
        items=items,
        summary_level="review",
    )
    with pytest.raises(ValueError, match="低于系统结论"):
        asset_review.validate(
            decision="medium",
            reviewer="张审核",
            note="",
            items=[{"key": "right:x", "label": "x", "state": "ok"}],
            summary_level="high",
        )


def test_review_api_and_batch_csv_closed_loop():
    with TestClient(app) as client:
        uploaded = client.post(
            "/api/upload/batch",
            files=[("files", ("review-sample.png", _png_bytes(), "image/png"))],
        )
        assert uploaded.status_code == 200
        batch_id = uploaded.json()["batch_id"]
        row = _wait_batch(client, batch_id)["items"][0]
        asset_id = row["asset_id"]
        assert row["ready_for_review"] is True
        assert row["finished_at"]

        review = client.get(f"/api/assets/{asset_id}/review")
        assert review.status_code == 200
        data = review.json()
        assert data["decision"] is None
        assert data["items"], "待确认素材应生成人工确认清单"

        # 仍有待确认项时选低风险，必须写备注
        rejected = client.put(
            f"/api/assets/{asset_id}/review",
            json={"decision": "low", "reviewer": "张审核", "note": ""},
        )
        assert rejected.status_code == 400
        assert "待确认" in rejected.json()["detail"]

        saved = client.put(
            f"/api/assets/{asset_id}/review",
            json={
                "decision": "high",
                "reviewer": "张审核",
                "note": "水印与图库同图，建议替换",
            },
        )
        assert saved.status_code == 200
        saved_data = saved.json()
        assert saved_data["decision"] == "high"
        assert saved_data["decision_short"] == "高风险"
        assert saved_data["reviewer"] == "张审核"
        assert saved_data["updated_at"]

        # 不传 note 时沿用旧备注；显式传空串才清空
        kept = client.put(
            f"/api/assets/{asset_id}/review",
            json={"decision": "high", "reviewer": "张审核"},
        )
        assert kept.json()["note"] == "水印与图库同图，建议替换"
        cleared = client.put(
            f"/api/assets/{asset_id}/review",
            json={"decision": "high", "reviewer": "张审核", "note": ""},
        )
        assert cleared.json()["note"] == ""
        # 备注清空后，仍有待确认项却选低风险应被拦住
        blocked = client.put(
            f"/api/assets/{asset_id}/review",
            json={"decision": "low", "reviewer": "张审核", "note": ""},
        )
        assert blocked.status_code == 400

        batch = client.get(f"/api/batch/{batch_id}").json()
        assert batch["review_totals"] == {"reviewed": 1, "todo": 0}
        item = batch["items"][0]
        assert item["review_decision"] == "high"
        assert item["review_reviewer"] == "张审核"
        assert item["ready_for_review"] is False

        batch_page = client.get(f"/batch/{batch_id}")
        assert batch_page.status_code == 200
        assert "待复核队列" in batch_page.text
        assert "待复核优先" in batch_page.text

        csv_text = client.get(f"/api/batch/{batch_id}/export.csv").text
        assert "人工定级" in csv_text
        assert "张审核" in csv_text
        assert "高风险" in csv_text

        page = client.get(f"/assets/{asset_id}/elements")
        assert page.status_code == 200
        assert "人工复核" in page.text
        assert "保存人工定级" in page.text
        chained = client.get(f"/assets/{asset_id}/elements?next=999")
        assert "保存后进入下一张" in chained.text

        element_csv = client.get(f"/api/assets/{asset_id}/export.csv").text
        assert "人工定级" in element_csv
        assert "张审核" in element_csv

        removed = client.delete(f"/api/assets/{asset_id}/review")
        assert removed.status_code == 200
        assert removed.json()["removed"] is True
        batch_after = client.get(f"/api/batch/{batch_id}").json()
        assert batch_after["review_totals"] == {"reviewed": 0, "todo": 1}
        with Session(engine) as session:
            assert session.exec(
                select(AssetReview).where(AssetReview.asset_id == asset_id)
            ).first() is None
