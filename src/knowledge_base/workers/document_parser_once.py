"""在无网络的一次性 Docling 容器中消费一个稳定 FD，并返回认证结果。

表格保留为一个完整材料节点；材料字节上限包含归属该节点的前置分隔符。
只有普通正文进入 UTF-8 码点切分，表格不以碎片或增加表计数的方式绕过上限。
"""

from __future__ import annotations

import ctypes
import hmac
import importlib.metadata
import os
import re
import socket
import stat
import struct
import sys
import time
import unicodedata
import uuid
import zipfile
from base64 import urlsafe_b64encode
from collections.abc import Iterable, Iterator, Mapping, Sized
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field
from hashlib import sha256
from itertools import chain
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Protocol, runtime_checkable
from urllib.parse import quote
from xml.etree import ElementTree

if TYPE_CHECKING or os.name == "posix":
    import fcntl
    import resource

from agent_contracts.deployment.runtime_layout import (
    CONTAINER_SECRET_ROOT_PATH,
    KNOWLEDGE_DOCUMENT_PARSER_SOCKET_ROOT_PATH,
)
from agent_contracts.foundation.document_media import BINARY_INPUT_MAX_BYTES
from agent_contracts.foundation.image import IMAGE_MAX_PIXELS
from agent_contracts.foundation.visual_index import VisualReading
from agent_contracts.knowledge.embedded_workbook import EmbeddedWorkbookOriginV1
from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    decode_canonical_json_object_v1,
)
from host_filesystem.file_identity import same_file_snapshot_v1
from knowledge_base.adapters.document_processing.docling_candidate import (
    DoclingCandidateBundleError,
    DoclingCanonicalNodeV1,
    DoclingParserResourceUsageV1,
    write_docling_candidate_bundle_v1,
)
from knowledge_base.adapters.execution._posix_scm_rights import (
    PosixScmRightsError,
    close_descriptors_v1,
    descriptor_is_close_on_exec_v1,
    receive_seqpacket_v1,
    send_seqpacket_v1,
)
from knowledge_base.adapters.execution.visual_relay import ParserPixelClient, RecognizePixels
from knowledge_base.application.import_processing.docx_links import docx_source_links_v1
from knowledge_base.application.import_processing.link_targets import static_link_target_allowed_v1
from knowledge_base.application.import_processing.ooxml_package import OfficePictureV1, OOXMLPackageV1
from knowledge_base.application.import_processing.source_links import SourceLinkV1
from knowledge_base.domain.build.build_broker import (
    IMPORT_BUILD_WORKER_GID_V1,
    IMPORT_BUILD_WORKER_UID_V1,
)
from knowledge_base.domain.build.build_input import CANONICAL_MATERIAL_MAXIMUM_BYTES_V1
from knowledge_base.domain.foundation.canonical import is_sha256_v1
from knowledge_base.domain.foundation.wire_uint64 import (
    UINT64_MAXIMUM,
    encode_positive_uint64_decimal_v1,
    parse_positive_uint64_decimal_v1,
)
from knowledge_base.domain.import_processing.diagnostics import DocumentIssueV1
from knowledge_base.domain.import_processing.document_parser import (
    DOCUMENT_PARSER_FAILURE_CODES_V1,
    DOCUMENT_PARSER_GID_V1,
    DOCUMENT_PARSER_PENDING_SOCKET_NAME_V1,
    DOCUMENT_PARSER_SOCKET_NAME_V1,
    DOCUMENT_PARSER_UID_V1,
    DocumentParserActionV1,
)
from knowledge_base.domain.import_processing.imports import ImportMediaTypeV1
from knowledge_base.workers.chart_evidence import chart_evidence
from knowledge_base.workers.docling_ooxml import docling_ooxml_view_v1
from knowledge_base.workers.document_tables import DocumentTableProjectionV1
from knowledge_base.workers.pdf_envelope import pdf_envelope_valid_v1
from knowledge_base.workers.pdf_links import pdf_source_links_v1
from knowledge_base.workers.pdf_prose import read_single_column_pdf_v1
from knowledge_base.workers.pdf_resources import prepare_empty_page_resources_v1
from knowledge_base.workers.xlsx_provenance import XlsxCellProvenanceV1, open_xlsx_cell_provenance_v1

_INPUT_SUFFIX: Final = {
    ImportMediaTypeV1.TEXT_PDF: ".pdf", ImportMediaTypeV1.DOCX: ".docx", ImportMediaTypeV1.XLSX: ".xlsx",
    ImportMediaTypeV1.PNG: ".png", ImportMediaTypeV1.JPEG: ".jpg",
}
_INPUT_FILENAMES: Final = frozenset("input" + suffix for suffix in _INPUT_SUFFIX.values())
_CONFIG_PATH: Final[Path] = Path(CONTAINER_SECRET_ROOT_PATH / "document-parser-invocation")
_CREDENTIAL_PATH: Final[Path] = Path(CONTAINER_SECRET_ROOT_PATH / "document-parser-credential")
_SOCKET_ROOT: Final[Path] = Path(KNOWLEDGE_DOCUMENT_PARSER_SOCKET_ROOT_PATH)
_SOCKET_PATH: Final[Path] = _SOCKET_ROOT / DOCUMENT_PARSER_SOCKET_NAME_V1
_WORK_ROOT: Final[Path] = Path("/work")
_MODEL_ROOT: Final[Path] = Path("/opt/lyraflock-kb/models/docling")
_CONTROL_MAXIMUM_BYTES: Final[int] = 65_536
_READ_CHUNK_BYTES: Final[int] = 1_048_576
_SOURCE_MAXIMUM_BYTES: Final[int] = 104_857_600
_CANONICAL_MAXIMUM_BYTES: Final[int] = 524_288_000
_MAXIMUM_NODES: Final[int] = 100_000
_PDF_MAXIMUM_SOURCE_OBJECTS: Final[int] = 1_000_000
_OOXML_MAXIMUM_RELATIONSHIPS: Final[int] = 10_000
_CANONICAL_CONTROL_CHARACTER_PATTERN: Final[re.Pattern[str]] = re.compile(r"[\x00-\x08\x0b-\x1f]")
_DIGEST_PREFIX: Final[str] = "sha256:"
_REQUEST_HMAC_DOMAIN: Final[bytes] = b"lyraflock-kb-document-parser-request-v1\x00"
_RESPONSE_HMAC_DOMAIN: Final[bytes] = b"lyraflock-kb-document-parser-response-v1\x00"
_RESOURCE = resource if os.name == "posix" else None
_CONFIG_FIELDS: Final[frozenset[str]] = frozenset({"action_code", "schema_version", "task_ref"})
_REQUEST_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "action_code",
        "arguments",
        "credential_proof",
        "deadline_boottime_ns",
        "schema_version",
        "sequence",
        "started_boottime_ns",
        "task_ref",
    }
)
_DOCLING_ARGUMENT_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "archive_maximum_expanded_bytes",
        "archive_maximum_expansion_ratio",
        "archive_maximum_members",
        "canonical_output_maximum_bytes",
        "container_inventory_digest",
        "file_timeout_seconds",
        "input_digest",
        "input_size_bytes",
        "media_type",
        "ocr_enabled",
        "parser_identity_digest",
        "parser_policy_digest",
        "pdf_maximum_pages",
        "plugins_enabled",
        "probe_inventory_digest",
        "runtime_download_enabled",
        "source_object_ref",
        "xlsx_maximum_nonempty_cells",
        "xlsx_maximum_sheets",
    }
)
_PDF_STRUCTURE_ARGUMENT_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "attempt_recovery",
        "input_digest",
        "input_size_bytes",
        "pdf_maximum_pages",
        "pdf_structure_runtime_identity_digest",
    }
)


class DocumentParserRuntimeFailure(RuntimeError):
    """一次性容器无法证明请求、输入或处理结果满足固定协议。"""

    def __init__(self, failure_code: str, *, issue: DocumentIssueV1 | None = None) -> None:
        """保存一次性解析器返回给父进程的稳定失败码。

        参数:
            failure_code（str）表示认证、协议、输入、处理或输出的稳定分类。
        """

        super().__init__(failure_code)
        self.failure_code = failure_code
        self.issue = issue


@dataclass(frozen=True, slots=True)
class _InvocationV1:
    task_ref: str
    action: DocumentParserActionV1
    credential: bytes = field(repr=False)


@runtime_checkable
class _PikePdfDictionaryV1(Protocol):
    """描述 pikepdf 字典遍历所需的两个真实运行时成员。"""

    def keys(self) -> Iterable[object]:
        """返回当前字典的键视图。"""

    def __getitem__(self, key: object) -> object:
        """按 pikepdf 键读取关联对象。"""


@runtime_checkable
class _DoclingConverterV1(Protocol):
    """描述锁定 Docling 转换器唯一被调用的入口。"""

    def convert(self, input_path: object, *, raises_on_error: bool) -> object:
        """转换本地输入且由调用方检查结果状态。"""


@runtime_checkable
class _DoclingDocumentV1(Protocol):
    """描述规范节点与计数共用的 Docling 结构遍历入口。"""

    def iterate_items(self) -> Iterable[object]:
        """按文档顺序返回 Docling 项。"""


@runtime_checkable
class _PdfiumPageV1(Protocol):
    """只暴露源页对象句柄与释放，不渲染页面或读取图片像素。"""

    raw: object

    def close(self) -> None:
        """释放当前源页及其拥有的页面对象。"""


@runtime_checkable
class _PdfiumDocumentV1(Protocol):
    """源媒体盘点所需的锁定 PDFium 文档接口。"""

    def __len__(self) -> int:
        """返回原 PDF 的页数。"""

    def __getitem__(self, index: int) -> _PdfiumPageV1:
        """打开当前源页，调用方须及时释放。"""

    def close(self) -> None:
        """释放文档和剩余原生句柄。"""


def main() -> int:
    """只处理一次请求；任何未知错误仅返回稳定失败码并退出。

    返回:
        int: 单次请求或自检成功返回零，受控处理失败返回一，入口参数非法返回二。
    """

    if sys.argv[1:] == ["--self-test", "parser"]:
        try:
            result = _self_test(sys.argv[2])
        except (DocumentParserRuntimeFailure, ImportError, OSError):
            return 1
        sys.stdout.buffer.write(canonical_json_bytes_v1(result) + b"\n")
        return 0
    if sys.argv[1:]:
        return 2
    try:
        invocation = _load_invocation()
        _serve_once(invocation)
    except Exception:
        return 1
    return 0


def _self_test(worker_kind: str) -> Mapping[str, object]:
    """构建期核验 slim distribution、headless 原生导入和 PDF 运行包。

    参数:
        worker_kind（str）表示固定的一次性解析任务种类。

    返回:
        Mapping[str, object]: 保持现有自检字段；docling_version 来自实际提供同名模块的 slim 包。
    """

    if worker_kind == "parser":
        import pikepdf
        import pypdfium2
        from docling import document_converter

        # cv2 的导入名并不区分 GUI/headless；核实实际安装的是候选要求的 headless distribution。
        importlib.metadata.version("opencv-python-headless")
        from cv2 import __version__ as cv2_version

        if not cv2_version or document_converter is None or pikepdf is None or pypdfium2 is None:
            raise DocumentParserRuntimeFailure("document_parser_runtime_unavailable")
        return {
            "schema_version": 1,
            "worker_kind": "parser",
            "docling_version": importlib.metadata.version("docling-slim"),
            "pypdfium2_version": importlib.metadata.version("pypdfium2"),
            "pikepdf_version": importlib.metadata.version("pikepdf"),
        }
    raise DocumentParserRuntimeFailure("document_parser_kind_invalid")


