"""Offline view measurements and controlled scheduling in a temporary data directory."""

from __future__ import annotations

import argparse
import json
import sqlite3
import tempfile
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

from ftr.config import RuntimeSettings
from ftr.diagnostics import task_report
from ftr.models import OperationResponse
from ftr.repository import Repository
from ftr.scheduler import Scheduler, status
from ftr.sources import catalog_entries
from ftr.summary import report_summary, scheduler_status_summary, source_summary


def characters(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def comparison(full, summary):
    return {
        "full_characters": full,
        "summary_characters": summary,
        "reduction_percent": round(100 * (1 - summary / full), 2) if full else None,
    }


class ControlledCollector:
    """Three persistent outcomes per task: budget stop, transient failure, completion."""

    def __init__(self, root, settings, **kwargs):
        self.repo = Repository(root)

    def resume(self, task_id):
        task = self.repo.task(task_id)
        source = json.loads(task["request_json"])["source_ids"][0]
        step = self.repo.db.execute(
            "SELECT count(*) FROM audit WHERE task_id=? AND event='controlled_batch'", (task_id,)
        ).fetchone()[0]
        stops = []
        if step == 0:
            self.repo.db.execute(
                "UPDATE source_runs SET pages_count=pages_count+1 WHERE task_id=?", (task_id,)
            )
            self.repo.db.commit()
            stops = ["BUDGET_REACHED"]
        elif step == 1:
            self.repo.add_failure(
                task_id,
                source,
                "TRANSIENT_NETWORK",
                {"stage": "discover", "message": "受控 HTTP 503"},
            )
            stops = ["SOURCE_FAILURE"]
        else:
            self.repo.db.execute(
                "UPDATE source_runs SET discovery_done=1 WHERE task_id=?", (task_id,)
            )
            self.repo.db.commit()
            self.repo.resolve_failures(task_id, source, "discover", None)
        state = "PARTIAL" if step < 2 else "COMPLETED_EMPTY"
        self.repo.set_task_state(task_id, state)
        self.repo.audit(task_id, "controlled_batch", {"step": step})
        self.repo.audit(task_id, "batch_stopped", {"reasons": stops})
        return OperationResponse(operation="collect", task_id=task_id, status=state)

    def close(self):
        self.repo.close()


def controlled_schedule(root):
    settings = RuntimeSettings(data_dir=root, scheduler={"enabled": True})
    start = datetime(2026, 6, 30, 1, tzinfo=UTC)
    results = []
    scheduler = Scheduler(settings, collector_factory=ControlledCollector)
    # Morning, evening, and catch-up after a week offline. Recreate the scheduler mid-window.
    for hour in (0, 9, 7 * 24):
        for index in range(6):
            if index == 3:
                scheduler = Scheduler(settings, collector_factory=ControlledCollector)
            results.append(scheduler.tick(start + timedelta(hours=hour, minutes=10 * index)))
    full = status(root, settings.scheduler, start + timedelta(days=7, hours=1))
    summary = scheduler_status_summary(full, 1, 100)
    with closing(Repository(root, readonly=True)) as repo:
        tasks = [row[0] for row in repo.db.execute("SELECT id FROM tasks")]
        requests = [json.loads(repo.task(task)["request_json"]) for task in tasks]
        # UUID order is unrelated to the scheduled windows. The two sources can
        # also have different watermarks, so report the earliest catch-up date.
        last_day = max(r["date_to"] for r in requests)
        catchup_start = min(r["date_from"] for r in requests if r["date_to"] == last_day)
        reports = [task_report(repo.db, task) for task in tasks]
        failures = repo.db.execute("SELECT count(*) FROM failures").fetchone()[0]
    return {
        "collector": "controlled persistent outcomes; no HTTP, browser or model executor",
        "batch_count": sum(r["state"] == "BATCH_FINISHED" for r in results),
        "task_count": len(tasks),
        "transient_failures": failures,
        "all_tasks_finished": all(r["state"] == "COMPLETED_EMPTY" for r in reports),
        "catchup_start": catchup_start,
        "agent_resume_requests": 0,
        "model_executor_calls": 0,
        "scheduler_status": comparison(characters(full), characters(summary)),
        "sixty_status_reads": comparison(60 * characters(full), 60 * characters(summary)),
        "reports": comparison(
            sum(map(characters, reports)), sum(characters(report_summary(r)) for r in reports)
        ),
    }


def historical_reports(root):
    full = small = count = 0
    for path in sorted(root.rglob("database.sqlite3")):
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            for task in db.execute("SELECT id FROM tasks"):
                report = task_report(db, task[0])
                count += 1
                full += characters(report)
                small += characters(report_summary(report))
    return {"count": count, **comparison(full, small)}


def benchmark(project, reports_root=None):
    materials = ["AGENTS.md", "RUNTIME.md", "skills/controller/SKILL.md", "skills/setup/SKILL.md"]
    catalog = catalog_entries()
    result = {
        "unit": "Unicode characters of compact UTF-8 JSON; token usage unavailable",
        "runtime_materials": {
            "files": materials,
            "characters": sum(len((project / p).read_text(encoding="utf-8")) for p in materials),
            "previous_reference_characters": 52396,
        },
        "catalog_same_entries": {
            "count": len(catalog),
            **comparison(characters(catalog), characters([source_summary(s) for s in catalog])),
        },
        "host_token_usage": None,
    }
    with tempfile.TemporaryDirectory(prefix="ftr-view-benchmark-") as temp:
        result["controlled_schedule"] = controlled_schedule(Path(temp))
    if reports_root:
        result["historical_reports_readonly"] = historical_reports(reports_root)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reports-root", type=Path, help="可选历史任务目录，仅 mode=ro 读取")
    parser.add_argument("--output", type=Path, help="可选基准 JSON 输出文件")
    args = parser.parse_args()
    result = benchmark(Path(__file__).resolve().parents[1], args.reports_root)
    text = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text, encoding="utf-8")
    print(text, end="")


if __name__ == "__main__":
    main()
