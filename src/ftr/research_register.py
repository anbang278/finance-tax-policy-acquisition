"""Explicit report adoption, read-only change tracking and append-only decisions."""

from __future__ import annotations

import argparse
import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field, StrictBool, StringConstraints, model_validator

from ftr.knowledge.indexing import check_anchor, encoded, fingerprint, read_evidence, segments
from ftr.knowledge.models import Anchor, KnowledgeError, StrictModel
from ftr.knowledge.relations import RelationContext, build_relation_context
from ftr.knowledge.service import Knowledge
from ftr.material_diff import compare_materials
from ftr.models import DocumentRecord, OperationResponse, digest, new_id, utc_now
from ftr.repository import Repository
from ftr.research import (
    Citation,
    ResearchDraft,
    _source_available,
    assess_and_render,
    verified_anchor,
)
from ftr.runtime import data_lock

SCHEMA = """
CREATE TABLE IF NOT EXISTS research_registrations(
 id TEXT PRIMARY KEY, idempotency_key TEXT UNIQUE, matter_key TEXT NOT NULL,
 snapshot_digest TEXT NOT NULL, snapshot_json TEXT NOT NULL, created_at TEXT NOT NULL,
 UNIQUE(matter_key, snapshot_digest));
CREATE TABLE IF NOT EXISTS research_dispositions(
 id TEXT PRIMARY KEY, registration_id TEXT NOT NULL REFERENCES research_registrations(id),
 seq INTEGER NOT NULL, idempotency_key TEXT NOT NULL,
 action TEXT NOT NULL CHECK(action IN ('no_impact','supplement','revised')),
 change_fingerprint TEXT NOT NULL,
 replacement_registration_id TEXT REFERENCES research_registrations(id),
 data_json TEXT NOT NULL, created_at TEXT NOT NULL,
 UNIQUE(registration_id, seq), UNIQUE(registration_id, idempotency_key));
CREATE INDEX IF NOT EXISTS rr_reg_created ON research_registrations(created_at);
CREATE INDEX IF NOT EXISTS rr_disp_reg ON research_dispositions(registration_id, seq);
CREATE TRIGGER IF NOT EXISTS rr_reg_no_update BEFORE UPDATE ON research_registrations
 BEGIN SELECT RAISE(ABORT, '研究采纳登记不可修改'); END;
CREATE TRIGGER IF NOT EXISTS rr_reg_no_delete BEFORE DELETE ON research_registrations
 BEGIN SELECT RAISE(ABORT, '研究采纳登记不可删除'); END;
CREATE TRIGGER IF NOT EXISTS rr_disp_no_update BEFORE UPDATE ON research_dispositions
 BEGIN SELECT RAISE(ABORT, '研究处置记录不可修改'); END;
CREATE TRIGGER IF NOT EXISTS rr_disp_no_delete BEFORE DELETE ON research_dispositions
 BEGIN SELECT RAISE(ABORT, '研究处置记录不可删除'); END;
"""

_Key = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
_Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]
_Id = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=128, pattern=r"^[\w.:-]+$"),
]


class RegisterError(ValueError):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


class RegisterRequest(StrictModel):
    registration_id: _Id | None = None
    idempotency_key: _Key | None = None
    owner: _Key
    rationale: _Text
    matter_id: _Key | None = None
    draft: ResearchDraft
    supersedes_id: _Key | None = None
    confirmed: StrictBool

    @model_validator(mode="after")
    def _check(self) -> RegisterRequest:
        if self.confirmed is not True:
            raise ValueError("采纳登记必须显式确认（confirmed=true）")
        if self.registration_id and self.supersedes_id == self.registration_id:
            raise ValueError("supersedes_id 不能指向自身")
        return self


