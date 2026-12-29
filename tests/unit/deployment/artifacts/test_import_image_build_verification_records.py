"""两个 binding 镜像从真实冻结 owner 形成精确构建验证记录。"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import TypedDict

import pytest

from knowledge_base.domain.foundation.version import selected_knowledge_base_contract_version_v1
from scripts.knowledge_base import generate_import_image_build_verification_records as module
from scripts.knowledge_base._build_input_primitives import canonical_json_bytes, sha256_bytes
from scripts.knowledge_base.import_worker_image_build_inputs import (
    ImportWorkerImageBuildInputsV1,
    read_import_worker_image_build_inputs_v1,
)


class _VerificationInputs(TypedDict):
    """精确描述记录生成入口的测试参数，避免无类型的 ``**dict`` 扩散。"""

    build_input_manifest: Path
    candidate_lock: Path
    version_manifest: Path
    image_references: dict[str, str]
    inspect_files: dict[str, Path]
    docker_binary: Path
    oci_roots: dict[str, Path]


_REPOSITORY_ROOT = Path(__file__).resolve().parents[4]
_SELECTED_VERSION = selected_knowledge_base_contract_version_v1()
_VERSION_ROOT = _REPOSITORY_ROOT / "docs/knowledge_base/contract"
_CANDIDATE = _VERSION_ROOT / "candidate-lock.json"
_VERSION_MANIFEST = _VERSION_ROOT / "SHA256SUMS.txt"
_PROJECT_FIELDS = {
    "schema_version",
    "frozen_input_digest",
    "source_commit",
    "base_image_linux_amd64_manifest_digest",
    "containerfile_sha256",
    "dependency_lock_digest",
    "final_linux_amd64_manifest_digest",
    "final_oci_index_digest",
    "source_inventory_digest",
    "record_digest",
}
_PARSER_FIELDS = {
    "schema_version",
    "frozen_input_digest",
    "base_image_linux_amd64_manifest_digest",
    "containerfile_sha256",
    "final_linux_amd64_manifest_digest",
    "final_oci_index_digest",
    "model_inventory_digest",
    "offline_build_proof_digest",
    "parser_policy_digest",
    "wheel_inventory_digest",
    "record_digest",
}


def _locked() -> ImportWorkerImageBuildInputsV1:
    return read_import_worker_image_build_inputs_v1(
        candidate_lock=_CANDIDATE,
        version_manifest=_VERSION_MANIFEST,
    )


def _write_json(path: Path, value: object) -> None:
    path.write_bytes(canonical_json_bytes(value))


def _manifest(path: Path, locked: ImportWorkerImageBuildInputsV1) -> None:
    body: dict[str, object] = {
        "schema_version": 1,
        "candidate_lock_digest": locked.candidate_lock_digest,
        "version_manifest_digest": locked.version_manifest_digest,
        "source_commit": "1" * 40,
        "source_inventory_digest": "sha256:" + "2" * 64,
        "dependency_lock_digest": "sha256:" + "3" * 64,
        "project_build_tool_identity_digest": "sha256:" + "a" * 64,
        "project_locked_requirements_sha256": "sha256:" + "b" * 64,
        "project_runtime_wheel_sha256": "sha256:" + "4" * 64,
        "docling_wheel_inventory_digest": "sha256:" + "6" * 64,
        "docling_model_inventory_digest": "sha256:" + "7" * 64,
        "context_file_inventory": [
            {"path": locked.project.containerfile_path, "sha256": "sha256:" + "8" * 64},
            {"path": locked.parser.containerfile_path, "sha256": "sha256:" + "9" * 64},
            {
                "path": "build-inputs/project-build-tool-identity.json",
                "sha256": "sha256:" + "a" * 64,
            },
            {
                "path": "build-inputs/project-locked-requirements.txt",
                "sha256": "sha256:" + "b" * 64,
            },
        ],
    }
    _write_json(path, {**body, "record_digest": module._record_digest(body)})


def _inspect(
    path: Path,
    *,
    image_code: str,
    image_reference: str,
    manifest_digest: str,
    runtime_wheel_digest: str,
) -> None:
    parser = image_code == "docling-worker"
    _write_json(
        path,
        [
            {
                "Os": "linux",
                "Architecture": "amd64",
                "RepoDigests": [image_reference],
                "Config": {
                    "User": "10021:10021" if parser else "10020:10020",
                    "Entrypoint": (
                        ["/usr/local/bin/python", "-m", "knowledge_base.workers.document_parser_once"]
                        if parser
                        else ["/usr/local/libexec/lyraflock-kb/kb-import-build-worker-v1"]
                    ),
                    "Cmd": [],
                    "Labels": {
                        "com.lyraflock-kb.image-code": image_code,
                        "com.lyraflock-kb.build-input-manifest-digest": manifest_digest,
                        "com.lyraflock-kb.project-runtime-wheel-sha256": runtime_wheel_digest,
                    },
                },
            }
        ],
    )


def _oci_layout(root: Path, *, wrapped: bool) -> tuple[str, str]:
    """构造可复核的直接或 Buildx 包装索引及目标 manifest。"""

    blobs = root / "blobs" / "sha256"
    blobs.mkdir(parents=True)
    config = canonical_json_bytes({"architecture": "amd64", "os": "linux"})
    layer = b"small-test-layer"
    config_digest, layer_digest = sha256_bytes(config), sha256_bytes(layer)
    (blobs / config_digest.removeprefix("sha256:")).write_bytes(config)
    (blobs / layer_digest.removeprefix("sha256:")).write_bytes(layer)
    manifest = canonical_json_bytes(
        {
            "schemaVersion": 2,
            "config": {
                "mediaType": "application/vnd.oci.image.config.v1+json",
                "digest": config_digest,
                "size": len(config),
            },
            "layers": [
                {
                    "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
                    "digest": layer_digest,
                    "size": len(layer),
                }
            ],
        }
    )
    manifest_digest = sha256_bytes(manifest)
    (blobs / manifest_digest.removeprefix("sha256:")).write_bytes(manifest)
    selected = canonical_json_bytes(
        {
            "schemaVersion": 2,
            "manifests": [
                {
                    "mediaType": "application/vnd.oci.image.manifest.v1+json",
                    "digest": manifest_digest,
                    "size": len(manifest),
                    "platform": {"os": "linux", "architecture": "amd64"},
                }
            ],
        }
    )
    index_digest = sha256_bytes(selected)
    if wrapped:
        (blobs / index_digest.removeprefix("sha256:")).write_bytes(selected)
        outer = canonical_json_bytes(
            {
                "schemaVersion": 2,
                "manifests": [
                    {
                        "mediaType": "application/vnd.oci.image.index.v1+json",
                        "digest": index_digest,
                        "size": len(selected),
                    }
                ],
            }
        )
    else:
        outer = selected
    (root / "index.json").write_bytes(outer)
    return manifest_digest, index_digest


def _inputs(tmp_path: Path, *, mismatch_parser_label: bool = False) -> _VerificationInputs:
    locked = _locked()
    manifest = tmp_path / "build-input-manifest.json"
    _manifest(manifest, locked)
    decoded_manifest = json.loads(manifest.read_bytes())
    manifest_digest = sha256_bytes(manifest.read_bytes())
    runtime_wheel_digest = decoded_manifest["project_runtime_wheel_sha256"]
    oci_roots = {code: tmp_path / f"{code}-oci" for code in ("project-service", "docling-worker")}
    manifests_and_indexes = {
        code: _oci_layout(root, wrapped=code == "docling-worker") for code, root in oci_roots.items()
    }
    references = {
        code: f"lyraflock-kb/{code}@{manifests_and_indexes[code][0]}" for code in oci_roots
    }
    inspect_files: dict[str, Path] = {}
    for code in references:
        target = tmp_path / f"{code}-inspect.json"
        _inspect(
            target,
            image_code=code,
            image_reference=references[code],
            manifest_digest=manifest_digest,
            runtime_wheel_digest=(
                "sha256:" + "f" * 64 if mismatch_parser_label and code == "docling-worker" else runtime_wheel_digest
            ),
        )
        inspect_files[code] = target
    return {
        "build_input_manifest": manifest,
        "candidate_lock": _CANDIDATE,
        "version_manifest": _VERSION_MANIFEST,
        "image_references": references,
        "inspect_files": inspect_files,
        "docker_binary": tmp_path / "docker",
        "oci_roots": oci_roots,
    }


def test_two_records_and_runtime_check_match_binding_evidence_exactly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证两份构建记录与运行期检查使用完全一致的绑定证据。"""
    output = tmp_path / "verification-records"
    inputs = _inputs(tmp_path)
    references = inputs["image_references"]
    assert isinstance(references, dict)
    parser_reference = references["docling-worker"]
    runtime_proof = _runtime_proof(parser_reference)
    monkeypatch.setattr(module, "_run_docling_runtime_check_v1", lambda **_kwargs: runtime_proof)

    paths = module.generate_import_image_build_verification_records_v1(
        **inputs,
        output_root=output,
    )

    assert [path.name for path in paths] == [
        "project-service-image.json",
        "docling-worker-image.json",
    ]
    project, parser = (json.loads(path.read_bytes()) for path in paths)
    for code, record in (("project-service", project), ("docling-worker", parser)):
        selected = inputs["oci_roots"][code] / "index.json"
        if code == "docling-worker":
            selected = inputs["oci_roots"][code] / "blobs" / "sha256" / record[
                "final_oci_index_digest"
            ].removeprefix("sha256:")
        assert record["final_oci_index_digest"] == sha256_bytes(selected.read_bytes())
        assert record["final_linux_amd64_manifest_digest"] == references[code].rsplit("@", 1)[1]
    assert set(project) == _PROJECT_FIELDS
    assert set(parser) == _PARSER_FIELDS
    locked = _locked()
    assert {
        "schema_version",
        "frozen_input_digest",
        *locked.project.required_evidence_fields,
        "record_digest",
    } == _PROJECT_FIELDS
    assert {
        "schema_version",
        "frozen_input_digest",
        *locked.parser.required_evidence_fields,
        "record_digest",
    } == _PARSER_FIELDS
    assert all(record["record_digest"] == module._record_digest(record) for record in (project, parser))
    runtime_check = output / "docling-worker-runtime-check.json"
    runtime_proof = json.loads(runtime_check.read_bytes())
    assert runtime_proof == _runtime_proof(parser_reference)
    assert parser["offline_build_proof_digest"] == sha256_bytes(runtime_check.read_bytes())
    assert {path.name for path in output.iterdir()} == {
        "build-input-manifest.json",
        "project-service-image.json",
        "docling-worker-image.json",
        "docling-worker-runtime-check.json",
    }
    assert (output / "build-input-manifest.json").read_bytes() == inputs["build_input_manifest"].read_bytes()
    assert not (output / "clamav-worker-image.json").exists()
    assert "tools" not in project