def _serve_once(invocation: _InvocationV1) -> None:
    """原子发布已监听的任务 socket，认证唯一父进程并消费恰好一个 FD。"""

    _require_runtime_identity(invocation.action)
    _require_socket_directory(_SOCKET_ROOT)
    _require_private_directory(_WORK_ROOT)
    socket_path = _SOCKET_PATH
    pending_socket = socket_path.with_name(DOCUMENT_PARSER_PENDING_SOCKET_NAME_V1)
    if any(path.exists() or path.is_symlink() for path in (socket_path, pending_socket)):
        raise DocumentParserRuntimeFailure("document_parser_socket_exists")
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    connection: socket.socket | None = None
    received_descriptor: int | None = None
    output_descriptor: int | None = None
    try:
        # 专属进程在单线程启动阶段固定创建权限；即使在 bind 后中断，宿主也能按原身份清理。
        original_umask = os.umask(0o117)
        try:
            listener.bind(os.fspath(pending_socket))
        finally:
            os.umask(original_umask)
        listener.listen(1)
        # 目录只允许当前解析器 UID 写入。最终名称出现即表示权限与监听均已就绪，
        # 父进程仍独立核对 socket 身份、SO_PEERCRED 和 HMAC，不把存在性当作认证。
        pending_socket.rename(socket_path)
        connection, _address = listener.accept()
        _require_parent_peer(connection)
        request_bytes, received_descriptor = _receive_request(connection)
        request = _verify_request(request_bytes, invocation=invocation)
        arguments = _mapping(request["arguments"], field_name="arguments")
        # 认证边界已经把规范 wire 文本解码为正 uint64；后续执行消费内部整数。
        started_ns = request["started_boottime_ns"]
        deadline_ns = request["deadline_boottime_ns"]
        if type(started_ns) is not int:
            raise DocumentParserRuntimeFailure("started_boottime_ns_invalid")
        if type(deadline_ns) is not int:
            raise DocumentParserRuntimeFailure("deadline_boottime_ns_invalid")
        try:
            result, output_path = _execute(
                invocation=invocation,
                arguments=arguments,
                descriptor=received_descriptor,
                deadline_ns=deadline_ns,
                recognize=ParserPixelClient(
                    connection, invocation.credential, invocation.task_ref,
                    _require_digest(arguments["input_digest"], field_name="input_digest"),
                    lambda: _remaining_seconds(deadline_ns),
                ).recognize,
            )
            if output_path is not None:
                output_descriptor = _seal_parser_output_v1(
                    output_path,
                    result=result,
                    deadline_ns=deadline_ns,
                )
            response = _response(
                invocation=invocation,
                request_digest=_digest(request_bytes),
                result=result,
                failure_code=None,
                started_ns=started_ns,
                deadline_ns=deadline_ns,
            )
        except DocumentParserRuntimeFailure as error:
            close_descriptors_v1(() if output_descriptor is None else (output_descriptor,))
            output_descriptor = None
            response = _response(
                invocation=invocation,
                request_digest=_digest(request_bytes),
                result={},
                failure_code=error.issue.reason_code if error.issue is not None else _stable_failure_code_v1(
                    error.failure_code,
                ),
                issue=error.issue,
                started_ns=started_ns,
                deadline_ns=deadline_ns,
            )
        connection.settimeout(_remaining_seconds(deadline_ns))
        _send_response(connection, response, output_descriptor=output_descriptor)
    finally:
        if output_descriptor is not None:
            os.close(output_descriptor)
        if received_descriptor is not None:
            os.close(received_descriptor)
        if connection is not None:
            connection.close()
        listener.close()
        with suppress(OSError):
            socket_path.unlink()
        with suppress(OSError):
            pending_socket.unlink()
        _clean_exact_work_files()


def _execute(
    *,
    invocation: _InvocationV1,
    arguments: Mapping[str, object],
    descriptor: int,
    deadline_ns: int,
    recognize: RecognizePixels | None = None,
) -> tuple[Mapping[str, object], Path | None]:
    """先复制并核对完整输入，再调用动作固定的唯一工具链。"""

    expected_size = _uint(arguments.get("input_size_bytes"), field_name="input_size_bytes", minimum=1)
    expected_digest = _require_digest(arguments.get("input_digest"), field_name="input_digest")
    maximum = _SOURCE_MAXIMUM_BYTES
    suffix = ".bin"
    if invocation.action is DocumentParserActionV1.PDF_STRUCTURE_VERIFY:
        _require_exact_fields(
            arguments,
            _PDF_STRUCTURE_ARGUMENT_FIELDS,
            field_name="PDF structure arguments",
        )
        suffix = ".pdf"
    elif invocation.action is DocumentParserActionV1.DOCLING_PARSE:
        _require_exact_fields(arguments, _DOCLING_ARGUMENT_FIELDS, field_name="Docling arguments")
        media_type = _media_type(arguments["media_type"])
        suffix = _INPUT_SUFFIX[media_type]
    else:
        raise DocumentParserRuntimeFailure("document_parser_action_invalid")
    if expected_size > maximum:
        raise DocumentParserRuntimeFailure("document_parser_input_limit_exceeded")
    input_path = _WORK_ROOT / f"input{suffix}"
    actual_digest, actual_size = _copy_input_descriptor(
        descriptor=descriptor,
        destination=input_path,
        expected_size=expected_size,
        deadline_ns=deadline_ns,
    )
    if actual_size != expected_size or not hmac.compare_digest(actual_digest, expected_digest):
        raise DocumentParserRuntimeFailure("document_parser_input_identity_mismatch")
    if invocation.action is DocumentParserActionV1.PDF_STRUCTURE_VERIFY:
        return _run_pikepdf_structure(
            input_path=input_path,
            arguments=arguments,
            deadline_ns=deadline_ns,
        ), None
    if invocation.action is DocumentParserActionV1.DOCLING_PARSE:
        output_path = _WORK_ROOT / "candidate.tar"
        result = _run_docling(
            input_path=input_path,
            output_path=output_path,
            arguments=arguments,
            deadline_ns=deadline_ns,
            recognize=recognize,
        )
        return result, output_path
    raise DocumentParserRuntimeFailure("document_parser_action_invalid")


def _run_pikepdf_structure(
    *,
    input_path: Path,
    arguments: Mapping[str, object],
    deadline_ns: int,
) -> Mapping[str, object]:
    """使用 Docling 镜像内的 pikepdf 对象模型深检 PDF 结构。"""

    if arguments["attempt_recovery"] is not False or arguments["pdf_maximum_pages"] != 2_000:
        raise DocumentParserRuntimeFailure("pdf_structure_policy_mismatch")
    _require_digest(
        arguments["pdf_structure_runtime_identity_digest"],
        field_name="pdf_structure_runtime_identity_digest",
    )
    _remaining_seconds(deadline_ns)
    try:
        import pikepdf

        open_pdf = pikepdf.open
        password_error = pikepdf.PasswordError
        pdf_error = pikepdf.PdfError
        dictionary_type = pikepdf.Dictionary
        array_type = pikepdf.Array
        stream_type = pikepdf.Stream
        name_type = pikepdf.Name
    except (AttributeError, ImportError) as error:
        raise DocumentParserRuntimeFailure("pdf_structure_runtime_unavailable") from error
    if not all(isinstance(value, type) for value in (password_error, pdf_error, dictionary_type, array_type)):
        raise DocumentParserRuntimeFailure("pdf_structure_runtime_unavailable")
    try:
        with open_pdf(
            os.fspath(input_path),
            attempt_recovery=False,
            suppress_warnings=True,
            inherit_page_attributes=False,
        ) as pdf:
            _remaining_seconds(deadline_ns)
            if getattr(pdf, "is_encrypted", False) is True:
                return _pdf_structure_result(
                    arguments=arguments,
                    parse_exit_code=None,
                    page_count=0,
                    encrypted=True,
                    structure_valid=False,
                    active_content=False,
                    embedded_content=False,
                    object_inventory_digest=None,
                )
            resources_valid = prepare_empty_page_resources_v1(
                pdf, check_deadline=lambda: _remaining_seconds(deadline_ns),
                maximum_objects=_PDF_MAXIMUM_SOURCE_OBJECTS,
            )
            pages = getattr(pdf, "pages", None)
            objects = getattr(pdf, "objects", None)
            syntax_check = getattr(pdf, "check_pdf_syntax", None)
            if not isinstance(pages, Sized) or not isinstance(objects, Iterable) or not callable(syntax_check):
                raise DocumentParserRuntimeFailure("pdf_structure_state_unverifiable")
            page_count = len(pages)
            if not 0 < page_count <= 2_000:
                return _pdf_structure_result(
                    arguments=arguments,
                    parse_exit_code=2,
                    page_count=page_count,
                    encrypted=False,
                    structure_valid=False,
                    active_content=False,
                    embedded_content=False,
                    object_inventory_digest=None,
                )
            warnings = syntax_check()
            if not isinstance(warnings, list) or any(not isinstance(value, str) for value in warnings):
                raise DocumentParserRuntimeFailure("pdf_structure_state_unverifiable")
            if not resources_valid or warnings or not pdf_envelope_valid_v1(pdf, input_path):
                return _pdf_structure_result(
                    arguments=arguments,
                    parse_exit_code=2,
                    page_count=page_count,
                    encrypted=False,
                    structure_valid=False,
                    active_content=False,
                    embedded_content=False,
                    object_inventory_digest=None,
                )
            active, embedded, object_count, markers = _inspect_pikepdf_objects(
                objects,
                dictionary_type=dictionary_type,
                array_type=array_type,
                stream_type=stream_type,
                name_type=name_type,
                deadline_ns=deadline_ns,
            )
            attachments = getattr(pdf, "attachments", None)
            if attachments is not None:
                try:
                    embedded = embedded or len(attachments) > 0
                except (TypeError, ValueError):
                    raise DocumentParserRuntimeFailure("pdf_structure_object_inventory_unverifiable") from None
            inventory_digest = _digest(
                canonical_json_bytes_v1(
                    {
                        "input_digest": arguments["input_digest"],
                        "object_count": object_count,
                        "page_count": page_count,
                        "security_name_markers": markers,
                    }
                )
            )
            return _pdf_structure_result(
                arguments=arguments,
                parse_exit_code=0,
                page_count=page_count,
                encrypted=False,
                structure_valid=True,
                active_content=active,
                embedded_content=embedded,
                object_inventory_digest=inventory_digest,
                object_count=object_count,
            )
    except DocumentParserRuntimeFailure:
        raise
    except Exception as error:
        if isinstance(error, password_error):
            return _pdf_structure_result(
                arguments=arguments,
                parse_exit_code=None,
                page_count=0,
                encrypted=True,
                structure_valid=False,
                active_content=False,
                embedded_content=False,
                object_inventory_digest=None,
            )
        if isinstance(error, pdf_error):
            return _pdf_structure_result(
                arguments=arguments,
                parse_exit_code=2,
                page_count=0,
                encrypted=False,
                structure_valid=False,
                active_content=False,
                embedded_content=False,
                object_inventory_digest=None,
            )
        raise DocumentParserRuntimeFailure("pdf_structure_state_unverifiable") from error