class DisposeRequest(StrictModel):
    registration_id: _Key
    idempotency_key: _Key
    expected_revision: int = Field(ge=0, strict=True)
    change_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    action: Literal["no_impact", "supplement", "revised"]
    owner: _Key
    reason: _Text
    supplement_record_ids: list[_Key] = Field(default_factory=list, max_length=50)
    supplement_anchors: list[Anchor] = Field(default_factory=list, max_length=100)
    replacement_registration_id: _Key | None = None
    confirmed: StrictBool

    @model_validator(mode="after")
    def _check(self) -> DisposeRequest:
        if self.confirmed is not True:
            raise ValueError("处置记录必须显式确认（confirmed=true）")
        self.supplement_record_ids = list(dict.fromkeys(self.supplement_record_ids))
        has_s = bool(self.supplement_record_ids or self.supplement_anchors)
        rep = self.replacement_registration_id
        if self.action == "no_impact" and (has_s or rep):
            raise ValueError("无影响处置不得附带补证或修订ID")
        if self.action == "supplement" and (not has_s or rep):
            raise ValueError("补证处置须提供已验证资料或锚点")
        if self.action == "revised" and (not rep or has_s or rep == self.registration_id):
            raise ValueError("修订处置须提供非自身新登记ID")
        return self


def _relation_warnings(
    repo: Repository, anchor: Anchor, *, context: RelationContext | None = None
) -> list[str]:
    from ftr.knowledge.relations import relation_warnings

    out = relation_warnings(repo, anchor, context=context)
    if not isinstance(out, list) or not all(isinstance(x, str) for x in out):
        raise TypeError("relation_warnings 必须返回字符串列表")
    return out


def _q1(repo: Repository, sql: str, *params: Any) -> sqlite3.Row | None:
    return repo.db.execute(sql, params).fetchone()


def _has_table(repo: Repository, name: str) -> bool:
    return bool(_q1(repo, "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", name))


@contextmanager
def _atomic(repo: Repository) -> Iterator[None]:
    db, own = repo.db, not repo.db.in_transaction
    prev = getattr(db, "defer_commit", False)
    sp = "rr_" + new_id()
    db.execute("BEGIN IMMEDIATE" if own else "SAVEPOINT " + sp)
    db.defer_commit = True
    try:
        yield
        db.defer_commit = prev
        if own:
            db.commit()
        else:
            db.execute("RELEASE " + sp)
    except BaseException:
        if own:
            db.rollback()
        elif db.in_transaction:
            db.execute("ROLLBACK TO " + sp)
            db.execute("RELEASE " + sp)
        raise
    finally:
        db.defer_commit = prev


def _check_intact(repo: Repository, rec: DocumentRecord, a: Anchor) -> tuple[str, str] | None:
    if any(x.download_state == "saved" and not x.evidence_id for x in rec.attachments):
        return ("evidence_missing", "附件原件证据引用丢失")
    eids = {rec.evidence_id, *(x.evidence_id for x in rec.attachments if x.evidence_id)}
    if a.evidence_id not in eids:
        return ("evidence_missing", "锚点证据不属于资料版本")
    try:
        for eid in eids:
            read_evidence(repo, eid)
        if rec.body_sha256 and digest(rec.body_text.encode()) != rec.body_sha256:
            return ("evidence_corrupted", "正文摘要不一致")
        if _has_table(repo, "kw_segments") and _q1(
            repo, "SELECT 1 FROM kw_segments WHERE id=?", a.segment_id
        ):
            check_anchor(repo, a.model_dump())
            parts = (
                [rec.body_text]
                if a.source_part == "body"
                else [x.text or "" for x in rec.attachments if x.evidence_id == a.evidence_id]
            )
            return None if any(a.quote in p for p in parts) else ("evidence_corrupted", "摘录缺失")
        seg = next((s for s in segments(repo, rec) if s["segment_id"] == a.segment_id), None)
        if not seg or seg["text"][a.start_offset : a.end_offset] != a.quote:
            return ("evidence_corrupted", "锚点片段或区间不匹配")
    except FileNotFoundError:
        return ("evidence_missing", "证据原件文件丢失")
    except (KeyError, KnowledgeError, ValueError, RuntimeError, OSError) as exc:
        return ("evidence_corrupted", f"证据校验失败：{exc}")
    return None


class _Inspection:
    """Reuse verified anchors only within one watch or disposition, never across writes."""

    def __init__(self, repo: Repository):
        self.repo = repo
        self.kb = Knowledge(repo)
        self.relations = build_relation_context(repo)
        self.cache: dict[str, list[dict[str, Any]]] = {}

    def inspect(self, entry: dict) -> list[dict[str, Any]]:
        anchor = Anchor.model_validate(entry["anchor"])
        key = anchor.model_dump_json()
        if key not in self.cache:
            self.cache[key] = _inspect(self.repo, self.kb, anchor, self.relations)
        return [
            {"dependency_role": entry["role"], "claim_index": entry.get("claim_index"), **f}
            for f in self.cache[key]
        ]


