"""政策变更跨镜像、条款、知识/Wiki 与直接报告的共同影响计算。"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any

from ftr.knowledge.indexing import encoded, fingerprint
from ftr.knowledge.models import Anchor
from ftr.models import DocumentRecord, utc_now
from ftr.policy import PolicyIndex, normalize_body_text, policy_identity

_REL_LABEL = {
    "repeals": "废止",
    "partially_repeals": "部分废止",
    "amends": "修订",
    "extends": "延续",
    "interprets": "解读",
    "implements": "实施",
}
_MATCH_LABEL = {
    "exact_target": "直接目标资料",
    "same_source_version": "同源不同版本",
    "same_number_mirror": "同文号同机关镜像",
    "same_body_mirror": "同正文镜像",
    "suspected_same_policy": "疑似同文（仅提示核查，不直接判废）",
}
_MATCH_RANK = {
    "exact_target": 5,
    "same_source_version": 4,
    "same_number_mirror": 3,
    "same_body_mirror": 2,
    "suspected_same_policy": 1,
}
_SCOPE_RANK = {"matched_whole": 3, "matched": 2, "scope_needs_review": 1, "not_matched": 0}
_WHOLE_WORDS = (
    "全文",
    "整文",
    "全部条款",
    "全部规定",
    "全部内容",
    "全部",
    "整篇",
    "全篇",
    "整份文件",
    "本文件",
    "整体",
    "正文及附件",
    "正文与附件",
)
_VAGUE = ("部分", "相关", "有关", "若干", "局部", "涉及")
_ATT_WORDS = ("目录", "清单", "附表", "办法", "细则", "附注")
_CLAIMS = ("已废止", "已失效", "尚未生效")
_CN_DIG = dict(zip("零〇一二两三四五六七八九", (0, 0, 1, 2, 2, 3, 4, 5, 6, 7, 8, 9), strict=True))
_CN_UNIT = {"十": 10, "百": 100, "千": 1000}
_NUM = r"[0-9一二三四五六七八九十百千零〇两]+"
_LEVELS = ("chapter", "section", "article", "paragraph", "item", "subitem")
_UNIT_LVL = dict(zip("章节条款项目", _LEVELS, strict=True))
_REF_PRE = re.compile(
    r"(?:除|按|按照|依|依照|依据|见|参见|参照|适用|根据|符合|违反|执行|上述|前款|本办法|本公告|本通知|原|同)$"
)


def parse_cn_int(token: str) -> int | None:
    s = unicodedata.normalize("NFKC", token or "").strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    if len(s) > 1 and all(c in _CN_DIG for c in s):
        val = 0
        for c in s:
            val = val * 10 + _CN_DIG[c]
        return val
    total, cur, seen = 0, 0, False
    for c in s:
        if c in _CN_DIG:
            cur, seen = _CN_DIG[c], True
        elif c in _CN_UNIT:
            total, cur, seen = total + (cur or 1) * _CN_UNIT[c], 0, True
        else:
            return None
    return total + cur if seen else None


def _expand(raw: str) -> set[int]:
    out: set[int] = set()
    for p in re.split(r"[、，,和及与]", unicodedata.normalize("NFKC", raw).replace("第", "")):
        p = p.strip(" ()（）")
        if rm := re.fullmatch(rf"({_NUM})\s*(?:至|到|-|~|—|－)\s*({_NUM})", p):
            a, b = parse_cn_int(rm.group(1)), parse_cn_int(rm.group(2))
            if a and b and a <= b:
                out.update(range(a, b + 1) if b - a <= 500 else (a, b))
        elif p and (n := parse_cn_int(p)) and n > 0:
            out.add(n)
    return out


def _unit_nums(text: str, unit: str) -> frozenset[int]:
    out: set[int] = set()
    for pat in (
        rf"第\s*([（(]?{_NUM}[）)]?(?:\s*(?:[、，,和及与]|至|到|-|~|—|－)\s*第?\s*[（(]?{_NUM}[）)]?)*)\s*{unit}",
        rf"第\s*[（(]?({_NUM})[）)]?\s*{unit}\s*(?:至|到|-|~|—|－)\s*第?\s*[（(]?({_NUM})[）)]?\s*{unit}",
    ):
        for m in re.finditer(pat, text):
            out.update(_expand(f"{m.group(1)}至{m.group(2)}" if m.lastindex == 2 else m.group(1)))
    return frozenset(out)


@dataclass(frozen=True)
class ScopeSpec:
    raw: str
    normalized: str
    mode: str
    part: str | None
    att_nums: frozenset[int]
    att_kws: frozenset[str]
    levels: dict[str, frozenset[int]]


def parse_scope(scope: str, relation_kind: str = "") -> ScopeSpec:
    raw = (scope or "").strip()
    norm = unicodedata.normalize("NFKC", raw)
    compact = re.sub(r"\s+", "", norm)
    has_att, has_body = (
        any(w in compact for w in ("附件", "附表", "目录", "清单", "附注")),
        "正文" in compact,
    )
    part = (
        None
        if (has_att and has_body)
        else ("attachment" if has_att else "body" if has_body else None)
    )
    att_nums = frozenset(
        n
        for m in re.finditer(
            rf"(?:附件|附表)\s*({_NUM}(?:\s*(?:[、，,和及与]|至|到|-|~)\s*{_NUM})*)", norm
        )
        for n in _expand(m.group(1))
    )
    att_kws = frozenset(w for w in _ATT_WORDS if w in compact)
    levels = {lvl: _unit_nums(norm, u) for u, lvl in _UNIT_LVL.items()}
    if part == "attachment" and not levels["item"]:
        levels["item"] = frozenset(
            n
            for p in (
                rf"(?:序号|编号)\s*({_NUM})",
                rf"(?:目录|清单|附表)\s*第?\s*({_NUM})\s*(?:项|号|行)?",
            )
            for m in re.finditer(p, norm)
            if (n := parse_cn_int(m.group(1))) and n > 0
        )
    vague = any(h in compact for h in _VAGUE)
    if any(levels.values()) or (part is not None and not vague):
        mode = "specific"
        key = encoded(
            {
                "p": part,
                "a": sorted(att_nums),
                "k": sorted(att_kws),
                "l": {k: sorted(v) for k, v in levels.items() if v},
            }
        )
    elif not vague and ((has_att and has_body) or any(w in compact for w in _WHOLE_WORDS)):
        mode, key = "whole_document", "whole_document"
    else:
        mode, key = "unspecified", f"unspecified:{part or 'any'}:{compact}"
    return ScopeSpec(raw, key, mode, part, att_nums, att_kws, levels)


def _locate_span(repo, rec: DocumentRecord, anc: Anchor, full: str) -> tuple[str, int, int]:
    seg = None
    if _table_exists(repo, "kw_segments"):
        row = repo.db.execute(
            "SELECT data_json FROM kw_segments WHERE id=?", (anc.segment_id,)
        ).fetchone()
        seg = json.loads(row[0]) if row else None
    if seg is not None:
        st, po = str(seg.get("text", "")), int(seg.get("part_offset", 0))
        s, e = po + anc.start_offset, po + anc.end_offset
        if full and anc.page_number is None and full[s:e] == anc.quote:
            return full, s, e
        if full and anc.page_number is not None:
            pages: dict[int, list[tuple[int, str]]] = {}
            for (rj,) in repo.db.execute(
                "SELECT data_json FROM kw_segments WHERE record_id=?", (rec.record_id,)
            ):
                p = json.loads(rj)
                if (
                    p.get("source_part") == "attachment"
                    and p.get("evidence_id") == anc.evidence_id
                    and p.get("page_number")
                ):
                    pages.setdefault(int(p["page_number"]), []).append(
                        (int(p.get("part_offset", 0)), str(p.get("text", "")))
                    )
            if anc.page_number in pages:
                base = sum(
                    len("".join(t for _, t in sorted(pages[pn]))) + 1
                    for pn in sorted(pages)
                    if pn < anc.page_number
                )
                if full[base + s : base + e] == anc.quote:
                    return full, base + s, base + e
        if (
            full
            and st
            and st in full
            and full[(b := full.index(st)) + anc.start_offset : b + anc.end_offset] == anc.quote
        ):
            return full, b + anc.start_offset, b + anc.end_offset
        if st[anc.start_offset : anc.end_offset] == anc.quote:
            return st, anc.start_offset, anc.end_offset
    if full and full.count(anc.quote) == 1:
        i = full.index(anc.quote)
        return full, i, i + len(anc.quote)
    return anc.quote, 0, len(anc.quote)


def locate_anchor(repo, rec: DocumentRecord, anc: Anchor) -> dict[str, Any]:
    att_nums, att_kws, other_kws = set(), set(), set()
    full = rec.body_text or ""
    if anc.source_part == "attachment":
        cur_att = next((a for a in rec.attachments if a.evidence_id == anc.evidence_id), None)
        if cur_att is not None:
            full = cur_att.text or ""
            att_nums = {
                n
                for m in re.finditer(rf"(?:附件|附表)\s*({_NUM})", cur_att.label)
                for n in _expand(m.group(1))
            }
            att_kws = {w for w in _ATT_WORDS if w in f"{cur_att.label}\n{full[:120]}"}
        other_kws = {
            w
            for a in rec.attachments
            if cur_att is None or a.evidence_id != cur_att.evidence_id
            for w in _ATT_WORDS
            if w in f"{a.label}\n{(a.text or '')[:120]}"
        }

    text, abs_s, abs_e = _locate_span(repo, rec, anc, full)
    headers: list[tuple[int, str, int]] = []
    off = 0
    for line in text.splitlines(keepends=True):
        pre = re.match(
            r"^[ \t\u3000]*(?:(?:正文|附件[0-9一二三四五六七八九十]*|附表[0-9一二三四五六七八九十]*|目录|清单)[：:\s\u3000]*)*",
            line,
        )
        pos, matched = pre.end() if pre else 0, False
        while pos < len(line) and (
            m := re.match(
                rf"第\s*[（(]?({_NUM})[）)]?\s*([章节条款项目])(?=[ \t\u3000：:、，,。；;（(]|$|\n|[\u4e00-\u9fff])",
                line[pos:],
            )
        ):
            if (n := parse_cn_int(m.group(1))) and n > 0:
                headers.append((off + pos, _UNIT_LVL[m.group(2)], n))
                matched = True
            pos += m.end()
            if ws := re.match(r"^[ \t\u3000：:]*", line[pos:]):
                pos += ws.end()
        if not matched:
            rest = line[pos:]
            pm = re.match(rf"^[（(]({_NUM})[）)](?![号年月日万亿元%％])", rest)
            am = (
                re.match(
                    rf"^(?:(\d{{1,4}})(?:\s*[.、．)）\t](?![0-9年月日号万亿元%％])|\s+(?=[\u4e00-\u9fff]))|({_NUM})[、.．](?![号年月日万亿元%％]))",
                    rest,
                )
                if not pm and anc.source_part == "attachment"
                else None
            )
            tok = pm.group(1) if pm else (am.group(1) or am.group(2) or "") if am else ""
            if tok and (n := parse_cn_int(tok)) and n > 0:
                headers.append((off + pos, "item", n))
        for m in re.finditer(
            rf"(?<=[。；;])\s*第\s*[（(]?({_NUM})[）)]?\s*([章节条款项目])(?=[ \t\u3000：:])", line
        ):
            if (
                not _REF_PRE.search(line[: m.start()].rstrip())
                and (n := parse_cn_int(m.group(1)))
                and n > 0
            ):
                headers.append((off + m.start(), _UNIT_LVL[m.group(2)], n))
        off += len(line)

    buckets: dict[str, set[int]] = {k: set() for k in _LEVELS}
    ctx: dict[str, int] = {}
    inside: list[tuple[int, str, int]] = []
    for h_off, lvl, num in sorted(headers, key=lambda h: h[0]):
        if h_off <= abs_s:
            ctx[lvl] = num
            for low in _LEVELS[_LEVELS.index(lvl) + 1 :]:
                ctx.pop(low, None)
        elif h_off < abs_e:
            inside.append((h_off, lvl, num))
        else:
            break
    if not inside or text[abs_s : inside[0][0]].strip():
        for lvl, num in ctx.items():
            buckets[lvl].add(num)
    for _, lvl, num in inside:
        ctx[lvl] = num
        for low in _LEVELS[_LEVELS.index(lvl) + 1 :]:
            ctx.pop(low, None)
        for cl, cn in ctx.items():
            buckets[cl].add(cn)
    return {
        "part": anc.source_part,
        "att_nums": frozenset(att_nums),
        "att_kws": frozenset(att_kws),
        "att_count": len(rec.attachments),
        "other_kws": frozenset(other_kws),
        "levels": {k: frozenset(v) for k, v in buckets.items()},
    }


def match_scope(spec: ScopeSpec, loc: dict[str, Any]) -> tuple[str, str]:
    if spec.mode == "whole_document":
        return "matched_whole", f"整文范围（{spec.raw}）"
    if (spec.part == "attachment" and loc["part"] == "body") or (
        spec.part == "body" and loc["part"] == "attachment"
    ):
        return "not_matched", "部件不同"
    if loc["part"] == "attachment":
        if spec.att_nums and loc["att_nums"] and not (spec.att_nums & loc["att_nums"]):
            return "not_matched", "附件编号不同"
        if (
            spec.att_kws
            and loc["att_count"] > 1
            and not (spec.att_kws & loc["att_kws"])
            and (spec.att_kws & loc["other_kws"])
        ):
            return "not_matched", "附件类型不同"
    if spec.mode == "unspecified":
        return "scope_needs_review", f"局部范围“{spec.raw}”定位不足，仅标范围待核，不认作整文变更"
    if not any(spec.levels.values()):
        if (
            spec.part == "attachment"
            and spec.att_nums
            and not loc["att_nums"]
            and loc["att_count"] > 1
        ):
            return "scope_needs_review", f"多附件缺少编号，范围“{spec.raw}”待核"
        return "matched", f"部件范围命中（{spec.raw}）"
    if (
        spec.part is None
        and spec.levels["article"]
        and not spec.levels["item"]
        and loc["part"] == "attachment"
        and loc["levels"]["item"]
        and not loc["levels"]["article"]
    ):
        return "not_matched", "条款与附件目录项不重叠"
    hit, miss = False, False
    for lvl in _LEVELS:
        sn, ln = spec.levels[lvl], loc["levels"][lvl]
        if not sn:
            continue
        if ln:
            if not (sn & ln):
                return "not_matched", f"条款定位不重叠（{spec.raw}）"
            hit = True
        else:
            miss = True
    if hit:
        return "matched", f"局部条款命中（{spec.raw}）"
    return (
        "scope_needs_review",
        f"引用缺少对应条款编号，无法排除“{spec.raw}”，仅标范围待核，不认作整文变更"
        if miss
        else f"范围“{spec.raw}”待核，不认作整文变更",
    )


@dataclass(frozen=True)
class ActiveRelation:
    relation_key: str
    candidate_version: str
    carrier_status: str
    source_record: DocumentRecord
    target_record_id: str
    kind: str
    scope_spec: ScopeSpec
    relation: dict[str, Any]
    source_group_ids: frozenset[str]
    target_matches: dict[str, dict[str, Any]]


@dataclass(frozen=True)
class RelationContext:
    """单次只读评估或扫描内复用的快照；严禁跨写入保存。"""

    has_relations: bool
    index: PolicyIndex | None = None
    relations: tuple[ActiveRelation, ...] = ()
    by_target: dict[str, list[tuple[ActiveRelation, dict[str, Any]]]] = field(default_factory=dict)
    impacts_by_ver: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    base_of: dict[str, str | None] = field(default_factory=dict)
    item_impacts: tuple[tuple[dict[str, Any], dict[str, Any]], ...] = ()


def _table_exists(repo, name: str) -> bool:
    return bool(repo.db.execute("SELECT 1 FROM sqlite_master WHERE name=?", (name,)).fetchone())


def _group_key(doc: DocumentRecord, ident: dict[str, Any]) -> str:
    return (
        "policy:" + ident["policy_key"]
        if ident["identity_status"] == "candidate"
        else f"url:{doc.source_id}:{doc.canonical_url}"
    )


def build_relation_context(repo) -> RelationContext:
    """构建单次只读快照；无任何 legal_relations 时仅 1 次 LIMIT 1 即返回，不扫 documents。"""
    if not (_table_exists(repo, "kw_versions") and _table_exists(repo, "kw_objects")):
        return RelationContext(False)
    if not repo.db.execute(
        "SELECT 1 FROM kw_versions WHERE content_json LIKE '%\"legal_relations\"%' AND content_json NOT LIKE '%\"legal_relations\":[]%' LIMIT 1"
    ).fetchone():
        return RelationContext(False)
    decisions = (
        {
            r["version_id"]: str(r["decision"])
            for r in repo.db.execute(
                "SELECT version_id, decision FROM kw_reviews WHERE actor='human' ORDER BY rowid ASC"
            )
        }
        if _table_exists(repo, "kw_reviews")
        else {}
    )
    by_obj: dict[str, list[tuple[int, str, str, str | None]]] = {}
    for r in repo.db.execute(
        "SELECT v.rowid, v.id, v.object_id, v.content_json, o.current_version FROM kw_versions v JOIN kw_objects o ON o.id=v.object_id WHERE o.kind='item' ORDER BY v.rowid ASC"
    ):
        by_obj.setdefault(r["object_id"], []).append(
            (r["rowid"], r["id"], r["content_json"], r["current_version"])
        )
    carriers: list[tuple[str, str, dict[str, Any]]] = []
    for vers in by_obj.values():
        cur = vers[0][3]
        crow = next((r for r, v, _, _ in vers if v == cur), -1) if cur else -1
        picked = (
            ([x for x in vers if x[1] == cur] + [x for x in vers if x[0] > crow][-1:])
            if cur
            else [vers[-1]]
        )
        for _, vid, raw, _ in picked:
            dec = decisions.get(vid)
            if (
                dec not in ("rejected", "withdrawn")
                and '"legal_relations"' in raw
                and (parsed := json.loads(raw)).get("legal_relations")
            ):
                carriers.append((vid, "confirmed" if dec == "approved" else "candidate", parsed))
    if not carriers or not (index := PolicyIndex.build(repo)).by_id:
        return RelationContext(False)

    rel_cache: dict[str, list[dict[str, Any]]] = {}
    dedup: dict[str, ActiveRelation] = {}
    for vid, status, content in carriers:
        for rel in content["legal_relations"]:
            cits = rel.get("citations") or []
            sdoc = index.by_id.get((cits[0].get("record_id") if cits else None) or "")
            tdoc = index.by_id.get(rel.get("target_record_id") or "")
            if not sdoc or not tdoc or sdoc.quality_state == "rejected":
                continue
            kind, spec = str(rel.get("kind") or ""), parse_scope(str(rel.get("scope") or ""))
            rkey = fingerprint(
                [
                    _group_key(sdoc, index.identities[sdoc.record_id]),
                    kind,
                    _group_key(tdoc, index.identities[tdoc.record_id]),
                    spec.normalized,
                ]
            )
            if rkey in dedup:
                prev = dedup[rkey]
                if prev.carrier_status != "confirmed" and status == "confirmed":
                    dedup[rkey] = ActiveRelation(
                        **{**prev.__dict__, "candidate_version": vid, "carrier_status": "confirmed"}
                    )
                continue
            s_rel = rel_cache.setdefault(sdoc.record_id, index.related(sdoc.record_id))
            t_rel = rel_cache.setdefault(tdoc.record_id, index.related(tdoc.record_id))
            s_ids = frozenset(
                m["record"].record_id for m in s_rel if m["match_kind"] != "suspected_same_policy"
            )
            dedup[rkey] = ActiveRelation(
                rkey,
                vid,
                status,
                sdoc,
                tdoc.record_id,
                kind,
                spec,
                rel,
                s_ids,
                {m["record"].record_id: m for m in t_rel},
            )
    if not dedup:
        return RelationContext(False)

    relations = tuple(dedup.values())
    by_target: dict[str, list[tuple[ActiveRelation, dict[str, Any]]]] = {}
    for rel in relations:
        for rid, minfo in rel.target_matches.items():
            by_target.setdefault(rid, []).append((rel, minfo))
    impacts_by_ver: dict[str, list[dict[str, Any]]] = {}
    item_impacts: list[tuple[dict[str, Any], dict[str, Any]]] = []
    if _table_exists(repo, "kw_impacts"):
        for r in repo.db.execute(
            "SELECT i.*, v.content_json AS vc, o.kind AS ok FROM kw_impacts i LEFT JOIN kw_versions v ON v.id=i.version_id LEFT JOIN kw_objects o ON o.id=v.object_id WHERE i.reason='legal_relation_candidate'"
        ):
            item = {k: r[k] for k in ("id", "source_id", "version_id", "reason", "state")}
            item["data"] = json.loads(r["data_json"]) if r["data_json"] else {}
            if r["version_id"]:
                impacts_by_ver.setdefault(r["version_id"], []).append(item)
            if r["ok"] == "item" and r["vc"]:
                item_impacts.append((item, json.loads(r["vc"])))
    base_of = {
        r["id"]: r["base_version"]
        for r in repo.db.execute("SELECT id, base_version FROM kw_versions")
    }
    return RelationContext(
        True, index, relations, by_target, impacts_by_ver, base_of, tuple(item_impacts)
    )


def _item_anchors(content: dict[str, Any]) -> list[Anchor]:
    out: list[Anchor] = []
    for e in [
        *content.get("citations", []),
        *(a for b in content.get("temporal_basis", []) for a in b.get("citations", [])),
    ]:
        try:
            out.append(Anchor.model_validate(e))
        except ValueError:
            continue
    return out


def _impact_matches(imp: dict[str, Any], rel: ActiveRelation) -> bool:
    data = imp.get("data") or {}
    if data.get("relation_key") == rel.relation_key:
        return True
    old = data.get("relation") or {}
    return (
        imp.get("source_id") in rel.source_group_ids
        and old.get("kind") == rel.kind
        and old.get("target_record_id") in rel.target_matches
        and parse_scope(str(old.get("scope") or "")).normalized == rel.scope_spec.normalized
    )


def _eval_item(
    repo, vid: str, content: dict[str, Any], rel: ActiveRelation, index: PolicyIndex
) -> dict[str, Any] | None:
    if vid == rel.candidate_version:
        return None
    anchors = _item_anchors(content)
    if {a.record_id for a in anchors} & rel.source_group_ids:
        return None
    if (
        _table_exists(repo, "kw_dependencies")
        and {
            r[0]
            for r in repo.db.execute(
                "SELECT target_id FROM kw_dependencies WHERE version_id=? AND kind='record'", (vid,)
            )
        }
        & rel.source_group_ids
    ):
        return None
    best_mk, best_ss, best_sr, rids = None, "not_matched", "", []
    for anc in anchors:
        minfo, doc = rel.target_matches.get(anc.record_id), index.by_id.get(anc.record_id)
        if not minfo or doc is None:
            continue
        ss, sr = match_scope(rel.scope_spec, locate_anchor(repo, doc, anc))
        if ss == "not_matched":
            continue
        mk = minfo["match_kind"]
        if best_mk is None or _MATCH_RANK[mk] > _MATCH_RANK[best_mk]:
            best_mk = mk
        if _SCOPE_RANK[ss] > _SCOPE_RANK[best_ss]:
            best_ss, best_sr = ss, sr
        if anc.record_id not in rids:
            rids.append(anc.record_id)
    if best_mk is None:
        return None
    return {
        "match_kind": best_mk,
        "needs_verification_only": best_mk == "suspected_same_policy",
        "matched_record_ids": rids,
        "scope_status": best_ss,
        "scope_reason": best_sr,
    }


def _dismissed_for_version(vid: str, rel: ActiveRelation, ctx: RelationContext) -> bool:
    cur, seen, first = vid, set(), True
    while cur and cur not in seen:
        seen.add(cur)
        if matched := [i for i in ctx.impacts_by_ver.get(cur, ()) if _impact_matches(i, rel)]:
            return all(
                i["state"] in (("dismissed", "resolved") if first else ("dismissed",))
                for i in matched
            )
        cur, first = ctx.base_of.get(cur) or "", False
    return False


def has_unresolved_relation_for_version(
    repo, version_id: str, *, context: RelationContext | None = None
) -> bool:
    ctx = build_relation_context(repo) if context is None else context
    if not ctx.has_relations or ctx.index is None:
        return False
    row = repo.db.execute(
        "SELECT v.content_json, o.kind FROM kw_versions v JOIN kw_objects o ON o.id=v.object_id WHERE v.id=?",
        (version_id,),
    ).fetchone()
    if not row or row["kind"] != "item":
        return False
    content = json.loads(row["content_json"])
    cand = {
        rel.relation_key: rel
        for anc in _item_anchors(content)
        for rel, _ in ctx.by_target.get(anc.record_id, ())
    }
    return any(
        _eval_item(repo, version_id, content, rel, ctx.index)
        and not _dismissed_for_version(version_id, rel, ctx)
        for rel in cand.values()
    )


def _insert_impact(db, rel: ActiveRelation, vid: str, payload: dict[str, Any]) -> bool:
    data = {
        "candidate_version": rel.candidate_version,
        "relation": rel.relation,
        "relation_key": rel.relation_key,
        "requires_human_resolution": True,
        **payload,
    }
    cur = db.execute(
        "INSERT OR IGNORE INTO kw_impacts(id,source_id,version_id,reason,state,data_json,created_at) VALUES(?,?,?,'legal_relation_candidate','pending',?,?)",
        (
            fingerprint(["legal_relation_v2", rel.relation_key, vid]),
            rel.source_record.record_id,
            vid,
            encoded(data),
            utc_now().isoformat(),
        ),
    )
    return bool(cur.rowcount)


def _sync_relation(knowledge, rel: ActiveRelation, ctx: RelationContext) -> bool:
    assert ctx.index is not None
    repo, db, mutated, affected = knowledge.repo, knowledge.db, False, {}
    for row in db.execute(
        "SELECT v.id, v.content_json FROM kw_versions v JOIN kw_objects o ON o.current_version=v.id WHERE o.kind='item'"
    ).fetchall():
        vid = row["id"]
        if not (ev := _eval_item(repo, vid, json.loads(row["content_json"]), rel, ctx.index)):
            continue
        if existing := [i for i in ctx.impacts_by_ver.get(vid, ()) if _impact_matches(i, rel)]:
            if not all(i["state"] in ("dismissed", "resolved") for i in existing):
                affected[vid] = ev
            continue
        if _dismissed_for_version(vid, rel, ctx):
            continue
        mutated = _insert_impact(db, rel, vid, ev) or mutated
        affected[vid] = ev
    if not affected:
        return mutated
    for row in db.execute(
        "SELECT v.id, v.content_json FROM kw_versions v JOIN kw_objects o ON o.current_version=v.id WHERE o.kind='page'"
    ).fetchall():
        pvid, content = row["id"], json.loads(row["content_json"])
        secs = [
            {"section_id": s["section_id"], "title": s["title"], "knowledge_versions": hits}
            for s in content.get("sections", [])
            if (hits := [kv for kv in s.get("knowledge_versions", []) if kv in affected])
        ]
        if not secs or any(_impact_matches(i, rel) for i in ctx.impacts_by_ver.get(pvid, ())):
            continue
        via = list(dict.fromkeys(kv for s in secs for kv in s["knowledge_versions"]))
        evs = [affected[kv] for kv in via]
        bm, bs = (
            max(evs, key=lambda e: _MATCH_RANK[e["match_kind"]]),
            max(evs, key=lambda e: _SCOPE_RANK[e["scope_status"]]),
        )
        mutated = (
            _insert_impact(
                db,
                rel,
                pvid,
                {
                    "match_kind": bm["match_kind"],
                    "needs_verification_only": bm["match_kind"] == "suspected_same_policy",
                    "matched_record_ids": list(
                        dict.fromkeys(r for e in evs for r in e["matched_record_ids"])
                    ),
                    "scope_status": bs["scope_status"],
                    "scope_reason": bs["scope_reason"],
                    "affected_sections": secs,
                    "via_knowledge_versions": via,
                },
            )
            or mutated
        )
    return mutated


def record_relation_impacts_for_version(
    knowledge, candidate_version: str, content: dict[str, Any]
) -> None:
    if content.get("legal_relations"):
        sync_relation_impacts(knowledge)


def sync_relation_impacts(knowledge, *, context: RelationContext | None = None) -> bool:
    ctx = build_relation_context(knowledge.repo) if context is None else context
    if not ctx.has_relations:
        return False
    mutated = False
    for rel in ctx.relations:
        mutated = _sync_relation(knowledge, rel, ctx) or mutated
    return mutated


def _doc_label(doc: DocumentRecord) -> str:
    return (
        f"《{doc.title}》（{doc.document_number}，记录 {doc.record_id}）"
        if doc.document_number
        else f"《{doc.title}》（记录 {doc.record_id}）"
    )


def _overlaps(
    repo,
    anc: Anchor,
    aloc: dict[str, Any],
    exact_ids: set[str],
    content: dict[str, Any],
    index: PolicyIndex,
) -> bool:
    for ianc in _item_anchors(content):
        if ianc.record_id not in exact_ids:
            continue
        if ianc.segment_id == anc.segment_id:
            return True
        if ianc.source_part != anc.source_part or not (doc := index.by_id.get(ianc.record_id)):
            continue
        iloc, cmpd = locate_anchor(repo, doc, ianc), False
        for lvl in _LEVELS:
            a, b = aloc["levels"][lvl], iloc["levels"][lvl]
            if a and b:
                cmpd = True
                if not (a & b):
                    break
        else:
            if cmpd or (not aloc["levels"]["article"] and not aloc["levels"]["item"]):
                return True
    return False


def _disposition(
    repo,
    anc: Anchor,
    aloc: dict[str, Any],
    exact_ids: set[str],
    rel: ActiveRelation,
    ctx: RelationContext,
) -> tuple[str, bool]:
    assert ctx.index is not None
    states = [
        str(i["state"])
        for i, c in ctx.item_impacts
        if _impact_matches(i, rel) and _overlaps(repo, anc, aloc, exact_ids, c, ctx.index)
    ]
    if rel.carrier_status == "confirmed" or "resolved" in states:
        return "confirmed_change", True
    if "claimed" in states:
        return "claimed", True
    if "pending" in states or not states:
        return "pending", True
    return ("dismissed", False) if all(s == "dismissed" for s in states) else ("pending", True)


def _format_warning(rel: ActiveRelation, mk: str, ss: str, sr: str, disp: str) -> str:
    head = {
        "pending": "未决法律关系候选（待人工核查）",
        "claimed": "法律关系修订处理中（未决）",
        "confirmed_change": "已确认或已触发知识修订的政策变更（直接引用旧原文须核对新规）",
        "dismissed": "已人工判定无影响",
    }.get(disp, "待核查")
    parts = [
        f"{head}：{_doc_label(rel.source_record)} 指向目标资料存在“{_REL_LABEL.get(rel.kind, rel.kind)}”关系"
    ]
    if mk != "exact_target":
        parts.append(f"命中方式为{_MATCH_LABEL[mk]}（目标记录 {rel.target_record_id}）")
    parts.append(f"范围待核：{sr}" if ss == "scope_needs_review" else f"范围：{rel.scope_spec.raw}")
    if mk == "suspected_same_policy":
        parts.append("仅提示人工核查，绝不直接判废")
    return "；".join(parts) + "。"


def _mirror_and_status(
    repo, doc: DocumentRecord, index: PolicyIndex | None
) -> list[dict[str, Any]]:
    if index is not None:
        related, latest = index.related(doc.record_id), index.latest_by_url
    else:
        ident = policy_identity(doc.document_number, doc.title, doc.record_id)
        peers = {doc.record_id: doc}
        for (raw,) in repo.db.execute(
            "SELECT record_json FROM documents WHERE source_id=? AND canonical_url=? ORDER BY rowid",
            (doc.source_id, doc.canonical_url),
        ):
            d = DocumentRecord.model_validate_json(raw)
            peers[d.record_id] = d
        if ident["identity_status"] == "candidate":
            sql, params = (
                (
                    "SELECT d.record_json FROM policy_records p JOIN documents d ON d.id=p.record_id WHERE p.policy_key=? ORDER BY d.rowid",
                    (ident["policy_key"],),
                )
                if _table_exists(repo, "policy_records")
                else (
                    "SELECT record_json FROM documents WHERE record_json LIKE '%\"document_number\"%' ORDER BY rowid",
                    (),
                )
            )
            for (raw,) in repo.db.execute(sql, params):
                d = DocumentRecord.model_validate_json(raw)
                if (
                    params
                    or policy_identity(d.document_number, d.title, d.record_id)["policy_key"]
                    == ident["policy_key"]
                ):
                    peers[d.record_id] = d
        latest = {
            (d.source_id, d.canonical_url): d.record_id
            for d in peers.values()
            if d.quality_state != "rejected"
        }
        ab = normalize_body_text(doc.body_text)
        related = [
            {
                "record": d,
                "match_kind": "exact_target"
                if d.record_id == doc.record_id
                else (
                    "same_source_version"
                    if (d.source_id, d.canonical_url) == (doc.source_id, doc.canonical_url)
                    else "same_number_mirror"
                ),
                "body_comparison": "same_text"
                if ab and ab == normalize_body_text(d.body_text)
                else "different_text",
            }
            for d in peers.values()
        ]
    out, seen = [], set()
    for item in related:
        o: DocumentRecord = item["record"]
        is_self = o.record_id == doc.record_id
        if o.quality_state == "rejected" or (
            not is_self and latest.get((o.source_id, o.canonical_url)) != o.record_id
        ):
            continue
        if (
            not is_self
            and item["match_kind"] == "same_number_mirror"
            and item["body_comparison"] == "different_text"
            and (k := f"diff:{o.record_id}") not in seen
        ):
            seen.add(k)
            out.append(
                {
                    "kind": "mirror_text_diff",
                    "relation_key": k,
                    "source_record_id": o.record_id,
                    "target_record_id": doc.record_id,
                    "match_kind": "same_number_mirror",
                    "scope_status": "matched_whole",
                    "disposition": "pending",
                    "should_warn": True,
                    "warning": f"同文号同机关多站镜像正文存在差异：对比来源 {o.source_id} {_doc_label(o)}，请人工核对原文，仅提示核查，不直接判废。",
                }
            )
        claim = (o.source_status_claim or "").strip()
        if (
            item["match_kind"] != "suspected_same_policy"
            and claim
            and any(f in claim for f in _CLAIMS)
            and (k := f"claim:{o.record_id}:{claim}") not in seen
        ):
            seen.add(k)
            via = (
                "当前引用资料"
                if is_self
                else f"{_MATCH_LABEL[item['match_kind']]}（来源 {o.source_id}，记录 {o.record_id}）"
            )
            out.append(
                {
                    "kind": "source_status_claim",
                    "relation_key": k,
                    "source_record_id": o.record_id,
                    "target_record_id": doc.record_id,
                    "match_kind": item["match_kind"],
                    "scope_status": "matched_whole",
                    "disposition": "pending",
                    "should_warn": True,
                    "warning": f"来源效力标注待核：{via} 标注状态为“{claim}”，仅提示人工核查实际效力，不直接判废。",
                }
            )
    return out


def source_warnings(repo, record: DocumentRecord, context: RelationContext) -> list[str]:
    """整份原件的效力标注和镜像差异，无须先提交引用。"""
    return [
        entry["warning"]
        for entry in _mirror_and_status(repo, record, context.index)
        if entry["should_warn"]
    ]


def change_candidates(
    context: RelationContext,
    record: DocumentRecord,
    *,
    part: str | None = None,
    clause: str = "",
    attachment_label: str = "",
) -> list[str]:
    """预检尚无逐字引文，只排除范围确定不重叠的候选，不沿用其他意见的处置。"""
    targets = context.by_target.get(record.record_id)
    if not targets:
        return []
    spec = parse_scope(clause)
    label = parse_scope(attachment_label)
    location = {
        "part": part,
        "att_nums": label.att_nums,
        "att_kws": label.att_kws,
        "att_count": len(record.attachments),
        "other_kws": frozenset(),
        "levels": spec.levels,
    }
    result = []
    for rel, _ in targets:
        if record.record_id in rel.source_group_ids:
            continue
        if part and match_scope(rel.scope_spec, location)[0] == "not_matched":
            continue
        result.append(
            f"请核对{_doc_label(rel.source_record)}涉及的范围“{rel.scope_spec.raw}”，"
            "对照具体引文判断影响。"
        )
    return list(dict.fromkeys(result))


def anchor_relations(
    repo, anchor: Anchor, *, context: RelationContext | None = None
) -> list[dict[str, Any]]:
    """返回直接报告引用锚点关联的结构化政策关系与镜像风险明细（只读，支持复用单次快照）。"""
    checked = anchor if isinstance(anchor, Anchor) else Anchor.model_validate(anchor)
    ctx = build_relation_context(repo) if context is None else context
    if not ctx.has_relations or ctx.index is None:
        if not _table_exists(repo, "documents"):
            return []
        try:
            doc = repo.get_document(checked.record_id)
        except KeyError:
            return []
        return _mirror_and_status(repo, doc, None)
    if (doc := ctx.index.by_id.get(checked.record_id)) is None:
        return []
    aloc = locate_anchor(repo, doc, checked)
    exact_ids = {
        m["record"].record_id
        for m in ctx.index.related(doc.record_id)
        if m["match_kind"] != "suspected_same_policy"
    }
    entries: list[dict[str, Any]] = []
    for rel, minfo in ctx.by_target.get(doc.record_id, ()):
        if doc.record_id in rel.source_group_ids:
            continue
        ss, sr = match_scope(rel.scope_spec, aloc)
        if ss == "not_matched":
            continue
        disp, warn = _disposition(repo, checked, aloc, exact_ids, rel, ctx)
        mk = minfo["match_kind"]
        entries.append(
            {
                "kind": "legal_relation",
                "relation_key": rel.relation_key,
                "relation_kind": rel.kind,
                "source_record_id": rel.source_record.record_id,
                "target_record_id": rel.target_record_id,
                "match_kind": mk,
                "needs_verification_only": mk == "suspected_same_policy",
                "scope": rel.scope_spec.raw,
                "scope_status": ss,
                "scope_reason": sr,
                "disposition": disp,
                "should_warn": warn,
                "warning": _format_warning(rel, mk, ss, sr, disp),
            }
        )
    entries.extend(_mirror_and_status(repo, doc, ctx.index))
    return entries


def relation_warnings(repo, anchor: Anchor, *, context: RelationContext | None = None) -> list[str]:
    """供研究报告直接调用的只读关系告警接口；单次评估可显式传入 build_relation_context(repo) 复用快照。"""
    return list(
        dict.fromkeys(
            e["warning"]
            for e in anchor_relations(repo, anchor, context=context)
            if e["should_warn"]
        )
    )
