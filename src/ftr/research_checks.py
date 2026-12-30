"""Deterministic research report integrity checks.

检查可定位的时间、材料阶段、引用角色、引文截断与覆盖度冲突。
语义是否充分支持陈述仍需独立复核。
"""

from __future__ import annotations

import calendar
import re
import unicodedata
from dataclasses import dataclass
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any, Literal

from ftr.knowledge.models import Anchor, SupportCheck, TemporalBasis
from ftr.models import DocumentRecord, DocumentType
from ftr.policy import policy_identity

if TYPE_CHECKING:
    from ftr.research import Claim, ResearchContext, ResearchDraft

REQUIRED_DIMS = frozenset({"support", "conditions", "temporal", "authority"})
FORMAL_KINDS = frozenset({"source_rule", "formal_rule", "policy_rule", "原文摘录", "政策规则"})
EXPLANATION_KINDS = frozenset({"official_explanation", "官方解读", "官方问答"})
ENTERPRISE_KINDS = frozenset(
    {"business_suggestion", "enterprise_applicability", "applicability", "企业适用判断", "实务建议"}
)
DRAFT_KINDS = frozenset({"draft_proposal", "draft_notice", "draft_summary", "征求意见稿"})
# 仅明确公开/发布语义的栏目日期可作公开时间；unknown 与 column_date 不可用作公开时间。
PUB_LISTING_KINDS = frozenset({"column_publication_date", "promulgation_date", "published_date"})
NON_FORMAL_TYPES = frozenset(
    {DocumentType.OFFICIAL_INTERPRETATION, DocumentType.OFFICIAL_QA, DocumentType.OTHER}
)

VERIFICATION_BOUNDARIES: list[str] = [
    "确定性校验仅核对引用锚点、客观公开/成文时点（默认按当时可知）、材料阶段、引用角色绑定、明显截断、明确期间/废止/预审冲突与覆盖度。",
    "不做 ngram 相关度打分或通用中文词表语义推理；复杂条款解释、隐含例外、跨文件效力层级、政策口径及综合推算须人工判断。",
    "政策规则说明与特定企业适用性判断分开评估；未提供并核实企业个体事实前，不构成具体企业是否适用优惠的裁决。",
]

_DOC_NUM_RE = re.compile(
    r"(?:(?:财政部|国家税务总局|税务总局|科技部|商务部|工业和信息化部|国家发展改革委|国务院)[\s、]*)*"
    r"(?:公告|通知|令|函|财税|财会|国税发|国税函|税总发|税总函|税总公告)?"
    r"(?:[〔\[（(](?:19|20)\d{2}[〕\]）)]\d+号|(?:19|20)\d{2}年第?\d+号)"
)
_DATE_RE = re.compile(r"((?:19|20)\d{2})(?:年(\d{1,2})月(\d{1,2})日|-(\d{1,2})-(\d{1,2}))")
_YM_RE = re.compile(r"^((?:19|20)\d{2})(?:-|年)(\d{1,2})月?$")
_Q_RE = re.compile(r"^((?:19|20)\d{2})(?:Q([1-4])|年第?([1-4一二三四])季度)$")
_Y_RE = re.compile(r"^((?:19|20)\d{2})(?:年度|年)?$")
_Y_SPAN_RE = re.compile(r"^((?:19|20)\d{2})年?\s*-\s*((?:19|20)\d{2})年?$")
_SEP_RE = re.compile(r"\s*(?:至|到|\.\.|~|/)\s*")
_DP = r"(?:(?:19|20)\d{2}年\d{1,2}月\d{1,2}日|(?:19|20)\d{2}-\d{1,2}-\d{1,2})"

