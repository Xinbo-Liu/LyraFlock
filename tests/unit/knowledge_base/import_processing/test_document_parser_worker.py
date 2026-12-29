"""验证一次性文档解析 worker 只实现当前发布真源所选的单包数据面。"""

from __future__ import annotations

import ctypes
import errno
import hmac
import importlib
import os
import socket
import stat
import sys
import tarfile
import uuid
import zipfile
from collections.abc import Iterator, Mapping
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import cast
from urllib.parse import quote, unquote

import pypdfium2 as pdfium
import pytest
from PIL import Image

from agent_contracts.foundation.visual_index import VisualReading, VisualText
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1, decode_canonical_json_object_v1
from knowledge_base.adapters.document_processing.docling_candidate import DoclingCanonicalNodeV1
from knowledge_base.adapters.execution._posix_scm_rights import receive_seqpacket_v1, send_seqpacket_v1
from knowledge_base.domain.import_processing.document_parser import DocumentParserActionV1
from knowledge_base.domain.import_processing.imports import ImportMediaTypeV1
from knowledge_base.workers import document_parser_once as worker

_FCNTL = importlib.import_module("fcntl") if os.name == "posix" else None
_UUID7_TIMESTAMP = 0x018F0A123456
_TASK_REF = str(
    uuid.UUID(
        int=(_UUID7_TIMESTAMP << 80) | (0x7 << 76) | (1 << 64) | (0b10 << 62) | 1,
    )
)
_CREDENTIAL = bytes(range(32))
_STARTED_NS = 1_000_000_000
_DEADLINE_NS = _STARTED_NS + 600 * 1_000_000_000

_requires_posix_fd_transport = pytest.mark.skipif(
    os.name != "posix" or not hasattr(socket, "SOCK_SEQPACKET") or not hasattr(os, "memfd_create"),
    reason="需要 Linux Unix SOCK_SEQPACKET、SCM_RIGHTS 与 sealed memfd",
)


def _docling_arguments(input_path: Path, media_type: ImportMediaTypeV1) -> dict[str, object]:
    """按实际原件类型提供固定解析策略和独立的合成身份。"""
    return {
        "archive_maximum_expanded_bytes": 1_073_741_824,
        "archive_maximum_expansion_ratio": 100,
        "archive_maximum_members": 10_000,
        "canonical_output_maximum_bytes": 524_288_000,
        "container_inventory_digest": "sha256:" + "5" * 64 if media_type.is_ooxml else None,
        "file_timeout_seconds": 600,
        "input_digest": "sha256:" + "1" * 64,
        "input_size_bytes": input_path.stat().st_size,
        "media_type": media_type.value,
        "ocr_enabled": False,
        "parser_identity_digest": "sha256:" + "2" * 64,
        "parser_policy_digest": "sha256:" + "3" * 64,
        "pdf_maximum_pages": 2_000,
        "plugins_enabled": False,
        "probe_inventory_digest": "sha256:" + "4" * 64,
        "runtime_download_enabled": False,
        "source_object_ref": _TASK_REF,
        "xlsx_maximum_nonempty_cells": 1_000_000,
        "xlsx_maximum_sheets": 200,
    }


def _invocation(
    action: DocumentParserActionV1 = DocumentParserActionV1.PDF_STRUCTURE_VERIFY,
) -> worker._InvocationV1:
    return worker._InvocationV1(
        task_ref=_TASK_REF,
        action=action,
        credential=_CREDENTIAL,
    )


def _signed_request(
    *,
    sequence: int = 1,
    action: DocumentParserActionV1 = DocumentParserActionV1.PDF_STRUCTURE_VERIFY,
    deadline_ns: int = _DEADLINE_NS,
    extra: dict[str, object] | None = None,
) -> bytes:
    body: dict[str, object] = {
        "action_code": action.value,
        "arguments": {
            "attempt_recovery": False,
            "input_digest": "sha256:" + "1" * 64,
            "input_size_bytes": 1,
            "pdf_maximum_pages": 2_000,
            "pdf_structure_runtime_identity_digest": "sha256:" + "2" * 64,
        },
        "deadline_boottime_ns": str(deadline_ns),
        "schema_version": 1,
        "sequence": sequence,
        "started_boottime_ns": str(_STARTED_NS),
        "task_ref": _TASK_REF,
    }
    if extra:
        body.update(extra)
    proof = worker._hmac(
        _CREDENTIAL,
        worker._REQUEST_HMAC_DOMAIN + canonical_json_bytes_v1(body),
    )
    return canonical_json_bytes_v1({**body, "credential_proof": proof})


