#!/usr/bin/env python3
"""核验构建清单、OCI layout、Docker inspect 与解析器运行结果并生成镜像记录。"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Final

from agent_contracts.deployment.oci_artifact_files import (
    OciExportVerificationError,
    verify_linux_amd64_oci_export_files_v1,
)
from host_filesystem.durability import fsync_directory
from knowledge_base.domain.build.build_broker import IMPORT_BUILD_WORKER_GID_V1, IMPORT_BUILD_WORKER_UID_V1
from knowledge_base.domain.import_processing.document_parser import DOCUMENT_PARSER_GID_V1, DOCUMENT_PARSER_UID_V1
from runtime_control.docker import (
    DockerContainerSpecV1,
    DockerExecutorFailure,
    DockerNetworkPlanV1,
    DockerTmpfsModeV1,
    DockerTmpfsMountV1,
    DockerTmpfsOptionV1,
    DockerTmpfsTargetV1,
    PosixBoundedDockerExecutorV1,
)
from scripts.common.descriptor_io import write_all_bytes
from scripts.knowledge_base._build_input_primitives import (
    canonical_json_bytes,
    canonical_json_digest,
    sha256_bytes,
    stable_file_identity,
)
from scripts.knowledge_base.import_worker_image_build_inputs import (
    ImportWorkerImageBuildInputsError,
    LockedParserImageV1,
    read_import_worker_image_build_inputs_v1,
)

_DIGEST: Final[re.Pattern[str]] = re.compile(r"sha256:[0-9a-f]{64}")
_REVISION: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_CONTAINER_ID: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{64}")
_VERIFICATION_REF: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{32}")
_IMAGE_CODES: Final[tuple[str, ...]] = ("project-service", "docling-worker")
_DOCLING_RUNTIME_ENTRYPOINT: Final[tuple[str, ...]] = (
    "/usr/local/bin/python",
    "-m",
    "knowledge_base.workers.document_parser_once",
    "--self-test",
    "parser",
)
_DOCLING_RUNTIME_EXECUTION_CONTRACT: Final[Mapping[str, object]] = {
    "command_code": "docling_worker_self_test_v1",
    "entrypoint": list(_DOCLING_RUNTIME_ENTRYPOINT),
    "network_mode": "none",
    "runtime": "runc",
    "user": f"{DOCUMENT_PARSER_UID_V1}:{DOCUMENT_PARSER_GID_V1}",
    "read_only_rootfs": True,
    "cpu_limit": "2",
    "memory_limit": "4GiB",
    "pids_limit": 256,
    "tmpfs_size_mib": 256,
}
_NOFOLLOW: Final[int] = int(getattr(os, "O_NOFOLLOW", 0))
_CLOEXEC: Final[int] = int(getattr(os, "O_CLOEXEC", 0))
_BINARY: Final[int] = int(getattr(os, "O_BINARY", 0))


class ImportImageBuildVerificationRecordError(RuntimeError):
    """构建输入、镜像 inspect 或解析器自检不能形成同一制品身份。"""


class _ParserRuntimeCleanupDebt(ImportImageBuildVerificationRecordError):
    """create 结果未知且不能证明本次唯一标签下容器均已清理。"""

    def __init__(
        self,
        *,
        verification_ref: str,
        image_reference: str,
        observed_container_ids: tuple[str, ...],
    ) -> None:
        super().__init__("parser_runtime_probe_cleanup_debt")
        self.verification_ref = verification_ref
        self.image_reference = image_reference
        self.observed_container_ids = observed_container_ids


def main(argv: Sequence[str] | None = None) -> int:
    """解析固定构建核验参数并原子生成两份镜像验证记录。

    参数:
        argv（Sequence[str] | None）表示显式命令行参数；为空时由 argparse 读取进程参数。

    返回:
        int: 两份记录完整生成返回 0，合同或文件边界验证失败返回 1。
    """

    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--build-input-manifest", required=True, type=Path)
    parser.add_argument("--candidate-lock", required=True, type=Path)
    parser.add_argument("--version-manifest", required=True, type=Path)
    parser.add_argument("--project-image-reference", required=True)
    parser.add_argument("--parser-image-reference", required=True)
    parser.add_argument("--project-inspect", required=True, type=Path)
    parser.add_argument("--parser-inspect", required=True, type=Path)
    parser.add_argument("--docker-binary", required=True, type=Path)
    parser.add_argument("--project-oci-root", required=True, type=Path)
    parser.add_argument("--parser-oci-root", required=True, type=Path)
    parser.add_argument("--output-root", required=True, type=Path)
    arguments = parser.parse_args(argv)
    try:
        generate_import_image_build_verification_records_v1(
            build_input_manifest=arguments.build_input_manifest,
            candidate_lock=arguments.candidate_lock,
            version_manifest=arguments.version_manifest,
            image_references={
                "project-service": arguments.project_image_reference,
                "docling-worker": arguments.parser_image_reference,
            },
            inspect_files={
                "project-service": arguments.project_inspect,
                "docling-worker": arguments.parser_inspect,
            },
            docker_binary=arguments.docker_binary,
            oci_roots={
                "project-service": arguments.project_oci_root,
                "docling-worker": arguments.parser_oci_root,
            },
            output_root=arguments.output_root,
        )
    except ImportImageBuildVerificationRecordError as error:
        print(str(error), file=sys.stderr)
        return 1
    return 0


def generate_import_image_build_verification_records_v1(
    *,
    build_input_manifest: Path,
    candidate_lock: Path,
    version_manifest: Path,
    image_references: Mapping[str, str],
    inspect_files: Mapping[str, Path],
    docker_binary: Path,
    oci_roots: Mapping[str, Path],
    output_root: Path,
) -> tuple[Path, Path]:
    """create-new 发布两份镜像记录和 Docling 运行检查；失败时不保留半组结果。

    参数:
        build_input_manifest（Path）表示已由隔离构建步骤生成的稳定输入清单路径。
        candidate_lock（Path）表示当前发布版本候选锁的绝对路径。
        version_manifest（Path）表示绑定候选锁字节的 ``SHA256SUMS.txt`` 绝对路径。
        image_references（Mapping[str, str]）表示按固定镜像代码索引的不可变本地镜像引用。
        inspect_files（Mapping[str, Path]）表示按固定镜像代码索引的 Docker inspect JSON 路径。
        docker_binary（Path）表示已锁定并用于运行期负向检查的 Docker CLI 绝对路径。
        oci_roots（Mapping[str, Path]）表示按固定镜像代码索引的 OCI layout 根目录。
        output_root（Path）表示以 create-new 语义发布完整记录组的绝对目录。

    返回:
        tuple[Path, Path]: 项目服务和文档解析器镜像验证记录的最终绝对路径。
    """

    try:
        locked = read_import_worker_image_build_inputs_v1(
            candidate_lock=candidate_lock,
            version_manifest=version_manifest,
        )
    except ImportWorkerImageBuildInputsError as error:
        raise ImportImageBuildVerificationRecordError(str(error)) from error
    if (
        set(image_references) != set(_IMAGE_CODES)
        or set(inspect_files) != set(_IMAGE_CODES)
        or set(oci_roots) != set(_IMAGE_CODES)
        or any(not isinstance(value, Path) or not value.is_absolute() for value in oci_roots.values())
        or not isinstance(docker_binary, Path)
        or not docker_binary.is_absolute()
        or not isinstance(output_root, Path)
        or not output_root.is_absolute()
    ):
        raise ImportImageBuildVerificationRecordError("image_build_verification_record_argument_invalid")
    manifest_raw = _read_stable_regular(build_input_manifest, maximum_bytes=1_048_576)
    manifest = _decode_canonical_object(manifest_raw, label="build_input_manifest")
    _validate_build_manifest(manifest)
    if (
        manifest.get("candidate_lock_digest") != locked.candidate_lock_digest
        or manifest.get("version_manifest_digest") != locked.version_manifest_digest
        or manifest.get("record_digest") != _record_digest(manifest)
    ):
        raise ImportImageBuildVerificationRecordError("build_input_manifest_candidate_mismatch")
    context_digests = _context_digest_map(
        manifest,
        required_paths=(locked.project.containerfile_path, locked.parser.containerfile_path),
    )
    manifest_digest = sha256_bytes(manifest_raw)
    runtime_wheel_digest = _required_digest(manifest, "project_runtime_wheel_sha256")
    try:
        output_root.mkdir(mode=0o700, parents=False, exist_ok=False)
    except OSError as error:
        raise ImportImageBuildVerificationRecordError("image_build_verification_record_output_create_failed") from error
    published: list[Path] = []
    try:
        project_manifest = _verify_image(
            image_code="project-service",
            image_reference=image_references["project-service"],
            inspect_file=inspect_files["project-service"],
            build_input_manifest_digest=manifest_digest,
            runtime_wheel_digest=runtime_wheel_digest,
        )
        parser_manifest = _verify_image(
            image_code="docling-worker",
            image_reference=image_references["docling-worker"],
            inspect_file=inspect_files["docling-worker"],
            build_input_manifest_digest=manifest_digest,
            runtime_wheel_digest=runtime_wheel_digest,
        )
        try:
            project_index_digest = verify_linux_amd64_oci_export_files_v1(
                root=oci_roots["project-service"], expected_manifest_digest=project_manifest,
            )
            parser_index_digest = verify_linux_amd64_oci_export_files_v1(
                root=oci_roots["docling-worker"], expected_manifest_digest=parser_manifest,
            )
        except OciExportVerificationError as error:
            raise ImportImageBuildVerificationRecordError(str(error)) from error
        parser_runtime_proof_value = _run_docling_runtime_check_v1(
            docker_binary=docker_binary,
            image_reference=image_references["docling-worker"],
            final_manifest_digest=parser_manifest,
            locked=locked.parser,
        )
        _validate_docling_runtime_proof_v1(
            parser_runtime_proof_value,
            image_reference=image_references["docling-worker"],
            final_manifest_digest=parser_manifest,
            locked=locked.parser,
        )
        parser_runtime_proof = canonical_json_bytes(parser_runtime_proof_value)
        project_body: dict[str, object] = {
            "schema_version": 1,
            "frozen_input_digest": locked.project.frozen_input_digest,
            "source_commit": manifest["source_commit"],
            "base_image_linux_amd64_manifest_digest": locked.project.base_image_manifest_digest,
            "containerfile_sha256": context_digests[locked.project.containerfile_path],
            "dependency_lock_digest": manifest["dependency_lock_digest"],
            "final_linux_amd64_manifest_digest": project_manifest,
            "final_oci_index_digest": project_index_digest,
            "source_inventory_digest": manifest["source_inventory_digest"],
        }
        parser_body: dict[str, object] = {
            "schema_version": 1,
            "frozen_input_digest": locked.parser.frozen_input_digest,
            "base_image_linux_amd64_manifest_digest": locked.parser.base_image_manifest_digest,
            "containerfile_sha256": context_digests[locked.parser.containerfile_path],
            "final_linux_amd64_manifest_digest": parser_manifest,
            "final_oci_index_digest": parser_index_digest,
            "model_inventory_digest": manifest["docling_model_inventory_digest"],
            "offline_build_proof_digest": sha256_bytes(parser_runtime_proof),
            "parser_policy_digest": canonical_json_digest(dict(locked.parser.parser_policy)),
            "wheel_inventory_digest": manifest["docling_wheel_inventory_digest"],
        }
        records = {
            "project-service": {**project_body, "record_digest": _record_digest(project_body)},
            "docling-worker": {**parser_body, "record_digest": _record_digest(parser_body)},
        }
        for image_code in _IMAGE_CODES:
            target = output_root / f"{image_code}-image.json"
            _write_create_new(target, canonical_json_bytes(records[image_code]))
            published.append(target)
        runtime_check = output_root / "docling-worker-runtime-check.json"
        _write_create_new(runtime_check, parser_runtime_proof)
        published.append(runtime_check)
        retained_manifest = output_root / "build-input-manifest.json"
        _write_create_new(retained_manifest, manifest_raw)
        published.append(retained_manifest)
        fsync_directory(output_root)
        output_root.chmod(0o555)
        return published[0], published[1]
    except (ImportImageBuildVerificationRecordError, OSError, ValueError) as error:
        _remove_owned_output(output_root)
        if isinstance(error, _ParserRuntimeCleanupDebt):
            _publish_cleanup_debt_v1(output_root, error)
            raise
        if isinstance(error, ImportImageBuildVerificationRecordError):
            raise
        raise ImportImageBuildVerificationRecordError("image_build_verification_record_generation_failed") from error


def _validate_build_manifest(value: Mapping[str, object]) -> None:
    if (
        set(value)
        != {
            "schema_version",
            "candidate_lock_digest",
            "version_manifest_digest",
            "source_commit",
            "source_inventory_digest",
            "dependency_lock_digest",
            "project_build_tool_identity_digest",
            "project_locked_requirements_sha256",
            "project_runtime_wheel_sha256",
            "docling_wheel_inventory_digest",
            "docling_model_inventory_digest",
            "context_file_inventory",
            "record_digest",
        }
        or type(value.get("schema_version")) is not int or value.get("schema_version") != 1
    ):
        raise ImportImageBuildVerificationRecordError("build_input_manifest_fields_invalid")
    source_commit = value.get("source_commit")
    if not isinstance(source_commit, str) or _REVISION.fullmatch(source_commit) is None:
        raise ImportImageBuildVerificationRecordError("build_input_manifest_revision_invalid")
    for field in (
        "candidate_lock_digest",
        "version_manifest_digest",
        "source_inventory_digest",
        "dependency_lock_digest",
        "project_build_tool_identity_digest",
        "project_locked_requirements_sha256",
        "project_runtime_wheel_sha256",
        "docling_wheel_inventory_digest",
        "docling_model_inventory_digest",
        "record_digest",
    ):
        _required_digest(value, field)


def _context_digest_map(
    manifest: Mapping[str, object],
    *,
    required_paths: tuple[str, ...],
) -> dict[str, str]:
    rows = manifest.get("context_file_inventory")
    if not isinstance(rows, list):
        raise ImportImageBuildVerificationRecordError("build_input_context_inventory_invalid")
    result: dict[str, str] = {}
    for row in rows:
        if not isinstance(row, Mapping) or set(row) != {"path", "sha256"}:
            raise ImportImageBuildVerificationRecordError("build_input_context_inventory_invalid")
        path = row.get("path")
        if not isinstance(path, str) or path in result:
            raise ImportImageBuildVerificationRecordError("build_input_context_inventory_invalid")
        result[path] = _required_digest(row, "sha256")
    if not set(required_paths).issubset(result):
        raise ImportImageBuildVerificationRecordError("build_input_containerfile_missing")
    return result


def _verify_image(
    *,
    image_code: str,
    image_reference: str,
    inspect_file: Path,
    build_input_manifest_digest: str,
    runtime_wheel_digest: str,
) -> str:
    reference, manifest_digest = _require_image_reference(image_reference)
    inspect_raw = _read_stable_regular(inspect_file, maximum_bytes=1_048_576)
    inspect = _decode_inspect(inspect_raw)
    config = inspect.get("Config")
    repo_digests = inspect.get("RepoDigests")
    if (
        inspect.get("Os") != "linux"
        or inspect.get("Architecture") != "amd64"
        or not isinstance(config, Mapping)
        or not isinstance(repo_digests, list)
        or reference not in repo_digests
    ):
        raise ImportImageBuildVerificationRecordError("image_inspect_platform_invalid")
    labels = config.get("Labels")
    expected_labels = {
        "com.lyraflock-kb.image-code": image_code,
        "com.lyraflock-kb.build-input-manifest-digest": build_input_manifest_digest,
        "com.lyraflock-kb.project-runtime-wheel-sha256": runtime_wheel_digest,
    }
    expected_user = (
        f"{IMPORT_BUILD_WORKER_UID_V1}:{IMPORT_BUILD_WORKER_GID_V1}"
        if image_code == "project-service"
        else f"{DOCUMENT_PARSER_UID_V1}:{DOCUMENT_PARSER_GID_V1}"
    )
    expected_entrypoint = (
        ["/usr/local/libexec/lyraflock-kb/kb-import-build-worker-v1"]
        if image_code == "project-service"
        else ["/usr/local/bin/python", "-m", "knowledge_base.workers.document_parser_once"]
    )
    if (
        not isinstance(labels, Mapping)
        or any(labels.get(key) != value for key, value in expected_labels.items())
        or config.get("User") != expected_user
        or config.get("Entrypoint") != expected_entrypoint
        or (config.get("Cmd") or []) != []
    ):
        raise ImportImageBuildVerificationRecordError("image_inspect_config_invalid")
    return manifest_digest


def _run_docling_runtime_check_v1(
    *,
    docker_binary: Path,
    image_reference: str,
    final_manifest_digest: str,
    locked: LockedParserImageV1,
    command_runner: Callable[
        [Sequence[str], int, bool],
        subprocess.CompletedProcess[str],
    ]
    | None = None,
    verification_ref: str | None = None,
) -> Mapping[str, object]:
    """在 exact final image 内无网络执行固定 Docling 自检，并按完整容器 ID 清理。"""

    selected_verification_ref = secrets.token_hex(16) if verification_ref is None else verification_ref
    if not isinstance(selected_verification_ref, str) or _VERIFICATION_REF.fullmatch(selected_verification_ref) is None:
        raise ImportImageBuildVerificationRecordError("parser_runtime_verification_ref_invalid")
    owner_labels = {
        "com.lyraflock-kb.verification-code": "docling-runtime-check-v1",
        "com.lyraflock-kb.verification-ref": selected_verification_ref,
    }
    spec = DockerContainerSpecV1(
        image_reference=image_reference,
        entrypoint=_DOCLING_RUNTIME_ENTRYPOINT,
        uid=DOCUMENT_PARSER_UID_V1,
        gid=DOCUMENT_PARSER_GID_V1,
        cpu_limit="2",
        memory_limit="4GiB",
        pids_limit=256,
        tmpfs_mounts=(
            DockerTmpfsMountV1(
                target=DockerTmpfsTargetV1.TEMPORARY,
                size_mib=256,
                uid=DOCUMENT_PARSER_UID_V1,
                gid=DOCUMENT_PARSER_GID_V1,
                mode=DockerTmpfsModeV1.OWNER_ONLY,
                options=(
                    DockerTmpfsOptionV1.NODEV,
                    DockerTmpfsOptionV1.NOEXEC,
                    DockerTmpfsOptionV1.NOSUID,
                ),
            ),
        ),
        labels=owner_labels,
        managed_label_fields=frozenset(owner_labels),
        mounts=(),
        environment=(),
        single_environment_keys=frozenset(),
        forbidden_environment_keys=frozenset(
            {
                "ALL_PROXY",
                "HTTP_PROXY",
                "HTTPS_PROXY",
                "NVIDIA_VISIBLE_DEVICES",
                "NO_PROXY",
            }
        ),
        network_plan=DockerNetworkPlanV1.none_v1(),
    )
    executor = PosixBoundedDockerExecutorV1(
        docker_binary=docker_binary,
        command_runner=command_runner,
    )
    container_id: str | None = None
    proof: Mapping[str, object] | None = None
    failed = False
    create_attempted = False
    cleanup_debt = False
    cleanup_ids: set[str] = set()
    recovered_ids: set[str] = set()
    try:
        executor.require_image_volume_targets_covered(spec)
        create_attempted = True
        container_id = executor.create(spec)
        executor.verify_created(container_id, spec)
        executor.start(container_id)
        if executor.wait_for_exit(container_id, timeout_seconds=120) != 0:
            raise DockerExecutorFailure("container_command_failed")
        stdout = executor.read_stdout(container_id)
        raw = stdout.encode("utf-8", errors="strict")
        if not raw.endswith(b"\n") or b"\n" in raw[:-1] or b"\r" in raw:
            raise DockerExecutorFailure("container_output_invalid")
        runtime_check = _decode_canonical_object(raw[:-1], label="parser_runtime_check")
        _validate_parser_self_test(runtime_check, locked=locked)
        proof = {
            "schema_version": 1,
            "container_id": container_id,
            "verification_ref": selected_verification_ref,
            "image_reference": image_reference,
            "final_linux_amd64_manifest_digest": final_manifest_digest,
            "execution_contract": dict(_DOCLING_RUNTIME_EXECUTION_CONTRACT),
            "runtime_check": dict(runtime_check),
        }
    except (DockerExecutorFailure, OSError, subprocess.SubprocessError, ValueError):
        failed = True
    finally:
        if container_id is not None:
            cleanup_ids.add(container_id)
        elif create_attempted:
            try:
                recovered = executor.find_owned_container_ids(
                    image_reference=image_reference,
                    labels=owner_labels,
                )
                cleanup_ids.update(recovered)
                recovered_ids.update(recovered)
                if not recovered:
                    # create 已交给 daemon 后，单次空快照不能证明它不会迟到落地。
                    cleanup_debt = True
                if len(recovered) > 1:
                    failed = True
            except (DockerExecutorFailure, OSError, subprocess.SubprocessError):
                cleanup_debt = True
        for cleanup_id in sorted(cleanup_ids):
            try:
                if cleanup_id in recovered_ids:
                    executor.verify_created(cleanup_id, spec)
                if not executor.remove_and_require_absent(cleanup_id):
                    cleanup_debt = True
            except (DockerExecutorFailure, OSError, subprocess.SubprocessError):
                cleanup_debt = True
    if cleanup_debt:
        raise _ParserRuntimeCleanupDebt(
            verification_ref=selected_verification_ref,
            image_reference=image_reference,
            observed_container_ids=tuple(sorted(cleanup_ids)),
        )
    if failed or proof is None:
        raise ImportImageBuildVerificationRecordError("parser_runtime_probe_unavailable")
    return proof


def _validate_docling_runtime_proof_v1(
    value: Mapping[str, object],
    *,
    image_reference: str,
    final_manifest_digest: str,
    locked: LockedParserImageV1,
) -> None:
    """复核运行证明同时绑定 exact image、固定隔离命令、完整容器 ID 与版本输出。"""

    if set(value) != {
        "schema_version",
        "container_id",
        "verification_ref",
        "image_reference",
        "final_linux_amd64_manifest_digest",
        "execution_contract",
        "runtime_check",
    }:
        raise ImportImageBuildVerificationRecordError("parser_runtime_proof_invalid")
    container_id = value.get("container_id")
    verification_ref = value.get("verification_ref")
    execution = value.get("execution_contract")
    runtime_check = value.get("runtime_check")
    if (
        type(value.get("schema_version")) is not int or value.get("schema_version") != 1
        or not isinstance(container_id, str)
        or _CONTAINER_ID.fullmatch(container_id) is None
        or not isinstance(verification_ref, str)
        or _VERIFICATION_REF.fullmatch(verification_ref) is None
        or value.get("image_reference") != image_reference
        or value.get("final_linux_amd64_manifest_digest") != final_manifest_digest
        or _require_image_reference(image_reference)[1] != final_manifest_digest
        or not isinstance(execution, Mapping)
        or dict(execution) != dict(_DOCLING_RUNTIME_EXECUTION_CONTRACT)
        or not isinstance(runtime_check, Mapping)
    ):
        raise ImportImageBuildVerificationRecordError("parser_runtime_proof_invalid")
    _validate_parser_self_test(runtime_check, locked=locked)


def _require_image_reference(value: object) -> tuple[str, str]:
    if not isinstance(value, str) or value.count("@") != 1:
        raise ImportImageBuildVerificationRecordError("image_reference_invalid")
    repository, digest = value.rsplit("@", 1)
    if not repository or any(character.isspace() for character in repository) or _DIGEST.fullmatch(digest) is None:
        raise ImportImageBuildVerificationRecordError("image_reference_invalid")
    return value, digest


def _decode_inspect(raw: bytes) -> Mapping[str, object]:
    try:
        value = json.loads(raw, object_pairs_hook=_unique_object)
    except ValueError:
        raise ImportImageBuildVerificationRecordError("image_inspect_invalid") from None
    if not isinstance(value, list) or len(value) != 1 or not isinstance(value[0], Mapping):
        raise ImportImageBuildVerificationRecordError("image_inspect_invalid")
    return value[0]


def _validate_parser_self_test(value: Mapping[str, object], *, locked: LockedParserImageV1) -> None:
    pypdfium_version = _wheel_version(locked, package="pypdfium2")
    pikepdf_version = _wheel_version(locked, package="pikepdf")
    if set(value) != {
        "schema_version",
        "worker_kind",
        "docling_version",
        "pypdfium2_version",
        "pikepdf_version",
    } or (
        type(value.get("schema_version")) is not int or value.get("schema_version") != 1
        or value.get("worker_kind") != "parser"
        or value.get("docling_version") != locked.component_version
        or value.get("pypdfium2_version") != pypdfium_version
        or value.get("pikepdf_version") != pikepdf_version
    ):
        raise ImportImageBuildVerificationRecordError("parser_runtime_probe_invalid")


def _wheel_version(locked: LockedParserImageV1, *, package: str) -> str:
    prefix = package + "-"
    matches = [row.relative_path for row in locked.wheels if row.relative_path.startswith(prefix)]
    if len(matches) != 1:
        raise ImportImageBuildVerificationRecordError("parser_runtime_probe_invalid")
    version = matches[0][len(prefix) :].split("-", 1)[0]
    if not version:
        raise ImportImageBuildVerificationRecordError("parser_runtime_probe_invalid")
    return version


def _required_digest(value: Mapping[str, object], field: str) -> str:
    result = value.get(field)
    if not isinstance(result, str) or _DIGEST.fullmatch(result) is None:
        raise ImportImageBuildVerificationRecordError(f"{field}_invalid")
    return result


def _record_digest(value: Mapping[str, object]) -> str:
    body = dict(value)
    body.pop("record_digest", None)
    return canonical_json_digest(body)


def _read_stable_regular(path: Path, *, maximum_bytes: int) -> bytes:
    try:
        descriptor = os.open(path, os.O_RDONLY | _NOFOLLOW | _CLOEXEC | _BINARY)
    except OSError as error:
        raise ImportImageBuildVerificationRecordError("verification_record_input_unavailable") from error
    try:
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or not 0 < before.st_size <= maximum_bytes:
            raise ImportImageBuildVerificationRecordError("verification_record_input_identity_invalid")
        chunks: list[bytes] = []
        remaining = before.st_size
        while remaining:
            chunk = os.read(descriptor, min(65_536, remaining))
            if not chunk:
                raise ImportImageBuildVerificationRecordError("verification_record_input_truncated")
            chunks.append(chunk)
            remaining -= len(chunk)
        if os.read(descriptor, 1):
            raise ImportImageBuildVerificationRecordError("verification_record_input_grew")
        after = os.fstat(descriptor)
        if stable_file_identity(before) != stable_file_identity(after):
            raise ImportImageBuildVerificationRecordError("verification_record_input_changed")
        return b"".join(chunks)
    finally:
        os.close(descriptor)


def _decode_canonical_object(raw: bytes, *, label: str) -> Mapping[str, object]:
    try:
        value = json.loads(raw, object_pairs_hook=_unique_object)
    except ValueError:
        raise ImportImageBuildVerificationRecordError(f"{label}_invalid") from None
    if not isinstance(value, Mapping) or canonical_json_bytes(value) != raw:
        raise ImportImageBuildVerificationRecordError(f"{label}_invalid")
    return value


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _publish_cleanup_debt_v1(output_root: Path, error: _ParserRuntimeCleanupDebt) -> None:
    """只在无法证明本次唯一 owner 已清理时保留可操作、无凭据的诊断记录。"""

    try:
        output_root.mkdir(mode=0o700, parents=False, exist_ok=False)
        body: dict[str, object] = {
            "schema_version": 1,
            "failure_code": "parser_runtime_probe_cleanup_debt",
            "verification_ref": error.verification_ref,
            "image_reference": error.image_reference,
            "observed_container_ids": list(error.observed_container_ids),
        }
        _write_create_new(
            output_root / "cleanup-debt.json",
            canonical_json_bytes({**body, "record_digest": _record_digest(body)}),
        )
        fsync_directory(output_root)
        output_root.chmod(0o555)
    except OSError as publish_error:
        _remove_owned_output(output_root)
        raise ImportImageBuildVerificationRecordError(
            "parser_runtime_probe_cleanup_debt_record_unavailable"
        ) from publish_error


def _write_create_new(path: Path, payload: bytes) -> None:
    descriptor = os.open(
        path,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW | _CLOEXEC | _BINARY,
        0o444,
    )
    try:
        write_all_bytes(descriptor, payload, no_progress_error="verification record short write")
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _remove_owned_output(path: Path) -> None:
    with suppress(OSError):
        path.chmod(0o700)
    shutil.rmtree(path, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