def _inspect(
    repo: Repository, kb: Knowledge, a: Anchor, relations: RelationContext
) -> list[dict[str, Any]]:
    base = a.model_dump(mode="json", exclude={"quote", "text_version_digest"})
    out: list[dict[str, Any]] = []
    row = _q1(repo, "SELECT record_json FROM documents WHERE id=?", a.record_id)
    if row is None:
        out.append({**base, "kind": "evidence_missing", "message": "引用资料记录缺失"})
    else:
        rec = DocumentRecord.model_validate_json(row[0])
        base.update(title=rec.title, document_number=rec.document_number, source_id=rec.source_id)
        dmg = _check_intact(repo, rec, a)
        if dmg:
            out.append({**base, "kind": dmg[0], "message": dmg[1]})
        q_new = (
            "SELECT id,record_json FROM documents WHERE source_id=? AND canonical_url=? "
            "ORDER BY source_version DESC, extraction_version DESC LIMIT 1"
        )
        latest = _q1(repo, q_new, rec.source_id, rec.canonical_url)
        has_new = bool(latest and latest[0] != rec.record_id)
        if has_new and latest:
            fr = DocumentRecord.model_validate_json(latest[1])
            item = {"kind": "new_version", "latest_record_id": str(latest[0])}
            out.append(
                {
                    **base,
                    **item,
                    "quality_state": fr.quality_state,
                    "changed_fields": list(compare_materials(rec, fr).changed_fields),
                    "limitations": sorted(fr.limitations),
                }
            )
        kb_s = kb.source_state(rec.record_id) if kb.available() else None
        att_bad = any(
            x.download_state != "saved" or x.extraction_state != "text" or not x.evidence_id
            for x in rec.attachments
        )
        if (
            rec.quality_state != "validated"
            or rec.limitations
            or att_bad
            or (kb_s in ("blocked", "needs_review") and not dmg and not has_new)
        ):
            item = {"kind": "source_restricted", "quality_state": rec.quality_state}
            out.append({**base, **item, "limitations": sorted(rec.limitations)})
    for w in _relation_warnings(repo, a, context=relations):
        if w.strip():
            out.append({**base, "kind": "relation_warning", "message": w.strip()})
    return out


def _dispositions(repo: Repository, reg_id: str) -> list[dict[str, Any]]:
    sql = "SELECT * FROM research_dispositions WHERE registration_id=? ORDER BY seq ASC"
    out = []
    for r in repo.db.execute(sql, (reg_id,)).fetchall():
        extra = {k: v for k, v in json.loads(r["data_json"]).items() if k != "request_digest"}
        out.append(
            {
                "disposition_id": r["id"],
                "seq": int(r["seq"]),
                "action": r["action"],
                "change_fingerprint": r["change_fingerprint"],
                "replacement_registration_id": r["replacement_registration_id"],
                "created_at": r["created_at"],
                **extra,
            }
        )
    return out