@pytest.mark.parametrize(("headless_installed", "native_loaded"), [(True, True), (False, True), (True, False)])
def test_worker_self_test_uses_real_slim_and_headless_distributions(
    monkeypatch: pytest.MonkeyPatch,
    headless_installed: bool,
    native_loaded: bool,
) -> None:
    """自检须读取 slim/headless 发行包元数据，检测原生模块可用性并回报所读版本。"""

    for name in ("cv2", "pikepdf", "pypdfium2", "docling", "docling.document_converter"):
        monkeypatch.setitem(sys.modules, name, ModuleType(name))
    requested: list[str] = []
    versions = {
        "docling-slim": "1.0",
        "opencv-python-headless": "2.0",
        "pypdfium2": "3.0",
        "pikepdf": "4.0",
    }
    monkeypatch.setattr(sys.modules["cv2"], "__version__", versions["opencv-python-headless"], raising=False)

    def version(distribution_name: str) -> str:
        requested.append(distribution_name)
        if distribution_name == "opencv-python-headless" and not headless_installed:
            raise importlib.metadata.PackageNotFoundError(distribution_name)
        return versions[distribution_name]

    monkeypatch.setattr(importlib.metadata, "version", version)
    if not headless_installed:
        with pytest.raises(importlib.metadata.PackageNotFoundError):
            worker._self_test("parser")
        assert requested == ["opencv-python-headless"]
        return
    if not native_loaded:
        monkeypatch.setitem(sys.modules, "cv2", None)
        with pytest.raises(ImportError):
            worker._self_test("parser")
        assert requested == ["opencv-python-headless"]
        return
    assert worker._self_test("parser") == {
        "schema_version": 1,
        "worker_kind": "parser",
        "docling_version": versions["docling-slim"],
        "pypdfium2_version": versions["pypdfium2"],
        "pikepdf_version": versions["pikepdf"],
    }
    assert set(requested) == set(versions)


def test_worker_uses_three_field_invocation_and_frozen_argument_closed_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """旧工作目录引用和 OOXML 上限都不能重新进入 invocation 或数据包。"""

    monkeypatch.setattr(worker, "_boottime_ns_v1", lambda: _STARTED_NS + 1)
    assert {"action_code", "schema_version", "task_ref"} == worker._CONFIG_FIELDS
    assert {
        "action_code",
        "arguments",
        "credential_proof",
        "deadline_boottime_ns",
        "schema_version",
        "sequence",
        "started_boottime_ns",
        "task_ref",
    } == worker._REQUEST_FIELDS
    assert "ooxml_maximum_relationships" not in worker._DOCLING_ARGUMENT_FIELDS
    request = worker._verify_request(_signed_request(), invocation=_invocation())
    assert request["sequence"] == 1
    assert "work_directory_ref" not in request


@pytest.mark.skipif(sys.platform != "linux", reason="需要 Linux SOCK_SEQPACKET 与 SCM_RIGHTS")
@pytest.mark.parametrize("started_ns", [_STARTED_NS, (1 << 63) + 1])
def test_worker_serves_authenticated_request_with_decoded_clock_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, started_ns: int
) -> None:
    """监听与权限先于 socket 发布，认证消费链只解码一次时钟且保留完整正 uint64。

    参数:
        tmp_path（Path）表示本节点独占的输入与模拟 socket 名称目录。
        monkeypatch（pytest.MonkeyPatch）表示仅替换宿主身份检查和工具执行的夹具。
        started_ns（int）表示正常值或大于有符号 64 位上限的合法内部时钟。
    """

    deadline_ns = started_ns + 600 * 1_000_000_000
    request = _signed_request(deadline_ns=deadline_ns, extra={"started_boottime_ns": str(started_ns)})
    source = tmp_path / "input.pdf"
    source.write_bytes(b"x")
    monkeypatch.chdir(tmp_path)
    socket_path = Path("parser.sock")
    pending_socket = socket_path.with_name(".parser.sock.pending")
    observed: list[object] = []

    def execute(**arguments: object) -> tuple[dict[str, object], None]:
        """记录已认证执行截止；真实文档工具不属于本时钟交接节点。

        参数:
            arguments（object）表示由 worker 实际转交的执行参数。

        返回:
            tuple[dict[str, object], None]: 无输出 FD 的结构检查结果。
        """

        observed.append(arguments["deadline_ns"])
        return {"state": "checked"}, None

    monkeypatch.setattr(worker, "_boottime_ns_v1", lambda: started_ns + 1)
    monkeypatch.setattr(worker, "_SOCKET_PATH", socket_path)
    monkeypatch.setattr(worker, "_require_runtime_identity", lambda _action: None)
    monkeypatch.setattr(worker, "_require_socket_directory", lambda _path: None)
    monkeypatch.setattr(worker, "_require_private_directory", lambda _path: None)
    monkeypatch.setattr(worker, "_require_parent_peer", lambda _peer: None)
    monkeypatch.setattr(worker, "_clean_exact_work_files", lambda: None)
    monkeypatch.setattr(worker, "_execute", execute)
    sender, receiver = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    real_listener = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    connect_probe = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    original_umask = os.umask(0o077)
    try:
        def listen(backlog: int) -> None:
            """观察准备阶段尚不可见的最终名称与一次创建即固定的权限。"""
            assert not socket_path.exists()
            assert pending_socket.is_socket()
            assert stat.S_IMODE(pending_socket.stat().st_mode) == 0o660
            real_listener.listen(backlog)

        def accept() -> tuple[socket.socket, None]:
            """证明最终名称发布后能立即连接，再交给原认证消费链。"""
            assert not pending_socket.exists()
            assert stat.S_IMODE(socket_path.stat().st_mode) == 0o660
            connect_probe.settimeout(1)
            connect_probe.connect(os.fspath(socket_path))
            connected, _address = real_listener.accept()
            connected.close()
            return receiver, None

        sender.settimeout(1)
        with source.open("rb") as input_file:
            send_seqpacket_v1(sender, request, descriptors=(input_file.fileno(),), maximum_payload_bytes=65_536)
        # 真实监听 socket 验证发布即能连接；既有 seqpacket 承担认证、FD 和时钟交接。
        listener = SimpleNamespace(
            bind=real_listener.bind,
            listen=listen,
            accept=accept,
            close=real_listener.close,
        )
        monkeypatch.setattr(socket, "socket", lambda *_args, **_kwargs: listener)
        worker._serve_once(_invocation())
        raw, descriptors = receive_seqpacket_v1(sender, maximum_payload_bytes=65_536, maximum_descriptors=0)
        response = decode_canonical_json_object_v1(raw, field_name="authenticated parser response")
        assert not descriptors
        assert observed == [deadline_ns]
        assert response["failure_code"] is None
        assert response["result"] == {"state": "checked"}
        assert not socket_path.exists()
        assert not pending_socket.exists()
        assert os.umask(0o077) == 0o077
    finally:
        os.umask(original_umask)
        real_listener.close()
        connect_probe.close()
        sender.close()
        receiver.close()


