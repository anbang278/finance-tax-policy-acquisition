"""P0-05 政策变更跨镜像、条款、知识/Wiki 与直接报告共同影响及查询开销测试（离线虚构样本）。"""

from __future__ import annotations

import inspect
from contextlib import closing, contextmanager
from datetime import date

import pytest
from test_knowledge import approve, result_for
from test_knowledge import kb as kb  # noqa: PLC0414 -- pytest fixture re-export

from ftr.evidence import EvidenceStore
from ftr.knowledge.commands import dispatch
from ftr.knowledge.indexing import encoded, fingerprint, segments
from ftr.knowledge.models import Anchor, KnowledgeError
from ftr.knowledge.relations import (
    anchor_relations,
    build_relation_context,
    parse_scope,
    relation_warnings,
)
from ftr.knowledge.service import Knowledge, now
from ftr.models import Attachment, DocumentRecord, DocumentType, digest, new_id
from ftr.policy import policy_groups, policy_identity
from ftr.repository import Repository


def _doc(
    k: Knowledge,
    base: DocumentRecord,
    url: str,
    body: str,
    *,
    title: str = "虚构财税政策",
    number: str | None = "财政部 税务总局公告2025年第17701号",
    source_id: str = "mof",
    stage: str = "formal",
    doc_type: DocumentType = DocumentType.POLICY_FILE,
    status_claim: str | None = None,
    attachments: list[tuple[str, str, str]] | None = None,
    reindex: bool = True,
) -> DocumentRecord:
    task = k.db.execute("SELECT id FROM tasks LIMIT 1").fetchone()[0]
    ev = EvidenceStore(k.root).save(f"<html>{url}:{body}</html>".encode(), url, url, "text/html")
    k.repo.save_evidence(ev)
    atts = []
    for aurl, label, text in attachments or []:
        aev = EvidenceStore(k.root).save(f"{aurl}:{text}".encode(), aurl, aurl, "text/plain")
        k.repo.save_evidence(aev)
        atts.append(
            Attachment(
                url=aurl,
                label=label,
                evidence_id=aev.evidence_id,
                download_state="saved",
                extraction_state="text",
                text=text,
            )
        )
    doc = base.model_copy(
        deep=True,
        update={
            "record_id": new_id(),
            "source_id": source_id,
            "source_url": url,
            "canonical_url": url,
            "title": title,
            "listing_title": title,
            "document_type": doc_type,
            "document_number": number,
            "body_text": body,
            "body_sha256": digest(body.encode()),
            "evidence_id": ev.evidence_id,
            "attachments": atts,
            "issued_date": date(2025, 1, 1),
            "published_date": date(2025, 1, 1),
            "content_stage": stage,
            "source_status_claim": status_claim,
            "quality_state": "validated",
            "limitations": [],
        },
    )
    k.repo.add_document(task, doc)
    if reindex:
        k.reindex()
    return doc


def _anchor(
    k: Knowledge,
    rec: DocumentRecord,
    quote: str | None = None,
    part: str = "body",
    att: str | None = None,
) -> Anchor:
    eid = next(a.evidence_id for a in rec.attachments if a.label == att) if att else None
    for s in segments(k.repo, rec):
        if s["source_part"] != part or (eid and s["evidence_id"] != eid):
            continue
        q = s["text"] if quote is None else quote
        if q in s["text"]:
            i = s["text"].index(q)
            return Anchor(
                **{
                    f: s[f]
                    for f in (
                        "segment_id",
                        "record_id",
                        "evidence_id",
                        "source_part",
                        "text_version_digest",
                        "page_number",
                    )
                },
                quote=q,
                start_offset=i,
                end_offset=i + len(q),
            )
    raise AssertionError(f"锚点未定位: {part}/{quote}")


def _rel(target: DocumentRecord, scope: str, anc: Anchor, kind: str = "repeals") -> dict:
    return {
        "kind": kind,
        "target_record_id": target.record_id,
        "scope": scope,
        "citations": [anc.model_dump(mode="json")],
    }


def _item(
    k: Knowledge,
    rec: DocumentRecord,
    *,
    anc: Anchor | None = None,
    title: str = "虚构知识",
    stmt: str = "虚构规则",
    rels: list[dict] | None = None,
    extra: list[str] | None = None,
    publish: bool = True,
) -> str:
    a = anc or _anchor(k, rec)
    job = k.create_job(
        "extract", "cit-conditions", list(dict.fromkeys([rec.record_id, *(extra or [])]))
    )
    res = result_for(k, job, title=title)
    res["outputs"][0]["content"].update(
        statement=stmt, citations=[a.model_dump(mode="json")], legal_relations=rels or []
    )
    vid = k.submit(res)["versions"][0]
    if publish:
        approve(k, vid)
    return vid


