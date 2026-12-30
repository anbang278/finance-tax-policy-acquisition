"""Local CLI single-item attachment excerpt notes for blocking-research originals.

SCHEMA is applied only by Repository v8 additive migration (never lazily at runtime).
Notes are append-only, never mutate documents/attachments/quality/review states,
and never enter full-text search or formal research report citations automatically.
"""

from __future__ import annotations

import io
import json
import sqlite3
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, model_validator
from pypdf import PdfReader

from ftr.knowledge.indexing import fingerprint, read_evidence
from ftr.knowledge.models import KnowledgeError, StrictModel
from ftr.models import Attachment, DocumentRecord, new_id, utc_now
from ftr.repository import Repository

PDF_WARNING = "PDF 解析产生警告，内容完整性待复核"
MAX_INPUT_BYTES = 256 * 1024
SELF_REPORTED = "local_cli_self_reported"

SCHEMA = """
CREATE TABLE IF NOT EXISTS attachment_notes(id TEXT PRIMARY KEY,record_id TEXT NOT NULL REFERENCES documents(id),material_digest TEXT NOT NULL,attachment_url TEXT NOT NULL,evidence_id TEXT NOT NULL REFERENCES evidence(id),page_number INTEGER CHECK(page_number IS NULL OR page_number>=1),table_coord TEXT,clause_scope TEXT NOT NULL CHECK(length(trim(clause_scope))>0),excerpt TEXT NOT NULL CHECK(length(trim(excerpt))>0),excerpt_digest TEXT NOT NULL,supersedes_note_id TEXT REFERENCES attachment_notes(id),reason TEXT,created_at TEXT NOT NULL,CHECK(page_number IS NOT NULL OR table_coord IS NOT NULL));
CREATE TABLE IF NOT EXISTS attachment_note_reviews(id TEXT PRIMARY KEY,note_id TEXT NOT NULL REFERENCES attachment_notes(id),round INTEGER NOT NULL CHECK(round>=1),decision TEXT NOT NULL CHECK(decision IN ('confirmed','rejected','revoked')),excerpt_digest TEXT NOT NULL,reviewer TEXT NOT NULL CHECK(length(trim(reviewer))>0),original_verified INTEGER NOT NULL CHECK(original_verified IN (0,1)),reason TEXT NOT NULL CHECK(length(trim(reason))>0),created_at TEXT NOT NULL,UNIQUE(note_id,round),CHECK(decision!='confirmed' OR original_verified=1));
CREATE INDEX IF NOT EXISTS attachment_notes_record ON attachment_notes(record_id,created_at);
CREATE INDEX IF NOT EXISTS attachment_note_reviews_note ON attachment_note_reviews(note_id,round);
"""

_DIGEST_KEYS = (
    "record_id",
    "evidence_id",
    "attachment_url",
    "page_number",
    "table_coord",
    "clause_scope",
    "excerpt",
    "supersedes_note_id",
)


def _line(value: str, name: str) -> str:
    cleaned = value.strip()
    if not cleaned or any(ord(c) < 32 or ord(c) == 127 for c in cleaned):
        raise ValueError(f"{name}不能为空或含换行/控制字符")
    return cleaned


class NoteAddInput(StrictModel):
    record_id: str = Field(min_length=1, max_length=128)
    evidence_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    attachment_url: str | None = Field(default=None, min_length=1, max_length=2000)
    page_number: int | None = Field(default=None, ge=1, le=100000, strict=True)
    table_coord: str | None = Field(default=None, min_length=1, max_length=120)
    clause_scope: str = Field(min_length=1, max_length=200)
    excerpt: str = Field(min_length=1, max_length=4000)
    supersedes_note_id: str | None = Field(default=None, min_length=1, max_length=128)
    reason: str | None = Field(default=None, max_length=500)
    expected_note_count: int | None = Field(default=None, ge=0, strict=True)

    @model_validator(mode="after")
    def checked(self) -> NoteAddInput:
        for f in (
            "record_id",
            "clause_scope",
            "attachment_url",
            "table_coord",
            "supersedes_note_id",
        ):
            if getattr(self, f) is not None:
                setattr(self, f, _line(getattr(self, f), f))
        if self.page_number is None and self.table_coord is None:
            raise ValueError("须提供具体页码或表格坐标")
        if not self.excerpt.strip() or any(
            (ord(c) < 32 or ord(c) == 127) and c not in "\n\r\t" for c in self.excerpt
        ):
            raise ValueError("单条原文摘录不能为空或含非法控制字符")
        self.reason = (
            _line(self.reason, "reason") if (self.reason and self.reason.strip()) else None
        )
        if self.supersedes_note_id and not self.reason:
            raise ValueError("替代旧补录须填写变更原因")
        return self


