"""从冻结候选读取项目镜像、解析镜像与恶意文件扫描器的真实 owner。"""

from __future__ import annotations

import json
import os
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import Final

from agent_contracts.deployment.clamav import CLAMAV_PROTOCOL_V1
from agent_contracts.deployment.repository_path import is_canonical_deployment_repository_path
from scripts.knowledge_base._build_input_primitives import (
    canonical_json_digest,
    sha256_bytes,
    stable_file_identity,
)

_DIGEST: Final[re.Pattern[str]] = re.compile(r"sha256:[0-9a-f]{64}")
_PLAIN_DIGEST: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{64}")
_PROJECT_BINDING_ID: Final[str] = "knowledge-project-service-image-digest"
_PARSER_BINDING_ID: Final[str] = "docling-worker-image-digest"
_PARSER_COMPONENT_ID: Final[str] = "docling-parser-2.146.0"
_SCANNER_COMPONENT_ID: Final[str] = "clamav-malware-scanner-1.5.4"
_NOFOLLOW: Final[int] = int(getattr(os, "O_NOFOLLOW", 0))
_CLOEXEC: Final[int] = int(getattr(os, "O_CLOEXEC", 0))
_BINARY: Final[int] = int(getattr(os, "O_BINARY", 0))
_PROJECT_EVIDENCE_FIELDS: Final[tuple[str, ...]] = (
    "base_image_linux_amd64_manifest_digest",
    "containerfile_sha256",
    "dependency_lock_digest",
    "final_linux_amd64_manifest_digest",
    "final_oci_index_digest",
    "source_commit",
    "source_inventory_digest",
)
_PARSER_EVIDENCE_FIELDS: Final[tuple[str, ...]] = (
    "base_image_linux_amd64_manifest_digest",
    "containerfile_sha256",
    "final_linux_amd64_manifest_digest",
    "final_oci_index_digest",
    "model_inventory_digest",
    "offline_build_proof_digest",
    "parser_policy_digest",
    "wheel_inventory_digest",
)


class ImportWorkerImageBuildInputsError(RuntimeError):
    """冻结文件不稳定，或真实 owner 不能形成唯一构建输入。"""


@dataclass(frozen=True, slots=True)
class LockedFileV1:
    """候选锁定的相对文件及内容摘要。"""

    relative_path: str
    sha256: str
    file_id: str | None = None


@dataclass(frozen=True, slots=True)
class LockedRuntimeToolsV1:
    """项目运行工具所复用的唯一 OCI 组件与固定文件映射。"""

    component_id: str
    oci_index_digest: str
    manifest_digest: str
    files: tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class LockedProjectImageV1:
    """项目服务镜像 binding 已登记的构建输入。"""

    binding_id: str
    frozen_input_digest: str
    base_image_reference: str
    base_image_manifest_digest: str
    containerfile_path: str
    source_include_patterns: tuple[str, ...]
    dependency_lock_paths: tuple[str, ...]
    internal_module_codes: tuple[str, ...]
    required_evidence_fields: tuple[str, ...]
    runtime_tools: LockedRuntimeToolsV1


@dataclass(frozen=True, slots=True)
class LockedParserImageV1:
    """Docling 解析镜像 binding 及其已登记 wheel、模型与策略。"""

    binding_id: str
    frozen_input_digest: str
    base_image_reference: str
    base_image_manifest_digest: str
    containerfile_path: str
    required_evidence_fields: tuple[str, ...]
    component_id: str
    component_version: str
    protocol_id: str
    wheels: tuple[LockedFileV1, ...]
    model_files: tuple[LockedFileV1, ...]
    parser_policy: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class LockedScannerImageV1:
    """ClamAV 上游 OCI component；不存在第二个自建扫描镜像。"""

    component_id: str
    image_reference: str
    oci_index_digest: str
    linux_amd64_manifest_digest: str
    protocol_id: str
    fixed_parameters: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class ImportWorkerImageBuildInputsV1:
    """从调用方已按发布真源选定的冻结候选读取镜像 owner。"""

    candidate_lock_digest: str
    version_manifest_digest: str
    project: LockedProjectImageV1
    parser: LockedParserImageV1
    scanner: LockedScannerImageV1