def _evaluate(
    repo: Repository,
    row: sqlite3.Row,
    inspection: _Inspection | None = None,
) -> dict[str, Any]:
    if inspection is None:
        inspection = _Inspection(repo)
    snap, disps = json.loads(row["snapshot_json"]), _dispositions(repo, row["id"])
    entries = list(snap["anchors"]) + [
        {"role": "supplement", "anchor": a}
        for d in disps
        if d["action"] == "supplement"
        for a in d.get("supplement", {}).get("anchors", [])
    ]
    raw = [f for e in entries for f in inspection.inspect(e)]
    findings = [v for _, v in sorted({encoded(f): f for f in raw}.items())]
    fp = fingerprint(findings) if findings else None
    damaged = any(f["kind"] in ("evidence_missing", "evidence_corrupted") for f in findings)
    latest = disps[-1] if disps else None
    sup = next(
        (d["replacement_registration_id"] for d in reversed(disps) if d["action"] == "revised"),
        None,
    )
    ok = (
        latest is not None
        and latest["action"] in ("no_impact", "supplement")
        and latest["change_fingerprint"] == fp
        and not damaged
    )
    if sup:
        status = "superseded"
    elif fp is None:
        status = "clear"
    elif ok and latest is not None:
        status = "handled_" + latest["action"]
    else:
        status = "needs_review"
    if sup:
        action = "查看修订登记及其当前依据。"
    elif damaged:
        action = "核对丢失或损坏的原件。恢复后重新检查，或用完整证据登记修订稿。"
    elif status == "needs_review":
        action = "核对受影响的陈述、原文位置和适用期间，再记录无影响、补证或修订。"
    elif status == "clear":
        action = "当前登记依据未发现需处理的变化。"
    else:
        action = "本次变化已处置，可查阅原报告和处理理由。"
    ctx = snap["draft"].get("context", {})
    return {
        "registration_id": row["id"],
        "next_step": action,
        "detail_argv": ["research", "show", "--id", sup or row["id"]],
        "matter_id": snap["matter_id"],
        "owner": snap["owner"],
        "as_of": snap["draft"]["as_of"],
        "tax_period": ctx.get("tax_period"),
        "filing_date": ctx.get("filing_date"),
        "status": status,
        "needs_review": status == "needs_review",
        "evidence_damaged": damaged,
        "change_fingerprint": fp,
        "revision": latest["seq"] if latest else 0,
        "superseded_by": sup,
        "findings": findings,
    }


def register_research(
    repo: Repository, payload: RegisterRequest | dict[str, Any]
) -> dict[str, Any]:
    req = (
        payload if isinstance(payload, RegisterRequest) else RegisterRequest.model_validate(payload)
    )
    req_dig = fingerprint(req.model_dump(mode="json"))
    with _atomic(repo):
        if req.idempotency_key:
            q = "SELECT id,snapshot_json FROM research_registrations WHERE idempotency_key=?"
            old = _q1(repo, q, req.idempotency_key)
            if old:
                old_s = json.loads(old[1])
                if old_s["request_digest"] != req_dig:
                    raise RegisterError("IDEMPOTENCY_CONFLICT", "相同幂等键对应不同采纳内容")
                return {"registration_id": old[0], "replayed": True, "warnings": []}
        reg_id = req.registration_id or new_id()
        if req.registration_id and _q1(
            repo, "SELECT 1 FROM research_registrations WHERE id=?", reg_id
        ):
            raise RegisterError("DUPLICATE_REGISTRATION", f"登记已存在（{reg_id}），禁止覆盖")
        if req.supersedes_id:
            original = _q1(
                repo, "SELECT matter_key FROM research_registrations WHERE id=?", req.supersedes_id
            )
            if original is None:
                raise RegisterError("SUPERSEDES_NOT_FOUND", f"原登记不存在：{req.supersedes_id}")
            if original["matter_key"] != (req.matter_id or ""):
                raise RegisterError("MATTER_MISMATCH", "修订登记与原登记的事项不一致")
        assessed = assess_and_render(repo, req.draft)
        if assessed["report_state"] != "ai_checked":
            raise RegisterError("DRAFT_NEEDS_REVIEW", "待核实（needs_review）草稿禁止采纳")
        anchors: list[dict[str, Any]] = []
        for idx, (c, info) in enumerate(
            zip(req.draft.claims, assessed["claim_checks"], strict=True), 1
        ):
            anchors.extend(
                {"role": "claim_citation", "claim_index": idx, "anchor": a} for a in info["anchors"]
            )
            for role, group in (("temporal_basis", c.temporal_basis), ("precheck", c.checks)):
                for item in group:
                    for a in item.citations:
                        anchors.append(
                            {"role": role, "claim_index": idx, "anchor": a.model_dump(mode="json")}
                        )
        uniq = {
            a.model_dump_json(): a for a in (Anchor.model_validate(e["anchor"]) for e in anchors)
        }
        relations = build_relation_context(repo)
        rel_w = list(
            dict.fromkeys(
                w.strip()
                for a in uniq.values()
                for w in _relation_warnings(repo, a, context=relations)
                if w.strip()
            )
        )
        md, in_dig = str(assessed["markdown"]), str(assessed["precheck_input_digest"])
        rep_dig = digest(md.encode())
        snap_dig = fingerprint(
            {
                "draft": req.draft.model_dump(mode="json"),
                "anchors": anchors,
                "report_digest": rep_dig,
            }
        )
        mkey = req.matter_id or ""
        if _q1(
            repo,
            "SELECT 1 FROM research_registrations WHERE matter_key=? AND snapshot_digest=?",
            mkey,
            snap_dig,
        ):
            raise RegisterError("DUPLICATE_REGISTRATION", "相同事项与报告快照已登记，禁止覆盖")
        now_s = utc_now().isoformat()
        snap = {
            "request_digest": req_dig,
            "owner": req.owner,
            "rationale": req.rationale,
            "matter_id": req.matter_id,
            "supersedes_id": req.supersedes_id,
            "input_digest": in_dig,
            "report_digest": rep_dig,
            "draft": req.draft.model_dump(mode="json"),
            "report_markdown": md,
            "anchors": anchors,
        }
        vals = (reg_id, req.idempotency_key, mkey, snap_dig, encoded(snap), now_s)
        repo.db.execute("INSERT INTO research_registrations VALUES(?,?,?,?,?,?)", vals)
        audit = {
            "registration_id": reg_id,
            "input_digest": in_dig,
            "report_digest": rep_dig,
            "snapshot_digest": snap_dig,
            "as_of": req.draft.as_of,
            "anchor_count": len(anchors),
            "has_matter_id": bool(req.matter_id),
            "matter_digest": digest(req.matter_id.encode()) if req.matter_id else None,
            "owner_digest": digest(req.owner.encode()),
            "supersedes_id": req.supersedes_id,
            "relation_warning_count": len(rel_w),
        }
        repo.audit(None, "research_registered", audit)
    return {
        "registration_id": reg_id,
        "replayed": False,
        "revision": 0,
        "input_digest": in_dig,
        "report_digest": rep_dig,
        "snapshot_digest": snap_dig,
        "anchor_count": len(anchors),
        "created_at": now_s,
        "warnings": rel_w,
    }


