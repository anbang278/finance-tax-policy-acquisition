from __future__ import annotations

import json
import re
import unicodedata
from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, Field

from ftr.knowledge.indexing import check_anchor, fingerprint, read_evidence, segments
from ftr.knowledge.models import Anchor, SupportCheck, TemporalBasis
from ftr.knowledge.relations import build_relation_context, relation_warnings
from ftr.knowledge.service import Knowledge
from ftr.models import DocumentRecord
from ftr.repository import Repository
from ftr.research_checks import (
    VERIFICATION_BOUNDARIES,
    ResolvedCitation,
    classify_context_gaps,
    evaluate_claim,
)


class Citation(BaseModel):
    record_id: str
    evidence_id: str
    quote: str = Field(min_length=1)
    anchor: Anchor | None = None
    role: (
        Literal["primary", "temporal", "authority", "context", "supplement", "counterexample"]
        | None
    ) = None


class ResearchContext(BaseModel):
    tax_period: str | None = None
    filing_date: date | None = None
    region: str | None = None
    subject_facts: dict[str, str] = Field(default_factory=dict)
    required_authorities: list[str] = Field(default_factory=list)
    missing_inputs: list[str] = Field(default_factory=list)
    missing_enterprise_facts: list[str] = Field(default_factory=list)
    missing_policy_materials: list[str] = Field(default_factory=list)


class Claim(BaseModel):
    text: str = Field(min_length=1)
    citations: list[Citation] = Field(min_length=1)
    kind: str
    conditions: list[str] = Field(default_factory=list)
    exceptions: list[str] = Field(default_factory=list)
    temporal_basis: list[TemporalBasis] = Field(default_factory=list)
    checks: list[SupportCheck] = Field(default_factory=list)


class ResearchDraft(BaseModel):
    question: str
    as_of: str
    claims: list[Claim]
    limitations: list[str] = Field(default_factory=list)
    context: ResearchContext = Field(default_factory=ResearchContext)
    precheck_input_digest: str | None = None
    review_mode: Literal["as_of", "retrospective"] = "as_of"

    def support_digest(self) -> str:
        value = self.model_dump(mode="json", exclude={"precheck_input_digest"})
        # 保留旧稿默认摘要兼容：新增可选字段保持默认值时不改变指纹，显式非默认值纳入摘要。
        if value.get("review_mode") == "as_of":
            value.pop("review_mode", None)
        context = value.get("context")
        if isinstance(context, dict):
            for key in ("missing_enterprise_facts", "missing_policy_materials"):
                if not context.get(key):
                    context.pop(key, None)
        for claim in value["claims"]:
            claim.pop("checks")
            for citation in claim.get("citations", []):
                if citation.get("role") is None:
                    citation.pop("role", None)
        return fingerprint(value)


def _source_available(repo: Repository, record: DocumentRecord) -> None:
    if record.quality_state != "validated":
        raise ValueError("引用资料未经验证")
    if any(
        a.download_state != "saved" or a.extraction_state != "text" or not a.evidence_id
        for a in record.attachments
    ):
        raise ValueError("引用资料依赖受限")
    if Knowledge(repo).available():
        if Knowledge(repo).source_state(record.record_id) != "checked":
            raise ValueError("引用资料已有未处理变化或依赖受限")
        return
    # Legacy stores remain readable; all saved evidence still has to be intact.
    if record.limitations:
        raise ValueError("引用资料依赖受限")
    latest = repo.db.execute(
        "SELECT id FROM documents WHERE source_id=? AND canonical_url=? "
        "ORDER BY source_version DESC,extraction_version DESC LIMIT 1",
        (record.source_id, record.canonical_url),
    ).fetchone()
    if latest[0] != record.record_id:
        raise ValueError("引用资料已有未处理变化")
    for evidence_id in [
        record.evidence_id,
        *[a.evidence_id for a in record.attachments if a.evidence_id],
    ]:
        read_evidence(repo, evidence_id)


