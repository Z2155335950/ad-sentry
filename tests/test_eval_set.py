"""fixture 评测集满足 PROMPT 的 P0 下限：至少 20 条，干净素材至少 8 条。"""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EVAL_PATH = ROOT / "fixtures" / "eval.jsonl"


def _cases() -> list[dict]:
    return [
        json.loads(line)
        for line in EVAL_PATH.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_eval_set_meets_p0_minimum():
    cases = _cases()

    assert len(cases) >= 20
    assert sum(1 for case in cases if case["clean"]) >= 8
    assert len({case["id"] for case in cases}) == len(cases)
    assert all((ROOT / case["path"]).is_file() for case in cases)


def test_eval_set_covers_core_categories():
    categories = {
        truth["category"]
        for case in _cases()
        if not case["clean"]
        for truth in case["truth"]
    }

    assert {"logo", "trademark_text", "copyright_image", "celebrity"} <= categories