def _rows(repo: Repository, registration_id: str | None = None) -> list[sqlite3.Row]:
    if not (
        _has_table(repo, "research_registrations") and _has_table(repo, "research_dispositions")
    ):
        if registration_id is not None:
            raise KeyError(f"研究登记不存在: {registration_id}")
        return []
    if registration_id is not None:
        r = repo.db.execute(
            "SELECT * FROM research_registrations WHERE id=?", (registration_id,)
        ).fetchall()
        if not r:
            raise KeyError(f"研究登记不存在: {registration_id}")
        return r
    return repo.db.execute(
        "SELECT * FROM research_registrations ORDER BY created_at DESC, id ASC"
    ).fetchall()


def watch_registrations(
    repo: Repository,
    *,
    registration_id: str | None = None,
    matter_id: str | None = None,
    owner: str | None = None,
    only_needs_review: bool = False,
) -> dict[str, Any]:
    rows = _rows(repo, registration_id)
    inspection = _Inspection(repo) if rows else None
    items = [
        _evaluate(repo, r, inspection)
        for r in rows
        if (matter_id is None or r["matter_key"] == matter_id)
        and (owner is None or json.loads(r["snapshot_json"])["owner"] == owner)
    ]
    needs = [i["registration_id"] for i in items if i["needs_review"]]
    return {
        "total": len(items),
        "needs_review_count": len(needs),
        "superseded_count": sum(i["status"] == "superseded" for i in items),
        "needs_review_ids": needs,
        "items": [i for i in items if i["needs_review"]] if only_needs_review else items,
    }


def show_registration(repo: Repository, registration_id: str) -> dict[str, Any]:
    row = _rows(repo, registration_id)[0]
    snap = {k: v for k, v in json.loads(row["snapshot_json"]).items() if k != "request_digest"}
    ctx = snap["draft"].get("context", {})
    return {
        "registration_id": row["id"],
        "snapshot_digest": row["snapshot_digest"],
        "created_at": row["created_at"],
        "as_of": snap["draft"]["as_of"],
        "tax_period": ctx.get("tax_period"),
        "filing_date": ctx.get("filing_date"),
        **snap,
        "dispositions": _dispositions(repo, registration_id),
        "watch": _evaluate(repo, row),
    }


