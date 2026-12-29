"""后端只读核验真实已登记的查询启用证据，不执行宿主 probe 或接受调用方通过结论。"""

from __future__ import annotations

import asyncio
import os
import re
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from agent_contracts.deployment.knowledge_instance import KnowledgeInstanceResourcesV1
from agent_contracts.deployment.runtime_layout import (
    KNOWLEDGE_APPLICATION_READER_PATH,
    KNOWLEDGE_BINDING_PROBE_PATH,
    KNOWLEDGE_BINDING_RECORD_ROOT_PATH,
    KNOWLEDGE_CANONICAL_ROOT_PATH,
)
from agent_contracts.knowledge.context import KnowledgeScopeV1
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1, decode_canonical_json_object_v1
from agent_contracts.knowledge.query_result import KnowledgeResultReason
from knowledge_base.adapters.embedding_instance import (
    INSTANCE_FILE,
    deployment_record_v1,
    effective_candidate_v1,
    instance_digest_v1,
    pinned_instance_v1,
)
from knowledge_base.adapters.execution.deployment_paths import DeploymentPathsV1, bind_deployment_input_digest_v1
from knowledge_base.adapters.execution.storage_capacity import (
    observe_directory_capacity_v1,
    read_installed_capacity_profile_v1,
)
from knowledge_base.adapters.filesystem.backend_binding_files import (
    QUERY_DEPLOYMENT_RECORD_FILENAME_V1,
    BackendBindingInstallationV1,
    _mapping,
    backend_binding_metadata_v1,
    read_backend_binding_installation_v1,
)
from knowledge_base.adapters.filesystem.backend_binding_files import (
    read_backend_binding_file_v1 as _read_fixed,
)
from knowledge_base.adapters.filesystem.version_baseline import KnowledgeContractBaselineResolverV1
from knowledge_base.adapters.query.tokenizer_runtime_binding import tokenizer_binding_from_candidate_v1
from knowledge_base.domain.execution.service_endpoints import (
    KnowledgeServiceEndpointProfileV1,
    KnowledgeServiceEndpointsV1,
)
from knowledge_base.domain.execution.storage_capacity import StorageCapacityProfileV1, StorageCapacityTierV1
from knowledge_base.domain.foundation.content import TokenizerRuntimeBindingV1
from knowledge_base.domain.foundation.version import KnowledgeContractBaselineV1
from knowledge_base.domain.governance.binding_identity import (
    binding_candidate_input_digest_v1,
    binding_runner_identity_v1,
    binding_verifier_identity_v1,
)
from knowledge_base.domain.query.models import KnowledgeQueryFailure

_APPLICATION_READER_PATH = Path(KNOWLEDGE_APPLICATION_READER_PATH)
_RECORDS = Path(KNOWLEDGE_BINDING_RECORD_ROOT_PATH)
_PROBE = Path(KNOWLEDGE_BINDING_PROBE_PATH)
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_SOURCE_COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_PROFILES = {
    "knowledge-project-service-image-digest": ("probe_knowledge_project_service_image", "artifact_build"),
}
_DEVELOPMENT_PROFILES = {
    "first-release-sufficiency-thresholds": (
        "calibrate_first_release_sufficiency_thresholds",
        "controlled_calibration",
    ),
    "public-knowledge-seed-package": ("calibrate_public_knowledge_seed_package", "controlled_calibration"),
}


def _pointer(document: Mapping[str, object], pointer: str) -> object:
    """只解析当前候选内登记的对象 JSON Pointer，不接受其他来源。"""
    if not pointer.startswith("#/"):
        raise ValueError("query verification pointer invalid")
    current: object = document
    for token in pointer[2:].split("/"):
        if "~" in token.replace("~0", "").replace("~1", ""):
            raise ValueError("query verification pointer invalid")
        current = _mapping(current)[token.replace("~1", "/").replace("~0", "~")]
    return current


