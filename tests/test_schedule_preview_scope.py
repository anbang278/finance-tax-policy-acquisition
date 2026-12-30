"""Verify CLI persistent schedule preview matches actual scheduler scope without creating tasks."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from ftr.cli import parser, run
from ftr.config import RuntimeSettings, SchedulerSettings
from ftr.management import Command, effective_plan, enqueue, process_commands
from ftr.repository import Repository
from ftr.runtime import data_lock
from ftr.scheduler import Scheduler, save_state
from ftr.scheduler import preview as real_preview
from ftr.sources import load_sources

FROZEN_NOW = datetime(2026, 11, 12, 1, 0, tzinfo=UTC)
THIRD = next(s for s in load_sources().sources if s not in ("mof", "chinatax"))
PREVIEW_KEYS = (
    "sources",
    "scope",
    "settings",
    "next_run_at",
    "next_window",
    "startup_window",
    "upcoming",
)


@pytest.fixture(autouse=True)
def freeze_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "ftr.scheduler.preview", lambda cfg, now=None: real_preview(cfg, now or FROZEN_NOW)
    )


def _apply(root: Path, action: str, payload: dict | None = None, rev: int = 0) -> None:
    if not (root / "database.sqlite3").exists():
        with closing(Repository(root)):
            pass
    enqueue(
        root, Command(id=uuid4().hex, action=action, expected_revision=rev, payload=payload or {})
    )
    process_commands(RuntimeSettings(data_dir=root))


def _v2(sources: list[str], *, enabled: bool = False, **kw) -> dict:
    return {
        "schema_version": "2",
        "settings": SchedulerSettings(enabled=enabled, **kw).model_dump(mode="json"),
        "scope": {"source_ids": sources},
    }


def _assert_preview(root: Path, sources: list[str], *, enabled: bool) -> dict:
    db = root / "database.sqlite3"
    before = db.read_bytes() if db.exists() else None
    views = [
        run(parser().parse_args(["--data-dir", str(root), "scheduler", "preview", *extra]))
        for extra in ((), ("--view", "full"), ("--view", "summary"))
    ]
    for resp in views:
        assert resp.status == "COMPLETED"
        assert resp.data["sources"] == sources and resp.data["scope"] == {"source_ids": sources}
        assert resp.data["settings"]["enabled"] is enabled
        assert (resp.data["next_run_at"] is not None) is enabled and len(resp.data["upcoming"]) == 4
    assert all(views[1].data[k] == views[2].data[k] for k in PREVIEW_KEYS)
    if before is None:
        assert not root.exists()
    else:
        assert db.read_bytes() == before
        with closing(Repository(root, readonly=True)) as repo:
            assert repo.db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
    return views[1].data


def _selected(
    root: Path, monkeypatch: pytest.MonkeyPatch, *, rounds: int = 1, ticks: int = 12
) -> list[str]:
    seen: list[str] = []

    def stub_batch(self, repo: Repository, source: str, state: dict, now: datetime) -> None:
        seen.append(source)
        if rounds == 1:
            state["pending_window"] = None
            save_state(repo.db, source, state)

    monkeypatch.setattr(Scheduler, "_batch", stub_batch)
    cfg = RuntimeSettings(data_dir=root, update_check={"enabled": False})
    for step in range(ticks):
        if Scheduler(cfg).tick(FROZEN_NOW + timedelta(seconds=step))["state"] in (
            "DISABLED",
            "IDLE",
        ):
            break
    return seen


def test_preview_absent_root_defaults_disabled_without_creating_directory(tmp_path):
    absent = tmp_path / "absent"
    _assert_preview(absent, ["mof", "chinatax"], enabled=False)
    assert effective_plan(absent)["scope"]["source_ids"] == ["mof", "chinatax"]
    assert not absent.exists()


@pytest.mark.parametrize(
    "sources,enabled",
    [
        (["mof"], False),
        (["mof"], True),
        ([THIRD], True),
        (["mof", "chinatax", THIRD], False),
        (["mof", "chinatax", THIRD], True),
    ],
)
def test_preview_persisted_scope_matches_actual_selection(tmp_path, monkeypatch, sources, enabled):
    _apply(tmp_path, "plan.save", _v2(sources, enabled=enabled, times=["09:30"], lookback_days=14))
    assert effective_plan(tmp_path)["scope"]["source_ids"] == sources
    full = _assert_preview(tmp_path, sources, enabled=enabled)
    assert full["settings"]["times"] == ["09:30"] and full["settings"]["lookback_days"] == 14
    if not enabled:
        before = (tmp_path / "database.sqlite3").read_bytes()
        assert (
            _selected(tmp_path, monkeypatch) == []
            and (tmp_path / "database.sqlite3").read_bytes() == before
        )
        _apply(tmp_path, "plan.enable", rev=1)
        _assert_preview(tmp_path, sources, enabled=True)
    rounds = 2 if len(sources) == 3 else 1
    assert (
        _selected(tmp_path, monkeypatch, rounds=rounds, ticks=len(sources) * rounds)
        == sources * rounds
    )


def test_preview_narrowing_three_sources_to_one_aligns_with_selection(tmp_path, monkeypatch):
    _apply(tmp_path, "plan.save", _v2(["mof", "chinatax", THIRD], enabled=True))
    assert _selected(tmp_path, monkeypatch, rounds=2, ticks=3) == ["mof", "chinatax", THIRD]
    _apply(tmp_path, "plan.save", _v2([THIRD], enabled=True), rev=1)
    _assert_preview(tmp_path, [THIRD], enabled=True)
    assert _selected(tmp_path, monkeypatch, rounds=1, ticks=4) == [THIRD]


def test_preview_legacy_flat_plans_and_old_schema_are_readonly_and_consistent(
    tmp_path, monkeypatch
):
    # Pre-v7 table without scope_json column: readonly, unmigrated, legacy two-source scope.
    old_root = tmp_path / "v6"
    with closing(Repository(old_root)):
        pass
    with sqlite3.connect(old_root / "database.sqlite3") as db:
        db.execute("DROP TABLE managed_plan")
        db.execute(
            "CREATE TABLE managed_plan(id INTEGER PRIMARY KEY CHECK(id=1),"
            "revision INTEGER NOT NULL,applied_revision INTEGER NOT NULL,settings_json TEXT NOT NULL)"
        )
        db.execute(
            "INSERT INTO managed_plan VALUES(1,1,1,?)",
            (
                SchedulerSettings(
                    enabled=False, times=["08:30"], lookback_days=10
                ).model_dump_json(),
            ),
        )
        db.execute("PRAGMA user_version=6")
        db.commit()
    full = _assert_preview(old_root, ["mof", "chinatax"], enabled=False)
    assert full["settings"]["times"] == ["08:30"] and full["settings"]["lookback_days"] == 10
    with closing(Repository(old_root, readonly=True)) as repo:
        assert repo.db.execute("PRAGMA user_version").fetchone()[0] == 6

    # Empty scope_json row falls back to legacy two sources.
    empty_root = tmp_path / "empty_scope"
    with closing(Repository(empty_root)) as repo:
        repo.db.execute(
            "INSERT INTO managed_plan(id,revision,applied_revision,settings_json,scope_json) VALUES(1,1,1,?,'')",
            (SchedulerSettings(enabled=True, times=["10:00"]).model_dump_json(),),
        )
        repo.db.commit()
    _assert_preview(empty_root, ["mof", "chinatax"], enabled=True)
    assert _selected(empty_root, monkeypatch) == ["mof", "chinatax"]

    # Legacy flat payload defaults to two sources on fresh store and retains scope on scoped store.
    flat_root = tmp_path / "flat"
    _apply(
        flat_root,
        "plan.save",
        SchedulerSettings(enabled=True, times=["10:15"]).model_dump(mode="json"),
    )
    _assert_preview(flat_root, ["mof", "chinatax"], enabled=True)
    assert _selected(flat_root, monkeypatch) == ["mof", "chinatax"]

    keep_root = tmp_path / "keep"
    _apply(keep_root, "plan.save", _v2(["mof"], enabled=False, times=["09:00"]))
    _apply(
        keep_root,
        "plan.save",
        SchedulerSettings(enabled=True, times=["11:30"]).model_dump(mode="json"),
        rev=1,
    )
    assert _assert_preview(keep_root, ["mof"], enabled=True)["settings"]["times"] == ["11:30"]
    assert _selected(keep_root, monkeypatch) == ["mof"]


def test_preview_under_data_lock_and_with_unapplied_queued_plan(tmp_path):
    _apply(tmp_path, "plan.save", _v2(["mof"], enabled=False))
    enqueue(
        tmp_path,
        Command(
            id=uuid4().hex,
            action="plan.save",
            expected_revision=1,
            payload=_v2(["chinatax"], enabled=True),
        ),
    )
    with data_lock(tmp_path):
        _assert_preview(tmp_path, ["mof"], enabled=False)
    queued = next((tmp_path / "commands").glob("*.json"))
    assert json.loads(queued.read_text(encoding="utf-8"))["command"]["action"] == "plan.save"