def _runtime_proof(image_reference: str, *, verification_ref: str = "f" * 32) -> dict[str, object]:
    return {
        "schema_version": 1,
        "container_id": "e" * 64,
        "verification_ref": verification_ref,
        "image_reference": image_reference,
        "final_linux_amd64_manifest_digest": image_reference.rsplit("@", 1)[1],
        "execution_contract": dict(module._DOCLING_RUNTIME_EXECUTION_CONTRACT),  # noqa: SLF001
        "runtime_check": {
            "schema_version": 1,
            "worker_kind": "parser",
            "docling_version": "2.146.0",
            "pypdfium2_version": "5.14.0",
            "pikepdf_version": "10.17.0",
        },
    }


def _runtime_container_inspect(
    image_reference: str,
    *,
    container_id: str = "e" * 64,
    verification_ref: str = "f" * 32,
    lifecycle: str = "created",
) -> dict[str, object]:
    if lifecycle not in {"created", "exited"}:
        raise ValueError("lifecycle")
    state = (
        {
            "Status": "created",
            "Running": False,
            "Pid": 0,
            "ExitCode": 0,
            "OOMKilled": False,
            "Error": "",
            "StartedAt": "0001-01-01T00:00:00Z",
            "FinishedAt": "0001-01-01T00:00:00Z",
        }
        if lifecycle == "created"
        else {
            "Status": "exited",
            "Running": False,
            "Pid": 0,
            "ExitCode": 0,
            "OOMKilled": False,
            "Error": "",
            "StartedAt": "2026-09-01T00:00:00Z",
            "FinishedAt": "2026-09-01T00:00:01Z",
        }
    )
    return {
        "Id": container_id,
        "Path": module._DOCLING_RUNTIME_ENTRYPOINT[0],  # noqa: SLF001
        "Args": list(module._DOCLING_RUNTIME_ENTRYPOINT[1:]),  # noqa: SLF001
        "Config": {
            "Image": image_reference,
            "User": "10021:10021",
            "Entrypoint": ["/usr/local/bin/python"],
            "Cmd": list(module._DOCLING_RUNTIME_ENTRYPOINT[1:]),  # noqa: SLF001
            "Labels": {
                "com.lyraflock-kb.verification-code": "docling-runtime-check-v1",
                "com.lyraflock-kb.verification-ref": verification_ref,
            },
            "Env": [],
        },
        "HostConfig": {
            "AutoRemove": False,
            "ReadonlyRootfs": True,
            "Privileged": False,
            "CapDrop": ["ALL"],
            "CapAdd": [],
            "SecurityOpt": ["no-new-privileges"],
            "NanoCpus": 2_000_000_000,
            "Memory": 4 * (1 << 30),
            "PidsLimit": 256,
            "Init": True,
            "RestartPolicy": {"Name": "no", "MaximumRetryCount": 0},
            "LogConfig": {
                "Type": "local",
                "Config": {"max-size": "20m", "max-file": "5"},
            },
            "NetworkMode": "none",
            "Runtime": "runc",
            "Tmpfs": {"/tmp": "rw,nodev,noexec,nosuid,size=256m,mode=0700,uid=10021,gid=10021"},
            "PublishAllPorts": False,
            "PortBindings": {},
            "Devices": [],
            "DeviceRequests": [],
        },
        "Mounts": [],
        "NetworkSettings": {"Networks": {"none": {"IPAddress": ""}}},
        "State": state,
    }


