"""P0-4：上传页 / 元素页 / 复核页首屏必须有显著免责声明横幅。"""

from __future__ import annotations

from pathlib import Path

from app.api.review import make_token
from app.db import engine, init_db
from app.main import app
from app.models import Asset, Element, Finding
from fastapi.testclient import TestClient
from sqlmodel import Session

ROOT = Path(__file__).resolve().parents[1]
SAMPLE = ROOT / "fixtures" / "media" / "sample_image.png"
REQUIRED = "本工具为风险筛查辅助，不构成法律意见，最终侵权认定需法务确认"

init_db()


def _assert_first_screen(html: str) -> None:
    assert REQUIRED in html
    assert "disclaimer-banner" in html
    assert html.index("disclaimer-banner") < html.index("<main")


def test_upload_page_has_top_disclaimer():
    with TestClient(app) as client:
        response = client.get("/")
        assert response.status_code == 200
        _assert_first_screen(response.text)


def test_review_and_elements_pages_have_top_disclaimer():
    with Session(engine) as session:
        asset = Asset(
            sha256="d" * 64,
            media_type="image",
            path=str(SAMPLE),
            width=640,
            height=360,
        )
        session.add(asset)
        session.commit()
        session.refresh(asset)
        element = Element(
            asset_id=asset.id,
            kind="product",
            label="产品",
            bbox="0.10,0.10,0.90,0.90",
            crop_path=str(SAMPLE),
            frame_path=str(SAMPLE),
            source="auto:test",
        )
        finding = Finding(
            asset_id=asset.id,
            category="copyright_image",
            level="P2",
            suggestion="测试免责声明横幅",
            dedupe_key="test:disclaimer",
        )
        session.add(element)
        session.add(finding)
        session.commit()
        session.refresh(finding)
        asset_id = asset.id
        finding_id = finding.id

    with TestClient(app) as client:
        review = client.get(f"/review/{finding_id}?token={make_token(finding_id)}")
        assert review.status_code == 200
        _assert_first_screen(review.text)

        elements = client.get(f"/assets/{asset_id}/elements")
        assert elements.status_code == 200
        _assert_first_screen(elements.text)
