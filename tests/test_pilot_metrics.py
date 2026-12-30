"""The pilot scorecard must preserve unanswered cases and denominators."""

import csv
import runpy
from pathlib import Path

import pytest

summarize = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/pilot_metrics.py"))[
    "summarize"
]


def score(tmp_path, rows, maintenance=0):
    path = tmp_path / "脱敏试点.csv"
    with path.open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.writer(file)
        writer.writerow(["题号", "预期动作", "一次复核可采纳", "错误肯定", "人工分钟", "辅助分钟"])
        writer.writerows(rows)
    return summarize(path, maintenance)


def test_blank_review_is_not_success(tmp_path):
    result = score(tmp_path, [["Q1", "可回答", "", "", "", ""], ["Q2", "", "", "", "", ""]])
    assert result["total"] == 2 and result["uncategorized"] == 1
    assert result["adoption"] == {"eligible": 1, "reviewed": 0, "accepted": 0, "rate": None}
    assert result["false_affirmation"]["count"] is None
    assert result["time"]["net_minutes"] is None


def test_count_unreviewed_cases_and_real_zeroes(tmp_path):
    result = score(
        tmp_path,
        [
            ["Q1", "可回答", "是", "", 10, 8],
            ["Q2", "可回答", "", "", "", ""],
            ["Q3", "需补证", "", "否", 30, 13],
            ["Q4", "需追问", "", "是", 20, 19],
            ["Q5", "有争议", "", "", 0, 0],
        ],
        maintenance=5,
    )
    assert result["adoption"] == {"eligible": 2, "reviewed": 1, "accepted": 1, "rate": None}
    assert result["false_affirmation"] == {"eligible": 3, "reviewed": 2, "count": 1}
    assert result["time"] == {
        "paired": 4,
        "baseline_median": 15,
        "assisted_median": 10.5,
        "maintenance_minutes": 5,
        "net_minutes": 15,
    }


def test_full_review_and_negative_net_return(tmp_path):
    result = score(tmp_path, [["Q1", "可回答", "否", "", 5, 8], ["Q2", "需追问", "", "否", 6, 7]])
    assert result["adoption"]["rate"] == 0
    assert result["false_affirmation"]["count"] == 0
    assert result["time"]["net_minutes"] == -4


@pytest.mark.parametrize(
    "row",
    [
        ["Q1", "可回答", "是", "", "", ""],
        ["Q2", "需补证", "是", "", "", ""],
        ["Q2", "可回答", "否", "是", "", ""],
        ["Q2", "需追问", "", "未审", "", ""],
        ["Q2", "未知操作", "", "", "", ""],
        ["Q2", "有争议", "", "", -1, 3],
        ["Q2", "有争议", "", "", "nan", 3],
        ["Q2", "有争议", "", "", 2, ""],
    ],
)
def test_reject_inconsistent_rows(tmp_path, row):
    with pytest.raises(ValueError):
        score(tmp_path, [["Q1", "可回答", "是", "", "", ""], row])