@pytest.mark.parametrize(
    ("sequence", "extra", "proof_corrupted"),
    [
        (2, None, False),
        (True, None, False),
        (1, {"work_directory_ref": _TASK_REF}, False),
        (1, None, True),
    ],
)
def test_worker_rejects_sequence_extension_or_wrong_hmac(
    monkeypatch: pytest.MonkeyPatch,
    sequence: int,
    extra: dict[str, object] | None,
    proof_corrupted: bool,
) -> None:
    """闭集、固定序号与 NUL 域 HMAC 任一不符都拒绝。"""

    monkeypatch.setattr(worker, "_boottime_ns_v1", lambda: _STARTED_NS + 1)
    request = _signed_request(sequence=sequence, extra=extra)
    if proof_corrupted:
        document = dict(decode_canonical_json_object_v1(request, field_name="request"))
        document["credential_proof"] = "sha256:" + "0" * 64
        request = canonical_json_bytes_v1(document)
    with pytest.raises(worker.DocumentParserRuntimeFailure):
        worker._verify_request(request, invocation=_invocation())


@pytest.mark.parametrize("action", list(DocumentParserActionV1))
@pytest.mark.parametrize("extra_deadline_ns", [0, 1])
def test_worker_enforces_frozen_600_second_deadline_for_both_actions(
    monkeypatch: pytest.MonkeyPatch,
    action: DocumentParserActionV1,
    extra_deadline_ns: int,
) -> None:
    """两种动作都接受 600 秒边界，并拒绝再多 1ns 的旧合同漂移。"""

    monkeypatch.setattr(worker, "_boottime_ns_v1", lambda: _STARTED_NS + 1)
    request = _signed_request(
        action=action,
        deadline_ns=_DEADLINE_NS + extra_deadline_ns,
    )
    if extra_deadline_ns:
        with pytest.raises(worker.DocumentParserRuntimeFailure, match="request_identity_mismatch"):
            worker._verify_request(request, invocation=_invocation(action))
    else:
        assert worker._verify_request(request, invocation=_invocation(action))["deadline_boottime_ns"] == _DEADLINE_NS


def test_worker_response_has_exact_contract_fields_and_response_domain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """响应不携带旧工作目录字段，并用独立响应域认证。"""

    completed_ns = _STARTED_NS + 2
    monkeypatch.setattr(worker, "_boottime_ns_v1", lambda: completed_ns)
    raw = worker._response(
        invocation=_invocation(),
        request_digest="sha256:" + "3" * 64,
        result={},
        failure_code=None,
        started_ns=_STARTED_NS,
        deadline_ns=_DEADLINE_NS,
    )
    response = dict(decode_canonical_json_object_v1(raw, field_name="response"))
    assert set(response) == {
        "action_code",
        "completed_boottime_ns",
        "failure_code",
        "outcome",
        "request_digest",
        "response_proof",
        "result",
        "schema_version",
        "sequence",
        "task_ref",
    }
    proof = response.pop("response_proof")
    expected = (
        "sha256:"
        + hmac.new(
            _CREDENTIAL,
            worker._RESPONSE_HMAC_DOMAIN + canonical_json_bytes_v1(response),
            sha256,
        ).hexdigest()
    )
    assert isinstance(proof, str)
    assert hmac.compare_digest(proof, expected)
    assert response["completed_boottime_ns"] == str(completed_ns)


