"""Owned, detached local writer with instance-authenticated control and scheduler lock."""

from __future__ import annotations

import hmac
import json
import math
import os
import secrets
import signal
import socketserver
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import portalocker

from ftr.config import RuntimeSettings
from ftr.management import effective_plan, operations, process_commands
from ftr.rules import atomic_json
from ftr.scheduler import Scheduler

STATE_KEYS = frozenset({"token", "instance_id", "pid", "directory", "port"})
PUBLIC_KEYS = ("pid", "directory", "instance_id", "state", "activity", "at")
CONTROL_KEYS = frozenset(PUBLIC_KEYS)
REQUIRED_CONTROL_KEYS = frozenset({"pid", "directory", "instance_id", "state", "activity"})


class LoopbackControlServer(ThreadingHTTPServer):
    """Bind the fixed numeric loopback address without reverse DNS on startup."""

    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        self.server_name = "127.0.0.1"
        self.server_port = self.server_address[1]


def _nonempty_str(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _positive_int(value: object) -> bool:
    return type(value) is int and value > 0


def _valid_state(state: object, resolved: Path) -> bool:
    return (
        isinstance(state, dict)
        and set(state) == STATE_KEYS
        and type(state["port"]) is int
        and 1 <= state["port"] <= 65535
        and _positive_int(state["pid"])
        and state["directory"] == str(resolved)
        and _nonempty_str(state["token"])
        and _nonempty_str(state["instance_id"])
    )


def _valid_control_response(result: object, state: dict, resolved: Path) -> bool:
    if not isinstance(result, dict):
        return False
    keys = set(result)
    if not (REQUIRED_CONTROL_KEYS <= keys <= CONTROL_KEYS):
        return False
    if "at" in result and not _nonempty_str(result["at"]):
        return False
    return (
        _positive_int(result["pid"])
        and result["pid"] == state["pid"]
        and result["directory"] == str(resolved)
        and result["directory"] == state["directory"]
        and _nonempty_str(result["instance_id"])
        and result["instance_id"] == state["instance_id"]
        and result["state"] == "RUNNING"
        and isinstance(result["activity"], dict)
    )


def _scheduler_lock_path(root: Path) -> Path:
    lock_path = root / ".scheduler.lock"
    if lock_path.is_symlink():
        raise ValueError("调度锁路径无效")
    return lock_path


def _scheduler_lock_released(root: Path) -> bool:
    lock_path = _scheduler_lock_path(root)
    try:
        with portalocker.Lock(str(lock_path), timeout=0):
            return True
    except portalocker.exceptions.LockException:
        return False


def _clear_owned_state(root: Path, instance: str) -> None:
    path = root / ".worker.json"
    try:
        if path.is_symlink():
            return
        saved = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(saved, dict) and saved.get("instance_id") == instance:
            path.unlink(missing_ok=True)
    except (OSError, ValueError):
        pass


def identity(
    root: Path, *, expected_instance: str | None = None, timeout: float = 1.0
) -> dict | None:
    resolved = root.resolve()
    path = resolved / ".worker.json"
    if path.is_symlink():
        raise ValueError("后台状态路径无效")
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        if not _valid_state(state, resolved):
            return None
        if expected_instance is not None and state["instance_id"] != expected_instance:
            return None
        with httpx.Client(trust_env=False, timeout=timeout) as client:
            response = client.get(
                f"http://127.0.0.1:{state['port']}/control", headers={"X-FTR-Token": state["token"]}
            )
            response.raise_for_status()
            result = response.json()
        if not _valid_control_response(result, state, resolved):
            return None
        verified = {
            "token": state["token"],
            "port": state["port"],
            "pid": state["pid"],
            "directory": str(resolved),
            "instance_id": state["instance_id"],
            "state": result["state"],
            "activity": dict(result["activity"]),
        }
        if "at" in result:
            verified["at"] = result["at"]
        return verified
    except (OSError, ValueError, KeyError, httpx.HTTPError):
        return None


def public_status(root: Path) -> dict:
    state = identity(root)
    if state:
        return {key: state[key] for key in PUBLIC_KEYS if key in state}
    return {"state": "STOPPED", "next_step": "本机管理操作会按需启动后台；电脑重启后须重新启动。"}


def ensure_worker(settings: RuntimeSettings) -> dict:
    root = settings.data_dir.resolve()
    if not (root / "database.sqlite3").is_file():
        raise ValueError("资料库不存在，不会自动初始化")
    start_lock = root / ".worker-start.lock"
    if start_lock.is_symlink():
        raise ValueError("后台启动锁路径无效")
    with portalocker.Lock(str(start_lock), timeout=1):
        state = identity(root)
        if state:
            return public_status(root)
        lock_path = _scheduler_lock_path(root)
        try:
            with portalocker.Lock(str(lock_path), timeout=0):
                pass
        except portalocker.exceptions.LockException as exc:
            raise ValueError(
                "已有独立调度器占用；请先明确停止原调度器后再接管，不修改 systemd"
            ) from exc
        token, instance = secrets.token_hex(32), secrets.token_hex(16)
        env = {
            key: value
            for key, value in os.environ.items()
            if key not in ("PYTHONHOME", "PYTHONPATH") and not key.startswith("FTR_")
        }
        env.update(
            FTR_WORKER_TOKEN=token,
            FTR_WORKER_INSTANCE=instance,
            FTR_WORKER_SETTINGS=settings.model_copy(update={"data_dir": root}).model_dump_json(),
        )
        log_path = root / ".worker.log"
        if log_path.is_symlink():
            raise ValueError("后台日志路径无效")
        options = (
            {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
            if sys.platform == "win32"
            else {"start_new_session": True}
        )
        with log_path.open("ab") as log:
            process = subprocess.Popen(
                [sys.executable, "-m", "ftr.worker"],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                **options,
            )
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            state = identity(root, expected_instance=instance)
            if state and state["instance_id"] == instance:
                return public_status(root)
            if process.poll() is not None:
                raise ValueError("后台启动失败；检查后台日志和独立调度器占用")
            time.sleep(0.05)
        # Stop only the spawned handle, never an unverified recorded PID.
        process.terminate()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        raise ValueError("后台握手超时")


def stop_owned(root: Path, *, timeout: float = 10.0) -> bool:
    if not math.isfinite(timeout) or timeout < 0:
        raise ValueError("停止等待时间必须为非负有限数值")
    resolved = root.resolve()
    state = identity(resolved)
    if not state:
        return False
    _scheduler_lock_path(resolved)
    target_instance = state["instance_id"]
    try:
        with httpx.Client(trust_env=False, timeout=2) as client:
            response = client.post(
                f"http://127.0.0.1:{state['port']}/control",
                headers={"X-FTR-Token": state["token"]},
            )
            response.raise_for_status()
            acked = response.json()
    except (httpx.HTTPError, ValueError):
        raise RuntimeError("后台停止请求失败") from None
    if not _valid_control_response(acked, state, resolved):
        raise ValueError("后台实例身份不匹配")

    deadline = time.monotonic() + timeout
    identity_gone = False
    while True:
        remaining = deadline - time.monotonic()
        if not identity_gone:
            probe_timeout = max(0.05, min(1.0, remaining)) if remaining > 0 else 0.05
            current = identity(resolved, expected_instance=target_instance, timeout=probe_timeout)
            if current is None:
                identity_gone = True
        if identity_gone and _scheduler_lock_released(resolved):
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("后台已请求停止，但调度锁尚未在期限内释放；请稍后重查状态")
        time.sleep(min(0.02, remaining))


def recover_record(repo, settings, record_id, stop):
    from ftr.runtime import Collector

    collector = Collector(settings.data_dir, settings, stop_event=stop)
    collector.repo.close()
    collector.repo = repo
    try:
        return collector.recover_record(record_id)
    finally:
        # Shared transaction belongs to command processor.
        pass


def run(settings: RuntimeSettings, token: str, instance: str):
    root = settings.data_dir.resolve()
    stop, checkpoint = threading.Event(), threading.Event()
    scheduler = Scheduler(settings, stop_event=checkpoint)
    activity = {"state": "STARTING"}

    class Control(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            if self.path != "/control" or not hmac.compare_digest(
                self.headers.get("X-FTR-Token", ""), token
            ):
                self.send_error(403)
                return
            value = {
                "pid": os.getpid(),
                "directory": str(root),
                "instance_id": instance,
                "state": "RUNNING",
                "activity": activity,
                "at": datetime.now(UTC).isoformat(),
            }
            raw = json.dumps(value).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            if self.path != "/control" or not hmac.compare_digest(
                self.headers.get("X-FTR-Token", ""), token
            ):
                self.send_error(403)
                return
            stop.set()
            checkpoint.set()
            self.do_GET()

    lock_path = _scheduler_lock_path(root)
    with portalocker.Lock(str(lock_path), timeout=0):
        server = LoopbackControlServer(("127.0.0.1", 0), Control)
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        atomic_json(
            root / ".worker.json",
            {
                "token": token,
                "instance_id": instance,
                "pid": os.getpid(),
                "directory": str(root),
                "port": server.server_port,
            },
        )
        os.chmod(root / ".worker.json", 0o600)

        def watch():
            while not stop.wait(0.2):
                if activity.get("state") in ("COLLECTING", "RECOVERING") and any(
                    op["state"] == "QUEUED" and op["id"] != activity.get("operation_id")
                    for op in operations(root, limit=None)
                ):
                    checkpoint.set()
                if stop.is_set():
                    break
                atomic_json(
                    root / ".scheduler-heartbeat.json",
                    {
                        "at": datetime.now(UTC).isoformat(),
                        "running": True,
                        "pid": os.getpid(),
                        "instance_id": instance,
                        "activity": activity,
                        "settings": effective_plan(root, settings.scheduler)["settings"],
                    },
                )

        watch_thread = threading.Thread(target=watch, daemon=True)
        watch_thread.start()

        def shutdown(*_args):
            stop.set()
            checkpoint.set()

        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, shutdown)
        from contextlib import closing

        from ftr.knowledge.processing import execute_next
        from ftr.knowledge.service import Knowledge
        from ftr.repository import Repository
        from ftr.runtime import data_lock

        processing_thread = None
        last_knowledge_scan = time.monotonic()
        # Collectors run outside main thread so they cannot replace worker shutdown handlers.
        try:
            while not stop.is_set():
                checkpoint.clear()
                try:
                    activity.update(state="APPLYING_COMMANDS")
                    process_commands(
                        settings,
                        on_operation=lambda operation_id, action: activity.update(
                            operation_id=operation_id,
                            state="RECOVERING"
                            if action == "review.recover"
                            else "APPLYING_COMMANDS",
                        ),
                        recover=lambda repo, rid: recover_record(repo, settings, rid, checkpoint),
                    )
                    if stop.is_set():
                        break
                    if time.monotonic() - last_knowledge_scan > 30:
                        with data_lock(root), closing(Repository(root)) as knowledge_repo:
                            Knowledge(knowledge_repo).scan()
                        last_knowledge_scan = time.monotonic()
                    if processing_thread is None or not processing_thread.is_alive():

                        def process_model():
                            try:
                                execute_next(settings, stop=stop)
                            except Exception:  # noqa: BLE001 - keep background failure observable
                                activity["processing_error"] = (
                                    "后台知识加工异常；检查任务后显式重试"
                                )

                        processing_thread = threading.Thread(target=process_model, daemon=True)
                        processing_thread.start()
                    activity.update(state="IDLE")
                    result: dict = {}

                    def batch(result=result):
                        try:
                            result.update(scheduler.tick())
                        except Exception:  # noqa: BLE001
                            result.update(
                                state="FAILED", message="后台批次异常；检查任务诊断后处理来源"
                            )

                    thread = threading.Thread(target=batch)
                    thread.start()
                    while thread.is_alive():
                        activity.update(scheduler.activity)
                        thread.join(0.2)
                    activity.update(result)
                except RuntimeError as exc:
                    if "数据目录正由另一宿主使用" not in str(exc):
                        raise
                    activity.update(
                        state="WAITING_LOCK", next_step="等待其他 CLI 释放写锁；不会删除锁文件"
                    )
                    stop.wait(1)
                    continue
                stop.wait(0.5)
        finally:
            stop.set()
            checkpoint.set()
            watch_thread.join(timeout=1)
            atomic_json(
                root / ".scheduler-heartbeat.json",
                {
                    "at": datetime.now(UTC).isoformat(),
                    "running": False,
                    "pid": os.getpid(),
                    "instance_id": instance,
                    "activity": {"state": "STOPPED"},
                },
            )
            server.shutdown()
            server.server_close()
            server_thread.join(timeout=1)
            _clear_owned_state(root, instance)


if __name__ == "__main__":
    config = RuntimeSettings.model_validate_json(os.environ.pop("FTR_WORKER_SETTINGS"))
    run(config, os.environ.pop("FTR_WORKER_TOKEN"), os.environ.pop("FTR_WORKER_INSTANCE"))