def _runtime_image_inspect(image_reference: str) -> list[dict[str, object]]:
    """返回共享执行器镜像身份及零声明卷预检所需的真实最小形态。"""

    return [
        {
            "Architecture": "amd64",
            "Config": {"Volumes": None},
            "Id": "sha256:" + "c" * 64,
            "Os": "linux",
            "RepoDigests": [image_reference],
        }
    ]


def test_runtime_check_executes_exact_final_image_without_network_and_cleans_container(tmp_path: Path) -> None:
    """运行证明由 exact image 的固定无网络容器产生，并按完整 ID 删除后确认不存在。"""

    locked = _locked().parser
    image_reference = "lyraflock-kb/docling-worker@sha256:" + "b" * 64
    container_id = "e" * 64
    verification_ref = "f" * 32
    commands: list[tuple[str, ...]] = []
    runtime_output = canonical_json_bytes(_runtime_proof(image_reference)["runtime_check"]) + b"\n"
    created_inspect = _runtime_container_inspect(image_reference)
    exited_inspect = _runtime_container_inspect(image_reference, lifecycle="exited")
    inspect_calls = 0

    def run(
        arguments: Sequence[str],
        _timeout_seconds: int,
        _check: bool,
    ) -> subprocess.CompletedProcess[str]:
        command = tuple(arguments)
        commands.append(command)
        if command[1:3] == ("image", "inspect"):
            return subprocess.CompletedProcess(
                command,
                0,
                stdout=json.dumps(_runtime_image_inspect(image_reference)),
                stderr="",
            )
        action = command[1]
        if action == "create":
            entrypoint_index = command.index("--entrypoint")
            assert command[entrypoint_index : entrypoint_index + 3] == (
                "--entrypoint",
                "/usr/local/bin/python",
                image_reference,
            )
            assert command[-4:] == (
                "-m",
                "knowledge_base.workers.document_parser_once",
                "--self-test",
                "parser",
            )
            network_index = command.index("--network")
            assert command[network_index : network_index + 2] == ("--network", "none")
            return subprocess.CompletedProcess(command, 0, stdout=container_id + "\n", stderr="")
        if action == "inspect":
            nonlocal inspect_calls
            inspect_calls += 1
            inspected = created_inspect if inspect_calls == 1 else exited_inspect
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps([inspected]), stderr="")
        if action == "wait":
            return subprocess.CompletedProcess(command, 0, stdout="0\n", stderr="")
        if action == "logs":
            return subprocess.CompletedProcess(command, 0, stdout=runtime_output.decode("utf-8"), stderr="")
        if action == "ps":
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    proof = module._run_docling_runtime_check_v1(  # noqa: SLF001
        docker_binary=tmp_path / "docker",
        image_reference=image_reference,
        final_manifest_digest=image_reference.rsplit("@", 1)[1],
        locked=locked,
        command_runner=run,
        verification_ref=verification_ref,
    )

    assert proof == _runtime_proof(image_reference)
    assert [command[1] for command in commands] == [
        "image",
        "create",
        "inspect",
        "start",
        "wait",
        "inspect",
        "logs",
        "rm",
        "ps",
    ]


