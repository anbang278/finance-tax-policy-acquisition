"""CLI views preserve collection facts and leave all business storage untouched."""

import json
import runpy
from contextlib import closing
from datetime import date
from itertools import pairwise
from pathlib import Path

import pytest
from test_scheduler import ControlledCollector, Scheduler, at, settings, status
from test_usability_upgrade import queued

from ftr.cli import parser, run
from ftr.config import RuntimeSettings, load_settings
from ftr.diagnostics import task_report
from ftr.models import DiscoveredRef, TaskRequest
from ftr.network import BoundedClient, TransientFailure
from ftr.repository import Repository
from ftr.runtime import data_lock
from ftr.summary import report_summary, scheduler_event, scheduler_status_summary


def invoke(root, *args):
    return run(parser().parse_args(["--data-dir", str(root), *args]))


def test_catalog_summary_filter_and_pagination_are_readonly(tmp_path):
    root = tmp_path / "absent"
    full = invoke(root, "sources", "--ids", "mof", "chinatax")
    summary = invoke(
        root, "sources", "--ids", "mof", "chinatax", "--view", "summary", "--page-size", "1"
    )
    assert len(full.data["items"]) == summary.data["total"] == 2
    assert summary.data["omitted_count"] == 1
    assert "profile" not in summary.data["items"][0]
    assert "listing_date_kind" in summary.data["items"][0]
    second = invoke(
        root,
        "sources",
        "--ids",
        "mof",
        "chinatax",
        "--view",
        "summary",
        "--page-size",
        "1",
        "--page",
        "2",
    )
    assert second.data["items"][0]["source_id"] != summary.data["items"][0]["source_id"]
    assert not root.exists()
    with pytest.raises(ValueError, match="不存在"):
        invoke(root, "sources", "--ids", "no_such_source")


@pytest.mark.parametrize(
    "command",
    [
        ["sources", "--view", "summary", "--page", "0"],
        ["scheduler", "status", "--view", "summary", "--page-size", "101"],
    ],
)
def test_bad_view_pagination_does_not_create_storage(tmp_path, command):
    root = tmp_path / "absent"
    with pytest.raises(ValueError, match="分页"):
        invoke(root, *command)
    assert not root.exists()


def test_preview_summary_has_budget_but_is_not_a_request_file(tmp_path):
    root = tmp_path / "absent"
    args = [
        "collect",
        "--sources",
        "mof",
        "--date-from",
        "2026-09-01",
        "--date-to",
        "2026-09-30",
        "--preview",
    ]
    full = invoke(root, *args)
    summary = invoke(root, *args, "--view", "summary")
    assert summary.status == full.status == "PREVIEW"
    assert summary.data["budget"] == full.data["budget"]
    assert summary.data["request_summary"]["source_ids"] == ["mof"]
    assert summary.data["request_file_compatible"] is False
    assert "request" not in summary.data
    assert not root.exists()


@pytest.mark.parametrize("legacy", [False, True])
def test_summary_queries_under_writer_lock_preserve_old_and_current_db(tmp_path, legacy):
    c, task, _ = queued(tmp_path, attachment=False)
    if legacy:
        c.repo.db.execute("PRAGMA user_version=0")
        c.repo.db.commit()
    c.close()
    before = (tmp_path / "database.sqlite3").read_bytes()
    with data_lock(tmp_path):
        full = invoke(tmp_path, "task", "report", "--task", task)
        summary = invoke(tmp_path, "task", "report", "--task", task, "--view", "summary")
        for key in ("completion", "stop_reasons", "unseen_matches", "state"):
            assert summary.data[key] == full.data[key]
        for actual, original in zip(summary.data["sources"], full.data["sources"]):
            assert all(value == original[key] for key, value in actual.items())
        assert "source_snapshot" not in summary.data["request"]
        listed = invoke(tmp_path, "task", "list", "--view", "summary")
        assert listed.data["items"][0]["task_id"] == task
        assert "created_at" in listed.data["items"][0]
        assert "failures" not in listed.data["items"][0]
        state = invoke(tmp_path, "task", "status", "--task", task, "--view", "summary")
        assert state.data["report"]["completion"] == full.data["completion"]
        invoke(tmp_path, "scheduler", "status", "--view", "summary")
    assert (tmp_path / "database.sqlite3").read_bytes() == before