def _validate_supplement(
    repo: Repository, rids: list[str], anchors: list[Anchor], relations: RelationContext
) -> dict[str, Any]:
    out: list[Anchor] = []
    flds = (
        "segment_id",
        "record_id",
        "evidence_id",
        "source_part",
        "text_version_digest",
        "page_number",
    )
    try:
        for a in anchors:
            cit = Citation(
                record_id=a.record_id, evidence_id=a.evidence_id, quote=a.quote, anchor=a
            )
            out.append(verified_anchor(repo, cit)[1])
        for rid in rids:
            rec = repo.get_document(rid)
            _source_available(repo, rec)
            parts = segments(repo, rec)
            if not parts:
                raise ValueError(f"缺少文本片段：{rid}")
            for s in parts:
                out.append(
                    Anchor(
                        **{k: s[k] for k in flds},
                        quote=s["text"],
                        start_offset=0,
                        end_offset=len(s["text"]),
                    )
                )
    except (ValueError, KeyError, OSError, RuntimeError) as exc:
        raise RegisterError("SUPPLEMENT_INVALID", f"补证依据校验失败：{exc}") from exc
    uniq = {a.model_dump_json(): a for a in out}
    for a in uniq.values():
        if _relation_warnings(repo, a, context=relations):
            raise RegisterError("SUPPLEMENT_INVALID", f"补证依据存在跨站待核关系：{a.record_id}")
    return {
        "record_ids": list(dict.fromkeys(a.record_id for a in uniq.values())),
        "anchors": [a.model_dump(mode="json") for a in uniq.values()],
    }


def dispose_registration(
    repo: Repository, payload: DisposeRequest | dict[str, Any]
) -> dict[str, Any]:
    req = payload if isinstance(payload, DisposeRequest) else DisposeRequest.model_validate(payload)
    req_dig = fingerprint(req.model_dump(mode="json"))
    with _atomic(repo):
        reg = _q1(repo, "SELECT * FROM research_registrations WHERE id=?", req.registration_id)
        if reg is None:
            raise KeyError(f"研究登记不存在: {req.registration_id}")
        q_old = "SELECT id,seq,action,data_json FROM research_dispositions WHERE registration_id=? AND idempotency_key=?"
        old = _q1(repo, q_old, req.registration_id, req.idempotency_key)
        if old:
            if json.loads(old[3]).get("request_digest") != req_dig:
                raise RegisterError("IDEMPOTENCY_CONFLICT", "相同幂等键对应不同处置内容")
            return {
                "disposition_id": old[0],
                "registration_id": req.registration_id,
                "seq": int(old[1]),
                "action": old[2],
                "replayed": True,
            }
        inspection = _Inspection(repo)
        w = _evaluate(repo, reg, inspection)
        if w["status"] == "superseded":
            raise RegisterError("ALREADY_SUPERSEDED", "该登记已由新登记替代，禁止继续处置")
        if req.expected_revision != w["revision"]:
            raise RegisterError(
                "REVISION_CONFLICT",
                f"修订号冲突：期望 {req.expected_revision}，当前 {w['revision']}",
            )
        if not w["findings"] or not w["change_fingerprint"]:
            raise RegisterError("NO_PENDING_CHANGE", "当前无待处置变化")
        if not w["needs_review"]:
            raise RegisterError("ALREADY_HANDLED", "当前变化指纹已处置完成")
        if req.change_fingerprint != w["change_fingerprint"]:
            raise RegisterError("FINGERPRINT_MISMATCH", "变化指纹不匹配，请重新 watch")
        supp: dict[str, Any] = {}
        if req.action in ("no_impact", "supplement") and w["evidence_damaged"]:
            raise RegisterError("EVIDENCE_DAMAGED", "原证据丢失或损坏，不能用无影响或补证清除提醒")
        if req.action == "supplement":
            supp = _validate_supplement(
                repo, req.supplement_record_ids, req.supplement_anchors, inspection.relations
            )
        if req.action == "revised":
            rep = _q1(
                repo,
                "SELECT * FROM research_registrations WHERE id=?",
                req.replacement_registration_id,
            )
            if rep is None:
                raise RegisterError(
                    "REPLACEMENT_INVALID", f"修订新登记不存在：{req.replacement_registration_id}"
                )
            if (
                json.loads(rep["snapshot_json"]).get("supersedes_id") != req.registration_id
                or rep["matter_key"] != reg["matter_key"]
            ):
                raise RegisterError("REPLACEMENT_INVALID", "修订稿必须指向本事项的原登记")
            rw = _evaluate(repo, rep, inspection)
            if rw["status"] == "superseded" or rw["needs_review"] or rw["evidence_damaged"]:
                raise RegisterError(
                    "REPLACEMENT_INVALID", f"修订新登记不可用：{req.replacement_registration_id}"
                )
        disp_id, seq, now_s = new_id(), w["revision"] + 1, utc_now().isoformat()
        data = {
            "request_digest": req_dig,
            "owner": req.owner,
            "reason": req.reason,
            "findings": w["findings"],
            "supplement": supp,
        }
        vals = (
            disp_id,
            req.registration_id,
            seq,
            req.idempotency_key,
            req.action,
            req.change_fingerprint,
            req.replacement_registration_id,
            encoded(data),
            now_s,
        )
        repo.db.execute("INSERT INTO research_dispositions VALUES(?,?,?,?,?,?,?,?,?)", vals)
        audit = {
            "disposition_id": disp_id,
            "registration_id": req.registration_id,
            "seq": seq,
            "action": req.action,
            "change_fingerprint": req.change_fingerprint,
            "owner_digest": digest(req.owner.encode()),
            "supplement_anchor_count": len(supp.get("anchors", [])),
            "replacement_registration_id": req.replacement_registration_id,
        }
        repo.audit(None, "research_disposed", audit)
    return {
        "disposition_id": disp_id,
        "registration_id": req.registration_id,
        "seq": seq,
        "action": req.action,
        "change_fingerprint": req.change_fingerprint,
        "replacement_registration_id": req.replacement_registration_id,
        "replayed": False,
        "created_at": now_s,
    }