def query_deployment_identity_bytes_v1(paths: DeploymentPathsV1, *, provider_entrypoint_sha256: str) -> bytes:
    """安装器从活根能力导出同一摘要输入及 records 挂载 inode；生产不生成此隔离声明。

    root 将声明发布到既有记录目录的固定文件，并给予 backend UID 只读 ACL。
    宿主根 inode 是受信安装声明，后端只独立核对其可见的 records 挂载身份。

    参数:
        paths（DeploymentPathsV1）表示安装期间仍持有稳定根句柄的隔离部署能力。
        provider_entrypoint_sha256（str）表示同一安装中实际 binding-probe 单文件制品的完整 SHA-256。

    返回:
        bytes: 固定安装断言的规范字节，仅描述身份而不能恢复目录能力。
    """
    identity = paths.input_identity()
    if identity is None or _DIGEST.fullmatch(provider_entrypoint_sha256) is None:
        raise ValueError("query deployment installation identity invalid")
    with paths.open_host_parent(paths.host_path(_RECORDS / QUERY_DEPLOYMENT_RECORD_FILENAME_V1)) as (parent, _):
        snapshot = os.fstat(parent)
        result = canonical_json_bytes_v1(
            {
                "schema_version": 1,
                "deployment_identity": identity,
                "embedding_instance_digest": instance_digest_v1(deployment_record_v1(paths)),
                "provider_entrypoint_sha256": provider_entrypoint_sha256,
                "binding_records_directory": {"device": snapshot.st_dev, "inode": snapshot.st_ino},
            }
        )
    paths.require_unchanged()
    return result


@dataclass(frozen=True, slots=True)
class QueryRuntimeInputsV1:
    """启动器安装断言导出的只读配置；不含 gate 结论或文件读取能力。"""

    endpoints: KnowledgeServiceEndpointsV1
    tokenizer: TokenizerRuntimeBindingV1

    @classmethod
    def from_installation(cls, installation: BackendBindingInstallationV1) -> QueryRuntimeInputsV1:
        """从同一候选和部署声明选择服务端点与本地分词器。"""
        if installation.deployment is None:
            endpoints = KnowledgeServiceEndpointsV1(KnowledgeServiceEndpointProfileV1.PRODUCTION)
        else:
            resources = KnowledgeInstanceResourcesV1.from_object(installation.deployment["instance_resources"])
            endpoints = KnowledgeServiceEndpointsV1.from_instance(resources)
        from knowledge_base.adapters.embedding_instance import installed_embedding_profile_v1
        from knowledge_base.adapters.embedding_profile import EmbeddingProfileV1

        candidate = effective_candidate_v1(installation.document)
        profile = EmbeddingProfileV1.from_candidate(candidate)
        if profile != installed_embedding_profile_v1():
            raise ValueError("embedding_runtime_projection_stale")
        tokenizer = tokenizer_binding_from_candidate_v1(candidate)
        profile.require_binding(tokenizer.identity)
        return cls(endpoints, tokenizer)


