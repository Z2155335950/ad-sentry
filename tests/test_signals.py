"""图搜信号定级：弱视觉只落 P3，图库强命中仍 P0。"""

from __future__ import annotations

from app.tools import base, signals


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