def read_import_worker_image_build_inputs_v1(
    *,
    candidate_lock: Path,
    version_manifest: Path,
) -> ImportWorkerImageBuildInputsV1:
    """稳定读取候选与 SHA256SUMS，并解析两个 binding 和一个上游 component。

    参数:
        candidate_lock（Path）表示当前知识库版本候选锁的绝对路径。
        version_manifest（Path）表示必须精确绑定候选锁字节的版本摘要清单路径。

    返回:
        ImportWorkerImageBuildInputsV1: 经摘要、结构和证据字段验证的项目、解析器与扫描器构建输入。
    """

    candidate_raw = _read_stable_regular(candidate_lock, maximum_bytes=8 * 1024 * 1024)
    manifest_raw = _read_stable_regular(version_manifest, maximum_bytes=1 * 1024 * 1024)
    return parse_import_worker_image_build_inputs_v1(candidate_raw, manifest_raw)


def parse_import_worker_image_build_inputs_v1(
    candidate_raw: bytes, manifest_raw: bytes,
) -> ImportWorkerImageBuildInputsV1:
    """解析当次已固定的候选与摘要清单原字节，供发行与现场查询共用同一合同。"""

    if len(candidate_raw) > 8 * 1024**2 or len(manifest_raw) > 1024**2:
        raise ImportWorkerImageBuildInputsError("candidate_input_size_invalid")
    candidate_digest = sha256_bytes(candidate_raw)
    manifest_digest = sha256_bytes(manifest_raw)
    _require_manifest_candidate_binding(manifest_raw, candidate_digest)
    try:
        document = json.loads(candidate_raw)
    except (UnicodeError, json.JSONDecodeError):
        raise ImportWorkerImageBuildInputsError("candidate_lock_invalid") from None
    root = _mapping(document, "candidate lock")
    project_binding, parser_binding = read_image_build_bindings_v1(root)
    return ImportWorkerImageBuildInputsV1(
        candidate_lock_digest=candidate_digest,
        version_manifest_digest=manifest_digest,
        project=_project_image(root, project_binding),
        parser=_parser_image(root, parser_binding),
        scanner=_scanner_image(root),
    )


def read_image_build_bindings_v1(
    root: Mapping[str, object],
) -> tuple[tuple[Mapping[str, object], str], tuple[Mapping[str, object], str]]:
    """合同检查和实际构建共用绑定字段、引用顺序与内容身份；不要求模型或容器资产。"""
    bindings = _mapping(root.get("derived_bindings"), "derived bindings")
    project_binding = _binding(
        root,
        _mapping(bindings.get(_PROJECT_BINDING_ID), _PROJECT_BINDING_ID),
        binding_id=_PROJECT_BINDING_ID,
        procedure_id="bind:knowledge-project-service-image-digest:v1",
        required_evidence_fields=_PROJECT_EVIDENCE_FIELDS,
    )
    parser_binding = _binding(
        root,
        _mapping(bindings.get(_PARSER_BINDING_ID), _PARSER_BINDING_ID),
        binding_id=_PARSER_BINDING_ID,
        procedure_id="bind:docling-worker-image-digest:v1",
        required_evidence_fields=_PARSER_EVIDENCE_FIELDS,
    )
    return project_binding, parser_binding


