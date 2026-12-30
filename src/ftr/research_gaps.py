"""只读历史检索与检索诊断、附件预检、主证资格判断及问题驱动补证清单。"""

from __future__ import annotations

import re
import unicodedata
from contextlib import closing
from datetime import date
from pathlib import Path
from typing import Any, Literal, NamedTuple

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ftr.diagnostics import safe_url
from ftr.knowledge.indexing import read_evidence
from ftr.knowledge.relations import (
    RelationContext,
    build_relation_context,
    change_candidates,
    source_warnings,
)
from ftr.knowledge.service import Knowledge
from ftr.models import Attachment, DocumentRecord, OfficialTarget, TaskRequest
from ftr.policy import policy_identity
from ftr.repository import Repository
from ftr.research_checks import is_draft_record, post_cutoff_info

_GENERIC_ATT = frozenset({"附件", "所涉附件", "全部附件", "相关附件"})
_ATT_LIMITS = frozenset(
    {
        "部分附件未保存",
        "主附件原件已登记，但内容尚未解析",
        "主内容可能位于未解析附件",
        "PDF 解析产生警告，内容完整性待复核",
    }
)
_CN_NUM = dict(zip("零〇一二三四五六七八九", [0, 0, 1, 2, 3, 4, 5, 6, 7, 8, 9]))
_CN_UNIT = {"十": 10, "百": 100, "千": 1000}
_NUM_CH = "0-9一二三四五六七八九十百千万零〇"
_TOKEN_RE = re.compile(rf"第(?:[（(]([{_NUM_CH}]+)[）)]|([{_NUM_CH}]+))(章|节|条|款|项|目|点)")
_NO_REF = r"(?!之|的|规定|所称|所述|有关|修改|废止|执行|适用)"
_MAX_URLS = 100
_RANK = {
    "located": 6,
    "uncertain": 5,
    "clause_not_found": 4,
    "attachment_unreadable": 3,
    "attachment_missing": 2,
    "body_unreadable": 1,
    "unverified_record": 0,
}
_SEARCH_TEXT = {
    "empty_store_uncovered": ("资料库未初始化或为空。", "明确来源与日期后采集并复核。"),
    "no_match": ("库非空但无匹配记录。", "更换文号/关键词或运行 research gaps。"),
    "history_hit_newer_pending": (
        "旧版已审但新版待复核。",
        "用 search --history 核查状态并复核新版。",
    ),
    "attachment_unreadable": (
        "命中资料附件不可读，门禁阻断。",
        "未下载续跑补齐，不可解析原件人工核对。",
    ),
    "restricted": ("命中资料受限、待审或未过主证门禁。", "先完成复核或解除限制。"),
    "matched_with_warnings": (
        "已返回最新已审记录，但另有待审或受限缺口。",
        "仅引用 citable=true 记录并处理缺口。",
    ),
    "matched": ("命中最新已审可引用资料。", "核对条款与后续变化后用于研究。"),
}


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class _Ver(NamedTuple):
    record: DocumentRecord
    source_version: int
    extraction_version: int
    policy_key: str
    identity_status: str


def _doc_key(number: str, title: str = "") -> tuple[str, str]:
    ident = policy_identity(number, title, "input")
    if ident["identity_status"] != "candidate":
        raise ValueError("文号必须为可解析的标准官方文号")
    return str(ident["policy_key"]), str(ident["normalized_number"])


def _unique_text(values: list[str], name: str) -> None:
    cleaned = [v.strip() for v in values]
    if any(not v for v in cleaned) or len(cleaned) != len(set(cleaned)):
        raise ValueError(f"{name} 不能包含空白或重复项")


class ClauseRequirement(_Strict):
    clause: str = Field(min_length=1, max_length=200)
    target_part: Literal["body", "attachment", "any"] = "any"
    attachment_label_hint: str | None = Field(default=None, max_length=200)
    purpose: str = Field(default="", max_length=500)

    @model_validator(mode="after")
    def _check(self) -> ClauseRequirement:
        if not self.clause.strip():
            raise ValueError("条款不能为空")
        if self.attachment_label_hint is not None and not self.attachment_label_hint.strip():
            raise ValueError("attachment_label_hint 不能为空白")
        return self


class AuthorityRequirement(_Strict):
    requirement_id: str = Field(min_length=1, max_length=100)
    document_number: str = Field(min_length=1, max_length=200)
    title: str | None = Field(default=None, max_length=500)
    clauses: list[ClauseRequirement] = Field(min_length=1, max_length=50)
    required_facts: list[str] = Field(default_factory=list, max_length=50)
    check_subsequent_changes: bool = True
    subsequent_change_note: str | None = Field(default=None, max_length=500)
    official_urls: list[OfficialTarget] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def _check(self) -> AuthorityRequirement:
        if not self.requirement_id.strip():
            raise ValueError("requirement_id 不能为空")
        key, _ = _doc_key(self.document_number, self.title or "")
        _unique_text(self.required_facts, "required_facts")
        seen: set[tuple[str, str]] = set()
        for t in self.official_urls:
            if (t.source_id, t.url) in seen:
                raise ValueError("核验项内 official_urls 重复")
            seen.add((t.source_id, t.url))
            if t.document_number and _doc_key(t.document_number, t.title)[0] != key:
                raise ValueError("official_urls 文号与核验项不一致")
        return self


class RelationCheck(_Strict):
    check_id: str = Field(min_length=1, max_length=100)
    source_document_number: str = Field(min_length=1, max_length=200)
    target_document_number: str = Field(min_length=1, max_length=200)
    relation_type: Literal[
        "partial_amendment", "amendment_scope", "supersedes", "cross_reference"
    ] = "partial_amendment"
    scope: str = Field(min_length=1, max_length=500)

    @model_validator(mode="after")
    def _check(self) -> RelationCheck:
        if not self.check_id.strip() or not self.scope.strip():
            raise ValueError("check_id 与 scope 不能为空")
        if _doc_key(self.source_document_number)[0] == _doc_key(self.target_document_number)[0]:
            raise ValueError("核验关系的源文号与目标文号不能相同")
        return self