def _page(k: Knowledge, title: str, sections: list[tuple[str, str, list[str]]]) -> str:
    kvs = list(dict.fromkeys(v for _, _, vs in sections for v in vs))
    job = k.create_job("compile", "cit-conditions", [], knowledge_versions=kvs)
    pkg = k.package(job["id"])
    vid = k.submit(
        {
            "job_id": job["id"],
            "attempt_id": pkg["attempt_id"],
            "input_digest": pkg["input_digest"],
            "submission_key": "wiki-" + new_id(),
            "outputs": [
                {
                    "kind": "page",
                    "title": title,
                    "content": {
                        "sections": [
                            {"section_id": sid, "title": st, "text": st, "knowledge_versions": vs}
                            for sid, st, vs in sections
                        ],
                        "limitations": [],
                    },
                }
            ],
        }
    )["versions"][0]
    approve(k, vid)
    return vid


@contextmanager
def _count_doc_scans(db):
    counts = [0]

    def _trace(sql: str) -> None:
        if "SELECT record_json FROM documents ORDER BY rowid" in sql:
            counts[0] += 1

    db.set_trace_callback(_trace)
    try:
        yield counts
    finally:
        db.set_trace_callback(None)


def test_cross_mirror_impacts_and_direct_report_without_downstream(kb):
    """跨镜像共同影响知识/Wiki章节与直接报告，无下游知识也能定位且不受自由文本误导。"""
    k, base = kb
    assert list(inspect.signature(relation_warnings).parameters)[:2] == ["repo", "anchor"]

    body = "第一条 符合条件的主体可以按规定享受减免。"
    a = _doc(k, base, "https://www.mof.gov.cn/a", body, number="财政部 税务总局公告2025年第17701号")
    b = _doc(
        k,
        base,
        "https://fgk.chinatax.gov.cn/b",
        body,
        number="税务总局 财政部公告２０２５年第１７７０１号",
        source_id="chinatax",
    )
    _doc(
        k,
        base,
        "https://www.mof.gov.cn/noise",
        "答疑：并未废止财政部 税务总局公告2025年第17701号。",
        number=None,
        doc_type=DocumentType.RELEASE_MESSAGE,
    )
    anc_a, anc_b = _anchor(k, a), _anchor(k, b)
    assert relation_warnings(k.repo, anc_a) == [] and relation_warnings(k.repo, anc_b) == []

    # 无下游知识时，直接报告仍能定位 B 及其镜像 A 的未决关系
    c = _doc(
        k,
        base,
        "https://www.mof.gov.cn/c",
        "自2026年10月起废止原规则。",
        number="财政部 税务总局公告2026年第17702号",
    )
    anc_c = _anchor(k, c)
    vc = _item(
        k, c, anc=anc_c, rels=[_rel(b, "全部条款", anc_c)], extra=[b.record_id], publish=False
    )
    assert [i for i in k.listing("impacts") if i["reason"] == "legal_relation_candidate"] == []
    assert any("废止" in w and "镜像" in w for w in relation_warnings(k.repo, anc_a))
    assert any("废止" in w for w in relation_warnings(k.repo, anc_b))
    assert relation_warnings(k.repo, anc_c) == []

    # 建立 A/B 正式知识及 Wiki 后，再提交关系验证共同待核与章节可追踪
    k.review(vc, "rejected", "先撤回以便建立基线", actor="human")
    ia = _item(k, a, anc=anc_a, title="镜像A", stmt="A口径享受减免")
    ib = _item(k, b, anc=anc_b, title="镜像B", stmt="B口径享受减免")
    pa = _page(k, "专题A", [("sec_a", "A章节", [ia])])
    pb = _page(k, "专题B", [("sec_b", "B章节", [ib])])
    _item(k, c, anc=anc_c, rels=[_rel(b, "全部条款", anc_c)], extra=[b.record_id], publish=False)

    assert all(k.dependency(v) == "needs_review" for v in (ia, ib, pa, pb))
    assert not [
        x for x in k.search("享受减免", kind="item")["items"] if x["version_id"] in (ia, ib)
    ]
    imps = {
        i["version_id"]: i["data"]
        for i in k.listing("impacts")
        if i["reason"] == "legal_relation_candidate"
    }
    assert (
        imps[ia]["match_kind"] == "same_number_mirror" and imps[ib]["match_kind"] == "exact_target"
    )
    assert [s["section_id"] for s in imps[pa]["affected_sections"]] == ["sec_a"]
    assert [s["section_id"] for s in imps[pb]["affected_sections"]] == ["sec_b"]


