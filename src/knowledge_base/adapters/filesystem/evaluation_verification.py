"""开发评测核对安装制品、目标绑定、固定策略和校准记录。"""

from __future__ import annotations

import asyncio
import hashlib
import threading
import time
from collections.abc import Mapping
from pathlib import Path

from agent_contracts.deployment.runtime_layout import (
    KNOWLEDGE_BINDING_PROBE_PATH,
    KNOWLEDGE_BINDING_RECORD_ROOT_PATH,
    KNOWLEDGE_CANDIDATE_LOCK_PATH,
    KNOWLEDGE_EVALUATION_POLICY_PATH,
)
from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.knowledge.context import KnowledgeScopeV1
from host_filesystem.trusted_posix_path import read_trusted_root_regular_v1
from knowledge_base.adapters.execution.deployment_paths import DeploymentPathsV1
from knowledge_base.adapters.filesystem.backend_binding_files import (
    BackendBindingInstallationV1,
    _mapping,
    backend_binding_metadata_v1,
    probe_binding_artifact_identity_v1,
    read_backend_binding_file_v1,
    read_backend_binding_installation_v1,
)
from knowledge_base.adapters.filesystem.query_verification import QueryRuntimeInputsV1, verify_backend_binding_record_v1
from knowledge_base.adapters.filesystem.version_baseline import KnowledgeContractBaselineResolverV1
from knowledge_base.domain.evaluation.evaluation_policy import (
    read_evaluation_policy_object_v1,
    require_evaluation_sufficiency_v1,
)
from knowledge_base.domain.evaluation.evaluation_target import EvaluationTargetBindingV1
from knowledge_base.domain.query.models import QuerySufficiencyThresholdsV1
from knowledge_base.evaluation.calibration_execution import calibration_development_thresholds_v1
from knowledge_base.evaluation.policy import require_frozen_evaluation_policy_v1
from knowledge_base.ports.evaluation import EvaluationExecutionIdentityPortV1

_BINDING_RECORD_ROOT = Path(KNOWLEDGE_BINDING_RECORD_ROOT_PATH)
_CANDIDATE = Path(KNOWLEDGE_CANDIDATE_LOCK_PATH)
_EVALUATION_POLICY_PATH = Path(KNOWLEDGE_EVALUATION_POLICY_PATH)
_PROBE = Path(KNOWLEDGE_BINDING_PROBE_PATH)


def require_host_evaluation_calibration_v1(paths: DeploymentPathsV1, *, artifact_digest: str) -> None:
    """领取任务前只读核对已发布校准；缺失或身份变化时保留原待执行任务。

    宿主持有安装目录能力；评测复用制品记录核验，再核对开发策略和校准记录。
    此处不重跑校准，也不修改任务或安装文件。
    """
    if not host_evaluation_calibration_is_current_v1(paths, artifact_digest=artifact_digest):
        raise ValueError("evaluation calibration evaluator changed")


