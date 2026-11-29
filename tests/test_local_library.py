"""本地 pHash 图库：索引加载、命中、未命中与定级。"""

from pathlib import Path

from app.tools import imagelib, websearch

ROOT = Path(__file__).resolve().parents[1]
LIB_IMAGE = ROOT / "fixtures" / "library" / "images" / "lib_001.jpg"


def test_library_index_loads_and_has_phash():
    entries = imagelib.load_library(force=True)

    assert entries
    assert all(entry.phash and entry.path.is_file() for entry in entries)


def test_exact_image_matches_library_and_assesses_p0():
    result = imagelib.match(LIB_IMAGE)

    assert result is not None
    assert result["provider"] == "local_library"
    assert result["distance"] == 0
    assert result["matches"][0]["domain_kind"] == "stock"
    assert result["matches"][0]["ref_record_id"] == "library:lib_001"
    assert websearch.assess(result)["level"] == "P0"


def test_unrelated_image_does_not_match():
    assert imagelib.match(ROOT / "fixtures" / "eval" / "clean_blank.png") is None


def test_resized_copy_still_matches(tmp_path):
    from PIL import Image

    target = tmp_path / "small.jpg"
    with Image.open(LIB_IMAGE) as image:
        image.resize((320, 180)).save(target, quality=90)

    result = imagelib.match(target, max_distance=12)

    assert result is not None
    assert result["distance"] <= 12