def verified_anchor(repo: Repository, citation: Citation) -> tuple[DocumentRecord, Anchor]:
    record = repo.get_document(citation.record_id)
    _source_available(repo, record)
    if citation.anchor is not None:
        anchor = citation.anchor
        if (anchor.record_id, anchor.evidence_id, anchor.quote) != (
            citation.record_id,
            citation.evidence_id,
            citation.quote,
        ):
            raise ValueError("引用身份与定位锚点不匹配")
        check_anchor(repo, anchor.model_dump())
        return record, anchor
    if record.evidence_id != citation.evidence_id or citation.quote not in record.body_text:
        raise ValueError("附件引用须提供实际附件证据和精确锚点；摘录无法在指定正文定位")
    if record.body_text.count(citation.quote) != 1:
        raise ValueError("正文摘录重复，需要精确锚点消歧")
    read_evidence(repo, record.evidence_id)
    for segment in segments(repo, record):
        if segment["source_part"] == "body" and citation.quote in segment["text"]:
            start = segment["text"].index(citation.quote)
            anchor = Anchor(
                **{
                    key: segment[key]
                    for key in (
                        "segment_id",
                        "record_id",
                        "evidence_id",
                        "source_part",
                        "text_version_digest",
                        "page_number",
                    )
                },
                quote=citation.quote,
                start_offset=start,
                end_offset=start + len(citation.quote),
            )
            return record, anchor
    raise ValueError("摘录跨越证据片段，请缩小摘录或提供分段锚点")


def _segment_text(
    repo: Repository,
    record: DocumentRecord,
    anchor: Anchor,
    cache: dict[str, str],
) -> str:
    cached = cache.get(anchor.segment_id)
    if cached is not None:
        return cached
    has_table = repo.db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='kw_segments'"
    ).fetchone()
    if has_table:
        row = repo.db.execute(
            "SELECT data_json FROM kw_segments WHERE id=?", (anchor.segment_id,)
        ).fetchone()
        if row:
            text = str(json.loads(row[0])["text"])
            cache[anchor.segment_id] = text
            return text
    for segment in segments(repo, record):
        cache[segment["segment_id"]] = str(segment["text"])
    return cache.get(anchor.segment_id, anchor.quote)


def _resolve_citation(
    repo: Repository,
    citation: Citation,
    *,
    scope: Literal["primary", "temporal_basis", "precheck"],
    declared_role: str | None,
    segment_cache: dict[str, str],
) -> ResolvedCitation:
    record, anchor = verified_anchor(repo, citation)
    return ResolvedCitation(
        record=record,
        anchor=anchor,
        segment_text=_segment_text(repo, record, anchor, segment_cache),
        scope=scope,
        declared_role=declared_role,
    )


def _authority_name(value: str) -> str:
    value = unicodedata.normalize("NFKC", value)
    return re.sub(r"[\s《》〔〕\[\]（）()]", "", value).removeprefix("中华人民共和国")


def _merge_post_cutoff(
    target: dict[str, dict[str, Any]],
    entries: list[dict[str, Any]],
) -> None:
    for entry in entries:
        rid = entry["record_id"]
        if rid not in target:
            target[rid] = {
                **entry,
                "claims": list(entry["claims"]),
                "scopes": list(entry["scopes"]),
            }
            continue
        for cnum in entry["claims"]:
            if cnum not in target[rid]["claims"]:
                target[rid]["claims"].append(cnum)
        for scope in entry["scopes"]:
            if scope not in target[rid]["scopes"]:
                target[rid]["scopes"].append(scope)


def _dedupe(items: list[str]) -> list[str]:
    return list(dict.fromkeys(items))