class ResearchGapRequest(_Strict):
    question: str = Field(min_length=1, max_length=2000)
    as_of: date | None = None
    tax_period: str | None = Field(default=None, max_length=200)
    required_facts: list[str] = Field(default_factory=list, max_length=100)
    known_facts: dict[str, str] = Field(default_factory=dict)
    requirements: list[AuthorityRequirement] = Field(min_length=1, max_length=100)
    official_urls: list[OfficialTarget] = Field(default_factory=list, max_length=100)
    relation_checks: list[RelationCheck] = Field(default_factory=list, max_length=50)

    @model_validator(mode="after")
    def _check(self) -> ResearchGapRequest:
        if not self.question.strip():
            raise ValueError("研究问题不能为空")
        _unique_text(self.required_facts, "required_facts")
        if any(not k.strip() for k in self.known_facts):
            raise ValueError("known_facts 键名不能为空")
        _unique_text([r.requirement_id for r in self.requirements], "requirement_id")
        _unique_text([r.check_id for r in self.relation_checks], "check_id")
        merged: dict[tuple[str, str], dict[str, Any]] = {}
        for t in [*self.official_urls, *(u for r in self.requirements for u in r.official_urls)]:
            key, dumped = (t.source_id, t.url), t.model_dump(mode="json")
            if key in merged and merged[key] != dumped:
                raise ValueError("official_urls 存在内容冲突的重复条目")
            merged[key] = dumped
        if len(merged) > _MAX_URLS:
            raise ValueError(f"official_urls 总数不能超过 {_MAX_URLS}")
        return self


def _cn_to_int(raw: str) -> int | None:
    text = unicodedata.normalize("NFKC", raw).strip()
    if text.isdigit():
        return int(text) if int(text) > 0 else None
    total = cur = 0
    for ch in text:
        if ch in _CN_NUM:
            cur = _CN_NUM[ch]
        elif ch in _CN_UNIT:
            total, cur = total + (cur or 1) * _CN_UNIT[ch], 0
        else:
            return None
    return (total + cur) if (total + cur) > 0 else None


def _num_alt(num: int) -> str:
    if not 0 < num < 10000:
        return str(num)
    digits, units, zero = "零一二三四五六七八九", ["", "十", "百", "千"], False
    parts: list[str] = []
    s = str(num)
    for i, ch in enumerate(s):
        d, pos = int(ch), len(s) - i - 1
        if d == 0:
            zero = bool(parts)
        else:
            if zero:
                parts.append("零")
                zero = False
            parts.append("十" if d == 1 and pos == 1 and not parts else digits[d] + units[pos])
    cn = "".join(parts)
    vs = {str(num), cn, *({"一" + cn} if 10 <= num <= 19 else set())}
    return "|".join(sorted(vs, key=len, reverse=True))


def _evidence_ok(repo: Repository, eid: str | None, cache: dict[str, bool] | None = None) -> bool:
    if not eid:
        return False
    if cache is not None and eid in cache:
        return cache[eid]
    try:
        read_evidence(repo, eid)
        ok = True
    except (ValueError, KeyError, OSError, RuntimeError):
        ok = False
    if cache is not None:
        cache[eid] = ok
    return ok


def evaluate_source_state(
    repo: Repository,
    record: DocumentRecord,
    *,
    is_latest: bool = True,
    verify_evidence: bool = True,
    evidence_cache: dict[str, bool] | None = None,
) -> str:
    """直接复用 Knowledge.source_state；旧库走等价门禁；非最新历史只读浏览时不读历史原件。"""
    att_bad = any(
        a.download_state != "saved" or a.extraction_state != "text" for a in record.attachments
    )
    if record.quality_state != "validated" or record.limitations or att_bad:
        return "blocked"
    if not is_latest and not verify_evidence:
        return "needs_review"
    knowledge = Knowledge(repo)
    eids = [record.evidence_id, *(a.evidence_id for a in record.attachments if a.evidence_id)]
    if knowledge.available():
        state = str(knowledge.source_state(record.record_id))
        if state in ("checked", "needs_review") and evidence_cache is not None:
            for eid in eids:
                evidence_cache[eid] = True
        return state
    if any(not _evidence_ok(repo, eid, evidence_cache) for eid in eids):
        return "blocked"
    latest = repo.db.execute(
        "SELECT id FROM documents WHERE source_id=? AND canonical_url=? "
        "ORDER BY source_version DESC,extraction_version DESC LIMIT 1",
        (record.source_id, record.canonical_url),
    ).fetchone()
    return "checked" if latest and latest[0] == record.record_id else "needs_review"


def _att_reason(att: Attachment, intact: bool) -> str | None:
    if att.download_state != "saved" or not att.evidence_id:
        return {"blocked": "附件下载受阻", "failed": "附件下载失败"}.get(
            att.download_state, "附件未保存"
        )
    if not intact:
        return "附件原件缺失或校验失败"
    if att.extraction_state != "text":
        return {
            "unsupported": "附件格式暂不支持文本提取",
            "scanned": "附件为扫描件，未提取文本",
            "failed": "附件文本提取失败",
        }.get(att.extraction_state, "附件尚未提取文本")
    return None if (att.text or "").strip() else "附件提取文本为空"