class NoteConfirmInput(StrictModel):
    note_id: str = Field(min_length=1, max_length=128)
    excerpt_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    reviewer: str = Field(min_length=1, max_length=100)
    decision: Literal["confirmed", "rejected", "revoked"] = "confirmed"
    original_verified: bool = Field(strict=True)
    reason: str = Field(min_length=1, max_length=500)
    expected_review_count: int | None = Field(default=None, ge=0, strict=True)

    @model_validator(mode="after")
    def checked(self) -> NoteConfirmInput:
        for f in ("note_id", "reviewer", "reason"):
            setattr(self, f, _line(getattr(self, f), f))
        if self.decision == "confirmed" and not self.original_verified:
            raise ValueError("确认摘录须显式声明已核验原件")
        return self


def _has_tables(db: sqlite3.Connection) -> bool:
    sql = "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name IN ('attachment_notes','attachment_note_reviews')"
    return int(db.execute(sql).fetchone()[0]) == 2


def _doc_and_latest(
    db: sqlite3.Connection, record_id: str
) -> tuple[sqlite3.Row, DocumentRecord, sqlite3.Row]:
    row = db.execute("SELECT * FROM documents WHERE id=?", (record_id,)).fetchone()
    if row is None:
        raise KnowledgeError("NOT_FOUND", f"资料不存在: {record_id}")
    latest = db.execute(
        "SELECT * FROM documents WHERE source_id=? AND canonical_url=? "
        "ORDER BY source_version DESC, extraction_version DESC LIMIT 1",
        (row["source_id"], row["canonical_url"]),
    ).fetchone()
    assert latest is not None
    return row, DocumentRecord.model_validate_json(row["record_json"]), latest


def _digest_of(mapping: Any) -> str:
    return fingerprint({k: mapping[k] for k in _DIGEST_KEYS})


def _check_evidence(
    repo: Repository, eid: str | None, expected: str | None = None
) -> tuple[dict[str, Any], bytes | None]:
    if not eid:
        return {"ok": False, "evidence_sha256": expected, "message": "未登记原件证据"}, None
    try:
        ev = repo.get_evidence(eid)
        if (expected and ev.sha256 != expected) or ev.evidence_id != ev.sha256:
            raise KnowledgeError("EVIDENCE_INVALID", "登记证据哈希与预期不一致")
        raw = read_evidence(repo, eid)
    except (KeyError, ValueError, OSError, RuntimeError) as exc:
        return {"ok": False, "evidence_sha256": expected or eid, "message": str(exc)}, None
    return {
        "ok": True,
        "evidence_sha256": ev.sha256,
        "media_type": ev.media_type,
        "message": "原件核验通过",
    }, raw


def _eligible(
    rec: DocumentRecord, att: Attachment, raw: bytes | None, media: str | None
) -> tuple[bool, str]:
    if rec.quality_state == "rejected":
        return False, "资料已拒绝，禁止补录"
    if att.download_state != "saved" or not att.evidence_id:
        return False, "附件原件未保存，禁止补录"
    if att.extraction_state != "text" or not (att.text or "").strip():
        return True, f"原件已保存但未能完整读取（{att.extraction_state}）"
    is_pdf = (raw is not None and raw.startswith(b"%PDF")) or media == "application/pdf"
    if is_pdf and PDF_WARNING in rec.limitations:
        return True, "PDF 解析存在完整性警告，未能完整读取"
    return False, "附件已完整解析为可读文本，不需单项补录"


