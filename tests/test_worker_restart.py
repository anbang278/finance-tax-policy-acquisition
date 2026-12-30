"""Deterministic worker identity, stop/restart lock-race, and Windows-path tests."""

from __future__ import annotations

import hmac
import json
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any

import portalocker
import pytest

from ftr import worker
from ftr.config import RuntimeSettings, SchedulerSettings
from ftr.management import Command, effective_plan, enqueue, process_commands
from ftr.repository import Repository
from ftr.rules import atomic_json
from ftr.worker import LoopbackControlServer, ensure_worker, identity, public_status, stop_owned


def _disabled_root(root: Path) -> RuntimeSettings:
    root.mkdir(parents=True, exist_ok=True)
    with closing(Repository(root)):
        pass
    cfg = RuntimeSettings(
        data_dir=root, scheduler=SchedulerSettings(enabled=False), update_check={"enabled": False}
    )
    enqueue(
        root,
        Command(
            id="a" * 32,
            action="plan.save",
            payload={
                "schema_version": "2",
                "settings": cfg.scheduler.model_dump(mode="json"),
                "scope": {"source_ids": ["mof"]},
            },
        ),
    )
    process_commands(cfg)
    assert effective_plan(root)["settings"]["enabled"] is False
    return cfg


def _lock_held(root: Path) -> bool:
    try:
        with portalocker.Lock(str(root / ".scheduler.lock"), timeout=0):
            return False
    except portalocker.exceptions.LockException:
        return True


def _same_lock(lock_path: Path, ino_before: int) -> None:
    assert lock_path.exists()
    if ino_before:
        assert lock_path.stat().st_ino == ino_before


def _payload_013(root: Path, instance_id: str) -> dict[str, Any]:
    """Exact 0.1.3 Control.do_GET / do_POST JSON shape."""
    return {
        "pid": os.getpid(),
        "directory": str(root.resolve()),
        "instance_id": instance_id,
        "state": "RUNNING",
        "activity": {"state": "IDLE"},
        "at": datetime.now(UTC).isoformat(),
    }


@contextmanager
def controlled_instance(root: Path, *, keep_open: bool = False):
    """Mutable loopback control server holding a real .scheduler.lock with event gates."""
    resolved = root.resolve()
    token, inst_id = f"secret-{secrets.token_hex(16)}", secrets.token_hex(16)
    ready, stop_req, closed, release, released, abort = (threading.Event() for _ in range(6))
    cfg: dict[str, Any] = {
        "token": token,
        "instance_id": inst_id,
        "stop_requested": stop_req,
        "control_closed": closed,
        "allow_release": release,
        "lock_released": released,
        "reject_auth": False,
        "get_body": None,
        "post_body": None,
        "post_status": 200,
        "post_calls": 0,
    }

    def render(override: Any) -> bytes:
        base = _payload_013(resolved, inst_id)
        body = base if override is None else (override(base) if callable(override) else override)
        return json.dumps(body).encode()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def _authed(self) -> bool:
            return (
                not cfg["reject_auth"]
                and self.path == "/control"
                and hmac.compare_digest(self.headers.get("X-FTR-Token", ""), token)
            )

        def _send(self, raw: bytes) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if not self._authed():
                self.send_error(403)
                return
            self._send(render(cfg["get_body"]))

        def do_POST(self):
            cfg["post_calls"] += 1
            if not self._authed():
                self.send_error(403)
                return
            if cfg["post_status"] != 200:
                self.send_error(cfg["post_status"])
                return
            if cfg["post_body"] is None:
                stop_req.set()
            self._send(render(cfg["post_body"]))

    def serve() -> None:
        with portalocker.Lock(str(resolved / ".scheduler.lock"), timeout=0):
            srv = LoopbackControlServer(("127.0.0.1", 0), Handler)
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            atomic_json(
                resolved / ".worker.json",
                {
                    "token": token,
                    "instance_id": inst_id,
                    "pid": os.getpid(),
                    "directory": str(resolved),
                    "port": srv.server_port,
                },
            )
            ready.set()

            def close_srv() -> None:
                if not closed.is_set():
                    srv.shutdown()
                    srv.server_close()
                    t.join(timeout=2)
                    closed.set()

            try:
                while not stop_req.is_set() and not abort.is_set():
                    stop_req.wait(0.02)
                if not keep_open:
                    close_srv()
                release.wait(timeout=10)
            finally:
                close_srv()
        released.set()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    assert ready.wait(timeout=5)
    try:
        yield cfg
    finally:
        abort.set()
        release.set()
        thread.join(timeout=5)
        assert released.is_set()


def _async_stop(root: Path) -> tuple[threading.Thread, threading.Event, dict[str, Any]]:
    done, outcome = threading.Event(), {}

    def target() -> None:
        try:
            outcome["value"] = stop_owned(root)
        except BaseException as exc:  # noqa: BLE001
            outcome["error"] = exc
        finally:
            done.set()

    t = threading.Thread(target=target, daemon=True)
    t.start()
    return t, done, outcome