def attachment_preflight(
    repo: Repository,
    record: DocumentRecord,
    *,
    verify_evidence: bool = True,
    evidence_cache: dict[str, bool] | None = None,
) -> dict[str, Any]:
    """附件预检：仅对可读候选附件校验哈希，避免未解析附件或无关记录重复读盘。"""
    items: list[dict[str, Any]] = []
    reasons: list[str] = []
    readable_cnt = missing_dl = 0
    for att in record.attachments:
        saved = att.download_state == "saved" and bool(att.evidence_id)
        missing_dl += int(not saved)
        check_hash = saved and verify_evidence and att.extraction_state == "text"
        intact = _evidence_ok(repo, att.evidence_id, evidence_cache) if check_hash else saved
        reason = _att_reason(att, intact)
        readable_cnt += int(reason is None)
        if reason and reason not in reasons:
            reasons.append(reason)
        items.append(
            {
                "label": att.label,
                "url": safe_url(att.url),
                "content_role": att.content_role,
                "download_state": att.download_state,
                "extraction_state": att.extraction_state,
                "evidence_id": att.evidence_id,
                "readable": reason is None,
                "blocking_reason": reason,
            }
        )
    return {
        "total": len(items),
        "readable_count": readable_cnt,
        "missing_download_count": missing_dl,
        "has_unreadable": readable_cnt < len(items),
        "blocking_reasons": reasons,
        "items": items,
    }


def _after_as_of(record: DocumentRecord, as_of: date | None) -> str:
    info = post_cutoff_info(record, as_of) if as_of else None
    return f"{info[0]}({info[1]})" if info else ""


def assess_record_eligibility(
    repo: Repository,
    record: DocumentRecord,
    *,
    as_of: date | None = None,
    is_latest: bool = True,
    verify_evidence: bool = True,
    evidence_cache: dict[str, bool] | None = None,
    relations: RelationContext | None = None,
    check_clauses_separately: bool = False,
) -> dict[str, Any]:
    """复用来源资格检查，另核对草案、资料截止日和相关政策变化。"""
    s_state = evaluate_source_state(
        repo,
        record,
        is_latest=is_latest,
        verify_evidence=verify_evidence,
        evidence_cache=evidence_cache,
    )
    check_files = verify_evidence and (record.quality_state == "validated" or s_state == "checked")
    body_intact = _evidence_ok(repo, record.evidence_id, evidence_cache) if check_files else True
    body_ok = bool(record.body_text.strip()) and body_intact
    att_info = attachment_preflight(
        repo, record, verify_evidence=check_files, evidence_cache=evidence_cache
    )
    is_draft = is_draft_record(record)
    after_detail = _after_as_of(record, as_of)
    after_as_of = bool(after_detail)

    reasons: list[str] = []
    if record.quality_state != "validated":
        reasons.append(
            {"collected": "待语义复核", "quarantined": "隔离受限", "rejected": "复核拒绝"}[
                record.quality_state
            ]
        )
    if not is_latest:
        reasons.append("非最新版本，存在更新版本未核验")
    if is_draft:
        reasons.append("草案不能作为合格主证，须待核")
    if after_as_of:
        reasons.append(f"{after_detail}晚于截止日 {as_of}，不能作为合格主证，须待核")
    if record.limitations:
        reasons.append("内容限制：" + "；".join(record.limitations))
    if not body_intact:
        reasons.append("正文原件缺失或校验失败")
    elif not record.body_text.strip():
        reasons.append("正文为空")
    if att_info["has_unreadable"]:
        reasons.append("附件不可读：" + "；".join(att_info["blocking_reasons"]))
    if s_state != "checked" and not reasons:
        reasons.append(f"Knowledge.source_state={s_state}")

    hard_blocked = (
        s_state == "blocked"
        or record.quality_state != "validated"
        or not body_ok
        or att_info["has_unreadable"]
    )
    needs_review = is_draft or after_as_of or not is_latest or s_state == "needs_review"
    if not hard_blocked and is_latest:
        ctx = relations if relations is not None else build_relation_context(repo)
        risks = source_warnings(repo, record, ctx)
        if not check_clauses_separately:
            risks.extend(change_candidates(ctx, record))
        if risks:
            reasons.extend(risks)
            needs_review = True
    eligible = (not hard_blocked) and (not needs_review) and s_state == "checked"
    return {
        "eligible": eligible,
        "status": "eligible" if eligible else "blocked" if hard_blocked else "needs_review",
        "source_state": s_state,
        "is_draft": is_draft,
        "after_as_of": after_as_of,
        "body_readable": body_ok,
        "body_evidence_intact": body_intact,
        "attachment_preflight": att_info,
        "reasons": list(dict.fromkeys(reasons)),
    }


def _load_chains(repo: Repository) -> tuple[list[tuple[str, str, list[_Ver]]], int]:
    rows = repo.db.execute(
        "SELECT source_id,canonical_url,source_version,extraction_version,record_json "
        "FROM documents ORDER BY source_id,canonical_url,source_version DESC,extraction_version DESC"
    ).fetchall()
    grouped: dict[tuple[str, str], list[_Ver]] = {}
    for r in rows:
        doc = DocumentRecord.model_validate_json(r["record_json"])
        ident = policy_identity(doc.document_number, doc.title, doc.record_id)
        ver = _Ver(
            doc,
            int(r["source_version"]),
            int(r["extraction_version"]),
            str(ident["policy_key"]),
            str(ident["identity_status"]),
        )
        grouped.setdefault((r["source_id"], r["canonical_url"]), []).append(ver)
    return [(s, u, vs) for (s, u), vs in grouped.items()], len(rows)


def _matches_query(ver: _Ver, query: str, qid: dict[str, Any]) -> bool:
    doc = ver.record
    return (
        query in doc.title
        or query in doc.body_text
        or query in (doc.document_number or "")
        or any(query in (a.text or "") for a in doc.attachments if a.extraction_state == "text")
        or (
            qid["identity_status"] == "candidate"
            and ver.identity_status == "candidate"
            and ver.policy_key == qid["policy_key"]
        )
    )


