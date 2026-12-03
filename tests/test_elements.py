"""元素拆分与逐元素反查：裁剪、信号映射、人工框选 CRUD 与本地图库命中。"""

from __future__ import annotations

import base64
import threading
import time
from io import BytesIO
from pathlib import Path

import numpy as np
import pytest
from app.config import settings
from app.db import engine, init_db
from app.main import app
from app.models import Asset, Element, ElementMatch, Job
from app.pipeline import elements, logo_clip, official_check
from app.tools import base, noise_domains, official_site, qwen_vl, serpapi
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw
from sqlmodel import Session, select

ROOT = Path(__file__).resolve().parents[1]
SAMPLE_IMAGE = ROOT / "fixtures" / "media" / "sample_image.png"
COMPOSITE_IMAGE = ROOT / "fixtures" / "media" / "composite_ad.jpg"


def _composite(tmp_path: Path) -> Path:
    image = Image.new("RGB", (640, 480), (238, 236, 230))
    draw = ImageDraw.Draw(image)
    draw.rectangle((180, 120, 460, 360), fill=(180, 40, 40))
    draw.ellipse((500, 340, 580, 420), fill=(20, 80, 200))
    draw.text((410, 420), "DEMO STOCK WATERMARK", fill=(40, 40, 40))
    path = tmp_path / "composite.png"
    image.save(path)
    return path


def test_split_frame_returns_required_element_kinds(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "element_emit_decoration", True)
    path = _composite(tmp_path)
    candidates = elements.split_frame(
        path,
        ocr_lines=[
            {
                "text": "© DEMO STOCK",
                "confidence": 0.91,
                "bbox": [0.62, 0.86, 0.95, 0.95],
            }
        ],
        frame_meta={"index": 0, "timestamp": 0.0},
    )
    kinds = {candidate.kind for candidate in candidates}
    # 纯色矩形/椭圆是装饰图形，不应被当成产品照片。
    assert {"background", "watermark", "decoration"} <= kinds
    watermark = next(c for c in candidates if c.kind == "watermark")
    assert watermark.bbox == (0.62, 0.86, 0.95, 0.95)
    assert all(elements.parse_bbox(c.bbox) is not None for c in candidates)


def test_split_frame_uses_logo_signal_bbox(tmp_path):
    path = _composite(tmp_path)
    signals = [
        {
            "category": "logo",
            "confidence": 0.93,
            "dedupe_key": "logo:Nike",
            "evidence": [
                {"kind": "bbox", "bbox": "0.71,0.12,0.88,0.30"},
                {"kind": "timestamp", "t_start": 0.0},
            ],
        }
    ]
    candidates = elements.split_frame(
        path, signals=signals, frame_meta={"index": 0, "timestamp": 0.0}
    )
    logo = next(c for c in candidates if c.kind == "logo")
    assert logo.label == "Nike"
    assert logo.bbox == (0.71, 0.12, 0.88, 0.3)


def test_ocr_brand_becomes_logo_element(tmp_path):
    path = _composite(tmp_path)
    candidates = elements.split_frame(
        path,
        ocr_lines=[
            {"text": "NIKE", "confidence": 0.95, "bbox": [0.1, 0.1, 0.3, 0.2]},
            {"text": "DEMO STOCK", "confidence": 0.9, "bbox": [0.6, 0.8, 0.9, 0.9]},
        ],
        frame_meta={"index": 0, "timestamp": 0.0},
    )
    logo = next(c for c in candidates if c.kind == "logo")
    assert logo.label == "Nike"
    assert logo.source == "auto:ocr"
    assert any(c.kind == "watermark" for c in candidates)


def test_manual_element_crud_and_page(monkeypatch):
    monkeypatch.setattr(settings, "worker_in_app", False)
    with TestClient(app) as client:
        response = client.post(
            "/api/upload",
            files={"file": ("sample.png", SAMPLE_IMAGE.read_bytes(), "image/png")},
        )
        assert response.status_code == 200
        asset_id = response.json()["asset_id"]

        listing = client.get(f"/api/assets/{asset_id}/elements")
        assert listing.status_code == 200
        data = listing.json()
        assert data["count"] >= 2
        assert "risk_summary" in data
        assert all("risk" in item for item in data["elements"])
        assert {"product", "background"} <= {
            item["kind"] for item in data["elements"]
        }

        created = client.post(
            f"/api/assets/{asset_id}/elements",
            json={
                "kind": "person",
                "bbox": "0.10,0.10,0.50,0.50",
                "frame_index": 0,
                "label": "人工框选",
            },
        )
        assert created.status_code == 200
        element = created.json()
        assert element["kind"] == "person"
        assert element["source"] == "manual"
        assert element["bbox"] == "0.1000,0.1000,0.5000,0.5000"
        assert element["risk"]["level"] in {None, "high", "medium", "review", "low"}

        crop = client.get(element["crop_url"])
        assert crop.status_code == 200
        assert crop.headers["content-type"].startswith("image/")

        patched = client.patch(
            f"/api/elements/{element['id']}",
            json={"kind": "logo", "bbox": "0.20,0.20,0.60,0.60", "label": "修正后"},
        )
        assert patched.status_code == 200
        assert patched.json()["kind"] == "logo"
        assert patched.json()["bbox"] == "0.2000,0.2000,0.6000,0.6000"

        searched = client.post(f"/api/elements/{element['id']}/search")
        assert searched.status_code == 200
        assert searched.json()["search_status"] in {
            "ok",
            "empty",
            "unavailable",
            "off",
            "error",
        }

        page = client.get(f"/assets/{asset_id}/elements")
        assert page.status_code == 200
        assert "元素拆分" in page.text
        assert "产品主体" in page.text
        assert "汇总结论" in page.text
        assert "筛选元素" in page.text
        assert "展开全部" in page.text

        removed = client.delete(f"/api/elements/{element['id']}")
        assert removed.status_code == 200
        with Session(engine) as session:
            assert session.get(Element, element["id"]) is None


def test_brush_mask_creates_element_with_transparent_cutout(monkeypatch):
    monkeypatch.setattr(settings, "worker_in_app", False)
    with TestClient(app) as client:
        uploaded = client.post(
            "/api/upload",
            files={"file": ("brush.png", SAMPLE_IMAGE.read_bytes(), "image/png")},
        )
        assert uploaded.status_code == 200
        asset_id = uploaded.json()["asset_id"]

        mask = Image.new("RGBA", (640, 360), (0, 0, 0, 0))
        draw = ImageDraw.Draw(mask)
        draw.ellipse((120, 100, 340, 300), fill=(29, 78, 216, 115))
        buffer = BytesIO()
        mask.save(buffer, format="PNG")
        mask_data = "data:image/png;base64," + base64.b64encode(
            buffer.getvalue()
        ).decode()

        created = client.post(
            f"/api/assets/{asset_id}/elements/brush",
            json={"kind": "person", "mask": mask_data},
        )
        assert created.status_code == 200
        payload = created.json()
        assert payload["kind"] == "person"
        assert payload["source"] == "manual:brush"
        assert payload["outline"]["method"] == "brush"
        assert payload["cutout_url"]
        parts = [float(value) for value in payload["bbox"].split(",")]
        assert 0.1 < parts[0] < 0.25
        assert 0.2 < parts[1] < 0.35
        assert 0.45 < parts[2] < 0.60
        assert 0.75 < parts[3] < 0.90

        cutout = client.get(payload["cutout_url"])
        assert cutout.status_code == 200
        with Image.open(BytesIO(cutout.content)) as image:
            assert image.mode == "RGBA"
            assert image.getchannel("A").getextrema()[0] < 255

        refine_mask = Image.new("RGBA", (640, 360), (0, 0, 0, 0))
        ImageDraw.Draw(refine_mask).rectangle(
            (80, 60, 400, 330), fill=(29, 78, 216, 115)
        )
        refine_buffer = BytesIO()
        refine_mask.save(refine_buffer, format="PNG")
        refine_data = "data:image/png;base64," + base64.b64encode(
            refine_buffer.getvalue()
        ).decode()
        refined = client.post(
            f"/api/elements/{payload['id']}/brush",
            json={"mask": refine_data},
        )
        assert refined.status_code == 200
        refined_payload = refined.json()
        assert refined_payload["id"] == payload["id"]
        assert refined_payload["source"] == "manual:brush"
        assert refined_payload["bbox"] != payload["bbox"]
        assert refined_payload["outline"]["method"] == "brush"
        assert refined_payload["kind"] == "person"

        empty = Image.new("RGBA", (100, 100), (0, 0, 0, 0))
        empty_buffer = BytesIO()
        empty.save(empty_buffer, format="PNG")
        empty_data = "data:image/png;base64," + base64.b64encode(
            empty_buffer.getvalue()
        ).decode()
        rejected = client.post(
            f"/api/assets/{asset_id}/elements/brush",
            json={"kind": "person", "mask": empty_data},
        )
        assert rejected.status_code == 400
        assert "画笔" in rejected.json()["detail"]


def test_brush_small_region_falls_back_to_rect_outline(monkeypatch):
    """人脸/logo 等小元素低于通用轮廓面积阈值时，画笔仍应保存为矩形轮廓。"""
    monkeypatch.setattr(settings, "worker_in_app", False)
    with TestClient(app) as client:
        uploaded = client.post(
            "/api/upload",
            files={"file": ("brush_small.png", SAMPLE_IMAGE.read_bytes(), "image/png")},
        )
        assert uploaded.status_code == 200
        asset_id = uploaded.json()["asset_id"]

        mask = Image.new("RGBA", (640, 360), (0, 0, 0, 0))
        ImageDraw.Draw(mask).rectangle((300, 40, 323, 63), fill=(29, 78, 216, 115))
        buffer = BytesIO()
        mask.save(buffer, format="PNG")
        mask_data = "data:image/png;base64," + base64.b64encode(
            buffer.getvalue()
        ).decode()

        created = client.post(
            f"/api/assets/{asset_id}/elements/brush",
            json={"kind": "logo", "mask": mask_data},
        )
        assert created.status_code == 200
        payload = created.json()
        assert payload["outline"]["method"] == "brush"
        assert len(payload["outline"]["points"]) == 4
        parts = [float(value) for value in payload["bbox"].split(",")]
        assert 0.46 < parts[0] < 0.48
        assert 0.10 < parts[1] < 0.12
        assert 0.50 < parts[2] < 0.52
        assert 0.17 < parts[3] < 0.19

        cutout = client.get(payload["cutout_url"])
        assert cutout.status_code == 200
        with Image.open(BytesIO(cutout.content)) as image:
            assert image.getchannel("A").getextrema()[0] < 255