def _binding(
    root: Mapping[str, object],
    value: Mapping[str, object],
    *,
    binding_id: str,
    procedure_id: str,
    required_evidence_fields: tuple[str, ...],
) -> tuple[Mapping[str, object], str]:
    refs = _string_tuple(value.get("input_identity_refs"), "input identity refs")
    evidence_fields = _string_tuple(value.get("required_evidence_fields"), "required evidence fields")
    if (
        value.get("binding_id") != binding_id
        or value.get("procedure_id") != procedure_id
        or value.get("kind") != "artifact_binding"
        or value.get("verification_mode") != "content_digest"
        or evidence_fields != required_evidence_fields
        or refs != tuple(sorted(set(refs)))
    ):
        raise ImportWorkerImageBuildInputsError("image_binding_contract_invalid")
    resolved = [{"identity_ref": ref, "value": _resolve_pointer(root, ref)} for ref in refs]
    digest_input = {
        "build_inputs": _mapping(value.get("build_inputs"), "build inputs"),
        "input_identity_refs": resolved,
    }
    return value, canonical_json_digest(digest_input)


def _project_image(
    root: Mapping[str, object], binding_and_digest: tuple[Mapping[str, object], str],
) -> LockedProjectImageV1:
    binding, frozen_input_digest = binding_and_digest
    build = _mapping(binding.get("build_inputs"), "project build inputs")
    expected_fields = {
        "base_image",
        "containerfile_path",
        "source_include_patterns",
        "dependency_lock_paths",
        "internal_module_codes",
        "untracked_input_forbidden",
        "out_of_scope_path_forbidden",
        "network_download_during_build_forbidden",
        "runtime_tools",
    }
    base = _mapping(build.get("base_image"), "project base image")
    if (
        set(build) != expected_fields
        or set(base) != {"reference", "linux_amd64_manifest_digest"}
        or build.get("untracked_input_forbidden") is not True
        or build.get("out_of_scope_path_forbidden") is not True
        or build.get("network_download_during_build_forbidden") is not True
    ):
        raise ImportWorkerImageBuildInputsError("project_image_build_inputs_invalid")
    return LockedProjectImageV1(
        binding_id=_PROJECT_BINDING_ID,
        frozen_input_digest=frozen_input_digest,
        base_image_reference=_text(base.get("reference"), "project base reference"),
        base_image_manifest_digest=_digest(base.get("linux_amd64_manifest_digest"), "project base digest"),
        containerfile_path=_safe_relative(build.get("containerfile_path"), "project containerfile"),
        source_include_patterns=_string_tuple(build.get("source_include_patterns"), "source include patterns"),
        dependency_lock_paths=_safe_relative_tuple(build.get("dependency_lock_paths"), "dependency lock paths"),
        internal_module_codes=_string_tuple(build.get("internal_module_codes"), "internal module codes"),
        required_evidence_fields=_PROJECT_EVIDENCE_FIELDS,
        runtime_tools=_runtime_tools(root, binding, build.get("runtime_tools")),
    )


def _runtime_tools(
    root: Mapping[str, object], binding: Mapping[str, object], value: object,
) -> LockedRuntimeToolsV1:
    """工具输入只引用既有 Restic component，来源文件映射进入 binding 身份。"""

    config = _mapping(value, "project runtime tools")
    component_ref = "#/components/restic-backup-0.19.1"
    files = config.get("files")
    if (
        set(config) != {"component_ref", "files"} or config.get("component_ref") != component_ref
        or component_ref not in _string_tuple(binding.get("input_identity_refs"), "project identity refs")
        or not isinstance(files, list) or not files
    ):
        raise ImportWorkerImageBuildInputsError("project_runtime_tools_invalid")
    mapped: list[tuple[str, str]] = []
    for item in files:
        row = _mapping(item, "runtime tool file")
        if set(row) != {"source_path", "target_path"}:
            raise ImportWorkerImageBuildInputsError("project_runtime_tools_invalid")
        mapped.append((
            _safe_relative(row["source_path"], "tool source"),
            _safe_relative(row["target_path"], "tool target"),
        ))
    if len({target for _source, target in mapped}) != len(mapped):
        raise ImportWorkerImageBuildInputsError("project_runtime_tools_invalid")
    artifact = _mapping(_mapping(_resolve_pointer(root, component_ref), "Restic component").get("artifact"), "OCI")
    if artifact.get("kind") != "oci_image":
        raise ImportWorkerImageBuildInputsError("project_runtime_tools_invalid")
    return LockedRuntimeToolsV1(
        "restic-backup-0.19.1",
        _digest(artifact.get("oci_index_digest"), "Restic OCI index"),
        _digest(artifact.get("linux_amd64_manifest_digest"), "Restic OCI manifest"),
        tuple(mapped),
    )


