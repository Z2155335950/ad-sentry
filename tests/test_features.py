"""ORB 局部特征复核：同图/异图区分、升级规则与开关。"""

from __future__ import annotations

from pathlib import Path

import numpy as np
from app.config import settings
from app.tools import features
from PIL import Image, ImageDraw


def _texture(path: Path, seed: int = 7) -> Path:
    rng = np.random.default_rng(seed)
    array = rng.integers(0, 255, (480, 640, 3), dtype=np.uint8)
    image = Image.fromarray(array)
    draw = ImageDraw.Draw(image)
    for index in range(24):
        x = int((index * 97 + seed * 13) % 560)
        y = int((index * 61 + seed * 29) % 400)
        draw.rectangle(
            (x, y, x + 40 + index % 30, y + 30 + index % 20),
            fill=((index * 53) % 255, (seed * 37) % 255, (index * 11) % 255),
        )
    image.save(path, format="JPEG", quality=95)
    return path


def _transformed(source: Path, target: Path) -> Path:
    with Image.open(source) as raw:
        image = raw.convert("RGB")
    image = image.resize(
        (int(image.width * 0.82), int(image.height * 0.82)), Image.Resampling.BICUBIC
    )
    image = image.rotate(6, expand=True)
    image.save(target, format="JPEG", quality=82)
    return target


def test_or_comparing_same_image_and_unrelated(tmp_path):
    query = _texture(tmp_path / "query.jpg", seed=7)
    same = _transformed(query, tmp_path / "same.jpg")
    other = _texture(tmp_path / "other.jpg", seed=99)

    query_gray = features._gray_from_path(query)
    same_gray = features._gray_from_path(same)
    other_gray = features._gray_from_path(other)
    assert query_gray is not None and same_gray is not None and other_gray is not None

    matched = features.compare(query_gray, same_gray)
    unrelated = features.compare(query_gray, other_gray)
    assert matched["status"] == "ok"
    assert matched["inliers"] >= 8
    assert matched["inliers"] > unrelated["inliers"]


def test_verify_matches_upgrades_similar_match(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "orb_verify", True)
    monkeypatch.setattr(settings, "orb_cache_dir", tmp_path / "cache")
    query = _texture(tmp_path / "query.jpg", seed=7)
    same = _transformed(query, tmp_path / "same.jpg")
    payload = same.read_bytes()

    def fake_load(_url, _timeout):
        return payload

    monkeypatch.setattr(features, "_load_candidate", fake_load)
    # 合成图的关键点数量有限，这里放宽阈值，只验证升级与备注流程
    monkeypatch.setattr(features, "FULL_INLIERS", 5)
    monkeypatch.setattr(features, "FULL_RATIO", 0.05)
    match = {
        "url": "https://example.com/page",
        "thumbnail": "https://example.com/thumb.jpg",
        "match_type": "similar",
        "similarity": 0.5,
        "note": "",
    }
    stats = features.verify_matches(query, [match])
    assert stats == {"enabled": True, "attempted": 1, "verified": 1, "upgraded": 1}
    assert match["match_type"] in {"full", "partial"}
    assert match["similarity"] >= 0.8
    assert "ORB 复核" in match["note"]
    assert match["orb"]["inliers"] >= 5


def test_verify_matches_does_not_downgrade_full(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "orb_verify", True)
    monkeypatch.setattr(settings, "orb_cache_dir", tmp_path / "cache")
    query = _texture(tmp_path / "query.jpg", seed=3)
    same = _transformed(query, tmp_path / "same.jpg")
    payload = same.read_bytes()
    monkeypatch.setattr(features, "_load_candidate", lambda _u, _t: payload)
    match = {
        "url": "https://example.com/page",
        "thumbnail": "https://example.com/thumb.jpg",
        "match_type": "full",
        "similarity": 0.95,
        "note": "Google Lens 精确匹配（像素级重复）",
    }
    features.verify_matches(query, [match])
    assert match["match_type"] == "full"
    assert match["similarity"] == 0.95
    assert "ORB 复核" in match["note"]


def test_verify_matches_disabled_is_noop(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "orb_verify", False)
    match = {"thumbnail": "https://example.com/thumb.jpg", "match_type": "similar"}
    stats = features.verify_matches(tmp_path / "query.jpg", [match])
    assert stats["enabled"] is False
    assert match["match_type"] == "similar"
    assert "note" not in match


def test_match_visualization_draws_side_by_side(tmp_path):
    query = _texture(tmp_path / "query.jpg", seed=7)
    same = _transformed(query, tmp_path / "same.jpg")
    canvas = features.match_visualization(query, same.read_bytes())

    assert canvas is not None and canvas.ndim == 3
    query_gray = features._gray_from_path(query)
    candidate_gray = features._gray_from_bytes(same.read_bytes())
    assert query_gray is not None and candidate_gray is not None
    assert canvas.shape[1] == query_gray.shape[1] + candidate_gray.shape[1]
    assert canvas.shape[0] == max(query_gray.shape[0], candidate_gray.shape[0])


def test_attribute_to_queries_assigns_matching_crop(monkeypatch, tmp_path):
    base = _texture(tmp_path / "base.jpg", seed=11)
    with Image.open(base) as raw:
        crop = raw.convert("RGB").crop((120, 90, 420, 330))
    query = tmp_path / "crop.jpg"
    crop.save(query, format="JPEG", quality=95)
    other = _texture(tmp_path / "other.jpg", seed=77)

    payload = base.read_bytes()
    monkeypatch.setattr(features, "_load_candidate", lambda _url, _timeout: payload)
    # 合成纹理的关键点有限，放宽阈值，只验证归属与升级流程
    monkeypatch.setattr(features, "PARTIAL_INLIERS", 5)
    monkeypatch.setattr(features, "PARTIAL_RATIO", 0.05)
    monkeypatch.setattr(features, "FULL_INLIERS", 5)
    monkeypatch.setattr(features, "FULL_RATIO", 0.05)
    matches = [
        {
            "url": "https://example.com/page",
            "image": "https://example.com/base.jpg",
            "match_type": "similar",
            "similarity": 0.5,
            "domain_kind": "stock",
        }
    ]

    result = features.attribute_to_queries({1: query, 2: other}, matches)

    assert result[1]
    assert result[1][0]["match_type"] in {"full", "partial"}
    assert result[1][0]["similarity"] >= 0.8
    assert "整图候选归属" in result[1][0]["note"]
    assert result[1][0]["orb"]["inliers"] >= 5
    assert not result.get(2)