def test_split_frame_separates_multiple_objects(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "element_emit_decoration", True)
    image = Image.new("RGB", (800, 600), (240, 240, 235))
    draw = ImageDraw.Draw(image)
    draw.rectangle((80, 80, 260, 260), fill=(200, 40, 40))
    draw.ellipse((520, 320, 720, 520), fill=(30, 80, 200))
    path = tmp_path / "multi.png"
    image.save(path)

    candidates = elements.split_frame(
        path, frame_meta={"index": 0, "timestamp": 0.0}
    )
    kinds = [candidate.kind for candidate in candidates]
    assert "background" in kinds
    assert "product" not in kinds
    decorations = [c for c in candidates if c.kind == "decoration"]
    assert len(decorations) >= 2
    assert min(c.bbox[0] for c in decorations) < 0.5
    assert max(c.bbox[0] for c in decorations) > 0.5


def test_split_frame_default_precision_suppresses_decoration(tmp_path):
    image = Image.new("RGB", (800, 600), (240, 240, 235))
    draw = ImageDraw.Draw(image)
    draw.rectangle((80, 80, 260, 260), fill=(200, 40, 40))
    draw.ellipse((520, 320, 720, 520), fill=(30, 80, 200))
    path = tmp_path / "multi_no_decoration.png"
    image.save(path)

    candidates = elements.split_frame(
        path, frame_meta={"index": 0, "timestamp": 0.0}
    )
    assert not any(candidate.kind == "decoration" for candidate in candidates)


def test_precision_filter_drops_tiny_text_but_keeps_large_text(monkeypatch):
    monkeypatch.setattr(settings, "element_text_min_area", 0.004)
    monkeypatch.setattr(settings, "element_emit_decoration", False)
    candidates = [
        elements.ElementCandidate(
            kind="text", bbox=(0.10, 0.10, 0.14, 0.14), label="碎片", source="auto:ocr",
            confidence=0.5,
        ),
        elements.ElementCandidate(
            kind="text", bbox=(0.10, 0.20, 0.40, 0.26), label="完整文案", source="auto:ocr",
            confidence=0.5,
        ),
        elements.ElementCandidate(
            kind="decoration", bbox=(0.50, 0.50, 0.70, 0.70), label="装饰",
            source="auto:decoration", confidence=0.5,
        ),
        elements.ElementCandidate(
            kind="product", bbox=(0.10, 0.50, 0.60, 0.90), label="产品",
            source="auto:cutout", confidence=0.5,
        ),
    ]
    kept = elements._precision_filter(candidates)
    assert [candidate.kind for candidate in kept] == ["text", "product"]
    assert kept[0].label == "完整文案"


def test_merge_and_split_elements(monkeypatch):
    monkeypatch.setattr(settings, "worker_in_app", False)
    with TestClient(app) as client:
        response = client.post(
            "/api/upload",
            files={"file": ("sample.png", SAMPLE_IMAGE.read_bytes(), "image/png")},
        )
        assert response.status_code == 200
        asset_id = response.json()["asset_id"]

        first = client.post(
            f"/api/assets/{asset_id}/elements",
            json={"kind": "decoration", "bbox": "0.10,0.10,0.30,0.30"},
        ).json()
        second = client.post(
            f"/api/assets/{asset_id}/elements",
            json={"kind": "decoration", "bbox": "0.40,0.40,0.60,0.60"},
        ).json()

        merged = client.post(
            f"/api/assets/{asset_id}/elements/merge",
            json={
                "element_ids": [first["id"], second["id"]],
                "kind": "product",
                "label": "合并测试",
            },
        )
        assert merged.status_code == 200
        merged_payload = merged.json()
        assert merged_payload["kind"] == "product"
        assert merged_payload["label"] == "合并测试"
        assert merged_payload["source"] == "manual:merge"
        assert merged_payload["bbox"] == "0.1000,0.1000,0.6000,0.6000"

        listing = client.get(f"/api/assets/{asset_id}/elements").json()
        ids = {item["id"] for item in listing["elements"]}
        assert first["id"] not in ids
        assert second["id"] not in ids

        split = client.post(
            f"/api/elements/{merged_payload['id']}/split",
            json={"bbox": "0.15,0.15,0.35,0.35"},
        )
        assert split.status_code == 200
        split_payload = split.json()
        assert split_payload["kind"] == "product"
        assert split_payload["source"] == "manual:split"
        assert "拆分" in split_payload["label"]


def test_local_library_hits_product_element(monkeypatch):
    monkeypatch.setattr(settings, "tools_enabled", True)
    monkeypatch.setattr(settings, "tools_mode", "auto")
    monkeypatch.setattr(settings, "image_search_provider", "local_library")
    with Session(engine) as session:
        asset = Asset(
            sha256="e" * 64,
            media_type="image",
            path=str(COMPOSITE_IMAGE),
            width=960,
            height=640,
        )
        session.add(asset)
        session.flush()
        job = Job(asset_id=asset.id, status="done")
        session.add(job)
        session.commit()
        session.refresh(asset)
        session.refresh(job)

        items = elements.ensure_for_asset(session, asset, job_id=job.id)
        product = next(item for item in items if item.kind == "product")
        assert product.search_status == "ok"
        payload = elements.element_payload(session, product)
        assert payload["matches"]
        match = payload["matches"][0]
        assert match["domain_kind"] == "stock"
        assert match["similarity"] is not None and match["similarity"] > 0.8
        assert match["url"]


def test_product_element_has_auto_outline_and_cutout(monkeypatch):
    monkeypatch.setattr(settings, "tools_enabled", False)
    with Session(engine) as session:
        asset = Asset(
            sha256="d" * 64,
            media_type="image",
            path=str(COMPOSITE_IMAGE),
            width=960,
            height=640,
        )
        session.add(asset)
        session.commit()
        session.refresh(asset)

        items = elements.ensure_for_asset(session, asset, search=False)
        product = next(item for item in items if item.kind == "product")
        payload = elements.element_payload(session, product)
        assert payload["outline"] is not None
        assert len(payload["outline"]["points"]) >= 3
        assert payload["outline"]["method"] == "grabcut"
        assert payload["cutout_url"]

        manual = elements.add_manual(
            session,
            asset,
            kind="product",
            bbox="0.3375,0.09375,0.6625,0.90625",
            label="手工贴边",
        )
        manual_payload = elements.element_payload(session, manual)
        assert manual_payload["outline"] is not None
        assert len(manual_payload["outline"]["points"]) >= 3

        updated = elements.update_element(
            session,
            manual,
            bbox="0.34,0.10,0.66,0.90",
            label="缩小后",
        )
        updated_payload = elements.element_payload(session, updated)
        assert updated_payload["bbox"] == "0.3400,0.1000,0.6600,0.9000"
        assert updated_payload["outline"] is not None
        assert len(updated_payload["outline"]["points"]) >= 3
        assert updated_payload["outline"]["cutout_url"]

    with TestClient(app) as client:
        response = client.get(payload["cutout_url"])
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("image/")
        image = Image.open(BytesIO(response.content))
        assert "A" in image.getbands()
        low, high = image.getchannel("A").getextrema()
        assert low == 0 and high == 255


def test_brand_wordmark_becomes_lockup_logo(tmp_path):
    image = Image.new("RGB", (800, 600), (240, 240, 236))
    path = tmp_path / "brand_ad.png"
    image.save(path)

    candidates = elements.split_frame(
        path,
        ocr_lines=[
            {"text": "京东", "confidence": 0.95, "bbox": [0.30, 0.30, 0.40, 0.34]},
            {"text": "11.11", "confidence": 0.90, "bbox": [0.15, 0.28, 0.29, 0.36]},
            {
                "text": "上京东搜「搭把手」",
                "confidence": 0.90,
                "bbox": [0.10, 0.80, 0.90, 0.84],
            },
        ],
        frame_meta={"index": 0, "timestamp": 0.0},
    )
    logos = [c for c in candidates if c.kind == "logo"]
    assert logos and logos[0].label == "京东"
    lockup = logos[0].bbox
    # 吸收左侧 11.11 并向上扩，接近人工标注的品牌锁定区
    assert lockup[0] <= 0.151
    assert lockup[1] < 0.28
    assert lockup[3] > 0.36
    # 广告语中间提到品牌不升级为 logo，仍是文字元素
    texts = [c for c in candidates if c.kind == "text"]
    assert any("上京东搜" in c.label for c in texts)