def test_worker_rejects_integer_alias_for_frozen_docling_boolean() -> None:
    """JSON 整数 0 不能借助 Python 的 ``0 == False`` 绕过冻结布尔类型。"""

    arguments: dict[str, object] = {
        "archive_maximum_expanded_bytes": 1_073_741_824,
        "archive_maximum_expansion_ratio": 100,
        "archive_maximum_members": 10_000,
        "canonical_output_maximum_bytes": 524_288_000,
        "container_inventory_digest": None,
        "file_timeout_seconds": 600,
        "input_digest": "sha256:" + "1" * 64,
        "media_type": "text_pdf",
        "ocr_enabled": 0,
        "parser_identity_digest": "sha256:" + "2" * 64,
        "parser_policy_digest": "sha256:" + "3" * 64,
        "pdf_maximum_pages": 2_000,
        "plugins_enabled": False,
        "probe_inventory_digest": "sha256:" + "4" * 64,
        "runtime_download_enabled": False,
        "xlsx_maximum_nonempty_cells": 1_000_000,
        "xlsx_maximum_sheets": 200,
    }

    with pytest.raises(worker.DocumentParserRuntimeFailure, match="docling_policy_mismatch"):
        worker._require_docling_policy(arguments)


@pytest.mark.parametrize("structure_valid", [False, True])
def test_worker_reports_known_page_limit_as_format_failure(structure_valid: bool) -> None:
    """超限页数是格式拒绝的已知事实；只禁止将超限文件声明为结构检查成功。"""

    def result() -> Mapping[str, object]:
        return worker._pdf_structure_result(
            arguments={
                "input_digest": "sha256:" + "1" * 64,
                "input_size_bytes": 1,
                "pdf_structure_runtime_identity_digest": "sha256:" + "2" * 64,
            },
            parse_exit_code=2,
            page_count=2_001,
            encrypted=False,
            structure_valid=structure_valid,
            active_content=False,
            embedded_content=False,
            object_inventory_digest=None,
        )
    if structure_valid:
        with pytest.raises(worker.DocumentParserRuntimeFailure, match="document_parser_input_invalid"):
            result()
    else:
        assert result()["page_count"] == 2_001


@pytest.mark.parametrize(
    ("images", "form_depth", "failure"),
    [(0, 0, None), (1, 0, None), (2, 20, None), (2, 20, "budget"), (1, 1, "cycle")],
)
def test_docling_source_inventory_and_real_resource_observer_keep_image_limits(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    images: int,
    form_depth: int,
    failure: str | None,
) -> None:
    """原页对象独立于布局漏图，真实候选和资源观察保留文字、图片跳过及失败清理。"""

    work_root = tmp_path / "work"
    work_root.mkdir(mode=0o700)
    input_path = work_root / "input.pdf"
    input_path.write_bytes(b"%PDF-1.7\n")
    output_path = work_root / "candidate.tar"
    document = object()
    conversion = SimpleNamespace(document=document, status=SimpleNamespace(name="SUCCESS"))
    resource_probe = SimpleNamespace(
        RUSAGE_SELF=0,
        getrusage=lambda _target: SimpleNamespace(ru_maxrss=4),
    )
    closed: list[str] = []
    image_refs = list(range(100, 100 + images))
    nodes: dict[int, tuple[int, list[int]]] = {ref: (3, []) for ref in image_refs}
    roots = image_refs
    for index in range(form_depth):
        ref = 200 + index
        nodes[ref] = (5, roots)
        roots = [ref]
    if failure == "cycle":
        nodes[roots[0]] = (5, roots)
    elif images:
        # 两条资源路径返回同一原生图片句柄，只登记一次；跨页句柄则不共用此去重集。
        nodes[300] = (5, image_refs)
        roots = [*roots, 300]

    def native_ref(raw: object) -> int:
        assert isinstance(raw, ctypes.c_void_p) and raw.value is not None
        return raw.value

    class SourcePage:
        raw = ctypes.c_void_p(1)

        def close(self) -> None:
            closed.append("page")

    class SourceDocument:
        def __len__(self) -> int:
            return 1

        def __getitem__(self, index: int) -> SourcePage:
            assert index == 0
            return SourcePage()

        def close(self) -> None:
            closed.append("document")

    def open_source(path: Path) -> SourceDocument:
        assert path == input_path
        return SourceDocument()

    for name, value in {
        "FPDFPage_CountObjects": lambda _raw: len(roots),
        "FPDFPage_GetObject": lambda _raw, index: ctypes.c_void_p(roots[index]),
        "FPDFPageObj_GetType": lambda raw: nodes[native_ref(raw)][0],
        "FPDFFormObj_CountObjects": lambda raw: len(nodes[native_ref(raw)][1]),
        "FPDFFormObj_GetObject": lambda raw, index: ctypes.c_void_p(nodes[native_ref(raw)][1][index]),
    }.items():
        monkeypatch.setattr(pdfium.raw, name, value)
    monkeypatch.setattr(pdfium, "PdfDocument", open_source)
    if failure == "budget":
        monkeypatch.setattr(worker, "_PDF_MAXIMUM_SOURCE_OBJECTS", 2)

    def lazy_nodes(
        selected: object, *, source_path: Path | None = None, media_type: ImportMediaTypeV1 | None = None,
        package: object = None, deadline_ns: int | None = None, visual_nodes: object = (),
    ) -> Iterator[DoclingCanonicalNodeV1]:
        """为真实资源观察提供单个惰性 PDF 节点。

        参数:
            selected（object）表示本例唯一的 PDF 文档替身。
            source_path（Path | None）表示本例的固定 PDF 来源。

        产出:
            DoclingCanonicalNodeV1: 在 writer 消费时才产生的规范文本节点。
        """

        assert selected is document
        assert source_path == input_path and media_type is ImportMediaTypeV1.TEXT_PDF
        assert package is None and deadline_ns is not None
        yield DoclingCanonicalNodeV1(
            material_kind="prose",
            node_path=("document", "paragraph-000001"),
            canonical_utf8="真实工作集。".encode(),
        )

    monkeypatch.setattr(worker, "_WORK_ROOT", work_root)
    monkeypatch.setattr(worker, "_RESOURCE", resource_probe)
    monkeypatch.setattr(worker, "_remaining_seconds", lambda _deadline: 1.0)

    def convert(**_kwargs: object) -> object:
        assert closed == ["page", "document"]
        return conversion

    # 本用例验证布局管线及其独立媒体统计；其伪 PDF 只提供对象清单。
    monkeypatch.setattr(worker, "read_single_column_pdf_v1", lambda *_args: None)
    monkeypatch.setattr(worker, "_convert_with_docling", convert)
    monkeypatch.setattr(worker, "_page_count", lambda *_args, **_kwargs: 1)
    monkeypatch.setattr(worker, "_document_kind_counts", lambda _document: (0, 0))
    monkeypatch.setattr(worker, "_iter_docling_nodes", lazy_nodes)
    arguments = _docling_arguments(input_path, ImportMediaTypeV1.TEXT_PDF)
    if failure:
        code = (
            "pdf_structure_object_inventory_limit_exceeded"
            if failure == "budget"
            else "docling_pdf_media_inventory_unverifiable"
        )
        with pytest.raises(worker.DocumentParserRuntimeFailure, match=code):
            worker._run_docling(
                input_path=input_path, output_path=output_path, arguments=arguments, deadline_ns=_DEADLINE_NS
            )
        assert closed == ["page", "document"]
        assert not output_path.exists() and not (work_root / ".candidate.tar.parts").exists()
        return
    result = worker._run_docling(
        input_path=input_path, output_path=output_path, arguments=arguments, deadline_ns=_DEADLINE_NS
    )

    assert result["output_size_bytes"] == output_path.stat().st_size
    assert result["media_count"] == images and closed == ["page", "document"]
    with tarfile.open(output_path, mode="r:") as archive:
        manifest_stream = archive.extractfile("manifest.json")
        assert manifest_stream is not None
        manifest = decode_canonical_json_object_v1(manifest_stream.read(), field_name="manifest")
    # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
    completeness = cast(dict[str, object], manifest["parse_completeness_candidate"])
    media = completeness["media_counts"]
    assert isinstance(media, dict)
    assert media["observed"] == media["skipped"] == images and media["parsed"] == 0
    assert completeness["status"] == ("complete_with_known_limitations" if images else "complete")
    assert completeness["degradation_codes"] == (["images_not_interpreted"] if images else [])
    # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
    resource_usage = cast(dict[str, object], completeness["resource_usage"])
    # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
    assert cast(int, resource_usage["peak_temp_bytes"]) > input_path.stat().st_size


