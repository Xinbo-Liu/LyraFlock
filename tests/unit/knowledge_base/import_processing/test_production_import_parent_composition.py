"""资料处理父工作器只装配一条任务绑定且可完整清理的生产路径。"""

from __future__ import annotations

import asyncio
import json
from hashlib import sha256
from pathlib import Path
from typing import ClassVar, cast

import pytest

import knowledge_base.adapters.document_processing.document_processing_runtime as runtime_module
import knowledge_base.adapters.execution.content_task_broker as broker_module
import knowledge_base.adapters.execution.knowledge_service_endpoints_runtime as endpoints_module
import knowledge_base.adapters.execution.linux_launcher_proofs as proofs_module
import knowledge_base.composition as composition
from agent_contracts.knowledge.primitives import KnowledgeContractError
from knowledge_base.adapters.document_processing.import_claim_resources import PosixImportClaimResourceFactoryV1
from knowledge_base.adapters.execution.content_task_broker import (
    BrokerCanonicalMalwareScannerFactoryV1,
)
from knowledge_base.application.import_processing.claim_processor import (
    UniqueImportClaimProcessorFactoryV1,
)
from knowledge_base.application.import_processing.operation_runner import (
    KnowledgeImportPackageParentRunner,
)
from knowledge_base.domain.build.build_broker import (
    ImportBuildOperationKindV1,
    ImportBuildWorkerInputV1,
    ImportPackageIdentityContextBindingV1,
)
from knowledge_base.domain.execution.local_launcher import OneShotDirectTaskTypeV1
from knowledge_base.domain.execution.service_endpoints import (
    KnowledgeServiceEndpointProfileV1,
    KnowledgeServiceEndpointsV1,
)
from knowledge_base.domain.foundation.version import (
    KnowledgeContractBaselineV1,
    selected_knowledge_base_contract_version_v1,
)
from knowledge_base.domain.governance.control import ImportPackageProcessingRequestV1
from knowledge_base.domain.import_processing.document_processing_runtime import (
    DocumentProcessingArtifactIdentityV1,
    DocumentProcessingRuntimeBindingV1,
)
from knowledge_base.domain.import_processing.import_operation_identity import ImportOperationIdentityV1

_DIGEST_A = "sha256:" + "a" * 64
_DIGEST_B = "sha256:" + "b" * 64
_DIGEST_C = "sha256:" + "c" * 64
_DIGEST_D = "sha256:" + "d" * 64
_DIGEST_E = "sha256:" + "e" * 64
_INVOCATION_REF = "018f0a12-3456-7abc-8123-456789abcdef"
_OPERATION_REF = "018f0a12-3457-7abc-8123-456789abcdef"
_SPACE_REF = "018f0a12-3458-7abc-8123-456789abcdef"
_STARTED_NS = 1_000_000_000
_DEADLINE_NS = 691_201_000_000_000


def _task_input() -> ImportBuildWorkerInputV1:
    return ImportBuildWorkerInputV1(
        launcher_invocation_ref=_INVOCATION_REF,
        task_code=OneShotDirectTaskTypeV1.IMPORT_BUILD_WORKER,
        candidate_lock_digest=_DIGEST_A,
        version_manifest_digest=_DIGEST_B,
        host_boot_id="12345678-1234-4234-8234-123456789abc",
        preclaim_boottime_ns=_STARTED_NS,
        profile_deadline_boottime_ns=691_501_000_000_000,
        operation_deadline_boottime_ns=_DEADLINE_NS,
        operation_kind=ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING,
        authority_binding=ImportPackageIdentityContextBindingV1(
            operation_ref=_OPERATION_REF,
            space_ref=_SPACE_REF,
            manifest_digest=_DIGEST_C,
        ),
    )