def test_element_tables_cascade_when_asset_cleanup(tmp_path):
    from app.workers.cleanup import cleanup_expired

    with Session(engine) as session:
        asset = Asset(
            sha256="f" * 64,
            media_type="image",
            path=str(SAMPLE_IMAGE),
            expires_at=None,
        )
        session.add(asset)
        session.flush()
        element = Element(
            asset_id=asset.id,
            kind="product",
            bbox="0.1,0.1,0.9,0.9",
            crop_path=str(SAMPLE_IMAGE),
        )
        session.add(element)
        session.commit()
        session.refresh(asset)
        session.refresh(element)
        from datetime import timedelta

        from app.models import ElementMatch, ElementOutline, utcnow

        session.add(
            ElementMatch(
                element_id=element.id,
                provider="test",
                url="https://example.com/a",
                domain_kind="stock",
            )
        )
        session.add(
            ElementOutline(
                element_id=element.id,
                points=[[0.1, 0.1], [0.9, 0.1], [0.9, 0.9]],
                cutout_path=str(SAMPLE_IMAGE),
                method="grabcut",
            )
        )
        asset.expires_at = utcnow() - timedelta(hours=1)
        session.add(asset)
        session.commit()

        result = cleanup_expired(session=session, data_dir=tmp_path)
        assert result["assets"] >= 1
        assert session.exec(select(Element).where(Element.id == element.id)).all() == []
        assert (
            session.exec(select(ElementMatch).where(ElementMatch.element_id == element.id)).all()
            == []
        )
        assert (
            session.exec(
                select(ElementOutline).where(ElementOutline.element_id == element.id)
            ).all()
            == []
        )


def test_person_body_component_is_not_decoration(tmp_path, monkeypatch):
    import numpy as np

    monkeypatch.setattr(settings, "element_emit_decoration", True)
    image = Image.new("RGB", (400, 400), (240, 240, 240))
    draw = ImageDraw.Draw(image)
    draw.rectangle((100, 80, 300, 380), fill=(180, 60, 40))
    path = tmp_path / "person_body.png"
    image.save(path)

    mask = np.zeros((400, 400), np.uint8)
    mask[80:380, 100:300] = 255
    monkeypatch.setattr(
        elements.celebrity, "detect_faces", lambda _path: ["0.55,0.25,0.68,0.40"]
    )
    monkeypatch.setattr(elements, "_grabcut_mask", lambda _image, _seeds: mask)

    candidates = elements.split_frame(
        path, ocr_lines=[], signals=[], frame_meta={"index": 0, "timestamp": 0.0}
    )
    persons = [candidate for candidate in candidates if candidate.kind == "person"]
    body = (0.25, 0.2, 0.75, 0.95)
    assert any(elements._iou(candidate.bbox, body) > 0.8 for candidate in persons)
    assert not any(
        candidate.kind == "decoration" and elements._iou(candidate.bbox, body) > 0.5
        for candidate in candidates
    )


def test_adjacent_text_lines_merge_but_different_blocks_do_not():
    def line(bbox, label):
        return elements.ElementCandidate(
            kind="text", bbox=bbox, label=label, confidence=0.9, source="auto:ocr"
        )

    merged = elements._merge_text_blocks(
        [
            line((0.20, 0.20, 0.60, 0.23), "A"),
            line((0.20, 0.234, 0.60, 0.264), "B"),
        ]
    )
    assert len(merged) == 1
    assert abs(merged[0].bbox[1] - 0.20) < 1e-6
    assert abs(merged[0].bbox[3] - 0.264) < 1e-6

    separate = elements._merge_text_blocks(
        [
            line((0.312, 0.069, 0.597, 0.128), "FULL BLEED"),
            line((0.405, 0.192, 0.598, 0.286), "AURA"),
        ]
    )
    assert len(separate) == 2


def test_vertical_text_columns_merge_into_one_block():
    def column(bbox, label):
        return elements.ElementCandidate(
            kind="text", bbox=bbox, label=label, confidence=0.9, source="auto:ocr"
        )

    merged = elements._merge_text_blocks(
        [
            column((0.55, 0.11, 0.62, 0.40), "第一列"),
            column((0.47, 0.11, 0.54, 0.43), "第二列"),
            column((0.39, 0.10, 0.49, 0.43), "第三列"),
        ]
    )
    assert len(merged) == 1
    assert merged[0].bbox == pytest.approx((0.39, 0.10, 0.62, 0.43))


def test_watermark_handle_and_domain_are_reclassified():
    candidates = elements._text_candidates(
        [
            {
                "text": "@snowdescent",
                "bbox": [0.75, 0.97, 0.99, 0.99],
                "confidence": 0.9,
            },
            {
                "text": "shop.example.com",
                "bbox": [0.05, 0.95, 0.30, 0.99],
                "confidence": 0.9,
            },
            {
                "text": "限时折扣",
                "bbox": [0.10, 0.20, 0.40, 0.30],
                "confidence": 0.9,
            },
        ]
    )
    kinds = [candidate.kind for candidate in candidates]
    assert kinds.count("watermark") == 2
    assert kinds.count("text") == 1

    assert elements.is_watermark_text("@brand")
    assert elements.is_watermark_text("www.brand.com")
    assert not elements.is_watermark_text("限时折扣")


def test_suppress_false_products_and_persons():
    import numpy as np

    def candidate(kind, bbox, source):
        return elements.ElementCandidate(
            kind=kind, bbox=bbox, label=kind, confidence=0.6, source=source
        )

    image = Image.new("RGB", (100, 100), (250, 250, 250))
    mask = np.full((100, 100), 255, dtype=np.uint8)
    body = candidate("person", (0.10, 0.10, 0.60, 0.90), "auto:body-component")
    hog = candidate("person", (0.20, 0.20, 0.35, 0.50), "auto:hog")
    product_in_person = candidate(
        "product", (0.20, 0.30, 0.30, 0.40), "auto:vlm"
    )
    product_covering_person = candidate(
        "product", (0.0, 0.0, 0.90, 0.90), "auto:cutout"
    )
    logo = candidate("logo", (0.50, 0.50, 0.61, 0.61), "auto:ocr")
    product_on_logo = candidate(
        "product", (0.50, 0.50, 0.60, 0.60), "auto:cutout"
    )
    normal_product = candidate(
        "product", (0.65, 0.20, 0.80, 0.50), "auto:cutout"
    )

    kept = elements._suppress_false_elements(
        image,
        mask,
        [
            body,
            hog,
            product_in_person,
            product_covering_person,
            logo,
            product_on_logo,
            normal_product,
        ],
    )
    identities = {id(item) for item in kept}
    assert id(body) in identities
    assert id(hog) not in identities
    assert id(product_in_person) not in identities
    assert id(product_covering_person) not in identities
    assert id(logo) in identities
    assert id(product_on_logo) not in identities
    assert id(normal_product) in identities


def test_product_admission_rejects_sparse_auto_cutout_only():
    mask = np.zeros((100, 100), dtype=np.uint8)
    mask[10:40, 10:40] = 255
    image = Image.new("RGB", (100, 100), "white")
    sparse = elements.ElementCandidate(
        kind="product", bbox=(0.10, 0.10, 0.60, 0.60), label="背景拼块",
        confidence=0.6, source="auto:cutout",
    )
    manual = elements.ElementCandidate(
        kind="product", bbox=sparse.bbox, label="人工产品",
        confidence=0.6, source="manual",
    )
    kept = elements._suppress_false_elements(image, mask, [sparse, manual])
    assert sparse not in kept
    assert manual in kept


def test_product_admission_requires_dense_large_auto_cutout():
    image = Image.new("RGB", (100, 100), "white")
    mask = np.zeros((100, 100), dtype=np.uint8)
    mask[5:65, 5:70] = 255
    sparse_large = elements.ElementCandidate(
        kind="product", bbox=(0.0, 0.0, 0.9, 0.8), label="近整图背景",
        confidence=0.6, source="auto:cutout",
    )
    dense_mask = np.zeros((100, 100), dtype=np.uint8)
    dense_mask[5:75, 5:85] = 255
    assert sparse_large not in elements._suppress_false_elements(image, mask, [sparse_large])
    assert sparse_large in elements._suppress_false_elements(image, dense_mask, [sparse_large])
    manual = elements.ElementCandidate(
        kind="product", bbox=sparse_large.bbox, label="人工产品",
        confidence=0.6, source="manual",
    )
    assert manual in elements._suppress_false_elements(image, mask, [manual])


def test_product_admission_rejects_tiny_auto_cutout_not_manual():
    image = Image.new("RGB", (100, 100), "white")
    mask = np.full((100, 100), 255, dtype=np.uint8)
    small = elements.ElementCandidate(
        kind="product", bbox=(0.10, 0.10, 0.25, 0.25), label="碎片",
        confidence=0.6, source="auto:cutout",
    )
    manual = elements.ElementCandidate(
        kind="product", bbox=small.bbox, label="人工产品",
        confidence=0.6, source="manual",
    )
    assert elements._suppress_false_elements(image, mask, [small, manual]) == [manual]


def test_product_admission_rejects_text_dominated_auto_cutout_only():
    image = Image.new("RGB", (100, 100), "white")
    mask = np.full((100, 100), 255, dtype=np.uint8)
    large = elements.ElementCandidate(
        kind="product", bbox=(0.1, 0.1, 0.8, 0.8), label="文案底图",
        confidence=0.6, source="auto:cutout",
    )
    text = elements.ElementCandidate(
        kind="text", bbox=(0.2, 0.2, 0.7, 0.7), label="文案",
        confidence=0.6, source="auto:ocr",
    )
    manual = elements.ElementCandidate(
        kind="product", bbox=large.bbox, label="人工产品",
        confidence=0.6, source="manual",
    )
    assert elements._suppress_false_elements(image, mask, [large, text, manual]) == [text, manual]


def test_suppress_vlm_person_on_background():
    import numpy as np

    def candidate(kind, bbox, source):
        return elements.ElementCandidate(
            kind=kind, bbox=bbox, label=kind, confidence=0.6, source=source
        )

    image = Image.new("RGB", (100, 100), (250, 250, 250))
    mask = np.zeros((100, 100), dtype=np.uint8)
    mask[:40, :40] = 255
    background_person = candidate(
        "person", (0.70, 0.60, 0.90, 0.80), "auto:vlm"
    )
    kept = elements._suppress_false_elements(image, mask, [background_person])
    assert kept == []