@pytest.mark.parametrize(("unread_media", "complete", "section"), [
    (True, True, "document"), (False, True, "header"), (True, False, "footer"), (True, None, "document"),
])
def test_office_repeated_images_keep_locations_and_unread_media(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, unread_media: bool, complete: bool | None, section: str,
) -> None:
    """实际 ZIP 名称与规范关系共用同图回执；组合图、嵌套锚点、孤立及非栅格媒体保持各自身份。"""
    work_root = tmp_path / "work"
    work_root.mkdir(mode=0o700)
    input_path, output_path = work_root / "input.docx", work_root / "candidate.tar"
    namespace = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    package_namespace = "http://schemas.openxmlformats.org/package/2006"
    encoded = BytesIO()
    Image.new("RGBA", (1, 1), (0, 0, 0, 0)).save(encoded, format="PNG")
    png = encoded.getvalue()
    extra_targets = {"vector": "figure.emf", "other": "b.png", "unknown": "unknown.xml"} if unread_media else {}
    image_name = "image_part/" + "图" * 35 + " 片.png"
    targets = {"same": image_name, **extra_targets}
    owner = f"word/{section}.xml"
    references = ("same", "same", *extra_targets)
    drawings = [f'<wp:inline><a:blip r:embed="{ref}"/></wp:inline>' for ref in references]
    drawings[0] = (
        '<wp:inline><wp:docPr id="10" name="group" title="组合对象"/>'
        '<a:graphic><a:graphicData><wpg:wgp><wpg:cNvGrpSpPr/><wpg:grpSpPr/>'
        + ''.join(
            f'<pic:pic><pic:nvPicPr><pic:cNvPr id="{index}" name="image-{index}" title="{caption}"/>'
            '<pic:cNvPicPr/></pic:nvPicPr><pic:blipFill><a:blip r:embed="same"/>'
            '</pic:blipFill><pic:spPr/></pic:pic>'
            for index, caption in enumerate(("甲公司收入", "乙公司亏损"), 11)
        ) + '</wpg:wgp></a:graphicData></a:graphic></wp:inline>'
    )
    drawings[1] = (
        '<wp:anchor><wp:docPr id="1" name="textbox" title="文本框容器"/>'
        '<a:graphic><a:graphicData><wps:wsp><wps:txbx><w:txbxContent>'
        '<w:p><w:r><w:drawing><wp:inline><wp:docPr id="2" name="nested" title="框内图片"/>'
        '<a:blip r:embed="same"/></wp:inline></w:drawing></w:r></w:p>'
        '</w:txbxContent></wps:txbx></wps:wsp></a:graphicData></a:graphic></wp:anchor>'
    )
    media_parts = {image_name: png}
    if unread_media:
        media_parts.update({"b.png": png, "orphan.png": png,
                            "figure.emf": b"unsupported vector image", "unknown.xml": b"<unknown/>"})
    with zipfile.ZipFile(input_path, "w") as archive:
        archive.writestr("[Content_Types].xml", (
            f'<Types xmlns="{package_namespace}/content-types">'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="png" ContentType="image/png"/>'
            '<Default Extension="emf" ContentType="image/emf"/>'
            '<Override PartName="/word/document.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            + (f'<Override PartName="/{owner}" '
               f'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.{section}+xml"/>'
               if section != "document" else '')
            + '</Types>'
        ))
        archive.writestr("_rels/.rels", (
            f'<Relationships xmlns="{package_namespace}/relationships">'
            f'<Relationship Id="main" Type="{namespace}/officeDocument" Target="word/document.xml"/>'
            '</Relationships>'
        ))
        root_tag = "document" if section == "document" else "hdr" if section == "header" else "ftr"
        archive.writestr(owner, (
            f'<w:{root_tag} xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
            'xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing" '
            'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
            'xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture" '
            'xmlns:wps="http://schemas.microsoft.com/office/word/2010/wordprocessingShape" '
            'xmlns:wpg="http://schemas.microsoft.com/office/word/2010/wordprocessingGroup" '
            f'xmlns:r="{namespace}">' + ('<w:body>' if section == "document" else '')
            + '<w:p><w:r><w:t>正文。</w:t></w:r></w:p>'
            + ''.join(f'<w:p><w:r><w:drawing>{drawing}</w:drawing></w:r></w:p>' for drawing in drawings)
            + ('</w:body>' if section == "document" else '') + f'</w:{root_tag}>'
        ))
        archive.writestr(f"word/_rels/{section}.xml.rels", (
            f'<Relationships xmlns="{package_namespace}/relationships">'
            + ''.join(f'<Relationship Id="{ref}" Type="{namespace}/image" Target="media/{target}"/>'
                      for ref, target in targets.items())
            + '</Relationships>'
        ))
        if section != "document":
            archive.writestr("word/document.xml", (
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
                f'xmlns:r="{namespace}"><w:body><w:sectPr><w:{section}Reference r:id="section"/>'
                '</w:sectPr></w:body></w:document>'
            ))
            archive.writestr("word/_rels/document.xml.rels", (
                f'<Relationships xmlns="{package_namespace}/relationships"><Relationship Id="section" '
                f'Type="{namespace}/{section}" Target="{section}.xml"/></Relationships>'
            ))
        for part, content in media_parts.items():
            archive.writestr(f"word/media/{part}", content)

    # 固定布局输出，插图提取、解码和归档沿用实际解析路径。
    document = SimpleNamespace(iterate_items=lambda: iter([
        SimpleNamespace(label="text", text="正文。"),
        *(SimpleNamespace(label="picture") for _ in references),
    ]))
    conversion = SimpleNamespace(document=document, status=SimpleNamespace(name="SUCCESS"))
    monkeypatch.setattr(worker, "_RESOURCE", SimpleNamespace(
        RUSAGE_SELF=0, getrusage=lambda _target: SimpleNamespace(ru_maxrss=4)))
    monkeypatch.setattr(worker, "_WORK_ROOT", work_root)
    monkeypatch.setattr(worker, "_remaining_seconds", lambda _deadline: 1.0)
    monkeypatch.setattr(worker, "_convert_with_docling", lambda **_kwargs: conversion)
    calls = 0

    def recognize(pixels: bytes, describe: bool) -> VisualReading:
        nonlocal calls
        with Image.open(BytesIO(pixels)) as image:
            assert describe and image.mode == "RGB" and image.getpixel((0, 0)) == (255, 255, 255)
        calls += 1
        return VisualReading(
            complete=bool(complete),
            blocks=(VisualText(method="visual", model_ref="fixture", revision=1, deployment="a" * 64,
                               text="图片说明。"),) if complete is not None else (),
        )

    result = worker._run_docling(
        input_path=input_path, output_path=output_path,
        arguments=_docling_arguments(input_path, ImportMediaTypeV1.DOCX),
        deadline_ns=_DEADLINE_NS, recognize=recognize,
    )
    observed = 7 if unread_media else 3
    positions = (1, 2, 3, 5) if unread_media else (1, 2, 3)
    anchors = (1, 1, 3, 5) if unread_media else (1, 1, 3)
    assert calls == (2 if unread_media else 1) and result["media_count"] == observed
    with tarfile.open(output_path, "r:") as candidate:
        manifest_stream = candidate.extractfile("manifest.json")
        structure_stream = candidate.extractfile("structure.json")
        canonical_stream = candidate.extractfile("canonical.txt")
        assert manifest_stream is not None and structure_stream is not None and canonical_stream is not None
        manifest = decode_canonical_json_object_v1(manifest_stream.read(), field_name="manifest")
        structure = decode_canonical_json_object_v1(structure_stream.read(), field_name="structure")
        canonical = canonical_stream.read().decode("utf-8")
    assert canonical.count("框内图片") == 1 and "文本框容器" not in canonical
    assert canonical.count("甲公司收入") == canonical.count("乙公司亏损") == 1 and "组合对象" not in canonical
    completeness = cast(dict[str, object], manifest["parse_completeness_candidate"])
    parsed = len(positions) if complete else 0
    media_counts = cast(dict[str, int], completeness["media_counts"])
    assert (media_counts["observed"], media_counts["parsed"], media_counts["skipped"]) == (
        observed, parsed, observed - parsed,
    )
    assert completeness["status"] == ("complete" if observed == parsed else "complete_with_known_limitations")
    assert completeness["degradation_codes"] == ([] if observed == parsed else ["images_not_interpreted"])
    marker = "visual-unit" if complete else "visual-partial"
    paths = [row["node_path"] for row in cast(list[dict[str, list[str]]], structure["nodes"])
             if marker in row["node_path"]]
    assert all(path[:7] == ["document", "picture", "part", "2", "word", f"{section}.xml", "image_part"]
               and all(len(segment) <= 255 for segment in path) for path in paths)
    assert [path[-10] for path in paths] == [f"anchor-{ordinal}" for ordinal in (
        anchors if complete is not None else ())]
    expected_targets = [image_name] * 3 + (["b.png"] if unread_media else [])
    assert [unquote("".join(path[7:-10])) for path in paths] == [
        quote("word/media/" + target, safe="/") for target in (expected_targets if complete is not None else ())]
    captions = [row["node_path"] for row in cast(list[dict[str, list[str]]], structure["nodes"])
                if row["node_path"][-1] == "author-caption"]
    assert len(captions) == 3 and all(unquote("".join(path[7:-2])) == quote(
        "word/media/" + image_name, safe="/") for path in captions)
    assert [path[-8] for path in paths] == ([str(ordinal) for ordinal in positions] if complete is not None else [])
    units = [row for row in cast(list[dict[str, object]], structure["source_units"]) if row["unit_kind"] == "media"]
    assert units == [
        {"unit_kind": "media", "ordinal": ordinal,
         "outcome": "parsed" if complete and ordinal in positions else "skipped"}
        for ordinal in range(1, observed + 1)
    ]