_TIME_CUE_RE = re.compile(
    r"(?:(?:19|20)\d{2}\s*(?:年|-)|自.{0,12}起|至.{0,12}止|截至|施行|生效|执行至|延续|"
    r"废止|失效|停止执行|有效期|长期执行|未规定终止|年度|季度|税款所属期|汇算清缴|申报期|"
    r"过渡期|暂行|发布之日起|公布之日起|印发之日起)"
)
_PUB_EFF_RE = re.compile(r"(?:发布|公布|印发)之日起(?:施行|执行|生效|实施)")
_CROSS_TIME_RE = re.compile(r"延续|继续执行|继续实施|现行|原.{0,12}(?:政策|规定|公告|办法)")
_QTY_RE = re.compile(
    r"(?:\d+(?:\.\d+)?\s*(?:%|％|万元|亿元|千元|元|万|亿|人|个月|倍)|百分之[一二三四五六七八九十百零点\d]+)"
)
_PERIOD_NEED_RE = re.compile(
    r"税负|税率|加计|税额|限额|扣除|免征额|起征点|减按|减免|退税|抵免|补贴|应纳税所得额|从业人数|资产总额"
)
_REPEAL_RE = re.compile(r"废止|失效|停止执行|不再执行|予以废止|不再施行")
_REPEAL_OLD_RE = re.compile(r"(?:废止|取消)(?:原|旧|上述)|(?:原|旧|上述).{0,10}(?:废止|失效)")
_CLAIM_OLD_RE = re.compile(r"原(?:规则|政策|办法|公告|规定|优惠|文件|条例)")
_CONTINUE_RE = re.compile(
    r"继续施行|继续有效|永远继续|永远有效|仍有效|照常执行|继续适用|一直适用|长期有效"
)
_NEW_RULE_RE = re.compile(r"减按|免征|税率|加计扣除|可以|允许|准予|自.{1,18}起施行")
_PROC_QUOTE_RE = re.compile(
    r"^(?:第[一二三四五六七八九十百\d]+条\s*)?"
    r"(?:本(?:公告|通知|办法|规定|条例|决定|意见)?(?:自.{1,24}起(?:施行|执行|生效|实施)|(?:施行|执行)至.{1,24}止?)|"
    r"特此(?:公告|通知))[。！!;；\s]*$"
)
_PROC_CLAIM_RE = re.compile(r"施行日期|生效日期|自.{1,16}起施行|废止|不再施行")
_DANGLING_RE = re.compile(
    r"^(?:按照|根据|依照|依据|关于|对于|为了|以及|或者|并且|但是|其中|包括|应当|可以|不得|必须|适用|符合|"
    r"自|至|但|即|为|的|地|得|了|与|和|及|对|向|由|从|经)$"
)
_OPEN_P = frozenset("、：:（(《“「【[—-,，")
_END_P = frozenset("。！？!?;；”」』）)】]")
_SAFE_L = frozenset("。！？!?;；:：,，、\n\r\t （(《“「【[")
_SAFE_R = frozenset("。！？!?;；\n\r")
_PRE_NEG_RE = re.compile(
    r"(?:不得|不能|不应|不可|不适用|不予|不属于|不享受|禁止|除外|不再|取消|废止|未|非|无|不)$"
)
_CLAUSE_RE = re.compile(r"^(?:第[一二三四五六七八九十百\d]+条|（[一二三四五六七八九十\d]+）)")


@dataclass(frozen=True)
class CheckIssue:
    code: str
    category: Literal["conflict", "policy_gap", "enterprise_fact_gap"]
    message: str

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "category": self.category, "message": self.message}


@dataclass(frozen=True)
class ResolvedCitation:
    record: DocumentRecord
    anchor: Anchor
    segment_text: str
    scope: Literal["primary", "temporal_basis", "precheck"]
    declared_role: str | None = None


class _Log:
    def __init__(self) -> None:
        self.items: list[CheckIssue] = []

    def gap(self, code: str, msg: str) -> None:
        self.items.append(CheckIssue(code, "policy_gap", msg))

    def conflict(self, code: str, msg: str) -> None:
        self.items.append(CheckIssue(code, "conflict", msg))

    def fact(self, code: str, msg: str) -> None:
        self.items.append(CheckIssue(code, "enterprise_fact_gap", msg))


def _norm(text: str) -> str:
    return unicodedata.normalize("NFKC", text)


def _match_date(m: re.Match[str]) -> date | None:
    y, mo, d = int(m.group(1)), int(m.group(2) or m.group(4)), int(m.group(3) or m.group(5))
    try:
        return date(y, mo, d)
    except ValueError:
        return None


def _find_date(text: str) -> date | None:
    m = _DATE_RE.search(text)
    return _match_date(m) if m else None


def _parse_one(text: str) -> tuple[date, date] | None:
    if m := _DATE_RE.fullmatch(text):
        d = _match_date(m)
        return (d, d) if d else None
    if m := _YM_RE.fullmatch(text):
        y, mo = int(m.group(1)), int(m.group(2))
        if 1 <= mo <= 12:
            return date(y, mo, 1), date(y, mo, calendar.monthrange(y, mo)[1])
    if m := _Q_RE.fullmatch(text):
        y = int(m.group(1))
        q = {"1": 1, "2": 2, "3": 3, "4": 4, "一": 1, "二": 2, "三": 3, "四": 4}[
            m.group(2) or m.group(3)
        ]
        return date(y, (q - 1) * 3 + 1, 1), date(y, q * 3, calendar.monthrange(y, q * 3)[1])
    if m := _Y_RE.fullmatch(text):
        y = int(m.group(1))
        return date(y, 1, 1), date(y, 12, 31)
    return None