def test_hog_person_candidates_filter_by_weight_and_foreground(monkeypatch):
    import cv2
    import numpy as np

    class _FakeHOG:
        def setSVMDetector(self, _detector):
            return None

        def detectMultiScale(self, image, **_kwargs):
            height, width = image.shape[:2]
            return (
                np.array(
                    [
                        [
                            int(width * 0.40),
                            int(height * 0.12),
                            int(width * 0.20),
                            int(height * 0.60),
                        ],
                        [0, 0, int(width * 0.05), int(height * 0.05)],
                    ]
                ),
                np.array([0.9, 0.2]),
            )

    monkeypatch.setattr(cv2, "HOGDescriptor", lambda: _FakeHOG())
    monkeypatch.setattr(cv2, "HOGDescriptor_getDefaultPeopleDetector", lambda: None)
    monkeypatch.setattr(settings, "element_person_hog", True)
    image = Image.new("RGB", (400, 300), (240, 240, 240))
    mask = np.full((300, 400), 255, np.uint8)

    found = elements._hog_person_candidates(image, mask, [])
    assert len(found) == 1
    person = found[0]
    assert person.kind == "person"
    assert person.source == "auto:hog"
    assert person.bbox[3] > person.bbox[1]
    # 与已有人物框重叠 → 跳过
    assert elements._hog_person_candidates(image, mask, [person.bbox]) == []
    # 前景覆盖不足 → 跳过
    assert elements._hog_person_candidates(image, np.zeros_like(mask), []) == []
    # 关闭开关 → 跳过
    monkeypatch.setattr(settings, "element_person_hog", False)
    assert elements._hog_person_candidates(image, mask, []) == []


def test_clip_kind_candidates_relabel_auto_components(monkeypatch):
    image = Image.new("RGB", (200, 200), (240, 240, 240))
    monkeypatch.setattr(settings, "element_clip_kind_mode", "candidates")
    monkeypatch.setattr(settings, "element_clip_kind_threshold", 0.5)
    monkeypatch.setattr(logo_clip, "kind_mode", lambda: "candidates")
    monkeypatch.setattr(logo_clip, "available", lambda: True)
    monkeypatch.setattr(
        logo_clip, "classify_kinds", lambda _image, _boxes: [("decoration", 0.72)]
    )
    candidates = [
        elements.ElementCandidate(
            kind="product",
            bbox=(0.1, 0.1, 0.4, 0.5),
            label="产品主体",
            confidence=0.6,
            source="auto:cutout",
        ),
        elements.ElementCandidate(
            kind="product",
            bbox=(0.5, 0.5, 0.8, 0.9),
            label="人工产品",
            confidence=0.6,
            source="manual",
        ),
    ]
    result = elements._clip_kind_candidates(image, candidates)
    assert result[0].kind == "decoration"
    assert result[0].source == "auto:cutout:clip"
    assert result[0].confidence == pytest.approx(0.72)
    assert result[1].kind == "product" and result[1].source == "manual"

    monkeypatch.setattr(
        logo_clip, "classify_kinds", lambda _image, _boxes: [("decoration", 0.3)]
    )
    fresh = elements.ElementCandidate(
        kind="product",
        bbox=(0.1, 0.1, 0.4, 0.5),
        label="产品主体",
        confidence=0.6,
        source="auto:cutout",
    )
    unchanged = elements._clip_kind_candidates(image, [fresh])
    assert unchanged[0].kind == "product"


def test_vlm_supplement_skips_overlap_and_keeps_new(monkeypatch):
    monkeypatch.setattr(settings, "element_vlm_mode", "supplement")
    monkeypatch.setattr(
        qwen_vl,
        "detect_elements",
        lambda _path: [
            {"kind": "person", "label": "模特", "bbox": [0.40, 0.10, 0.60, 0.90]},
            {"kind": "logo", "label": "NEWMARK", "bbox": [0.02, 0.02, 0.15, 0.12]},
        ],
    )
    image = Image.new("RGB", (400, 300), (240, 240, 240))
    existing = elements.ElementCandidate(
        kind="person",
        bbox=(0.40, 0.10, 0.60, 0.90),
        label="人物",
        confidence=0.65,
        source="auto:body-component",
    )
    found = elements._vlm_element_candidates("frame.png", image, [existing])
    assert len(found) == 1
    assert found[0].kind == "logo"
    assert found[0].label == "NEWMARK"
    assert found[0].source == "auto:vlm"
    # logo 保持矩形，不跑 GrabCut
    assert found[0].outline is None and found[0].cutout is None


def test_vlm_supplement_keeps_cross_kind_nested_boxes(monkeypatch):
    monkeypatch.setattr(settings, "element_vlm_mode", "supplement")
    monkeypatch.setattr(
        qwen_vl,
        "detect_elements",
        lambda _path: [
            {"kind": "logo", "label": "勾", "bbox": [0.35, 0.35, 0.45, 0.42]},
            {"kind": "product", "label": "鞋", "bbox": [0.30, 0.30, 0.50, 0.50]},
        ],
    )
    image = Image.new("RGB", (400, 300), (240, 240, 240))
    existing = elements.ElementCandidate(
        kind="product",
        bbox=(0.2, 0.1, 0.8, 0.9),
        label="产品主体",
        confidence=0.6,
        source="auto:cutout",
    )
    found = elements._vlm_element_candidates("frame.png", image, [existing])
    # logo 在产品框内但类型不同 → 保留；同类嵌套的产品框 → 视为重复
    assert [item.kind for item in found] == ["logo"]


def test_vlm_filters_disallowed_kinds(monkeypatch):
    monkeypatch.setattr(settings, "element_vlm_mode", "supplement")
    monkeypatch.setattr(
        qwen_vl,
        "detect_elements",
        lambda _path: [
            {"kind": "text", "label": "文字", "bbox": [0.10, 0.10, 0.40, 0.20]},
            {"kind": "watermark", "label": "水印", "bbox": [0.50, 0.50, 0.90, 0.60]},
            {"kind": "logo", "label": "LOGO", "bbox": [0.60, 0.10, 0.80, 0.20]},
        ],
    )
    image = Image.new("RGB", (300, 200), (240, 240, 240))
    found = elements._vlm_element_candidates("frame.png", image, [])
    assert [item.kind for item in found] == ["logo"]


def test_vlm_refine_budget_limits_grabcut(monkeypatch):
    monkeypatch.setattr(settings, "element_vlm_mode", "supplement")
    monkeypatch.setattr(settings, "element_vlm_refine_max", 1)
    monkeypatch.setattr(
        qwen_vl,
        "detect_elements",
        lambda _path: [
            {"kind": "product", "label": "小", "bbox": [0.05, 0.05, 0.15, 0.15]},
            {"kind": "product", "label": "大", "bbox": [0.30, 0.30, 0.80, 0.80]},
        ],
    )
    calls = []

    def fake_refine(_image, bbox):
        calls.append(bbox)
        return [(0.0, 0.0)], Image.new("RGBA", (2, 2))

    monkeypatch.setattr(elements, "_refine_mask", fake_refine)
    image = Image.new("RGB", (200, 200), (240, 240, 240))
    found = elements._vlm_element_candidates("frame.png", image, [])
    assert len(calls) == 1
    assert calls[0] == found[1].bbox
    assert found[1].outline is not None and found[0].outline is None


def test_vlm_off_does_not_call_provider(monkeypatch):
    monkeypatch.setattr(settings, "element_vlm_mode", "off")

    def boom(_path):
        raise AssertionError("mode=off 不应调用千问 VL")

    monkeypatch.setattr(qwen_vl, "detect_elements", boom)
    image = Image.new("RGB", (200, 160), (240, 240, 240))
    assert elements._vlm_element_candidates("frame.png", image, []) == []


def test_split_frame_includes_vlm_supplement(monkeypatch, tmp_path):
    path = _composite(tmp_path)
    monkeypatch.setattr(settings, "element_vlm_mode", "supplement")
    monkeypatch.setattr(
        qwen_vl,
        "detect_elements",
        lambda _path: [
            {"kind": "logo", "label": "NEWMARK", "bbox": [0.02, 0.02, 0.16, 0.12]}
        ],
    )
    candidates = elements.split_frame(path, frame_meta={"index": 0, "timestamp": 0.0})
    vlm = [candidate for candidate in candidates if candidate.source == "auto:vlm"]
    assert vlm and vlm[0].kind == "logo"


def test_store_matches_prioritizes_brand_official_domains():
    init_db()
    with Session(engine) as session:
        asset = Asset(
            sha256="f" * 64,
            media_type="image",
            path=str(COMPOSITE_IMAGE),
            width=960,
            height=640,
        )
        session.add(asset)
        session.commit()
        session.refresh(asset)
        logo = Element(
            asset_id=asset.id,
            kind="logo",
            bbox="0.1,0.1,0.3,0.3",
            label="霸王茶姬",
        )
        product = Element(asset_id=asset.id, kind="product", bbox="0.3,0.3,0.7,0.7")
        session.add(logo)
        session.add(product)
        session.commit()
        session.refresh(product)
        data = {
            "provider": "serpapi_google_lens",
            "matches": [
                {
                    "url": "https://weibo.com/1",
                    "match_type": "full",
                    "domain_kind": "social",
                },
                {
                    "url": "https://vn.chagee.com/menu",
                    "match_type": "similar",
                    "domain_kind": "unknown",
                },
            ],
            "best_guess_labels": [],
        }
        elements._store_matches(session, product, data, "live")
        session.commit()
        rows = session.exec(
            select(ElementMatch)
            .where(ElementMatch.element_id == product.id)
            .order_by(ElementMatch.id)
        ).all()
        assert [row.url for row in rows] == [
            "https://vn.chagee.com/menu",
            "https://weibo.com/1",
        ]
        assert rows[0].domain_kind == "official"
        assert rows[0].similarity < rows[1].similarity
        payload = elements.element_payload(session, product)
        assert payload["matches"][0]["domain_kind"] == "official"


