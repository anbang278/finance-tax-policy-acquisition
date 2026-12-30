"""从脱敏试点记录汇总复核结果与人工用时。仅输出总数，不打印题号、问题或业务事实。"""

import argparse
import csv
import json
import math
from pathlib import Path
from statistics import median

COLUMNS = ("题号", "预期动作", "一次复核可采纳", "错误肯定", "人工分钟", "辅助分钟")
ACTIONS = {"可回答", "需补证", "需追问", "有争议"}


def minutes(value):
    amount = float(value)
    if not math.isfinite(amount) or amount < 0:
        raise ValueError("分钟数须为有限非负数")
    return amount


def summarize(path: Path, maintenance=0):
    maintenance = minutes(maintenance)
    seen = set()
    decisions, flags, baseline, assisted = [], [], [], []
    with path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        fields = reader.fieldnames or []
        if len(set(fields)) != len(fields) or not set(COLUMNS).issubset(fields):
            raise ValueError("请使用试点模板列名，列名不得重复")
        for number, row in enumerate(reader, 2):
            if None in row or None in row.values():
                raise ValueError(f"第 {number} 行列数错误")
            key, action, decision, flag, before, after = (row[k].strip() for k in COLUMNS)
            if not key or key in seen or (action and action not in ACTIONS):
                raise ValueError(f"第 {number} 行题号缺失、重复或预期动作无效")
            seen.add(key)
            if (
                (decision and (action != "可回答" or decision not in ("是", "否")))
                or (flag and (action not in ACTIONS - {"可回答"} or flag not in ("是", "否")))
                or bool(before) != bool(after)
            ):
                raise ValueError(f"第 {number} 行的复核结果与预期动作不符，或两次用时未成对")
            if action == "可回答":
                decisions.append(decision)
            elif action:
                flags.append(flag)
            if before:
                baseline.append(minutes(before))
                assisted.append(minutes(after))
    accepted = decisions.count("是")
    return {
        "total": len(seen),
        "uncategorized": len(seen) - len(decisions) - len(flags),
        "adoption": {
            "eligible": len(decisions),
            "reviewed": sum(map(bool, decisions)),
            "accepted": accepted,
            "rate": accepted / len(decisions) if decisions and all(decisions) else None,
        },
        "false_affirmation": {
            "eligible": len(flags),
            "reviewed": sum(map(bool, flags)),
            "count": flags.count("是") if any(flags) else None,
        },
        "time": {
            "paired": len(baseline),
            "baseline_median": median(baseline) if baseline else None,
            "assisted_median": median(assisted) if assisted else None,
            "maintenance_minutes": maintenance,
            "net_minutes": sum(baseline) - sum(assisted) - maintenance if baseline else None,
        },
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv", type=Path, help="以 UTF-8 保存的试点表")
    parser.add_argument("--maintenance-minutes", type=minutes, default=0, help="本批分摊的维护用时")
    args = parser.parse_args()
    print(json.dumps(summarize(args.csv, args.maintenance_minutes), ensure_ascii=False, indent=2))