@pytest.mark.skipif(sys.platform != "linux", reason="需要 Linux SOCK_SEQPACKET 与 SCM_RIGHTS")
def test_worker_receives_one_seqpacket_input_descriptor(tmp_path: Path) -> None:
    """worker 通过单个数据包取得唯一只读 FD，并接管其关闭责任。"""

    source_path = tmp_path / "source.bin"
    source_path.write_bytes(b"x")
    source = os.open(source_path, os.O_RDONLY | os.O_CLOEXEC)
    sender, receiver = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    received: int | None = None
    try:
        send_seqpacket_v1(
            sender,
            _signed_request(),
            descriptors=(source,),
            maximum_payload_bytes=65_536,
        )
        payload, received = worker._receive_request(receiver)
        assert payload == _signed_request()
        assert os.pread(received, 1, 0) == b"x"
    finally:
        if received is not None:
            os.close(received)
        os.close(source)
        sender.close()
        receiver.close()


@_requires_posix_fd_transport
def test_worker_seals_parser_output_before_descriptor_delivery(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """规范候选必须以零链接、只读、四 seal memfd 交给父工作器。"""

    assert _FCNTL is not None
    payload = b"canonical-output"
    output_path = tmp_path / "candidate.tar"
    output_path.write_bytes(payload)
    monkeypatch.setattr(worker, "_boottime_ns_v1", lambda: _STARTED_NS + 1)
    descriptor = worker._seal_parser_output_v1(
        output_path,
        result={
            "output_digest": "sha256:" + sha256(payload).hexdigest(),
            "output_size_bytes": len(payload),
        },
        deadline_ns=_DEADLINE_NS,
    )
    try:
        identity = os.fstat(descriptor)
        assert identity.st_nlink == 0
        assert os.pread(descriptor, len(payload), 0) == payload
        assert int(_FCNTL.fcntl(descriptor, _FCNTL.F_GET_SEALS)) == worker._required_memfd_seals_v1()
    finally:
        os.close(descriptor)


@pytest.mark.skipif(os.name != "posix", reason="FIFO 类型和非阻塞打开需要 POSIX")
@pytest.mark.parametrize("boundary", [
    "fixed_input",
    pytest.param("parser_output", marks=pytest.mark.skipif(
        not hasattr(os, "memfd_create"), reason="候选输出封存需要 memfd",
    )),
])
def test_worker_rejects_fifo_before_waiting_for_an_external_writer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    boundary: str,
) -> None:
    """固定输入和候选输出均拒绝真实 FIFO，不在身份检查前等待外部写端。"""
    path = tmp_path / "unexpected-pipe"
    os.mkfifo(path, mode=0o400)
    original_open = os.open
    acquired: list[int] = []

    def open_candidate(opened_path: Path, flags: int, mode: int = 0o777) -> int:
        """调用真实 os.open 前先核 O_NONBLOCK，避免测试阻塞；随后执行真实 FD 身份检查。"""
        assert opened_path == path
        assert flags & os.O_NONBLOCK, "必须先非阻塞取得句柄才能拒绝非普通文件"
        descriptor = original_open(opened_path, flags, mode)
        acquired.append(descriptor)
        return descriptor

    monkeypatch.setattr(os, "open", open_candidate)
    expected = (
        "document_parser_fixed_input_identity_invalid"
        if boundary == "fixed_input"
        else "document_parser_output_invalid"
    )
    with pytest.raises(worker.DocumentParserRuntimeFailure, match="^" + expected + "$"):
        if boundary == "fixed_input":
            worker._read_fixed_file(path, maximum=32, expected_mode=0o400)
        else:
            worker._seal_parser_output_v1(
                path,
                result={"output_digest": "sha256:" + sha256(b"x").hexdigest(), "output_size_bytes": 1},
                deadline_ns=_DEADLINE_NS,
            )
    assert len(acquired) == 1 and path.is_fifo()
    with pytest.raises(OSError) as closed:
        os.fstat(acquired[0])
    assert closed.value.errno == errno.EBADF