def test_store_matches_skips_technical_noise(monkeypatch):
    monkeypatch.setattr(settings, "watchlists_dir", ROOT / "data" / "watchlists")
    noise_domains.reset_cache()
    init_db()
    with Session(engine) as session:
        asset = Asset(
            sha256="d" * 64,
            media_type="image",
            path=str(COMPOSITE_IMAGE),
            width=960,
            height=640,
        )
        session.add(asset)
        session.commit()
        session.refresh(asset)
        product = Element(asset_id=asset.id, kind="product", bbox="0.3,0.3,0.7,0.7")
        session.add(product)
        session.commit()
        session.refresh(product)
        data = {
            "provider": "serpapi_google_lens",
            "matches": [
                {
                    "url": "https://www.google.com/goto?url=abc",
                    "match_type": "full",
                    "domain_kind": "noise",
                },
                {
                    "url": "https://www.shutterstock.com/image-photo/x",
                    "match_type": "full",
                    "domain_kind": "stock",
                },
            ],
        }
        elements._store_matches(session, product, data, "live")
        session.commit()
        rows = session.exec(
            select(ElementMatch).where(ElementMatch.element_id == product.id)
        ).all()
        assert [row.url for row in rows] == [
            "https://www.shutterstock.com/image-photo/x"
        ]
        assert "技术噪声 1" in product.search_note


def test_official_check_endpoint_infers_brand_and_returns_result(monkeypatch):
    init_db()
    captured = {}

    def fake_search_official(brand, path, **kwargs):
        captured.update({"brand": brand, "path": str(path), "kwargs": kwargs})
        return {
            "brand": brand,
            "query": "霸王茶姬 原叶鲜奶茶",
            "level": "same",
            "best": {
                "url": "https://oss.chagee.com.sg/hero.png",
                "page": "https://www.chagee.com.sg/zh-sg/product/fresh-milk-tea-series",
                "inliers": 600,
                "good": 600,
                "ratio": 1.0,
            },
            "pages": [{"images": 12}],
        }

    monkeypatch.setattr(official_site, "search_official", fake_search_official)
    with Session(engine) as session:
        asset = Asset(
            sha256="9" * 64,
            media_type="image",
            path=str(COMPOSITE_IMAGE),
            width=960,
            height=640,
        )
        session.add(asset)
        session.commit()
        session.refresh(asset)
        logo = Element(asset_id=asset.id, kind="logo", bbox="0.1,0.1,0.3,0.3", label="霸王茶姬")
        product = Element(
            asset_id=asset.id,
            kind="product",
            bbox="0.3,0.3,0.7,0.7",
            crop_path=str(COMPOSITE_IMAGE),
        )
        session.add(logo)
        session.add(product)
        session.commit()
        session.refresh(product)
        with TestClient(app) as client:
            response = client.post(
                f"/api/elements/{product.id}/official-check",
                json={"terms": "原叶鲜奶茶"},
            )
    assert response.status_code == 200
    payload = response.json()
    assert payload["level"] == "same"
    assert payload["persisted"] is True
    assert captured["brand"] == "霸王茶姬"
    assert captured["kwargs"]["unscoped"] is True

    with Session(engine) as check:
        row = check.exec(
            select(ElementMatch).where(
                ElementMatch.element_id == product.id,
                ElementMatch.provider == "official_site",
            )
        ).first()
        assert row is not None
        assert row.domain_kind == "official"
        assert row.match_type == "full"
        assert row.url.startswith("https://www.chagee.com.sg/")
        refreshed = elements.element_payload(check, product)
        assert refreshed["risk"]["level"] == "review"
        assert any(
            "chagee.com.sg" in (source.get("url") or "")
            for source in refreshed["risk"]["sources"]
        )

    def fake_none(brand, path, **kwargs):
        return {"brand": brand, "query": "霸王茶姬 原叶鲜奶茶", "level": "none",
                "best": None, "pages": []}

    monkeypatch.setattr(official_site, "search_official", fake_none)
    with TestClient(app) as client:
        response = client.post(
            f"/api/elements/{product.id}/official-check",
            json={"terms": "原叶鲜奶茶"},
        )
    assert response.status_code == 200
    assert response.json()["persisted"] is False
    with Session(engine) as check:
        assert check.exec(
            select(ElementMatch).where(
                ElementMatch.element_id == product.id,
                ElementMatch.provider == "official_site",
            )
        ).first() is None


def test_official_check_requires_brand():
    init_db()
    with Session(engine) as session:
        asset = Asset(
            sha256="8" * 64,
            media_type="image",
            path=str(COMPOSITE_IMAGE),
            width=960,
            height=640,
        )
        session.add(asset)
        session.commit()
        session.refresh(asset)
        product = Element(
            asset_id=asset.id,
            kind="product",
            bbox="0.3,0.3,0.7,0.7",
            label="产品主体",
            crop_path=str(COMPOSITE_IMAGE),
        )
        session.add(product)
        session.commit()
        session.refresh(product)
        with TestClient(app) as client:
            response = client.post(
                f"/api/elements/{product.id}/official-check", json={}
            )
    assert response.status_code == 400
    assert "品牌" in response.json()["detail"]


def test_asset_official_check_uses_whole_image(monkeypatch):
    init_db()
    captured = {}

    def fake_search_official(brand, path, **kwargs):
        captured.update({"brand": brand, "path": str(path), "kwargs": kwargs})
        return {
            "brand": brand,
            "query": "霸王茶姬 原叶鲜奶茶",
            "level": "same",
            "best": {
                "url": "https://oss.chagee.com.sg/hero.png",
                "page": "https://www.chagee.com.sg/zh-sg/product/fresh-milk-tea-series",
                "inliers": 600,
                "good": 600,
                "ratio": 1.0,
            },
            "pages": [{"images": 12}],
        }

    monkeypatch.setattr(official_site, "search_official", fake_search_official)
    with Session(engine) as session:
        asset = Asset(
            sha256="7" * 64,
            media_type="image",
            path=str(COMPOSITE_IMAGE),
            width=960,
            height=640,
        )
        session.add(asset)
        session.commit()
        session.refresh(asset)
        product = Element(
            asset_id=asset.id,
            kind="product",
            bbox="0.1,0.1,0.9,0.9",
            label="霸王茶姬",
            crop_path=str(COMPOSITE_IMAGE),
        )
        session.add(product)
        session.commit()
        session.refresh(product)
        with TestClient(app) as client:
            response = client.post(
                f"/api/assets/{asset.id}/official-check",
                json={"terms": "原叶鲜奶茶"},
            )
    assert response.status_code == 200
    payload = response.json()
    assert payload["asset_id"] == asset.id
    assert payload["persisted"] is True
    assert payload["scope"] == "asset"
    assert captured["brand"] == "霸王茶姬"
    assert captured["path"] == str(COMPOSITE_IMAGE)
    assert captured["kwargs"]["max_images"] == 48

    with Session(engine) as check:
        row = check.exec(
            select(ElementMatch).where(
                ElementMatch.element_id == product.id,
                ElementMatch.provider == "official_site",
            )
        ).first()
        assert row is not None
        assert "整图官网复核" in (row.note or "")


def test_auto_official_check_runs_for_detected_brand(monkeypatch):
    init_db()
    captured = {}

    def fake_search_official(brand, path, **kwargs):
        captured.update({"brand": brand, "path": str(path), "kwargs": kwargs})
        return {
            "brand": brand,
            "query": "霸王茶姬 原叶鲜奶茶",
            "level": "same",
            "best": {
                "url": "https://oss.chagee.com.sg/hero.png",
                "page": "https://www.chagee.com.sg/zh-sg/product/fresh-milk-tea-series",
                "inliers": 600,
                "good": 600,
                "ratio": 1.0,
            },
            "pages": [
                {
                    "images": 12,
                    "final_url": "https://www.chagee.com.sg/zh-sg/product/fresh-milk-tea-series",
                    "title": "霸王茶姬官网-关于产品",
                }
            ],
        }

    monkeypatch.setattr(official_site, "search_official", fake_search_official)
    monkeypatch.setattr(
        serpapi,
        "load_cached",
        lambda path: {
            "matches": [
                {
                    "url": "https://www.chagee.us/product/Tea-Lattes",
                    "title": "CHAGEE official website – About Products",
                }
            ]
        },
    )
    monkeypatch.setattr(
        official_site,
        "cached_query_for_brand",
        lambda brand: {
            "query": "霸王茶姬 原叶鲜奶茶",
            "engine": "google",
            "results": 8,
            "unscoped": True,
        },
    )
    monkeypatch.setattr(settings, "image_search_provider", "serpapi")
    monkeypatch.setattr(settings, "official_site_auto_check", True)
    with Session(engine) as session:
        asset = Asset(
            sha256="e" * 64,
            media_type="image",
            path=str(COMPOSITE_IMAGE),
            width=960,
            height=640,
        )
        session.add(asset)
        session.commit()
        session.refresh(asset)
        product = Element(
            asset_id=asset.id,
            kind="product",
            bbox="0.1,0.1,0.9,0.9",
            label="产品主体",
            crop_path=str(COMPOSITE_IMAGE),
        )
        session.add(product)
        session.commit()
        session.refresh(product)
        results = official_check.auto_run(session, asset, [product])

        assert results and results[0]["persisted"] is True
        assert captured["brand"] == "霸王茶姬"
        assert captured["kwargs"]["query_override"] == "霸王茶姬 原叶鲜奶茶"
        row = session.exec(
            select(ElementMatch).where(
                ElementMatch.element_id == product.id,
                ElementMatch.provider == "official_site",
            )
        ).first()
        assert row is not None
        assert row.match_type == "full"
        assert "整图官网复核" in (row.note or "")