def test_mirrors_versions_suspected_and_no_cross_issuer_or_similarity_false_positives(kb):
    """同正文/同源版本/可解释疑似同文仅提示核查；严禁跨机关、无关正文或相似词句误伤。"""
    k, base = kb
    body = "第一条 对虚构示范企业购置指定设备给予一次性税前扣除。"
    b1 = _doc(
        k,
        base,
        "https://fgk.chinatax.gov.cn/m-b",
        body,
        title="关于示范设备扣除公告",
        number="财政部 税务总局公告2025年第19001号",
        source_id="chinatax",
    )
    b2 = _doc(
        k,
        base,
        "https://fgk.chinatax.gov.cn/m-b",
        body + "\n补充执行。",
        title="关于示范设备扣除公告",
        number="财政部 税务总局公告2025年第19001号",
        source_id="chinatax",
    )
    m_nb = _doc(
        k, base, "https://www.mof.gov.cn/m-nb", body, title="关于示范设备扣除公告", number=None
    )
    draft = _doc(
        k,
        base,
        "https://www.mof.gov.cn/m-draft",
        body,
        title="关于示范设备扣除公告（征求意见稿）",
        number=None,
        stage="draft",
    )
    fwd = _doc(
        k,
        base,
        "https://tianjin.chinatax.gov.cn/m-fwd",
        "各区税务局转发：\n" + body,
        title="转发关于示范设备扣除公告",
        number=None,
        source_id="tax_tianjin_policy",
    )
    # 误伤反例：跨机关同号、同标题不同文、相似词句非转发、未登记不同机关同号
    other_iss = _doc(
        k,
        base,
        "https://fgk.chinatax.gov.cn/m-o",
        body,
        title="关于示范设备扣除公告",
        number="国家税务总局公告2025年第19001号",
        source_id="chinatax",
    )
    unrel = _doc(
        k,
        base,
        "https://www.mof.gov.cn/m-u",
        "测试正文，与设备扣除毫无关系。",
        title="关于示范设备扣除公告",
        number=None,
    )
    sim_only = _doc(
        k,
        base,
        "https://www.mof.gov.cn/m-s",
        "第一条 对虚构示范企业购置指定设备给予分期折旧，比例百分之五十。",
        title="关于示范设备扣除公告",
        number=None,
    )
    bj_a = _doc(
        k,
        base,
        "https://www.mof.gov.cn/bj-a",
        "北京市试点甲。",
        title="北京试点",
        number="北京市税务局公告2025年第9号",
    )
    bj_b = _doc(
        k,
        base,
        "https://fgk.chinatax.gov.cn/bj-b",
        "北京市试点甲（转载）。",
        title="北京试点转载",
        number="北京市税务局公告〔2025〕第9号",
        source_id="chinatax",
    )
    sh_9 = _doc(
        k,
        base,
        "https://fgk.chinatax.gov.cn/sh-9",
        "上海市试点乙。",
        title="上海试点",
        number="上海市税务局公告2025年第9号",
        source_id="chinatax",
    )
    assert (
        policy_identity(bj_a.document_number, bj_a.title, bj_a.record_id)["identity_status"]
        == "unresolved"
    )

    c = _doc(
        k,
        base,
        "https://www.mof.gov.cn/m-c",
        "废止原文件。",
        number="财政部 税务总局公告2026年第19002号",
    )
    i_m, i_fwd = _item(k, m_nb, stmt="镜像"), _item(k, fwd, stmt="转发")
    safe_items = [
        _item(k, d, stmt=f"安全{idx}") for idx, d in enumerate((other_iss, unrel, sim_only, sh_9))
    ]
    anc_c = _anchor(k, c)
    _item(
        k,
        c,
        anc=anc_c,
        rels=[_rel(b2, "全文", anc_c), _rel(bj_a, "全文", anc_c)],
        extra=[b2.record_id, bj_a.record_id],
        publish=False,
    )

    assert k.dependency(i_m) == "needs_review" and k.dependency(i_fwd) == "needs_review"
    assert all(k.dependency(v) == "checked" for v in safe_items)
    assert all(
        relation_warnings(k.repo, _anchor(k, d)) == [] for d in (other_iss, unrel, sim_only, sh_9)
    )
    assert any(
        r["match_kind"] == "same_source_version" for r in anchor_relations(k.repo, _anchor(k, b1))
    )
    for d in (draft, fwd, bj_b):
        assert any(
            "疑似同文" in w and "不直接判废" in w for w in relation_warnings(k.repo, _anchor(k, d))
        )
    g19001 = next(
        g for g in policy_groups(k.repo) if g["identity"]["original_number"] == b1.document_number
    )
    assert draft.record_id not in {s["record_id"] for s in g19001["sources"]}
    assert {draft.record_id, fwd.record_id}.issubset(
        {s["record_id"] for s in g19001["suspected_matches"]}
    )


