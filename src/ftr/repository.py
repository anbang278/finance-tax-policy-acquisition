from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Literal

from ftr.material_diff import business_material_digest, compare_materials
from ftr.models import (
    DecisionRequest,
    DiscoveredRef,
    DocumentRecord,
    Evidence,
    SemanticDecision,
    TaskRequest,
    digest,
    new_id,
    utc_now,
)

SCHEMA = """
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS tasks (
 id TEXT PRIMARY KEY, request_json TEXT NOT NULL, request_digest TEXT NOT NULL,
 idempotency_key TEXT UNIQUE, state TEXT NOT NULL, pause_requested INTEGER NOT NULL DEFAULT 0,
 cancel_requested INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS source_runs (
 task_id TEXT NOT NULL REFERENCES tasks(id), source_id TEXT NOT NULL,
 next_page INTEGER NOT NULL DEFAULT 1, discovery_done INTEGER NOT NULL DEFAULT 0,
 state TEXT NOT NULL DEFAULT 'CREATED', pages_count INTEGER NOT NULL DEFAULT 0,
 documents_count INTEGER NOT NULL DEFAULT 0, bytes_count INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(task_id, source_id)
);
CREATE TABLE IF NOT EXISTS discovered (
 task_id TEXT NOT NULL REFERENCES tasks(id), source_id TEXT NOT NULL,
 url TEXT NOT NULL, ref_json TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'PENDING',
 error TEXT, PRIMARY KEY(task_id, source_id, url)
);
CREATE TABLE IF NOT EXISTS evidence (
 id TEXT PRIMARY KEY, metadata_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS documents (
 id TEXT PRIMARY KEY, source_id TEXT NOT NULL, canonical_url TEXT NOT NULL,
 source_version INTEGER NOT NULL, extraction_version INTEGER NOT NULL,
 record_json TEXT NOT NULL, raw_sha256 TEXT NOT NULL, body_sha256 TEXT NOT NULL,
 quality_state TEXT NOT NULL, task_id TEXT NOT NULL REFERENCES tasks(id),
 UNIQUE(source_id, canonical_url, source_version, extraction_version)
);
CREATE TABLE IF NOT EXISTS decisions (
 id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id),
 record_id TEXT NOT NULL REFERENCES documents(id), request_json TEXT NOT NULL,
 result_json TEXT, state TEXT NOT NULL DEFAULT 'PENDING'
);
CREATE TABLE IF NOT EXISTS failures (
 id TEXT PRIMARY KEY, task_id TEXT NOT NULL, source_id TEXT NOT NULL,
 category TEXT NOT NULL, details_json TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS audit (
 id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, event TEXT NOT NULL,
 details_json TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""


CURRENT_SCHEMA_VERSION = 8

TASK_BINDINGS_SCHEMA = """
CREATE TABLE IF NOT EXISTS task_document_bindings (
 task_id TEXT NOT NULL REFERENCES tasks(id),
 source_id TEXT NOT NULL,
 canonical_url TEXT NOT NULL,
 record_id TEXT NOT NULL REFERENCES documents(id),
 binding_kind TEXT NOT NULL,
 quality_state_at_bind TEXT,
 bound_at TEXT,
 history_json TEXT NOT NULL DEFAULT '[]',
 details_json TEXT NOT NULL DEFAULT '{}',
 PRIMARY KEY(task_id, source_id, canonical_url)
);
CREATE INDEX IF NOT EXISTS task_document_bindings_record
 ON task_document_bindings(record_id);