def _record_brief(
    ver: _Ver,
    elig: dict[str, Any],
    *,
    matched_query: bool | None = None,
    historical_body: bool = False,
    hist_pending: bool | None = None,
) -> dict[str, Any]:
    """公共身份与状态摘要；待审/受限记录绝不包含正文或附件全文。"""
    doc = ver.record
    out: dict[str, Any] = {
        "record_id": doc.record_id,
        "source_id": doc.source_id,
        "canonical_url": safe_url(doc.canonical_url),
        "title": doc.title,
        "document_number": doc.document_number,
        "content_stage": doc.content_stage,
        "issued_date": doc.issued_date.isoformat() if doc.issued_date else None,
        "published_date": doc.published_date.isoformat() if doc.published_date else None,
        "source_version": ver.source_version,
        "extraction_version": ver.extraction_version,
        "quality_state": doc.quality_state,
        "source_state": elig["source_state"],
        "eligibility_status": elig["status"],
        "citable": elig["eligible"],
        "citable_reasons": elig["reasons"],
        "attachment_preflight": elig["attachment_preflight"],
    }
    if matched_query is not None:
        out["matched_query"] = matched_query
    if hist_pending is not None:
        out["has_historical_validated_with_newer_pending"] = hist_pending
    if historical_body and doc.quality_state == "validated":
        out.update(historical_only=True, research_usable=False, body_text=doc.body_text)
    return out


