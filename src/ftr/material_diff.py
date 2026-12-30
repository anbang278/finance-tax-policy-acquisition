"""共用业务字段比较：经 DocumentRecord 归一化提取字段，隔离纯观察字段并校验字段分类完备性。"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from ftr.models import DocumentRecord, digest

# 参与业务版本等价判断的共用业务字段（覆盖标题/类型/机构/阶段/地区/日期/主文号/效力声明/正文/附件/限制）。
BUSINESS_FIELDS: tuple[str, ...] = (
    "title",
    "document_type",
    "source_publisher",
    "issuing_authorities",
    "applicable_regions",
    "content_stage",
    "listing_date",
    "listing_date_kind",
    "issued_date",
    "published_date",
    "document_number",
    "source_status_claim",
    "body_text",
    "attachments",
    "limitations",
)

# 仅记录采集观察或任务上下文的字段：变化时保留存证，但不单独触发版本重审。
OBSERVATION_FIELDS: tuple[str, ...] = (
    "source_url",
    "listing_title",
    "categories",
    "related_urls",
    "parser_version",
    "collection_notes",
    "field_evidence",
    "date_range_status",
)

# 记录身份、原件哈希与复核状态字段：由版本标识、原件比对与复核状态机分别处理。
IDENTITY_AND_STATE_FIELDS: tuple[str, ...] = (
    "record_id",
    "source_id",
    "canonical_url",
    "body_sha256",
    "evidence_id",
    "quality_state",
)

_BUSINESS_INCLUDE = set(BUSINESS_FIELDS)
_OBSERVATION_INCLUDE = set(OBSERVATION_FIELDS)


def validate_field_partition(fields: Iterable[str] | None = None) -> None:
    """校验 DocumentRecord 所有字段均已显式归类，防止新增字段被默默排除。"""
    model_fields = set(DocumentRecord.model_fields if fields is None else fields)
    business = set(BUSINESS_FIELDS)
    observation = set(OBSERVATION_FIELDS)
    identity = set(IDENTITY_AND_STATE_FIELDS)
    overlap = (business & observation) | (business & identity) | (observation & identity)
    if overlap:
        raise ValueError(f"DocumentRecord 字段分类存在重叠: {sorted(overlap)}")
    classified = business | observation | identity
    unclassified = model_fields - classified
    if unclassified:
        raise ValueError(
            f"DocumentRecord 存在未分类的新增字段，须明确归入业务、观察或身份状态字段: {sorted(unclassified)}"
        )
    unknown = classified - model_fields
    if unknown:
        raise ValueError(f"字段分类包含 DocumentRecord 中不存在的字段: {sorted(unknown)}")


validate_field_partition()


@dataclass(frozen=True)
class MaterialDiff:
    equivalent: bool
    changed_fields: tuple[str, ...]
    changed_observation_fields: tuple[str, ...]
    field_changes: dict[str, dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "equivalent": self.equivalent,
            "changed_fields": list(self.changed_fields),
            "changed_observation_fields": list(self.changed_observation_fields),
            "field_changes": self.field_changes,
        }


def _normalize_record(record: DocumentRecord | dict[str, Any]) -> DocumentRecord:
    if isinstance(record, DocumentRecord):
        return record
    return DocumentRecord.model_validate(record)


def business_material(record: DocumentRecord | dict[str, Any]) -> dict[str, Any]:
    """经 DocumentRecord 归一化后提取共用业务字段字典，兼容缺省新字段的历史记录。"""
    return _normalize_record(record).model_dump(mode="json", include=_BUSINESS_INCLUDE)


def observation_material(record: DocumentRecord | dict[str, Any]) -> dict[str, Any]:
    """经 DocumentRecord 归一化后提取非业务观察字段，用于识别并留存纯观察变化证据。"""
    return _normalize_record(record).model_dump(mode="json", include=_OBSERVATION_INCLUDE)


def business_material_digest(record: DocumentRecord | dict[str, Any]) -> str:
    """返回共用业务字段的确定性 SHA-256 摘要。"""
    payload = business_material(record)
    return digest(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8"))


def _safe_attachment_url(value: Any) -> str | None:
    try:
        parts = urlsplit(str(value or ""))
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return None
        host = parts.hostname + (f":{parts.port}" if parts.port else "")
        return urlunsplit((parts.scheme, host, parts.path, "", ""))
    except ValueError:
        return None


def _summarize_change(field: str, before: Any, after: Any) -> dict[str, Any]:
    if field == "body_text":
        before_text = str(before or "")
        after_text = str(after or "")
        return {
            "before_sha256": digest(before_text.encode("utf-8")),
            "after_sha256": digest(after_text.encode("utf-8")),
            "before_length": len(before_text),
            "after_length": len(after_text),
        }
    if field == "attachments":
        return {
            "before_count": len(before or []),
            "after_count": len(after or []),
            "before_summary": [
                {
                    "url": _safe_attachment_url(a.get("url")),
                    "content_role": a.get("content_role"),
                    "download_state": a.get("download_state"),
                    "extraction_state": a.get("extraction_state"),
                    "evidence_id": a.get("evidence_id"),
                }
                for a in (before or [])
            ],
            "after_summary": [
                {
                    "url": _safe_attachment_url(a.get("url")),
                    "content_role": a.get("content_role"),
                    "download_state": a.get("download_state"),
                    "extraction_state": a.get("extraction_state"),
                    "evidence_id": a.get("evidence_id"),
                }
                for a in (after or [])
            ],
        }
    return {"before": before, "after": after}


def compare_materials(
    previous: DocumentRecord | dict[str, Any],
    current: DocumentRecord | dict[str, Any],
) -> MaterialDiff:
    """比较两份资料的共用业务字段与观察字段，明确返回等价结论及具体差异字段。"""
    before_biz = business_material(previous)
    after_biz = business_material(current)
    changed_fields: list[str] = []
    field_changes: dict[str, dict[str, Any]] = {}
    for field in BUSINESS_FIELDS:
        if before_biz[field] != after_biz[field]:
            changed_fields.append(field)
            field_changes[field] = _summarize_change(field, before_biz[field], after_biz[field])

    before_obs = observation_material(previous)
    after_obs = observation_material(current)
    changed_obs = tuple(
        field for field in OBSERVATION_FIELDS if before_obs[field] != after_obs[field]
    )
    return MaterialDiff(
        equivalent=not changed_fields,
        changed_fields=tuple(changed_fields),
        changed_observation_fields=changed_obs,
        field_changes=field_changes,
    )
