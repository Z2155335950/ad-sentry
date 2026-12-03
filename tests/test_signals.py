"""图搜信号定级：弱视觉只落 P3，图库强命中仍 P0。"""

from __future__ import annotations

from app.tools import base, claims, signals


def _result(matches: list[dict]) -> base.ToolResult:
    return base.ToolResult(
        tool="image_search",
        status="ok",
        data={"provider": "test", "matches": matches, "best_guess_labels": []},
        mode="mock",
    )


def test_weak_visual_image_search_is_p3():
    out = signals.websearch_signals(
        _result(
            [
                {
                    "url": "https://example.com/a",
                    "title": "Demo",
                    "match_type": "similar",
                    "domain_kind": "unknown",
                }
            ]
        ),
        frame={"index": 0, "timestamp": 0.0, "scene_index": 0},
    )
    assert len(out) == 1
    assert out[0]["category"] == "copyright_image"
    assert out[0]["level"] == "P3"


def test_stock_full_image_search_stays_p0():
    out = signals.websearch_signals(
        _result(
            [
                {
                    "url": "https://www.shutterstock.com/image-photo/demo",
                    "title": "Demo Stock",
                    "match_type": "full",
                    "domain_kind": "stock",
                }
            ]
        ),
        frame={"index": 0, "timestamp": 0.0, "scene_index": 0},
    )
    assert len(out) == 1
    assert out[0]["level"] == "P0"


def test_non_stock_full_image_search_is_medium_not_high():
    out = signals.websearch_signals(
        _result(
            [
                {
                    "url": "https://www.oppo.com/cn/smartphones/series-find-x/",
                    "title": "OPPO Find X9",
                    "match_type": "full",
                    "domain_kind": "unknown",
                }
            ]
        ),
        frame={"index": 0, "timestamp": 0.0, "scene_index": 0},
    )
    assert len(out) == 1
    assert out[0]["level"] == "P2"


def test_free_stock_full_image_search_is_medium_with_license_note():
    out = signals.websearch_signals(
        _result(
            [
                {
                    "url": "https://www.pexels.com/photo/demo-123/",
                    "title": "Demo Pexels",
                    "match_type": "full",
                    "domain_kind": "free_stock",
                }
            ]
        ),
        frame={"index": 0, "timestamp": 0.0, "scene_index": 0},
    )
    assert len(out) == 1
    assert out[0]["level"] == "P2"
    assert "免费图库" in out[0]["suggestion"]
    assert "许可" in out[0]["suggestion"]


def test_official_only_full_image_search_is_review():
    out = signals.websearch_signals(
        _result(
            [
                {
                    "url": "https://consumer.huawei.com/cn/press/events/2026/demo",
                    "title": "HUAWEI press event",
                    "match_type": "full",
                    "domain_kind": "official",
                }
            ]
        ),
        frame={"index": 0, "timestamp": 0.0, "scene_index": 0},
    )
    assert len(out) == 1
    assert out[0]["level"] == "P3"


def test_ad_claim_hard_term_is_p2_with_bbox():
    out = claims.claim_signals(
        [
            {
                "timestamp": 0.0,
                "ocr": [{"text": "国家级品质，行业领先", "bbox": "0.1,0.1,0.5,0.2"}],
            }
        ]
    )
    by_term = {item["dedupe_key"]: item for item in out}
    assert by_term["ad_claim:国家级"]["level"] == "P2"
    assert by_term["ad_claim:国家级"]["category"] == "ad_claim"
    assert any(ev["kind"] == "bbox" for ev in by_term["ad_claim:国家级"]["evidence"])
    assert by_term["ad_claim:领先"]["level"] == "P3"


def test_ad_claim_list_bbox_is_normalized_for_evidence():
    out = claims.claim_signals(
        [
            {
                "timestamp": 0.0,
                "ocr": [{"text": "国家级品质", "bbox": [0.1, 0.1, 0.5, 0.2]}],
            }
        ]
    )
    assert len(out) == 1
    bbox_ev = next(ev for ev in out[0]["evidence"] if ev["kind"] == "bbox")
    assert bbox_ev["bbox"] == "0.1000,0.1000,0.5000,0.2000"


def test_ad_claim_skips_ordinal_and_short_terms():
    assert claims.find_terms("第一季度上新") == []
    out = claims.claim_signals(
        [{"timestamp": 0.0, "ocr": [{"text": "第一季度上新", "bbox": "0,0,1,1"}]}]
    )
    assert out == []