def assess_and_render(repo: Repository, draft: ResearchDraft) -> dict[str, Any]:
    if (
        any(claim.checks for claim in draft.claims)
        and draft.precheck_input_digest != draft.support_digest()
    ):
        raise ValueError("预审结果与当前研究输入摘要不一致")

    policy_gaps, enterprise_fact_gaps, other_limitations = classify_context_gaps(draft)
    conflicts: list[str] = []

    cutoff: date | None
    try:
        cutoff = date.fromisoformat(draft.as_of)
    except ValueError:
        cutoff = None
        policy_gaps.append("资料截止日需核实为具体日期，当前保留旧稿原值")
        if draft.review_mode == "retrospective":
            policy_gaps.append(
                "事后回顾模式须提供具体 ISO 截止日期（YYYY-MM-DD）以区分后来公开材料"
            )

    if not draft.claims:
        policy_gaps.append("尚无可核对研究陈述，检查覆盖数为 0，请补充研究结果或来源材料")

    required_authority_keys = {_authority_name(name) for name in draft.context.required_authorities}
    authority_names: set[str] = set()
    segment_cache: dict[str, str] = {}
    relation_cache: dict[str, list[str]] = {}
    relations = build_relation_context(repo)
    post_cutoff_all: dict[str, dict[str, Any]] = {}
    rendered_claims: list[str] = []
    assessments: list[dict[str, Any]] = []
    total_checks = 0
    claims_with_checks = 0
    claims_fully_covered = 0

    for number, claim in enumerate(draft.claims, 1):
        labels: list[str] = []
        anchors: list[dict[str, Any]] = []
        primary_resolved: list[ResolvedCitation] = []
        non_primary_resolved: list[ResolvedCitation] = []

        for citation in claim.citations:
            resolved = _resolve_citation(
                repo,
                citation,
                scope="primary",
                declared_role=citation.role,
                segment_cache=segment_cache,
            )
            record, anchor = resolved.record, resolved.anchor
            anchors.append(anchor.model_dump(mode="json"))
            if citation.role in (None, "primary"):
                primary_resolved.append(resolved)
            else:
                non_primary_resolved.append(resolved)
            if citation.role in (None, "primary", "authority"):
                authority_names.update(
                    _authority_name(value)
                    for value in (record.title, record.document_number or "")
                    if value
                )
            role_note = f"，引用角色 {citation.role}" if citation.role else ""
            labels.append(
                f"[{record.title}]({record.source_url})（资料版本 {record.record_id}，"
                f"证据 {citation.evidence_id}，定位 {anchor.segment_id}，"
                f"字符区间 [{anchor.start_offset}, {anchor.end_offset})，"
                f"页 {anchor.page_number or '不适用'}{role_note}）\n\n  > "
                + anchor.quote.replace("\n", "\n  > ")
            )

        temporal_entries: list[tuple[TemporalBasis, list[ResolvedCitation]]] = []
        for basis in claim.temporal_basis:
            basis_resolved = [
                _resolve_citation(
                    repo,
                    Citation(
                        record_id=anchor.record_id,
                        evidence_id=anchor.evidence_id,
                        quote=anchor.quote,
                        anchor=anchor,
                    ),
                    scope="temporal_basis",
                    declared_role=basis.kind,
                    segment_cache=segment_cache,
                )
                for anchor in basis.citations
            ]
            temporal_entries.append((basis, basis_resolved))

        check_entries: list[tuple[SupportCheck, list[ResolvedCitation]]] = []
        for check in claim.checks:
            if check.statement != claim.text:
                raise ValueError("预审陈述与研究结论不一致")
            if check.status != "insufficient" and not check.citations:
                raise ValueError("支持或冲突检查须提供引用")
            check_resolved = [
                _resolve_citation(
                    repo,
                    Citation(
                        record_id=anchor.record_id,
                        evidence_id=anchor.evidence_id,
                        quote=anchor.quote,
                        anchor=anchor,
                    ),
                    scope="precheck",
                    declared_role=check.dimension,
                    segment_cache=segment_cache,
                )
                for anchor in check.citations
            ]
            check_entries.append((check, check_resolved))

        evaluation = evaluate_claim(
            claim=claim,
            claim_number=number,
            draft=draft,
            cutoff=cutoff,
            primary_resolved=primary_resolved,
            non_primary_resolved=non_primary_resolved,
            temporal_entries=temporal_entries,
            check_entries=check_entries,
            required_authority_keys=required_authority_keys,
            authority_name_fn=_authority_name,
        )

        # Resolve each distinct anchor once, even when it supplies all four checks.
        evidence = primary_resolved + non_primary_resolved
        for _, entries in (*temporal_entries, *check_entries):
            evidence.extend(entries)
        for citation_ref in evidence:
            key = fingerprint(citation_ref.anchor.model_dump(mode="json"))
            if key not in relation_cache:
                relation_cache[key] = relation_warnings(
                    repo, citation_ref.anchor, context=relations
                )
            for warning in relation_cache[key]:
                if warning in evaluation["reasons"]:
                    continue
                evaluation["status"] = "待核实"
                evaluation["claim_state"] = "needs_review"
                evaluation["reasons"].append(warning)
                evaluation["issues"].append(
                    {"code": "unresolved_relation", "category": "policy_gap", "message": warning}
                )

        _merge_post_cutoff(post_cutoff_all, evaluation["post_cutoff_materials"])
        for issue in evaluation["issues"]:
            prefixed = f"陈述{number}：{issue['message']}"
            if issue["category"] == "conflict":
                conflicts.append(prefixed)
                policy_gaps.append(prefixed)
            elif issue["category"] == "enterprise_fact_gap":
                enterprise_fact_gaps.append(prefixed)
            else:
                policy_gaps.append(prefixed)

        cov = evaluation["check_coverage"]
        total_checks += cov["total_checks"]
        if cov["total_checks"] > 0:
            claims_with_checks += 1
        if cov["covered_count"] == cov["required_count"]:
            claims_fully_covered += 1

        checks_dump = [check.model_dump(mode="json") for check in claim.checks]
        assessments.append(
            {
                "claim": number,
                "status": evaluation["status"],
                "claim_state": evaluation["claim_state"],
                "claim_role": evaluation["claim_role"],
                "reasons": evaluation["reasons"],
                "conflicts": evaluation["conflicts"],
                "issues": evaluation["issues"],
                "check_coverage": cov,
                "post_cutoff_materials": evaluation["post_cutoff_materials"],
                "checks": checks_dump,
                "anchors": anchors,
            }
        )

        role_label = (
            "企业适用判断" if evaluation["claim_role"] == "enterprise_assessment" else "政策说明"
        )
        rendered_claims.extend(
            [
                f"### 陈述 {number}",
                "",
                claim.text,
                "",
                f"性质 {claim.kind}（{role_label}） · 预审覆盖 {cov['covered_count']}/{cov['required_count']} · 检查结果 {evaluation['status']}",
                "",
            ]
        )
        for reason in evaluation["reasons"]:
            rendered_claims.append(f"- 待核实原因 · {reason}")
        for title, values in (("条件", claim.conditions), ("例外", claim.exceptions)):
            rendered_claims.append(f"{title} · " + ("、".join(values) or "待核实或未列明"))
        rendered_claims.extend(
            f"- 时间依据 {basis.kind} · {basis.value}" for basis in claim.temporal_basis
        )
        rendered_claims.extend(
            f"- {check.dimension} · {check.status} · {check.reason}" for check in claim.checks
        )
        rendered_claims.extend(["", *[f"- {label}" for label in labels], ""])

    missing = [
        name
        for name in draft.context.required_authorities
        if _authority_name(name) not in authority_names
    ]
    policy_gaps.extend(f"指定法源未匹配 · {name}，请补充原文依据" for name in missing)

    conflicts = _dedupe(conflicts)
    policy_gaps = _dedupe(policy_gaps)
    enterprise_fact_gaps = _dedupe(enterprise_fact_gaps)
    other_limitations = _dedupe(other_limitations)
    all_reasons = _dedupe([*policy_gaps, *enterprise_fact_gaps, *other_limitations])

    claims_needing_review = sum(1 for a in assessments if a["claim_state"] == "needs_review")
    state: Literal["needs_review", "ai_checked"] = (
        "needs_review" if all_reasons or claims_needing_review > 0 else "ai_checked"
    )
    state_label = "待核实" if state == "needs_review" else "AI检查完成，供使用者复核"
    mode_label = (
        "事后回顾（retrospective）" if draft.review_mode == "retrospective" else "当时可知（as_of）"
    )
    post_cutoff_list = list(post_cutoff_all.values())

    coverage_summary = {
        "total_claims": len(draft.claims),
        "claims_with_checks": claims_with_checks,
        "claims_fully_covered": claims_fully_covered,
        "total_checks": total_checks,
        "claims_needing_review": claims_needing_review,
    }

    lines = [
        f"# {draft.question}",
        "",
        f"资料截至 {draft.as_of} · 复核模式 {mode_label} · 报告状态 {state_label}",
        "",
        "## 研究背景",
        "",
        f"税款所属期 {draft.context.tax_period or '待核实'}",
        f"申报日期 {draft.context.filing_date or '待核实'}",
        f"地区 {draft.context.region or '待核实'}",
        *[f"- {key} · {value}" for key, value in draft.context.subject_facts.items()],
        "",
        "## 结论与依据",
        "",
        *rendered_claims,
    ]

    if post_cutoff_list or draft.review_mode == "retrospective":
        lines.extend(["## 后来公开材料（事后回顾）", ""])
        if post_cutoff_list:
            for item in post_cutoff_list:
                num_str = f"（{item['document_number']}）" if item["document_number"] else ""
                claims_str = "、".join(f"陈述{c}" for c in item["claims"])
                scopes_str = "、".join(item["scopes"])
                lines.append(
                    f"- {item['title']}{num_str} · 资料版本 {item['record_id']} · "
                    f"{item['date_kind']} {item['material_date']}（晚于截止日 {item['as_of']}） · "
                    f"涉及 {claims_str}（{scopes_str}）"
                )
        else:
            lines.append("已显式启用事后回顾模式，本轮未引用晚于资料截止日公开的材料。")
        lines.append("")

    lines.extend(["## 冲突与证据缺口", ""])
    if conflicts:
        lines.extend(["### 明确冲突", "", *[f"- {item}" for item in conflicts], ""])
    lines.extend(["### 政策说明与依据缺口", ""])
    if policy_gaps:
        lines.extend(f"- {item}" for item in policy_gaps)
    else:
        lines.append("本轮未发现额外政策依据缺口（仍须人工核对原文）。")
    lines.append("")

    lines.extend(["### 企业事实缺失", ""])
    if enterprise_fact_gaps:
        lines.extend(f"- {item}" for item in enterprise_fact_gaps)
    elif not draft.context.subject_facts:
        lines.append(
            "未提供具体企业个体事实（subject_facts 为空）；本报告仅作政策说明，不构成特定企业适用性裁决。"
        )
    else:
        lines.append("本轮未列出额外企业事实缺失。")
    lines.append("")

    if other_limitations:
        lines.extend(["### 其他研究局限", "", *[f"- {item}" for item in other_limitations], ""])

    lines.extend(
        [
            "## 校验范围与局限",
            "",
            (
                f"- 检查覆盖：共 {coverage_summary['total_claims']} 条陈述，"
                f"{coverage_summary['claims_with_checks']} 条含预审检查，"
                f"{coverage_summary['claims_fully_covered']} 条覆盖全部四维，"
                f"预审记录总计 {coverage_summary['total_checks']} 条。"
            ),
            *[f"- {note}" for note in VERIFICATION_BOUNDARIES],
        ]
    )

    return {
        "markdown": "\n".join(lines) + "\n",
        "report_state": state,
        "review_mode": draft.review_mode,
        "claim_checks": assessments,
        "missing_authorities": missing,
        "precheck_input_digest": draft.support_digest(),
        "reasons": all_reasons,
        "conflicts": conflicts,
        "policy_gaps": policy_gaps,
        "enterprise_fact_gaps": enterprise_fact_gaps,
        "other_limitations": other_limitations,
        "post_cutoff_materials": post_cutoff_list,
        "coverage": coverage_summary,
        "verification_boundaries": list(VERIFICATION_BOUNDARIES),
    }


def verify_and_render(repo: Repository, draft: ResearchDraft) -> str:
    return assess_and_render(repo, draft)["markdown"]