def _parser_image(
    root: Mapping[str, object],
    binding_and_digest: tuple[Mapping[str, object], str],
) -> LockedParserImageV1:
    binding, frozen_input_digest = binding_and_digest
    build = _mapping(binding.get("build_inputs"), "parser build inputs")
    if (
        set(build)
        != {
            "base_image_linux_amd64_manifest_digest",
            "base_image_reference",
            "containerfile_path",
            "model_inventory_ref",
            "network_download_during_build_forbidden",
            "package_inventory_ref",
            "untracked_input_forbidden",
        }
        or build.get("network_download_during_build_forbidden") is not True
        or build.get("untracked_input_forbidden") is not True
    ):
        raise ImportWorkerImageBuildInputsError("parser_image_build_inputs_invalid")
    component_pointer = f"#/components/{_PARSER_COMPONENT_ID}"
    if (
        build.get("package_inventory_ref") != component_pointer + "/artifact/wheel_resolution/wheels"
        or build.get("model_inventory_ref") != "#/model_files"
    ):
        raise ImportWorkerImageBuildInputsError("parser_image_inventory_ref_invalid")
    components = _mapping(root.get("components"), "components")
    component = _mapping(components.get(_PARSER_COMPONENT_ID), _PARSER_COMPONENT_ID)
    artifact = _mapping(component.get("artifact"), "Docling artifact")
    resolution = _mapping(artifact.get("wheel_resolution"), "Docling wheel resolution")
    wheels = _locked_wheels(resolution.get("wheels"), expected_count=resolution.get("wheel_count"))
    refs = _string_tuple(binding.get("input_identity_refs"), "parser input identity refs")
    if not refs or refs[0] != component_pointer or any(not ref.startswith("#/model_files/") for ref in refs[1:]):
        raise ImportWorkerImageBuildInputsError("parser_image_identity_refs_invalid")
    model_files = tuple(_locked_model(_resolve_pointer(root, ref)) for ref in refs[1:])
    if tuple(item.relative_path for item in model_files) != tuple(
        sorted((item.relative_path for item in model_files), key=lambda item: item.encode("utf-8"))
    ):
        raise ImportWorkerImageBuildInputsError("parser_model_inventory_invalid")
    policies = _mapping(root.get("fixed_policies"), "fixed policies")
    parser_policy = _mapping(policies.get("parser"), "parser policy")
    if (
        component.get("status") != "TARGET-LOCKED"
        or component.get("protocol_id") != "network_none_one_shot_docling_v1"
        or artifact.get("kind") != "python_worker_input"
        or artifact.get("package") != "docling-slim"
        or artifact.get("base_image") != build.get("base_image_reference")
        or artifact.get("base_linux_amd64_digest") != build.get("base_image_linux_amd64_manifest_digest")
        or parser_policy.get("artifact_binding_id") != _PARSER_BINDING_ID
        or parser_policy.get("component_id") != _PARSER_COMPONENT_ID
    ):
        raise ImportWorkerImageBuildInputsError("parser_component_contract_invalid")
    return LockedParserImageV1(
        binding_id=_PARSER_BINDING_ID,
        frozen_input_digest=frozen_input_digest,
        base_image_reference=_text(build.get("base_image_reference"), "parser base reference"),
        base_image_manifest_digest=_digest(
            build.get("base_image_linux_amd64_manifest_digest"),
            "parser base digest",
        ),
        containerfile_path=_safe_relative(build.get("containerfile_path"), "parser containerfile"),
        required_evidence_fields=_PARSER_EVIDENCE_FIELDS,
        component_id=_PARSER_COMPONENT_ID,
        component_version=_text(artifact.get("version"), "Docling version"),
        protocol_id="network_none_one_shot_docling_v1",
        wheels=wheels,
        model_files=model_files,
        parser_policy=MappingProxyType(dict(parser_policy)),
    )