def _checked_target(
    repo: Repository, rec: DocumentRecord, sha: str, att_url: str | None, stale_code: str
) -> tuple[Attachment, bytes | None]:
    hits = [
        a for a in rec.attachments if a.evidence_id == sha and (att_url is None or a.url == att_url)
    ]
    if not hits:
        msg = (
            "所给证据属于资料正文而非附件"
            if rec.evidence_id == sha
            else "附件证据 SHA 或地址与当前资料版本不匹配"
        )
        raise KnowledgeError("EVIDENCE_MISMATCH", msg)
    if len(hits) > 1:
        raise KnowledgeError(
            "EVIDENCE_MISMATCH", "多个附件共用相同 SHA，请提供 attachment_url 消歧"
        )
    check, raw = _check_evidence(repo, hits[0].evidence_id, sha)
    if not check["ok"]:
        raise KnowledgeError("EVIDENCE_INVALID", f"附件原件核验失败：{check['message']}")
    ok, reason = _eligible(rec, hits[0], raw, check.get("media_type"))
    if not ok:
        raise KnowledgeError(stale_code, reason)
    return hits[0], raw


def _version_reasons(
    repo: Repository,
    old_r: sqlite3.Row,
    old_d: DocumentRecord,
    new_r: sqlite3.Row,
    new_d: DocumentRecord,
    att_url: str | None = None,
    eid: str | None = None,
) -> list[str]:
    out: list[str] = []
    for col, label in (("source_version", "来源版本"), ("extraction_version", "提取版本")):
        if int(new_r[col]) != int(old_r[col]):
            out.append(f"{label}更新（v{old_r[col]}->v{new_r[col]}）")
            break
    if new_r["body_sha256"] != old_r["body_sha256"]:
        out.append("资料正文已变更")
    if new_d.quality_state == "rejected":
        out.append("最新资料版本已拒绝")
    elif new_d.quality_state != old_d.quality_state:
        out.append(f"质量状态变化（{old_d.quality_state}->{new_d.quality_state}）")
    if att_url or eid:
        t = next((a for a in new_d.attachments if a.url == att_url or a.evidence_id == eid), None)
        if t is None:
            out.append("新版本未找到对应附件")
        else:
            if eid and t.evidence_id != eid:
                out.append("附件原件证据 SHA 已变更")
            ck, raw = _check_evidence(repo, t.evidence_id)
            if (
                not _eligible(new_d, t, raw, ck.get("media_type"))[0]
                and t.extraction_state == "text"
                and (t.text or "").strip()
            ):
                out.append("新版本该附件已完整解析为可读文本")
    return out


def _load_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise FileNotFoundError(f"输入文件不存在: {path}")
    if not 0 < path.stat().st_size <= MAX_INPUT_BYTES:
        raise KnowledgeError("OUT_OF_RANGE", f"输入文件大小须在 1 到 {MAX_INPUT_BYTES} 字节之间")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise KnowledgeError("INVALID_INPUT", "输入文件须为有效 UTF-8 JSON 对象") from exc
    if not isinstance(value, dict):
        raise KnowledgeError("INVALID_INPUT", "输入 JSON 顶层须为对象")
    return value