def test_many_missing_and_mixed_failures_keep_totals_and_recovery(tmp_path):
    with closing(Repository(tmp_path)) as repo:
        task = repo.create_task(
            TaskRequest(source_ids=["mof"], date_from=date(2026, 1, 1), date_to=date(2026, 12, 31))
        )
        refs = [
            DiscoveredRef(
                source_id="mof",
                url=f"https://www.mof.gov.cn/{i}.html",
                listing_title=f"资料{i}",
                listing_date_kind="column_date",
                discovered_from="https://www.mof.gov.cn/",
            )
            for i in range(50)
        ]
        repo.save_page(task, "mof", refs, None)
        for i in range(6):
            repo.add_failure(
                task,
                "mof",
                "TRANSIENT_NETWORK",
                {"message": "HTTP 503", "resolved": i == 0, "stage": "detail"},
            )
        repo.add_failure(task, "mof", "UNKNOWN", {"stage": "discover"})
        full = task_report(repo.db, task)
        summary = report_summary(full)
        assert summary["missing_items"]["count"] == 50
        assert summary["missing_items"]["omitted_count"] == 47
        assert summary["failures"]["active_count"] == 6
        assert summary["failures"]["resolved_count"] == 1
        network, unknown = summary["failures"]["groups"]
        assert [network["category"], unknown["category"]] == ["TRANSIENT_NETWORK", "UNKNOWN"]
        # Creation timestamps have second precision. UUID ties must not reorder groups.
        reversed_input = {
            **full,
            "failures": sorted(full["failures"], key=lambda x: x["category"], reverse=True),
        }
        assert report_summary(reversed_input)["failures"] == summary["failures"]
        assert network["count"] == 5 and network["omitted_count"] == 2
        assert network["examples"][0]["next_step"]
        assert unknown["examples"][0]["certainty"] == "insufficient_evidence"
        assert summary["unseen_matches"] == full["unseen_matches"]


def test_summary_keeps_binding_counts_and_compact_unknown_date_examples(tmp_path):
    with closing(Repository(tmp_path)) as repo:
        task = repo.create_task(
            TaskRequest(source_ids=["mof"], date_from=date(2026, 1, 1), date_to=date(2026, 12, 31))
        )
        report = task_report(repo.db, task)
    report["date_unknown_items"] = [
        {
            "source_id": "mof",
            "record_id": str(i),
            "date_basis": "issued_date",
            "title": "冗长标题" * 100,
            "url": "https://www.mof.gov.cn/example",
            "reason": "无法确认区间",
        }
        for i in range(5)
    ]
    source = report["sources"][0]
    source.update(
        date_unknown_documents=5,
        version_bindings={"reused": 5},
        review_at_task={"collected": 5},
        review_current={"validated": 5},
        review={"validated": 5},
    )
    summary = report_summary(report)
    dates = summary["date_unknown_items"]
    assert dates["count"] == 5 and dates["omitted_count"] == 2
    assert dates["examples"] == [
        {"source_id": "mof", "record_id": str(i), "date_basis": "issued_date"} for i in range(3)
    ]
    scheduled = scheduler_status_summary({"sources": [{"report": report}]}, 1, 10)
    nested = scheduled["sources"]["items"][0]["report"]
    assert nested["date_unknown_count"] == 5
    assert nested["sources"] == summary["sources"]
    compact = summary["sources"][0]
    assert compact["review_at_task"] == {"collected": 5}
    assert compact["review"] == source["review_current"]
    assert "review_current" not in compact and "coverage_reason" not in compact
    assert compact["version_bindings"] == {"reused": 5}
    assert compact["date_unknown_documents"] == 5
    assert nested["detail_argv"] == summary["detail_argv"]
    assert report["date_unknown_items"][0]["url"]


def test_real_resume_summary_keeps_unknown_dates_and_waiting_review(tmp_path, monkeypatch, capsys):
    c, task, detail = queued(tmp_path, attachment=False, missing_date=True)
    c.close()
    monkeypatch.setattr("ftr.runtime.check_url", lambda *_: None)
    monkeypatch.setattr(BoundedClient, "get", lambda _, url: (detail, url, "text/html"))
    result = invoke(
        tmp_path,
        "task",
        "resume",
        "--task",
        task,
        "--view",
        "summary",
        "--progress-mode",
        "summary",
    )
    assert result.status == "WAITING_DECISION"
    assert result.data["pending_decisions"] == 1
    assert result.data["report"]["sources"][0]["date_unknown_documents"] == 1
    assert result.data["report"]["completion"]["review"] == "PENDING_OR_LIMITED"
    output = capsys.readouterr()
    assert output.out == ""
    events = [
        json.loads(line.removeprefix("ftr progress "))
        for line in output.err.splitlines()
        if line.startswith("ftr progress ")
    ]
    assert events[0]["event"] == "batch_started"
    assert events[-1]["event"] == "batch_finished"
    assert events[-1]["state"] == result.status
    phases = [e for e in events if e["event"] == "phase_changed"]
    assert all(a != b for a, b in pairwise(phases))


@pytest.mark.parametrize("download_fails", [False, True])
def test_attachment_summary_preserves_download_and_readability_limits(
    tmp_path, monkeypatch, download_fails
):
    c, task, detail = queued(tmp_path, attachment=True)
    c.close()
    monkeypatch.setattr("ftr.runtime.check_url", lambda *_: None)

    def get(_, url):
        if url.endswith(".xls"):
            if download_fails:
                raise TransientFailure("HTTP 503")
            return b"spreadsheet", url, "application/vnd.ms-excel"
        return detail, url, "text/html"

    monkeypatch.setattr(BoundedClient, "get", get)
    small = invoke(
        tmp_path,
        "task",
        "resume",
        "--task",
        task,
        "--view",
        "summary",
        "--progress-mode",
        "summary",
    )
    full = invoke(tmp_path, "task", "report", "--task", task)
    assert small.data["report"]["completion"] == full.data["completion"]
    assert small.data["report"]["completion"]["readability"] == "LIMITED"
    assert small.data["report"]["completion"]["downloads"] == (
        "INCOMPLETE" if download_fails else "COMPLETE"
    )
    assert small.data["report"]["missing_items"]["count"] == len(full.data["missing_items"])
    if download_fails:
        assert small.data["resume_argv"][-4:] == ["--view", "summary", "--progress-mode", "summary"]


