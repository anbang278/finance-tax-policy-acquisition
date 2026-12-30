"""Policy identity candidates preserve all source records and evidence versions."""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass
from typing import Any

from ftr.models import DocumentRecord, DocumentType, digest

SCHEMA = """
CREATE TABLE IF NOT EXISTS policy_records (
 record_id TEXT PRIMARY KEY REFERENCES documents(id),
 policy_key TEXT NOT NULL,
 identity_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS policy_record_key ON policy_records(policy_key);
PRAGMA user_version=6;
"""

_PLACEHOLDERS = frozenset({"见附件", "详见附件", "见附表", "正文略", "略", "无", "暂无正文"})
_FULL_NUM_RE = re.compile(r"^[\u4e00-\u9fff]+(?:19|20)\d{2}\d+号$")
_RANK = {
    "exact_target": 5,
    "same_source_version": 4,
    "same_number_mirror": 3,
    "same_body_mirror": 2,
    "suspected_same_policy": 1,
}


def policy_identity(number: str | None, title: str, record_id: str) -> dict[str, Any]:
    """保持既有文号与发文机关规范化稳定语义，确保历史 policy_records 可核对。"""
    normalized = unicodedata.normalize("NFKC", number or "")
    normalized = re.sub(r"[\s〔〕\[\]（）()年第、]", "", normalized)
    normalized = normalized.replace("国家税务总局", "税务总局").replace("科学技术部", "科技部")
    match = re.fullmatch(r"(.+?)((?:19|20)\d{2})(\d+)号", normalized)
    result: dict[str, Any] = {
        "title": title,
        "original_number": number,
        "normalized_number": normalized,
        "identity_status": "unresolved",
        "policy_key": "record:" + record_id,
    }
    if not match:
        return result
    prefix, year, serial = match.groups()
    if prefix in {"财税", "财会", "国税发", "国税函", "税总发", "税总函"}:
        issuer_key = prefix
    else:
        names = ("财政部", "税务总局", "科技部", "商务部", "工业和信息化部", "国家发展改革委")
        issuers = sorted(name for name in names if name in prefix)
        remainder = prefix.removesuffix("公告")
        for name in issuers:
            remainder = remainder.replace(name, "")
        if not issuers or remainder:
            return result
        issuer_key = "+".join(issuers) + (":公告" if prefix.endswith("公告") else "")
    identity = {"issuer_key": issuer_key, "year": int(year), "serial": int(serial)}
    result.update(identity)
    result.update(
        identity_status="candidate",
        policy_key=digest(json.dumps(identity, sort_keys=True).encode()),
    )
    return result


def normalize_body_text(text: str | None) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text or ""))


def _meaningful(nb: str) -> bool:
    return bool(nb and nb not in _PLACEHOLDERS and re.search(r"[\u4e00-\u9fffA-Za-z]", nb))


def _norm_title(title: str | None) -> str:
    s = unicodedata.normalize("NFKC", title or "").strip()
    s = re.sub(r"[（(](?:征求意见稿|草案|试行|修订稿|转发|转载|全文|暂行)[）)]", "", s)
    s = re.sub(r"^(?:关于)?转发", "", s)
    return re.sub(r"[\s《》〈〉\"'“”‘’、，,。：:；;（）()\[\]【】]+", "", s)


def _is_interp(doc: DocumentRecord) -> bool:
    return doc.document_type in (DocumentType.OFFICIAL_INTERPRETATION, DocumentType.OFFICIAL_QA)


def _raw_full_num(ident: dict[str, Any]) -> str:
    n = str(ident.get("normalized_number") or "")
    return n if ident["identity_status"] != "candidate" and _FULL_NUM_RE.fullmatch(n) else ""


def _match_pair(
    a: DocumentRecord, b: DocumentRecord, ai: dict[str, Any], bi: dict[str, Any], ab: str, bb: str
) -> tuple[str, str, str] | None:
    """按文号/机关、同源地址、同正文及可解释疑似条件判别关联；绝不跨机关外推或判废。"""
    bcmp = "same_text" if ab and ab == bb else "different_text"
    if b.record_id == a.record_id:
        return "exact_target", bcmp, "直接匹配目标资料"
    if (b.source_id, b.canonical_url) == (a.source_id, a.canonical_url):
        return "same_source_version", bcmp, "同源地址不同版本"
    if ai["identity_status"] == "candidate" and bi["identity_status"] == "candidate":
        return (
            ("same_number_mirror", bcmp, "同文号同机关镜像")
            if ai["policy_key"] == bi["policy_key"]
            else None
        )
    stage_diff = {a.content_stage, b.content_stage} == {"draft", "formal"}
    type_diff = _is_interp(a) != _is_interp(b)
    if _meaningful(ab) and _meaningful(bb) and ab == bb:
        if not stage_diff and not type_diff:
            return "same_body_mirror", "same_text", "无冲突文号同正文镜像"
        return (
            "suspected_same_policy",
            "same_text",
            "正文一致但阶段或类型不同（仅提示核查，不直接判废）",
        )
    if type_diff:
        return None
    if (ar := _raw_full_num(ai)) and ar == _raw_full_num(bi):
        return (
            "suspected_same_policy",
            bcmp,
            "未登记系列完整含机关文号一致（仅提示核查，不直接判废）",
        )
    if (
        (at := _norm_title(a.title))
        and at == _norm_title(b.title)
        and _meaningful(ab)
        and _meaningful(bb)
        and (ab in bb or bb in ab)
    ):
        return (
            "suspected_same_policy",
            "different_text",
            "核心标题一致且完整正文被转发包含（仅提示核查，不直接判废）",
        )
    return None