def add_note(repo: Repository, payload: dict[str, Any] | NoteAddInput) -> dict[str, Any]:
    """Append a single attachment excerpt note on the latest document version."""
    if not _has_tables(repo.db):
        raise KnowledgeError("SCHEMA_REQUIRED", "数据库尚未迁移附件补录表，须先经 v8 写库迁移")
    data = payload if isinstance(payload, NoteAddInput) else NoteAddInput.model_validate(payload)
    row, rec, latest = _doc_and_latest(repo.db, data.record_id)
    if latest["id"] != row["id"]:
        raise KnowledgeError("STALE_VERSION", f"非当前最新版本（最新为 {latest['id']}），禁止补录")
    count = int(
        repo.db.execute(
            "SELECT COUNT(*) FROM attachment_notes WHERE record_id=?", (rec.record_id,)
        ).fetchone()[0]
    )
    if data.expected_note_count is not None and data.expected_note_count != count:
        raise KnowledgeError(
            "STALE_REVISION", f"并发补录数已变（预期 {data.expected_note_count}，实际 {count}）"
        )
    if data.supersedes_note_id:
        old = repo.db.execute(
            "SELECT d.source_id, d.canonical_url FROM attachment_notes n JOIN documents d ON d.id=n.record_id WHERE n.id=?",
            (data.supersedes_note_id,),
        ).fetchone()
        if old is None:
            raise KnowledgeError("NOT_FOUND", f"被替代补录不存在: {data.supersedes_note_id}")
        if (old["source_id"], old["canonical_url"]) != (rec.source_id, rec.canonical_url):
            raise KnowledgeError("EVIDENCE_MISMATCH", "禁止跨资料替代历史补录")

    att, raw = _checked_target(
        repo, rec, data.evidence_sha256, data.attachment_url, "ATTACHMENT_NOT_ELIGIBLE"
    )
    if data.page_number is not None and raw is not None and raw.startswith(b"%PDF"):
        try:
            total = len(PdfReader(io.BytesIO(raw)).pages)
        except Exception:  # noqa: BLE001
            total = 0
        if total >= 1 and data.page_number > total:
            raise KnowledgeError(
                "OUT_OF_RANGE", f"页码越界：第 {data.page_number} 页超过原件总页数 {total}"
            )

    note_id, created_at = new_id(), utc_now().isoformat()
    bound = {
        "record_id": rec.record_id,
        "evidence_id": data.evidence_sha256,
        "attachment_url": att.url,
        "page_number": data.page_number,
        "table_coord": data.table_coord,
        "clause_scope": data.clause_scope,
        "excerpt": data.excerpt,
        "supersedes_note_id": data.supersedes_note_id,
    }
    excerpt_digest = _digest_of(bound)
    audit = {
        "note_id": note_id,
        "record_id": rec.record_id,
        "evidence_sha256": data.evidence_sha256,
        "excerpt_digest": excerpt_digest,
        "excerpt_length": len(data.excerpt),
        "page_number": data.page_number,
        "has_table_coord": data.table_coord is not None,
        "supersedes_note_id": data.supersedes_note_id,
    }
    with repo.db:
        repo.db.execute(
            "INSERT INTO attachment_notes VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                note_id,
                rec.record_id,
                Repository._material_digest(rec),
                att.url,
                data.evidence_sha256,
                data.page_number,
                data.table_coord,
                data.clause_scope,
                data.excerpt,
                excerpt_digest,
                data.supersedes_note_id,
                data.reason,
                created_at,
            ),
        )
        repo.db.execute(
            "INSERT INTO audit(task_id,event,details_json) VALUES(?,?,?)",
            (None, "attachment_note_added", json.dumps(audit, ensure_ascii=False)),
        )
    return {
        "note_id": note_id,
        "record_id": rec.record_id,
        "attachment_url": att.url,
        "evidence_sha256": data.evidence_sha256,
        "page_number": data.page_number,
        "table_coord": data.table_coord,
        "clause_scope": data.clause_scope,
        "excerpt_digest": excerpt_digest,
        "review_status": "unconfirmed",
        "created_at": created_at,
    }