def test_identity_public_status_and_013_control_compatibility(tmp_path, monkeypatch):
    # Include non-ASCII and space in root path to exercise UTF-8 state reading across OSes.
    root = tmp_path / "财税 数据"
    _disabled_root(root)
    with controlled_instance(root) as inst:
        ident = identity(root)
        assert ident is not None and ident["instance_id"] == inst["instance_id"]
        assert ident["token"] == inst["token"] and ident["state"] == "RUNNING" and "at" in ident
        pub = public_status(root)
        assert set(pub) == set(worker.PUBLIC_KEYS) and "token" not in pub and "port" not in pub
        inst["allow_release"].set()
        assert stop_owned(root) is True
        assert identity(root) is None and not _lock_held(root)

    monkeypatch.setattr(
        worker,
        "identity",
        lambda r: {**_payload_013(r, "i"), "token": "s", "port": 9999, "extra": "leak"},
    )
    pub = public_status(root)
    assert set(pub) == set(worker.PUBLIC_KEYS) and not ({"token", "port", "extra"} & set(pub))


def test_identity_rejects_malformed_state_without_http(tmp_path, monkeypatch):
    base: dict[str, Any] = {
        "token": "valid-token",
        "instance_id": "inst-1",
        "pid": os.getpid(),
        "directory": str(tmp_path.resolve()),
        "port": 43210,
    }
    bad_fields = [
        ("instance_id", ""),
        ("instance_id", "   "),
        ("instance_id", 123),
        ("pid", 0),
        ("pid", -5),
        ("pid", True),
        ("pid", "123"),
        ("token", ""),
        ("token", "   "),
        ("port", True),
        ("port", 70000),
        ("directory", str(Path("/wrong/dir"))),
        ("extra", "forged"),
    ]
    cases: list[Any] = [
        [],
        "text",
        *({k: v for k, v in base.items() if k != drop} for drop in ("instance_id", "pid", "token")),
        *({**base, k: v} for k, v in bad_fields),
    ]
    monkeypatch.setattr(
        worker.httpx, "Client", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no http"))
    )
    for state in cases:
        (tmp_path / ".worker.json").write_text(json.dumps(state), encoding="utf-8")
        assert identity(tmp_path) is None and public_status(tmp_path)["state"] == "STOPPED"
        assert stop_owned(tmp_path, timeout=0.1) is False


