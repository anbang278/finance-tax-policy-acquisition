from __future__ import annotations

import re
import unicodedata
from datetime import date
from typing import Literal
from urllib.parse import urljoin, urlsplit, urlunsplit

from lxml import html

from ftr.content_layout import body_text_of
from ftr.models import Attachment, DiscoveredRef, DocumentRecord, DocumentType, digest

DATE_PATTERN = re.compile(r"((?:19|20)\d{2})[年./-]\s*(\d{1,2})[月./-]\s*(\d{1,2})")
_EXACT_DATE_RE = re.compile(r"^((?:19|20)\d{2})\s*[年./-]\s*(\d{1,2})\s*[月./-]\s*(\d{1,2})\s*日?$")
_EMPTY = frozenset({"", "无", "暂无", "-", "--", "/"})
_MOF_BANNER_RE = re.compile(
    r"^中华人民共和国财政部(?:(?:门户)?网站|政府信息公开|政务公开|政策发布)?$"
)
_ORG_SUFFIX_RE = re.compile(
    r"(?:国务院|办公厅|人民银行|海关总署|发展改革委|证监会|委员会|总局|总署|人民政府|部|署|厅|局|委)$"
)
_ORG_REJECT_RE = re.compile(
    r"关于|通知|公告|办法|规定|意见|解读|问答|来源|网站|记者|负责|中心|报社|附件|附表|附录|"
    r"部门|全部|部分|内部|外部|局部|大局|全局|结局|委托|委员|部署|签署|各省|直辖市|自治区|"
    r"计划单列市|本|该|上述|有关|特此|施行|废止|有效|失效|草案|征求|发布|印发|频道|栏目"
)
_SERIES_REJECT_RE = re.compile(
    r"关于|根据|按照|依据|落实|修订|废止|执行|附件|附表|现行|有效|失效|标题|正文|"
    r"来源|日期|文号|字号|通知|公告|办法|规定|草案|解读|"
    r"[本该原上这那前旧新所涉的与和及或为对就自在按据经由从向将把被让]"
)
_ANNOUNCE_RE = re.compile(
    r"^(?P<org>.+?)\s*公告\s*[〔\[【(]?\s*(?:19|20)\d{2}\s*[〕\]】)]?\s*年?\s*第?\s*\d{1,5}\s*号$"
)
_DECREE_RE = re.compile(
    r"^(?P<org>.+?)\s*令\s*(?:[〔\[【(]?\s*(?:19|20)\d{2}\s*[〕\]】)]?\s*年?)?\s*第\s*\d{1,5}\s*号$"
)
_SERIES_RE = re.compile(
    r"^(?P<prefix>[\u4e00-\u9fff]{2,12})\s*[〔\[【(]\s*(?:19|20)\d{2}\s*[〕\]】)]\s*第?\s*\d{1,5}\s*号$"
)
_META_BOUNDARY = (
    r"发文字号|文号|发文机关|发布机关|联合发文机关|发布机构|成文日期|印发日期|签发日期|"
    r"发布日期|发布时间|公开日期|公开时间|效力|时效|状态阶段|状态|阶段|字体|索引号|分类|来源|信息来源|标题"
)
_STATUS_RE = re.compile(r"部分条款失效|尚未生效|现行有效|已失效|已废止")
_DRAFT_TITLE_RE = re.compile(r"征求意见稿|公开征求意见|征求意见|草案|讨论稿|送审稿")
_DRAFT_RESULT_RE = re.compile(r"征求意见(?:采纳|反馈|处理|汇总)?(?:情况|结果)")
_DRAFT_LINE_RE = re.compile(r"^[（(]?(?:征求意见稿|修订草案|修正草案|草案|讨论稿|送审稿)[）)]?$")
_FORMAL_BODY_RE = re.compile(
    r"现予公布|现予印发|现印发|现予发布|现将[^。\n]{0,40}公告如下|现公告如下"
)
_TITLE_ORG_RE = re.compile(
    r"^(?P<orgs>.+?)关于.+的(?:公告|通知|批复|决定|意见|函|通告|命令|令)(?:[（(][^（）()]+[）)])?$"
)
_FOOTER_RE = re.compile(r"^(?:附件|附表|附录|抄送|分送|链接|相关链接|相关解读|点击下载|下载)")
_ATTACH_SECTION_RE = re.compile(r"^附件[0-9一二三四五六七八九十]*[：:]")


def parse_date(value: str | None) -> date | None:
    match = DATE_PATTERN.search(value or "")
    if not match:
        return None
    try:
        return date(*(int(part) for part in match.groups()))
    except ValueError:
        return None


