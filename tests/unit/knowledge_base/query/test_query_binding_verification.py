"""验证查询安装核验复用、截止传播、输入身份变化拒绝与记录编解码互操作；测试记录不发布到任何运行目录。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import pytest

from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from knowledge_base.adapters.filesystem.query_verification import verify_backend_binding_record_v1
from knowledge_base.adapters.filesystem.version_baseline import KnowledgeContractBaselineResolverV1
from knowledge_base.adapters.governance.binding_probe import _build_validation_record_v1, _resolve_procedure_v1
from knowledge_base.domain.foundation.version import (
    KnowledgeContractBaselineV1,
    selected_knowledge_base_contract_version_v1,
)
from knowledge_base.domain.governance.binding_identity import binding_runner_identity_v1


@pytest.mark.parametrize("deployment,network_matches", [("isolated", True), ("isolated", False), ("production", False)])
def test_reader_network_is_bound_to_verified_probe_installation(
    monkeypatch: pytest.MonkeyPatch, deployment: str, network_matches: bool,
) -> None:
    """真实合同解析允许实例网段，随后拒绝读者文件与 probe 安装身份跨实例混用。"""
    from knowledge_base.adapters.execution.deployment_paths import PRODUCTION_DEPLOYMENT_PATHS_V1
    from knowledge_base.adapters.filesystem import backend_binding_files as module
    from tests.unit.deployment._instance_test_support import WORKBENCH_RESOURCES

    production = PRODUCTION_DEPLOYMENT_PATHS_V1.service_endpoints.network_plan
    isolated = WORKBENCH_RESOURCES.network_plan
    assert production != isolated
    selected = (isolated if network_matches else production) if deployment == "isolated" else isolated
    uid = 10041 if deployment == "isolated" else 10001
    reader = canonical_json_bytes_v1({"schema_version": 2, "network_plan": selected.to_json_object(),
                                      "application_uid": uid})
    candidate, probe = b"{}", b"installed probe"
    probe_digest = "sha256:" + hashlib.sha256(probe).hexdigest()
    # 安装身份描述 Linux 宿主，不能随执行测试的平台转换为 Windows 分隔符。
    root, run_ref = PurePosixPath("/data/query-fixture"), "01900000-0000-7000-8000-000000000001"
    run_root = root / "runs" / run_ref
    identity = {
        "environment_code": "isolated_test", "approved_test_root": str(root), "run_root": str(run_root),
        "approved_root_device": 1, "approved_root_inode": 2, "run_root_device": 3, "run_root_inode": 4,
        "host_prefix_mappings": {
            str(k): v.as_posix() for k, v in WORKBENCH_RESOURCES.host_prefix_mappings(run_root).items()
        },
        "instance_resources": WORKBENCH_RESOURCES.to_json_object(),
    }
    record = canonical_json_bytes_v1({"schema_version": 1, "deployment_identity": identity,
        "embedding_instance_digest": None,
        "provider_entrypoint_sha256": probe_digest, "binding_records_directory": {"device": 1, "inode": 2}})

    def read(path: Path, **_options: object) -> tuple[bytes, SimpleNamespace]:
        """以固定挂载字节模拟已验证文件，保留真实安装网络与部署身份解析。"""
        files = {module._CANDIDATE: candidate, module._PROBE: probe, module._APPLICATION_READER: reader,
                 module._RECORDS / module.QUERY_DEPLOYMENT_RECORD_FILENAME_V1: record}
        return files[path], SimpleNamespace(st_dev=1, st_ino=2)

    monkeypatch.setattr(module, "read_backend_binding_file_v1", read)
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(module, "probe_binding_artifact_identity_v1", lambda _payload:
        module.BindingProbeArtifactIdentityV1("a" * 40,
            str(root) if deployment == "isolated" else None,
            run_ref if deployment == "isolated" else None,
            WORKBENCH_RESOURCES if deployment == "isolated" else None))
    candidate_digest = "sha256:" + hashlib.sha256(candidate).hexdigest()
    baseline = KnowledgeContractBaselineV1(
        selected_knowledge_base_contract_version_v1(), candidate_digest, "sha256:" + "c" * 64,
    )
    resolver = KnowledgeContractBaselineResolverV1()
    monkeypatch.setattr(resolver, "resolve", lambda: baseline)
    # 早期 ACL 只核 UID 与合法网络；绑定 probe 后必须核实网络属于同一个安装。
    assert module._read_application_reader_v1(PRODUCTION_DEPLOYMENT_PATHS_V1)[0] == uid
    if network_matches:
        installation = module.read_backend_binding_installation_v1(resolver)
        assert installation.deployment == identity
        assert installation.baseline == baseline
        # 已核准的实例文件消失、或未核准的部署被追加实例，均须拒绝。
        registered = b'{"model":"other"}'
        monkeypatch.setattr(module, "pinned_instance_v1", lambda: registered)
        with pytest.raises(ValueError, match="query deployment installation replaced"):
            module.read_backend_binding_installation_v1(resolver)
        digest = "sha256:" + hashlib.sha256(registered).hexdigest()
        record = record.replace(b'"embedding_instance_digest":null', f'"embedding_instance_digest":"{digest}"'.encode())
        assert module.read_backend_binding_installation_v1(resolver).deployment == identity
        monkeypatch.setattr(module, "pinned_instance_v1", lambda: None)
        with pytest.raises(ValueError, match="query deployment installation replaced"):
            module.read_backend_binding_installation_v1(resolver)
    else:
        with pytest.raises(ValueError, match="application reader installation invalid"):
            module.read_backend_binding_installation_v1(resolver)


@pytest.mark.parametrize("change_record_before_public", [False, True])
def test_query_checks_unchanged_installation_once_and_detects_input_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change_record_before_public: bool,
) -> None:
    """同一安装共用核验；截止原样传播，开发政策不参与查询，真实安装变化使旧结论失效。"""
    from agent_contracts.knowledge.context import KnowledgeAudienceKind, KnowledgeScopeV1
    from knowledge_base.adapters.filesystem import query_verification as module
    from knowledge_base.adapters.filesystem.backend_binding_files import backend_binding_metadata_v1
    from knowledge_base.domain.execution.storage_capacity import StorageCapacityProfileV1
    from knowledge_base.domain.query.models import KnowledgeQueryFailure

    monkeypatch.setattr(module, "read_installed_capacity_profile_v1", lambda: StorageCapacityProfileV1.PRODUCTION)

    policy, installed = tmp_path / "policy", tmp_path / "installed"
    policy.write_bytes(b"policy")
    installed.write_bytes(b"installation")
    records = tmp_path / "records"
    records.mkdir()
    for binding in module._PROFILES:
        (records / (binding + ".json")).write_bytes(b"initial")
    monkeypatch.setattr(module, "_RECORDS", records)
    monkeypatch.setattr(time, "clock_gettime_ns", lambda _: 1, raising=False)
    monkeypatch.setattr(time, "CLOCK_BOOTTIME", 7, raising=False)
    verification = module.RootRecordedQueryVerificationV1()
    verification._installation_paths = (installed,)
    verification._runtime_metadata = backend_binding_metadata_v1((installed,))
    checks: list[int] = []

    def validate(deadline: int) -> None:
        checks.append(deadline)

    monkeypatch.setattr(verification, "_verify_original", validate)

    async def scenario() -> None:
        verification.verify_installation(deadline_boottime_ns=100)
        private = KnowledgeScopeV1(
            KnowledgeAudienceKind.ORGANIZATION_PRIVATE, "one", use_context="general_assistance"
        )
        other = KnowledgeScopeV1(KnowledgeAudienceKind.ORGANIZATION_PRIVATE, "two", use_context="general_assistance")
        public = KnowledgeScopeV1(KnowledgeAudienceKind.PLATFORM_PUBLIC, None, use_context="general_assistance")
        with pytest.raises(TimeoutError):
            await verification.verify(private, deadline_boottime_ns=1)
        await asyncio.gather(*(verification.verify(scope, deadline_boottime_ns=100)
                               for scope in (private, other, private, other)))
        assert checks == [100]
        (records / "unrelated.json").write_bytes(b"other")
        await verification.verify(other, deadline_boottime_ns=100)
        policy.write_bytes(b"changed policy")
        await verification.verify(private, deadline_boottime_ns=100)
        if change_record_before_public:
            (records / (next(iter(module._PROFILES)) + ".json")).write_bytes(b"changed record")
            with pytest.raises(KnowledgeQueryFailure, match="integrity_failed"):
                await verification.verify(public, deadline_boottime_ns=100)
        else:
            await verification.verify(public, deadline_boottime_ns=100)
        assert checks == [100]
        installed.write_bytes(b"changed installation")
        with pytest.raises(ValueError, match="installation changed"):
            verification.verify_installation(deadline_boottime_ns=100)
        with pytest.raises(KnowledgeQueryFailure, match="integrity_failed"):
            await verification.verify(private, deadline_boottime_ns=100)
        assert checks == [100]

    asyncio.run(scenario())


def test_query_record_recomputes_existing_producer_identity() -> None:
    """消费真实 producer 的规范记录，并拒绝重新签自摘要的基础镜像或入口换绑。"""
    source = "a" * 40
    probe_digest = "sha256:" + "b" * 64
    candidate_path = Path(__file__).parents[4] / "docs/knowledge_base/contract/candidate-lock.json"
    candidate_bytes = candidate_path.read_bytes()
    document = json.loads(candidate_bytes)
    baseline = KnowledgeContractBaselineV1(
        document["document_version"],
        "sha256:" + hashlib.sha256(candidate_bytes).hexdigest(),
        "sha256:" + "c" * 64,
    )
    binding_id = "knowledge-project-service-image-digest"
    selected = _resolve_procedure_v1(document, f"bind:{binding_id}:v1")
    evidence: dict[str, object] = dict.fromkeys(selected.required_evidence_fields, "sha256:" + "d" * 64)
    evidence["source_commit"] = source
    build_inputs = selected.binding["build_inputs"]
    assert isinstance(build_inputs, dict)
    base_image = build_inputs["base_image"]
    assert isinstance(base_image, dict)
    evidence["base_image_linux_amd64_manifest_digest"] = base_image["linux_amd64_manifest_digest"]
    runner = binding_runner_identity_v1(source_commit=source, provider_entrypoint_sha256=probe_digest)

    def produce(values: dict[str, object]) -> bytes:
        """形成内存记录以比对既有规范算法，不证明实际制品已构建或验收。"""
        return canonical_json_bytes_v1(
            _build_validation_record_v1(
                selected=selected,
                baseline=baseline,
                evidence=values,
                runner_artifact_digest=runner,
                provider_entrypoint_sha256=probe_digest,
                checked_at=datetime(2026, 1, 1, tzinfo=UTC),
            )
        )

    payload = produce(evidence)
    assert verify_backend_binding_record_v1(
        document, baseline, binding_id, payload, source=source,
        probe_digest=probe_digest, deployment=None,
    ) == evidence
    for changed in (
        {**evidence, "base_image_linux_amd64_manifest_digest": "sha256:" + "e" * 64},
        {**evidence, "source_commit": "f" * 40},
    ):
        with pytest.raises(ValueError):
            verify_backend_binding_record_v1(
                document, baseline, binding_id, produce(changed), source=source,
                probe_digest=probe_digest, deployment=None,
            )
    with pytest.raises(ValueError, match="runner mismatch"):
        verify_backend_binding_record_v1(
            document, baseline, binding_id, payload, source=source,
            probe_digest="sha256:" + "1" * 64, deployment=None,
        )