def test_task_list_summary_does_not_build_reports(tmp_path, monkeypatch):
    c, task, _ = queued(tmp_path)
    c.close()

    def forbidden(*args):
        pytest.fail("task list summary built a full report")

    monkeypatch.setattr("ftr.cli.task_report", forbidden)
    assert invoke(tmp_path, "task", "list", "--view", "summary").data["items"][0]["task_id"] == task


def test_progress_config_and_failure_deduplication(tmp_path, capsys):
    cfg = load_settings(environ={"FTR_COLLECTION__PROGRESS_MODE": "summary"})
    assert cfg.collection.progress_mode == "summary"
    assert RuntimeSettings().collection.progress_mode == "periodic"
    c, task, _ = queued(tmp_path)
    c.settings = c.settings.model_copy(update={"collection": cfg.collection})
    c.failure_ids = []
    try:
        for _ in range(3):
            c._failure(task, "mof", TransientFailure("HTTP 503"), "detail")
        assert c.repo.db.execute("SELECT count(*) FROM failures").fetchone()[0] == 3
        assert capsys.readouterr().err.count('"event": "failure"') == 1
    finally:
        c.close()


def test_scheduler_summary_pagination_pause_and_event_allowlist(tmp_path):
    ControlledCollector.calls = []
    ControlledCollector.outcomes = {"mof": "restricted"}
    config = settings(tmp_path)
    scheduler = Scheduler(config, collector_factory=ControlledCollector)
    now = at("2026-06-30T01:00:00")
    result = scheduler.tick(now)
    full = status(tmp_path, config.scheduler, now)
    small = scheduler_status_summary(full, 1, 1)
    assert small["state"] == full["state"]
    assert small["source_counts"]["paused"] == 1
    assert small["sources"]["total"] == 2
    filtered = invoke(tmp_path, "scheduler", "status", "--source", "mof", "--view", "summary")
    assert filtered.data["sources"]["items"][0]["paused_reason"] == "ACCESS_RESTRICTED"
    assert "prepared_request" not in json.dumps(filtered.data)
    assert "source_snapshot" not in json.dumps(filtered.data)
    assert "pending_window" not in scheduler_event(result)
    ControlledCollector.outcomes = {}


def test_disabled_scheduler_summary_is_readonly(tmp_path):
    root = tmp_path / "absent"
    for action in ("status", "preview"):
        result = invoke(root, "scheduler", action, "--view", "summary")
        assert result.data["settings"]["enabled"] is False
    assert not root.exists()


def test_scheduler_log_suppresses_repeated_wait_and_preserves_heartbeat(
    tmp_path, monkeypatch, capsys
):
    from ftr.scheduler import run_scheduler

    calls = []

    def tick(self):
        calls.append(1)
        if len(calls) < 3:
            return {"state": "DATA_LOCKED", "next_attempt_at": str(len(calls))}
        self.stop.set()
        return {
            "state": "BATCH_FINISHED",
            "source_id": "mof",
            "pending_window": {"source_snapshot": "private"},
            "last_result": {"status": "PARTIAL"},
        }

    monkeypatch.setattr(Scheduler, "tick", tick)
    assert run_scheduler(settings(tmp_path)) == {"state": "STOPPED"}
    events = [json.loads(line)["scheduler"] for line in capsys.readouterr().err.splitlines()]
    assert [e["state"] for e in events] == ["DATA_LOCKED", "BATCH_FINISHED"]
    assert "source_snapshot" not in json.dumps(events)
    assert json.loads((tmp_path / ".scheduler-heartbeat.json").read_text())["running"] is False


def test_offline_benchmark_runs_multiple_windows_and_restart_without_model_or_network(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("offline collection benchmark invoked network or a model executor")

    monkeypatch.setattr(BoundedClient, "get", forbidden)
    monkeypatch.setattr("ftr.knowledge.processing.execute_next", forbidden)
    # Force the primary-key order to run opposite to the frozen task windows.
    ids = (f"{n:032x}" for n in range(1000, 0, -1))
    monkeypatch.setattr("ftr.repository.new_id", lambda: next(ids))
    script = Path(__file__).resolve().parents[1] / "scripts/benchmark_collection_views.py"
    result = runpy.run_path(str(script))["benchmark"](script.parent.parent)
    schedule = result["controlled_schedule"]
    assert schedule["all_tasks_finished"]
    assert schedule["batch_count"] == 18
    assert schedule["task_count"] == schedule["transient_failures"] == 6
    assert schedule["catchup_start"] == "2026-06-02"
    assert schedule["agent_resume_requests"] == schedule["model_executor_calls"] == 0
    assert result["runtime_materials"]["characters"] <= 8000
    assert result["host_token_usage"] is None
