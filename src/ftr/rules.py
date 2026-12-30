"""Bounded, declarative extraction. No candidate Python or XPath functions execute."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

from lxml import html
from pydantic import BaseModel, ConfigDict, Field, field_validator

from ftr.adapters.common import canonical_url, parse_date, text_of
from ftr.models import DiscoveredRef, digest

MAX_INPUT = 2_000_000

LISTING_INTEGRITY_CODES = frozenset(
    {
        "LISTING_EMPTY_NONZERO_TOTAL",
        "LISTING_COUNT_INCONSISTENT",
        "LISTING_LAST_PAGE_SHORT",
        "LISTING_PAGE_MISMATCH",
        "LISTING_PROGRESS_ERROR",
        "LISTING_DUPLICATE_IN_PAGE",
        "LISTING_DUPLICATE_ACROSS_PAGES",
        "LISTING_TOTAL_DRIFT",
        "LISTING_COVERAGE_SHORTFALL",
    }
)


class StructureDrift(ValueError):
    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        details: dict[str, Any] | None = None,
    ):
        super().__init__(message)
        self.code = code
        self.details = details or {}


@dataclass(frozen=True)
class ListingPageMeta:
    source_id: str
    page: int
    next_page: int | None
    item_count: int
    unique_item_count: int
    total: int | None = None
    rows: int | None = None
    total_pages: int | None = None
    is_empty_valid: bool = False

    def to_audit_dict(self) -> dict[str, Any]:
        return {
            "source_id": self.source_id,
            "page": self.page,
            "next_page": self.next_page,
            "item_count": self.item_count,
            "unique_item_count": self.unique_item_count,
            "total": self.total,
            "rows": self.rows,
            "total_pages": self.total_pages,
            "is_empty_valid": self.is_empty_valid,
        }


@dataclass(frozen=True)
class ListingPageResult:
    refs: list[DiscoveredRef]
    next_page: int | None
    meta: ListingPageMeta


class Rules(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    schema_version: str = "1"
    source_id: str
    links: list[str] = Field(default_factory=lambda: ["//a[@href]"], max_length=8)
    titles: list[str] = Field(default_factory=list, max_length=8)
    bodies: list[str] = Field(default_factory=list, max_length=8)
    total_variable: str = "countPage"
    page_template: str = "index_{index}.htm"
    data_path: str = "results.data"
    items_key: str = "results"
    title_keys: list[str] = Field(default_factory=lambda: ["titleHtml", "title"], max_length=4)
    url_key: str = "url"
    date_key: str = "writtendate"
    number_key: str = "writtentext"
    type_key: str = "typename"
    total_key: str = "total"
    rows_key: str = "rows"
    page_key: str = "page"
    date_format: str = "source"

    @field_validator("schema_version")
    @classmethod
    def schema(cls, value):
        if value != "1":
            raise ValueError("不支持的规则版本")
        return value

    @field_validator("source_id")
    @classmethod
    def source(cls, value):
        if value not in ("mof", "chinatax"):
            raise ValueError("未知来源")
        return value

    @field_validator("links", "titles", "bodies")
    @classmethod
    def selectors(cls, values):
        # A deliberately small XPath grammar: descendant tag, optional id/class/href predicate.
        grammar = r"//(?:[a-z][a-z0-9]*|\*)(?:\[(?:@href|@(?:id|class)='[A-Za-z0-9_ -]{1,80}'|contains\(@class,'[A-Za-z0-9_ -]{1,80}'\))\])?"
        if any(not re.fullmatch(grammar, value) for value in values):
            raise ValueError("选择器超出受限语法")
        return values

    @field_validator(
        "total_variable",
        "items_key",
        "url_key",
        "date_key",
        "number_key",
        "type_key",
        "total_key",
        "rows_key",
        "page_key",
    )
    @classmethod
    def keys(cls, value):
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", value):
            raise ValueError("非法字段名")
        return value

    @field_validator("title_keys")
    @classmethod
    def title_fields(cls, values):
        if not values:
            raise ValueError("标题字段不能为空")
        return [cls.keys(value) for value in values]

    @field_validator("data_path")
    @classmethod
    def path(cls, value):
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*){0,5}", value):
            raise ValueError("非法 JSON 字段路径")
        return value

    @field_validator("page_template")
    @classmethod
    def template(cls, value):
        if not re.fullmatch(r"[A-Za-z0-9_-]{0,40}\{index\}[A-Za-z0-9_.-]{0,20}", value):
            raise ValueError("分页模板只能包含文件名与 {index}")
        return value

    @field_validator("date_format")
    @classmethod
    def dates(cls, value):
        if value not in ("source", "%Y-%m-%d", "%Y/%m/%d", "%Y年%m月%d日"):
            raise ValueError("日期格式未预定义")
        return value

    @property
    def version(self):
        return digest(self.model_dump_json().encode())


def read_rules(path: Path) -> Rules:
    if path.is_symlink() or path.stat().st_size > 32_768:
        raise ValueError("规则文件过大或为符号链接")
    return Rules.model_validate_json(path.read_bytes())


def atomic_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink() or not path.resolve().is_relative_to(path.parent.resolve()):
        raise ValueError("状态路径越界")
    with NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        handle.write(json.dumps(value, ensure_ascii=False).encode())
        handle.flush()
        os.fsync(handle.fileno())
        temp = Path(handle.name)
    os.replace(temp, path)


def active_state(root: Path, source: str) -> dict:
    Rules(source_id=source)
    path = root / "rules" / f"{source}.json"
    if path.is_symlink():
        raise ValueError("活动规则路径不得为符号链接")
    return json.loads(path.read_text()) if path.exists() else {}


def active_rules(root: Path, source: str) -> Rules:
    state = active_state(root, source)
    if not state:
        return Rules(source_id=source)
    value = Rules.model_validate(state["rules"])
    if value.source_id != source or value.version != state["version"]:
        raise ValueError("活动规则哈希或来源不匹配")
    return value


def bounded_tree(raw: bytes):
    if len(raw) > MAX_INPUT:
        raise StructureDrift("规则输入超过 2MB 上限")
    tree = html.fromstring(raw, parser=html.HTMLParser(encoding="utf-8"))
    if sum(1 for _ in tree.iter()) > 20_000:
        raise StructureDrift("规则输入节点超过上限")
    return tree


def nodes(tree, selectors: list[str]):
    for selector in selectors:
        result = tree.xpath(selector)
        if result:
            if len(result) > 2000:
                raise StructureDrift("规则匹配节点超过上限")
            return result
    return []


def rule_date(value, rules: Rules):
    if rules.date_format == "source":
        return parse_date(value)
    try:
        return datetime.strptime(value or "", rules.date_format).replace(tzinfo=UTC).date()
    except ValueError:
        return None


def _strict_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool):
        raise StructureDrift(
            f"税务分页字段 {field_name} 不允许为布尔值",
            code="LISTING_COUNT_INCONSISTENT",
            details={"field": field_name},
        )
    if isinstance(value, int):
        return value
    if isinstance(value, str) and re.fullmatch(r"[+-]?\d+", value.strip()):
        return int(value.strip())
    raise StructureDrift(
        f"税务分页字段 {field_name} 不是有效整数",
        code="LISTING_COUNT_INCONSISTENT",
        details={"field": field_name},
    )


def _lookup_field(mapping: dict[str, Any], primary: str, fallback: str) -> Any:
    if primary in mapping:
        return mapping[primary]
    if fallback in mapping:
        return mapping[fallback]
    raise KeyError(primary)


def _resolve_data(payload: dict[str, Any], data_path: str) -> dict[str, Any]:
    current: Any = payload
    try:
        for key in data_path.split("."):
            if not isinstance(current, dict):
                raise KeyError(key)
            current = current[key]
    except KeyError:
        results = payload.get("results")
        if not isinstance(results, dict) or "data" not in results:
            raise StructureDrift("税务列表数据区缺失或结构变化") from None
        current = results["data"]
    if not isinstance(current, dict):
        raise StructureDrift("税务列表数据区不是对象")
    return current


def extract_listing_page(
    rules: Rules, raw: bytes, url: str, page: int, page_size: int | None = None
) -> ListingPageResult:
    if isinstance(page, bool) or not isinstance(page, int) or not 1 <= page <= 10_000:
        raise StructureDrift(
            f"分页页码超过规则上限：{page}",
            code="LISTING_PAGE_MISMATCH",
            details={"page": page},
        )
    if page_size is not None and (
        isinstance(page_size, bool) or not isinstance(page_size, int) or not 1 <= page_size <= 100
    ):
        raise StructureDrift(
            f"请求页容量超过规则上限：{page_size}",
            code="LISTING_COUNT_INCONSISTENT",
            details={"expected_rows": page_size},
        )
    if len(raw) > MAX_INPUT:
        raise StructureDrift("规则输入超过 2MB 上限")
    refs: list[DiscoveredRef] = []
    if rules.source_id == "mof":
        tree = bounded_tree(raw)
        seen_in_page: set[str] = set()
        for link in nodes(tree, rules.links):
            full = urljoin(url, (link.get("href") or "").strip())
            parsed = urlsplit(full)
            if parsed.scheme == "http":
                full = urlunsplit(("https", parsed.netloc, parsed.path, parsed.query, ""))
            if not re.search(r"/t20\d{6}_\d+\.htm(?:\?.*)?$", full):
                continue
            title = text_of(link)
            if title:
                key = canonical_url(full)
                if key in seen_in_page:
                    raise StructureDrift(
                        f"财政部第 {page} 页存在重复条目，禁止计入有效覆盖",
                        code="LISTING_DUPLICATE_IN_PAGE",
                        details={"page": page},
                    )
                seen_in_page.add(key)
                refs.append(
                    DiscoveredRef(
                        source_id="mof",
                        url=full,
                        listing_title=title,
                        listing_date=rule_date(text_of(link.getparent()), rules),
                        listing_date_kind="column_date",
                        discovered_from=url,
                    )
                )
        match = re.search(
            r"var\s+" + re.escape(rules.total_variable) + r"\s*=\s*(\d+)",
            raw.decode("utf-8", "replace"),
        )
        if not match:
            match = re.search(r"var\s+countPage\s*=\s*(\d+)", raw.decode("utf-8", "replace"))
        if not refs or not match:
            raise StructureDrift("财政部列表条目或可信总页数未定位")
        total_pages = int(match.group(1))
        if not 1 <= total_pages <= 10_000 or page > total_pages:
            raise StructureDrift(
                f"财政部总页数({total_pages})或页码({page})异常",
                code="LISTING_PAGE_MISMATCH",
                details={"page": page, "total_pages": total_pages},
            )
        next_page = page + 1 if page < total_pages else None
        meta = ListingPageMeta(
            source_id="mof",
            page=page,
            next_page=next_page,
            item_count=len(refs),
            unique_item_count=len(refs),
            total_pages=total_pages,
        )
        return ListingPageResult(refs=refs, next_page=next_page, meta=meta)
    try:
        payload = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise StructureDrift("税务列表结构变化") from exc
    if not isinstance(payload, dict):
        raise StructureDrift("税务列表响应不是 JSON 对象")
    code = payload.get("code")
    if isinstance(code, bool) or code != 200:
        raise StructureDrift("税务响应状态异常")
    data = _resolve_data(payload, rules.data_path)
    try:
        items = _lookup_field(data, rules.items_key, "results")
        raw_total = _lookup_field(data, rules.total_key, "total")
        raw_rows = _lookup_field(data, rules.rows_key, "rows")
        raw_page = _lookup_field(data, rules.page_key, "page")
    except KeyError as exc:
        raise StructureDrift(
            f"税务列表缺少必要分页字段：{exc.args[0]}",
            code="LISTING_COUNT_INCONSISTENT",
            details={"page": page, "missing_field": str(exc.args[0])},
        ) from exc
    if not isinstance(items, list) or len(items) > 100:
        raise StructureDrift(
            "税务条目列表格式或长度异常",
            code="LISTING_COUNT_INCONSISTENT",
            details={"page": page},
        )
    total = _strict_int(raw_total, "total")
    rows = _strict_int(raw_rows, "rows")
    returned_page = _strict_int(raw_page, "page")
    if not 0 <= total <= 1_000_000:
        raise StructureDrift(
            f"税务声明总数({total})超出合法范围",
            code="LISTING_COUNT_INCONSISTENT",
            details={"page": page, "total": total},
        )
    if not 1 <= rows <= 100:
        raise StructureDrift(
            f"税务页容量({rows})超出合法范围",
            code="LISTING_COUNT_INCONSISTENT",
            details={"page": page, "rows": rows},
        )
    if page_size is not None and rows != page_size:
        raise StructureDrift(
            f"税务返回页容量({rows})与请求页容量({page_size})不一致",
            code="LISTING_COUNT_INCONSISTENT",
            details={"page": page, "rows": rows, "expected_rows": page_size},
        )
    if returned_page != page:
        raise StructureDrift(
            f"税务返回页码({returned_page})与请求页码({page})不一致",
            code="LISTING_PAGE_MISMATCH",
            details={"page": page, "returned_page": returned_page},
        )
    if total == 0:
        if page != 1:
            raise StructureDrift(
                f"税务总数为 0 时页码必须为 1，实际为 {page}",
                code="LISTING_PAGE_MISMATCH",
                details={"page": page, "total": 0},
            )
        if items:
            raise StructureDrift(
                f"税务声明总数为 0 但返回 {len(items)} 条记录，数量不自洽",
                code="LISTING_COUNT_INCONSISTENT",
                details={"page": page, "total": 0, "item_count": len(items)},
            )
        meta = ListingPageMeta(
            source_id="chinatax",
            page=1,
            next_page=None,
            item_count=0,
            unique_item_count=0,
            total=0,
            rows=rows,
            total_pages=0,
            is_empty_valid=True,
        )
        return ListingPageResult(refs=[], next_page=None, meta=meta)
    total_pages = (total + rows - 1) // rows
    if page > total_pages:
        raise StructureDrift(
            f"税务请求页码({page})超出总页数({total_pages})",
            code="LISTING_PAGE_MISMATCH",
            details={"page": page, "total": total, "rows": rows, "total_pages": total_pages},
        )
    remaining = total - (page - 1) * rows
    max_expected = min(rows, remaining)
    is_last_page = page == total_pages
    if not items:
        raise StructureDrift(
            f"税务声明总数({total})大于 0，但第 {page} 页返回空列表",
            code="LISTING_EMPTY_NONZERO_TOTAL",
            details={
                "page": page,
                "total": total,
                "rows": rows,
                "total_pages": total_pages,
                "item_count": 0,
                "expected_min": remaining if is_last_page else 1,
            },
        )
    if len(items) > max_expected:
        raise StructureDrift(
            f"税务第 {page} 页返回 {len(items)} 条，超过预期上限 {max_expected}",
            code="LISTING_COUNT_INCONSISTENT",
            details={
                "page": page,
                "total": total,
                "rows": rows,
                "item_count": len(items),
                "max_expected": max_expected,
            },
        )
    if is_last_page and len(items) != remaining:
        raise StructureDrift(
            f"税务末页（第 {page}/{total_pages} 页）返回 {len(items)} 条，少于总数预期 {remaining} 条",
            code="LISTING_LAST_PAGE_SHORT",
            details={
                "page": page,
                "total": total,
                "rows": rows,
                "total_pages": total_pages,
                "item_count": len(items),
                "expected_last_count": remaining,
            },
        )
    seen_tax_urls: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            raise StructureDrift("税务列表条目格式异常")
        domain_meta = item.get("domainMetaList")
        if domain_meta is None:
            domain_meta = []
        if not isinstance(domain_meta, list):
            raise StructureDrift("税务列表条目元数据格式异常")
        metadata: dict[Any, Any] = {}
        for group in domain_meta:
            if not isinstance(group, dict):
                raise StructureDrift("税务列表条目元数据分组格式异常")
            result_list = group.get("resultList")
            if result_list is None:
                continue
            if not isinstance(result_list, list):
                raise StructureDrift("税务列表条目元数据结果列表格式异常")
            for part in result_list:
                if not isinstance(part, dict):
                    raise StructureDrift("税务列表条目元数据项格式异常")
                metadata[part.get("key")] = part.get("value")
        raw_url = item.get(rules.url_key, item.get("url", ""))
        if not isinstance(raw_url, str):
            raise StructureDrift("税务条目链接格式异常")
        full = raw_url.strip()
        parsed = urlsplit(full)
        if parsed.hostname == "www.chinatax.gov.cn" and parsed.path.startswith("/zcfgk/"):
            full = urlunsplit(("https", "fgk.chinatax.gov.cn", parsed.path, parsed.query, ""))
        raw_title = next((item.get(key) for key in rules.title_keys if item.get(key)), "")
        if not isinstance(raw_title, str):
            raise StructureDrift("税务条目标题格式异常")
        title = raw_title.strip()
        if not title or not full:
            raise StructureDrift("标题或链接缺失")
        key = canonical_url(full)
        if key in seen_tax_urls:
            raise StructureDrift(
                f"税务第 {page} 页内存在重复条目，禁止计入有效覆盖",
                code="LISTING_DUPLICATE_IN_PAGE",
                details={"page": page, "item_count": len(items)},
            )
        seen_tax_urls.add(key)
        date_raw = metadata.get(rules.date_key, metadata.get("writtendate"))
        num_raw = metadata.get(rules.number_key, metadata.get("writtentext"))
        type_raw = metadata.get(rules.type_key, metadata.get("typename"))
        refs.append(
            DiscoveredRef(
                source_id="chinatax",
                url=full,
                listing_title=title,
                listing_date=rule_date(date_raw if isinstance(date_raw, str) else None, rules),
                listing_date_kind="issued_date",
                document_number_hint=num_raw if isinstance(num_raw, str) else None,
                source_type_hint=type_raw if isinstance(type_raw, str) else None,
                discovered_from=url,
            )
        )
    next_page = page + 1 if page < total_pages else None
    meta = ListingPageMeta(
        source_id="chinatax",
        page=page,
        next_page=next_page,
        item_count=len(refs),
        unique_item_count=len(refs),
        total=total,
        rows=rows,
        total_pages=total_pages,
        is_empty_valid=False,
    )
    return ListingPageResult(refs=refs, next_page=next_page, meta=meta)


def extract_listing(
    rules: Rules, raw: bytes, url: str, page: int, page_size: int | None = None
) -> tuple[list[DiscoveredRef], int | None]:
    result = extract_listing_page(rules, raw, url, page, page_size)
    return result.refs, result.next_page
