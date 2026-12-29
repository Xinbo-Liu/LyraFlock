"""从本实例的安装回执、离线构建记录和本机 OCI 引擎解析资料执行能力。"""

import hashlib
import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from agent_contracts.deployment.instance_spec import decode_configuration_object
from agent_contracts.deployment.knowledge_instance import KnowledgeInstanceResourcesV1
from agent_contracts.deployment.oci import (
    LocalLinuxAmd64ImageLockV1,
    select_local_immutable_reference_v1,
    verify_local_linux_amd64_image_v1,
)
from agent_contracts.deployment.runtime_layout import (
    HOST_DOCKER_EXECUTABLE_PATH,
    ISOLATED_KNOWLEDGE_RUN_LABEL,
    KNOWLEDGE_BINDING_RECORD_ROOT_PATH,
    KNOWLEDGE_CANDIDATE_LOCK_PATH,
    KNOWLEDGE_DOCLING_RUNTIME_VERIFICATION_RECORD_PATH,
    WORKBENCH_OCI_EXECUTION_INSTANCE,
    WORKBENCH_OCI_EXECUTOR_REGISTRATION,
)
from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from host_filesystem.trusted_posix_path import read_trusted_root_regular_v1
from knowledge_base.adapters.execution.content_task_broker_host import (
    ContentBrokerArtifactsV1,
    PosixContentTaskBrokerHostV1,
)
from knowledge_base.adapters.execution.deployment_paths import DeploymentPathsV1, bind_isolated_deployment_paths_v1
from knowledge_base.adapters.filesystem.version_baseline import KnowledgeContractBaselineResolverV1
from knowledge_base.domain.execution.local_launcher import VerifiedRuntimeBindingRecordV1
from knowledge_base.domain.foundation.version import KnowledgeContractBaselineV1
from knowledge_base.domain.governance.binding_identity import (
    KNOWLEDGE_DOCLING_WORKER_IMAGE_BINDING_ID_V1,
    KNOWLEDGE_PROJECT_SERVICE_IMAGE_BINDING_ID_V1,
)
from knowledge_base.ports.local_launcher import AuthenticatedLocalCallerV1, LocalCallerSourceV1
from runtime_control.container_identity import broker_peer_container_id_v1
from runtime_control.docker import DockerClientEnvironmentV1, PosixBoundedDockerExecutorV1

INSTANCE_BINDING = Path(WORKBENCH_OCI_EXECUTION_INSTANCE)
BROKER_EXECUTABLE = Path("/usr/local/libexec/lyraflock-oci-content-broker")


@contextmanager
def execution_paths() -> Iterator[DeploymentPathsV1]:
    raw = read_trusted_root_regular_v1(INSTANCE_BINDING, mode=0o440, maximum_bytes=65536)
    identity = decode_configuration_object(raw.decode("utf-8"))["deployment_identity"]
    with bind_isolated_deployment_paths_v1(
        approved_test_root=Path(identity["approved_test_root"]), run_ref=Path(identity["run_root"]).name,
        instance_resources=KnowledgeInstanceResourcesV1.from_object(identity["instance_resources"]),
    ) as paths:
        if paths.input_identity() != identity:
            raise ValueError("operation_instance_binding_changed")
        yield paths


def _record(paths: DeploymentPathsV1, logical: Path) -> dict[str, Any]:
    raw = read_trusted_root_regular_v1(
        paths.host_path(logical), approved_root=paths.approved_root, mode=0o440, maximum_bytes=2 << 20,
    )
    row = loads_strict_json(raw.decode("utf-8"))
    if not isinstance(row, dict) or raw != canonical_json_bytes_v1(row):
        raise ValueError("operation_build_record_invalid")
    digest = "sha256:" + hashlib.sha256(canonical_json_bytes_v1({
        key: value for key, value in row.items() if key != "record_digest"
    })).hexdigest()
    if digest != row.get("record_digest"):
        raise ValueError("operation_build_record_digest_mismatch")
    return row