def parse_date_range(raw: str | None) -> tuple[date, date] | None:
    if not raw or not (text := _norm(raw).strip()):
        return None
    if single := _parse_one(text):
        return single
    if m := _Y_SPAN_RE.fullmatch(text):
        return date(int(m.group(1)), 1, 1), date(int(m.group(2)), 12, 31)
    parts = _SEP_RE.split(text)
    if len(parts) == 2 and (a := _parse_one(parts[0])) and (b := _parse_one(parts[1])):
        return a[0], b[1]
    return None


def post_cutoff_info(record: DocumentRecord, cutoff: date) -> tuple[str, date] | None:
    """仅依据明确语义的发布或成文日期判断；column_date 与 unknown 不可用作公开时间。"""
    if record.published_date and record.published_date > cutoff:
        return ("发布日期", record.published_date)
    if (
        record.published_date is None
        and record.listing_date
        and record.listing_date_kind in PUB_LISTING_KINDS
        and record.listing_date > cutoff
    ):
        return ("栏目发布日期", record.listing_date)
    if record.issued_date and record.issued_date > cutoff:
        return ("成文日期", record.issued_date)
    if (
        record.issued_date is None
        and record.listing_date
        and record.listing_date_kind == "issued_date"
        and record.listing_date > cutoff
    ):
        return ("成文日期", record.listing_date)
    return None


def is_draft_record(record: DocumentRecord) -> bool:
    # 仅 content_stage='draft' 或 unknown 阶段标题带“征求意见稿”判草案；普通 unknown 不判草案。
    return record.content_stage == "draft" or (
        record.content_stage == "unknown" and "征求意见稿" in record.title
    )


def _policy_key(record: DocumentRecord) -> str:
    return str(
        policy_identity(record.document_number, record.title, record.record_id)["policy_key"]
    )


def _matches(record: DocumentRecord, pool: list[DocumentRecord]) -> bool:
    return record.record_id in {r.record_id for r in pool} or _policy_key(record) in {
        _policy_key(r) for r in pool
    }


def _mentions_any(quote: str, pool: list[DocumentRecord]) -> bool:
    compact = re.sub(r"\s+", "", _norm(quote))
    return any(
        (r.document_number and re.sub(r"\s+", "", _norm(r.document_number)) in compact)
        or (len(r.title) >= 6 and r.title in quote)
        for r in pool
    )


def _att_role(record: DocumentRecord, anchor: Anchor) -> str | None:
    if anchor.source_part != "attachment":
        return None
    return next(
        (a.content_role for a in record.attachments if a.evidence_id == anchor.evidence_id), None
    )


def _strip_doc_nums(text: str) -> str:
    return _DOC_NUM_RE.sub("", _norm(text))


def _quantities(text: str) -> list[str]:
    cleaned = re.sub(r"(?:19|20)\d{2}年度?", "", _DATE_RE.sub("", _strip_doc_nums(text)))
    return list(dict.fromkeys(_norm(m.group(0)).strip() for m in _QTY_RE.finditer(cleaned)))


def _norm_qty(token: str) -> str:
    t = re.sub(r"\s+", "", _norm(token)).replace("％", "%")
    return t[:-1] if t.endswith(("万元", "亿元")) else t


def _check_truncation(log: _Log, rc: ResolvedCitation) -> bool:
    before = len(log.items)
    s = rc.anchor.quote.strip()
    seg, start, end = rc.segment_text, rc.anchor.start_offset, rc.anchor.end_offset
    lbl = {
        "primary": "主证",
        "temporal_basis": "时间依据",
        "precheck": f"预审({rc.declared_role})",
    }[rc.scope]

    if not s:
        log.gap("TRUNCATED_CITATION", f"{lbl}引文为空白，存在截断")
        return True
    if s.startswith(("...", "……", "…")) or s.endswith(("...", "……", "…")):
        log.gap("TRUNCATED_CITATION", f"{lbl}引文含省略号，存在截断")
    if any(s.count(a) != s.count(b) for a, b in ("（）", "()", "《》", "“”", "【】")):
        log.gap("TRUNCATED_CITATION", f"{lbl}引文括号或书名号未闭合，存在截断")
    if s != seg.strip() and len(s) < 4:
        log.gap("TRUNCATED_CITATION", f"{lbl}引文过短（“{s}”），存在明显截断")
    elif _DANGLING_RE.fullmatch(s) or s[-1] in _OPEN_P:
        log.gap("TRUNCATED_CITATION", f"{lbl}引文以悬挂词或开标点结尾（“{s[:16]}”），存在截断")
    elif end < len(seg) and seg[end] not in _SAFE_R and s[-1] not in _END_P:
        log.gap("TRUNCATED_CITATION", f"{lbl}引文句中截断收尾（“{s[:16]}”），避免过度肯定")

    if 0 < start <= len(seg) and seg[start - 1] not in _SAFE_L and not _CLAUSE_RE.match(s):
        head = max(seg.rfind(c, 0, start) for c in ("。", "！", "？", "；", "\n", "：", ":"))
        prefix = seg[head + 1 : start].strip()
        if _PRE_NEG_RE.search(prefix[-6:]):
            log.conflict(
                "TRUNCATED_NEGATION_DROPPED",
                f"{lbl}引文句中截断并遗漏紧邻否定词（“{prefix[-6:]}”）",
            )
        else:
            log.gap("TRUNCATED_CITATION", f"{lbl}引文从句中起始截断，需核对上下文")
    return len(log.items) > before