def test_clause_level_local_scope_and_ambiguous_fallback(kb):
    """附件目录第66项 vs 正文第十条/款级/附件编号/交叉引用隔离；定位不足标范围待核。"""
    k, base = kb
    assert parse_scope("正文第3条至第5条").levels["article"] == frozenset({3, 4, 5})
    assert parse_scope("第十条").normalized == parse_scope("第10条").normalized

    body = (
        "第一条 除第十条另有规定外，适用于试点企业。\n"
        "第五条 应当保存留存备查资料。\n"
        "第十条 符合条件主体按以下款项执行：\n"
        "第一款 从事非限制行业的小微企业可享受减免。\n"
        "第二款 年应纳税所得额不超过300万元的适用优惠税率。"
    )
    att1 = "虚构目录说明：列示专项项目。\n第12项 农机购置项目。\n六十六、节能环保设备。\n续行说明：按投资额抵免。"
    att2 = "第66项 申报表附列填报栏次。"
    atts = [
        ("https://www.mof.gov.cn/a1.txt", "附件1：优惠目录", att1),
        ("https://www.mof.gov.cn/a2.txt", "附件2：申报表", att2),
    ]
    a = _doc(
        k,
        base,
        "https://www.mof.gov.cn/cl-a",
        body,
        number="财政部 税务总局公告2025年第20001号",
        attachments=atts,
    )
    b = _doc(
        k,
        base,
        "https://fgk.chinatax.gov.cn/cl-b",
        body,
        number="财政部 税务总局公告2025年第20001号",
        source_id="chinatax",
        attachments=atts,
    )

    anc_1 = _anchor(k, a, "第一条 除第十条另有规定外，适用于试点企业。")
    anc_5 = _anchor(k, a, "第五条 应当保存留存备查资料。")
    anc_10_1 = _anchor(k, a, "从事非限制行业的小微企业可享受减免。")
    anc_10_2 = _anchor(k, a, "年应纳税所得额不超过300万元的适用优惠税率。")
    anc_intro = _anchor(k, a, "虚构目录说明：列示专项项目。", "attachment", "附件1：优惠目录")
    anc_12 = _anchor(k, a, "农机购置项目。", "attachment", "附件1：优惠目录")
    anc_66 = _anchor(k, a, "续行说明：按投资额抵免。", "attachment", "附件1：优惠目录")
    anc_a2 = _anchor(k, a, "申报表附列填报栏次。", "attachment", "附件2：申报表")

    k1, k10_1, k10_2 = _item(k, a, anc=anc_1), _item(k, a, anc=anc_10_1), _item(k, a, anc=anc_10_2)
    k12, k66, ka2 = _item(k, a, anc=anc_12), _item(k, a, anc=anc_66), _item(k, a, anc=anc_a2)
    w_mix = _page(
        k,
        "综合专题",
        [("sec_body10", "正文第十条", [k10_1, k10_2]), ("sec_dir66", "目录第66项", [k66])],
    )
    w_body = _page(k, "仅正文专题", [("sec_only10", "正文第十条", [k10_2])])

    # 1) 附件1目录第66项局部修改
    c1 = _doc(
        k,
        base,
        "https://www.mof.gov.cn/cl-c1",
        "调整第66项。",
        number="财政部 税务总局公告2026年第20002号",
    )
    ac1 = _anchor(k, c1)
    _item(
        k,
        c1,
        anc=ac1,
        rels=[_rel(b, "附件1目录第66项", ac1, "amends")],
        extra=[b.record_id],
        publish=False,
    )
    assert k.dependency(k66) == "needs_review" and k.dependency(w_mix) == "needs_review"
    assert all(k.dependency(v) == "checked" for v in (k1, k10_1, k10_2, k12, ka2, w_body))
    mix_imp = next(
        i
        for i in k.listing("impacts")
        if i["reason"] == "legal_relation_candidate" and i["version_id"] == w_mix
    )
    assert [s["section_id"] for s in mix_imp["data"]["affected_sections"]] == ["sec_dir66"]
    assert relation_warnings(k.repo, anc_66) and not any(
        relation_warnings(k.repo, x) for x in (anc_10_2, anc_12, anc_a2)
    )
    assert anchor_relations(k.repo, anc_intro)[0]["scope_status"] == "scope_needs_review"

    # 2) 正文第十条第二款局部修改（第一条交叉引用不误伤）
    c2 = _doc(
        k,
        base,
        "https://www.mof.gov.cn/cl-c2",
        "修改第十条第二款。",
        number="财政部 税务总局公告2026年第20003号",
    )
    ac2 = _anchor(k, c2)
    _item(
        k,
        c2,
        anc=ac2,
        rels=[_rel(b, "正文第十条第二款", ac2, "amends")],
        extra=[b.record_id],
        publish=False,
    )
    assert k.dependency(k10_2) == "needs_review" and k.dependency(w_body) == "needs_review"
    assert k.dependency(k1) == "checked" and k.dependency(k10_1) == "checked"
    assert relation_warnings(k.repo, anc_10_2) and not any(
        relation_warnings(k.repo, x) for x in (anc_1, anc_5, anc_10_1)
    )

    # 3) 模糊范围标待核，不错认整文
    c3 = _doc(
        k,
        base,
        "https://www.mof.gov.cn/cl-c3",
        "局部废止。",
        number="财政部 税务总局公告2026年第20004号",
    )
    ac3 = _anchor(k, c3)
    _item(
        k,
        c3,
        anc=ac3,
        rels=[_rel(b, "部分条款", ac3, "partially_repeals")],
        extra=[b.record_id],
        publish=False,
    )
    r5 = anchor_relations(k.repo, anc_5)
    assert r5 and r5[0]["scope_status"] == "scope_needs_review" and "不认作整文" in r5[0]["warning"]