@dataclass(frozen=True)
class PolicyIndex:
    """单次只读操作内复用的哈希索引，严禁跨写入保存。"""

    by_id: dict[str, DocumentRecord]
    identities: dict[str, dict[str, Any]]
    bodies: dict[str, str]
    buckets: dict[Any, list[str]]
    latest_by_url: dict[tuple[str, str], str]

    @staticmethod
    def _keys(doc: DocumentRecord, ident: dict[str, Any], nb: str) -> list[Any]:
        keys: list[Any] = [("u", doc.source_id, doc.canonical_url)]
        if ident["identity_status"] == "candidate":
            keys.append(("p", ident["policy_key"]))
        elif rn := _raw_full_num(ident):
            keys.append(("r", rn))
        if _meaningful(nb):
            keys.append(("b", digest(nb.encode())))
        if tk := _norm_title(doc.title):
            keys.append(("t", tk))
        return keys

    @classmethod
    def build(cls, repo) -> PolicyIndex:
        by_id, idents, bodies, latest = {}, {}, {}, {}
        buckets: dict[Any, list[str]] = {}
        if repo.db.execute("SELECT 1 FROM sqlite_master WHERE name='documents'").fetchone():
            for (raw,) in repo.db.execute("SELECT record_json FROM documents ORDER BY rowid"):
                d = DocumentRecord.model_validate_json(raw)
                rid, nb = d.record_id, normalize_body_text(d.body_text)
                ident = policy_identity(d.document_number, d.title, rid)
                by_id[rid], idents[rid], bodies[rid] = d, ident, nb
                if d.quality_state != "rejected":
                    latest[(d.source_id, d.canonical_url)] = rid
                for key in cls._keys(d, ident, nb):
                    buckets.setdefault(key, []).append(rid)
        return cls(by_id, idents, bodies, buckets, latest)

    def candidates(self, rid: str) -> set[str]:
        out = {rid}
        for key in self._keys(self.by_id[rid], self.identities[rid], self.bodies[rid]):
            out.update(self.buckets.get(key, ()))
        return out

    def related(self, target_rid: str, *, include_rejected: bool = False) -> list[dict[str, Any]]:
        if target_rid not in self.by_id:
            return []
        target, ti = self.by_id[target_rid], self.identities[target_rid]
        best: dict[str, dict[str, Any]] = {
            target_rid: {
                "record": target,
                "match_kind": "exact_target",
                "body_comparison": "same_text",
                "reason": "直接匹配目标资料",
            }
        }

        def _skip(crid: str) -> bool:
            c, ci = self.by_id[crid], self.identities[crid]
            return (
                not include_rejected and c.quality_state == "rejected" and crid != target_rid
            ) or (
                ti["identity_status"] == "candidate"
                and ci["identity_status"] == "candidate"
                and ti["policy_key"] != ci["policy_key"]
            )

        exact, queue = {target_rid}, [target_rid]
        while queue:
            seed = queue.pop(0)
            for crid in self.candidates(seed):
                if _skip(crid):
                    continue
                res = _match_pair(
                    self.by_id[seed],
                    self.by_id[crid],
                    self.identities[seed],
                    self.identities[crid],
                    self.bodies[seed],
                    self.bodies[crid],
                )
                if (
                    not res
                    or res[0] == "suspected_same_policy"
                    or (seed != target_rid and res[0] == "exact_target")
                ):
                    continue
                mk, bcmp, reason = res
                c = self.by_id[crid]
                if (
                    seed != target_rid
                    and mk == "same_source_version"
                    and (c.source_id, c.canonical_url) != (target.source_id, target.canonical_url)
                ):
                    mk = (
                        "same_number_mirror"
                        if ti["identity_status"] == "candidate"
                        and self.identities[crid]["identity_status"] == "candidate"
                        else "same_body_mirror"
                    )
                if crid not in best or _RANK[mk] > _RANK[best[crid]["match_kind"]]:
                    best[crid] = {
                        "record": c,
                        "match_kind": mk,
                        "body_comparison": bcmp,
                        "reason": reason,
                    }
                if crid not in exact:
                    exact.add(crid)
                    queue.append(crid)
        for seed in exact:
            for crid in self.candidates(seed):
                if crid in exact or crid in best or _skip(crid):
                    continue
                res = _match_pair(
                    self.by_id[seed],
                    self.by_id[crid],
                    self.identities[seed],
                    self.identities[crid],
                    self.bodies[seed],
                    self.bodies[crid],
                )
                if res and res[0] == "suspected_same_policy":
                    best[crid] = {
                        "record": self.by_id[crid],
                        "match_kind": res[0],
                        "body_comparison": res[1],
                        "reason": res[2],
                    }
        return sorted(best.values(), key=lambda x: (-_RANK[x["match_kind"]], x["record"].record_id))