def _collect_bounds(quote: str, claim_text: str, starts: list[date], ends: list[date]) -> None:
    cleaned = _strip_doc_nums(quote)
    q_from: date | None = None
    if m := re.search(rf"自?({_DP})\s*(?:至|到)\s*({_DP})", cleaned):
        s, e = _find_date(m.group(1)), _find_date(m.group(2))
        if s and e:
            q_from = s
            starts.append(s)
            ends.append(e)
    if (
        q_from is None
        and (m := re.search(rf"自({_DP})起(?:施行|执行|实施|生效)", cleaned))
        and (d := _find_date(m.group(1)))
    ):
        starts.append(d)
    if (m := re.search(rf"(?:执行至|施行至|有效期至|延续至|截至)({_DP})止?", cleaned)) and (
        d := _find_date(m.group(1))
    ):
        ends.append(d)
    if (
        (m := re.search(rf"自({_DP})起(?:废止|停止执行|失效)", cleaned))
        and not _REPEAL_RE.search(claim_text)
        and (d := _find_date(m.group(1)))
    ):
        ends.append(d - timedelta(days=1))


def _check_span(
    log: _Log,
    label: str,
    span: tuple[date, date],
    eff_from: date | None,
    eff_to: date | None,
    partial_ok: bool,
) -> None:
    s, e = span
    if eff_from and e < eff_from:
        log.conflict("TEMPORAL_CONFLICT", f"期间冲突：{label}早于生效日（{eff_from}）")
    elif not partial_ok and eff_from and s < eff_from <= e:
        log.conflict(
            "TEMPORAL_PARTIAL_OVERLAP", f"期间冲突：{label}跨越生效日（{eff_from}）且无过渡说明"
        )
    if eff_to and s > eff_to:
        log.conflict("TEMPORAL_CONFLICT", f"期间冲突：{label}晚于终止日（{eff_to}）")
    elif not partial_ok and eff_to and s <= eff_to < e:
        log.conflict(
            "TEMPORAL_PARTIAL_OVERLAP", f"期间冲突：{label}跨越终止日（{eff_to}）且无过渡说明"
        )