def _scanner_image(root: Mapping[str, object]) -> LockedScannerImageV1:
    components = _mapping(root.get("components"), "components")
    component = _mapping(components.get(_SCANNER_COMPONENT_ID), _SCANNER_COMPONENT_ID)
    artifact = _mapping(component.get("artifact"), "scanner artifact")
    fixed_parameters = _mapping(component.get("fixed_parameters"), "scanner parameters")
    policies = _mapping(root.get("fixed_policies"), "fixed policies")
    deployment = _mapping(policies.get("deployment"), "deployment")
    operation_profiles = _mapping(
        deployment.get("operation_task_profiles"),
        "deployment operation task profiles",
    )
    scanner_profile = _mapping(
        operation_profiles.get("kb-clamav-once"),
        "kb-clamav-once",
    )
    if (
        scanner_profile.get("component_id") != _SCANNER_COMPONENT_ID
        or scanner_profile.get("task_code") != "kb-clamav-once"
        or scanner_profile.get("fixed_parameters_ref") != f"#/components/{_SCANNER_COMPONENT_ID}/fixed_parameters"
        or component.get("status") != "TARGET-LOCKED"
        or component.get("protocol_id") != CLAMAV_PROTOCOL_V1
        or artifact.get("kind") != "oci_image"
        or scanner_profile.get("network_addresses") != ["none"]
    ):
        raise ImportWorkerImageBuildInputsError("scanner_component_contract_invalid")
    return LockedScannerImageV1(
        component_id=_SCANNER_COMPONENT_ID,
        image_reference=_text(artifact.get("reference"), "scanner image reference"),
        oci_index_digest=_digest(artifact.get("oci_index_digest"), "scanner OCI index digest"),
        linux_amd64_manifest_digest=_digest(
            artifact.get("linux_amd64_manifest_digest"),
            "scanner manifest digest",
        ),
        protocol_id=CLAMAV_PROTOCOL_V1,
        fixed_parameters=MappingProxyType(dict(fixed_parameters)),
    )


def _locked_wheels(value: object, *, expected_count: object) -> tuple[LockedFileV1, ...]:
    if not isinstance(value, list) or type(expected_count) is not int or expected_count != len(value) or not value:
        raise ImportWorkerImageBuildInputsError("parser_wheel_inventory_invalid")
    rows = tuple(
        LockedFileV1(
            relative_path=_safe_filename(_mapping(row, "parser wheel").get("filename"), "wheel filename"),
            sha256=_plain_digest(_mapping(row, "parser wheel").get("sha256"), "wheel digest"),
        )
        for row in value
    )
    if tuple(item.relative_path for item in rows) != tuple(
        sorted((item.relative_path for item in rows), key=lambda item: item.encode("utf-8"))
    ) or len({item.relative_path for item in rows}) != len(rows):
        raise ImportWorkerImageBuildInputsError("parser_wheel_inventory_invalid")
    return rows


def _locked_model(value: object) -> LockedFileV1:
    row = _mapping(value, "parser model")
    return LockedFileV1(
        relative_path=_safe_relative(row.get("mount_path"), "model mount path"),
        sha256=_plain_digest(row.get("sha256"), "model digest"),
        file_id=_text(row.get("model_file_id"), "model file id"),
    )