class RootRecordedQueryVerificationV1:
    """正式查询核部署制品；开发评测记录不参与正式访问判定。"""

    def __init__(self) -> None:
        """固定生产挂载路径；隔离绑定仅由同一冻结 probe 和 root 安装输入确定。"""
        self._baseline = KnowledgeContractBaselineResolverV1()
        self._runtime_identity: tuple[object, ...] | None = None
        self._installation_paths: tuple[Path, ...] = ()
        self._runtime_metadata: tuple[tuple[object, ...], ...] | None = None
        self._verification_lock = threading.Lock()
        self._verified_metadata: tuple[tuple[object, ...], ...] | None = None

    async def verify(self, scope: KnowledgeScopeV1, *, deadline_boottime_ns: int) -> None:
        """同一安装首次核完整部署制品；后续检查安装身份未被替换。

        参数:
            scope（KnowledgeScopeV1）表示本消息确定的组织或公共知识范围；这里不缓存账户或资料授权。
            deadline_boottime_ns（int）表示原调用在 BOOTTIME 时钟上的绝对截止，不在阶段切换时延长。

        返回:
            None: 正式查询不消费开发评测阈值。
        """
        try:
            if type(scope) is not KnowledgeScopeV1:
                raise TypeError("query verification scope invalid")
            if time.clock_gettime_ns(time.CLOCK_BOOTTIME) >= deadline_boottime_ns:
                raise TimeoutError
            await asyncio.to_thread(self._verify, deadline_boottime_ns)
            if time.clock_gettime_ns(time.CLOCK_BOOTTIME) >= deadline_boottime_ns:
                raise TimeoutError
        except (KnowledgeQueryFailure, TimeoutError):
            raise
        except Exception as error:
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED) from error

    def load_runtime(self) -> QueryRuntimeInputsV1:
        """启动时固定真实部署输入，不读取校准结论，也不创建宿主目录能力。

        返回:
            QueryRuntimeInputsV1: 已核同一安装事实的端点和本地分词器身份。
        """
        sources: tuple[Path, ...] = (*self._baseline.input_paths, _PROBE, _APPLICATION_READER_PATH)
        if pinned_instance_v1() is not None:
            sources += (INSTANCE_FILE,)
        before = backend_binding_metadata_v1(sources)
        installation = read_backend_binding_installation_v1(self._baseline)
        if before != backend_binding_metadata_v1(sources):
            raise ValueError("query installation changed during initialization")
        identity = installation.runtime_identity
        if self._runtime_identity is not None and self._runtime_identity != identity:
            raise ValueError("query runtime installation changed")
        paths = sources + (
            (_RECORDS / QUERY_DEPLOYMENT_RECORD_FILENAME_V1,) if installation.deployment is not None else ()
        )
        metadata = backend_binding_metadata_v1(paths)
        if self._runtime_metadata is not None and self._runtime_metadata != metadata:
            raise ValueError("query runtime installation changed")
        inputs = QueryRuntimeInputsV1.from_installation(installation)
        self._runtime_identity, self._installation_paths, self._runtime_metadata = identity, paths, metadata
        return inputs

    def _verify(self, deadline: int) -> None:
        """每次观察开发容量并核安装；账户和资料授权由查询独立检查。"""
        self._require_development_capacity()
        self.verify_installation(deadline_boottime_ns=deadline)

    @staticmethod
    def _require_development_capacity() -> None:
        """实例紧急容量只暂停本次知识调用；即时观察真实正文挂载，不写空间关闭状态。"""
        profile = read_installed_capacity_profile_v1()
        if profile is not StorageCapacityProfileV1.DEVELOPMENT_WORKBENCH:
            return
        try:
            # 查询账户对正文根只有遍历权限，O_PATH 可观测挂载而不要求列出业务文件。
            from knowledge_base.adapters.execution.deployment_paths import PRODUCTION_DEPLOYMENT_PATHS_V1
            from knowledge_base.adapters.filesystem.canonical_evidence import CanonicalEvidenceError, _open_parent

            with _open_parent(
                PRODUCTION_DEPLOYMENT_PATHS_V1,
                Path(KNOWLEDGE_CANONICAL_ROOT_PATH) / "capacity-observation",
                traversal_only=True,
            ) as (directory, _):
                snapshot = observe_directory_capacity_v1(directory, profile=profile)
        except (OSError, ValueError, CanonicalEvidenceError):
            raise KnowledgeQueryFailure(KnowledgeResultReason.RESOURCE_SATURATED) from None
        if snapshot.tier is StorageCapacityTierV1.EMERGENCY:
            raise KnowledgeQueryFailure(KnowledgeResultReason.RESOURCE_SATURATED)

    def verify_installation(self, *, deadline_boottime_ns: int) -> None:
        """同进程共享不变制品的核验；安装输入变化时拒绝继续使用，须重新装配。"""
        deadline = deadline_boottime_ns
        with self._verification_lock:
            if time.clock_gettime_ns(time.CLOCK_BOOTTIME) >= deadline:
                raise TimeoutError
            if self._runtime_metadata is None:
                self.load_runtime()
            if backend_binding_metadata_v1(self._installation_paths) != self._runtime_metadata:
                raise ValueError("query runtime installation changed")
            files = (*self._installation_paths,
                     *(_RECORDS / (binding + ".json") for binding in _PROFILES))
            before = backend_binding_metadata_v1(files)
            if self._verified_metadata is not None:
                if self._verified_metadata != before:
                    raise ValueError("query verification inputs changed")
                return
            self._verify_original(deadline)
            if before != backend_binding_metadata_v1(files):
                raise ValueError("query verification inputs changed during validation")
            self._verified_metadata = before

    def _verify_original(self, deadline: int) -> None:
        """同次核对候选、入口、挂载和部署制品记录；不要求开发评测记录。"""
        installation = read_backend_binding_installation_v1(self._baseline)
        if installation.runtime_identity != self._runtime_identity:
            raise ValueError("query runtime installation changed")
        for binding_id in _PROFILES:
            if time.clock_gettime_ns(time.CLOCK_BOOTTIME) >= deadline:
                raise TimeoutError
            record_raw, observed = _read_fixed(
                _RECORDS / (binding_id + ".json"), mode=0o440, maximum=65_536, acl_access=4
            )
            if installation.records_identity is not None and installation.records_identity != {
                "device": observed.st_dev,
                "inode": observed.st_ino,
            }:
                raise ValueError("query record mount changed")
            verify_backend_binding_record_v1(
                installation.document,
                installation.baseline,
                binding_id,
                record_raw,
                source=installation.source_commit,
                probe_digest=installation.probe_digest,
                deployment=installation.deployment,
            )
        # 再读实际固定入口和基线，禁止在多份证据读取之间更换整个部署。
        final_probe, _ = _read_fixed(_PROBE, mode=0o750, maximum=16_777_216, acl_access=4)
        if final_probe != installation.probe or self._baseline.resolve() != installation.baseline:
            raise ValueError("query verification deployment changed")