def test_search_element_marks_large_person_box_as_whole_image():
    init_db()
    with Session(engine) as session:
        asset = Asset(
            sha256="1a" * 32,
            media_type="image",
            path=str(COMPOSITE_IMAGE),
            width=640,
            height=480,
        )
        session.add(asset)
        session.commit()
        session.refresh(asset)
        person = Element(
            asset_id=asset.id,
            kind="person",
            bbox="0.1816,0.0977,0.875,0.9248",
            label="人物",
            crop_path=str(COMPOSITE_IMAGE),
        )
        session.add(person)
        session.commit()
        session.refresh(person)
        result = elements.search_element(session, person)
        assert result.search_status == "whole"
        assert "接近整图" in (result.search_note or "")
        assert session.exec(
            select(ElementMatch).where(ElementMatch.element_id == person.id)
        ).first() is None


def test_search_element_does_not_skip_small_person_box():
    init_db()
    with Session(engine) as session:
        asset = Asset(
            sha256="2b" * 32,
            media_type="image",
            path=str(COMPOSITE_IMAGE),
            width=640,
            height=480,
        )
        session.add(asset)
        session.commit()
        session.refresh(asset)
        person = Element(
            asset_id=asset.id,
            kind="person",
            bbox="0.40,0.10,0.60,0.60",
            label="人物",
            crop_path=str(COMPOSITE_IMAGE),
        )
        session.add(person)
        session.commit()
        session.refresh(person)
        result = elements.search_element(session, person)
        assert result.search_status != "whole"


def test_search_element_whole_guard_keeps_official_match():
    init_db()
    with Session(engine) as session:
        asset = Asset(
            sha256="4d" * 32,
            media_type="image",
            path=str(COMPOSITE_IMAGE),
            width=640,
            height=480,
        )
        session.add(asset)
        session.commit()
        session.refresh(asset)
        person = Element(
            asset_id=asset.id,
            kind="person",
            bbox="0.1816,0.0977,0.875,0.9248",
            label="人物",
            crop_path=str(COMPOSITE_IMAGE),
        )
        session.add(person)
        session.commit()
        session.refresh(person)
        session.add(
            ElementMatch(
                element_id=person.id,
                provider="official_site",
                url="https://www.chagee.com.sg/zh-sg/product/fresh-milk-tea-series",
                title="霸王茶姬官网",
                domain_kind="official",
                match_type="full",
                similarity=0.90,
            )
        )
        session.commit()
        result = elements.search_element(session, person)
        assert result.search_status == "whole"
        rows = session.exec(
            select(ElementMatch).where(ElementMatch.element_id == person.id)
        ).all()
        assert len(rows) == 1
        assert rows[0].provider == "official_site"


def test_match_visual_endpoint(monkeypatch):
    from app.api import elements as elements_api

    init_db()
    with Session(engine) as session:
        asset = Asset(
            sha256="9" * 64,
            media_type="image",
            path=str(COMPOSITE_IMAGE),
            width=960,
            height=640,
        )
        session.add(asset)
        session.commit()
        session.refresh(asset)
        element = Element(
            asset_id=asset.id,
            kind="product",
            bbox="0.1,0.1,0.9,0.9",
            label="产品主体",
            crop_path=str(COMPOSITE_IMAGE),
        )
        session.add(element)
        session.commit()
        session.refresh(element)
        element_id = element.id

    payload = COMPOSITE_IMAGE.read_bytes()
    monkeypatch.setattr(
        elements_api.features,
        "load_candidate",
        lambda url, timeout=4.0: payload,
    )
    with TestClient(app) as client:
        response = client.get(
            f"/api/elements/{element_id}/match-visual",
            params={"url": "https://example.com/source.jpg"},
        )
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    assert int(response.headers.get("x-orb-inliers", "0")) > 0
    assert len(response.content) > 1000


def test_match_visual_reports_fetch_failure(monkeypatch):
    from app.api import elements as elements_api

    init_db()
    with Session(engine) as session:
        asset = Asset(
            sha256="a" * 64,
            media_type="image",
            path=str(COMPOSITE_IMAGE),
            width=960,
            height=640,
        )
        session.add(asset)
        session.commit()
        session.refresh(asset)
        element = Element(
            asset_id=asset.id,
            kind="product",
            bbox="0.1,0.1,0.9,0.9",
            label="产品主体",
            crop_path=str(COMPOSITE_IMAGE),
        )
        session.add(element)
        session.commit()
        session.refresh(element)
        element_id = element.id

    def _fail(url, timeout=4.0):
        raise RuntimeError("blocked")

    monkeypatch.setattr(elements_api.features, "load_candidate", _fail)
    with TestClient(app) as client:
        response = client.get(
            f"/api/elements/{element_id}/match-visual",
            params={"url": "https://example.com/source.jpg"},
        )
    assert response.status_code == 404
    assert "无法生成连线图" in response.json()["detail"]


def test_match_visual_resolves_images_from_source_page(monkeypatch):
    from app.api import elements as elements_api

    init_db()
    with Session(engine) as session:
        asset = Asset(
            sha256="b" * 64,
            media_type="image",
            path=str(COMPOSITE_IMAGE),
            width=960,
            height=640,
        )
        session.add(asset)
        session.commit()
        session.refresh(asset)
        element = Element(
            asset_id=asset.id,
            kind="product",
            bbox="0.1,0.1,0.9,0.9",
            label="产品主体",
            crop_path=str(COMPOSITE_IMAGE),
        )
        session.add(element)
        session.commit()
        session.refresh(element)
        element_id = element.id

    payload = COMPOSITE_IMAGE.read_bytes()
    monkeypatch.setattr(
        elements_api.fetch,
        "fetch_text",
        lambda url, timeout=8.0: ("<html><img src='/a.jpg'></html>", url),
    )
    monkeypatch.setattr(
        elements_api.official_site,
        "extract_image_urls",
        lambda html, base, limit=6: ["https://example.com/a.jpg"],
    )
    monkeypatch.setattr(
        elements_api.features,
        "load_candidate",
        lambda url, timeout=4.0: payload,
    )
    with TestClient(app) as client:
        response = client.get(
            f"/api/elements/{element_id}/match-visual",
            params={"url": "https://example.com/news/1"},
        )
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"


def test_search_elements_runs_live_searches_concurrently(monkeypatch):
    init_db()
    with Session(engine) as session:
        asset = Asset(
            sha256="5e" * 32,
            media_type="image",
            path=str(COMPOSITE_IMAGE),
            width=640,
            height=480,
        )
        session.add(asset)
        session.commit()
        session.refresh(asset)
        items = [
            Element(
                asset_id=asset.id,
                kind="text",
                bbox=f"0.10,{0.05 * index:.2f},0.30,{0.05 * index + 0.04:.2f}",
                label=f"文案{index}",
                crop_path=str(COMPOSITE_IMAGE),
            )
            for index in range(6)
        ]
        session.add_all(items)
        session.commit()
        for item in items:
            session.refresh(item)

        calls: list[tuple[int, float, int]] = []

        def fake_search(_session, element, runtime=None, *, on_stage=None):
            calls.append((element.id, time.perf_counter(), threading.get_ident()))
            time.sleep(0.2)
            return element

        monkeypatch.setattr(elements, "search_element", fake_search)
        monkeypatch.setattr(elements, "element_search_mode", lambda: "live")
        monkeypatch.setattr(settings, "element_search_concurrency", 4)
        started = time.perf_counter()
        elements._search_elements(session, items)
        elapsed = time.perf_counter() - started

    assert len(calls) == 6
    assert elapsed < 0.9  # 串行需 1.2s；4 并发约两轮 0.4s
    assert len({call[2] for call in calls}) > 1


def test_search_element_commits_before_remote_call(monkeypatch):
    init_db()
    with Session(engine) as session:
        asset = Asset(
            sha256="6f" * 32,
            media_type="image",
            path=str(COMPOSITE_IMAGE),
            width=640,
            height=480,
        )
        session.add(asset)
        session.commit()
        session.refresh(asset)
        element = Element(
            asset_id=asset.id,
            kind="text",
            bbox="0.10,0.10,0.30,0.20",
            label="标题",
            crop_path=str(COMPOSITE_IMAGE),
        )
        session.add(element)
        session.commit()
        session.refresh(element)
        session.add(
            ElementMatch(
                element_id=element.id,
                provider="serpapi",
                url="https://old.example/x",
                match_type="similar",
                domain_kind="unknown",
                similarity=0.5,
            )
        )
        session.commit()

        written: dict[str, float] = {}

        def fake_live_search(_path):
            started = time.perf_counter()
            with Session(engine) as other:
                other.add(
                    Asset(
                        sha256="70" * 32,
                        media_type="image",
                        path=str(COMPOSITE_IMAGE),
                    )
                )
                other.commit()
            written["ms"] = (time.perf_counter() - started) * 1000
            return {
                "provider": "fake",
                "matches": [
                    {
                        "url": "https://new.example/x",
                        "title": "new",
                        "match_type": "similar",
                        "domain_kind": "unknown",
                    }
                ],
            }

        monkeypatch.setattr(elements, "element_search_mode", lambda: "live")
        monkeypatch.setattr(elements.websearch, "live_search", fake_live_search)
        started = time.perf_counter()
        result = elements.search_element(session, element)
        elapsed = time.perf_counter() - started

        assert written.get("ms") is not None
        assert elapsed < 2.0  # 未先提交删除事务时会卡到 busy_timeout 5s
        assert result.search_status == "ok"
        urls = {
            row.url
            for row in session.exec(
                select(ElementMatch).where(ElementMatch.element_id == element.id)
            ).all()
        }
        assert "https://new.example/x" in urls
        assert "https://old.example/x" not in urls