def _check_primary_and_status(
    log: _Log,
    claim: Claim,
    primary: list[ResolvedCitation],
    aux: list[ResolvedCitation],
    quotes: str,
) -> None:
    if not primary:
        log.gap("NO_PRIMARY_CITATION", "缺少主证（primary）引用，不能用辅助引文冒充主证")
        return

    if claim.kind not in DRAFT_KINDS:
        if all(is_draft_record(rc.record) for rc in primary):
            log.gap("DRAFT_ONLY_SUPPORT", "仅由草案或征求意见稿支撑正式规则")
        elif any(is_draft_record(rc.record) for rc in primary):
            log.gap("DRAFT_MIXED_IN_PRIMARY", "主证混入草案；仅作参考请标明 role='context'")

    types = {rc.record.document_type for rc in primary}
    if claim.kind in FORMAL_KINDS:
        if types == {DocumentType.RELEASE_MESSAGE}:
            log.gap("NON_FORMAL_PRIMARY_SOURCE", "正式规则仅引用发布消息，缺正式政策主证")
        elif types <= NON_FORMAL_TYPES:
            log.gap(
                "EXPLANATION_ONLY_FOR_FORMAL_RULE",
                "正式规则仅引用解读/问答，请补原文或改标 official_explanation",
            )
        elif all(_att_role(rc.record, rc.anchor) == "supplement" for rc in primary):
            log.gap("SUPPLEMENT_ATTACHMENT_ONLY", "正式规则仅引用补充附件，缺正文或主附件")
    elif claim.kind in EXPLANATION_KINDS and types == {DocumentType.RELEASE_MESSAGE}:
        log.gap("NON_FORMAL_PRIMARY_SOURCE", "官方解读仅引用发布消息，缺正式解读或原文")

    for rc in [*primary, *aux]:
        _check_truncation(log, rc)
    for rc in aux:
        if rc.declared_role == "temporal":
            if not _TIME_CUE_RE.search(_norm(rc.anchor.quote)):
                log.gap("CITATION_ROLE_MISMATCH", "temporal 角色引用不含时间或期间表述")
            if claim.kind not in DRAFT_KINDS and is_draft_record(rc.record):
                log.gap("CITATION_ROLE_MISMATCH", "temporal 角色引用为草案，不得作为正式时间依据")
        if (
            rc.declared_role == "authority"
            and claim.kind in FORMAL_KINDS
            and (
                is_draft_record(rc.record)
                or rc.record.document_type == DocumentType.RELEASE_MESSAGE
            )
        ):
            log.gap("CITATION_ROLE_MISMATCH", "authority 角色引用为草案或发布消息")

    if all(_PROC_QUOTE_RE.fullmatch(_norm(rc.anchor.quote).strip()) for rc in primary) and not (
        _PROC_CLAIM_RE.search(_norm(claim.text))
    ):
        log.gap("PROCEDURAL_ONLY_CITATION", "主证仅为施行日期或落款等程序性表述")

    if claim.kind in FORMAL_KINDS:
        compact = re.sub(r"\s+", "", _norm(quotes)).replace("％", "%")
        if missing_q := [q for q in _quantities(claim.text) if _norm_qty(q) not in compact]:
            log.gap(
                "MISSING_KEY_QUANTITY_BASIS",
                f"正式规则关键数值（{'、'.join(missing_q)}）未见于引文",
            )

    text = _norm(claim.text)
    meta_rep = sorted(
        {
            r.record.source_status_claim
            for r in primary
            if r.record.source_status_claim and _REPEAL_RE.search(r.record.source_status_claim)
        }
    )
    if meta_rep and not _REPEAL_RE.search(text) and claim.kind not in DRAFT_KINDS:
        log.conflict(
            "SOURCE_STATUS_CONFLICT",
            f"明确冲突：主证状态为“{'、'.join(meta_rep)}”，陈述未体现废止边界",
        )
    if _CONTINUE_RE.search(text) and not _REPEAL_RE.search(text):
        for rc in primary:
            q = _norm(rc.anchor.quote)
            pure_rep = (
                bool(_REPEAL_RE.search(q))
                and not _CONTINUE_RE.search(q)
                and not _NEW_RULE_RE.search(q)
            )
            old_rep = bool(_REPEAL_OLD_RE.search(q)) and bool(_CLAIM_OLD_RE.search(text))
            if pure_rep or old_rep:
                log.conflict(
                    "EXPLICIT_REPEAL_CONFLICT",
                    "明确冲突：主证表明规则已废止，与持续施行主张直接矛盾",
                )
                break