def test_human_disposition_freshness_across_writes_and_late_objects(kb):
    """人审处置、保留旧文+新规双引用修订关闭、跨写入零旧缓存、后建对象拦截与 scan 幂等。"""
    k, base = kb
    a = _doc(
        k,
        base,
        "https://www.mof.gov.cn/d-a",
        "第一条 原比例。",
        number="财政部 税务总局公告2025年第21001号",
    )
    b = _doc(
        k,
        base,
        "https://fgk.chinatax.gov.cn/d-b",
        "第一条 原比例。",
        number="财政部 税务总局公告2025年第21001号",
        source_id="chinatax",
    )
    c1 = _doc(
        k,
        base,
        "https://www.mof.gov.cn/d-c1",
        "修订第一条。",
        number="财政部 税务总局公告2026年第21002号",
    )
    anc_a, anc_b, anc_c1 = _anchor(k, a), _anchor(k, b), _anchor(k, c1)

    ia = _item(k, a, anc=anc_a, stmt="原比例")
    pa = _page(k, "专题", [("s1", "比例", [ia])])
    assert k.dependency(ia) == "checked" and relation_warnings(k.repo, anc_a) == []

    # 写入新关系后立即生效（绝无跨写入旧判断）
    v_c1 = _item(
        k,
        c1,
        anc=anc_c1,
        rels=[_rel(b, "正文第一条", anc_c1, "amends")],
        extra=[b.record_id],
        publish=False,
    )
    assert k.dependency(ia) == "needs_review" and relation_warnings(k.repo, anc_a)

    # 后建依赖 B 且未引用 C1 的新知识立即被拦截
    v_late = _item(k, b, anc=anc_b, stmt="后建规则", publish=False)
    assert k.dependency(v_late) == "needs_review"
    with pytest.raises(KnowledgeError, match="依赖待核查"):
        k.review(v_late, "approved", "尝试跳过未决关系", actor="human")

    # 1) no_impact (dismissed)：dependency 恢复、单条款候选静音、重复 scan 幂等
    imp1 = next(
        i
        for i in k.listing("impacts")
        if i["reason"] == "legal_relation_candidate" and i["version_id"] == ia
    )
    dispatch(
        k.repo,
        {
            "operation": "impact.resolve",
            "arguments": {
                "id": imp1["id"],
                "topic_id": "cit-conditions",
                "resolution": "no_impact",
                "reason": "无影响",
            },
        },
        None,
    )
    assert k.dependency(ia) == "checked" and relation_warnings(k.repo, anc_a) == []
    k.scan()
    snap = k.listing("impacts")
    k.scan()
    assert k.listing("impacts") == snap and k.row("kw_impacts", imp1["id"])["state"] == "dismissed"

    # 2) 新规 C2 触发修订：新版本同时引用旧文 A + 新规 C2（且继承祖先对 C1 的 dismissed）可审核发布并关闭
    c2 = _doc(
        k,
        base,
        "https://www.mof.gov.cn/d-c2",
        "再次修订第一条。",
        number="财政部 税务总局公告2026年第21003号",
    )
    anc_c2 = _anchor(k, c2)
    v_c2 = _item(
        k,
        c2,
        anc=anc_c2,
        rels=[_rel(b, "正文第一条", anc_c2, "amends")],
        extra=[b.record_id],
        publish=False,
    )
    imp2 = next(
        i
        for i in k.listing("impacts")
        if i["reason"] == "legal_relation_candidate"
        and i["version_id"] == ia
        and i["source_id"] == c2.record_id
    )
    args = {"id": imp2["id"], "topic_id": "cit-conditions", "reason": "按新规修订"}
    created = dispatch(k.repo, {"operation": "impact.resolve", "arguments": args}, None)
    rev = result_for(k, created["job"], title="修订版", object_id=k.version(ia)["object_id"])
    rev["outputs"][0]["content"].update(
        statement="按新规修订",
        citations=[anc_a.model_dump(mode="json"), anc_c2.model_dump(mode="json")],
    )
    ia_new = k.submit(rev)["versions"][0]
    assert k.dependency(ia_new) == "checked"
    approve(k, ia_new)
    assert dispatch(
        k.repo,
        {"operation": "impact.resolve", "arguments": {**args, "resolution": "revision_published"}},
        None,
    ) == {"state": "resolved", "version_id": ia_new}
    # 直接报告仍引用旧原文 A 时识别 confirmed_change 并提示；人工退回载体后清空告警
    assert any(r["disposition"] == "confirmed_change" for r in anchor_relations(k.repo, anc_a))
    k.review(v_c2, "rejected", "撤回错误候选", actor="human")
    k.review(v_c1, "rejected", "撤回候选", actor="human")
    assert relation_warnings(k.repo, anc_a) == []
    assert k.dependency(pa) == "needs_review"