def test_runtime_check_recovers_and_removes_exact_container_after_create_result_unknown(tmp_path: Path) -> None:
    """create 已生效但客户端结果未知时，按唯一 ref 回读完整 ID 并精确清理。"""

    locked = _locked().parser
    image_reference = "lyraflock-kb/docling-worker@sha256:" + "b" * 64
    container_id = "e" * 64
    verification_ref = "f" * 32
    inspect = _runtime_container_inspect(image_reference)
    commands: list[tuple[str, ...]] = []
    ps_calls = 0

    def run(
        arguments: Sequence[str],
        timeout_seconds: int,
        _check: bool,
    ) -> subprocess.CompletedProcess[str]:
        nonlocal ps_calls
        command = tuple(arguments)
        commands.append(command)
        if command[1:3] == ("image", "inspect"):
            return subprocess.CompletedProcess(
                command,
                0,
                stdout=json.dumps(_runtime_image_inspect(image_reference)),
                stderr="",
            )
        action = command[1]
        if action == "create":
            raise subprocess.TimeoutExpired(command, timeout_seconds)
        if action == "ps":
            ps_calls += 1
            stdout = container_id + "\n" if ps_calls == 1 else ""
            return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")
        if action == "inspect":
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps([inspect]), stderr="")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    with pytest.raises(module.ImportImageBuildVerificationRecordError, match="parser_runtime_probe_unavailable"):
        module._run_docling_runtime_check_v1(  # noqa: SLF001
            docker_binary=tmp_path / "docker",
            image_reference=image_reference,
            final_manifest_digest=image_reference.rsplit("@", 1)[1],
            locked=locked,
            command_runner=run,
            verification_ref=verification_ref,
        )

    assert [command[1] for command in commands] == [
        "image",
        "create",
        "ps",
        "inspect",
        "inspect",
        "rm",
        "ps",
    ]