def host_evaluation_calibration_is_current_v1(paths: DeploymentPathsV1, *, artifact_digest: str) -> bool:
    """校准制品不匹配时返回 False；安装身份、文件权限及同制品校准不合法时抛出异常。"""
    resolver = KnowledgeContractBaselineResolverV1(deployment_paths=paths)
    baseline = resolver.resolve()

    def read(logical: Path, mode: int, maximum: int) -> bytes:
        """实例文件使用原批准根；未映射的系统制品继续核完整 root 祖先链。"""
        resolved = paths.host_path(logical)
        return read_trusted_root_regular_v1(resolved, mode=mode, maximum_bytes=maximum,
            approved_root=paths.approved_root if paths.run_root and resolved.is_relative_to(paths.run_root) else None)

    raw = read(_CANDIDATE, 0o444, 1_048_576)
    if "sha256:" + hashlib.sha256(raw).hexdigest() != baseline.candidate_lock_digest:
        raise ValueError("evaluation candidate changed")
    document = _mapping(loads_strict_json(raw.decode("utf-8", errors="strict")))
    probe_path = _PROBE
    probe = read(probe_path, 0o750, 16_777_216)
    probe_identity = probe_binding_artifact_identity_v1(probe)
    source = probe_identity.source_commit
    if (
        probe_identity.approved_test_root != (paths.approved_root.path.as_posix() if paths.approved_root else None)
        or probe_identity.run_ref != paths.run_ref
        or probe_identity.instance_resources != paths.instance_resources
    ):
        raise ValueError("evaluation probe installation mismatch")
    installed_policy = read(_EVALUATION_POLICY_PATH, 0o440, 65_536)
    policy = require_frozen_evaluation_policy_v1(installed_policy)
    current = policy["evaluator_artifact_digest"] == artifact_digest
    evidence: dict[str, Mapping[str, object]] = {}
    for binding in ("knowledge-project-service-image-digest", "first-release-sufficiency-thresholds"):
        payload = read(_BINDING_RECORD_ROOT / f"{binding}.json", 0o440, 65_536)
        evidence[binding] = verify_backend_binding_record_v1(document, baseline, binding, payload,
            source=source,
            probe_digest="sha256:" + hashlib.sha256(probe).hexdigest(),
            deployment=paths.input_identity(), prior=evidence,
            evaluation_policy_digest=str(policy["evaluation_policy_digest"]))
        if binding == "knowledge-project-service-image-digest":
            if evidence[binding]["final_linux_amd64_manifest_digest"] != artifact_digest:
                raise ValueError("evaluation calibration image mismatch")
            if not current:
                break
    if current:
        require_evaluation_sufficiency_v1(policy,
            candidate_sufficiency=_mapping(_mapping(document["fixed_policies"])["sufficiency"]),
            threshold_values=_mapping(evidence["first-release-sufficiency-thresholds"]["threshold_values"]))
    if (resolver.resolve() != baseline or read(probe_path, 0o750, 16_777_216) != probe
            or read(_EVALUATION_POLICY_PATH, 0o440, 65_536) != installed_policy):
        raise ValueError("evaluation calibration installation changed")
    paths.require_unchanged()
    return current