def test_forged_get_and_post_responses_cannot_hijack_echo_or_leak_token(tmp_path):
    _disabled_root(tmp_path)
    decoy_hits: list[str] = []

    class Decoy(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            decoy_hits.append(self.headers.get("X-FTR-Token", ""))
            self.send_response(200)
            self.end_headers()

    decoy = LoopbackControlServer(("127.0.0.1", 0), Decoy)
    dt = threading.Thread(target=decoy.serve_forever, daemon=True)
    dt.start()
    try:
        with controlled_instance(tmp_path) as inst:
            bad_fields = [
                ("instance_id", ""),
                ("instance_id", "wrong"),
                ("pid", 0),
                ("pid", -1),
                ("pid", True),
                ("state", "STOPPED"),
                ("activity", "bad"),
                ("at", ""),
                ("extra", "forged"),
                ("token", "override"),
                ("port", decoy.server_port),
            ]
            bad_gets: list[Any] = [
                [],
                "ok",
                lambda p: {k: v for k, v in p.items() if k != "instance_id"},
                *(lambda p, k=k, v=v: {**p, k: v} for k, v in bad_fields),
                lambda p: {**p, "port": decoy.server_port, "token": "override"},
            ]
            for body in bad_gets:
                inst["get_body"] = body
                assert identity(tmp_path) is None
                pub = public_status(tmp_path)
                assert pub["state"] == "STOPPED" and "extra" not in pub
                assert stop_owned(tmp_path, timeout=0.1) is False
            inst["reject_auth"] = True
            assert identity(tmp_path) is None and stop_owned(tmp_path, timeout=0.1) is False
            assert inst["post_calls"] == 0 and decoy_hits == []

            inst["reject_auth"], inst["get_body"] = False, None
            bad_posts: list[tuple[int, Any]] = [
                (403, None),
                (200, []),
                (200, lambda p: {**p, "instance_id": "tampered"}),
                (200, lambda p: {**p, "port": decoy.server_port}),
                (200, lambda p: {**p, "extra": "forged"}),
            ]
            for code, body in bad_posts:
                inst["post_status"], inst["post_body"] = code, body
                with pytest.raises((RuntimeError, ValueError)) as exc:
                    stop_owned(tmp_path, timeout=0.1)
                assert inst["token"] not in str(exc.value) and inst["token"] not in repr(exc.value)
                assert _lock_held(tmp_path)
            assert decoy_hits == []
    finally:
        decoy.shutdown()
        decoy.server_close()
        dt.join(timeout=2)


def test_stop_owned_waits_for_delayed_lock_release_after_identity_vanishes(tmp_path, monkeypatch):
    settings = _disabled_root(tmp_path)
    saw_locked, probes, real_released = threading.Event(), 0, worker._scheduler_lock_released

    with controlled_instance(tmp_path) as inst:

        def observed(root: Path) -> bool:
            nonlocal probes
            free = real_released(root)
            if inst["control_closed"].is_set() and not free:
                probes += 1
                if probes >= 2:
                    saw_locked.set()
            return free

        monkeypatch.setattr(worker, "_scheduler_lock_released", observed)
        stopper, done, outcome = _async_stop(tmp_path)
        try:
            assert inst["control_closed"].wait(timeout=3.0)
            assert identity(tmp_path) is None and _lock_held(tmp_path)
            assert saw_locked.wait(timeout=3.0) and not done.is_set()
            inst["allow_release"].set()
            assert inst["lock_released"].wait(timeout=3.0) and done.wait(timeout=3.0)
            assert "error" not in outcome and outcome["value"] is True
            assert (tmp_path / ".scheduler.lock").exists() and not _lock_held(tmp_path)
        finally:
            inst["allow_release"].set()
            stopper.join(timeout=3.0)

    try:
        assert ensure_worker(settings)["instance_id"] != inst["instance_id"]
    finally:
        stop_owned(tmp_path)


@pytest.mark.parametrize("keep_open", [False, True])
def test_stop_owned_times_out_without_deleting_lock_or_leaking_token(tmp_path, keep_open):
    _disabled_root(tmp_path)
    with controlled_instance(tmp_path, keep_open=keep_open) as inst:
        lock_path = tmp_path / ".scheduler.lock"
        ino_before, started = lock_path.stat().st_ino, time.monotonic()
        with pytest.raises(TimeoutError) as exc:
            stop_owned(tmp_path, timeout=0.2)
        assert time.monotonic() - started < 2.5 and inst["stop_requested"].is_set()
        if not keep_open:
            assert inst["control_closed"].wait(timeout=2.0) and identity(tmp_path) is None
        assert inst["token"] not in str(exc.value) and inst["token"] not in repr(exc.value)
        _same_lock(lock_path, ino_before)
        assert _lock_held(tmp_path)


def test_stop_owned_refuses_independent_lock_and_unrelated_pid(tmp_path):
    settings = _disabled_root(tmp_path)
    unrelated = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()"],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    lock_path = tmp_path / ".scheduler.lock"
    try:
        with portalocker.Lock(str(lock_path), timeout=0):
            ino_before = lock_path.stat().st_ino
            assert stop_owned(tmp_path, timeout=0.1) is False
            _same_lock(lock_path, ino_before)
            with pytest.raises(ValueError, match="独立调度器"):
                ensure_worker(settings)
            assert not (tmp_path / ".worker.json").exists()

            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                unused_port = probe.getsockname()[1]
            atomic_json(
                tmp_path / ".worker.json",
                {
                    "token": "stale-token",
                    "instance_id": "forged-inst",
                    "pid": unrelated.pid,
                    "directory": str(tmp_path.resolve()),
                    "port": unused_port,
                },
            )
            assert stop_owned(tmp_path, timeout=0.1) is False
            assert unrelated.poll() is None and _lock_held(tmp_path)
            _same_lock(lock_path, ino_before)
            with pytest.raises(ValueError, match="独立调度器"):
                ensure_worker(settings)
    finally:
        if unrelated.stdin:
            unrelated.stdin.close()
        unrelated.wait(timeout=5)


def test_stop_owned_invalid_timeout_symlinks_and_windows_spawn_path(tmp_path, monkeypatch):
    settings = _disabled_root(tmp_path)
    for bad in (-0.1, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="停止等待时间"):
            stop_owned(tmp_path, timeout=bad)

    monkeypatch.setattr(
        worker, "identity", lambda r, **_kw: {**_payload_013(r, "i"), "token": "s", "port": 1}
    )
    monkeypatch.setattr(Path, "is_symlink", lambda self: self.name == ".scheduler.lock")
    with pytest.raises(ValueError, match="调度锁路径无效"):
        stop_owned(tmp_path, timeout=0.1)
    monkeypatch.undo()

    captured: dict[str, Any] = {}
    monkeypatch.setattr(worker.sys, "platform", "win32")
    monkeypatch.setattr(worker.subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200, raising=False)
    monkeypatch.setattr(
        worker.subprocess,
        "Popen",
        lambda argv, **kw: (
            captured.update(argv=argv, kw=kw),
            type("P", (), {"poll": lambda _: 1})(),
        )[1],
    )
    with pytest.raises(ValueError, match="后台启动失败"):
        ensure_worker(settings)
    assert captured["kw"]["creationflags"] == 0x200 and "start_new_session" not in captured["kw"]
    monkeypatch.undo()

    target = tmp_path / "decoy.txt"
    target.write_text("keep", encoding="utf-8")
    try:
        (tmp_path / ".worker.json").symlink_to(target)
    except OSError as exc:
        if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows 当前身份无符号链接创建权限")
        raise
    with pytest.raises(ValueError, match="后台状态路径无效"):
        stop_owned(tmp_path, timeout=0.1)
    assert target.read_text(encoding="utf-8") == "keep"


@pytest.mark.parametrize("gate_stage", ["heartbeat", "after_server_close"])
def test_real_worker_delayed_exit_blocks_stop_until_lock_released(tmp_path, gate_stage):
    settings = _disabled_root(tmp_path)
    token, instance = secrets.token_hex(32), secrets.token_hex(16)
    driver = (
        "import sys; from ftr.config import RuntimeSettings; import ftr.worker as w\n"
        "cfg, stage = RuntimeSettings.model_validate_json(sys.argv[1]), sys.argv[4]\n"
        "oa, oc = w.atomic_json, w._clear_owned_state\n"
        "def ga(p, v):\n"
        " if stage=='heartbeat' and p.name=='.scheduler-heartbeat.json' and v.get('running') is False:\n"
        "  print('GATED', flush=True); sys.stdin.readline()\n"
        " return oa(p, v)\n"
        "def gc(r, i):\n"
        " oc(r, i)\n"
        " if stage=='after_server_close': print('GATED', flush=True); sys.stdin.readline()\n"
        "w.atomic_json, w._clear_owned_state = ga, gc\n"
        "w.run(cfg, sys.argv[2], sys.argv[3])\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", driver, settings.model_dump_json(), token, instance, gate_stage],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    gated = threading.Event()
    reader = threading.Thread(
        target=lambda: any(
            gated.set() or True for line in (proc.stdout or ()) if line.strip() == "GATED"
        ),
        daemon=True,
    )
    stopper: threading.Thread | None = None
    try:
        reader.start()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            found = identity(tmp_path)
            if found and found["instance_id"] == instance:
                break
            assert proc.poll() is None, proc.stderr.read() if proc.stderr else ""
            time.sleep(0.02)
        else:
            pytest.fail("controlled real worker did not become ready")

        stopper, done, outcome = _async_stop(tmp_path)
        assert gated.wait(timeout=5.0), f"gate not reached; outcome={outcome}"
        if gate_stage == "after_server_close":
            assert identity(tmp_path) is None
        assert _lock_held(tmp_path) and not done.is_set()

        assert proc.stdin is not None
        proc.stdin.write("go\n")
        proc.stdin.flush()
        assert done.wait(timeout=5.0)
        assert "error" not in outcome and outcome["value"] is True
        assert identity(tmp_path) is None and not _lock_held(tmp_path)
        hb = json.loads((tmp_path / ".scheduler-heartbeat.json").read_text(encoding="utf-8"))
        assert hb["running"] is False and ensure_worker(settings)["instance_id"] != instance
    finally:
        if proc.stdin and not proc.stdin.closed:
            try:
                if proc.poll() is None:
                    proc.stdin.write("go\n")
                    proc.stdin.flush()
                proc.stdin.close()
            except OSError:
                pass
        if proc.poll() is None:
            proc.terminate()
        proc.wait(timeout=5)
        reader.join(timeout=2.0)
        if stopper is not None:
            stopper.join(timeout=3.0)
        stop_owned(tmp_path)


def test_rapid_consecutive_restarts_with_frozen_disabled_plan(tmp_path):
    settings = _disabled_root(tmp_path)
    seen_ids, seen_tokens = set(), set()
    try:
        for _ in range(5):
            started = ensure_worker(settings)
            assert started["state"] == "RUNNING" and set(started) <= set(worker.PUBLIC_KEYS)
            assert started["instance_id"] not in seen_ids
            seen_ids.add(started["instance_id"])
            raw = (tmp_path / ".worker.json").read_text(encoding="utf-8")
            seen_tokens.add(json.loads(raw)["token"])
            assert stop_owned(tmp_path) is True
            assert identity(tmp_path) is None
            assert (tmp_path / ".scheduler.lock").exists() and not _lock_held(tmp_path)
    finally:
        stop_owned(tmp_path)

    with closing(Repository(tmp_path, readonly=True)) as repo:
        assert repo.db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
    log_text = (tmp_path / ".worker.log").read_text(encoding="utf-8", errors="replace")
    assert all(token not in log_text for token in seen_tokens)