def _check_temporal(
    log: _Log,
    claim: Claim,
    num: int,
    primary: list[ResolvedCitation],
    cit_records: list[DocumentRecord],
    temporal_entries: list[tuple[TemporalBasis, list[ResolvedCitation]]],
    context: ResearchContext,
    extra_temporal_rcs: list[ResolvedCitation] | None = None,
) -> None:
    starts: list[date] = []
    ends: list[date] = []
    tax_ranges: list[tuple[date, date, str]] = []
    filing_ranges: list[tuple[date, date, str]] = []
    has_trans = any(b.kind == "transition" for b, _ in temporal_entries)
    valid_tb = 0

    for basis, rcs in temporal_entries:
        ok = not any(_check_truncation(log, rc) for rc in rcs)
        if claim.kind not in DRAFT_KINDS and rcs and all(is_draft_record(rc.record) for rc in rcs):
            log.gap("TEMPORAL_DRAFT_ONLY", f"时间依据（{basis.value}）仅引用草案")
            ok = False
        combined = "\n".join(rc.anchor.quote for rc in rcs)
        bound = (
            not cit_records
            or any(_matches(rc.record, cit_records) for rc in rcs)
            or _mentions_any(combined, cit_records)
            or bool(_CROSS_TIME_RE.search(combined))
        )
        if not bound:
            log.gap(
                "TEMPORAL_CITATION_UNBOUND",
                f"时间依据（{basis.value}）引用未绑定且无关联的外部资料",
            )
            ok = False
        if not _TIME_CUE_RE.search(_norm(combined)):
            log.gap("TEMPORAL_CITATION_ROLE_MISMATCH", f"时间依据（{basis.value}）摘录不含时间表述")
            ok = False
        if parsed := parse_date_range(basis.value):
            bs, be = parsed
            if bs > be:
                log.conflict("TEMPORAL_CONFLICT", f"期间冲突：时间依据（{basis.value}）起止倒挂")
                ok = False
            else:
                pub_ok = bool(
                    _PUB_EFF_RE.search(combined)
                    and any(
                        r.record.published_date in (bs, be) or r.record.issued_date in (bs, be)
                        for r in rcs
                    )
                )
                exact = {
                    d for m in _DATE_RE.finditer(_strip_doc_nums(combined)) if (d := _match_date(m))
                }
                if not pub_ok and (
                    not any(y in combined for y in (str(bs.year), str(be.year)))
                    or (bs == be and bool(exact) and bs not in exact)
                ):
                    log.gap("TEMPORAL_VALUE_MISMATCH", f"时间依据（{basis.value}）日期与摘录不一致")
                    ok = False
                if basis.kind == "effective_from":
                    starts.append(bs)
                elif basis.kind == "effective_to":
                    ends.append(be)
                elif basis.kind == "tax_period":
                    tax_ranges.append((bs, be, basis.value))
                elif basis.kind == "filing_period":
                    filing_ranges.append((bs, be, basis.value))
        if bound:
            for rc in rcs:
                _collect_bounds(rc.anchor.quote, claim.text, starts, ends)
        valid_tb += int(ok)

    for rc in [*primary, *(extra_temporal_rcs or ())]:
        _collect_bounds(rc.anchor.quote, claim.text, starts, ends)
    eff_from, eff_to = (max(starts) if starts else None), (min(ends) if ends else None)
    if eff_from and eff_to and eff_from > eff_to:
        log.conflict("TEMPORAL_CONFLICT", f"期间冲突：生效日（{eff_from}）晚于终止日（{eff_to}）")

    if ctx_r := parse_date_range(context.tax_period):
        ts, te = ctx_r
        if ts > te:
            log.conflict("TEMPORAL_CONFLICT", f"期间冲突：所属期（{context.tax_period}）起止倒挂")
        else:
            if context.filing_date and context.filing_date < ts:
                log.conflict(
                    "TEMPORAL_CONFLICT", f"期间冲突：申报日（{context.filing_date}）早于所属期"
                )
            _check_span(
                log, f"所属期（{context.tax_period}）", (ts, te), eff_from, eff_to, has_trans
            )
            for bs, be, raw in tax_ranges:
                if te < bs or ts > be:
                    log.conflict(
                        "TEMPORAL_CONFLICT", f"期间冲突：所属期与适用所属期（{raw}）不重叠"
                    )
                elif (ts < bs or te > be) and not has_trans:
                    log.conflict(
                        "TEMPORAL_PARTIAL_OVERLAP", f"期间冲突：所属期超出适用所属期（{raw}）"
                    )

    if context.filing_date:
        for fs, fe, raw in filing_ranges:
            if context.filing_date < fs or context.filing_date > fe:
                log.conflict(
                    "TEMPORAL_CONFLICT",
                    f"期间冲突：申报日（{context.filing_date}）超出申报期（{raw}）",
                )

    cleaned = _strip_doc_nums(claim.text)
    targets = [
        (s, e, m.group(0))
        for m in re.finditer(rf"({_DP})\s*(?:至|到)\s*({_DP})", cleaned)
        if (s := _find_date(m.group(1))) and (e := _find_date(m.group(2)))
    ] or [
        (date(int(m.group(1)), 1, 1), date(int(m.group(1)), 12, 31), m.group(0))
        for m in re.finditer(
            r"((?:19|20)\d{2})(?:年度|年(?:适用|享受|继续|扣除|执行|减免|起))", cleaned
        )
    ]
    for cs, ce, lbl in targets:
        _check_span(log, f"陈述期间（{lbl}）", (cs, ce), eff_from, eff_to, partial_ok=True)

    if (
        (_quantities(claim.text) or _PERIOD_NEED_RE.search(_norm(claim.text)))
        and not context.tax_period
        and valid_tb == 0
    ):
        log.gap("QUANTITY_MISSING_PERIOD", f"陈述{num}含数额或量化规则，缺税款所属期或有效时间依据")