def add_research_parsers(sub: argparse._SubParsersAction) -> None:
    sub.add_parser("register", help="人工确认并采纳登记研究报告").add_argument(
        "--file", required=True, type=Path
    )
    for name, text in (("watch", "只读检查研究报告依赖变化"), ("list", "只读列出已采纳研究报告")):
        cmd = sub.add_parser(name, help=text)
        if name == "watch":
            cmd.add_argument("--id")
        cmd.add_argument("--matter")
        cmd.add_argument("--owner")
        cmd.add_argument("--only-needs-review", action="store_true")
    sub.add_parser("show", help="只读回看研究登记快照与处置历史").add_argument(
        "--id", required=True
    )
    sub.add_parser("dispose", help="追加绑定变化指纹的处置记录").add_argument(
        "--file", required=True, type=Path
    )


def run_read_command(repo: Repository, args: argparse.Namespace) -> OperationResponse:
    if args.action == "show":
        data = show_registration(repo, args.id)
    else:
        data = watch_registrations(
            repo,
            registration_id=getattr(args, "id", None),
            matter_id=args.matter,
            owner=args.owner,
            only_needs_review=args.only_needs_review,
        )
        if args.action == "list":
            items = [{k: v for k, v in i.items() if k != "findings"} for i in data["items"]]
            data = {
                "total": len(items),
                "needs_review_count": sum(i["needs_review"] for i in items),
                "items": items,
            }
    return OperationResponse(operation=f"research {args.action}", status="COMPLETED", data=data)


def run_write_cli(root: Path, args: argparse.Namespace) -> OperationResponse:
    raw = args.file.read_text(encoding="utf-8")
    req: RegisterRequest | DisposeRequest
    if args.action == "register":
        req = RegisterRequest.model_validate_json(raw)
    elif args.action == "dispose":
        req = DisposeRequest.model_validate_json(raw)
    else:
        raise ValueError(f"未知研究写入命令: {args.action}")
    if not (root / "database.sqlite3").is_file():
        raise FileNotFoundError("任务数据库不存在；请先采集资料")
    with data_lock(root), closing(Repository(root)) as repo:
        if isinstance(req, RegisterRequest):
            res = register_research(repo, req)
            return OperationResponse(
                operation="research register",
                status="REGISTERED",
                data=res,
                warnings=res.get("warnings", []),
            )
        return OperationResponse(
            operation="research dispose", status="DISPOSED", data=dispose_registration(repo, req)
        )
