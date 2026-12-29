"""定义父构建任务与一次性 Docling 文档解析任务共享的固定协议值。"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from typing import Final

from agent_contracts.knowledge.primitives import KnowledgeContractError

__all__ = [
    "DOCUMENT_PARSER_GID_V1",
    "DOCUMENT_PARSER_PENDING_SOCKET_NAME_V1",
    "DOCUMENT_PARSER_SOCKET_FILES_V1",
    "DOCUMENT_PARSER_SOCKET_NAME_V1",
    "DOCUMENT_PARSER_UID_V1",
    "DocumentParserActionV1",
]


DOCUMENT_PARSER_UID_V1: Final[int] = 10021
DOCUMENT_PARSER_GID_V1: Final[int] = 10021
DOCUMENT_PARSER_SOCKET_NAME_V1: Final[str] = "parser.sock"
DOCUMENT_PARSER_PENDING_SOCKET_NAME_V1: Final[str] = ".parser.sock.pending"
DOCUMENT_PARSER_SOCKET_FILES_V1: Final[frozenset[str]] = frozenset({
    DOCUMENT_PARSER_SOCKET_NAME_V1, DOCUMENT_PARSER_PENDING_SOCKET_NAME_V1,
})
IMAGES_NOT_INTERPRETED_V1: Final[str] = "images_not_interpreted"
TEXT_AND_MEDIA_COVERAGE_V2: Final[str] = "text_and_media/v2"
DOCUMENT_PARSER_FAILURE_CODES_V1: Final[frozenset[str]] = frozenset({
    "document_parser_authentication_failed", "document_parser_input_invalid",
    "document_parser_output_invalid", "document_parser_protocol_invalid", "document_parser_task_failed",
    "source_link_protocol_restricted", "document_scan_text_unavailable",
    "workbook_hidden_sheet_unsupported", "workbook_structure_invalid", "workbook_cell_value_invalid",
    "workbook_cell_coordinate_invalid", "workbook_shared_string_invalid", "workbook_number_format_invalid",
    "workbook_numeric_value_invalid", "workbook_cell_type_unsupported",
    "document_resource_limit_exceeded", "document_parser_timeout",
})


def validate_text_parse_completeness_v1(value: Mapping[str, object]) -> None:
    """按已读与跳过媒体核验覆盖，文字范围独立守恒。"""
    media = value.get("media_counts")
    if not isinstance(media, Mapping):
        raise KnowledgeContractError("document_parse_media_counts_invalid")
    observed_media = media.get("observed")
    if type(observed_media) is not int or observed_media < 0:
        raise KnowledgeContractError("document_parse_media_counts_invalid")
    limited = media.get("skipped") != 0
    allowed_ocr = (
        ("host_recognized",) if media.get("parsed") else ("disabled", "host_partial") if limited else ("disabled",)
    )
    if (
        value.get("status") != ("complete_with_known_limitations" if limited else "complete")
        or value.get("degradation_codes") != ([IMAGES_NOT_INTERPRETED_V1] if limited else [])
        or value.get("ocr_status") not in allowed_ocr
        or value.get("termination_reason") != "completed"
        or type(value.get("locator_reconstruction_count")) is not int
        or value.get("locator_reconstruction_count") != 0
    ):
        raise KnowledgeContractError("document_parse_text_completeness_invalid")
    fields = {"observed", "parsed", "skipped", "unsupported", "unreadable", "empty", "duplicate"}
    for kind in ("page", "part", "block", "table", "media"):
        raw_counts = value.get(f"{kind}_counts")
        if not isinstance(raw_counts, Mapping) or set(raw_counts) != fields:
            raise KnowledgeContractError("document_parse_counts_invalid")
        counts: dict[str, int] = {}
        for key in fields:
            number = raw_counts[key]
            if type(number) is not int or number < 0:
                raise KnowledgeContractError("document_parse_counts_invalid")
            counts[key] = number
        if counts["observed"] != sum(counts[key] for key in fields - {"observed"}):
            raise KnowledgeContractError("document_parse_counts_not_conserved")
        if kind == "media":
            if (
                any(counts[key] != 0 for key in ("unsupported", "unreadable", "empty", "duplicate"))
            ):
                raise KnowledgeContractError("document_parse_media_counts_invalid")
        elif any(counts[key] != 0 for key in ("skipped", "unsupported", "unreadable")):
            raise KnowledgeContractError("document_parse_text_incomplete")


class DocumentParserActionV1(StrEnum):
    """Docling 文档解析进程唯一允许执行的两种无网络动作。"""

    PDF_STRUCTURE_VERIFY = "pdf_structure_verify"
    DOCLING_PARSE = "docling_parse"