@pytest.mark.skipif(os.name != "posix", reason="固定文件身份检查需要 POSIX 文件描述符")
def test_worker_fixed_input_keeps_exact_bytes_and_readonly_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """非阻塞打开不改变普通文件的原字节、只读权限及读取前后身份。"""
    payload = bytes(range(32))
    path = tmp_path / "fixed-input"
    path.write_bytes(payload)
    path.chmod(0o400)
    before = path.stat()
    monkeypatch.setattr(worker, "DOCUMENT_PARSER_UID_V1", os.geteuid())
    monkeypatch.setattr(worker, "DOCUMENT_PARSER_GID_V1", os.getegid())
    assert worker._read_fixed_file(path, maximum=len(payload), expected_mode=0o400) == payload
    after = path.stat()
    assert (before.st_dev, before.st_ino, before.st_mode, before.st_size) == (
        after.st_dev,
        after.st_ino,
        after.st_mode,
        after.st_size,
    )


@pytest.mark.skipif(os.name != "posix", reason="固定文件身份检查需要 POSIX 文件描述符")
@pytest.mark.parametrize("invalid_kind", ["empty", "oversized", "writable", "directory", "symlink", "hardlink"])
def test_worker_fixed_input_preserves_existing_rejection_rules(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    invalid_kind: str,
) -> None:
    """非阻塞打开不能让大小、权限、链接和普通文件约束降级为仅能读取即可。"""
    path = tmp_path / "fixed-input"
    target = tmp_path / "original"
    target.write_bytes(b"data")
    target.chmod(0o400)
    if invalid_kind == "directory":
        path.mkdir()
    elif invalid_kind == "symlink":
        path.symlink_to(target)
    elif invalid_kind == "hardlink":
        os.link(target, path)
    else:
        path.write_bytes(b"" if invalid_kind == "empty" else b"data")
        path.chmod(0o600 if invalid_kind == "writable" else 0o400)
    before = path.lstat()
    monkeypatch.setattr(worker, "DOCUMENT_PARSER_UID_V1", os.geteuid())
    monkeypatch.setattr(worker, "DOCUMENT_PARSER_GID_V1", os.getegid())
    expected = (
        "document_parser_fixed_input_unavailable"
        if invalid_kind == "symlink"
        else "document_parser_fixed_input_identity_invalid"
    )
    with pytest.raises(worker.DocumentParserRuntimeFailure, match="^" + expected + "$"):
        worker._read_fixed_file(path, maximum=1 if invalid_kind == "oversized" else 32, expected_mode=0o400)
    after = path.lstat()
    assert (before.st_dev, before.st_ino, before.st_mode) == (after.st_dev, after.st_ino, after.st_mode)
    assert target.read_bytes() == b"data"


def test_scan_requires_readable_content_without_hiding_mixed_text(tmp_path: Path) -> None:
    """纯扫描件空结果给出稳定诊断，有文字层的文档仍可跳过空白插图。"""
    source = tmp_path / "page.pdf"
    with Image.new("RGB", (96, 64), "white") as blank:
        blank.save(source, "PDF")

    def empty(_body: bytes, _describe: bool) -> VisualReading:
        """识别服务没有交付可核对的文字。"""
        return VisualReading()

    assert worker._image_only_pdf(source)
    with pytest.raises(worker.DocumentParserRuntimeFailure) as caught:
        list(worker._pdf_visual_nodes(source, [1], empty, scans_only=True))
    assert worker._parse_issue(caught.value.failure_code).reason_code == "document_scan_text_unavailable"
    assert not list(worker._pdf_visual_nodes(source, [1], empty))
