"""客户图导入：ID、manifest 保留与导入计数。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import import_blind_customer as importer  # noqa: E402


def test_safe_id_and_entry_preserves_existing(tmp_path, monkeypatch):
    monkeypatch.setattr(importer, "ROOT", tmp_path)
    image = tmp_path / "客户 图 01.jpg"
    Image.new("RGB", (32, 32), (200, 200, 200)).save(image)

    relative = "客户 图 01.jpg"
    existing = {
        relative: {
            "id": "customer_01_existing",
            "path": relative,
            "elements": [{"kind": "product", "bbox": [0, 0, 1, 1]}],
        }
    }
    entry = importer._entry(image, 1, existing)
    assert entry["id"] == "customer_01_existing"
    assert entry["elements"]
    assert importer._safe_id("客户 图 01", 2).startswith("customer_02_")


def test_build_dry_run_counts_images_without_writing(tmp_path, monkeypatch):
    monkeypatch.setattr(importer, "ROOT", tmp_path)
    images_dir = tmp_path / "images"
    images_dir.mkdir()
    Image.new("RGB", (32, 32), (220, 220, 220)).save(images_dir / "a.png")
    Image.new("RGB", (32, 32), (210, 210, 210)).save(images_dir / "b.jpg")

    manifest = tmp_path / "manifest.jsonl"
    result = importer.build(
        images_dir,
        manifest,
        tmp_path / "pre.json",
        tmp_path / "sheet.md",
        dry_run=True,
    )
    assert result["images"] == 2
    assert not manifest.exists()


def test_manifest_round_trip(tmp_path):
    manifest = tmp_path / "manifest.jsonl"
    entry = {
        "id": "customer_01",
        "path": "fixtures/eval_blind/customer/images/x.jpg",
        "elements": [],
    }
    manifest.write_text(json.dumps(entry, ensure_ascii=False) + "\n", encoding="utf-8")
    loaded = importer._load_existing(manifest)
    assert loaded[entry["path"]]["id"] == "customer_01"
