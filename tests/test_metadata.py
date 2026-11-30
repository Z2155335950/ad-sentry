"""图片元信息：EXIF / XMP / PNG 文本解析、信号生成与页面/CSV 接入。"""

from __future__ import annotations

import json
from pathlib import Path

from app.config import settings
from app.db import engine, init_db
from app.main import app
from app.models import Asset, Element, Finding
from app.pipeline import extract, metadata, ocr
from fastapi.testclient import TestClient
from PIL import Image
from PIL.PngImagePlugin import PngInfo
from sqlmodel import Session

ROOT = Path(__file__).resolve().parents[1]
SAMPLE = ROOT / "fixtures" / "media" / "sample_image.png"

init_db()


def _jpeg_with_exif(path: Path) -> Path:
    image = Image.new("RGB", (32, 24), "white")
    exif = Image.Exif()
    exif[0x010F] = "NIKON CORPORATION"
    exif[0x0110] = "NIKON D850"
    exif[0x0131] = "Adobe Photoshop 25.0"
    exif[0x013B] = "Studio A"
    exif[0x8298] = "© 2026 Getty Images"
    exif[0x9286] = b"UNICODE\x00" + "测试注释".encode("utf-16-le")
    image.save(path, format="JPEG", exif=exif)
    return path


def _fake_ocr(_path, engine=None):
    return ocr.OcrResult(status="ok", engine="fake", lines=[], elapsed_ms=1)


def test_exif_fields_flags_and_summary(tmp_path):
    path = _jpeg_with_exif(tmp_path / "exif.jpg")
    result = metadata.extract_metadata(path)

    assert result["status"] == "ok"
    assert result["format"] == "JPEG"
    values = {field["key"]: field["value"] for field in result["fields"]}
    assert values["Model"] == "NIKON D850"
    assert "Getty" in values["Copyright"]
    assert "测试注释" in values["UserComment"]

    flags = result["flags"]
    assert flags["camera"] == "NIKON CORPORATION NIKON D850"
    assert flags["software"] == "Adobe Photoshop 25.0"
    assert flags["author"] == "Studio A"
    assert any("Getty" in value for value in flags["stock_watermark"])
    assert "版权声明" in result["summary"]


def test_png_text_and_xmp_clues(tmp_path):
    path = tmp_path / "xmp.png"
    info = PngInfo()
    info.add_text(
        "XML:com.adobe.xmp",
        (
            "<x:xmpmeta><dc:rights><rdf:Alt><rdf:li>© 2026 Shutterstock</rdf:li>"
            "</rdf:Alt></dc:rights><xmp:CreatorTool>Midjourney</xmp:CreatorTool>"
            "</x:xmpmeta>"
        ),
    )
    info.add_text("Author", "Test Author")
    Image.new("RGB", (16, 16), "white").save(path, pnginfo=info)

    result = metadata.extract_metadata(path)
    values = {field["key"]: field["value"] for field in result["fields"]}
    assert "Shutterstock" in values["dc:rights"]
    assert values["xmp:CreatorTool"] == "Midjourney"
    assert values["Author"] == "Test Author"

    flags = result["flags"]
    assert flags["author"] == "Test Author"
    assert any("Shutterstock" in value for value in flags["stock_watermark"])
    assert flags["ai_generated"] == ["Midjourney"]


def test_metadata_signals_are_p2_and_split_by_category(tmp_path):
    result = metadata.extract_metadata(_jpeg_with_exif(tmp_path / "exif.jpg"))
    signals = metadata.metadata_signals(result)

    assert [signal["category"] for signal in signals] == ["copyright_image"]
    assert signals[0]["level"] == "P2"
    assert signals[0]["dedupe_key"] == "metadata:copyright"
    assert any(ev["kind"] == "metadata" for ev in signals[0]["evidence"])
    assert "Getty" in signals[0]["suggestion"]


def test_png_without_text_is_empty(tmp_path):
    path = tmp_path / "clean.png"
    Image.new("RGB", (16, 16), "white").save(path)

    result = metadata.extract_metadata(path)
    assert result["status"] == "empty"
    assert result["summary"] == "未检测到 EXIF/XMP/PNG 元信息线索"
    assert metadata.metadata_signals(result) == []


def test_unreadable_file_degrades_to_error(tmp_path):
    path = tmp_path / "broken.jpg"
    path.write_bytes(b"not an image")

    result = metadata.extract_metadata(path)
    assert result["status"] == "error"
    assert result["warnings"]
    assert metadata.metadata_signals(result) == []
    assert metadata.metadata_signals(None) == []


def test_extract_image_stores_metadata(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(ocr, "ocr_image", _fake_ocr)
    monkeypatch.setattr(extract.scene, "phash_of", lambda _path: "0123456789abcdef")
    src = _jpeg_with_exif(tmp_path / "src.jpg")
    asset = Asset(sha256="metasha", media_type="image", path=str(src), width=32, height=24)

    result = extract.extract_asset(asset)
    assert result["metadata"]["status"] == "ok"

    stored = json.loads(
        extract.extraction_json_path("metasha").read_text(encoding="utf-8")
    )
    assert stored["metadata"]["flags"]["stock_watermark"]

    summary = extract.summary(stored)
    assert summary["metadata_status"] == "ok"
    assert summary["metadata_clue_count"] >= 1


def test_metadata_visible_in_review_elements_and_csv(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    sha = "9" * 64
    extraction_path = extract.extraction_json_path(sha)
    extraction_path.parent.mkdir(parents=True, exist_ok=True)
    extraction_path.write_text(
        json.dumps(
            {
                "schema": 1,
                "metadata": {
                    "status": "ok",
                    "format": "JPEG",
                    "fields": [
                        {
                            "source": "exif",
                            "key": "Copyright",
                            "label": "版权声明",
                            "value": "© 2026 Getty Images",
                        }
                    ],
                    "clues": [],
                    "flags": {"stock_watermark": ["© 2026 Getty Images"]},
                    "summary": "相机 NIKON D850；版权声明 © 2026 Getty Images",
                },
            }
        ),
        encoding="utf-8",
    )

    with Session(engine) as session:
        asset = Asset(
            sha256=sha,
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
            suggestion="元信息线索",
            dedupe_key="metadata:copyright",
        )
        session.add(element)
        session.add(finding)
        session.commit()
        session.refresh(finding)
        asset_id = asset.id
        finding_id = finding.id

    from app.api.review import make_token

    with TestClient(app) as client:
        review = client.get(f"/review/{finding_id}?token={make_token(finding_id)}")
        assert review.status_code == 200
        assert "元信息线索" in review.text
        assert "© 2026 Getty Images" in review.text

        elements_page = client.get(f"/assets/{asset_id}/elements")
        assert elements_page.status_code == 200
        assert "元信息线索" in elements_page.text
        assert "NIKON D850" in elements_page.text

        csv_response = client.get(f"/api/assets/{asset_id}/export.csv")
        text = csv_response.content.decode("utf-8-sig")
        assert "元信息线索" in text
        assert "Getty Images" in text