def test_fast_mode_attributes_whole_image_and_targets_key_element(monkeypatch):
    init_db()
    with Session(engine) as session:
        asset = Asset(
            sha256="8a" * 32,
            media_type="image",
            path=str(COMPOSITE_IMAGE),
            width=640,
            height=480,
        )
        session.add(asset)
        session.commit()
        session.refresh(asset)
        product = Element(
            asset_id=asset.id,
            kind="product",
            bbox="0.20,0.20,0.80,0.80",
            label="产品主体",
            crop_path=str(COMPOSITE_IMAGE),
            frame_path=str(COMPOSITE_IMAGE),
        )
        logo = Element(
            asset_id=asset.id,
            kind="logo",
            bbox="0.05,0.05,0.20,0.12",
            label="品牌标识",
            crop_path=str(COMPOSITE_IMAGE),
            frame_path=str(COMPOSITE_IMAGE),
        )
        text = Element(
            asset_id=asset.id,
            kind="text",
            bbox="0.10,0.80,0.90,0.90",
            label="文案",
            crop_path=str(COMPOSITE_IMAGE),
            frame_path=str(COMPOSITE_IMAGE),
        )
        session.add_all([product, logo, text])
        session.commit()
        for item in (product, logo, text):
            session.refresh(item)

        search_calls: list[tuple] = []

        def fake_search_image(_runtime, path, *, asset_sha256, scene_index, timestamp):
            search_calls.append((path, asset_sha256, scene_index, timestamp))
            return base.ToolResult(
                tool="image_search",
                status="ok",
                data={
                    "provider": "fake",
                    "matches": [
                        {
                            "url": "https://stock.example/source",
                            "title": "source",
                            "match_type": "similar",
                            "domain_kind": "stock",
                            "image": "https://stock.example/img.jpg",
                        }
                    ],
                    "best_guess_labels": [],
                },
                mode="live",
            )

        attributed = {
            "url": "https://stock.example/source",
            "title": "source",
            "match_type": "full",
            "domain_kind": "stock",
            "similarity": 0.9,
            "note": "整图候选归属；ORB 复核：内点 40/50（80%），判定同图",
        }
        targeted: list[int | None] = []

        def fake_search_element(_session, element, runtime=None, *, on_stage=None):
            targeted.append(element.id)
            element.search_status = "ok"
            return element

        monkeypatch.setattr(elements.websearch, "search_image", fake_search_image)
        monkeypatch.setattr(elements, "element_search_mode", lambda: "live")
        monkeypatch.setattr(elements, "search_element", fake_search_element)
        monkeypatch.setattr(
            elements.features,
            "attribute_to_queries",
            lambda queries, matches, **kwargs: {product.id: [attributed]},
        )
        monkeypatch.setattr(settings, "element_search_strategy", "fast")
        monkeypatch.setattr(settings, "element_fast_targeted", 1)
        monkeypatch.setattr(
            settings, "element_fast_target_kinds", "product,person,logo"
        )

        elements.run_fast_element_search(session, [product, logo, text], asset=asset)

        assert len(search_calls) == 1
        assert targeted == [logo.id]
        rows = session.exec(
            select(ElementMatch).where(ElementMatch.element_id == product.id)
        ).all()
        assert len(rows) == 1
        assert rows[0].provider == "whole_image_orb"
        assert rows[0].match_type == "full"
        assert "快速模式" in (product.search_note or "")
        session.refresh(logo)
        session.refresh(text)
        assert logo.search_status == "ok"
        assert text.search_status == "not_searched"


def test_fast_mode_sync_marks_elements_pending(monkeypatch):
    init_db()
    with Session(engine) as session:
        asset = Asset(
            sha256="9b" * 32,
            media_type="image",
            path=str(COMPOSITE_IMAGE),
            width=640,
            height=480,
        )
        session.add(asset)
        session.commit()
        session.refresh(asset)
        product = Element(
            asset_id=asset.id,
            kind="product",
            bbox="0.20,0.20,0.80,0.80",
            label="产品主体",
            crop_path=str(COMPOSITE_IMAGE),
            frame_path=str(COMPOSITE_IMAGE),
        )
        session.add(product)
        session.commit()
        session.refresh(product)

        calls: list[int] = []

        def fake_search_image(*_args, **_kwargs):
            calls.append(1)
            return base.ToolResult(tool="image_search", status="ok", data={})

        monkeypatch.setattr(elements.websearch, "search_image", fake_search_image)
        monkeypatch.setattr(elements, "element_search_mode", lambda: "live")
        monkeypatch.setattr(settings, "element_search_strategy", "fast")

        elements._search_elements(session, [product], asset=asset)

        assert calls == []
        session.refresh(product)
        assert product.search_status == "pending"
        assert "后台" in (product.search_note or "")
        assert (
            session.exec(
                select(ElementMatch).where(ElementMatch.element_id == product.id)
            ).first()
            is None
        )


def test_crop_mask_to_bbox_removes_far_background():
    mask = np.zeros((100, 100), dtype=np.uint8)
    mask[10:40, 10:40] = 255
    mask[80:95, 80:95] = 255
    cropped = elements._crop_mask_to_bbox(mask, (0.05, 0.05, 0.45, 0.45))
    assert cropped is not None
    assert cropped[20, 20] == 255
    assert cropped[85, 85] == 0


def test_pick_product_refinement_prefers_largest_contained_product():
    current = (0.05, 0.05, 0.95, 0.95)
    proposals = [
        elements.fastsam.Proposal(bbox=(0.10, 0.10, 0.90, 0.90), score=0.9),
        elements.fastsam.Proposal(bbox=(0.20, 0.20, 0.40, 0.40), score=0.5),
        elements.fastsam.Proposal(bbox=(0.30, 0.50, 0.70, 0.90), score=0.45),
        elements.fastsam.Proposal(bbox=(0.90, 0.90, 1.00, 1.00), score=0.9),
    ]
    scored = [
        ("decoration", 0.9),
        ("product", 0.5),
        ("product", 0.45),
        ("product", 0.9),
    ]
    picked = elements._pick_product_refinement(
        current,
        proposals,
        scored,
        min_prob=0.4,
        contain_required=0.6,
        min_area=0.03,
        max_area=0.6,
    )
    assert picked is not None
    proposal, prob = picked
    assert proposal.bbox == (0.30, 0.50, 0.70, 0.90)
    assert prob == 0.45


def test_pick_product_refinement_rejects_half_object():
    current = (0.10, 0.10, 0.90, 0.70)
    proposals = [
        elements.fastsam.Proposal(bbox=(0.10, 0.10, 0.45, 0.70), score=0.9),
        elements.fastsam.Proposal(bbox=(0.15, 0.12, 0.85, 0.68), score=0.8),
    ]
    scored = [("product", 0.6), ("product", 0.55)]
    picked = elements._pick_product_refinement(
        current,
        proposals,
        scored,
        min_prob=0.4,
        contain_required=0.6,
        min_area=0.03,
        max_area=0.6,
        min_coverage=0.7,
    )
    assert picked is not None
    proposal, _prob = picked
    assert proposal.bbox == (0.15, 0.12, 0.85, 0.68)


def test_product_refine_replaces_degenerate_product(monkeypatch):
    image = Image.new("RGB", (640, 480), (200, 200, 200))
    product = elements.ElementCandidate(
        kind="product",
        bbox=(0.05, 0.05, 0.95, 0.95),
        label="产品主体",
        confidence=0.6,
        source="auto:cutout",
    )
    person = elements.ElementCandidate(
        kind="person",
        bbox=(0.10, 0.10, 0.30, 0.50),
        label="人物",
        confidence=0.6,
        source="auto:body-component",
    )
    proposal = elements.fastsam.Proposal(bbox=(0.12, 0.12, 0.88, 0.88), score=0.6)
    monkeypatch.setattr(settings, "element_product_refine", True)
    monkeypatch.setattr(elements.fastsam, "available", lambda: True)
    monkeypatch.setattr(elements.logo_clip, "available", lambda: True)
    monkeypatch.setattr(
        elements.fastsam, "proposals_for", lambda _image, force=False: [proposal]
    )
    monkeypatch.setattr(
        elements.logo_clip, "score", lambda _image, _boxes: [("product", 0.6)]
    )

    refined = elements._product_refine(image, [product, person])

    products = [candidate for candidate in refined if candidate.kind == "product"]
    assert len(products) == 1
    assert products[0].bbox == proposal.bbox
    assert products[0].source == "auto:fastsam:product-refine"
    assert any(candidate.kind == "person" for candidate in refined)


def test_product_refine_skips_small_or_unavailable(monkeypatch):
    image = Image.new("RGB", (640, 480), (200, 200, 200))
    small = elements.ElementCandidate(
        kind="product",
        bbox=(0.20, 0.20, 0.50, 0.50),
        label="产品主体",
        confidence=0.6,
        source="auto:cutout",
    )
    monkeypatch.setattr(settings, "element_product_refine", True)
    assert elements._product_refine(image, [small]) == [small]

    big = elements.ElementCandidate(
        kind="product",
        bbox=(0.05, 0.05, 0.95, 0.95),
        label="产品主体",
        confidence=0.6,
        source="auto:cutout",
    )
    monkeypatch.setattr(elements.fastsam, "available", lambda: False)
    assert elements._product_refine(image, [big]) == [big]


def test_cleanup_drops_auto_decoration_by_default():
    init_db()
    with Session(engine) as session:
        asset = Asset(
            sha256="d8" * 32,
            media_type="image",
            path=str(SAMPLE_IMAGE),
            width=640,
            height=480,
        )
        session.add(asset)
        session.commit()
        session.refresh(asset)
        session.add(
            Element(
                asset_id=asset.id,
                kind="decoration",
                bbox="0.10,0.10,0.30,0.30",
                label="装饰元素",
                confidence=0.35,
                source="auto:decoration",
            )
        )
        session.commit()

        rows = elements.list_elements(session, asset.id)
        kept = elements.cleanup_auto_elements(session, asset, rows)
        assert not any(element.kind == "decoration" for element in kept)