def test_runtime_check_records_cleanup_debt_when_create_result_is_unknown_and_lookup_is_empty(
    tmp_path: Path,
) -> None:
    """create 结果未知后的单次空快照不能充当迟到容器不存在的证明。"""

    locked = _locked().parser
    image_reference = "lyraflock-kb/docling-worker@sha256:" + "b" * 64
    verification_ref = "f" * 32

    def run(
        arguments: Sequence[str],
        timeout_seconds: int,
        _check: bool,
    ) -> subprocess.CompletedProcess[str]:
        command = tuple(arguments)
        if command[1:3] == ("image", "inspect"):
            return subprocess.CompletedProcess(
                command,
                0,
                stdout=json.dumps(_runtime_image_inspect(image_reference)),
                stderr="",
            )
        if command[1] == "create":
            raise subprocess.TimeoutExpired(command, timeout_seconds)
        assert command[1] == "ps"
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    with pytest.raises(module._ParserRuntimeCleanupDebt) as captured:  # noqa: SLF001
        module._run_docling_runtime_check_v1(  # noqa: SLF001
            docker_binary=tmp_path / "docker",
            image_reference=image_reference,
            final_manifest_digest=image_reference.rsplit("@", 1)[1],
            locked=locked,
            command_runner=run,
            verification_ref=verification_ref,
        )

    assert captured.value.verification_ref == verification_ref
    assert captured.value.observed_container_ids == ()