def _runtime_binding(task_input: ImportBuildWorkerInputV1) -> DocumentProcessingRuntimeBindingV1:
    return DocumentProcessingArtifactIdentityV1(
        project_binding_record_digest=_DIGEST_A,
        project_image_manifest_digest=_DIGEST_B,
        parser_binding_record_digest=_DIGEST_C,
        parser_image_manifest_digest=_DIGEST_D,
        parser_policy_digest=_DIGEST_E,
    ).bind(task_input)


class _FakeBroker:
    """只记录装配与关闭；内容动作不得在装配测试内运行。"""

    next_identity: ClassVar[ImportOperationIdentityV1] = ImportOperationIdentityV1(
        operation_ref=_OPERATION_REF,
        parent_started_boottime_ns=_STARTED_NS,
        parent_deadline_boottime_ns=_DEADLINE_NS,
    )
    instances: ClassVar[list[_FakeBroker]] = []

    def __init__(self, *, time_observations: object) -> None:
        self.time_observations = time_observations
        self.operation_identity = self.next_identity
        self.close_count = 0
        self.instances.append(self)

    def open_transport(self, *, action: object) -> None:
        raise AssertionError(f"unexpected parser action: {action!r}")

    def open_scanner(self, *, item: object, stage: object) -> None:
        raise AssertionError(f"unexpected scan action: {item!r}/{stage!r}")

    def close(self) -> None:
        self.close_count += 1


def _patch_runtime_inputs(
    monkeypatch: pytest.MonkeyPatch,
    task_input: ImportBuildWorkerInputV1,
) -> list[ImportBuildWorkerInputV1]:
    endpoint_reads: list[ImportBuildWorkerInputV1] = []
    endpoints = KnowledgeServiceEndpointsV1(KnowledgeServiceEndpointProfileV1.PRODUCTION)
    monkeypatch.setattr(
        runtime_module,
        "read_document_processing_runtime_binding_v1",
        lambda observed: _runtime_binding(observed),
    )

    def read_endpoints(observed: ImportBuildWorkerInputV1) -> KnowledgeServiceEndpointsV1:
        endpoint_reads.append(observed)
        return endpoints

    monkeypatch.setattr(endpoints_module, "read_knowledge_service_endpoints_binding_v1", read_endpoints)
    monkeypatch.setattr(broker_module, "PosixContentTaskBrokerClientV1", _FakeBroker)
    _FakeBroker.instances.clear()
    _FakeBroker.next_identity = ImportOperationIdentityV1(
        operation_ref=_OPERATION_REF,
        parent_started_boottime_ns=_STARTED_NS,
        parent_deadline_boottime_ns=_DEADLINE_NS,
    )
    return endpoint_reads