def _norm(value: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", value)).strip()


def _one_date(value: str | None) -> date | None:
    dates = {parse_date(m.group(0)) for m in DATE_PATTERN.finditer(value or "")}
    dates.discard(None)
    return dates.pop() if len(dates) == 1 else None


def _unique_date(values: list[str]) -> tuple[date | None, bool]:
    dates = {_one_date(v) for v in values}
    dates.discard(None)
    return (dates.pop(), False) if len(dates) == 1 else (None, len(dates) > 1)


def _exact_date_line(line: str) -> date | None:
    match = _EXACT_DATE_RE.fullmatch(_norm(line))
    if not match:
        return None
    try:
        return date(*(int(part) for part in match.groups()))
    except ValueError:
        return None


def _parse_authorities(value: str, *, strict: bool = True) -> list[str]:
    text = _norm(value)
    if not text or text in _EMPTY:
        return []
    result: list[str] = []
    for part in re.split(r"[、，,；;\n\s]+", text):
        if not part:
            continue
        if part in _EMPTY:
            if strict:
                return []
            continue
        if strict:
            if (
                not re.fullmatch(r"[\u4e00-\u9fff]{3,24}", part)
                or _ORG_REJECT_RE.search(part)
                or not _ORG_SUFFIX_RE.search(part)
            ):
                return []
        elif re.search(r"网站|报社|频道|栏目|来源", part):
            continue
        if part not in result:
            result.append(part)
    return result


def _strip_outer_parens(value: str) -> str:
    if len(value) >= 2 and value[0] == "(" and value[-1] == ")":
        depth = 0
        for i, ch in enumerate(value):
            depth += 1 if ch == "(" else -1 if ch == ")" else 0
            if depth == 0 and i < len(value) - 1:
                return value
        return value[1:-1].strip()
    return value


def _match_formal_number(candidate: str) -> str | None:
    value = _strip_outer_parens(_norm(candidate))
    if not value or value in _EMPTY or len(value) > 64:
        return None
    for pattern in (_ANNOUNCE_RE, _DECREE_RE):
        match = pattern.fullmatch(value)
        if match and _parse_authorities(match.group("org"), strict=True):
            return value
    series = _SERIES_RE.fullmatch(value)
    if series and not _SERIES_REJECT_RE.search(series.group("prefix")):
        return value
    return None


def _authorities_from_number(number: str | None) -> list[str]:
    if not number:
        return []
    for pattern in (_ANNOUNCE_RE, _DECREE_RE):
        match = pattern.fullmatch(number)
        if match:
            return _parse_authorities(match.group("org"), strict=True)
    return []


def _meta_field(tree, body_root, labels: tuple[str, ...]) -> list[str]:
    excluded: set[object] = set(body_root.iter()) if body_root is not None else set()
    for node in tree.xpath("//a"):
        excluded.update(node.iter())

    values: list[str] = []
    label_set = set(labels)
    for cell in tree.xpath("//th | //td | //dt"):
        if cell in excluded or re.sub(r"[\s：:]+$", "", text_of(cell)) not in label_set:
            continue
        nxt = cell.getnext()
        if (
            nxt is not None
            and nxt not in excluded
            and isinstance(nxt.tag, str)
            and nxt.tag.lower() in ("td", "dd")
        ):
            val = text_of(nxt)
            if val not in _EMPTY and val not in values:
                values.append(val)

    pat = "|".join(re.escape(label) for label in labels)
    extract_re = re.compile(
        rf"(?:^|[\s|｜;；,，])(?:{pat})[：:]\s*(.+?)"
        rf"(?=(?:\s*(?:{_META_BOUNDARY})[：:]|\s+(?:{_STATUS_RE.pattern})(?:\s|$)|[|｜\n\r]|$))"
    )
    for node in tree.xpath("//div | //p | //span | //li | //td | //dd"):
        if node in excluded:
            continue
        text = text_of(node)
        if not text or len(text) > 400 or not extract_re.search(text):
            continue
        if any(
            child is not node
            and isinstance(child.tag, str)
            and child.tag.lower() in ("div", "p", "span", "li", "td", "dd")
            and any(m.group(1).strip() not in _EMPTY for m in extract_re.finditer(text_of(child)))
            for child in node.iterdescendants()
        ):
            continue
        for match in extract_re.finditer(text):
            val = match.group(1).strip()
            if val not in _EMPTY and val not in values:
                values.append(val)
    return values


def _extract_number_from_arctips(status_nodes) -> str | None:
    found: list[str] = []
    for node in status_nodes:
        for child in node.iterdescendants():
            if isinstance(child.tag, str) and not len(child):
                matched = _match_formal_number(text_of(child))
                if matched and matched not in found:
                    found.append(matched)
        cleaned = _norm(text_of(node))
        cleaned = re.sub(
            rf"(?:{_META_BOUNDARY})[：:]\s*[^\s|｜]+(?:\s+\d{{1,2}}:\d{{2}}(?::\d{{2}})?|\s+【[^】]+】)*",
            " | ",
            cleaned,
        )
        cleaned = _STATUS_RE.sub(" | ", re.sub(r"【[^】]+】", " ", cleaned))
        for part in re.split(r"[|｜;；\n\r]+", cleaned):
            matched = _match_formal_number(part)
            if matched and matched not in found:
                found.append(matched)
    return found[0] if len(found) == 1 else None


def _extract_number_from_body_header(body: str, title: str) -> str | None:
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    compact_title = re.sub(r"\s+", "", title)
    for line in lines[:3]:
        labeled = re.fullmatch(r"(?:发文字号|文号)[：:]\s*(.+)", line)
        matched = _match_formal_number(labeled.group(1) if labeled else line)
        if matched:
            return matched
        if (
            (compact_title and re.sub(r"\s+", "", line) == compact_title)
            or _parse_authorities(line, strict=True)
            or _DRAFT_LINE_RE.fullmatch(line)
        ):
            continue
        break
    return None


def _extract_number_from_title(title: str) -> str | None:
    cleaned = title.strip()
    exact = _match_formal_number(cleaned)
    if exact:
        return exact
    leading = re.match(r"^([^—\-：:]+?)\s*(?:——|—|：|:)", cleaned)
    if leading and (matched := _match_formal_number(leading.group(1))):
        return matched
    trailing = re.search(r"(?<!》)[（(]\s*([^（）()]+)\s*[）)]\s*$", cleaned)
    return _match_formal_number(trailing.group(1)) if trailing else None


def _extract_signoff(
    body: str, title: str, attachment_labels: set[str]
) -> tuple[list[str], date | None]:
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    compact_title = re.sub(r"\s+", "", title)
    limit = next(
        (i for i, line in enumerate(lines) if _ATTACH_SECTION_RE.match(line)),
        len(lines),
    )
    for idx in range(limit - 1, 0, -1):
        signed_date = _exact_date_line(lines[idx])
        if signed_date is None:
            continue
        trailing = lines[idx + 1 :]
        if trailing and not (
            _FOOTER_RE.match(trailing[0]) or all(item in attachment_labels for item in trailing)
        ):
            continue
        authorities: list[str] = []
        cursor = idx - 1
        while cursor >= 0 and idx - cursor <= 5:
            orgs = _parse_authorities(lines[cursor], strict=True)
            if not orgs:
                break
            authorities = orgs + authorities
            cursor -= 1
        if authorities and any(
            not (
                (compact_title and re.sub(r"\s+", "", prior) == compact_title)
                or _match_formal_number(prior)
                or _parse_authorities(prior, strict=True)
            )
            for prior in lines[: cursor + 1]
        ):
            return list(dict.fromkeys(authorities)), signed_date
    return [], None


def text_of(node) -> str:
    visible = node.xpath(".//text()[not(ancestor::style or ancestor::script)]")
    return re.sub(r"\s+", " ", " ".join(str(part) for part in visible)).strip()


def canonical_url(url: str) -> str:
    parsed = urlsplit(url)
    return urlunsplit(("https", parsed.netloc.lower(), parsed.path, parsed.query, ""))


def classify(title: str, source_hint: str | None, body: str, source_id: str) -> DocumentType:
    if source_hint == "解读" or "解读" in title or "答记者问" in title:
        return DocumentType.OFFICIAL_INTERPRETATION
    if "公告" in title and (source_hint == "文件" or "公告20" in body or "第" in title):
        return DocumentType.POLICY_ANNOUNCEMENT
    if source_hint == "文件":
        return DocumentType.POLICY_FILE
    if "印发" in title and len(body) >= 500 and "第一条" in body:
        return DocumentType.POLICY_FILE
    if source_id == "mof" and ("印发" in title or "明确" in title or "出台" in title):
        return DocumentType.RELEASE_MESSAGE
    if "通知" in title or "办法" in title or "准则" in title:
        return DocumentType.POLICY_FILE
    return DocumentType.OTHER


def parse_detail(ref: DiscoveredRef, raw: bytes, evidence_id: str, rules=None) -> DocumentRecord:
    if rules is not None:
        from ftr.rules import bounded_tree

        tree = bounded_tree(raw)
    else:
        tree = html.fromstring(raw, parser=html.HTMLParser(encoding="utf-8"))
    status_nodes: list = []
    if ref.source_id == "chinatax":
        heads = [
            text_of(n)
            for n in (tree.xpath("//div[contains(@class,'detials')]//h3") or tree.xpath("//h3"))
            if text_of(n)
        ]
        title_from_detail = bool(heads)
        title = heads[0] if heads else ref.listing_title
        body_nodes = tree.xpath(
            "//div[contains(@class,'arc_cont')] | //*[contains(@class,'article-content') or contains(@class,'articleCon') or contains(@class,'content-main') or @id='zoom' or @id='fontzoom']"
        )
        if not body_nodes:
            body_nodes = tree.xpath("//div[contains(@class,'zw') or contains(@class,'content')]//p")
        status_nodes = tree.xpath("//div[contains(@class,'arctips')]")
        status_match = _STATUS_RE.search(text_of(status_nodes[0])[:250] if status_nodes else "")
        status_text = status_match.group(0) if status_match else ""
    else:
        candidates = [
            text_of(n)
            for n in tree.xpath("//h1 | //h2")
            if text_of(n) and not _MOF_BANNER_RE.fullmatch(re.sub(r"\s+", "", text_of(n)))
        ]
        title_from_detail = bool(candidates)
        title = candidates[-1] if candidates else ref.listing_title
        body_nodes = tree.xpath(
            "//*[contains(@class,'TRS_Editor') or contains(@class,'article-content') or @id='zoom']"
        )
        if not body_nodes:
            body_nodes = tree.xpath("//div[contains(@class,'content')]//p")
        status_text = ""
    if rules is not None:
        from ftr.rules import nodes

        if rules.titles:
            matched_heads = nodes(tree, rules.titles)
            title = text_of(matched_heads[0]) if matched_heads else ""
            title_from_detail = bool(title)
        if rules.bodies:
            body_nodes = nodes(tree, rules.bodies)
    body_root = body_nodes[0] if body_nodes else None
    body = body_text_of(body_root) if body_root is not None else ""
    attachments: list[Attachment] = []
    related: list[str] = []
    for link in tree.xpath("//a[@href]"):
        full = urljoin(ref.url, link.get("href") or "")
        parsed_link = urlsplit(full)
        if parsed_link.scheme == "http":
            full = urlunsplit(
                ("https", parsed_link.netloc, parsed_link.path, parsed_link.query, "")
            )
        if not full.startswith("https://"):
            continue
        label = text_of(link)
        if re.search(
            r"\.(pdf|docx?|xlsx?|wps|wpt|et|ett|zip|rar|7z|ofd|rtf|csv|pptx?)(?:\?|$)",
            full,
            re.IGNORECASE,
        ):
            primary = ref.source_id == "chinatax" and bool(
                link.xpath("ancestor::div[contains(@class,'arc_cont')]")
            )
            attachments.append(
                Attachment(
                    url=full, label=label, content_role="primary" if primary else "supplement"
                )
            )
        elif ("/content.html" in full or "/t20" in full) and full != ref.url:
            related.append(full)
    if not body and attachments:
        attachments[0].content_role = "primary"

    doc_type = classify(title, ref.source_type_hint, body, ref.source_id)
    is_commentary = doc_type in (
        DocumentType.OFFICIAL_INTERPRETATION,
        DocumentType.OFFICIAL_QA,
    ) or bool(re.search(r"解读|答记者问|问答", title))

    meta_nums = _meta_field(tree, body_root, ("发文字号", "文号")) + [
        str(v).strip()
        for v in tree.xpath(
            "//meta[translate(@name,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz')='docnumber'"
            " or translate(@name,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz')='document_number']/@content"
        )
        if str(v).strip()
    ]
    valid_meta_nums = list(
        dict.fromkeys(m for raw_n in meta_nums if (m := _match_formal_number(raw_n)))
    )
    detail_number: str | None = valid_meta_nums[0] if len(valid_meta_nums) == 1 else None
    if detail_number is None and not valid_meta_nums:
        if status_nodes:
            detail_number = _extract_number_from_arctips(status_nodes)
        if detail_number is None and not is_commentary:
            detail_number = _extract_number_from_body_header(body, title)
        if detail_number is None and title_from_detail and not is_commentary:
            detail_number = _extract_number_from_title(title)

    number: str | None = None
    number_evidence: str | None = None
    if detail_number is not None:
        number, number_evidence = detail_number, evidence_id
    elif ref.document_number_hint and ref.document_number_hint.strip() not in _EMPTY:
        number, number_evidence = ref.document_number_hint.strip(), ref.discovered_from

    stage_vals = _meta_field(tree, body_root, ("状态阶段", "阶段"))
    body_lines = [line.strip() for line in body.splitlines() if line.strip()]
    is_draft = (
        any(v in ("草案", "征求意见稿") for v in stage_vals)
        or (
            title_from_detail
            and bool(_DRAFT_TITLE_RE.search(title))
            and not _DRAFT_RESULT_RE.search(title)
        )
        or any(_DRAFT_LINE_RE.fullmatch(line) for line in body_lines[:2])
    )
    content_stage: Literal["formal", "draft", "unknown"] = "unknown"
    if is_draft:
        content_stage = "draft"
    elif (
        not is_commentary
        and doc_type != DocumentType.RELEASE_MESSAGE
        and (
            "正式" in stage_vals
            or detail_number is not None
            or bool(status_text)
            or bool(_FORMAL_BODY_RE.search(body))
        )
    ):
        content_stage = "formal"

    att_labels = {att.label for att in attachments if att.label}
    signoff_orgs, signoff_date = (
        ([], None) if is_commentary else _extract_signoff(body, title, att_labels)
    )
    issuing_authorities: list[str] = []
    for raw_auth in _meta_field(tree, body_root, ("发文机关", "发布机关", "联合发文机关")):
        for org in _parse_authorities(raw_auth, strict=False):
            if org not in issuing_authorities:
                issuing_authorities.append(org)
    if not issuing_authorities and signoff_orgs:
        issuing_authorities = signoff_orgs
    if not issuing_authorities and detail_number is not None and not is_commentary:
        issuing_authorities = _authorities_from_number(detail_number)
    if not issuing_authorities and title_from_detail and not is_commentary:
        title_org = _TITLE_ORG_RE.fullmatch(title.strip())
        if title_org:
            issuing_authorities = _parse_authorities(title_org.group("orgs"), strict=True)

    issued, issued_conflict = _unique_date(
        _meta_field(tree, body_root, ("成文日期", "印发日期", "签发日期"))
    )
    issued_evidence: str | None = evidence_id if issued is not None else None
    if issued is None and not issued_conflict:
        if signoff_date is not None:
            issued, issued_evidence = signoff_date, evidence_id
        elif (
            ref.source_id == "chinatax"
            and ref.listing_date is not None
            and ref.listing_date_kind == "issued_date"
        ):
            issued, issued_evidence = ref.listing_date, ref.discovered_from

    published, pub_conflict = _unique_date(
        _meta_field(tree, body_root, ("发布日期", "发布时间", "公开日期", "公开时间"))
    )
    if published is None and not pub_conflict:
        published, _ = _unique_date(
            [
                str(v).strip()
                for v in tree.xpath(
                    "//meta[translate(@name,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz')='pubdate']/@content"
                )
                if str(v).strip()
            ]
        )

    field_evidence: dict[str, str] = {}
    if title:
        field_evidence["title"] = evidence_id if title_from_detail else ref.discovered_from
    if body:
        field_evidence["body_text"] = evidence_id
    if ref.listing_date is not None:
        field_evidence["listing_date"] = ref.discovered_from
    if content_stage != "unknown":
        field_evidence["content_stage"] = evidence_id
    if number and number_evidence is not None:
        field_evidence["document_number"] = number_evidence
    if issuing_authorities:
        field_evidence["issuing_authorities"] = evidence_id
    if issued is not None and issued_evidence is not None:
        field_evidence["issued_date"] = issued_evidence
    if published is not None:
        field_evidence["published_date"] = evidence_id
    if status_text:
        field_evidence["source_status_claim"] = evidence_id

    from ftr.config import load_sources

    source_config = load_sources().sources.get(ref.source_id)
    record = DocumentRecord(
        source_id=ref.source_id,
        source_publisher=(source_config.publisher or source_config.name) if source_config else "",
        categories=source_config.categories if source_config else [],
        source_url=ref.url,
        canonical_url=canonical_url(ref.url),
        listing_title=ref.listing_title,
        title=title,
        document_type=doc_type,
        issuing_authorities=issuing_authorities,
        content_stage=content_stage,
        listing_date=ref.listing_date,
        listing_date_kind=ref.listing_date_kind,
        issued_date=issued,
        published_date=published,
        document_number=number,
        source_status_claim=status_text or None,
        parser_version="0.1.4",
        body_text=body,
        body_sha256=digest(body.encode()),
        evidence_id=evidence_id,
        attachments=attachments,
        related_urls=sorted(set(related)),
        field_evidence=field_evidence,
    )
    if not body:
        record.limitations.append("正文区域未可靠定位")
    if record.document_type == DocumentType.UNKNOWN:
        record.limitations.append("资料类型待确认")
    return record