def test_inspect_label_mismatch_removes_entire_record_set(tmp_path: Path) -> None:
    """验证镜像回读标签不符时删除本次生成的整组记录。"""
    output = tmp_path / "verification-records"

    with pytest.raises(module.ImportImageBuildVerificationRecordError, match="inspect_config"):
        module.generate_import_image_build_verification_records_v1(
            **_inputs(tmp_path, mismatch_parser_label=True),
            output_root=output,
        )

    assert not output.exists()


def test_oci_wrapper_digest_mismatch_rejects_before_publishing_records(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Buildx 外层索引指向被改写的内层 blob 时不发布镜像身份。"""

    inputs = _inputs(tmp_path)
    parser_root = inputs["oci_roots"]["docling-worker"]
    outer = json.loads((parser_root / "index.json").read_bytes())
    digest = outer["manifests"][0]["digest"]
    (parser_root / "blobs" / "sha256" / digest.removeprefix("sha256:")).write_bytes(b"{}")
    monkeypatch.setattr(module, "_run_docling_runtime_check_v1", lambda **_kwargs: {})
    output = tmp_path / "verification-records"
    with pytest.raises(module.ImportImageBuildVerificationRecordError, match="image_oci_blob_size_mismatch"):
        module.generate_import_image_build_verification_records_v1(**inputs, output_root=output)
    assert not output.exists()


@pytest.mark.parametrize("member", ["config", "layer"])
@pytest.mark.parametrize(
    ("change", "expected_code"),
    [
        ("missing", "image_oci_blob_unavailable"),
        ("size", "image_oci_blob_size_mismatch"),
        ("digest", "image_oci_blob_digest_mismatch"),
    ],
)
def test_oci_payload_blobs_are_read_before_records_are_published(
    tmp_path: Path, member: str, change: str, expected_code: str,
) -> None:
    """实际 config/layer 缺失或字节变化时不能凭描述符生成镜像验证记录。"""

    inputs = _inputs(tmp_path)
    project_root = inputs["oci_roots"]["project-service"]
    project_index = json.loads((project_root / "index.json").read_bytes())
    manifest_digest = project_index["manifests"][0]["digest"]
    manifest = json.loads((project_root / "blobs" / "sha256" / manifest_digest.removeprefix("sha256:")).read_bytes())
    descriptor = manifest["config"] if member == "config" else manifest["layers"][0]
    blob = project_root / "blobs" / "sha256" / descriptor["digest"].removeprefix("sha256:")
    if change == "missing":
        blob.unlink()
    elif change == "size":
        blob.write_bytes(blob.read_bytes() + b"x")
    else:
        blob.write_bytes(b"x" * descriptor["size"])
    output = tmp_path / "verification-records"
    with pytest.raises(module.ImportImageBuildVerificationRecordError, match=expected_code):
        module.generate_import_image_build_verification_records_v1(**inputs, output_root=output)
    assert not output.exists()