def test_runtime_binding_reader_uses_fixed_file_and_rebinds_parent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证运行绑定读取固定文件，并重新绑定当前父任务身份。"""
    task_input = _task_input()
    paths: list[Path] = []

    def read_file(path: Path) -> bytes:
        paths.append(path)
        return _runtime_binding(task_input).canonical_bytes

    monkeypatch.setattr(runtime_module, "read_worker_runtime_binding_file_v1", read_file)

    assert runtime_module.read_document_processing_runtime_binding_v1(task_input) == _runtime_binding(task_input)
    assert paths == [Path("/run/lyraflock-kb/document-processing-runtime-binding.json")]


def test_production_parent_uses_one_broker_and_one_endpoint_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证生产父流程只使用一个 broker 与一次端点快照。"""
    task_input = _task_input()
    endpoint_reads = _patch_runtime_inputs(monkeypatch, task_input)

    processor = composition.build_production_import_parent_runner_v1(task_input)

    assert isinstance(processor, composition._BrokerClosingImportPackageProcessorV1)
    assert endpoint_reads == [task_input]
    assert len(_FakeBroker.instances) == 1
    broker = _FakeBroker.instances[0]
    runner = processor._runner
    assert isinstance(runner, KnowledgeImportPackageParentRunner)
    factory = runner._processor_factory
    assert isinstance(factory, UniqueImportClaimProcessorFactoryV1)
    resources = factory._resources
    assert isinstance(resources, PosixImportClaimResourceFactoryV1)
    # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
    assert cast(object, resources._docling_tasks) is broker
    # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
    assert cast(object, resources._malware_tasks) is broker
    # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
    canonical_scanners = cast(BrokerCanonicalMalwareScannerFactoryV1, resources._canonical_scanners)
    # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
    assert cast(object, canonical_scanners._malware_tasks) is broker
    assert resources._classifier_identity_digest == _DIGEST_B
    assert resources._pdf_structure_runtime_identity_digest == _DIGEST_D
    assert resources._parser_identity_digest == _DIGEST_D
    assert resources._parser_policy_digest == _DIGEST_E
    # 读取真实候选生成的容器规格，避免只断言工厂自身的路径而遗漏部署挂载。
    candidate = (Path(__file__).resolve().parents[4] / "docs/knowledge_base/contract/candidate-lock.json").read_bytes()
    monkeypatch.setattr(proofs_module, "read_trusted_root_regular_v1", lambda *_args, **_kwargs: candidate)
    baseline = KnowledgeContractBaselineV1(
        document_version=selected_knowledge_base_contract_version_v1(),
        candidate_lock_digest="sha256:" + sha256(candidate).hexdigest(),
        version_manifest_digest=_DIGEST_B,
    )
    profile = proofs_module.CandidateLockedOneShotProducerRegistryV1().resolve(
        OneShotDirectTaskTypeV1.IMPORT_BUILD_WORKER, baseline=baseline,
    )
    locked = json.loads(profile.locked_profile_canonical_bytes)
    mounted = [
        mount for mount in locked["runtime_resource_profile"]["tmpfs_mounts"]
        if Path(mount["path"]) == resources._work_root
    ]
    assert len(mounted) == 1, "领取工作根必须由父容器的私有 tmpfs 实际提供"
    assert mounted[0]["uid"] == locked["runtime"]["uid"]
    assert mounted[0]["gid"] == locked["runtime"]["gid"]
    assert mounted[0]["mode"] == "0700"
    assert set(mounted[0]["mount_options"]) == {"nodev", "noexec", "nosuid"}
    assert resources._stores._root == Path("/srv/lyraflock-kb/cas")


def test_broker_identity_mismatch_closes_before_parent_dependencies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 broker 身份不符时先关闭连接且不构造父流程依赖。"""
    task_input = _task_input()
    _patch_runtime_inputs(monkeypatch, task_input)
    _FakeBroker.next_identity = ImportOperationIdentityV1(
        operation_ref="018f0a12-3459-7abc-8123-456789abcdef",
        parent_started_boottime_ns=_STARTED_NS,
        parent_deadline_boottime_ns=_DEADLINE_NS,
    )

    with pytest.raises(KnowledgeContractError, match="代理身份"):
        composition.build_production_import_parent_runner_v1(task_input)

    assert len(_FakeBroker.instances) == 1
    assert _FakeBroker.instances[0].close_count == 1


class _FailingRunner:
    async def run_import_package(
        self,
        operation: ImportPackageProcessingRequestV1,
        *,
        space_ref: str,
        manifest_digest: str,
    ) -> None:
        del operation, space_ref, manifest_digest
        raise RuntimeError("processing failed")


def test_parent_wrapper_closes_broker_when_processing_fails() -> None:
    """验证父流程处理失败时包装器仍关闭 broker。"""
    broker = _FakeBroker(time_observations=object())
    processor = composition._BrokerClosingImportPackageProcessorV1(
        # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
        runner=cast(KnowledgeImportPackageParentRunner, _FailingRunner()),
        broker=broker,
    )

    with pytest.raises(RuntimeError, match="processing failed"):
        asyncio.run(
            processor.run_import_package(
                ImportPackageProcessingRequestV1(operation_ref=_OPERATION_REF),
                space_ref=_SPACE_REF,
                manifest_digest=_DIGEST_C,
            )
        )

    assert broker.close_count == 1