def test_query_cost_without_and_with_relations_and_readonly_legacy(kb):
    """验证无关系零全表扫、有关系单次快照复用不膨胀、旧 impact 与 v4/v5 只读兼容。"""
    k, base = kb
    assert k.db.execute("PRAGMA user_version").fetchone()[0] == 8
    docs = [
        _doc(
            k,
            base,
            f"https://www.mof.gov.cn/b-{i}",
            f"第一条 样本规则第{i}号。",
            title=f"政策{i}",
            number=f"财政部 税务总局公告2025年第{30000 + i}号",
            reindex=False,
        )
        for i in range(15)
    ]
    k.reindex()
    anchors = [_anchor(k, d) for d in docs]
    items = [
        _item(k, docs[i], anc=anchors[i], title=f"知识{i}", stmt=f"样本规则{i}") for i in range(8)
    ]
    page_vid = _page(k, "批量专题", [(f"s{i}", f"节{i}", [items[i]]) for i in range(8)])

    # 1) 无任何 legal_relations：dependency / search / relation_warnings / scan 全部 0 次全表扫 documents
    with _count_doc_scans(k.db) as scans:
        assert k.dependency(page_vid) == "checked"
        assert len(k.search("样本规则", kind="item")["items"]) == 8
        assert all(relation_warnings(k.repo, a) == [] for a in anchors)
        k.scan()
    assert scans[0] == 0

    # 2) 新增 1 条 legal_relation：显式快照评估 15 锚点仅 1 次扫表；search 1 次；scan <= 2 次；他处 7 条无误伤
    m0 = _doc(
        k,
        base,
        "https://fgk.chinatax.gov.cn/b-0-m",
        docs[0].body_text,
        title=docs[0].title,
        number=docs[0].document_number,
        source_id="chinatax",
    )
    c = _doc(
        k,
        base,
        "https://www.mof.gov.cn/b-c",
        "废止30000号。",
        number="财政部 税务总局公告2026年第39999号",
    )
    anc_c = _anchor(k, c)
    rel = _rel(m0, "全文", anc_c)
    vc = _item(k, c, anc=anc_c, rels=[rel], extra=[m0.record_id], publish=False)

    with _count_doc_scans(k.db) as scans_rep:
        ctx = build_relation_context(k.repo)
        assert [bool(relation_warnings(k.repo, a, context=ctx)) for a in anchors] == [True] + [
            False
        ] * 14
    assert scans_rep[0] == 1

    with _count_doc_scans(k.db) as scans_search:
        assert len(k.search("样本规则", kind="item")["items"]) == 7
    assert scans_search[0] == 1

    with _count_doc_scans(k.db) as scans_scan:
        k.scan()
    assert scans_scan[0] <= 2

    # 3) 兼容旧格式 kw_impacts（已 dismissed 不重建），以及正文差异/来源效力标注提示（不直接判废）
    k.db.execute("DELETE FROM kw_impacts WHERE reason='legal_relation_candidate'")
    lid = fingerprint([vc, items[0], rel])
    k.db.execute(
        "INSERT INTO kw_impacts(id,source_id,version_id,reason,state,data_json,created_at) VALUES(?,?,?,'legal_relation_candidate','dismissed',?,?)",
        (
            lid,
            c.record_id,
            items[0],
            encoded({"candidate_version": vc, "relation": rel, "requires_human_resolution": True}),
            now(),
        ),
    )
    k.db.commit()
    k.scan()
    rows = [
        i
        for i in k.listing("impacts")
        if i["reason"] == "legal_relation_candidate" and i["version_id"] == items[0]
    ]
    assert (
        len(rows) == 1
        and rows[0]["id"] == lid
        and rows[0]["state"] == "dismissed"
        and k.dependency(items[0]) == "checked"
    )

    da = _doc(
        k,
        base,
        "https://www.mof.gov.cn/df-a",
        "第一条 限额500万元。",
        number="财政部 税务总局公告2025年第38001号",
    )
    _doc(
        k,
        base,
        "https://fgk.chinatax.gov.cn/df-b",
        "第一条 限额800万元。",
        number="财政部 税务总局公告2025年第38001号",
        source_id="chinatax",
        status_claim="已废止",
    )
    wd = relation_warnings(k.repo, _anchor(k, da))
    assert any("正文存在差异" in w and "不直接判废" in w for w in wd) and any(
        "已废止" in w and "不直接判废" in w for w in wd
    )

    # 4) v5 / v4 旧库只读兼容，数据库字节 SHA-256 严格不变
    k.db.execute("UPDATE kw_impacts SET state='pending' WHERE id=?", (lid,))
    k.db.execute("DROP TABLE policy_records")
    k.db.execute("PRAGMA user_version=5")
    k.db.commit()
    dbf = k.root / "database.sqlite3"
    b5 = dbf.read_bytes()
    with closing(Repository(k.root, readonly=True)) as ro5:
        assert (
            relation_warnings(ro5, anchors[0])
            and Knowledge(ro5).dependency(items[0]) == "needs_review"
        )
    assert dbf.read_bytes() == b5

    for t in (
        "kw_fts",
        "kw_search",
        "kw_meta",
        "kw_observations",
        "kw_impacts",
        "kw_submissions",
        "kw_attempts",
        "kw_jobs",
        "kw_dependencies",
        "kw_segments",
        "kw_publications",
        "kw_reviews",
        "kw_versions",
        "kw_objects",
        "kw_domain_topics",
        "kw_topics",
        "kw_domains",
    ):
        k.db.execute(f"DROP TABLE IF EXISTS {t}")
    k.db.execute("PRAGMA user_version=4")
    k.db.commit()
    b4 = dbf.read_bytes()
    with closing(Repository(k.root, readonly=True)) as ro4:
        assert relation_warnings(ro4, anchors[1]) == []
        assert any("正文存在差异" in w for w in relation_warnings(ro4, _anchor(k, da)))
    assert dbf.read_bytes() == b4