def _inspect_pikepdf_objects(
    roots: Iterable[object],
    *,
    dictionary_type: type[object],
    array_type: type[object],
    stream_type: type[object],
    name_type: type[object],
    deadline_ns: int,
) -> tuple[bool, bool, int, list[str]]:
    """按真实 PDF 类型和字典职责检查能力；普通字符串及无关 Name 不构成动作。"""
    action_names = {"/JavaScript", "/Launch", "/SubmitForm", "/ImportData", "/GoToR", "/GoToE",
                    "/Rendition", "/Sound", "/Movie"}
    embedded_names = {"/EF", "/EmbeddedFile", "/EmbeddedFiles", "/Filespec", "/AF"}
    active_names = action_names | {"/AA", "/XFA", "/RichMedia", "/URI"}
    stack: list[tuple[object, str]] = [(item, "") for item in roots]
    visited: set[tuple[object, str]] = set()
    # 保留已遍历的直接对象，避免 Python 包装对象回收后 id 被另一对象复用。
    retained: list[object] = []
    markers: set[str] = set()
    object_count = 0
    while stack:
        if object_count % 1_024 == 0:
            _remaining_seconds(deadline_ns)
        value, role = stack.pop()
        indirect = getattr(value, "objgen", (0, 0))
        identity = indirect if isinstance(indirect, tuple) and indirect != (0, 0) else id(value)
        visit = (identity, role)
        if visit in visited:
            continue
        visited.add(visit)
        retained.append(value)
        object_count += 1
        if object_count > _PDF_MAXIMUM_SOURCE_OBJECTS:
            raise DocumentParserRuntimeFailure("pdf_structure_object_inventory_limit_exceeded")
        if isinstance(value, dictionary_type | stream_type):
            if not isinstance(value, _PikePdfDictionaryV1):
                raise DocumentParserRuntimeFailure("pdf_structure_object_inventory_unverifiable")
            try:
                keys = tuple(value.keys())
                entries = {str(key): value[key] for key in keys}
                subtype = entries.get("/S")
                kind = entries.get("/Type")
                annotation = entries.get("/Subtype")
                action_dictionary = kind is None or (isinstance(kind, name_type) and str(kind) == "/Action")
                if action_dictionary and isinstance(subtype, name_type) and str(subtype) in action_names:
                    markers.add(str(subtype))
                if action_dictionary and isinstance(subtype, name_type) and str(subtype) == "/URI":
                    uri = entries.get("/URI")
                    if not static_link_target_allowed_v1(str(uri)):
                        markers.add("/URI")
                if isinstance(kind, name_type) and str(kind) in {"/Filespec", "/EmbeddedFile"}:
                    markers.add(str(kind))
                if isinstance(annotation, name_type) and str(annotation) in {"/RichMedia", "/Movie", "/Sound"}:
                    markers.add(str(annotation))
                for key, child in entries.items():
                    if key in {"/AA", "/XFA", "/EF", "/AF"} and isinstance(
                        child, dictionary_type | array_type | stream_type,
                    ):
                        markers.add(key)
                    if role == "names" and key in {"/JavaScript", "/EmbeddedFiles"}:
                        markers.add(key)
                    child_role = "names" if key == "/Names" and str(kind) == "/Catalog" else ""
                    stack.append((child, child_role))
            except (KeyError, RuntimeError, TypeError, ValueError) as error:
                raise DocumentParserRuntimeFailure("pdf_structure_object_inventory_unverifiable") from error
        elif isinstance(value, array_type):
            if not isinstance(value, Iterable):
                raise DocumentParserRuntimeFailure("pdf_structure_object_inventory_unverifiable")
            stack.extend((child, "") for child in value)
    if object_count == 0:
        raise DocumentParserRuntimeFailure("pdf_structure_object_inventory_unverifiable")
    return bool(markers & active_names), bool(markers & embedded_names), object_count, sorted(markers)


def _pdf_structure_result(
    *,
    arguments: Mapping[str, object],
    parse_exit_code: int | None,
    page_count: int,
    encrypted: bool,
    structure_valid: bool,
    active_content: bool,
    embedded_content: bool,
    object_inventory_digest: str | None,
    object_count: int = 0,
) -> Mapping[str, object]:
    """只返回父进程可重新推导关系的最小 PDF 结构事实。"""

    if (type(page_count) is not int or not 0 <= page_count <= (1 << 53) - 1
            or (structure_valid and not 0 < page_count <= 2_000)):
        raise DocumentParserRuntimeFailure("document_parser_input_invalid")

    return {
        "active_content": active_content,
        "embedded_content": embedded_content,
        "encrypted": encrypted,
        "input_digest": arguments["input_digest"],
        "input_size_bytes": arguments["input_size_bytes"],
        "page_count": page_count,
        "pdf_structure_parse_exit_code": parse_exit_code,
        "pdf_structure_runtime_identity_digest": arguments["pdf_structure_runtime_identity_digest"],
        "pdf_structure_object_count": object_count,
        "pdf_structure_object_inventory_digest": object_inventory_digest,
        "state": "checked",
        "structure_valid": structure_valid,
    }