def _resolve_pointer(root: Mapping[str, object], pointer: str) -> object:
    if not isinstance(pointer, str) or not pointer.startswith("#/"):
        raise ImportWorkerImageBuildInputsError("candidate_identity_ref_invalid")
    current: object = root
    for raw_token in pointer[2:].split("/"):
        if "~" in raw_token.replace("~0", "").replace("~1", ""):
            raise ImportWorkerImageBuildInputsError("candidate_identity_ref_invalid")
        token = raw_token.replace("~1", "/").replace("~0", "~")
        mapping = _mapping(current, "candidate identity ref")
        if token not in mapping:
            raise ImportWorkerImageBuildInputsError("candidate_identity_ref_unresolved")
        current = mapping[token]
    return current


def _require_manifest_candidate_binding(raw: bytes, candidate_digest: str) -> None:
    try:
        text = raw.decode("ascii", "strict")
    except UnicodeError:
        raise ImportWorkerImageBuildInputsError("version_manifest_invalid") from None
    expected = candidate_digest.removeprefix("sha256:") + "  candidate-lock.json"
    rows = text.splitlines()
    if rows.count(expected) != 1 or any("\\" in row or "\x00" in row for row in rows):
        raise ImportWorkerImageBuildInputsError("version_manifest_candidate_mismatch")


def _read_stable_regular(path: Path, *, maximum_bytes: int) -> bytes:
    try:
        descriptor = os.open(path, os.O_RDONLY | _NOFOLLOW | _CLOEXEC | _BINARY)
    except OSError as error:
        raise ImportWorkerImageBuildInputsError("image_build_input_file_unavailable") from error
    try:
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or not 0 < before.st_size <= maximum_bytes:
            raise ImportWorkerImageBuildInputsError("image_build_input_file_identity_invalid")
        chunks: list[bytes] = []
        remaining = before.st_size
        while remaining:
            chunk = os.read(descriptor, min(65_536, remaining))
            if not chunk:
                raise ImportWorkerImageBuildInputsError("image_build_input_file_truncated")
            chunks.append(chunk)
            remaining -= len(chunk)
        if os.read(descriptor, 1):
            raise ImportWorkerImageBuildInputsError("image_build_input_file_grew")
        after = os.fstat(descriptor)
        if stable_file_identity(before) != stable_file_identity(after):
            raise ImportWorkerImageBuildInputsError("image_build_input_file_changed")
        return b"".join(chunks)
    finally:
        os.close(descriptor)


def _mapping(value: object, label: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping) or any(not isinstance(key, str) for key in value):
        raise ImportWorkerImageBuildInputsError(f"{label}_invalid")
    return value


def _text(value: object, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise ImportWorkerImageBuildInputsError(f"{label}_invalid")
    return value


def _digest(value: object, label: str) -> str:
    result = _text(value, label)
    if _DIGEST.fullmatch(result) is None:
        raise ImportWorkerImageBuildInputsError(f"{label}_invalid")
    return result


def _plain_digest(value: object, label: str) -> str:
    result = _text(value, label)
    if _PLAIN_DIGEST.fullmatch(result) is None:
        raise ImportWorkerImageBuildInputsError(f"{label}_invalid")
    return "sha256:" + result


def _string_tuple(value: object, label: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not value:
        raise ImportWorkerImageBuildInputsError(f"{label}_invalid")
    result = tuple(value)
    if any(not isinstance(item, str) or not item for item in result) or len(set(result)) != len(result):
        raise ImportWorkerImageBuildInputsError(f"{label}_invalid")
    return result


def _safe_relative_tuple(value: object, label: str) -> tuple[str, ...]:
    return tuple(_safe_relative(item, label) for item in _string_tuple(value, label))


def _safe_relative(value: object, label: str) -> str:
    if not is_canonical_deployment_repository_path(value):
        raise ImportWorkerImageBuildInputsError(f"{label}_invalid")
    return value


def _safe_filename(value: object, label: str) -> str:
    result = _safe_relative(value, label)
    if len(PurePosixPath(result).parts) != 1 or not result.endswith(".whl"):
        raise ImportWorkerImageBuildInputsError(f"{label}_invalid")
    return result