PRAGMA user_version=8;
"""

_TASK_RECOVERY_KINDS = ("attachment_recovered", "content_recovered")


def _table_exists(db: sqlite3.Connection, name: str) -> bool:
    return (
        db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
        is not None
    )


def _infer_followup_kind(
    previous: DocumentRecord, current: DocumentRecord, *, raw_changed: bool
) -> str:
    if raw_changed:
        return "content_recovered"
    prev_saved = {
        (att.url, att.evidence_id)
        for att in previous.attachments
        if att.download_state == "saved" and att.evidence_id
    }
    curr_saved = {
        (att.url, att.evidence_id)
        for att in current.attachments
        if att.download_state == "saved" and att.evidence_id
    }
    if curr_saved - prev_saved:
        return "attachment_recovered"
    return "reparsed"


def _recover_legacy_binding(
    db: sqlite3.Connection, task_id: str, source_id: str, canonical_url: str
) -> tuple[sqlite3.Row, list[dict[str, Any]], str] | None:
    """仅从本任务自有证据恢复原始与后续版本；证据不足返回 None，严禁回退全库最新或伪造时间。"""
    own_rows = db.execute(
        "SELECT * FROM documents WHERE task_id=? AND source_id=? AND canonical_url=? "
        "ORDER BY source_version ASC, extraction_version ASC, rowid ASC",
        (task_id, source_id, canonical_url),
    ).fetchall()
    if own_rows:
        original = own_rows[0]
        history: list[dict[str, Any]] = []
        prev_row = original
        prev_record = DocumentRecord.model_validate_json(prev_row["record_json"])
        for curr_row in own_rows[1:]:
            curr_record = DocumentRecord.model_validate_json(curr_row["record_json"])
            raw_changed = str(curr_row["raw_sha256"]) != str(prev_row["raw_sha256"])
            diff = compare_materials(prev_record, curr_record)
            kind = _infer_followup_kind(prev_record, curr_record, raw_changed=raw_changed)
            history.append(
                {
                    "record_id": str(curr_row["id"]),
                    "previous_record_id": str(prev_row["id"]),
                    "binding_kind": kind,
                    "quality_state_at_bind": None,
                    "bound_at": None,
                    "raw_changed": raw_changed,
                    "changed_fields": list(diff.changed_fields),
                }
            )
            prev_row, prev_record = curr_row, curr_record
        return original, history, "documents.task_id"
    if _table_exists(db, "attachment_work"):
        linked_ids = [
            row[0]
            for row in db.execute(
                "SELECT DISTINCT w.record_id FROM attachment_work w "
                "JOIN documents d ON d.id=w.record_id "
                "WHERE w.task_id=? AND w.source_id=? AND w.canonical_url=?",
                (task_id, source_id, canonical_url),
            ).fetchall()
        ]
        if len(linked_ids) == 1:
            doc = db.execute("SELECT * FROM documents WHERE id=?", (linked_ids[0],)).fetchone()
            if doc is not None:
                return doc, [], "attachment_work"
    if _table_exists(db, "decisions"):
        decided_ids = [
            row[0]
            for row in db.execute(
                "SELECT DISTINCT d.id FROM decisions dec "
                "JOIN documents d ON d.id=dec.record_id "
                "WHERE dec.task_id=? AND d.source_id=? AND d.canonical_url=?",
                (task_id, source_id, canonical_url),
            ).fetchall()
        ]
        if len(decided_ids) == 1:
            doc = db.execute("SELECT * FROM documents WHERE id=?", (decided_ids[0],)).fetchone()
            if doc is not None:
                return doc, [], "decisions"
    return None


def _backfill_legacy_bindings(db: sqlite3.Connection) -> None:
    """v8 写路径迁移时仅回填可确证的历史绑定；不伪造历史抓取时间与当时质量快照。"""
    from ftr.adapters.common import canonical_url

    keys: set[tuple[str, str, str]] = set()
    for row in db.execute("SELECT DISTINCT task_id, source_id, canonical_url FROM documents"):
        keys.add((str(row["task_id"]), str(row["source_id"]), str(row["canonical_url"])))
    for row in db.execute(
        "SELECT DISTINCT task_id, source_id, url FROM discovered "
        "WHERE state IN ('SAVED', 'UNCHANGED_SKIP')"
    ):
        keys.add((str(row["task_id"]), str(row["source_id"]), canonical_url(str(row["url"]))))
    for task_id, source_id, c_url in sorted(keys):
        recovered = _recover_legacy_binding(db, task_id, source_id, c_url)
        if recovered is None:
            continue
        original_row, history, evidence_source = recovered
        db.execute(
            "INSERT OR IGNORE INTO task_document_bindings("
            "task_id,source_id,canonical_url,record_id,binding_kind,"
            "quality_state_at_bind,bound_at,history_json,details_json"
            ") VALUES(?,?,?,?,?,?,?,?,?)",
            (
                task_id,
                source_id,
                c_url,
                str(original_row["id"]),
                "legacy_recovered",
                None,
                None,
                json.dumps(history, ensure_ascii=False),
                json.dumps({"evidence_source": evidence_source}, ensure_ascii=False),
            ),
        )


def _hydrate_binding(
    db: sqlite3.Connection,
    *,
    status: str,
    original_row: sqlite3.Row,
    original_binding_kind: str,
    original_quality_at_bind: str | None,
    original_bound_at: str | None,
    raw_history: list[dict[str, Any]],
    details: dict[str, Any],
    evidence_source: str,
) -> dict[str, Any]:
    follow_ups: list[dict[str, Any]] = []
    effective_row = original_row
    effective_kind = original_binding_kind
    effective_quality_at_bind = original_quality_at_bind
    effective_bound_at = original_bound_at
    effective_details = details
    for item in raw_history:
        rec_id = str(item["record_id"])
        doc = db.execute("SELECT * FROM documents WHERE id=?", (rec_id,)).fetchone()
        if doc is None:
            continue
        entry_kind = str(item.get("binding_kind", "updated"))
        entry_quality_at_bind = (
            str(item["quality_state_at_bind"])
            if item.get("quality_state_at_bind") is not None
            else None
        )
        entry_bound_at = str(item["bound_at"]) if item.get("bound_at") is not None else None
        entry: dict[str, Any] = {
            "record_id": rec_id,
            "previous_record_id": item.get("previous_record_id"),
            "source_version": int(doc["source_version"]),
            "extraction_version": int(doc["extraction_version"]),
            "binding_kind": entry_kind,
            "quality_state_at_bind": entry_quality_at_bind,
            "current_quality_state": str(doc["quality_state"]),
            "bound_at": entry_bound_at,
            "changed_fields": list(item.get("changed_fields", [])),
            "changed_observation_fields": list(item.get("changed_observation_fields", [])),
        }
        follow_ups.append(entry)
        # 仅采集任务自身的附件/正文恢复推进生效版本；index.refresh 重解析不静默改写历史任务版本。
        if entry_kind in _TASK_RECOVERY_KINDS:
            effective_row = doc
            effective_kind = entry_kind
            effective_quality_at_bind = entry_quality_at_bind
            effective_bound_at = entry_bound_at
            effective_details = item
    return {
        "status": status,
        "original_record_id": str(original_row["id"]),
        "original_record": original_row,
        "original_binding_kind": original_binding_kind,
        "original_quality_state_at_bind": original_quality_at_bind,
        "original_current_quality_state": str(original_row["quality_state"]),
        "original_bound_at": original_bound_at,
        "record_id": str(effective_row["id"]),
        "record": effective_row,
        "binding_kind": effective_kind,
        "quality_state_at_bind": effective_quality_at_bind,
        "current_quality_state": str(effective_row["quality_state"]),
        "bound_at": effective_bound_at,
        "follow_up_versions": follow_ups,
        "details": effective_details,
        "original_details": details,
        "evidence_source": evidence_source,
    }


def associated_document_binding(
    db: sqlite3.Connection, task_id: str, source_id: str, canonical_url: str
) -> dict[str, Any]:
    """解析任务与资料版本的确证绑定：固定原始记录与当时质量快照，展示后续恢复/重解析版本。"""
    if _table_exists(db, "task_document_bindings"):
        binding = db.execute(
            "SELECT * FROM task_document_bindings "
            "WHERE task_id=? AND source_id=? AND canonical_url=? LIMIT 1",
            (task_id, source_id, canonical_url),
        ).fetchone()
        if binding is not None:
            doc = db.execute(
                "SELECT * FROM documents WHERE id=?", (binding["record_id"],)
            ).fetchone()
            if doc is not None:
                details = json.loads(binding["details_json"]) if binding["details_json"] else {}
                raw_history = json.loads(binding["history_json"]) if binding["history_json"] else []
                kind = str(binding["binding_kind"])
                status = "legacy_recovered" if kind == "legacy_recovered" else "bound"
                return _hydrate_binding(
                    db,
                    status=status,
                    original_row=doc,
                    original_binding_kind=kind,
                    original_quality_at_bind=binding["quality_state_at_bind"],
                    original_bound_at=binding["bound_at"],
                    raw_history=raw_history,
                    details=details,
                    evidence_source=details.get("evidence_source", "task_document_bindings"),
                )
    recovered = _recover_legacy_binding(db, task_id, source_id, canonical_url)
    if recovered is not None:
        original_row, history, evidence_source = recovered
        return _hydrate_binding(
            db,
            status="legacy_recovered",
            original_row=original_row,
            original_binding_kind="legacy_recovered",
            original_quality_at_bind=None,
            original_bound_at=None,
            raw_history=history,
            details={"evidence_source": evidence_source},
            evidence_source=evidence_source,
        )
    return {
        "status": "unknown",
        "original_record_id": None,
        "original_record": None,
        "original_binding_kind": None,
        "original_quality_state_at_bind": None,
        "original_current_quality_state": None,
        "original_bound_at": None,
        "record_id": None,
        "record": None,
        "binding_kind": None,
        "quality_state_at_bind": None,
        "current_quality_state": None,
        "bound_at": None,
        "follow_up_versions": [],
        "details": {},
        "original_details": {},
        "evidence_source": "insufficient_evidence",
    }


def associated_document(db, task_id, source_id, canonical_url):
    """Return only a task's proven/bound evidence version; never fall back to global latest."""
    return associated_document_binding(db, task_id, source_id, canonical_url)["record"]