def confirm_note(repo: Repository, payload: dict[str, Any] | NoteConfirmInput) -> dict[str, Any]:
    """Append an immutable confirmation/rejection/revocation bound to excerpt_digest."""
    if not _has_tables(repo.db):
        raise KnowledgeError("SCHEMA_REQUIRED", "数据库尚未迁移附件补录表，须先经 v8 写库迁移")
    data = (
        payload
        if isinstance(payload, NoteConfirmInput)
        else NoteConfirmInput.model_validate(payload)
    )
    note = repo.db.execute("SELECT * FROM attachment_notes WHERE id=?", (data.note_id,)).fetchone()
    if note is None:
        raise KnowledgeError("NOT_FOUND", f"附件补录不存在: {data.note_id}")
    if data.excerpt_digest != note["excerpt_digest"] or _digest_of(note) != note["excerpt_digest"]:
        raise KnowledgeError("DIGEST_MISMATCH", "摘录摘要不匹配或已保存记录完整性异常")
    if repo.db.execute(
        "SELECT 1 FROM attachment_notes WHERE supersedes_note_id=? LIMIT 1", (data.note_id,)
    ).fetchone():
        raise KnowledgeError("INVALID_STATE", "该补录已被新补录替代，禁止继续复核")

    reviews = repo.db.execute(
        "SELECT decision FROM attachment_note_reviews WHERE note_id=? ORDER BY round ASC",
        (data.note_id,),
    ).fetchall()
    if data.expected_review_count is not None and data.expected_review_count != len(reviews):
        raise KnowledgeError(
            "STALE_REVISION",
            f"并发复核轮次已变（预期 {data.expected_review_count}，实际 {len(reviews)}）",
        )
    current = reviews[-1]["decision"] if reviews else "unconfirmed"
    if (
        current == "rejected"
        or (data.decision == "confirmed" and current == "confirmed")
        or (data.decision == "revoked" and current != "confirmed")
    ):
        raise KnowledgeError("INVALID_STATE", f"当前状态 {current} 不允许执行 {data.decision}")

    if data.decision == "confirmed":
        row, rec, latest = _doc_and_latest(repo.db, note["record_id"])
        if (
            latest["id"] != row["id"]
            or rec.quality_state == "rejected"
            or Repository._material_digest(rec) != note["material_digest"]
        ):
            raise KnowledgeError(
                "STALE_VERSION", "资料已有更新版本、内容变化或已拒绝，旧补录禁止确认"
            )
        _checked_target(repo, rec, note["evidence_id"], note["attachment_url"], "STALE_VERSION")

    review_id, next_round, created_at = new_id(), len(reviews) + 1, utc_now().isoformat()
    meta = {
        "review_id": review_id,
        "note_id": data.note_id,
        "record_id": note["record_id"],
        "round": next_round,
        "excerpt_digest": note["excerpt_digest"],
        "original_verified": data.original_verified,
        "reviewer_attestation": SELF_REPORTED,
    }
    with repo.db:
        repo.db.execute(
            "INSERT INTO attachment_note_reviews VALUES(?,?,?,?,?,?,?,?,?)",
            (
                review_id,
                data.note_id,
                next_round,
                data.decision,
                data.excerpt_digest,
                data.reviewer,
                int(data.original_verified),
                data.reason,
                created_at,
            ),
        )
        repo.db.execute(
            "INSERT INTO audit(task_id,event,details_json) VALUES(?,?,?)",
            (
                None,
                "attachment_note_reviewed",
                json.dumps(
                    meta | {"decision": data.decision, "evidence_sha256": note["evidence_id"]},
                    ensure_ascii=False,
                ),
            ),
        )
    return meta | {"review_status": data.decision, "created_at": created_at}


def add_note_from_file(repo: Repository, path: Path) -> dict[str, Any]:
    return add_note(repo, _load_json(path))


def confirm_note_from_file(repo: Repository, path: Path) -> dict[str, Any]:
    return confirm_note(repo, _load_json(path))