@dataclass(frozen=True)
class ExecutionImages:
    """当前安装的执行器及本次命令需要的镜像证明。"""

    baseline: KnowledgeContractBaselineV1
    caller: AuthenticatedLocalCallerV1
    bindings: dict[str, VerifiedRuntimeBindingRecordV1]

    def verify(
        self, binding_id: str, *, baseline: KnowledgeContractBaselineV1, observed_at: datetime,
    ) -> VerifiedRuntimeBindingRecordV1:
        if baseline != self.baseline or binding_id not in self.bindings:
            raise ValueError("operation_build_registration_mismatch")
        return self.bindings[binding_id]

    @classmethod
    def read(cls, paths: DeploymentPathsV1, *, parser_required: bool) -> "ExecutionImages":
        baseline = KnowledgeContractBaselineResolverV1(deployment_paths=paths).resolve()
        records = Path(KNOWLEDGE_DOCLING_RUNTIME_VERIFICATION_RECORD_PATH).parent
        build = _record(paths, records / "build-input-manifest.json")
        project = _record(paths, records / "project-service-image.json")
        registered = _record(paths, Path(KNOWLEDGE_BINDING_RECORD_ROOT_PATH) /
                             (KNOWLEDGE_PROJECT_SERVICE_IMAGE_BINDING_ID_V1 + ".json"))
        manifest = project["final_linux_amd64_manifest_digest"]
        if (registered["evidence"]["final_linux_amd64_manifest_digest"] != manifest
                or registered["candidate_lock_digest"] != build["candidate_lock_digest"]
                or build["candidate_lock_digest"] != baseline.candidate_lock_digest
                or registered["version_manifest_digest"] != build["version_manifest_digest"]
                or build["version_manifest_digest"] != baseline.version_manifest_digest
                or registered["evidence"]["source_commit"] != project["source_commit"]
                or project["source_inventory_digest"] != build["source_inventory_digest"]
                or project["source_commit"] != build["source_commit"]):
            raise ValueError("operation_build_registration_mismatch")
        docker = PosixBoundedDockerExecutorV1(
            docker_binary=Path(HOST_DOCKER_EXECUTABLE_PATH),
            client_environment=DockerClientEnvironmentV1.LOCAL_UNIX_SOCKET,
        )
        binary = str(docker.docker_binary_v1)
        cid = broker_peer_container_id_v1(Path("/proc/self/cgroup").read_text(encoding="ascii"))
        observed = loads_strict_json(docker.run((binary, "inspect", cid), 5, True).stdout)
        if not isinstance(observed, list) or len(observed) != 1 or not isinstance(observed[0], dict):
            raise ValueError("operation_container_identity_invalid")
        if paths.instance_resources is None:
            raise ValueError("operation_instance_binding_missing")
        row = observed[0]
        labels = row["Config"]["Labels"]
        registration = read_trusted_root_regular_v1(Path(WORKBENCH_OCI_EXECUTOR_REGISTRATION),
                                                    mode=0o444, maximum_bytes=4096)
        installed = {"instance": paths.instance_resources.instance_id, "run_ref": paths.run_ref,
                     "image_id": row["Image"], "project": labels.get("com.docker.compose.project")}
        if (os.geteuid() != 0 or os.getegid() != 0 or row["Id"] != cid or not row["State"]["Running"]
                or not row["HostConfig"]["ReadonlyRootfs"] or row["Config"]["Image"] != row["Image"]
                or registration != canonical_json_bytes_v1(installed)
                or labels.get("com.docker.compose.service") != "operations"
                or labels.get("com.lyraflock.instance") != paths.instance_resources.instance_id
                or labels.get(ISOLATED_KNOWLEDGE_RUN_LABEL) != paths.run_ref):
            raise ValueError("operation_supervisor_identity_invalid")
        facts = {"container_id": cid, "image_id": row["Image"], "run_ref": paths.run_ref,
                 "instance": paths.instance_resources.instance_id, "baseline": baseline.candidate_lock_digest}
        digest = "sha256:" + hashlib.sha256(canonical_json_bytes_v1(facts)).hexdigest()
        source = LocalCallerSourceV1.OCI_OPERATIONS
        caller = AuthenticatedLocalCallerV1(source, os.geteuid(), os.getegid(), source.value, digest)
        bindings = {
            source.value: VerifiedRuntimeBindingRecordV1(source.value, digest, facts),
            KNOWLEDGE_PROJECT_SERVICE_IMAGE_BINDING_ID_V1: VerifiedRuntimeBindingRecordV1(
                KNOWLEDGE_PROJECT_SERVICE_IMAGE_BINDING_ID_V1, registered["record_digest"], registered["evidence"],
            ),
        }
        manifests = [manifest]
        if parser_required:
            parser = _record(paths, records / "docling-worker-image.json")
            candidate_raw = read_trusted_root_regular_v1(
                paths.host_path(Path(KNOWLEDGE_CANDIDATE_LOCK_PATH)), approved_root=paths.approved_root,
                mode=0o444, maximum_bytes=4 << 20,
            )
            candidate = decode_configuration_object(candidate_raw.decode("utf-8"))
            policy = canonical_json_bytes_v1(candidate["fixed_policies"]["parser"])
            if ("sha256:" + hashlib.sha256(candidate_raw).hexdigest() != baseline.candidate_lock_digest
                    or "sha256:" + hashlib.sha256(policy).hexdigest() != parser["parser_policy_digest"]
                    or parser["model_inventory_digest"] != build["docling_model_inventory_digest"]
                    or parser["wheel_inventory_digest"] != build["docling_wheel_inventory_digest"]):
                raise ValueError("operation_build_registration_mismatch")
            bindings[KNOWLEDGE_DOCLING_WORKER_IMAGE_BINDING_ID_V1] = VerifiedRuntimeBindingRecordV1(
                KNOWLEDGE_DOCLING_WORKER_IMAGE_BINDING_ID_V1, parser["record_digest"], parser,
            )
            manifests.append(parser["final_linux_amd64_manifest_digest"])
        listing = docker.run((binary, "image", "ls", "--all", "--digests", "--no-trunc",
                              "--format", "{{json .}}"), 10, True).stdout
        for manifest_digest in manifests:
            ref = select_local_immutable_reference_v1(manifest_digest, listing)
            verify_local_linux_amd64_image_v1(
                LocalLinuxAmd64ImageLockV1(immutable_reference=ref, linux_amd64_manifest_digest=manifest_digest),
                docker.run((binary, "image", "inspect", ref), 10, True).stdout,
            )
        return cls(baseline, caller, bindings)


def installed_content_broker_host(paths: DeploymentPathsV1) -> PosixContentTaskBrokerHostV1:
    """用本实例已核验的执行器、项目镜像和解析器证据建立资料代理。"""
    bindings = ExecutionImages.read(paths, parser_required=True).bindings

    def digest(binding: str, field: str) -> str:
        value = bindings[binding].evidence[field]
        if not isinstance(value, str):
            raise ValueError("operation_broker_artifact_invalid")
        return value

    parser = KNOWLEDGE_DOCLING_WORKER_IMAGE_BINDING_ID_V1
    artifacts = ContentBrokerArtifactsV1(
        "oci_content_task_broker", digest(LocalCallerSourceV1.OCI_OPERATIONS.value, "image_id"),
        digest(KNOWLEDGE_PROJECT_SERVICE_IMAGE_BINDING_ID_V1, "final_linux_amd64_manifest_digest"),
        digest(parser, "final_linux_amd64_manifest_digest"), digest(parser, "parser_policy_digest"),
        digest(parser, "offline_build_proof_digest"),
    )
    return PosixContentTaskBrokerHostV1(deployment_paths=paths, deployed_artifacts=artifacts)