def register_record(db, record: DocumentRecord) -> None:
    identity = policy_identity(record.document_number, record.title, record.record_id)
    db.execute(
        "INSERT OR IGNORE INTO policy_records(record_id,policy_key,identity_json) VALUES(?,?,?)",
        (record.record_id, identity["policy_key"], json.dumps(identity, ensure_ascii=False)),
    )


def policy_groups(repo) -> list[dict[str, Any]]:
    index = PolicyIndex.build(repo)
    if not index.by_id:
        return []
    groups: dict[str, dict[str, Any]] = {}
    members: dict[str, list[str]] = {}
    seen_url: dict[tuple[str, str], str] = {}
    seen_body: dict[tuple[str, bool], str] = {}
    for rid in sorted(
        index.by_id, key=lambda r: index.identities[r]["identity_status"] != "candidate"
    ):
        d, ident, nb = index.by_id[rid], index.identities[rid], index.bodies[rid]
        uk = (d.source_id, d.canonical_url)
        bk = (digest(nb.encode()), _is_interp(d)) if _meaningful(nb) else None
        joinable = d.quality_state != "rejected" and d.content_stage != "draft" and bk is not None
        if ident["identity_status"] == "candidate":
            gk, basis = ident["policy_key"], "document_number"
        elif uk in seen_url:
            gk, basis = seen_url[uk], "same_source_url"
        elif joinable and bk in seen_body:
            gk, basis = seen_body[bk], "same_body_mirror"
        else:
            gk, basis = ident["policy_key"], "single_record"
        g = groups.setdefault(
            gk,
            {
                "policy_key": gk,
                "identity": ident,
                "match_basis": basis,
                "sources": [],
                "suspected_matches": [],
            },
        )
        if g["match_basis"] == "single_record" and basis in ("same_body_mirror", "same_source_url"):
            g["match_basis"] = basis
            if basis == "same_body_mirror":
                g["identity"] = {**g["identity"], "identity_status": "candidate"}
        g["sources"].append(
            {
                "record_id": rid,
                "source_id": d.source_id,
                "url": d.source_url,
                "evidence_id": d.evidence_id,
                "body_digest": digest(d.body_text.encode()),
                "quality_state": d.quality_state,
                "limitations": d.limitations,
                "attachments": [
                    {
                        "label": a.label,
                        "download": a.download_state,
                        "extraction": a.extraction_state,
                    }
                    for a in d.attachments
                ],
            }
        )
        members.setdefault(gk, []).append(rid)
        seen_url.setdefault(uk, gk)
        if joinable and bk is not None:
            seen_body.setdefault(bk, gk)

    for gk, g in groups.items():
        mset, texts = set(members[gk]), {s["body_digest"] for s in g["sources"]}
        g["comparison"] = (
            "different_text"
            if len(texts) > 1
            else "same_text"
            if len(g["sources"]) > 1
            else "single_source"
        )
        sus: dict[str, dict[str, Any]] = {}
        for mrid in members[gk]:
            for crid in index.candidates(mrid):
                if crid in mset or index.by_id[crid].quality_state == "rejected":
                    continue
                res = _match_pair(
                    index.by_id[mrid],
                    index.by_id[crid],
                    index.identities[mrid],
                    index.identities[crid],
                    index.bodies[mrid],
                    index.bodies[crid],
                )
                if res and res[0] == "suspected_same_policy":
                    c = index.by_id[crid]
                    sus.setdefault(
                        crid,
                        {
                            "record_id": crid,
                            "source_id": c.source_id,
                            "title": c.title,
                            "content_stage": c.content_stage,
                            "match_kind": res[0],
                            "needs_verification_only": True,
                            "reason": res[2],
                        },
                    )
        g["suspected_matches"] = list(sus.values())
    return list(groups.values())