def _check_prechecks(
    log: _Log,
    claim: Claim,
    primary_records: list[DocumentRecord],
    bound_records: list[DocumentRecord],
    entries: list[tuple[SupportCheck, list[ResolvedCitation]]],
    req_auth_keys: set[str],
    auth_fn: Any,
) -> dict[str, Any]:
    dims = {c.dimension for c, _ in entries}
    missing = sorted(REQUIRED_DIMS - dims)
    if not entries:
        log.gap("EMPTY_PRECHECK_COVERAGE", "独立预审检查覆盖数为 0（0/4 维度）")
        return {
            "total_checks": 0,
            "covered_dimensions": [],
            "covered_count": 0,
            "supported_dimensions": [],
            "supported_count": 0,
            "required_count": 4,
            "missing_dimensions": missing,
        }
    if missing:
        log.gap(
            "INCOMPLETE_PRECHECK_COVERAGE",
            f"预审覆盖不完整（{len(dims)}/4），缺：{'、'.join(missing)}",
        )

    is_formal = claim.kind in FORMAL_KINDS
    invalid, ok_dims = set(), set()
    for check, rcs in entries:
        c = _Log()
        if not check.reason.strip():
            c.gap("EMPTY_CHECK_REASON", f"预审 {check.dimension} 理由为空白")
        if check.status == "contradicted":
            c.conflict(
                "PRECHECK_CONTRADICTED", f"预审冲突（{check.dimension}）：{check.reason.strip()}"
            )
        elif check.status == "insufficient":
            c.gap("PRECHECK_INSUFFICIENT", f"预审不足（{check.dimension}）：{check.reason.strip()}")
        for rc in rcs:
            _check_truncation(c, rc)

        if check.status == "supported" and rcs:
            dim = check.dimension
            if dim == "support":
                if primary_records and not any(_matches(rc.record, primary_records) for rc in rcs):
                    c.gap("PRECHECK_IDENTITY_MISMATCH", "support 预审引用未绑定主证身份")
                if all(
                    _PROC_QUOTE_RE.fullmatch(_norm(r.anchor.quote).strip()) for r in rcs
                ) and not (_PROC_CLAIM_RE.search(_norm(claim.text))):
                    c.gap("PRECHECK_ROLE_MISMATCH", "support 预审仅引用程序性施行句")
                if is_formal and all(
                    is_draft_record(r.record)
                    or r.record.document_type == DocumentType.RELEASE_MESSAGE
                    for r in rcs
                ):
                    c.gap("PRECHECK_ROLE_MISMATCH", "support 预审仅引用草案或发布消息")
            elif dim in ("conditions", "temporal"):
                if bound_records and not any(_matches(rc.record, bound_records) for rc in rcs):
                    c.gap("PRECHECK_IDENTITY_MISMATCH", f"{dim} 预审引用未绑定陈述依据或转引资料")
                if claim.kind not in DRAFT_KINDS and all(is_draft_record(r.record) for r in rcs):
                    c.gap("PRECHECK_ROLE_MISMATCH", f"{dim} 预审仅引用草案，不得支撑非草案陈述")
                if dim == "temporal" and not _TIME_CUE_RE.search(
                    _norm("\n".join(r.anchor.quote for r in rcs))
                ):
                    c.gap("PRECHECK_ROLE_MISMATCH", "temporal 预审引文缺少时间表述")
            elif dim == "authority":
                hit_req = bool(
                    req_auth_keys
                    and any(
                        auth_fn(v) in req_auth_keys
                        for r in rcs
                        for v in (r.record.title, r.record.document_number or "")
                    )
                )
                if (
                    bound_records
                    and not hit_req
                    and not any(_matches(r.record, bound_records) for r in rcs)
                ):
                    c.gap(
                        "PRECHECK_IDENTITY_MISMATCH", "authority 预审引用未绑定陈述依据或指定法源"
                    )
                if is_formal and all(
                    is_draft_record(r.record)
                    or r.record.document_type in (NON_FORMAL_TYPES | {DocumentType.RELEASE_MESSAGE})
                    for r in rcs
                ):
                    c.gap("PRECHECK_ROLE_MISMATCH", "authority 预审仅引用非正式法源")

        if c.items:
            invalid.add(check.dimension)
            log.items.extend(c.items)
        elif check.status == "supported":
            ok_dims.add(check.dimension)

    eff = sorted(ok_dims - invalid)
    return {
        "total_checks": len(entries),
        "covered_dimensions": sorted(dims),
        "covered_count": len(dims),
        "supported_dimensions": eff,
        "supported_count": len(eff),
        "required_count": 4,
        "missing_dimensions": missing,
    }