def _run_docling(
    *,
    input_path: Path,
    output_path: Path,
    arguments: Mapping[str, object],
    deadline_ns: int,
    recognize: RecognizePixels | None = None,
) -> Mapping[str, object]:
    """在离线解析器生成可定位的正文、原生图表和像素识别节点。"""

    _require_docling_policy(arguments)
    if _RESOURCE is None:
        raise DocumentParserRuntimeFailure("docling_runtime_unavailable")
    media_type = _media_type(arguments["media_type"])
    started_ns = time.monotonic_ns()
    started_cpu_ns = time.process_time_ns()
    before_usage = _RESOURCE.getrusage(_RESOURCE.RUSAGE_SELF)
    context = ExitStack()
    try:
        package = (OOXMLPackageV1(
            context.enter_context(zipfile.ZipFile(input_path)),
            check_deadline=lambda: _remaining_seconds(deadline_ns),
        )
                   if media_type.is_ooxml else None)
        pdf_images: list[int] = []
        part_count, sheet_count, nonempty_cells, relationships, container_media_count = _container_counts(
            input_path,
            media_type=media_type,
            deadline_ns=deadline_ns,
            package=package, pdf_images=pdf_images,
        )
        pictures = tuple(
            picture
            for part in package.displayed_parts(workbook=media_type is ImportMediaTypeV1.XLSX)
            for picture in package.pictures(part)
        ) if package is not None else ()
        # 每个展示位置独立计数；未引用及子包媒体仍保留在原清单中。
        if package is not None:
            types = package.content_types()
            container_media_count += len(pictures) - sum(
                types.effective(target).casefold().startswith("image/") for target in {p.target for p in pictures}
            )
        native_tables = media_type is ImportMediaTypeV1.XLSX or bool(
            package is not None and media_type is ImportMediaTypeV1.DOCX
            and any(ref.source_part not in package.chart_parts() for ref in package.embedded_workbooks())
        )
        _remaining_seconds(deadline_ns)
        prose = (read_single_column_pdf_v1(input_path, lambda: _remaining_seconds(deadline_ns))
                 if media_type is ImportMediaTypeV1.TEXT_PDF and container_media_count == 0 else None)
        nodes: Iterator[DoclingCanonicalNodeV1]
        if media_type.is_image:
            page_count, table_count, media_count = 1, 0, 1
            nodes = _image_metadata_nodes(input_path, media_type, recognize)
        elif recognize and any(pdf_images) and _image_only_pdf(input_path):
            page_count, table_count, media_count = len(pdf_images), 0, container_media_count
            nodes = _pdf_visual_nodes(input_path, pdf_images, recognize, scans_only=True)
        elif prose is not None:
            page_count, table_count, media_count = len(prose), 0, 0
            nodes = (
                DoclingCanonicalNodeV1("prose", ("document", "pdf-page", str(index), f"text-{part:06d}"), chunk)
                for index, page_text in enumerate(prose, 1)
                for part, chunk in enumerate(_split_utf8_materials(_normalize_canonical_text(page_text)), 1)
            )
        else:
            conversion = _convert_with_docling(
                input_path=input_path, media_type=media_type, package=package, deadline_ns=deadline_ns,
            )
            document = getattr(conversion, "document", None)
            status = getattr(conversion, "status", None)
            if getattr(status, "name", None) != "SUCCESS" or document is None:
                raise DocumentParserRuntimeFailure("docling_parse_unverifiable")
            page_count = _page_count(conversion, media_type=media_type)
            table_count, media_count = _document_kind_counts(document)
            # PDF 源页对象及 OOXML 原媒体清单独立于布局识别，不能把模型漏检图片误写为零。
            media_count = max(media_count, container_media_count)
            visual_nodes: Iterable[DoclingCanonicalNodeV1] = ()
            if recognize and container_media_count:
                if media_type is ImportMediaTypeV1.TEXT_PDF:
                    visual_nodes = _pdf_visual_nodes(input_path, pdf_images, recognize)
                elif package is not None:
                    visual_nodes = _office_visual_nodes(package, pictures, recognize,
                        worksheets={sheet.part: sheet.name for sheet in package.workbook_sheets()}
                        if media_type is ImportMediaTypeV1.XLSX else {})
            nodes = _iter_docling_nodes(
                document,
                visual_nodes=visual_nodes,
                source_path=input_path,
                media_type=media_type,
                package=package,
                deadline_ns=deadline_ns,
            )
        _remaining_seconds(deadline_ns)

        def observe_resource_usage_after_payload_write() -> DoclingParserResourceUsageV1:
            """在 writer 落盘全部可变体积归档成员后采样一次任务资源。"""

            _remaining_seconds(deadline_ns)
            elapsed_ms = max(0, (time.monotonic_ns() - started_ns) // 1_000_000)
            cpu_time_ms = max(0, (time.process_time_ns() - started_cpu_ns) // 1_000_000)
            after_usage = _RESOURCE.getrusage(_RESOURCE.RUSAGE_SELF)
            return DoclingParserResourceUsageV1(
                cpu_time_ms=cpu_time_ms,
                elapsed_ms=elapsed_ms,
                peak_rss_bytes=_peak_rss_bytes(max(before_usage.ru_maxrss, after_usage.ru_maxrss)),
                peak_temp_bytes=_docling_working_set_file_bytes_v1(
                    work_root=_WORK_ROOT,
                    input_path=input_path,
                    output_path=output_path,
                ),
            )

        bundle = write_docling_candidate_bundle_v1(
            output_path=output_path,
            source_object_ref=_require_uuidv7(arguments["source_object_ref"], field_name="source_object_ref"),
            input_digest=_require_digest(arguments["input_digest"], field_name="input_digest"),
            media_type=media_type,
            probe_inventory_digest=_require_digest(
                arguments["probe_inventory_digest"],
                field_name="probe_inventory_digest",
            ),
            container_inventory_digest=_optional_digest(
                arguments["container_inventory_digest"],
                field_name="container_inventory_digest",
            ),
            parser_identity_digest=_require_digest(
                arguments["parser_identity_digest"],
                field_name="parser_identity_digest",
            ),
            parser_policy_digest=_require_digest(
                arguments["parser_policy_digest"],
                field_name="parser_policy_digest",
            ),
            nodes=nodes,
            page_count=page_count,
            part_count=part_count,
            media_count=media_count,
            resource_usage_observer=observe_resource_usage_after_payload_write,
        )
    except DocumentParserRuntimeFailure as error:
        if error.issue is None:
            error.issue = _parse_issue(error.failure_code)
        raise
    except KnowledgeContractError as error:
        issue = _parse_issue(str(error))
        raise DocumentParserRuntimeFailure(issue.reason_code, issue=issue) from error
    except DoclingCandidateBundleError as error:
        raise DocumentParserRuntimeFailure("docling_candidate_unverifiable") from error
    except Exception as error:
        raise DocumentParserRuntimeFailure("docling_parse_unverifiable") from error
    finally:
        context.close()
    _remaining_seconds(deadline_ns)
    canonical_tables = _uint(bundle["table_count"], field_name="table_count")
    # 原生 XLSX 及 Word 的直接嵌入表格均可补齐坐标行组，仍须覆盖 Docling 已识别的全部表格。
    if canonical_tables < table_count or (not native_tables and canonical_tables != table_count):
        raise DocumentParserRuntimeFailure("docling_table_inventory_mismatch")
    return {
        "block_count": bundle["block_count"],
        "input_digest": arguments["input_digest"],
        "media_count": bundle["media_count"],
        "media_type": media_type.value,
        "nonempty_cell_count": nonempty_cells,
        "output_digest": bundle["output_digest"],
        "output_size_bytes": bundle["output_size_bytes"],
        "page_count": page_count,
        "parser_identity_digest": arguments["parser_identity_digest"],
        "parser_policy_digest": arguments["parser_policy_digest"],
        "part_count": part_count,
        "relationship_count": relationships,
        "sheet_count": sheet_count,
        "state": "candidate_ready",
        "table_count": bundle["table_count"],
    }


def _convert_with_docling(
    *, input_path: Path, media_type: ImportMediaTypeV1,
    package: OOXMLPackageV1 | None = None, deadline_ns: int | None = None,
) -> object:
    """从固定工作镜像载入 Docling；主应用环境不携带解析依赖。"""

    try:
        from docling.datamodel.base_models import DocumentStream, InputFormat
        from docling.datamodel.pipeline_options import PdfPipelineOptions
        from docling.document_converter import DocumentConverter, PdfFormatOption

        selected_format = {
            ImportMediaTypeV1.TEXT_PDF: InputFormat.PDF,
            ImportMediaTypeV1.DOCX: InputFormat.DOCX,
            ImportMediaTypeV1.XLSX: InputFormat.XLSX,
        }[media_type]
        format_options: dict[object, object] = {}
        if media_type is ImportMediaTypeV1.TEXT_PDF:
            pipeline_options = PdfPipelineOptions()
            _set_required_option(pipeline_options, "do_ocr", False)
            _set_required_option(pipeline_options, "do_table_structure", True)
            _set_required_option(pipeline_options, "artifacts_path", _MODEL_ROOT)
            if hasattr(pipeline_options, "enable_remote_services"):
                _set_required_option(pipeline_options, "enable_remote_services", False)
            if hasattr(pipeline_options, "allow_external_plugins"):
                _set_required_option(pipeline_options, "allow_external_plugins", False)
            pdf_option = PdfFormatOption(
                pipeline_options=pipeline_options,
            )
            format_options[selected_format] = pdf_option
        converter = DocumentConverter(
            allowed_formats=[selected_format],
            format_options=format_options,
        )
        if not isinstance(converter, _DoclingConverterV1):
            raise DocumentParserRuntimeFailure("docling_runtime_unavailable")
        if package is None:
            return converter.convert(input_path, raises_on_error=False)
        view = docling_ooxml_view_v1(
            package, check_deadline=lambda: _remaining_seconds(deadline_ns) if deadline_ns is not None else None,
        )
        if view is None:
            return converter.convert(input_path, raises_on_error=False)
        try:
            return converter.convert(DocumentStream(name=input_path.name, stream=view), raises_on_error=False)
        finally:
            view.close()
    except DocumentParserRuntimeFailure:
        raise
    except Exception as error:
        raise DocumentParserRuntimeFailure("docling_runtime_unavailable") from error


def _set_required_option(target: object, name: str, value: object) -> None:
    if not hasattr(target, name):
        raise DocumentParserRuntimeFailure("docling_locked_option_unavailable")
    setattr(target, name, value)
    if getattr(target, name) != value:
        raise DocumentParserRuntimeFailure("docling_locked_option_unavailable")


def _iter_docling_nodes(
    document: object, *, source_path: Path | None = None, media_type: ImportMediaTypeV1 | None = None,
    package: OOXMLPackageV1 | None = None, deadline_ns: int | None = None,
    visual_nodes: Iterable[DoclingCanonicalNodeV1] = (),
) -> Iterator[DoclingCanonicalNodeV1]:
    """复用当前包结构输出正文、原格及独立链接节点，跨进程仍以原件身份重新核对。"""
    with ExitStack() as context:
        provenance: XlsxCellProvenanceV1 | None = None
        links: Iterable[SourceLinkV1] = ()
        if source_path is not None:
            if media_type is ImportMediaTypeV1.XLSX:
                provenance = (XlsxCellProvenanceV1(package.archive, package=package) if package is not None
                              else context.enter_context(open_xlsx_cell_provenance_v1(source_path)))
                links = provenance.source_links()
            elif media_type is ImportMediaTypeV1.DOCX:
                if package is None:
                    package = OOXMLPackageV1(context.enter_context(zipfile.ZipFile(source_path)))
                links = docx_source_links_v1(package)
            elif media_type is ImportMediaTypeV1.TEXT_PDF:
                if deadline_ns is None:
                    raise DocumentParserRuntimeFailure("docling_deadline_missing")
                links = pdf_source_links_v1(source_path, check_deadline=lambda: _remaining_seconds(deadline_ns))
        additional = (
            _embedded_workbook_nodes(package)
            if media_type is ImportMediaTypeV1.DOCX and package is not None else ()
        )
        if package is not None:
            worksheets = ({sheet.part: sheet.name for sheet in package.workbook_sheets() if sheet.visible}
                          if media_type is ImportMediaTypeV1.XLSX else {})
            chart_groups = (((package.displayed_charts(part), sheet) for part, sheet in worksheets.items())
                            if worksheets else ((None, None),))
            chart_nodes = (
                DoclingCanonicalNodeV1("prose", ("document", "chart", *item.part.split("/"),
                    f"series-{item.series}", f"point-{n}", *_worksheet_path(sheet)), chunk)
                for parts, sheet in chart_groups
                for n, item in enumerate(chart_evidence(package, provenance, parts=parts), 1)
                for chunk in _split_utf8_materials(_normalize_canonical_text(item.text))
            )
            captions = (
                DoclingCanonicalNodeV1("prose",
                    (*_office_picture_path(picture, worksheets.get(part)), "author-caption"), chunk)
                for part in package.displayed_parts(workbook=media_type is ImportMediaTypeV1.XLSX)
                for picture in package.pictures(part) if picture.caption
                for chunk in _split_utf8_materials(_normalize_canonical_text(picture.caption))
            )
            additional = chain(additional, chart_nodes, captions)
        pages = getattr(document, "pages", None) if media_type is ImportMediaTypeV1.TEXT_PDF else None
        yield from _iter_docling_nodes_with_provenance(
            document, provenance=provenance, links=links, additional_nodes=chain(additional, visual_nodes),
            pdf_pages=pages if isinstance(pages, Mapping) else None,
        )


def _embedded_workbook_nodes(package: OOXMLPackageV1) -> Iterator[DoclingCanonicalNodeV1]:
    """标准子包直接复用 XLSX 原格读取；同一目标只解析一次，继承原 Word 的资料生命周期。"""
    seen: set[str] = set()
    for reference in package.embedded_workbooks():
        if reference.source_part in package.chart_parts() or reference.part in seen:
            continue
        seen.add(reference.part)
        with _embedded_parse_scope(reference.part), package.open_embedded_workbook(reference.part) as child:
            provenance = XlsxCellProvenanceV1(child.archive, package=child)
            for ordinal, payload in enumerate(provenance.uncovered_table_materials(
                maximum_bytes=CANONICAL_MATERIAL_MAXIMUM_BYTES_V1,
            ), 1):
                origin = EmbeddedWorkbookOriginV1.from_table(
                    payload.decode("utf-8"), source_part=reference.source_part,
                    relationship_ref=reference.relationship_ref, reference_ordinal=reference.reference_ordinal,
                    part=reference.part,
                )
                yield DoclingCanonicalNodeV1(
                    material_kind="table", node_path=("document", f"embedded-{len(seen)}", f"table-{ordinal}"),
                    canonical_utf8=payload, embedded_workbook=origin,
                )
            for link in provenance.source_links():
                located = SourceLinkV1(
                    link.file_format, link.display_text, link.target,
                    (("embedded_workbook", reference.part), ("word_part", reference.source_part),
                     ("word_reference", str(reference.reference_ordinal)), *link.location), link.limitation,
                )
                for chunk in _split_utf8_materials(_normalize_canonical_text(located.text())):
                    yield DoclingCanonicalNodeV1("prose", located.node_path, chunk)


def _parse_issue(code: str, *, part: str | None = None) -> DocumentIssueV1:
    """内部固定代码映射到有界用户诊断，不拼入异常对象的消息或路径。"""
    if code in DOCUMENT_PARSER_FAILURE_CODES_V1:
        reason = code
    elif "limit" in code or code in {"xlsx_cell_count_invalid", "xlsx_uncovered_row_limit"}:
        reason = "document_resource_limit_exceeded"
    elif "timeout" in code or "deadline" in code:
        reason = "document_parser_timeout"
    elif code in {"xlsx_cell_address_invalid", "xlsx_cell_identity_invalid", "xlsx_column_invalid",
                  "xlsx_merge_range_invalid", "xlsx_docling_cell_duplicate", "xlsx_docling_origin_invalid"}:
        reason = "workbook_cell_coordinate_invalid"
    elif code == "xlsx_shared_string_invalid":
        reason = "workbook_shared_string_invalid"
    elif code in {"xlsx_cell_format_invalid", "xlsx_cell_formats_missing"}:
        reason = "workbook_number_format_invalid"
    elif code in {"xlsx_numeric_display_nonfinite", "xlsx_numeric_literal_invalid"}:
        reason = "workbook_numeric_value_invalid"
    elif code == "xlsx_cell_type_invalid":
        reason = "workbook_cell_type_unsupported"
    elif code.startswith("xlsx_cell_"):
        reason = "workbook_cell_value_invalid"
    elif code.startswith("xlsx_") or part is not None:
        reason = "workbook_structure_invalid"
    else:
        reason = _stable_failure_code_v1(code)
    return DocumentIssueV1(reason, part, "embedded_workbook" if part is not None else "document")


@contextmanager
def _embedded_parse_scope(part: str) -> Iterator[None]:
    """把子包失败定位绑定到原件部件；正文或任何必需子包失败都中止整包。"""
    try:
        yield
    except DocumentParserRuntimeFailure as error:
        raise DocumentParserRuntimeFailure(error.failure_code, issue=_parse_issue(
            error.failure_code, part=part,
        )) from error
    except (KnowledgeContractError, ValueError, zipfile.BadZipFile, KeyError) as error:
        issue = _parse_issue(str(error), part=part)
        raise DocumentParserRuntimeFailure(issue.reason_code, issue=issue) from error


def _iter_docling_nodes_with_provenance(
    document: object, *, provenance: XlsxCellProvenanceV1 | None, links: Iterable[SourceLinkV1] = (),
    additional_nodes: Iterable[DoclingCanonicalNodeV1] = (), pdf_pages: Mapping[int, object] | None = None,
) -> Iterator[DoclingCanonicalNodeV1]:
    """逐项输出 Docling 正文、原格与链接元数据；链接不会改变原材料的显示值。"""

    if not isinstance(document, _DoclingDocumentV1):
        raise DocumentParserRuntimeFailure("docling_structure_iterator_unavailable")
    ordinal = 0
    tables = DocumentTableProjectionV1(document)
    items = document.iterate_items()
    if not isinstance(items, Iterable):
        raise DocumentParserRuntimeFailure("docling_structure_iterator_unavailable")
    for raw in items:
        item = raw[0] if isinstance(raw, tuple) and raw else raw
        label = _item_label(item)
        if label != "table":
            tables.observe(item, label)
        if label in {"picture", "image"}:
            continue
        text = (
            provenance.table_text(item)
            if provenance is not None and label == "table"
            else tables.text(item) if label == "table" else _item_text(item, document=document, label=label)
        )
        if text is None and label == "table":
            text = _item_text(item, document=document, label=label)
        if text is None:
            if label in {
                "document_index",
                "form",
                "group",
                "key_value_region",
                "page_footer",
                "page_header",
                "section",
            }:
                continue
            raise DocumentParserRuntimeFailure("docling_structure_item_unverifiable")
        normalized = _normalize_canonical_text(text)
        if not normalized:
            continue
        material_kind = "table" if label == "table" else "prose"
        page_path = _pdf_page_path(item, pdf_pages) if pdf_pages else ()
        chunks: Iterable[bytes]
        if material_kind == "table":
            payload = normalized.encode("utf-8", errors="strict")
            # 规范化已去除首尾空白；writer 把非首节点前的 LF 归入当前材料范围。
            # 先核实际存储长度，再整体产出；不能靠通用正文切分制造不完整表格。
            stored_size = len(payload) + (1 if ordinal else 0)
            if stored_size > CANONICAL_MATERIAL_MAXIMUM_BYTES_V1:
                raise DocumentParserRuntimeFailure("docling_material_size_limit_exceeded")
            chunks = (payload,)
        else:
            chunks = _split_utf8_materials(normalized)
        for chunk in chunks:
            ordinal += 1
            if ordinal > _MAXIMUM_NODES:
                raise DocumentParserRuntimeFailure("docling_node_inventory_limit_exceeded")
            yield DoclingCanonicalNodeV1(
                material_kind=material_kind,
                node_path=("document", *page_path, f"{label}-{ordinal:06d}"),
                canonical_utf8=chunk,
            )
    if provenance is not None:
        for payload in provenance.uncovered_table_materials(maximum_bytes=CANONICAL_MATERIAL_MAXIMUM_BYTES_V1):
            ordinal += 1
            if ordinal > _MAXIMUM_NODES:
                raise DocumentParserRuntimeFailure("docling_node_inventory_limit_exceeded")
            yield DoclingCanonicalNodeV1(
                material_kind="table",
                node_path=("document", f"xlsx-native-{ordinal:06d}"),
                canonical_utf8=payload,
            )
    for node in additional_nodes:
        ordinal += 1
        if ordinal > _MAXIMUM_NODES:
            raise DocumentParserRuntimeFailure("docling_node_inventory_limit_exceeded")
        yield node
    for link in links:
        for chunk in _split_utf8_materials(_normalize_canonical_text(link.text())):
            ordinal += 1
            if ordinal > _MAXIMUM_NODES:
                raise DocumentParserRuntimeFailure("docling_node_inventory_limit_exceeded")
            yield DoclingCanonicalNodeV1(material_kind="prose", node_path=link.node_path, canonical_utf8=chunk)
    if ordinal == 0:
        raise DocumentParserRuntimeFailure("docling_canonical_output_empty")


def _pdf_page_path(item: object, pages: Mapping[int, object]) -> tuple[str, ...]:
    """同一节点的全部定位均落在同一已解析原页时，才把页码写入其规范结构路径。"""
    origins = getattr(item, "prov", None)
    if not isinstance(origins, (tuple, list)) or not origins:
        return ()
    first = getattr(origins[0], "page_no", None)
    if type(first) is not int or first < 1 or first not in pages:
        return ()
    for origin in origins[1:]:
        number = getattr(origin, "page_no", None)
        if type(number) is not int or number != first:
            return ()
    return ("pdf-page", str(first))


def _item_label(item: object) -> str:
    raw = getattr(item, "label", None)
    value = getattr(raw, "value", raw)
    if not isinstance(value, str) or not value:
        return type(item).__name__.casefold()
    return value.casefold()


def _item_text(item: object, *, document: object, label: str) -> str | None:
    if label == "table":
        export = getattr(item, "export_to_markdown", None)
        if not callable(export):
            raise DocumentParserRuntimeFailure("docling_table_export_unavailable")
        value = export(doc=document)
    else:
        value = getattr(item, "text", None)
    if value is None:
        return None
    if not isinstance(value, str):
        raise DocumentParserRuntimeFailure("docling_item_text_invalid")
    return value


def _normalize_canonical_text(value: str) -> str:
    """统一换行和 NFC 后扫描完整文本的禁用控制码，核验通过才裁剪首尾空白。

    禁用集为 U+0000—U+001F 中除 TAB、LF 之外的码点；CR 已由前序换行处理转换。
    字符区间搜索不逐字符进入 Python 回调，也不缓存正文或放行结论。

    参数:
        value（str）表示当前 Docling 节点的完整原始文本。

    返回:
        str: 保持原规范化顺序、控制码拒绝规则和首尾裁剪语义的节点文本。
    """

    normalized = unicodedata.normalize("NFC", value.replace("\r\n", "\n").replace("\r", "\n"))
    if _CANONICAL_CONTROL_CHARACTER_PATTERN.search(normalized) is not None:
        raise DocumentParserRuntimeFailure("docling_canonical_control_character")
    return normalized.strip()


def _split_utf8_materials(value: str) -> Iterator[bytes]:
    """仅拆普通正文的 UTF-8 码点，预留后续节点间固定换行的一个字节。"""

    maximum = CANONICAL_MATERIAL_MAXIMUM_BYTES_V1 - 1
    current = bytearray()
    for character in value:
        encoded = character.encode("utf-8", errors="strict")
        if len(current) + len(encoded) > maximum:
            if not current:
                raise DocumentParserRuntimeFailure("docling_material_boundary_unavailable")
            yield bytes(current)
            current.clear()
        current.extend(encoded)
    if current:
        yield bytes(current)


def _document_kind_counts(document: object) -> tuple[int, int]:
    if not isinstance(document, _DoclingDocumentV1):
        raise DocumentParserRuntimeFailure("docling_structure_iterator_unavailable")
    tables = 0
    media = 0
    items = document.iterate_items()
    if not isinstance(items, Iterable):
        raise DocumentParserRuntimeFailure("docling_structure_iterator_unavailable")
    for raw in items:
        item = raw[0] if isinstance(raw, tuple) and raw else raw
        label = _item_label(item)
        tables += label == "table"
        media += label in {"picture", "image"}
    return tables, media


def _page_count(conversion: object, *, media_type: ImportMediaTypeV1) -> int:
    if media_type is not ImportMediaTypeV1.TEXT_PDF:
        return 0
    pages = getattr(conversion, "pages", None)
    if pages is None:
        document = getattr(conversion, "document", None)
        pages = getattr(document, "pages", None)
    if not isinstance(pages, Sized):
        raise DocumentParserRuntimeFailure("docling_page_inventory_unavailable")
    count = len(pages)
    if not 1 <= count <= 2_000:
        raise DocumentParserRuntimeFailure("docling_page_limit_exceeded")
    return count


def _image_metadata_nodes(path: Path, media_type: ImportMediaTypeV1,
                          recognize: RecognizePixels | None = None) -> Iterator[DoclingCanonicalNodeV1]:
    """在已隔离的解析器内核对实际像素与作者说明，保留无文字图片的原件身份。"""
    from PIL import Image

    expected = "PNG" if media_type is ImportMediaTypeV1.PNG else "JPEG"
    with Image.open(path, formats=[expected]) as original:
        width, height = original.size
        if width <= 0 or height <= 0 or width * height > IMAGE_MAX_PIXELS:
            raise DocumentParserRuntimeFailure("document_resource_limit_exceeded")
        original.load()
        path_prefix = ("document", "image", "1")
        dimensions = f"{expected} 图片，宽 {width} 像素，高 {height} 像素。"
        yield DoclingCanonicalNodeV1("prose", (*path_prefix, "dimensions"), dimensions.encode("utf-8"))
        captions = (original.info.get("Title"), original.info.get("Description"), original.getexif().get(270))
        for index, caption in enumerate(captions, 1):
            if isinstance(caption, str) and caption.strip():
                for ordinal, chunk in enumerate(_split_utf8_materials(_normalize_canonical_text(caption)), 1):
                    location = (*path_prefix, "author-caption", str(index), str(ordinal))
                    yield DoclingCanonicalNodeV1("prose", location, chunk)

        if recognize:
            yield from _visual_nodes(path_prefix, 1, recognize(_normalized_pixels(original), True))


def _normalized_pixels(original: Any) -> bytes:
    """只交给宿主定向后的像素，剥离元数据、透明隐层及原始容器。"""
    from io import BytesIO

    from PIL import Image, ImageOps

    if original.width * original.height > IMAGE_MAX_PIXELS:
        raise DocumentParserRuntimeFailure("document_resource_limit_exceeded")
    image = ImageOps.exif_transpose(original).convert("RGBA")
    image.thumbnail((2400, 2400))
    canvas = Image.new("RGB", image.size, "white")
    canvas.paste(image, mask=image.getchannel("A"))
    output = BytesIO()
    canvas.save(output, format="PNG", compress_level=3)
    return output.getvalue()


def _visual_nodes(location: tuple[str, ...], ordinal: int, reading: VisualReading,
                  *, single: bool = True) -> Iterator[DoclingCanonicalNodeV1]:
    for index, block in enumerate(reading.blocks, 1):
        marker = "visual-unit" if single and reading.complete else "visual-partial"
        position = (marker, str(ordinal), block.method, block.model_ref, str(block.revision), block.deployment,
                    str(index), "page" if block.bbox is None else ",".join(map(str, block.bbox)))
        text = _normalize_canonical_text(block.text)
        for part, chunk in enumerate(_split_utf8_materials(text), 1):
            yield DoclingCanonicalNodeV1("prose", (*location, *position, str(part)), chunk)


def _has_native_pdf_text(page: Any) -> bool:
    text = page.get_textpage()
    try:
        return bool(text.get_text_bounded().strip())
    finally:
        text.close()


def _image_only_pdf(path: Path) -> bool:
    import pypdfium2 as pdfium

    with pdfium.PdfDocument(path) as source:
        for page in source:
            try:
                if _has_native_pdf_text(page):
                    return False
            finally:
                page.close()
    return True


def _pdf_visual_nodes(path: Path, images: list[int], recognize: RecognizePixels,
                      *, scans_only: bool = False) -> Iterator[DoclingCanonicalNodeV1]:
    import pypdfium2 as pdfium

    from knowledge_base.workers.pdf_document import render_pdf_regions

    ordinal = 1
    has_text = False
    with pdfium.PdfDocument(path) as source:
        for index, count in enumerate(images):
            if not count:
                continue
            page = source[index]
            try:
                whole_scan = scans_only or not _has_native_pdf_text(page)
                for number, pixels in render_pdf_regions(page, count, whole_scan=whole_scan):
                    location: tuple[str, ...] = ("document", "pdf-page", str(index + 1))
                    if count > 1 and number:
                        location += ("image", str(number))
                    reading = recognize(pixels, not whole_scan or count > 1)
                    for node in _visual_nodes(location, ordinal + max(0, number - 1), reading, single=bool(number)):
                        has_text = True
                        yield node
            finally:
                page.close()
            ordinal += count
    if scans_only and not has_text:
        raise DocumentParserRuntimeFailure("document_scan_text_unavailable")


def _worksheet_path(name: str | None) -> tuple[str, ...]:
    """工作表名按原 UTF-8 保存，编码使首尾空格和 Unicode 不改变规范节点路径。"""
    return ("worksheet", urlsafe_b64encode(name.encode("utf-8")).decode("ascii").rstrip("=")) if name else ()


def _office_picture_path(picture: OfficePictureV1, worksheet: str | None = None) -> tuple[str, ...]:
    """保存关系所属部件及图片目标；目标编码分段，避免目录名歧义和节点单段长度溢出。"""
    owner = picture.part.split("/")
    target = quote(picture.target, safe="")
    return ("document", "picture", "part", str(len(owner)), *owner, "image_part",
            *(target[start:start + 255] for start in range(0, len(target), 255)), f"anchor-{picture.anchor}",
            *_worksheet_path(worksheet))


def _office_visual_nodes(
    package: OOXMLPackageV1, pictures: Iterable[OfficePictureV1], recognize: RecognizePixels, *,
    worksheets: Mapping[str, str],
) -> Iterator[DoclingCanonicalNodeV1]:
    """同一部件在本次解析中只识别一次，回执按每个实际位置分别投影。"""
    from PIL import Image

    readings: dict[str, VisualReading] = {}
    for ordinal, picture in enumerate(pictures, 1):
        target = picture.target
        reading = readings.get(target)
        if reading is None:
            member = package.parts[target]
            if (package.content_types().effective(target) not in {"image/png", "image/jpeg"}
                    or member.file_size > BINARY_INPUT_MAX_BYTES):
                continue
            with package.archive.open(member) as source, Image.open(source, formats=["PNG", "JPEG"]) as image:
                pixels = _normalized_pixels(image)
            reading = readings[target] = recognize(pixels, True)
        yield from _visual_nodes(_office_picture_path(picture, worksheets.get(picture.source_part)), ordinal, reading)


def _container_counts(
    path: Path,
    *,
    media_type: ImportMediaTypeV1,
    deadline_ns: int,
    package: OOXMLPackageV1 | None = None,
    pdf_images: list[int] | None = None,
) -> tuple[int, int, int, int, int]:
    """盘点 PDF 源页媒体及 OOXML 源结构；不执行公式、渲染图片或读取图片像素。"""

    if media_type.is_image:
        return 0, 0, 0, 0, 1
    if media_type is ImportMediaTypeV1.TEXT_PDF:
        return 0, 0, 0, 0, _pdf_source_media_count(path, deadline_ns=deadline_ns, counts=pdf_images)
    try:
        with ExitStack() as context:
            if package is None:
                package = OOXMLPackageV1(context.enter_context(zipfile.ZipFile(path, mode="r")))
            inventory = _OOXMLContainerInventory()
            inventory.observe(package, spreadsheet=media_type is ImportMediaTypeV1.XLSX)
            if media_type is ImportMediaTypeV1.DOCX:
                for part in dict.fromkeys(item.part for item in package.embedded_workbooks()):
                    _remaining_seconds(deadline_ns)
                    with _embedded_parse_scope(part), package.open_embedded_workbook(part) as child:
                        inventory.observe(child, spreadsheet=True)
            parts = inventory.sheets if media_type is ImportMediaTypeV1.XLSX else inventory.parts
            return parts, inventory.sheets, inventory.cells, inventory.relationships, inventory.media
    except (OSError, zipfile.BadZipFile, KeyError, ValueError) as error:
        raise DocumentParserRuntimeFailure("docling_container_inventory_unverifiable") from error


@dataclass(slots=True)
class _OOXMLContainerInventory:
    """解析工作器跨父子包累计资源，防止各附件分别通过上限却合计超限。"""

    archive_count: int = 0
    expanded_bytes: int = 0
    parts: int = 0
    sheets: int = 0
    cells: int = 0
    physical_cells: int = 0
    relationships: int = 0
    media: int = 0

    def observe(self, package: OOXMLPackageV1, *, spreadsheet: bool) -> None:
        """消费当前包的完整关系、媒体、XML 和原格清单，任何失败中止原文件。"""
        self.archive_count, self.expanded_bytes = _require_archive_inventory_within_limits(
            tuple(package.members.values()), previous=(self.archive_count, self.expanded_bytes),
        )
        self.parts += len(package.parts)
        types = package.content_types()
        self.media += sum(types.effective(part).casefold().startswith("image/") for part in package.parts)
        self.relationships += sum(len(package.relationships(source)) for source in package.relationship_sources())
        if self.relationships > _OOXML_MAXIMUM_RELATIONSHIPS:
            raise DocumentParserRuntimeFailure("docling_container_inventory_limit_exceeded")
        if spreadsheet:
            worksheets = package.workbook_sheets()
            self.sheets += len(worksheets)
            if not 1 <= self.sheets <= 200:
                raise DocumentParserRuntimeFailure("docling_sheet_limit_exceeded")
            for sheet in worksheets:
                semantic, physical = _worksheet_cell_inventory(package.xml_events(sheet.part))
                self.cells += semantic
                self.physical_cells += physical
                if self.physical_cells > 2_000_000 or self.cells > 1_000_000:
                    raise DocumentParserRuntimeFailure("docling_cell_limit_exceeded")
        package.validate_xml_parts()


def _pdf_source_media_count(path: Path, *, deadline_ns: int, counts: list[int] | None = None) -> int:
    """遍历原页及嵌套 Form 的原生对象图；图片和 inline image 只按 IMAGE 类型登记。

    软蒙版属于原图片资源，不是额外的页面图像对象。原生句柄只在当前页内去重，
    避免重复资源路径虚增计数，也避免页关闭后的句柄地址复用造成跨页漏计。
    显式迭代 Form 不使用 helper 的默认深度截断；循环、未知对象或预算失败均拒绝。
    """
    try:
        import pypdfium2
        from pypdfium2 import raw as pdfium_raw

        _remaining_seconds(deadline_ns)
        document = pypdfium2.PdfDocument(path)
        if not isinstance(document, _PdfiumDocumentV1):
            raise DocumentParserRuntimeFailure("docling_pdf_media_inventory_unverifiable")
        try:
            pages = len(document)
            if not 1 <= pages <= 2_000:
                raise DocumentParserRuntimeFailure("docling_page_limit_exceeded")
            observed = 0
            object_count = 0
            for index in range(pages):
                _remaining_seconds(deadline_ns)
                before = observed
                page = document[index]
                if not isinstance(page, _PdfiumPageV1):
                    raise DocumentParserRuntimeFailure("docling_pdf_media_inventory_unverifiable")
                try:
                    count = pdfium_raw.FPDFPage_CountObjects(page.raw)
                    if type(count) is not int or count < 0:
                        raise DocumentParserRuntimeFailure("docling_pdf_media_inventory_unverifiable")
                    stack: list[tuple[object, int, int, int | None]] = [(page.raw, 0, count, None)]
                    visited: set[int] = set()
                    active_forms: set[int] = set()
                    while stack:
                        if object_count % 1_024 == 0:
                            _remaining_seconds(deadline_ns)
                        parent, ordinal, total, form_identity = stack[-1]
                        if ordinal == total:
                            stack.pop()
                            if form_identity is not None:
                                active_forms.remove(form_identity)
                            continue
                        stack[-1] = (parent, ordinal + 1, total, form_identity)
                        raw = (
                            pdfium_raw.FPDFPage_GetObject(parent, ordinal)
                            if form_identity is None
                            else pdfium_raw.FPDFFormObj_GetObject(parent, ordinal)
                        )
                        identity = ctypes.cast(raw, ctypes.c_void_p).value
                        if identity is None or identity in active_forms:
                            raise DocumentParserRuntimeFailure("docling_pdf_media_inventory_unverifiable")
                        object_count += 1
                        if object_count > _PDF_MAXIMUM_SOURCE_OBJECTS:
                            raise DocumentParserRuntimeFailure("pdf_structure_object_inventory_limit_exceeded")
                        if identity in visited:
                            continue
                        visited.add(identity)
                        kind = pdfium_raw.FPDFPageObj_GetType(raw)
                        if kind == pdfium_raw.FPDF_PAGEOBJ_IMAGE:
                            observed += 1
                        elif kind == pdfium_raw.FPDF_PAGEOBJ_FORM:
                            children = pdfium_raw.FPDFFormObj_CountObjects(raw)
                            if type(children) is not int or children < 0:
                                raise DocumentParserRuntimeFailure("docling_pdf_media_inventory_unverifiable")
                            active_forms.add(identity)
                            stack.append((raw, 0, children, identity))
                        elif kind not in {
                            pdfium_raw.FPDF_PAGEOBJ_TEXT,
                            pdfium_raw.FPDF_PAGEOBJ_PATH,
                            pdfium_raw.FPDF_PAGEOBJ_SHADING,
                        }:
                            raise DocumentParserRuntimeFailure("docling_pdf_media_inventory_unverifiable")
                    if counts is not None:
                        counts.append(observed - before)
                finally:
                    page.close()
            _remaining_seconds(deadline_ns)
            return observed
        finally:
            document.close()
    except DocumentParserRuntimeFailure:
        raise
    except Exception as error:
        raise DocumentParserRuntimeFailure("docling_pdf_media_inventory_unverifiable") from error


def _require_archive_inventory_within_limits(
    members: tuple[zipfile.ZipInfo, ...], *, previous: tuple[int, int] = (0, 0),
) -> tuple[int, int]:
    """在读取任何 OOXML 部件前独立核对数量、展开量和逐项膨胀率。"""

    count = previous[0] + len(members)
    if count > 10_000:
        raise DocumentParserRuntimeFailure("docling_container_inventory_limit_exceeded")
    expanded = previous[1]
    for info in members:
        if info.file_size < 0 or info.compress_size < 0:
            raise DocumentParserRuntimeFailure("docling_container_inventory_unverifiable")
        expanded += info.file_size
        if expanded > 1_073_741_824:
            raise DocumentParserRuntimeFailure("docling_container_inventory_limit_exceeded")
        if info.file_size and (info.compress_size == 0 or info.file_size > info.compress_size * 100):
            raise DocumentParserRuntimeFailure("docling_container_inventory_limit_exceeded")
    return count, expanded


def _worksheet_cell_inventory(events: Iterator[tuple[str, ElementTree.Element]]) -> tuple[int, int]:
    """流式统计正文与物理 cell，防止稀疏格式节点在 Docling 前放大。"""

    count = 0
    physical = 0
    rows = 0
    inside_cell = False
    cell_has_value = False
    sheet_data: ElementTree.Element | None = None
    for event, element in events:
        local_name = _xml_local_name(element.tag)
        if event == "start":
            if local_name == "sheetdata":
                sheet_data = element
            if local_name == "c":
                if inside_cell:
                    raise DocumentParserRuntimeFailure("docling_container_inventory_unverifiable")
                inside_cell = True
                cell_has_value = False
            continue
        if inside_cell and local_name in {"f", "t", "v"} and element.text:
            cell_has_value = True
        if local_name == "c":
            if not inside_cell:
                raise DocumentParserRuntimeFailure("docling_container_inventory_unverifiable")
            count += cell_has_value
            physical += 1
            if count > 1_000_000:
                raise DocumentParserRuntimeFailure("docling_cell_limit_exceeded")
            if physical > 2_000_000:
                raise DocumentParserRuntimeFailure("docling_cell_limit_exceeded")
            inside_cell = False
            element.clear()
        elif local_name == "row" and sheet_data is not None:
            rows += 1
            if rows > 1_048_576:
                raise DocumentParserRuntimeFailure("docling_sheet_limit_exceeded")
            sheet_data.clear()
        elif not inside_cell:
            element.clear()
    if inside_cell:
        raise DocumentParserRuntimeFailure("docling_container_inventory_unverifiable")
    return count, physical


def _xml_local_name(value: object) -> str:
    """从 ElementTree 展开的命名空间标签提取大小写无关的局部名。"""

    if not isinstance(value, str) or not value:
        raise DocumentParserRuntimeFailure("docling_container_inventory_unverifiable")
    return value.rsplit("}", 1)[-1].casefold()


def _require_docling_policy(arguments: Mapping[str, object]) -> None:
    expected: Mapping[str, object] = {
        "archive_maximum_expanded_bytes": 1_073_741_824,
        "archive_maximum_expansion_ratio": 100,
        "archive_maximum_members": 10_000,
        "canonical_output_maximum_bytes": _CANONICAL_MAXIMUM_BYTES,
        "file_timeout_seconds": 600,
        "ocr_enabled": False,
        "pdf_maximum_pages": 2_000,
        "plugins_enabled": False,
        "runtime_download_enabled": False,
        "xlsx_maximum_nonempty_cells": 1_000_000,
        "xlsx_maximum_sheets": 200,
    }
    if any(
        arguments.get(key) is not value if type(value) is bool else arguments.get(key) != value
        for key, value in expected.items()
    ):
        raise DocumentParserRuntimeFailure("docling_policy_mismatch")
    for key in (
        "input_digest",
        "parser_identity_digest",
        "parser_policy_digest",
        "probe_inventory_digest",
    ):
        _require_digest(arguments[key], field_name=key)
    media_type = _media_type(arguments["media_type"])
    container = arguments["container_inventory_digest"]
    if (container is not None) is not media_type.is_ooxml:
        raise DocumentParserRuntimeFailure("docling_container_binding_mismatch")
    if container is not None:
        _require_digest(container, field_name="container_inventory_digest")


def _load_invocation() -> _InvocationV1:
    """从固定只读文件读取非敏感任务身份，凭据只从独立固定 Secret 文件读取。"""

    config_bytes = _read_fixed_file(_CONFIG_PATH, maximum=4096, expected_mode=0o400)
    credential = _read_fixed_file(_CREDENTIAL_PATH, maximum=32, expected_mode=0o400)
    if len(credential) != 32:
        raise DocumentParserRuntimeFailure("document_parser_credential_invalid")
    try:
        config = decode_canonical_json_object_v1(config_bytes, field_name="document parser invocation")
    except KnowledgeContractError as error:
        raise DocumentParserRuntimeFailure("document_parser_invocation_invalid") from error
    _require_exact_fields(config, _CONFIG_FIELDS, field_name="invocation")
    if type(config["schema_version"]) is not int or config["schema_version"] != 1:
        raise DocumentParserRuntimeFailure("document_parser_invocation_invalid")
    raw_action = config["action_code"]
    if not isinstance(raw_action, str):
        raise DocumentParserRuntimeFailure("document_parser_action_invalid")
    try:
        action = DocumentParserActionV1(raw_action)
    except (TypeError, ValueError):
        raise DocumentParserRuntimeFailure("document_parser_action_invalid") from None
    if action not in {
        DocumentParserActionV1.PDF_STRUCTURE_VERIFY,
        DocumentParserActionV1.DOCLING_PARSE,
    }:
        raise DocumentParserRuntimeFailure("document_parser_action_invalid")
    return _InvocationV1(
        task_ref=_require_uuidv7(config["task_ref"], field_name="task_ref"),
        action=action,
        credential=credential,
    )


def _read_fixed_file(path: Path, *, maximum: int, expected_mode: int) -> bytes:
    """非阻塞取得固定挂载句柄后核对普通文件身份，不等待非法 FIFO 的写端。"""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except OSError as error:
        raise DocumentParserRuntimeFailure("document_parser_fixed_input_unavailable") from error
    try:
        identity = os.fstat(descriptor)
        path_identity = os.lstat(path)
        if (
            not stat.S_ISREG(identity.st_mode)
            or identity.st_nlink != 1
            or (identity.st_uid, identity.st_gid) != (DOCUMENT_PARSER_UID_V1, DOCUMENT_PARSER_GID_V1)
            or not 0 < identity.st_size <= maximum
            or stat.S_IMODE(identity.st_mode) != expected_mode
            or not descriptor_is_close_on_exec_v1(descriptor)
            or not _descriptor_is_read_only_v1(descriptor)
            or not same_file_snapshot_v1(identity, path_identity)
        ):
            raise DocumentParserRuntimeFailure("document_parser_fixed_input_identity_invalid")
        value = os.pread(descriptor, identity.st_size + 1, 0)
        if len(value) != identity.st_size:
            raise DocumentParserRuntimeFailure("document_parser_fixed_input_short_read")
        if not same_file_snapshot_v1(identity, os.fstat(descriptor)) or not same_file_snapshot_v1(
            identity,
            os.lstat(path),
        ):
            raise DocumentParserRuntimeFailure("document_parser_fixed_input_identity_changed")
        return value
    except OSError as error:
        raise DocumentParserRuntimeFailure("document_parser_fixed_input_unavailable") from error
    finally:
        os.close(descriptor)


def _verify_request(raw: bytes, *, invocation: _InvocationV1) -> Mapping[str, object]:
    try:
        request = decode_canonical_json_object_v1(raw, field_name="document parser request")
    except KnowledgeContractError as error:
        raise DocumentParserRuntimeFailure("document_parser_request_invalid") from error
    _require_exact_fields(request, _REQUEST_FIELDS, field_name="request")
    proof = request["credential_proof"]
    proof_input = dict(request)
    del proof_input["credential_proof"]
    if not isinstance(proof, str) or not hmac.compare_digest(
        proof,
        _hmac(
            invocation.credential,
            _REQUEST_HMAC_DOMAIN + canonical_json_bytes_v1(proof_input),
        ),
    ):
        raise DocumentParserRuntimeFailure("document_parser_request_proof_invalid")
    started = _parse_wire_uint64_v1(request["started_boottime_ns"], field_name="started_boottime_ns")
    deadline = _parse_wire_uint64_v1(request["deadline_boottime_ns"], field_name="deadline_boottime_ns")
    now = _boottime_ns_v1()
    action_seconds = 600
    if (
        type(request["schema_version"]) is not int
        or request["schema_version"] != 1
        or type(request["sequence"]) is not int
        or request["sequence"] != 1
        or request["task_ref"] != invocation.task_ref
        or request["action_code"] != invocation.action.value
        or not started <= now <= deadline
        or deadline > min(UINT64_MAXIMUM, started + action_seconds * 1_000_000_000)
    ):
        raise DocumentParserRuntimeFailure("document_parser_request_identity_mismatch")
    checked = dict(request)
    checked["started_boottime_ns"] = started
    checked["deadline_boottime_ns"] = deadline
    return checked


def _receive_request(connection: socket.socket) -> tuple[bytes, int]:
    """唯一数据包只接受一个带 CLOEXEC 的 SCM_RIGHTS 普通只读文件。"""

    descriptors: tuple[int, ...] = ()
    try:
        payload, descriptors = receive_seqpacket_v1(
            connection,
            maximum_payload_bytes=_CONTROL_MAXIMUM_BYTES,
            maximum_descriptors=1,
        )
        if len(descriptors) != 1:
            raise DocumentParserRuntimeFailure("document_parser_input_descriptor_count_invalid")
        descriptor = descriptors[0]
        _require_read_only_descriptor(descriptor)
        descriptors = ()
        return payload, descriptor
    except PosixScmRightsError as error:
        raise DocumentParserRuntimeFailure("document_parser_protocol_invalid") from error
    finally:
        close_descriptors_v1(descriptors)


def _send_response(connection: socket.socket, value: bytes, *, output_descriptor: int | None) -> None:
    try:
        send_seqpacket_v1(
            connection,
            value,
            descriptors=() if output_descriptor is None else (output_descriptor,),
            maximum_payload_bytes=_CONTROL_MAXIMUM_BYTES,
        )
    except PosixScmRightsError as error:
        raise DocumentParserRuntimeFailure("document_parser_response_send_failed") from error


def _response(
    *,
    invocation: _InvocationV1,
    request_digest: str,
    result: Mapping[str, object],
    failure_code: str | None,
    started_ns: int,
    deadline_ns: int,
    issue: DocumentIssueV1 | None = None,
) -> bytes:
    completed = _boottime_ns_v1()
    if not started_ns <= completed <= deadline_ns:
        raise DocumentParserRuntimeFailure("document_parser_response_deadline_invalid")
    if failure_code is not None and failure_code not in DOCUMENT_PARSER_FAILURE_CODES_V1:
        raise DocumentParserRuntimeFailure("document_parser_failure_code_invalid")
    if failure_code is not None and result:
        raise DocumentParserRuntimeFailure("document_parser_failure_result_invalid")
    body: dict[str, object] = {
        "action_code": invocation.action.value,
        "completed_boottime_ns": encode_positive_uint64_decimal_v1(completed),
        "failure_code": failure_code,
        "outcome": "failed" if failure_code is not None else "succeeded",
        "request_digest": request_digest,
        "result": dict(result),
        "schema_version": 1,
        "sequence": 1,
        "task_ref": invocation.task_ref,
    }
    if issue is not None:
        if issue.reason_code != failure_code:
            raise DocumentParserRuntimeFailure("document_parser_failure_result_invalid")
        body["failure_detail"] = issue.to_object()
    body["response_proof"] = _hmac(
        invocation.credential,
        _RESPONSE_HMAC_DOMAIN + canonical_json_bytes_v1(body),
    )
    encoded = canonical_json_bytes_v1(body)
    if len(encoded) > _CONTROL_MAXIMUM_BYTES:
        raise DocumentParserRuntimeFailure("document_parser_response_too_large")
    return encoded


def _copy_input_descriptor(
    *,
    descriptor: int,
    destination: Path,
    expected_size: int,
    deadline_ns: int,
) -> tuple[str, int]:
    source_identity = _require_read_only_descriptor(descriptor)
    if source_identity.st_size != expected_size:
        raise DocumentParserRuntimeFailure("document_parser_input_identity_mismatch")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        output = os.open(destination, flags, 0o400)
    except OSError as error:
        raise DocumentParserRuntimeFailure("document_parser_input_copy_unavailable") from error
    digest = sha256()
    offset = 0
    try:
        while offset < expected_size:
            _remaining_seconds(deadline_ns)
            chunk = os.pread(descriptor, min(_READ_CHUNK_BYTES, expected_size - offset), offset)
            if not chunk:
                raise DocumentParserRuntimeFailure("document_parser_input_short_read")
            _write_all(output, chunk)
            digest.update(chunk)
            offset += len(chunk)
        if os.pread(descriptor, 1, expected_size):
            raise DocumentParserRuntimeFailure("document_parser_input_size_mismatch")
        os.fsync(output)
    finally:
        os.close(output)
    if not same_file_snapshot_v1(source_identity, _require_read_only_descriptor(descriptor)):
        raise DocumentParserRuntimeFailure("document_parser_input_identity_mismatch")
    return _DIGEST_PREFIX + digest.hexdigest(), offset


def _seal_parser_output_v1(
    path: Path,
    *,
    result: Mapping[str, object],
    deadline_ns: int,
) -> int:
    """把已关闭写句柄的候选归档复制到四 seal memfd，并返回只读句柄。

    源路径先非阻塞打开再验证类型，非法 FIFO 不能在截止检查前阻塞；
    普通文件仍逐字核摘要和快照身份，最终只交付原四 seal 只读 memfd。
    """

    expected_size = _uint(result.get("output_size_bytes"), field_name="output_size_bytes", minimum=1)
    expected_digest = _require_digest(result.get("output_digest"), field_name="output_digest")
    if expected_size > _CANONICAL_MAXIMUM_BYTES or os.name != "posix" or not hasattr(os, "memfd_create"):
        raise DocumentParserRuntimeFailure("document_parser_output_invalid")
    source: int | None = None
    writable: int | None = None
    readonly: int | None = None
    try:
        source = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
        source_identity = os.fstat(source)
        path_identity = os.lstat(path)
        if (
            not stat.S_ISREG(source_identity.st_mode)
            or source_identity.st_nlink != 1
            or source_identity.st_size != expected_size
            or not descriptor_is_close_on_exec_v1(source)
            or not _descriptor_is_read_only_v1(source)
            or not same_file_snapshot_v1(source_identity, path_identity)
        ):
            raise DocumentParserRuntimeFailure("document_parser_output_invalid")
        writable = os.memfd_create(
            "lyraflock-kb-document-parser-output-v1",
            os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING,
        )
        digest = sha256()
        offset = 0
        while offset < expected_size:
            _remaining_seconds(deadline_ns)
            chunk = os.pread(source, min(_READ_CHUNK_BYTES, expected_size - offset), offset)
            if not chunk:
                raise DocumentParserRuntimeFailure("document_parser_output_invalid")
            _write_all(writable, chunk)
            digest.update(chunk)
            offset += len(chunk)
        if os.pread(source, 1, expected_size):
            raise DocumentParserRuntimeFailure("document_parser_output_invalid")
        if not same_file_snapshot_v1(source_identity, os.fstat(source)) or not same_file_snapshot_v1(
            source_identity,
            os.lstat(path),
        ):
            raise DocumentParserRuntimeFailure("document_parser_output_invalid")
        if not hmac.compare_digest(_DIGEST_PREFIX + digest.hexdigest(), expected_digest):
            raise DocumentParserRuntimeFailure("document_parser_output_invalid")
        required_seals = _required_memfd_seals_v1()
        fcntl.fcntl(writable, fcntl.F_ADD_SEALS, required_seals)
        readonly = os.open(f"/proc/self/fd/{writable}", os.O_RDONLY | os.O_CLOEXEC)
        sealed_identity = os.fstat(readonly)
        if (
            not stat.S_ISREG(sealed_identity.st_mode)
            or sealed_identity.st_nlink != 0
            or sealed_identity.st_size != expected_size
            or not descriptor_is_close_on_exec_v1(readonly)
            or not _descriptor_is_read_only_v1(readonly)
            or int(fcntl.fcntl(readonly, fcntl.F_GET_SEALS)) != required_seals
        ):
            raise DocumentParserRuntimeFailure("document_parser_output_invalid")
        transferred = readonly
        readonly = None
        return transferred
    except (AttributeError, OSError, TypeError, ValueError) as error:
        raise DocumentParserRuntimeFailure("document_parser_output_invalid") from error
    finally:
        close_descriptors_v1(tuple(descriptor for descriptor in (source, writable, readonly) if descriptor is not None))


def _require_read_only_descriptor(descriptor: int) -> os.stat_result:
    try:
        identity = os.fstat(descriptor)
    except (OSError, AttributeError, TypeError, ValueError) as error:
        raise DocumentParserRuntimeFailure("document_parser_input_descriptor_invalid") from error
    if (
        not stat.S_ISREG(identity.st_mode)
        or identity.st_nlink != 1
        or identity.st_size <= 0
        or not descriptor_is_close_on_exec_v1(descriptor)
        or not _descriptor_is_read_only_v1(descriptor)
    ):
        raise DocumentParserRuntimeFailure("document_parser_input_descriptor_invalid")
    return identity


def _require_parent_peer(connection: socket.socket) -> None:
    try:
        raw = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        pid, uid, gid = struct.unpack("3i", raw)
    except (OSError, struct.error, AttributeError) as error:
        raise DocumentParserRuntimeFailure("document_parser_parent_not_permitted") from error
    # 父工作与 parser 使用独立 PID namespace，内核可把仍真实认证的对端 PID 投影为零。
    # 此处不按 PID 定位宿主进程；固定 UID/GID 与后续任务 HMAC 共同认证唯一父工作。
    if pid < 0 or (uid, gid) != (IMPORT_BUILD_WORKER_UID_V1, IMPORT_BUILD_WORKER_GID_V1):
        raise DocumentParserRuntimeFailure("document_parser_parent_not_permitted")


def _require_runtime_identity(action: DocumentParserActionV1) -> None:
    if action not in {
        DocumentParserActionV1.PDF_STRUCTURE_VERIFY,
        DocumentParserActionV1.DOCLING_PARSE,
    }:
        raise DocumentParserRuntimeFailure("document_parser_action_invalid")
    if os.geteuid() != DOCUMENT_PARSER_UID_V1 or os.getegid() != DOCUMENT_PARSER_GID_V1:
        raise DocumentParserRuntimeFailure("document_parser_runtime_identity_invalid")


def _require_private_directory(path: Path) -> None:
    try:
        identity = path.stat(follow_symlinks=False)
    except OSError as error:
        raise DocumentParserRuntimeFailure("document_parser_directory_unavailable") from error
    if (
        not stat.S_ISDIR(identity.st_mode)
        or identity.st_uid != os.geteuid()
        or identity.st_gid != os.getegid()
        or stat.S_IMODE(identity.st_mode) != 0o700
    ):
        raise DocumentParserRuntimeFailure("document_parser_directory_identity_invalid")


def _require_socket_directory(path: Path) -> None:
    """要求宿主创建 setgid 目录，仅向父工作主组开放遍历。"""

    try:
        identity = path.stat(follow_symlinks=False)
    except OSError as error:
        raise DocumentParserRuntimeFailure("document_parser_directory_unavailable") from error
    if (
        not stat.S_ISDIR(identity.st_mode)
        or identity.st_uid != os.geteuid()
        or identity.st_gid != IMPORT_BUILD_WORKER_GID_V1
        or stat.S_IMODE(identity.st_mode) != 0o2710
    ):
        raise DocumentParserRuntimeFailure("document_parser_directory_identity_invalid")


def _clean_exact_work_files() -> None:
    allowed = _INPUT_FILENAMES | {"candidate.tar", "input.bin"}
    try:
        children = tuple(_WORK_ROOT.iterdir())
        if any(child.name not in allowed or child.is_dir() or child.is_symlink() for child in children):
            raise DocumentParserRuntimeFailure("document_parser_cleanup_identity_invalid")
        for child in children:
            child.unlink()
    except OSError as error:
        raise DocumentParserRuntimeFailure("document_parser_cleanup_failed") from error


def _docling_working_set_file_bytes_v1(*, work_root: Path, input_path: Path, output_path: Path) -> int:
    """精确计数输入、部分归档及 writer 私有 staging，拒绝任何额外工作文件。"""

    staging_path = work_root / f".{output_path.name}.parts"
    if (
        input_path.parent != work_root
        or input_path.name not in _INPUT_FILENAMES
        or output_path != work_root / "candidate.tar"
    ):
        raise DocumentParserRuntimeFailure("document_parser_temp_identity_invalid")
    try:
        root_members = {child.name: child for child in work_root.iterdir()}
        if set(root_members) != {input_path.name, output_path.name, staging_path.name}:
            raise DocumentParserRuntimeFailure("document_parser_temp_identity_invalid")
        staging_identity = staging_path.stat(follow_symlinks=False)
        if not stat.S_ISDIR(staging_identity.st_mode):
            raise DocumentParserRuntimeFailure("document_parser_temp_identity_invalid")
        staging_members = {child.name: child for child in staging_path.iterdir()}
        if set(staging_members) != {"canonical.txt", "structure.json", "locator-map.json"}:
            raise DocumentParserRuntimeFailure("document_parser_temp_identity_invalid")
        selected_files = (
            input_path,
            output_path,
            staging_members["canonical.txt"],
            staging_members["structure.json"],
            staging_members["locator-map.json"],
        )
        total = 0
        for path in selected_files:
            identity = path.stat(follow_symlinks=False)
            if not stat.S_ISREG(identity.st_mode) or identity.st_nlink != 1:
                raise DocumentParserRuntimeFailure("document_parser_temp_identity_invalid")
            total += identity.st_size
            if total > 2_147_483_648:
                raise DocumentParserRuntimeFailure("document_parser_temp_limit_exceeded")
    except OSError as error:
        raise DocumentParserRuntimeFailure("document_parser_temp_inventory_failed") from error
    return total


def _peak_rss_bytes(value: float) -> int:
    if value < 0:
        raise DocumentParserRuntimeFailure("docling_resource_usage_invalid")
    # Linux ru_maxrss 单位固定为 KiB；工作镜像不支持其他平台。
    return int(value) * 1024


def _stable_failure_code_v1(value: str) -> str:
    """保留受限内容诊断，其余内部异常映射到中立执行失败码，不暴露供应商细节。"""

    if value in DOCUMENT_PARSER_FAILURE_CODES_V1:
        return value
    if "proof" in value or "authentication" in value or "credential" in value:
        return "document_parser_authentication_failed"
    if value.startswith("document_parser_input"):
        return "document_parser_input_invalid"
    if "output" in value or "candidate" in value:
        return "document_parser_output_invalid"
    if any(token in value for token in ("argument", "policy", "protocol", "request")):
        return "document_parser_protocol_invalid"
    return "document_parser_task_failed"


def _descriptor_is_read_only_v1(descriptor: int) -> bool:
    if os.name != "posix":
        return False
    try:
        return int(fcntl.fcntl(descriptor, fcntl.F_GETFL)) & os.O_ACCMODE == os.O_RDONLY
    except (AttributeError, OSError, TypeError, ValueError):
        return False


def _required_memfd_seals_v1() -> int:
    if os.name != "posix":
        raise DocumentParserRuntimeFailure("document_parser_output_invalid")
    return int(fcntl.F_SEAL_GROW | fcntl.F_SEAL_SEAL | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_WRITE)


__all__ = ["DocumentParserRuntimeFailure", "main"]


def _boottime_ns_v1() -> int:
    try:
        value = time.clock_gettime_ns(time.CLOCK_BOOTTIME)
    except (AttributeError, OSError):
        raise DocumentParserRuntimeFailure("document_parser_clock_unavailable") from None
    if type(value) is not int or not 0 < value <= UINT64_MAXIMUM:
        raise DocumentParserRuntimeFailure("document_parser_clock_unavailable")
    return value


def _remaining_seconds(deadline_ns: int) -> float:
    remaining = deadline_ns - _boottime_ns_v1()
    if remaining <= 0:
        raise DocumentParserRuntimeFailure("document_parser_timeout")
    return remaining / 1_000_000_000


def _write_all(descriptor: int, value: bytes) -> None:
    offset = 0
    while offset < len(value):
        written = os.write(descriptor, value[offset:])
        if written <= 0:
            raise DocumentParserRuntimeFailure("document_parser_file_write_failed")
        offset += written


def _mapping(value: object, *, field_name: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise DocumentParserRuntimeFailure(f"{field_name}_invalid")
    result: dict[str, object] = {}
    for key, item in value.items():
        if not isinstance(key, str):
            raise DocumentParserRuntimeFailure(f"{field_name}_invalid")
        result[key] = item
    return result


def _require_exact_fields(value: Mapping[str, object], expected: frozenset[str], *, field_name: str) -> None:
    if frozenset(value) != expected:
        raise DocumentParserRuntimeFailure(f"{field_name}_fields_invalid")


def _uint(value: object, *, field_name: str, minimum: int = 0) -> int:
    if type(value) is not int or not minimum <= value <= (1 << 63) - 1:
        raise DocumentParserRuntimeFailure(f"{field_name}_invalid")
    return value


def _parse_wire_uint64_v1(value: object, *, field_name: str) -> int:
    try:
        return parse_positive_uint64_decimal_v1(value)
    except ValueError:
        raise DocumentParserRuntimeFailure(f"{field_name}_invalid") from None


def _require_digest(value: object, *, field_name: str) -> str:
    if not is_sha256_v1(value):
        raise DocumentParserRuntimeFailure(f"{field_name}_invalid")
    return value


def _optional_digest(value: object, *, field_name: str) -> str | None:
    return None if value is None else _require_digest(value, field_name=field_name)


def _require_uuidv7(value: object, *, field_name: str) -> str:
    if not isinstance(value, str):
        raise DocumentParserRuntimeFailure(f"{field_name}_invalid")
    try:
        parsed = uuid.UUID(value)
    except ValueError:
        raise DocumentParserRuntimeFailure(f"{field_name}_invalid") from None
    if parsed.version != 7 or parsed.variant != uuid.RFC_4122 or str(parsed) != value:
        raise DocumentParserRuntimeFailure(f"{field_name}_invalid")
    return value


def _media_type(value: object) -> ImportMediaTypeV1:
    if not isinstance(value, str):
        raise DocumentParserRuntimeFailure("docling_media_type_invalid")
    try:
        return ImportMediaTypeV1(value)
    except (TypeError, ValueError):
        raise DocumentParserRuntimeFailure("docling_media_type_invalid") from None


def _digest(value: bytes) -> str:
    return _DIGEST_PREFIX + sha256(value).hexdigest()


def _hmac(credential: bytes, value: bytes) -> str:
    return _DIGEST_PREFIX + hmac.new(credential, value, sha256).hexdigest()


if __name__ == "__main__":
    raise SystemExit(main())