class RootRecordedEvaluationVerificationV1:
    """固定目标、原执行能力与安装来源；完整校准只验一次，后续检查实际输入是否改变。"""

    def __init__(
        self, target: EvaluationTargetBindingV1, policy_canonical_bytes: bytes,
        execution_identity: EvaluationExecutionIdentityPortV1,
    ) -> None:
        """锁定本次完整原输入；构造本身不产生通过记录。

        参数:
            target（EvaluationTargetBindingV1）表示完整九字段目标。
            policy_canonical_bytes（bytes）表示评测器登记的完整固定政策规范字节。
            execution_identity（EvaluationExecutionIdentityPortV1）表示由宿主原容器检查授予的当前运行能力。
        """
        self._target = target
        self._policy = read_evaluation_policy_object_v1(policy_canonical_bytes)
        self._policy_bytes = policy_canonical_bytes
        self._execution_identity = execution_identity
        self._baseline = KnowledgeContractBaselineResolverV1()
        self._installation: tuple[object, ...] | None = None
        self._invalidated = False
        self._verification_lock = threading.Lock()
        self._verified_thresholds: QuerySufficiencyThresholdsV1 | None = None
        self._verified_metadata: tuple[tuple[object, ...], ...] | None = None

    def require_valid(self) -> None:
        """身份或安装原输入失败后整个离线会话失效，恢复旧字节也不能续用原会话。"""
        if self._invalidated:
            raise ValueError("evaluation installation session invalidated")

    async def require_execution_identity(self) -> None:
        """实际 image 来自宿主能力且必须逐字匹配目标；目标值不能作为观测参数传入。"""
        self.require_valid()
        try:
            actual = await self._execution_identity.require_current_manifest_digest()
        except (ValueError, OSError):
            self._invalidated = True
            raise
        if actual != self._target.implementation_artifact_digest:
            self._invalidated = True
            raise ValueError("evaluation actual image does not match target")

    def load_runtime(self) -> QueryRuntimeInputsV1:
        """从同一已核安装输入选择实际端点与分词器，不读取系统默认模型目录。

        返回:
            QueryRuntimeInputsV1: 固定部署端点和同候选本地分词器身份。
        """
        self.require_valid()
        return self._bind_runtime(read_backend_binding_installation_v1(self._baseline))

    def _bind_runtime(self, installation: BackendBindingInstallationV1) -> QueryRuntimeInputsV1:
        """核对评测目标与会话安装身份，再从该次读取选择端点和分词器。"""
        if installation.baseline.candidate_lock_digest != self._target.implementation_lock_digest:
            self._invalidated = True
            raise ValueError("evaluation candidate lock mismatch")
        identity = installation.runtime_identity
        if self._installation is not None and self._installation != identity:
            self._invalidated = True
            raise ValueError("evaluation installation changed")
        inputs = QueryRuntimeInputsV1.from_installation(installation)
        self._installation = identity
        return inputs

    async def verify(self, scope: KnowledgeScopeV1, *, deadline_boottime_ns: int) -> QuerySufficiencyThresholdsV1:
        """首次核对入口要求的完整安装与记录；每次仍核实际执行身份及相关文件，绝不重签变化后的原运行。

        参数:
            scope（KnowledgeScopeV1）表示原请求的知识范围，实际空间映射由候选目录核验。
            deadline_boottime_ns（int）表示原调用的单调截止，所有文件读取均在此预算内。

        返回:
            QuerySufficiencyThresholdsV1: 入口对应的已核固定充分性阈值。
        """
        if type(scope) is not KnowledgeScopeV1:
            raise TypeError("evaluation scope must be the neutral scope")
        await self.require_execution_identity()
        try:
            result = await asyncio.to_thread(self._verify, deadline_boottime_ns)
        except (ValueError, OSError):
            self._invalidated = True
            raise
        await self.require_execution_identity()
        if time.clock_gettime_ns(time.CLOCK_BOOTTIME) >= deadline_boottime_ns:
            raise TimeoutError
        return result

    def _verify(self, deadline: int) -> QuerySufficiencyThresholdsV1:
        """并发轴共享一次完整核验；这里只缓存不变安装的阈值，不缓存来源或账户授权。"""
        with self._verification_lock:
            self.require_valid()
            if time.clock_gettime_ns(time.CLOCK_BOOTTIME) >= deadline:
                raise TimeoutError
            before = self._verification_metadata()
            if self._verified_thresholds is not None:
                if before != self._verified_metadata:
                    raise ValueError("evaluation verification inputs changed")
                return self._verified_thresholds
            result = self._verify_original(deadline)
            if before != self._verification_metadata():
                raise ValueError("evaluation verification inputs changed during validation")
            self._verified_thresholds, self._verified_metadata = result, before
            return result

    def _verification_metadata(self) -> tuple[tuple[object, ...], ...]:
        """执行能力已核基线、制品和挂载；补核本入口的策略与所需记录及其祖先身份。

        文件 ctime 覆盖 ACL 和同长度修改。祖先只比较位置、类型和权限，不让无关兄弟文件更新使运行失效。
        不枚举目录、不读取正文，也不把修改后的新文件重新核验后继续当前运行。
        """
        paths = (_EVALUATION_POLICY_PATH,
                 *(_BINDING_RECORD_ROOT / f"{binding}.json" for binding in self._record_ids()))
        return backend_binding_metadata_v1(paths)

    def _verify_original(self, deadline: int) -> QuerySufficiencyThresholdsV1:
        """按固定策略核验本次安装的记录，并在返回阈值前复核策略和安装身份。"""
        installation = read_backend_binding_installation_v1(self._baseline)
        self._bind_runtime(installation)
        installed_policy, _ = read_backend_binding_file_v1(
            _EVALUATION_POLICY_PATH, mode=0o440, maximum=65_536, acl_access=4,
        )
        if installed_policy != self._policy_bytes:
            raise ValueError("evaluation policy differs from original installed policy")
        evidence: dict[str, Mapping[str, object]] = {}
        for binding_id in self._record_ids():
            if time.clock_gettime_ns(time.CLOCK_BOOTTIME) >= deadline:
                raise TimeoutError
            payload, parent = read_backend_binding_file_v1(
                _BINDING_RECORD_ROOT / f"{binding_id}.json", mode=0o440, maximum=65_536, acl_access=4,
            )
            if installation.records_identity is not None and installation.records_identity != {
                "device": parent.st_dev, "inode": parent.st_ino,
            }:
                raise ValueError("evaluation original records mount mismatch")
            evidence[binding_id] = verify_backend_binding_record_v1(
                installation.document, installation.baseline, binding_id, payload,
                source=installation.source_commit, probe_digest=installation.probe_digest,
                deployment=installation.deployment, prior=evidence,
                evaluation_policy_digest=str(self._policy["evaluation_policy_digest"]),
            )
        if evidence["knowledge-project-service-image-digest"]["final_linux_amd64_manifest_digest"] != (
            self._target.implementation_artifact_digest
        ):
            raise ValueError("evaluation image record mismatch")
        thresholds = self._threshold_values(evidence)
        # 固定政策投影由已安装的 EvaluationPolicyV1 登记；不允许调用者另填一套阈值。
        self._require_policy(installation.document, thresholds)
        final_policy, _ = read_backend_binding_file_v1(
            _EVALUATION_POLICY_PATH, mode=0o440, maximum=65_536, acl_access=4,
        )
        if final_policy != installed_policy:
            raise ValueError("evaluation installed policy changed")
        self.require_valid()
        final = read_backend_binding_installation_v1(self._baseline)
        if final.probe != installation.probe or final.baseline != installation.baseline:
            raise ValueError("evaluation verification inputs changed")
        self._bind_runtime(final)
        return QuerySufficiencyThresholdsV1.from_verified_evidence(thresholds)

    def _require_policy(self, document: Mapping[str, object], thresholds: Mapping[str, object]) -> None:
        """核对固定政策的充分性规则与同次候选、本次阈值一致。"""
        require_evaluation_sufficiency_v1(
            self._policy, candidate_sufficiency=_mapping(_mapping(document["fixed_policies"])["sufficiency"]),
            threshold_values=thresholds,
        )

    def _record_ids(self) -> tuple[str, ...]:
        """开发评测同时核对实际制品记录和已完成的校准记录。"""
        return ("knowledge-project-service-image-digest", "first-release-sufficiency-thresholds")

    def _threshold_values(self, evidence: Mapping[str, Mapping[str, object]]) -> Mapping[str, object]:
        """开发评测只从已验证的校准记录读取阈值。"""
        return _mapping(evidence["first-release-sufficiency-thresholds"]["threshold_values"])