def evaluate_claim(
    *,
    claim: Claim,
    claim_number: int,
    draft: ResearchDraft,
    cutoff: date | None,
    primary_resolved: list[ResolvedCitation],
    non_primary_resolved: list[ResolvedCitation],
    temporal_entries: list[tuple[TemporalBasis, list[ResolvedCitation]]],
    check_entries: list[tuple[SupportCheck, list[ResolvedCitation]]],
    required_authority_keys: set[str],
    authority_name_fn: Any,
) -> dict[str, Any]:
    log = _Log()
    temporal_rc = [rc for _, rcs in temporal_entries for rc in rcs]
    all_rc = [
        *primary_resolved,
        *non_primary_resolved,
        *temporal_rc,
        *(rc for _, rcs in check_entries for rc in rcs),
    ]

    post_map: dict[str, dict[str, Any]] = {}
    if cutoff is not None:
        for rc in all_rc:
            if info := post_cutoff_info(rc.record, cutoff):
                dk, dt = info
                entry = post_map.setdefault(
                    rc.record.record_id,
                    {
                        "record_id": rc.record.record_id,
                        "title": rc.record.title,
                        "document_number": rc.record.document_number,
                        "date_kind": dk,
                        "material_date": dt.isoformat(),
                        "as_of": draft.as_of,
                        "claims": [claim_number],
                        "scopes": [],
                    },
                )
                if rc.scope not in entry["scopes"]:
                    entry["scopes"].append(rc.scope)
        if draft.review_mode == "as_of" and post_map:
            only = bool(primary_resolved) and all(
                r.record.record_id in post_map for r in primary_resolved
            )
            desc = "、".join(
                f"{m['title']}（{m['date_kind']} {m['material_date']}）" for m in post_map.values()
            )
            lead = "仅用后于截止日材料为主证" if only else "引用后于截止日公开或成文材料"
            log.gap(
                "POST_CUTOFF_MATERIAL",
                f"{lead}（截止日 {draft.as_of}）：{desc}；回顾请显式启用 retrospective",
            )

    all_quotes = "\n".join(
        rc.anchor.quote for rc in [*primary_resolved, *non_primary_resolved, *temporal_rc]
    )
    _check_primary_and_status(log, claim, primary_resolved, non_primary_resolved, all_quotes)
    primary_ids = {r.record.record_id for r in primary_resolved}
    supporting_extra = [
        *(rc for rc in non_primary_resolved if rc.declared_role in ("temporal", "authority")),
        *temporal_rc,
        *(rc for chk, rcs in check_entries if chk.status == "supported" for rc in rcs),
    ]
    extra_rep = sorted(
        {
            r.record.source_status_claim
            for r in supporting_extra
            if r.record.record_id not in primary_ids
            and r.record.source_status_claim
            and _REPEAL_RE.search(r.record.source_status_claim)
        }
    )
    if extra_rep and not _REPEAL_RE.search(_norm(claim.text)) and claim.kind not in DRAFT_KINDS:
        log.conflict(
            "SOURCE_STATUS_CONFLICT",
            f"明确冲突：支撑依据状态为“{'、'.join(extra_rep)}”，陈述未体现废止边界",
        )
    cit_records = [rc.record for rc in [*primary_resolved, *non_primary_resolved]]
    extra_temporal_rcs = [
        *(rc for rc in non_primary_resolved if rc.declared_role == "temporal"),
        *(
            rc
            for chk, rcs in check_entries
            if chk.dimension == "temporal" and chk.status == "supported"
            for rc in rcs
        ),
    ]
    _check_temporal(
        log,
        claim,
        claim_number,
        primary_resolved,
        cit_records,
        temporal_entries,
        draft.context,
        extra_temporal_rcs=extra_temporal_rcs,
    )

    bound = [*cit_records, *(rc.record for rc in temporal_rc)]
    cov = _check_prechecks(
        log,
        claim,
        [r.record for r in primary_resolved],
        bound,
        check_entries,
        required_authority_keys,
        authority_name_fn,
    )

    role: Literal["policy_statement", "enterprise_assessment"] = (
        "enterprise_assessment" if claim.kind in ENTERPRISE_KINDS else "policy_statement"
    )
    if role == "enterprise_assessment" and not draft.context.subject_facts:
        log.fact("MISSING_ENTERPRISE_FACTS", "企业适用判断缺少企业个体事实（subject_facts）")

    deduped = list(dict.fromkeys(log.items))
    state: Literal["ai_checked", "needs_review"] = "needs_review" if deduped else "ai_checked"
    return {
        "claim_state": state,
        "status": "AI检查通过，供使用者复核" if state == "ai_checked" else "待核实",
        "claim_role": role,
        "reasons": [i.message for i in deduped],
        "conflicts": [i.message for i in deduped if i.category == "conflict"],
        "issues": [i.to_dict() for i in deduped],
        "check_coverage": cov,
        "post_cutoff_materials": list(post_map.values()),
    }


def classify_context_gaps(draft: ResearchDraft) -> tuple[list[str], list[str], list[str]]:
    """按显式字段拆分政策缺口与企业事实缺失；旧稿 missing_inputs 不做词表猜测。"""
    return (
        list(draft.context.missing_policy_materials),
        list(draft.context.missing_enterprise_facts),
        [*draft.limitations, *draft.context.missing_inputs],
    )