def verify_backend_binding_record_v1(
    document: Mapping[str, object],
    baseline: KnowledgeContractBaselineV1,
    binding_id: str,
    payload: bytes,
    *,
    source: str,
    probe_digest: str,
    deployment: Mapping[str, object] | None,
    prior: Mapping[str, Mapping[str, object]] | None = None,
    evaluation_policy_digest: str | None = None,
) -> Mapping[str, object]:
    """独立核验部署或开发记录；调用方决定实际要求哪些绑定。"""
    if (
        not isinstance(source, str)
        or _SOURCE_COMMIT.fullmatch(source) is None
        or not isinstance(probe_digest, str)
        or _DIGEST.fullmatch(probe_digest) is None
    ):
        raise ValueError("query verification release identity invalid")
    binding = _mapping(_mapping(document["derived_bindings"])[binding_id])
    function, runner = (_PROFILES | _DEVELOPMENT_PROFILES)[binding_id]
    procedure = "bind:" + binding_id + ":v1"
    registry = _mapping(_mapping(document["fixed_policies"])["binding_probe_registry"])
    profile = _mapping(_mapping(registry["procedure_profiles"])[procedure])
    if (
        binding.get("binding_id") != binding_id
        or binding.get("procedure_id") != procedure
        or binding.get("verification_record_ttl_seconds") is not None
        or registry.get("entrypoint") != _PROBE.as_posix()
        or profile != {"probe_function": function, "runner_code": runner}
    ):
        raise ValueError("query verification procedure mismatch")
    refs = binding.get("input_identity_refs")
    if (
        not isinstance(refs, list)
        or not refs
        or any(not isinstance(ref, str) for ref in refs)
        or refs != sorted(set(refs))
    ):
        raise ValueError("query verification frozen refs invalid")
    resolved: dict[str, object] = {
        "input_identity_refs": [{"identity_ref": ref, "value": _pointer(document, ref)} for ref in refs]
    }
    if "build_inputs" in binding:
        resolved["build_inputs"] = binding["build_inputs"]
    if "binding_contract" in binding:
        resolved["binding_contract"] = binding["binding_contract"]
    expected_input = bind_deployment_input_digest_v1(binding_candidate_input_digest_v1(resolved), deployment)
    record = dict(decode_canonical_json_object_v1(payload, field_name="query_binding_record"))
    if set(record) != {
        "schema_version",
        "binding_id",
        "candidate_lock_digest",
        "version_manifest_digest",
        "resolved_input_digest",
        "procedure_id",
        "verifier_identity_digest",
        "evidence",
        "checked_at",
        "outcome",
        "record_digest",
    }:
        raise ValueError("query verification record fields invalid")
    if record.pop("record_digest") != binding_candidate_input_digest_v1(record):
        raise ValueError("query verification record digest mismatch")
    if (
        type(record["schema_version"]) is not int
        or record["schema_version"] != 1
        or record["binding_id"] != binding_id
        or record["candidate_lock_digest"] != baseline.candidate_lock_digest
        or record["version_manifest_digest"] != baseline.version_manifest_digest
        or record["resolved_input_digest"] != expected_input
        or record["procedure_id"] != procedure
        or record["outcome"] != "passed"
    ):
        raise ValueError("query verification record identity mismatch")
    checked = record["checked_at"]
    if (
        not isinstance(checked, str)
        or datetime.strptime(checked, "%Y-%m-%dT%H:%M:%S.%fZ").strftime("%Y-%m-%dT%H:%M:%S.%fZ") != checked
    ):
        raise ValueError("query verification timestamp invalid")
    if datetime.strptime(checked, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC) > datetime.now(UTC):
        raise ValueError("query verification timestamp future")
    evidence = _mapping(record["evidence"])
    evidence_fields = binding.get("required_evidence_fields")
    if (
        not isinstance(evidence_fields, list)
        or any(not isinstance(field, str) for field in evidence_fields)
        or sorted(evidence) != sorted(evidence_fields)
    ):
        raise ValueError("query verification evidence fields invalid")
    for name, value in evidence.items():
        if name.endswith(("_digest", "_sha256", "_fingerprint")) and (
            not isinstance(value, str) or _DIGEST.fullmatch(value) is None
        ):
            raise ValueError("query verification evidence digest invalid")
    if runner == "artifact_build":
        if "source_commit" in evidence and evidence.get("source_commit") != source:
            raise ValueError("query verification image source mismatch")
        runner_digest = binding_runner_identity_v1(source_commit=source, provider_entrypoint_sha256=probe_digest)
    else:
        if prior is None:
            raise ValueError("development verification image record missing")
        runner_digest = binding_runner_identity_v1(
            project_service_image_digest=str(
                prior["knowledge-project-service-image-digest"]["final_linux_amd64_manifest_digest"]
            ),
            provider_entrypoint_sha256=probe_digest,
        )
    verifier = binding_verifier_identity_v1(
        runner_artifact_digest=runner_digest,
        provider_entrypoint=_PROBE.as_posix(),
        provider_entrypoint_sha256=probe_digest,
        procedure_id=procedure,
        probe_function=function,
    )
    if record["verifier_identity_digest"] != verifier:
        raise ValueError("query verification runner mismatch")
    if (
        binding_id == "knowledge-project-service-image-digest"
        and evidence["base_image_linux_amd64_manifest_digest"]
        != _mapping(_mapping(binding["build_inputs"])["base_image"])["linux_amd64_manifest_digest"]
    ):
        raise ValueError("query verification base image mismatch")
    if binding_id == "first-release-sufficiency-thresholds":
        if type(evidence["safety_hard_failure_count"]) is not int or evidence["safety_hard_failure_count"] != 0:
            raise ValueError("evaluation calibration safety failure")
        if (
            evaluation_policy_digest is None
            or _DIGEST.fullmatch(evaluation_policy_digest) is None
            or evidence["evaluation_policy_digest"] != evaluation_policy_digest
        ):
            raise ValueError("evaluation calibration policy mismatch")
    if binding_id == "public-knowledge-seed-package" and evidence["classification_code"] != "public":
        raise ValueError("evaluation public seed classification invalid")
    return evidence