class RootRecordedCalibrationVerificationV1(RootRecordedEvaluationVerificationV1):
    """核对开发采集的实际制品、安装和固定宽域政策，不签发校准通过记录。"""

    def _record_ids(self) -> tuple[str, ...]:
        """首次阈值记录尚不存在；只消费同一已验证的实际项目制品记录。"""
        return ("knowledge-project-service-image-digest",)

    def _threshold_values(self, evidence: Mapping[str, Mapping[str, object]]) -> Mapping[str, object]:
        """待校准政策必须声明固定域宽界，调用者不能根据当前样本随意放宽或收紧。"""
        if set(evidence) != {"knowledge-project-service-image-digest"}:
            raise ValueError("calibration original image evidence missing")
        values = _mapping(_mapping(self._policy["sufficiency"])["threshold_values"])
        if values != calibration_development_thresholds_v1():
            raise ValueError("development calibration requires fixed domain bounds")
        return values


class RootRecordedCalibrationReplayVerificationV1(RootRecordedCalibrationVerificationV1):
    """核对重放所用的实际制品和最终政策阈值，不代替重放执行或校准结果判定。"""

    def _threshold_values(self, evidence: Mapping[str, Mapping[str, object]]) -> Mapping[str, object]:
        """最终策略的相关性阈值只作本次重放输入；完整域核验不表示校准已通过。"""
        if set(evidence) != {"knowledge-project-service-image-digest"}:
            raise ValueError("calibration original image evidence missing")
        values = _mapping(_mapping(self._policy["sufficiency"])["threshold_values"])
        QuerySufficiencyThresholdsV1.from_verified_evidence(values)
        return values