def list_notes(repo: Repository, record_id: str) -> dict[str, Any]:
    """Read-only inspection of attachment notes, original verification, and version drift."""
    row, rec, latest = _doc_and_latest(repo.db, record_id)
    latest_rec = DocumentRecord.model_validate_json(latest["record_json"])
    is_latest = latest["id"] == row["id"]
    ver_reasons = [] if is_latest else _version_reasons(repo, row, rec, latest, latest_rec)

    attachments = []
    for att in rec.attachments:
        ck, raw = _check_evidence(repo, att.evidence_id)
        ok, reason = _eligible(rec, att, raw, ck.get("media_type"))
        attachments.append(
            {
                "url": att.url,
                "label": att.label,
                "download_state": att.download_state,
                "extraction_state": att.extraction_state,
                "evidence_sha256": ck["evidence_sha256"],
                "eligible_for_note": ok and ck["ok"],
                "eligibility_reason": reason if ck["ok"] or not ok else ck["message"],
                "original_verification": ck,
            }
        )

    has_tables = _has_tables(repo.db)
    note_rows = (
        repo.db.execute(
            "SELECT n.*, d.source_version, d.extraction_version, d.body_sha256, d.record_json "
            "FROM attachment_notes n JOIN documents d ON d.id=n.record_id "
            "WHERE d.source_id=? AND d.canonical_url=? ORDER BY n.created_at ASC, n.rowid ASC",
            (row["source_id"], row["canonical_url"]),
        ).fetchall()
        if has_tables
        else []
    )
    superseded: dict[str, list[dict[str, Any]]] = {}
    for n in note_rows:
        if n["supersedes_note_id"]:
            superseded.setdefault(n["supersedes_note_id"], []).append(
                {"note_id": n["id"], "record_id": n["record_id"], "reason": n["reason"]}
            )

    notes, cur_ver = [], (int(row["source_version"]), int(row["extraction_version"]))
    for n in note_rows:
        nid, nrec = n["id"], DocumentRecord.model_validate_json(n["record_json"])
        ev_ck, _ = _check_evidence(repo, n["evidence_id"], n["evidence_id"])
        rev_rows = repo.db.execute(
            "SELECT * FROM attachment_note_reviews WHERE note_id=? ORDER BY round ASC", (nid,)
        ).fetchall()
        reviews = [
            dict(r)
            | {
                "review_id": r["id"],
                "original_verified": bool(r["original_verified"]),
                "reviewer_attestation": SELF_REPORTED,
            }
            for r in rev_rows
        ]
        review_status = reviews[-1]["decision"] if reviews else "unconfirmed"
        stale: list[str] = []
        if _digest_of(n) != n["excerpt_digest"]:
            stale.append("存储补录摘要自检失败")
        if not ev_ck["ok"]:
            stale.append(f"原件核验失败：{ev_ck['message']}")
        if n["record_id"] != latest["id"]:
            stale.extend(
                _version_reasons(
                    repo, n, nrec, latest, latest_rec, n["attachment_url"], n["evidence_id"]
                )
            )
        else:
            if nrec.quality_state == "rejected":
                stale.append("资料已拒绝")
            if Repository._material_digest(nrec) != n["material_digest"]:
                stale.append("同版本资料内容已变更")

        replaced = superseded.get(nid, [])
        effective = (
            "stale"
            if stale
            else "superseded"
            if replaced
            else "confirmed_current"
            if review_status == "confirmed"
            else review_status
        )
        nver = (int(n["source_version"]), int(n["extraction_version"]))
        relation = (
            "current_record"
            if n["record_id"] == record_id
            else ("older_version" if nver < cur_ver else "newer_version")
        )
        stale_uniq = list(dict.fromkeys(stale))
        entry = {
            k: n[k]
            for k in (
                "record_id",
                "attachment_url",
                "page_number",
                "table_coord",
                "clause_scope",
                "excerpt",
                "excerpt_digest",
                "supersedes_note_id",
                "reason",
            )
        }
        notes.append(
            entry
            | {
                "note_id": nid,
                "evidence_sha256": n["evidence_id"],
                "version_relation": relation,
                "superseded_by": replaced,
                "review_status": review_status,
                "effective_status": effective,
                "reviews": reviews,
                "original_verification": ev_ck,
                "stale_reasons": stale_uniq,
                "verification_prompt": (
                    "已核验原件且当前版本有效；复核人为本机自报，不改资料/质量状态，不自动作为全文或正式报告引用。"
                    if effective == "confirmed_current"
                    else "过期或原件异常：" + "；".join(stale_uniq)
                    if effective == "stale"
                    else f"当前状态：{effective}，使用前须对照原件核验。"
                ),
            }
        )

    return {
        "record": {
            "record_id": rec.record_id,
            "quality_state": rec.quality_state,
            "is_latest_version": is_latest,
            "latest_record_id": latest["id"],
            "version_notice": None
            if is_latest
            else f"当前为旧版本，最新为 {latest['id']}；"
            + ("；".join(ver_reasons) or "请核对变更"),
            "version_change_reasons": ver_reasons,
        },
        "attachments": attachments,
        "notes": notes,
        "storage_initialized": has_tables,
        "boundaries": {
            "modifies_document_or_quality": False,
            "auto_indexed_as_fulltext": False,
            "auto_report_citation_allowed": False,
            "reviewer_attestation": SELF_REPORTED,
            "notice": "仅供本机阻断研究单条核查；复核人为本机自报不构成身份认证，不改资料/附件/质量/审核状态，不自动作为全文或正式报告引用。",
        },
    }