class AtomicConnection(sqlite3.Connection):
    """Allow the managed writer to group legacy per-method commits atomically."""

    defer_commit = False

    def commit(self):
        if not self.defer_commit:
            super().commit()

    def __exit__(self, exc_type, exc_value, traceback):
        if self.defer_commit:
            return False
        return super().__exit__(exc_type, exc_value, traceback)


class Repository:
    def __init__(self, data_dir: Path, *, readonly: bool = False):
        self.path = data_dir / "database.sqlite3"
        if readonly:
            if not self.path.is_file():
                raise FileNotFoundError("任务数据库不存在；请先采集资料")
            self.db = sqlite3.connect(
                self.path.resolve().as_uri() + "?mode=ro", uri=True, factory=AtomicConnection
            )
            self.db.row_factory = sqlite3.Row
            self.db.execute("BEGIN")
            return
        data_dir.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, factory=AtomicConnection)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        if version > CURRENT_SCHEMA_VERSION:
            self.db.close()
            raise ValueError("数据库版本高于当前程序，请升级程序后再写入")
        if (
            version < CURRENT_SCHEMA_VERSION
            and self.db.execute("SELECT 1 FROM sqlite_master WHERE name='documents'").fetchone()
        ):
            from ftr.backup import create_backup
            from ftr.models import new_id

            backup = data_dir.parent / (data_dir.name + "-migration-" + new_id())
            try:
                create_backup(data_dir, backup)
            except Exception:
                self.db.close()
                raise
        scripts = [SCHEMA]
        # Additive migration only in the explicit writer path; no old record rewrites.
        if version < 2:
            scripts.append("""
                BEGIN;
                CREATE TABLE IF NOT EXISTS attachment_work (
                    task_id TEXT NOT NULL REFERENCES tasks(id), source_id TEXT NOT NULL,
                    canonical_url TEXT NOT NULL, url TEXT NOT NULL,
                    record_id TEXT NOT NULL REFERENCES documents(id),
                    state TEXT NOT NULL DEFAULT 'PENDING',
                    PRIMARY KEY(task_id,source_id,canonical_url,url)
                );
                CREATE TABLE IF NOT EXISTS listing_pages (
                    task_id TEXT NOT NULL, source_id TEXT NOT NULL, page INTEGER NOT NULL,
                    evidence_id TEXT NOT NULL, request_url TEXT NOT NULL, final_url TEXT NOT NULL,
                    strategy TEXT NOT NULL DEFAULT 'full_enumeration',
                    PRIMARY KEY(task_id,source_id,page)
                );
                PRAGMA user_version=2;
                COMMIT;
            """)
        if version < 3:
            scripts.append("""
                BEGIN;
                CREATE TABLE IF NOT EXISTS scheduler_meta (
                    id INTEGER PRIMARY KEY CHECK(id=1), config_json TEXT NOT NULL,
                    last_check TEXT NOT NULL, last_source TEXT
                );
                CREATE TABLE IF NOT EXISTS scheduler_sources (
                    source_id TEXT PRIMARY KEY, state_json TEXT NOT NULL
                );
                PRAGMA user_version=3;
                COMMIT;
            """)

        if version < 4:
            scripts.append("""
                BEGIN;
                CREATE TABLE IF NOT EXISTS managed_plan (
                    id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL,
                    applied_revision INTEGER NOT NULL, settings_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS management_operations (
                    id TEXT PRIMARY KEY, command_json TEXT NOT NULL, state TEXT NOT NULL,
                    result_json TEXT NOT NULL, completed_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS review_workspace (
                    record_id TEXT PRIMARY KEY REFERENCES documents(id),
                    revision INTEGER NOT NULL, open_round INTEGER NOT NULL,
                    draft_json TEXT, submitted INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS review_rounds (
                    id TEXT PRIMARY KEY, record_id TEXT NOT NULL REFERENCES documents(id),
                    round INTEGER NOT NULL, decision_id TEXT NOT NULL REFERENCES decisions(id),
                    snapshot_json TEXT NOT NULL, result_json TEXT NOT NULL,
                    actor TEXT NOT NULL, submitted_at TEXT NOT NULL,
                    UNIQUE(record_id,round)
                );
                PRAGMA user_version=4;
                COMMIT;
            """)

        if version < 5:
            from ftr.knowledge.schema import SCHEMA as KNOWLEDGE_SCHEMA

            scripts.append(KNOWLEDGE_SCHEMA)
        if version < 6:
            from ftr.policy import SCHEMA as POLICY_SCHEMA

            scripts.append(POLICY_SCHEMA)
        if version < 7:
            columns = {row[1] for row in self.db.execute("PRAGMA table_info(managed_plan)")}
            if "scope_json" not in columns:
                scripts.append(
                    "ALTER TABLE managed_plan ADD COLUMN scope_json TEXT NOT NULL "
                    'DEFAULT \'{"source_ids":["mof","chinatax"]}\';'
                )
            scripts.append("PRAGMA user_version=7;")
        if version < CURRENT_SCHEMA_VERSION:
            from ftr.attachment_notes import SCHEMA as NOTES_SCHEMA
            from ftr.policy import register_record
            from ftr.research_register import SCHEMA as REGISTER_SCHEMA

            scripts.extend((NOTES_SCHEMA, REGISTER_SCHEMA, TASK_BINDINGS_SCHEMA))
            try:
                self.db.execute("PRAGMA foreign_keys=ON")
                sql = "\n".join(scripts).replace("BEGIN;", "").replace("COMMIT;", "")
                self.db.executescript("BEGIN;\n" + sql)
                if version < 6:
                    for row in self.db.execute("SELECT record_json FROM documents").fetchall():
                        register_record(self.db, DocumentRecord.model_validate_json(row[0]))
                _backfill_legacy_bindings(self.db)
                self.db.commit()
            except Exception:
                self.db.rollback()
                self.db.close()
                raise

    def close(self) -> None:
        self.db.close()

    def audit(self, task_id: str | None, event: str, details: dict) -> None:
        self.db.execute(
            "INSERT INTO audit(task_id,event,details_json) VALUES(?,?,?)",
            (task_id, event, json.dumps(details, ensure_ascii=False)),
        )
        self.db.commit()

    def create_task(self, request: TaskRequest, *, trusted_snapshot: bool = False) -> str:
        from ftr.sources import freeze_scope

        if request.idempotency_key:
            row = self.db.execute(
                "SELECT * FROM tasks WHERE idempotency_key=?", (request.idempotency_key,)
            ).fetchone()
            if row:
                saved_request = json.loads(row["request_json"])
                saved_request.setdefault("official_urls", [])
                saved_snapshot = saved_request.pop("source_snapshot", {})
                incoming = request.model_dump(mode="json")
                incoming.pop("source_snapshot", None)
                if saved_request != incoming or (
                    request.source_snapshot and request.source_snapshot != saved_snapshot
                ):
                    raise ValueError("相同幂等键对应不同任务输入")
                return str(row["id"])
        snapshot = freeze_scope(
            request.source_ids, request.source_snapshot, trusted_snapshot=trusted_snapshot
        )
        request = request.model_copy(update={"source_snapshot": snapshot})
        request_json = request.model_dump_json()
        request_digest = digest(request_json.encode())
        task_id = new_id()
        with self.db:
            self.db.execute(
                "INSERT INTO tasks(id,request_json,request_digest,idempotency_key,state) VALUES(?,?,?,?,?)",
                (task_id, request_json, request_digest, request.idempotency_key, "CREATED"),
            )
            for source_id in request.source_ids:
                self.db.execute(
                    "INSERT INTO source_runs(task_id,source_id) VALUES(?,?)", (task_id, source_id)
                )
            for target in request.official_urls:
                ref = DiscoveredRef(
                    source_id=target.source_id,
                    url=target.url,
                    listing_title=target.title,
                    listing_date_kind="targeted_no_listing_date",
                    document_number_hint=target.document_number,
                    discovered_from="task_request:" + request_digest,
                )
                self.db.execute(
                    "INSERT INTO discovered(task_id,source_id,url,ref_json) VALUES(?,?,?,?)",
                    (task_id, target.source_id, target.url, ref.model_dump_json()),
                )
            if request.official_urls:
                self.db.execute(
                    "UPDATE source_runs SET discovery_done=1,state='DISCOVERED' WHERE task_id=?",
                    (task_id,),
                )
        return task_id

    def task(self, task_id: str) -> sqlite3.Row:
        row = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if row is None:
            raise KeyError(f"任务不存在: {task_id}")
        return row

    def source_run(self, task_id: str, source_id: str) -> sqlite3.Row:
        row = self.db.execute(
            "SELECT * FROM source_runs WHERE task_id=? AND source_id=?", (task_id, source_id)
        ).fetchone()
        if row is None:
            raise KeyError(f"来源任务不存在: {source_id}")
        return row

    def set_task_state(self, task_id: str, state: str) -> None:
        self.db.execute("UPDATE tasks SET state=? WHERE id=?", (state, task_id))
        self.db.commit()
        self.audit(task_id, "task_state", {"state": state})

    def request_stop(self, task_id: str, cancel: bool) -> None:
        field = "cancel_requested" if cancel else "pause_requested"
        self.db.execute(f"UPDATE tasks SET {field}=1 WHERE id=?", (task_id,))
        self.db.commit()

    def save_page(self, task_id: str, source_id: str, refs: list, next_page: int | None) -> None:
        with self.db:
            for ref in refs:
                self.db.execute(
                    "INSERT OR IGNORE INTO discovered(task_id,source_id,url,ref_json) VALUES(?,?,?,?)",
                    (task_id, source_id, ref.url, ref.model_dump_json()),
                )
            self.db.execute(
                "UPDATE source_runs SET next_page=?, discovery_done=?, pages_count=pages_count+1, state=? WHERE task_id=? AND source_id=?",
                (
                    next_page or 0,
                    int(next_page is None),
                    "DISCOVERED" if next_page is None else "DISCOVERING",
                    task_id,
                    source_id,
                ),
            )

    def pending_refs(self, task_id: str, source_id: str) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM discovered WHERE task_id=? AND source_id=? AND state='PENDING' ORDER BY rowid",
            (task_id, source_id),
        ).fetchall()

    def retry_failed_refs(self, task_id: str, source_id: str) -> None:
        self.db.execute(
            "UPDATE discovered SET state='PENDING', error=NULL "
            "WHERE task_id=? AND source_id=? AND state='FAILED'",
            (task_id, source_id),
        )
        self.db.commit()

    def set_ref_state(
        self, task_id: str, source_id: str, url: str, state: str, error: str | None = None
    ) -> None:
        self.db.execute(
            "UPDATE discovered SET state=?, error=? WHERE task_id=? AND source_id=? AND url=?",
            (state, error, task_id, source_id, url),
        )
        self.db.commit()

    def save_evidence(self, evidence: Evidence) -> None:
        self.db.execute(
            "INSERT OR IGNORE INTO evidence(id,metadata_json) VALUES(?,?)",
            (evidence.evidence_id, evidence.model_dump_json()),
        )
        self.db.commit()

    def get_evidence(self, evidence_id: str) -> Evidence:
        row = self.db.execute(
            "SELECT metadata_json FROM evidence WHERE id=?", (evidence_id,)
        ).fetchone()
        if row is None:
            raise KeyError("证据不存在")
        return Evidence.model_validate_json(row["metadata_json"])

    def loses_saved_attachments(self, previous: DocumentRecord, current: DocumentRecord) -> bool:
        """同一正文重取时保留已保存附件。换址须有一套完整、可核验的替代原件。"""
        from ftr.backup import _checked_file

        saved = {
            att.url: att.evidence_id
            for att in previous.attachments
            if att.download_state == "saved" and att.evidence_id
        }
        if not saved:
            return False
        by_url = {att.url: att for att in current.attachments}
        missing = saved.keys() - by_url.keys()
        if any(
            a.url in saved and (a.download_state != "saved" or not a.evidence_id)
            for a in current.attachments
        ):
            return True
        changed = {
            a.evidence_id
            for a in current.attachments
            if a.url in saved and a.evidence_id != saved[a.url]
        }
        if missing:
            # 不能用同一地址的重复行、旧附件的副本或部分下载抵消丢失的附件。
            replacements = {
                a.evidence_id for a in current.attachments if a.url not in saved and a.evidence_id
            } - set(saved.values())
            if (
                len(replacements) < len(missing)
                or len(by_url) != len(current.attachments)
                or any(
                    a.download_state != "saved" or not a.evidence_id for a in current.attachments
                )
            ):
                return True
            changed = {a.evidence_id for a in current.attachments}
        for eid in changed:
            if not eid:
                return True
            try:
                ev = self.get_evidence(eid)
                path = _checked_file(self.path.parent, "evidence/" + ev.relative_path)
                if ev.evidence_id != eid or ev.sha256 != eid or digest(path.read_bytes()) != eid:
                    return True
            except (KeyError, ValueError, OSError, RuntimeError):
                return True
        return False

    def latest_document_row(self, source_id: str, canonical_url: str) -> sqlite3.Row | None:
        return self.db.execute(
            "SELECT * FROM documents WHERE source_id=? AND canonical_url=? "
            "ORDER BY source_version DESC, extraction_version DESC LIMIT 1",
            (source_id, canonical_url),
        ).fetchone()

    def bind_task_document(
        self,
        task_id: str,
        source_id: str,
        canonical_url: str,
        record_id: str,
        *,
        binding_kind: str,
        quality_state_at_bind: str | None,
        details: dict[str, Any] | None = None,
        bound_at: str | None = None,
        commit: bool = True,
    ) -> None:
        """首次绑定固定记录原始版本、质量快照与时间；后续同任务新版本仅追加至 history_json。"""
        existing = self.db.execute(
            "SELECT * FROM task_document_bindings WHERE task_id=? AND source_id=? AND canonical_url=?",
            (task_id, source_id, canonical_url),
        ).fetchone()
        payload = dict(details or {})
        now_at = bound_at if bound_at is not None else utc_now().isoformat()
        if existing is not None:
            old_details = json.loads(existing["details_json"]) if existing["details_json"] else {}
            history: list[dict[str, Any]] = (
                json.loads(existing["history_json"]) if existing["history_json"] else []
            )
            if str(existing["record_id"]) == record_id:
                merged = {**old_details, **payload}
                self.db.execute(
                    "UPDATE task_document_bindings SET details_json=? "
                    "WHERE task_id=? AND source_id=? AND canonical_url=?",
                    (
                        json.dumps(merged, ensure_ascii=False),
                        task_id,
                        source_id,
                        canonical_url,
                    ),
                )
            elif any(str(item.get("record_id")) == record_id for item in history):
                pass
            else:
                previous_id = (
                    str(payload["base_record_id"])
                    if payload.get("base_record_id")
                    else str(history[-1]["record_id"])
                    if history
                    else str(existing["record_id"])
                )
                entry: dict[str, Any] = {
                    "record_id": record_id,
                    "previous_record_id": previous_id,
                    "binding_kind": binding_kind,
                    "quality_state_at_bind": quality_state_at_bind,
                    "bound_at": now_at,
                }
                for key in (
                    "base_record_id",
                    "raw_changed",
                    "changed_fields",
                    "changed_observation_fields",
                    "field_changes",
                ):
                    if key in payload:
                        entry[key] = payload[key]
                history.append(entry)
                self.db.execute(
                    "UPDATE task_document_bindings SET history_json=? "
                    "WHERE task_id=? AND source_id=? AND canonical_url=?",
                    (
                        json.dumps(history, ensure_ascii=False),
                        task_id,
                        source_id,
                        canonical_url,
                    ),
                )
        else:
            self.db.execute(
                "INSERT INTO task_document_bindings("
                "task_id,source_id,canonical_url,record_id,binding_kind,"
                "quality_state_at_bind,bound_at,history_json,details_json"
                ") VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    task_id,
                    source_id,
                    canonical_url,
                    record_id,
                    binding_kind,
                    quality_state_at_bind,
                    now_at,
                    "[]",
                    json.dumps(payload, ensure_ascii=False),
                ),
            )
        if commit:
            self.db.commit()

    def add_document(
        self,
        task_id: str,
        record: DocumentRecord,
        *,
        base_record_id: str | None = None,
        binding_kind: str | None = None,
        binding_details: dict[str, Any] | None = None,
    ) -> tuple[str, bool]:
        from ftr.diagnostics import safe_url

        latest = self.latest_document_row(record.source_id, record.canonical_url)
        if base_record_id is not None:
            base = self.db.execute(
                "SELECT * FROM documents WHERE id=?", (base_record_id,)
            ).fetchone()
            if base is None or (base["source_id"], base["canonical_url"], base["raw_sha256"]) != (
                record.source_id,
                record.canonical_url,
                record.evidence_id,
            ):
                raise ValueError("附件恢复的基础版本或正文证据不匹配")
            latest = self.db.execute(
                "SELECT * FROM documents WHERE source_id=? AND canonical_url=? AND source_version=? "
                "ORDER BY extraction_version DESC LIMIT 1",
                (record.source_id, record.canonical_url, base["source_version"]),
            ).fetchone()
        previous = DocumentRecord.model_validate_json(latest["record_json"]) if latest else None
        diff = compare_materials(previous, record) if previous is not None else None
        if (
            latest is not None
            and latest["raw_sha256"] == record.evidence_id
            and latest["body_sha256"] == record.body_sha256
            and previous is not None
            and diff is not None
            and diff.equivalent
        ):
            reuse_details = dict(binding_details or {})
            if diff.changed_observation_fields:
                reuse_details.update(
                    {
                        "changed_observation_fields": list(diff.changed_observation_fields),
                        "observed_evidence_id": record.evidence_id,
                        "observed_field_evidence": dict(record.field_evidence),
                    }
                )
            with self.db:
                self.sync_attachments(task_id, previous)
                self.bind_task_document(
                    task_id,
                    record.source_id,
                    record.canonical_url,
                    str(latest["id"]),
                    binding_kind=binding_kind or "reused_unchanged",
                    quality_state_at_bind=str(latest["quality_state"]),
                    details=reuse_details,
                    commit=False,
                )
                if diff.changed_observation_fields:
                    self.db.execute(
                        "INSERT INTO audit(task_id,event,details_json) VALUES(?,?,?)",
                        (
                            task_id,
                            "document_observation_recorded",
                            json.dumps(
                                {
                                    "record_id": str(latest["id"]),
                                    "source_id": record.source_id,
                                    "canonical_url": safe_url(record.canonical_url),
                                    "evidence_id": record.evidence_id,
                                    "changed_observation_fields": list(
                                        diff.changed_observation_fields
                                    ),
                                    "field_evidence": dict(record.field_evidence),
                                },
                                ensure_ascii=False,
                            ),
                        ),
                    )
            return str(latest["id"]), False
        if (
            latest is not None
            and previous is not None
            and latest["raw_sha256"] == record.evidence_id
            and self.loses_saved_attachments(previous, record)
        ):
            raise ValueError("禁止用缺失已保存附件原件的版本覆盖同一正文原件的现有版本")
        source_version = (
            (int(latest["source_version"]) + 1)
            if latest and latest["raw_sha256"] != record.evidence_id
            else (int(latest["source_version"]) if latest else 1)
        )
        extraction_version = (
            1
            if not latest or source_version != int(latest["source_version"])
            else int(latest["extraction_version"]) + 1
        )
        resolved_kind = binding_kind
        if resolved_kind is None:
            if base_record_id is not None and previous is not None and latest is not None:
                resolved_kind = _infer_followup_kind(
                    previous,
                    record,
                    raw_changed=str(latest["raw_sha256"]) != record.evidence_id,
                )
            else:
                resolved_kind = "created"
        create_details = dict(binding_details or {})
        if base_record_id is not None:
            create_details["base_record_id"] = base_record_id
        if latest is not None and diff is not None:
            create_details.update(
                {
                    "previous_record_id": str(latest["id"]),
                    "raw_changed": latest["raw_sha256"] != record.evidence_id,
                    "changed_fields": list(diff.changed_fields),
                    "changed_observation_fields": list(diff.changed_observation_fields),
                    "field_changes": diff.field_changes,
                }
            )
        with self.db:
            self.db.execute(
                "INSERT INTO documents(id,source_id,canonical_url,source_version,extraction_version,record_json,raw_sha256,body_sha256,quality_state,task_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    record.record_id,
                    record.source_id,
                    record.canonical_url,
                    source_version,
                    extraction_version,
                    record.model_dump_json(),
                    record.evidence_id,
                    record.body_sha256,
                    record.quality_state,
                    task_id,
                ),
            )
            self.sync_attachments(task_id, record)
            self.bind_task_document(
                task_id,
                record.source_id,
                record.canonical_url,
                record.record_id,
                binding_kind=resolved_kind,
                quality_state_at_bind=record.quality_state,
                details=create_details,
                commit=False,
            )
            from ftr.policy import register_record

            register_record(self.db, record)
            self.db.execute(
                "UPDATE source_runs SET documents_count=documents_count+1 WHERE task_id=? AND source_id=?",
                (task_id, record.source_id),
            )
            if latest is not None and diff is not None:
                self.db.execute(
                    "INSERT INTO audit(task_id,event,details_json) VALUES(?,?,?)",
                    (
                        task_id,
                        "document_version_created",
                        json.dumps(
                            {
                                "record_id": record.record_id,
                                "previous_record_id": str(latest["id"]),
                                "source_id": record.source_id,
                                "canonical_url": safe_url(record.canonical_url),
                                "source_version": source_version,
                                "extraction_version": extraction_version,
                                "raw_changed": latest["raw_sha256"] != record.evidence_id,
                                "changed_fields": list(diff.changed_fields),
                            },
                            ensure_ascii=False,
                        ),
                    ),
                )
        return record.record_id, True

    @staticmethod
    def _material_digest(record: DocumentRecord) -> str:
        return business_material_digest(record)

    def sync_attachments(self, task_id: str, record: DocumentRecord) -> None:
        # Superseded attachment links must not keep an obsolete recovery job alive.
        self.db.execute(
            "UPDATE attachment_work SET state='DONE',record_id=? WHERE task_id=? AND source_id=? AND canonical_url=?",
            (record.record_id, task_id, record.source_id, record.canonical_url),
        )
        for attachment in record.attachments:
            self.db.execute(
                "INSERT INTO attachment_work(task_id,source_id,canonical_url,url,record_id,state) "
                "VALUES(?,?,?,?,?,?) ON CONFLICT(task_id,source_id,canonical_url,url) "
                "DO UPDATE SET record_id=excluded.record_id,state=excluded.state",
                (
                    task_id,
                    record.source_id,
                    record.canonical_url,
                    attachment.url,
                    record.record_id,
                    "DONE"
                    if attachment.download_state == "saved" and attachment.evidence_id
                    else "PENDING",
                ),
            )

    def rebuild_attachment_work(self, task_id: str, source_id: str) -> None:
        from ftr.adapters.common import canonical_url

        with self.db:
            for row in self.db.execute(
                "SELECT url FROM discovered WHERE task_id=? AND source_id=? "
                "AND state IN ('SAVED', 'UNCHANGED_SKIP')",
                (task_id, source_id),
            ).fetchall():
                latest = associated_document(self.db, task_id, source_id, canonical_url(row[0]))
                if latest:
                    self.sync_attachments(
                        task_id, DocumentRecord.model_validate_json(latest["record_json"])
                    )

    def pending_attachment_records(self, task_id: str, source_id: str) -> list[DocumentRecord]:
        rows = self.db.execute(
            "SELECT DISTINCT record_id FROM attachment_work WHERE task_id=? AND source_id=? "
            "AND state='PENDING'",
            (task_id, source_id),
        ).fetchall()
        return [self.get_document(row[0]) for row in rows]

    def resolve_failures(
        self, task_id: str, source_id: str, stage: str, url: str | None, *, page: int | None = None
    ) -> None:
        from ftr.diagnostics import safe_url

        for row in self.db.execute(
            "SELECT id,details_json FROM failures WHERE task_id=? AND source_id=?",
            (task_id, source_id),
        ).fetchall():
            details = json.loads(row["details_json"])
            if details.get("stage") != stage or details.get("resolved"):
                continue
            # POST listings can use one endpoint for many pages. Old repair records
            # may only identify the page, with no URL or URL digest.
            saved_page = details.get("page")
            scoped = stage == "discover" and page is not None
            if (
                scoped
                and saved_page is not None
                and (type(saved_page) is not int or page != saved_page)
            ):
                continue
            stored_url = (
                details.get("url")
                or safe_url((details.get("ref") or {}).get("url"))
                or details.get("request_url")
            )
            if details.get("url_digest"):
                matches = bool(url and details["url_digest"] == digest(url.encode()))
            elif stored_url:
                matches = stored_url == safe_url(url)
            else:
                matches = (scoped and page == saved_page) or url is None
            if matches:
                details["resolved"] = True
                self.db.execute(
                    "UPDATE failures SET details_json=? WHERE id=?",
                    (json.dumps(details, ensure_ascii=False), row["id"]),
                )
        self.db.commit()

    def get_document(self, record_id: str) -> DocumentRecord:
        row = self.db.execute(
            "SELECT record_json FROM documents WHERE id=?", (record_id,)
        ).fetchone()
        if row is None:
            raise KeyError("资料不存在")
        return DocumentRecord.model_validate_json(row["record_json"])

    def has_document(self, source_id: str, canonical_url: str) -> bool:
        return (
            self.db.execute(
                "SELECT 1 FROM documents WHERE source_id=? AND canonical_url=? LIMIT 1",
                (source_id, canonical_url),
            ).fetchone()
            is not None
        )

    def add_decision(self, request: DecisionRequest) -> None:
        self.db.execute(
            "INSERT INTO decisions(id,task_id,record_id,request_json) VALUES(?,?,?,?)",
            (request.decision_id, request.task_id, request.record_id, request.model_dump_json()),
        )
        self.db.commit()

    def pending_decisions(self, task_id: str) -> list[DecisionRequest]:
        rows = self.db.execute(
            "SELECT request_json FROM decisions WHERE task_id=? AND state='PENDING'", (task_id,)
        ).fetchall()
        return [DecisionRequest.model_validate_json(row["request_json"]) for row in rows]

    def submit_decision(self, decision: SemanticDecision) -> DocumentRecord:
        row = self.db.execute(
            "SELECT * FROM decisions WHERE id=?", (decision.decision_id,)
        ).fetchone()
        if row is None:
            raise KeyError("决策请求不存在")
        request = DecisionRequest.model_validate_json(row["request_json"])
        if decision.input_digest != request.input_digest or decision.evidence_ids != [
            request.evidence_id
        ]:
            raise ValueError("决策输入或证据不匹配")
        if row["state"] == "DONE":
            if row["result_json"] != decision.model_dump_json():
                raise ValueError("决策已提交且内容不同")
            return self.get_document(request.record_id)
        record = self.get_document(request.record_id)
        serialized = self.db.execute(
            "SELECT record_json FROM documents WHERE id=?", (request.record_id,)
        ).fetchone()[0]
        if digest(serialized.encode()) != request.input_digest:
            raise ValueError("资料已变化，决策失效")
        state: Literal["validated", "quarantined", "rejected"] = (
            "rejected"
            if decision.result == "REJECT"
            else "validated"
            if decision.result == "PASS" and not record.limitations
            else "quarantined"
        )
        record.quality_state = state
        with self.db:
            self.db.execute(
                "UPDATE documents SET record_json=?, quality_state=? WHERE id=?",
                (record.model_dump_json(), state, record.record_id),
            )
            self.db.execute(
                "UPDATE decisions SET result_json=?, state='DONE' WHERE id=?",
                (decision.model_dump_json(), decision.decision_id),
            )
        return record

    def add_failure(self, task_id: str, source_id: str, category: str, details: dict) -> str:
        failure_id = new_id()
        self.db.execute(
            "INSERT INTO failures(id,task_id,source_id,category,details_json) VALUES(?,?,?,?,?)",
            (failure_id, task_id, source_id, category, json.dumps(details, ensure_ascii=False)),
        )
        self.db.commit()
        return failure_id

    def search(self, query: str, include_limited: bool = False) -> list[DocumentRecord]:
        from ftr.policy import policy_identity

        query_identity = policy_identity(query, "", "query")
        rows = self.db.execute(
            "SELECT source_id,canonical_url,quality_state,record_json FROM documents "
            "ORDER BY source_id,canonical_url,source_version DESC,extraction_version DESC"
        ).fetchall()
        latest: dict[tuple[str, str], sqlite3.Row] = {}
        for row in rows:
            latest.setdefault((row["source_id"], row["canonical_url"]), row)
        allowed = {"validated", "quarantined"} if include_limited else {"validated"}
        docs = [
            DocumentRecord.model_validate_json(row["record_json"])
            for row in latest.values()
            if row["quality_state"] in allowed
        ]
        matches = [
            doc
            for doc in docs
            if query in doc.title
            or query in doc.body_text
            or query in (doc.document_number or "")
            or any(query in (a.text or "") for a in doc.attachments if a.extraction_state == "text")
            or (
                query_identity["identity_status"] == "candidate"
                and policy_identity(doc.document_number, doc.title, doc.record_id)["policy_key"]
                == query_identity["policy_key"]
            )
        ]
        if query_identity["identity_status"] == "candidate":
            matches.sort(
                key=lambda doc: (
                    policy_identity(doc.document_number, doc.title, doc.record_id)["policy_key"]
                    != query_identity["policy_key"]
                )
            )
        return matches