def test_manual_mode_marks_pending_without_search(monkeypatch):
    init_db()
    with Session(engine) as session:
        asset = Asset(
            sha256="c1" * 32,
            media_type="image",
            path=str(COMPOSITE_IMAGE),
            width=640,
            height=480,
        )
        session.add(asset)
        session.commit()
        session.refresh(asset)
        element = Element(
            asset_id=asset.id,
            kind="product",
            bbox="0.20,0.20,0.80,0.80",
            label="产品主体",
            crop_path=str(COMPOSITE_IMAGE),
            frame_path=str(COMPOSITE_IMAGE),
        )
        session.add(element)
        session.commit()
        session.refresh(element)

        calls: list[int] = []
        monkeypatch.setattr(elements, "element_search_mode", lambda: "live")
        monkeypatch.setattr(settings, "element_search_strategy", "manual")
        monkeypatch.setattr(
            elements,
            "search_element",
            lambda _s, item, runtime=None, *, on_stage=None: calls.append(item.id),
        )

        elements._search_elements(session, [element], asset=asset)

        assert calls == []
        session.refresh(element)
        assert element.search_status == "pending"
        assert "人工补搜" in (element.search_note or "")


def test_manual_mode_leaves_unattributed_for_human(monkeypatch):
    init_db()
    with Session(engine) as session:
        asset = Asset(
            sha256="c2" * 32,
            media_type="image",
            path=str(COMPOSITE_IMAGE),
            width=640,
            height=480,
        )
        session.add(asset)
        session.commit()
        session.refresh(asset)
        product = Element(
            asset_id=asset.id,
            kind="product",
            bbox="0.20,0.20,0.80,0.80",
            label="产品主体",
            crop_path=str(COMPOSITE_IMAGE),
            frame_path=str(COMPOSITE_IMAGE),
        )
        logo = Element(
            asset_id=asset.id,
            kind="logo",
            bbox="0.70,0.10,0.90,0.25",
            label="LOGO",
            crop_path=str(COMPOSITE_IMAGE),
            frame_path=str(COMPOSITE_IMAGE),
        )
        session.add(product)
        session.add(logo)
        session.commit()
        session.refresh(product)
        session.refresh(logo)

        calls: list[int] = []
        monkeypatch.setattr(elements, "element_search_mode", lambda: "live")
        monkeypatch.setattr(settings, "element_search_strategy", "manual")
        monkeypatch.setattr(
            elements,
            "search_element",
            lambda _s, item, runtime=None, *, on_stage=None: calls.append(item.id),
        )
        monkeypatch.setattr(
            elements.websearch,
            "search_image",
            lambda *_args, **_kwargs: base.ToolResult(
                tool="image_search", status="ok", data={"matches": []}
            ),
        )

        elements.run_fast_element_search(session, [product, logo], asset=asset)

        assert calls == []
        session.refresh(product)
        session.refresh(logo)
        assert product.search_status == "manual"
        assert logo.search_status == "manual"
        assert "人工补搜" in (product.search_note or "")


def test_search_suggestions_prioritize_unsearched_key_elements(monkeypatch):
    monkeypatch.setattr(settings, "element_suggest_max", 8)
    monkeypatch.setattr(settings, "element_fast_target_kinds", "product,person,logo")
    product = Element(
        asset_id=1,
        kind="product",
        bbox="0.10,0.10,0.40,0.40",
        search_status="manual",
    )
    person = Element(
        asset_id=1,
        kind="person",
        bbox="0.50,0.10,0.70,0.50",
        search_status="not_searched",
    )
    logo = Element(
        asset_id=1,
        kind="logo",
        bbox="0.75,0.10,0.85,0.18",
        search_status="manual",
    )
    searched = Element(
        asset_id=1,
        kind="logo",
        bbox="0.10,0.60,0.20,0.68",
        search_status="empty",
    )
    text = Element(
        asset_id=1,
        kind="text",
        bbox="0.20,0.70,0.60,0.78",
        search_status="manual",
    )
    result = elements.search_suggestions([searched, text, logo, person, product])
    assert [item.kind for item in result] == ["product", "person", "logo"]


def test_search_selected_searches_only_given_elements(monkeypatch):
    init_db()
    with Session(engine) as session:
        asset = Asset(
            sha256="c3" * 32,
            media_type="image",
            path=str(COMPOSITE_IMAGE),
        )
        session.add(asset)
        session.commit()
        session.refresh(asset)
        first = Element(asset_id=asset.id, kind="product", bbox="0.1,0.1,0.3,0.3")
        second = Element(asset_id=asset.id, kind="logo", bbox="0.7,0.1,0.8,0.2")
        session.add(first)
        session.add(second)
        session.commit()
        session.refresh(first)
        session.refresh(second)

        calls: list[int] = []
        monkeypatch.setattr(elements, "element_search_mode", lambda: "live")
        monkeypatch.setattr(settings, "element_search_concurrency", 1)
        monkeypatch.setattr(
            elements,
            "search_element",
            lambda _s, item, runtime=None, *, on_stage=None: calls.append(item.id),
        )

        elements.search_selected(session, [first, second])

        assert calls == [first.id, second.id]


def test_manual_search_endpoint_rejects_asset_wide_search(monkeypatch):
    init_db()
    with Session(engine) as session:
        asset = Asset(
            sha256="c4" * 32,
            media_type="image",
            path=str(COMPOSITE_IMAGE),
        )
        session.add(asset)
        session.commit()
        session.refresh(asset)
        element = Element(asset_id=asset.id, kind="product", bbox="0.2,0.2,0.6,0.6")
        session.add(element)
        session.commit()

        monkeypatch.setattr(elements, "element_search_mode", lambda: "live")
        monkeypatch.setattr(settings, "element_search_strategy", "manual")
        with TestClient(app) as client:
            response = client.post(f"/api/assets/{asset.id}/elements/search")
        assert response.status_code == 400
        assert "element_ids" in response.json()["detail"]


def test_manual_search_endpoint_searches_selected(monkeypatch):
    init_db()
    with Session(engine) as session:
        asset = Asset(
            sha256="c5" * 32,
            media_type="image",
            path=str(COMPOSITE_IMAGE),
        )
        session.add(asset)
        session.commit()
        session.refresh(asset)
        first = Element(asset_id=asset.id, kind="product", bbox="0.1,0.1,0.3,0.3")
        second = Element(asset_id=asset.id, kind="logo", bbox="0.7,0.1,0.8,0.2")
        session.add(first)
        session.add(second)
        session.commit()
        session.refresh(first)
        session.refresh(second)

        calls: list[list[int]] = []
        monkeypatch.setattr(elements, "element_search_mode", lambda: "live")
        monkeypatch.setattr(settings, "element_search_strategy", "manual")
        monkeypatch.setattr(
            elements,
            "search_selected",
            lambda _s, items, runtime=None, *, on_stage=None: calls.append(
                [item.id for item in items]
            ),
        )
        with TestClient(app) as client:
            response = client.post(
                f"/api/assets/{asset.id}/elements/search",
                json={"element_ids": [first.id]},
            )
        assert response.status_code == 200
        assert calls == [[first.id]]


def test_element_page_shows_manual_budget_panel(monkeypatch):
    init_db()
    with Session(engine) as session:
        asset = Asset(
            sha256="c6" * 32,
            media_type="image",
            path=str(COMPOSITE_IMAGE),
        )
        session.add(asset)
        session.commit()
        session.refresh(asset)
        element = Element(
            asset_id=asset.id,
            kind="logo",
            bbox="0.7,0.1,0.8,0.2",
            search_status="manual",
        )
        session.add(element)
        session.commit()

        monkeypatch.setattr(elements, "element_search_mode", lambda: "live")
        monkeypatch.setattr(settings, "element_search_strategy", "manual")
        with TestClient(app) as client:
            page = client.get(f"/assets/{asset.id}/elements")
        assert page.status_code == 200
        assert "省额度模式" in page.text
        assert "补搜建议" in page.text
        assert "搜索需人工确认" in page.text or "外部补搜需要人工确认" in page.text


def test_cleanup_merges_repeated_watermark_labels():
    init_db()
    with Session(engine) as session:
        asset = Asset(
            sha256="d7" * 32,
            media_type="image",
            path=str(SAMPLE_IMAGE),
            width=640,
            height=480,
        )
        session.add(asset)
        session.commit()
        session.refresh(asset)
        for index, bbox in enumerate(
            (
                "0.05,0.05,0.20,0.10",
                "0.30,0.30,0.45,0.35",
                "0.55,0.55,0.70,0.60",
                "0.75,0.75,0.90,0.80",
            )
        ):
            session.add(
                Element(
                    asset_id=asset.id,
                    kind="watermark",
                    bbox=bbox,
                    label="alamy",
                    confidence=0.80 + index * 0.01,
                    source="auto:ocr",
                )
            )
        session.add(
            Element(
                asset_id=asset.id,
                kind="watermark",
                bbox="0.10,0.80,0.30,0.90",
                label="getty",
                confidence=0.90,
                source="auto:ocr",
            )
        )
        session.commit()

        rows = elements.list_elements(session, asset.id)
        kept = elements.cleanup_auto_elements(session, asset, rows)
        watermarks = [element for element in kept if element.kind == "watermark"]
        assert len(watermarks) == 2
        assert sorted((element.label or "").lower() for element in watermarks) == [
            "alamy",
            "getty",
        ]
        alamy = next(
            element
            for element in watermarks
            if (element.label or "").lower() == "alamy"
        )
        assert float(alamy.confidence or 0) == pytest.approx(0.83)