def _history_entry(
    repo: Repository,
    sid: str,
    url: str,
    versions: list[_Ver],
    l_hit: bool,
    o_hits: list[_Ver],
    is_hp: bool,
    ret_ids: set[str],
    cache: dict[str, bool],
    elig_cache: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    latest, older = versions[0], versions[1:]
    l_elig = elig_cache.get(latest.record.record_id) or assess_record_eligibility(
        repo,
        latest.record,
        verify_evidence=(latest.record.quality_state == "validated"),
        evidence_cache=cache,
    )
    status = (
        "history_hit_newer_pending"
        if is_hp
        else "attachment_unreadable"
        if l_elig["attachment_preflight"]["has_unreadable"]
        else "matched"
        if l_elig["eligible"] and latest.record.record_id in ret_ids
        else "restricted"
    )
    hist_val: list[dict[str, Any]] = []
    other_vers: list[dict[str, Any]] = []
    for v in older:
        v_elig = assess_record_eligibility(
            repo, v.record, is_latest=False, verify_evidence=False, evidence_cache=cache
        )
        is_val = v.record.quality_state == "validated"
        brief = _record_brief(v, v_elig, matched_query=v in o_hits, historical_body=is_val)
        (hist_val if is_val else other_vers).append(brief)
    return {
        "source_id": sid,
        "canonical_url": safe_url(url),
        "policy_key": latest.policy_key,
        "document_number": latest.record.document_number,
        "title": latest.record.title,
        "status": status,
        "latest": _record_brief(latest, l_elig, matched_query=l_hit),
        "historical_validated": hist_val,
        "other_versions": other_vers,
    }


def search_with_diagnostics(
    root: Path, query: str, *, include_limited: bool = False, include_history: bool = False
) -> dict[str, Any]:
    """只读检索与缺口诊断；默认仅最新已审，不为无关记录或无关历史读取原件文件。"""
    store_state: Literal["missing", "empty", "ready"] = "missing"
    total_docs = citable = hist_pending = restricted = att_unreadable = total_hits = 0
    att_primary = False
    returned: list[DocumentRecord] = []
    preflights: list[dict[str, Any]] = []
    history: list[dict[str, Any]] = []

    if (root / "database.sqlite3").is_file():
        with closing(Repository(root, readonly=True)) as repo:
            chains, total_docs = _load_chains(repo)
            store_state = "empty" if total_docs == 0 else "ready"
            if total_docs > 0:
                returned = repo.search(query, include_limited=include_limited)
                qid = policy_identity(query, "", "query")
                cache: dict[str, bool] = {}
                elig_cache: dict[str, dict[str, Any]] = {}
                ver_by_id = {vs[0].record.record_id: vs[0] for _, _, vs in chains}
                relations = build_relation_context(repo) if returned else None
                for doc in returned:
                    elig = assess_record_eligibility(
                        repo, doc, evidence_cache=cache, relations=relations
                    )
                    elig_cache[doc.record_id] = elig
                    citable += int(elig["eligible"])
                    if not elig["eligible"]:
                        if elig["attachment_preflight"]["has_unreadable"]:
                            att_unreadable, att_primary = att_unreadable + 1, True
                        else:
                            restricted += 1
                    preflights.append(_record_brief(ver_by_id[doc.record_id], elig))

                ret_ids = {d.record_id for d in returned}
                total_hits = len(returned)
                for sid, url, versions in chains:
                    latest, older = versions[0], versions[1:]
                    l_hit = _matches_query(latest, query, qid)
                    o_hits = [v for v in older if _matches_query(v, query, qid)]
                    if not l_hit and not o_hits:
                        continue  # 无关链与无关历史零磁盘 I/O。
                    older_val = [v for v in older if v.record.quality_state == "validated"]
                    is_hp = latest.record.quality_state == "collected" and bool(
                        any(v.record.quality_state == "validated" for v in o_hits)
                        or (l_hit and older_val)
                    )
                    if latest.record.record_id not in ret_ids:
                        total_hits += 1
                        att_m = attachment_preflight(repo, latest.record, verify_evidence=False)
                        att_only_q = (
                            latest.record.quality_state == "quarantined"
                            and att_m["has_unreadable"]
                            and bool(latest.record.limitations)
                            and all(x in _ATT_LIMITS for x in latest.record.limitations)
                        )
                        if is_hp:
                            hist_pending += 1
                        elif att_only_q:
                            att_unreadable, att_primary, restricted = (
                                att_unreadable + 1,
                                True,
                                restricted + 1,
                            )
                        else:
                            restricted += 1
                            att_unreadable += int(att_m["has_unreadable"])
                    if include_history:
                        history.append(
                            _history_entry(
                                repo,
                                sid,
                                url,
                                versions,
                                l_hit,
                                o_hits,
                                is_hp,
                                ret_ids,
                                cache,
                                elig_cache,
                            )
                        )

    flags = [
        k
        for k, on in (
            ("history_hit_newer_pending", hist_pending > 0),
            ("attachment_unreadable", att_unreadable > 0),
            ("restricted", restricted > 0),
        )
        if on
    ]
    if store_state != "ready":
        code, flags = "empty_store_uncovered", ["empty_store_uncovered"]
    elif total_hits == 0:
        code, flags = "no_match", ["no_match"]
    elif citable == 0:
        code = (
            "history_hit_newer_pending"
            if hist_pending > 0
            else "attachment_unreadable"
            if att_primary
            else "restricted"
        )
    else:
        code = "matched_with_warnings" if flags else "matched"
        flags = flags or ["matched"]
    msg, step = _SEARCH_TEXT[code]

    out: dict[str, Any] = {
        "records": [d.model_dump(mode="json") for d in returned],
        "history_mode": include_history,
        "diagnostics": {
            "code": code,
            "flags": flags,
            "store_state": store_state,
            "total_documents": total_docs,
            "returned_count": len(returned),
            "citable_count": citable,
            "history_hit_newer_pending_count": hist_pending,
            "restricted_count": restricted,
            "attachment_unreadable_count": att_unreadable,
            "record_preflight": preflights,
            "history_hint": (not include_history) and hist_pending > 0,
            "message": msg,
            "next_step": step,
        },
    }
    if include_history:
        out["history"] = history
    return out


def _heading_pats(num: int, unit: str, *, allow_row: bool) -> list[re.Pattern[str]]:
    alt = _num_alt(num)
    pats = [
        re.compile(
            rf"(?:^|\n)[ \t\u3000]*第(?:[（(](?:{alt})[）)]|(?:{alt}))(?![{_NUM_CH}]){re.escape(unit)}{_NO_REF}"
        )
    ]
    if allow_row and unit == "项":
        pats.append(re.compile(rf"(?:^|\n)[ \t\u3000|│┃]*{num}(?=[ \t]*[、.．\)）\t|│┃]|[ \t]+\S)"))
    return pats


def _mention_pat(num: int, unit: str) -> re.Pattern[str]:
    alt = _num_alt(num)
    return re.compile(
        rf"(?<![{_NUM_CH}])第(?:[（(](?:{alt})[）)]|(?:{alt}))(?![{_NUM_CH}]){re.escape(unit)}"
    )


def _match_clause_text(
    text: str, clause: str, *, allow_row: bool
) -> Literal["located", "uncertain", "clause_not_found"]:
    """段首定位条款；文中转引或无显式标识的子款均标 uncertain（待核），绝不降级误报命中。"""
    norm_text = unicodedata.normalize("NFKC", text)
    norm_clause = unicodedata.normalize("NFKC", clause).strip()
    tokens = [
        (num, m.group(3))
        for m in _TOKEN_RE.finditer(norm_clause)
        if (num := _cn_to_int(m.group(1) or m.group(2))) is not None
    ]
    if not tokens:
        if re.search(rf"(?:^|\n)[ \t\u3000]*{re.escape(norm_clause)}", norm_text):
            return "located"
        return "uncertain" if norm_clause in norm_text else "clause_not_found"
    if len(tokens) == 1:
        num, unit = tokens[0]
        if any(p.search(norm_text) for p in _heading_pats(num, unit, allow_row=allow_row)):
            return "located"
        return "uncertain" if _mention_pat(num, unit).search(norm_text) else "clause_not_found"

    p_num, p_unit = tokens[0]
    p_match = next(
        (m for p in _heading_pats(p_num, p_unit, allow_row=False) if (m := p.search(norm_text))),
        None,
    )
    if p_match is None:
        return (
            "uncertain"
            if any(_mention_pat(n, u).search(norm_text) for n, u in tokens)
            else "clause_not_found"
        )
    nxt = re.search(
        rf"\n[ \t\u3000]*第[{_NUM_CH}]+{re.escape(p_unit)}{_NO_REF}",
        norm_text[p_match.start() + 1 :],
    )
    block = norm_text[
        p_match.start() : (p_match.start() + 1 + nxt.start() if nxt else len(norm_text))
    ]
    for s_num, s_unit in tokens[1:]:
        if s_unit == p_unit:
            if not any(
                p.search(norm_text) for p in _heading_pats(s_num, s_unit, allow_row=allow_row)
            ):
                return "uncertain"
            continue
        alt = _num_alt(s_num)
        pat = (
            rf"(?:^|\n)[ \t\u3000]*第(?:{alt})(?![{_NUM_CH}])款{_NO_REF}"
            if s_unit == "款"
            else (
                rf"(?:^|\n)[ \t\u3000]*(?:第(?:[（(](?:{alt})[）)]|(?:{alt}))"
                rf"(?![{_NUM_CH}]){re.escape(s_unit)}{_NO_REF}|[（(](?:{alt})[）)])"
            )
        )
        if not re.search(pat, block):
            return "uncertain"
    return "located"


def _clause_res(
    status: str,
    readable: bool,
    citable: bool,
    reasons: list[str],
    part: str | None = None,
    label: str | None = None,
) -> dict[str, Any]:
    return {
        "readable": readable,
        "clause_status": status,
        "matched_part": part,
        "matched_attachment_label": label,
        "citable": citable,
        "reasons": list(dict.fromkeys(reasons)),
    }


def _eval_clause(
    record: DocumentRecord, req: ClauseRequirement, elig: dict[str, Any]
) -> dict[str, Any]:
    att_info, base = elig["attachment_preflight"], list(elig["reasons"])
    if record.quality_state != "validated":
        return _clause_res("unverified_record", False, False, base)

    clause_text = unicodedata.normalize("NFKC", req.clause).strip()
    pairs = list(zip(record.attachments, att_info["items"]))
    hint = (req.attachment_label_hint or "").strip()
    scoped = [(a, m) for a, m in pairs if hint in a.label] if hint else pairs

    if req.target_part == "attachment":
        if not scoped:
            reason = f"未找到名称含“{hint}”的附件" if hint else "目标文件未登记附件"
            return _clause_res("attachment_missing", False, False, [reason])
        if clause_text in _GENERIC_ATT:
            if att_info["has_unreadable"] or any(not m["readable"] for _, m in scoped):
                return _clause_res(
                    "attachment_unreadable", False, False, [*att_info["blocking_reasons"], *base]
                )
            ok = bool(elig["eligible"])
            return _clause_res(
                "located", True, ok, [] if ok else base, "attachment", scoped[0][0].label
            )

    targets: list[tuple[Literal["body", "attachment"], str, str | None]] = []
    if req.target_part in ("body", "any") and elig["body_readable"]:
        targets.append(("body", record.body_text, None))
    if req.target_part in ("attachment", "any"):
        targets.extend(("attachment", a.text or "", a.label) for a, m in scoped if m["readable"])

    uncertain: tuple[str, str | None] | None = None
    for part, text, label in targets:
        outcome = _match_clause_text(text, clause_text, allow_row=(part == "attachment"))
        if outcome == "located":
            ok = bool(elig["eligible"])
            rs = (
                [] if ok else [f"已定位“{req.clause}”，但主证门禁未通过（{elig['status']}）", *base]
            )
            return _clause_res("located", True, ok, rs, part, label)
        if outcome == "uncertain" and uncertain is None:
            uncertain = (part, label)

    if req.target_part in ("body", "any") and not elig["body_readable"]:
        return _clause_res("body_unreadable", False, False, ["正文不可读或原件校验失败", *base])
    if req.target_part in ("attachment", "any") and (
        att_info["has_unreadable"] or any(not m["readable"] for _, m in scoped)
    ):
        return _clause_res(
            "attachment_unreadable", False, False, [*att_info["blocking_reasons"], *base]
        )
    if uncertain is not None:
        return _clause_res(
            "uncertain",
            True,
            False,
            [f"“{req.clause}”仅见文中提及或子层级无显式标识，须待核", *base],
            uncertain[0],
            uncertain[1],
        )
    return _clause_res("clause_not_found", True, False, [f"可读文本中未定位“{req.clause}”", *base])


def _mentions_number(record: DocumentRecord, target_norm: str) -> str | None:
    if not target_norm:
        return None
    pat = re.compile(rf"(?<![部委局署厅院会省市县]){re.escape(target_norm)}")
    for loc, txt in (("title", record.title), ("body", record.body_text)):
        if loc == "body" and record.quality_state != "validated":
            continue
        clean = re.sub(r"[\s〔〕\[\]（）()年第、]", "", unicodedata.normalize("NFKC", txt))
        if pat.search(clean.replace("国家税务总局", "税务总局").replace("科学技术部", "科技部")):
            return loc
    return None


def _next_step(
    acquired: bool,
    reviewed: bool,
    citable: bool,
    status: str,
    needs_dl: bool,
    has_urls: bool,
    missing: list[str],
) -> str:
    if not acquired:
        return (
            "未取得：用 collection_preview.official_urls 确认日期后预览补采并复核。"
            if has_urls
            else "未取得且缺官方URL：补充官网地址后预览补采。"
        )
    if not reviewed:
        return "最新版待语义复核：完成复核后再评估引用。"
    steps = {
        "attachment_missing": "未登记附件：核查官网原页附件后补齐。",
        "attachment_unreadable": "存在未下载附件：续跑补齐。"
        if needs_dl
        else "附件不可解析：人工核对原件，重复采集无效。",
        "body_unreadable": "正文原件异常：核查原件完整性或重新获取。",
        "uncertain": "条款待核（文中提及或子层级未明）：人工核对原文。",
        "clause_not_found": "未定位目标条款：核对条款编号或后续修订。",
    }
    if status in steps:
        return steps[status]
    if not citable:
        return "主证门禁未通过（如草案、晚于截止日或受限）：须待核。"
    return "可引用，但仍缺必需事实且须另核后续变化。" if missing else "可引用，仍须另核后续变化。"


def _validate_preview_urls(urls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not urls:
        return []
    if len(urls) > _MAX_URLS:
        raise ValueError(f"待补采 official_urls 超过上限 {_MAX_URLS}")
    validated = TaskRequest(
        source_ids=list(dict.fromkeys(u["source_id"] for u in urls)),
        date_from=date(2000, 1, 1),
        date_to=date(2000, 1, 1),
        mode="targeted",
        official_urls=[OfficialTarget.model_validate(u) for u in urls],
    )
    return [u.model_dump(mode="json") for u in validated.official_urls]


def _pick(states: list[str], order: tuple[str, ...]) -> str:
    return next((s for s in order if s in states), states[0] if states else "missing")


def _eval_policy_chains(
    repo: Repository | None,
    chains: list[tuple[str, str, list[_Ver]]],
    key: str,
    as_of: date | None,
    ev_cache: dict[str, bool],
    relations: RelationContext,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if repo is None:
        return out
    for sid, url, versions in chains:
        latest, older = versions[0], versions[1:]
        exact = latest.identity_status == "candidate" and latest.policy_key == key
        hist_match = latest.identity_status != "candidate" and any(
            v.identity_status == "candidate" and v.policy_key == key for v in older
        )
        if not exact and not hist_match:
            continue
        elig = assess_record_eligibility(
            repo,
            latest.record,
            as_of=as_of,
            evidence_cache=ev_cache,
            relations=relations,
            check_clauses_separately=True,
        )
        if not exact:
            elig = {
                **elig,
                "eligible": False,
                "status": "blocked",
                "source_state": "blocked",
                "reasons": list(dict.fromkeys(["最新版缺可信文号，阻断", *elig["reasons"]])),
            }
        out.append(
            {
                "source_id": sid,
                "canonical_url": url,
                "ver": latest,
                "elig": elig,
                "unconfirmed": not exact,
                "hist_pending": latest.record.quality_state == "collected"
                and any(v.record.quality_state == "validated" for v in older),
            }
        )
    return out


def _check_clause(
    entry: dict, cl: ClauseRequirement, relations: RelationContext
) -> tuple[dict, str]:
    record = entry["ver"].record
    result = _eval_clause(record, cl, entry["elig"])
    if result["citable"]:
        risks = change_candidates(
            relations,
            record,
            part=result["matched_part"],
            clause=cl.clause,
            attachment_label=result["matched_attachment_label"] or "",
        )
        if risks:
            result.update(citable=False, reasons=risks)
    return result, record.record_id


def _eval_requirement(
    req: AuthorityRequirement,
    chains: list[tuple[str, str, list[_Ver]]],
    evaluated: list[dict[str, Any]],
    targets: list[OfficialTarget],
    rel_ids: list[str],
    top_missing: list[str],
    known: dict[str, str],
    relations: RelationContext,
) -> tuple[dict[str, Any], bool]:
    key, norm = _doc_key(req.document_number, req.title or "")
    matched_keys = {(e["source_id"], e["canonical_url"]) for e in evaluated}
    mentioned = [
        {
            "record_id": vs[0].record.record_id,
            "source_id": sid,
            "title": vs[0].record.title,
            "document_number": vs[0].record.document_number,
            "quality_state": vs[0].record.quality_state,
            "match_location": loc,
            "not_counted_as_acquired": True,
        }
        for sid, url, vs in chains
        if (sid, url) not in matched_keys
        and (loc := _mentions_number(vs[0].record, norm)) is not None
    ]
    req_missing = list(
        dict.fromkeys(
            [*top_missing, *(f.strip() for f in req.required_facts if f.strip() not in known)]
        )
    )
    acquired = bool(evaluated)
    reviewed = any(
        e["ver"].record.quality_state == "validated" and not e["unconfirmed"] for e in evaluated
    )
    hist_pending = any(e["hist_pending"] for e in evaluated)
    needs_dl = (not acquired) or all(
        e["elig"]["attachment_preflight"]["missing_download_count"] > 0
        or not e["elig"]["body_evidence_intact"]
        for e in evaluated
    )

    clauses_out: list[dict[str, Any]] = []
    for cl in req.clauses:
        if not acquired:
            ev: dict[str, Any] = _clause_res(
                "not_acquired", False, False, [f"未按可信文号精确匹配到 {req.document_number}"]
            )
            rec_id: str | None = None
        else:
            ev, rec_id = max(
                (_check_clause(e, cl, relations) for e in evaluated),
                key=lambda p: (
                    bool(p[0]["citable"]),
                    _RANK[str(p[0]["clause_status"])],
                    bool(p[0]["readable"]),
                ),
            )
            if hist_pending and not reviewed:
                ev["reasons"] = list(
                    dict.fromkeys(["历史曾已审但最新版待复核，禁止回退", *ev["reasons"]])
                )
        c_stat, c_cit = str(ev["clause_status"]), bool(ev["citable"])
        clauses_out.append(
            {
                "clause": cl.clause,
                "target_part": cl.target_part,
                "acquired": acquired,
                "readable": bool(ev["readable"]),
                "reviewed": reviewed,
                "citable": c_cit,
                "citable_reasons": list(ev["reasons"]),
                "clause_status": c_stat,
                "matched_record_id": rec_id if c_stat != "unverified_record" else None,
                "matched_part": ev["matched_part"],
                "matched_attachment_label": ev["matched_attachment_label"],
                "next_step": _next_step(
                    acquired, reviewed, c_cit, c_stat, needs_dl, bool(targets), req_missing
                ),
            }
        )

    item_read = acquired and all(c["readable"] for c in clauses_out)
    item_cit = acquired and reviewed and all(c["citable"] for c in clauses_out)
    primary = str(next((c["clause_status"] for c in clauses_out if not c["citable"]), "located"))
    reasons = list(
        dict.fromkeys(r for c in clauses_out if not c["citable"] for r in c["citable_reasons"])
    )
    item = {
        "requirement_id": req.requirement_id,
        "document_number": req.document_number,
        "policy_key": key,
        "acquired": acquired,
        "readable": item_read,
        "reviewed": reviewed,
        "citable": item_cit,
        "eligibility_status": _pick(
            [e["elig"]["status"] for e in evaluated], ("eligible", "needs_review", "blocked")
        ),
        "source_state": _pick(
            [e["elig"]["source_state"] for e in evaluated], ("checked", "needs_review", "blocked")
        ),
        "citable_reasons": reasons,
        "matched_records": [
            _record_brief(e["ver"], e["elig"], hist_pending=e["hist_pending"]) for e in evaluated
        ],
        "mentioned_only_records": mentioned,
        "clauses": clauses_out,
        "subsequent_change_check": {
            "required": req.check_subsequent_changes,
            "status": "requires_separate_verification",
            "note": req.subsequent_change_note
            or f"须另核 {req.document_number} 后续修订、延续或废止。",
            "relation_check_ids": list(dict.fromkeys(rel_ids)),
        },
        "missing_facts": req_missing,
        "next_step": _next_step(
            acquired, reviewed, item_cit, primary, needs_dl, bool(targets), req_missing
        ),
    }
    return item, needs_dl


def evaluate_research_gaps(root: Path, file_path: Path) -> dict[str, Any]:
    """问题驱动补证清单：只读核验现有库及全新无库，不采集、不改库、不写文件。"""
    request = ResearchGapRequest.model_validate_json(file_path.read_text(encoding="utf-8"))
    known = {k.strip(): v.strip() for k, v in request.known_facts.items() if v.strip()}
    top_missing = [f.strip() for f in request.required_facts if f.strip() not in known]

    repo: Repository | None = None
    chains: list[tuple[str, str, list[_Ver]]] = []
    if not (root / "database.sqlite3").is_file():
        store_state: Literal["missing", "empty", "ready"] = "missing"
    else:
        repo = Repository(root, readonly=True)
        chains, total_docs = _load_chains(repo)
        store_state = "empty" if total_docs == 0 else "ready"

    try:
        req_keys = {_doc_key(r.document_number, r.title or "")[0] for r in request.requirements}
        urls_by_key: dict[str, list[OfficialTarget]] = {}
        ignored_unassigned = 0
        for t in request.official_urls:
            if t.document_number:
                pk = str(policy_identity(t.document_number, t.title, "top")["policy_key"])
                if pk in req_keys:
                    urls_by_key.setdefault(pk, []).append(t)
                    continue
            ignored_unassigned += 1

        rel_ids_by_key: dict[str, list[str]] = {}
        for rel in request.relation_checks:
            for num in (rel.source_document_number, rel.target_document_number):
                rel_ids_by_key.setdefault(_doc_key(num)[0], []).append(rel.check_id)

        ev_cache: dict[str, bool] = {}
        policy_cache: dict[str, list[dict[str, Any]]] = {}
        relations = build_relation_context(repo) if repo is not None else RelationContext(False)

        def _policy(key: str) -> list[dict[str, Any]]:
            if key not in policy_cache:
                policy_cache[key] = _eval_policy_chains(
                    repo, chains, key, request.as_of, ev_cache, relations
                )
            return policy_cache[key]

        items_out, missing_urls = [], []
        all_missing: list[str] = list(top_missing)
        collect_map: dict[tuple[str, str], dict[str, Any]] = {}
        for req in request.requirements:
            key, _ = _doc_key(req.document_number, req.title or "")
            targets = list(
                {
                    (t.source_id, t.url): t for t in [*req.official_urls, *urls_by_key.get(key, [])]
                }.values()
            )
            item, needs_dl = _eval_requirement(
                req,
                chains,
                _policy(key),
                targets,
                rel_ids_by_key.get(key, []),
                top_missing,
                known,
                relations,
            )
            items_out.append(item)
            all_missing.extend(f for f in item["missing_facts"] if f not in all_missing)
            if not item["citable"] and needs_dl:
                if targets:
                    for t in targets:
                        collect_map[(t.source_id, t.url)] = t.model_dump(mode="json")
                else:
                    missing_urls.append(
                        {
                            "requirement_id": req.requirement_id,
                            "document_number": req.document_number,
                            "reason": "确需补采但未声明可信官方URL",
                        }
                    )

        rel_out = []
        for rel in request.relation_checks:
            s_ok = any(
                e["elig"]["eligible"] for e in _policy(_doc_key(rel.source_document_number)[0])
            )
            t_ok = any(
                e["elig"]["eligible"] for e in _policy(_doc_key(rel.target_document_number)[0])
            )
            both = s_ok and t_ok
            rel_out.append(
                {
                    "check_id": rel.check_id,
                    "source_document_number": rel.source_document_number,
                    "target_document_number": rel.target_document_number,
                    "relation_type": rel.relation_type,
                    "scope": rel.scope,
                    "source_eligible": s_ok,
                    "target_eligible": t_ok,
                    "status": "requires_manual_relation_check"
                    if both
                    else "blocked_missing_or_ineligible_source",
                    "next_step": "双方主证齐备：人工核查局部修改范围，不推断税务结论。"
                    if both
                    else "关系涉及文件未齐备或未过主证门禁，先补齐复核。",
                }
            )

        validated_urls = _validate_preview_urls(list(collect_map.values()))
        src_ids = list(dict.fromkeys(u["source_id"] for u in validated_urls))
        cit_cnt = sum(int(i["citable"]) for i in items_out)
        blk_cnt = len(items_out) - cit_cnt
        return {
            "question": request.question,
            "as_of": request.as_of.isoformat() if request.as_of else None,
            "tax_period": request.tax_period,
            "store_state": store_state,
            "readonly": True,
            "no_tax_conclusion_notice": "仅做资料覆盖与门禁预检，不构成税务适用性结论。",
            "summary": {
                "total_requirements": len(items_out),
                "total_clauses": sum(len(i["clauses"]) for i in items_out),
                "acquired_count": sum(int(i["acquired"]) for i in items_out),
                "reviewed_count": sum(int(i["reviewed"]) for i in items_out),
                "citable_count": cit_cnt,
                "blocked_count": blk_cnt,
                "missing_fact_count": len(all_missing),
                "relation_check_count": len(rel_out),
                "collection_candidate_count": len(validated_urls),
                "ready_for_research": blk_cnt == 0 and bool(items_out) and not all_missing,
            },
            "known_facts": known,
            "missing_facts": all_missing,
            "follow_up_questions": [f"请补充必需事实：{f}" for f in all_missing],
            "items": items_out,
            "relation_checks": rel_out,
            "collection_preview": {
                "ready": bool(validated_urls),
                "executed": False,
                "source_ids": src_ids,
                "request_preview_fields": (
                    {"mode": "targeted", "source_ids": src_ids, "official_urls": validated_urls}
                    if validated_urls
                    else None
                ),
                "official_urls": validated_urls,
                "ignored_unassigned_url_count": ignored_unassigned,
                "missing_url_requirements": missing_urls,
            },
        }
    finally:
        if repo is not None:
            repo.close()
