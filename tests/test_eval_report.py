"""fixture replay 报告必须自我标注；VLM 缓存基线只能放在附录。"""

from __future__ import annotations

from app.eval.metrics import EvalCase
from app.eval.run_eval import build_report


def _summary(**overrides) -> dict:
    summary = {
        "cases": 2,
        "clean_cases": 1,
        "clean_false_positive_cases": 0,
        "truth_risk": 1,
        "truth_hit": 1,
        "predicted_risk": 1,
        "predicted_hit": 1,
        "recall": 1.0,
        "recall_wilson": (0.2, 1.0),
        "precision": 1.0,
        "precision_wilson": (0.2, 1.0),
        "total_cost_usd": 0.0,
        "total_calls": 3,
        "latency_p50_s": 0.1,
        "latency_p90_s": 0.2,
        "per_category": {},
        "false_positive_cases": [],
        "missed_cases": [],
    }
    summary.update(overrides)
    return summary


def test_fixture_replay_report_is_labeled_and_baseline_is_appendix_only():
    report = build_report(
        {"tools_only": _summary(), "full": _summary(), "full_planner_off": _summary()},
        [EvalCase("a", "x.png", True, [])],
        {},
        _summary(),
    )

    assert "fixture replay" in report
    assert "不代表模型或外部工具的真实检测能力" in report
    assert "make eval-live" in report

    before_appendix = report.split("## 附录")[0]
    assert "缓存 VLM 基线" not in before_appendix
    assert "## 附录：缓存 VLM 基线" in report
    assert "不能说明模型能力" in report
