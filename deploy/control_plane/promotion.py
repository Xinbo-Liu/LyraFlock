"""部署请求恢复、安装就绪检查、首次启用与失败清理。"""

from __future__ import annotations

import contextlib
import ipaddress
import json
import os
import re
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final, NoReturn

from agent_contracts.deployment.configuration import (
    DEPLOYMENT_SECRET_BINDINGS,
    DEPLOYMENT_TLS_BINDINGS,
    deployment_input_specs_by_role,
)
from agent_contracts.deployment.container import (
    DEPLOYMENT_GATEWAY_COMMAND_SPEC,
    DEPLOYMENT_SERVICE_ROLES,
    deployment_image_specs_by_role,
)
from agent_contracts.deployment.layout import (
    DeploymentLayout,
    DeploymentPromotionPreflightLayout,
    DeploymentReleaseLayout,
)
from agent_contracts.deployment.release import (
    DEPLOYMENT_PROJECT_NAME_POLICY,
    DEPLOYMENT_TRANSACTION_EXTERNAL_COMMAND_TIMEOUT_SECONDS,
)
from agent_contracts.deployment.runtime_layout import (
    STORAGE_GENERATION_CONTROL_PATH,
)
from agent_contracts.deployment.storage.generation import (
    StorageGenerationCommand,
)
from agent_contracts.foundation.enumeration import parse_str_enum
from agent_contracts.runtime_topology import (
    RuntimeServiceRole,
)
from deploy.bounded_subprocess import RegisteredPythonExecutable
from deploy.control_plane.attempts import (
    ensure_promotion_attempt,
    utc_now,
    valid_readiness_timestamp,
)
from deploy.control_plane.build import (
    _initialize_production_storage_control,
    _project_builder_runtime_evidence,
    _verify_registered_images,
)
from deploy.control_plane.candidate import (
    CANDIDATE_PHASES,
    _candidate_evidence_document,
    _candidate_self_check_projection,
    _registered_candidate_context,
    _require_candidate_phase_journal_closure,
    _require_candidate_preserved_production,
    _verify_persisted_candidate_evidence,
)
from deploy.control_plane.contracts import (
    _SAFE_REF_PATTERN,
    RUN_SCHEMA,
    CandidatePhaseLifetime,
    CommandExecutionPolicy,
    CommandRunner,
    DeploymentControlError,
    DeploymentPhaseSpec,
    DeploymentPlanContext,
    DeploymentResumeVerificationDomain,
    DeploymentRunStatus,
    Diagnostic,
    OperationalWarningCode,
    OperationalWarningSource,
    _InstallStorageRecoveryPhase,
    _PromotionTargetPreparation,
    decode_journal_operational_warnings,
    plan_package_input,
    validate_persisted_operational_warning_fields,
)
from deploy.control_plane.contracts import (
    PROMOTION_CONFIRMATION_PREFIX as PROMOTION_CONFIRMATION_PREFIX,
)
from deploy.control_plane.contracts import (
    PROMOTION_READINESS_SCHEMA as PROMOTION_READINESS_SCHEMA,
)
from deploy.control_plane.diagnostics import (
    control_error,
    diagnostic_locations,
)
from deploy.control_plane.knowledge_application import (
    KnowledgeApplicationPublicationV2,
    hold_knowledge_application_publication_v2,
)
from deploy.control_plane.local_io import (
    SHA256_HEX_PATTERN,
    SubprocessCommandRunner,
    atomic_write,
    confirmation_word,
    deployment_lock,
    ensure_control_layout,
    ensure_private_directory_chain,
    file_state_digest,
    isolated_host_python_environment,
    load_json_file,
    output_identifiers,
    path_entry_exists,
    read_entire_stable_file,
    render_env,
    require_confirmation_prefix,
    require_confirmation_text,
    safe_remove_tree,
    sha256_bytes,
    single_inspect_document,
    verify_confirmation,
)
from deploy.control_plane.phase_execution import (
    append_failure_evidence,
    linear_phase_registry,
)
from deploy.control_plane.phase_journal import PromotionJournal, phase_progress
from deploy.control_plane.planning import (
    COMPOSE_PROJECT_LABEL,
    COMPOSE_SERVICE_LABEL,
    DOCKER_IMAGE_ID_PATTERN,
    assert_public_endpoint_bindable,
    build_plan,
    deployment_input_snapshot,
    directory_tree_digest,
    edge_unit_names,
    host_file_contract_preflight,
    load_profile,
    load_release_runtime_policy,
    load_release_topology,
    load_topology,
    profile_contract,
    release_input_path,
    require_install_baseline_absent,
    require_plan_edge_public_identity,
    require_profile_protected_instances,
    resolve_environment,
)
from deploy.control_plane.runtime_evidence import (
    assert_backend_runtime,
    assert_install_network_state,
    capture_install_network_evidence,
    compose_for_release,
    compose_release_args,
    gateway_runtime_evidence,
    inspect_service_container_runtime,
    probe_tls_edge,
    production_bindings_override,
    registered_instance_id,
    unit_states,
    valid_gateway_runtime_evidence,
    valid_install_network_evidence,
)
from deploy.control_plane.state_store import (
    INSTALL_STORAGE_BINDING_SCHEMA,
    DeploymentIndexSnapshot,
    active_release_path,
    active_storage_binding,
    install_plan_history_snapshot,
    install_storage_expected_binding,
    install_storage_intent_document,
    install_storage_recovery_state,
    load_registered_audit_run,
    load_registered_plan,
    load_registered_run,
    persist_run_document,
    plan_history_digest,
    plan_operations_contract,
    registered_pointer_path,
    registered_release_root,
    require_executable_plan,
    require_index_registration,
    require_registered_run_identity,
    validated_install_storage_binding,
    validated_install_storage_intent,
    verify_registered_release,
    verify_registered_release_environment,
)
from deploy.control_plane.storage import _run_storage_command
from deploy.edge_public_identity import (
    EdgePublicIdentityError,
    load_edge_public_identity,
)
from deploy.instance_entry import registered_management_python
from deploy.json_contract import canonical_json_bytes
from deploy.temporary_container import (
    TemporaryContainerOwner,
    pending_temporary_container_id,
    run_temporary_container,
)
from scripts.operations.edge_security import install as edge_install
from scripts.operations.edge_security.runtime import (
    EdgeRuntimePolicyDocument,
    ProductionEdgeExposure,
)

_CADDY_ADAPTED_CONFIG_VALIDATOR_MODULE: Final[str] = "scripts.governance.check_caddy_adapted_config"
_DIAGNOSTIC_CODE_PATTERN: Final[re.Pattern[str]] = re.compile(r"[A-Z][A-Z0-9_]{0,127}")
_CRITICAL_LOG_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"(?:Traceback \(most recent call last\)|unhandled (?:exception|error)|fatal error)",
    re.IGNORECASE,
)
_ORDINARY_ERROR_LOG_PATTERN: Final[re.Pattern[str]] = re.compile(r"\b(?:error|exception)\b", re.IGNORECASE)
_CRITICAL_LOG_LEVELS: Final[frozenset[str]] = frozenset({"alert", "critical", "emergency", "fatal"})


def _validate_phase_registry(
    phases: Sequence[DeploymentPhaseSpec[Any]],
    *,
    require_inverse: bool,
) -> None:
    """闭合一个显式阶段链的名称、前置关系和恢复职责。

    参数:
        phases（Sequence[DeploymentPhaseSpec[Any]]）表示同一执行器的完整有序阶段。
        require_inverse（bool）表示每个阶段是否都必须登记 inverse。
    """

    names = tuple(phase.name for phase in phases)
    if len(names) != len(set(names)) or not phases:
        raise RuntimeError("部署阶段名称必须非空且唯一")
    if phases[0].predecessor is not None or any(
        current.predecessor != previous.name
        for previous, current in zip(
            phases,
            phases[1:],
            strict=False,
        )
    ):
        raise RuntimeError("部署阶段必须形成唯一有序链")
    if any(phase.resume_verifier is None for phase in phases):
        raise RuntimeError("部署阶段必须登记恢复验证器")
    if require_inverse and any(phase.rollback is None for phase in phases):
        raise RuntimeError("正式发布阶段必须登记 inverse 与恢复验证器")
    if sum(phase.destroys_candidate_runtime for phase in phases) > 1:
        raise RuntimeError("部署阶段最多登记一个候选运行态销毁点")
    if sum(phase.binds_production_environment for phase in phases) > 1:
        raise RuntimeError("部署阶段最多登记一个正式环境绑定点")


def _validate_phase_registries() -> None:
    """闭合候选/发布阶段图及镜像角色，不维护第二份阶段表。"""

    _validate_phase_registry(CANDIDATE_PHASES, require_inverse=False)
    _validate_phase_registry(PROMOTION_PHASES, require_inverse=True)
    if any(phase.candidate_lifetime is None for phase in CANDIDATE_PHASES) or any(
        phase.candidate_lifetime is not None for phase in PROMOTION_PHASES
    ):
        raise RuntimeError("候选阶段生命周期必须完整登记且不得污染正式阶段图")
    first_non_invariant = next(
        (
            index
            for index, phase in enumerate(CANDIDATE_PHASES)
            if phase.candidate_lifetime is not CandidatePhaseLifetime.PLAN_INVARIANT
        ),
        len(CANDIDATE_PHASES),
    )
    if any(
        phase.candidate_lifetime is CandidatePhaseLifetime.PLAN_INVARIANT
        for phase in CANDIDATE_PHASES[first_non_invariant:]
    ):
        raise RuntimeError("可跨候选验收尝试复用的阶段完成证据必须形成唯一前缀")
    image_specs = deployment_image_specs_by_role()
    candidate_image_phase_indexes: dict[str, int] = {}
    for index, phase in enumerate(CANDIDATE_PHASES):
        role = phase.resource_role
        if role is None:
            continue
        if role in candidate_image_phase_indexes:
            raise RuntimeError("候选镜像职责不得重复登记阶段")
        candidate_image_phase_indexes[role] = index
    if set(candidate_image_phase_indexes) != set(image_specs):
        raise RuntimeError("候选镜像阶段未与 DeploymentImageSpec 闭合")
    if any(
        spec.build_family_root_role is not None
        and candidate_image_phase_indexes[spec.build_family_root_role] >= candidate_image_phase_indexes[spec.role]
        for spec in image_specs.values()
    ):
        raise RuntimeError("构建族根镜像阶段必须先于成员镜像阶段")
    if (
        any(phase.binds_production_environment for phase in CANDIDATE_PHASES)
        or sum(phase.binds_production_environment for phase in PROMOTION_PHASES) != 1
    ):
        raise RuntimeError("正式环境绑定阶段未与正式阶段图唯一闭合")
    production_binding_index = next(
        index for index, phase in enumerate(PROMOTION_PHASES) if phase.binds_production_environment
    )
    if any(
        phase.resume_verification_domain is not DeploymentResumeVerificationDomain.PRODUCTION_RUNTIME
        for phase in PROMOTION_PHASES[production_binding_index + 1 :]
    ):
        raise RuntimeError("正式运行态阶段必须由同一最新状态域统一验证")


def _require_terminal_promotion_journal(
    run: Mapping[str, Any],
    plan: Mapping[str, Any],
    status: DeploymentRunStatus,
) -> None:
    """闭合已发布终态的阶段前缀与证据集合。

    参数:
        run（Mapping[str, Any]）表示已经持久化终态的发布 journal。
        plan（Mapping[str, Any]）表示与 journal 绑定且内容身份有效的登记计划。
        status（DeploymentRunStatus）表示待核对的正式事务终态。

    异常:
        DeploymentControlError: 终态与唯一阶段图不闭合时抛出。
    """

    pending_container_id = pending_temporary_container_id(run)
    phases = PROMOTION_PHASES
    if status is DeploymentRunStatus.PROMOTED:
        expected = tuple(phase.name for phase in phases)
    else:
        raise ValueError("终态 journal 校验只接受已发布状态")
    progress = phase_progress(run, phases, promotion=True)
    new_backend = run.get("new_backend")
    new_gateway = run.get("new_gateway")
    terminal_runtime_valid = (
        isinstance(new_backend, dict)
        and _valid_backend_runtime_evidence(new_backend)
        and isinstance(new_gateway, dict)
        and valid_gateway_runtime_evidence(new_gateway)
        and new_gateway.get("present") is True
    )
    if plan.get("deployment_kind") != "install":
        raise ValueError("终态校验只接受首装计划")
    install_intent_binding = validated_install_storage_intent(plan, run)
    install_storage = (
        validated_install_storage_binding(
            run,
            expected_binding=install_intent_binding,
        )
        if install_intent_binding is not None
        else None
    )
    install_network = run.get("install_network")
    install_commit = run.get("install_commit_point")
    release = plan.get("release")
    release_id = release.get("release_id") if isinstance(release, Mapping) else None
    deployment_terminal_valid = (
        status is DeploymentRunStatus.PROMOTED
        and install_storage is not None
        and isinstance(install_network, Mapping)
        and valid_install_network_evidence(install_network)
        and isinstance(install_commit, Mapping)
        and install_commit.get("schema") == "lyraflockDeploymentInstallCommitPoint/v1"
        and install_commit.get("plan_sha256") == sha256_bytes(canonical_json_bytes(plan))
        and install_commit.get("release_id") == release_id
        and install_commit.get("traffic_may_have_started") is True
    )
    if (
        progress.completed != expected
        or not deployment_terminal_valid
        or not terminal_runtime_valid
        or progress.inflight is not None
        or progress.rollback is not None
        or pending_container_id is not None
    ):
        raise control_error(
            "PROMOTION_JOURNAL_DRIFT",
            "deployment run",
            "正式事务终态未闭合唯一阶段图、证据集合及临时容器清理",
            "保持当前服务状态并核对原子 run journal",
        )


def require_registered_terminal_run(
    run: Mapping[str, Any],
    plan: Mapping[str, Any],
    *,
    expected_status: DeploymentRunStatus,
) -> None:
    """统一验证登记 plan 与已发布终态 journal。

    参数:
        run（Mapping[str, Any]）表示从 plan ID 对应规范路径读取的 journal。
        plan（Mapping[str, Any]）表示已经通过内容身份校验的登记 plan。
        expected_status（DeploymentRunStatus）表示调用方要求的唯一正式事务终态。

    返回:
        None: Schema、plan 身份、状态、阶段证据和运行对象证据全部闭合时正常返回。

    异常:
        DeploymentControlError: run 与 plan 混配、状态非法、终态不符或阶段证据不闭合时抛出。
        ValueError: 调用方传入的预期状态不是已发布终态时抛出。
    """

    if expected_status not in {
        DeploymentRunStatus.PROMOTED,
    }:
        raise ValueError("登记终态校验只接受已发布状态")
    require_registered_run_identity(run, plan)
    if plan.get("mode") != "candidate" or plan.get("deployment_kind") != "install":
        raise control_error(
            "DEPLOYMENT_PLAN_TERMINAL_CONTRACT_INVALID",
            "deployment plan",
            "登记终态没有绑定当前 candidate 模式及首装类型",
            "停止操作并核对当前 Schema 的原始 plan/run journal",
        )
    try:
        actual_status = parse_str_enum(DeploymentRunStatus, run.get("status"))
    except (TypeError, ValueError) as exc:
        raise control_error(
            "DEPLOYMENT_RUN_STATUS_INVALID",
            "deployment run status",
            "登记 run 状态不属于中央状态闭集",
            "停止操作并核对该 plan 的原子 run journal",
        ) from exc
    if actual_status is not expected_status:
        raise control_error(
            "DEPLOYMENT_RUN_TERMINAL_STATUS_INVALID",
            "deployment run status",
            "登记 run 未处于调用方要求的正式事务终态",
            "停止操作并核对活动指针、plan 与 run journal",
        )
    try:
        validate_persisted_operational_warning_fields(run)
    except ValueError as exc:
        raise control_error(
            "PROMOTION_JOURNAL_DRIFT",
            "operational warnings",
            "正式 run 的告警未满足登记闭集",
            "保持服务状态并核对原子 run journal",
        ) from exc
    _require_candidate_phase_journal_closure(run, require_terminal=True)
    _require_terminal_promotion_journal(run, plan, actual_status)


def _persist_promoted_terminal(
    run_path: Path,
    run: dict[str, Any],
    plan: Mapping[str, Any],
) -> None:
    """在首次持久化 ``promoted`` 前完整闭合内存中的正式终态。"""

    run["status"] = DeploymentRunStatus.PROMOTED.value
    run["promoted_at"] = utc_now()
    require_registered_terminal_run(
        run,
        plan,
        expected_status=DeploymentRunStatus.PROMOTED,
    )
    persist_run_document(run_path, run)


def resolve_candidate_plan_context(
    *,
    profile_path: Path,
    source_root: Path,
    runner: CommandRunner,
    package_input: bool = False,
) -> DeploymentPlanContext:
    """只读解析候选请求：优先原登记事实，只有新请求才采集现场安装。"""
    profile = load_profile(profile_path, profile_contract(source_root))
    layout = DeploymentLayout(Path(profile[deployment_input_specs_by_role()["deployment_root"].name]))
    resumed = None
    if path_entry_exists(layout.deployment_index_file):
        resumed = find_resumable_deployment_plan(
            layout,
            source_root=source_root,
            profile=profile,
            active_release=active_release_path(layout),
            runner=runner,
            package_input=package_input,
        )
    if resumed is not None:
        if not DeploymentRunStatus(resumed[1]["status"]).allows_candidate_revalidation:
            raise control_error(
                "CANDIDATE_RUN_STATE_INVALID",
                "candidate recovery",
                "当前登记事务已进入正式发布",
                "通过原发布入口恢复该 plan",
            )
        return _registered_candidate_context(resumed[0], layout)
    return build_plan(profile_path=profile_path, source_root=source_root, mode="candidate", runner=runner,
                      package_input=package_input)


def find_resumable_deployment_plan(
    layout: DeploymentLayout,
    *,
    source_root: Path,
    profile: Mapping[str, str],
    active_release: Path | None,
    runner: CommandRunner,
    package_input: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """按请求内索引快照查找高层 deploy 唯一可恢复或幂等返回的当前 journal。

    正式事务进入 ``promoting``、``committed_needs_attention`` 或首装提交前 inverse 失败状态后，
    优先恢复原 journal，不能用已经变化的活动 pointer/storage 重建 plan。尚未形成正式发布尝试的候选及
    当前活动 ``promoted`` 只在源码、Profile 和 TLS 公共身份与本次请求一致时匹配；前者还必须重新证明完整
    生产基线未漂移。没有可匹配的 journal 时交由新计划入口验证请求；多个匹配失败关闭。
    终态校验与返回使用同次读取的 plan/run；活动 promoted 幂等返回前复核索引。
    候选与正式事务恢复由执行入口持锁复核原登记。

    参数:
        layout（DeploymentLayout）表示当前受管实例的部署控制面布局。
        source_root（Path）表示用于计算本次请求源码身份的仓库根。
        profile（Mapping[str, str]）表示已经冻结并通过静态校验的部署 Profile。
        active_release（Path | None）表示用于核对已安装实例的活动发布路径。
        runner（CommandRunner）表示执行只读源码和生产基线探测的命令边界。

    返回:
        tuple[dict[str, Any], dict[str, Any]] | None: 唯一可恢复或幂等返回的 plan 与 run；没有匹配时为空。

    异常:
        DeploymentControlError: 同时存在多个待恢复正式 journal，或请求身份、生产基线与登记证据不闭合时抛出。
    """

    registered: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
    index = DeploymentIndexSnapshot.read(layout)
    for plan_id in index.deployments:
        plan, loaded_layout, run = load_registered_audit_run(layout.plan_file(plan_id), index_snapshot=index)
        require_executable_plan(plan, loaded_layout)
        if (
            loaded_layout.root != layout.root
            or plan.get("mode") != "candidate"
            or plan.get("deployment_kind") != "install"
        ):
            continue
        registered.append((plan_id, plan, run))
    index.require_unchanged()

    recovery_matches = [
        (plan, run)
        for _plan_id, plan, run in registered
        if (run_status := DeploymentRunStatus(run["status"])) is not DeploymentRunStatus.CANDIDATE_PASSED
        and (
            run_status.allows_promotion
            or run_status.allows_install_inverse_recovery(
                deployment_kind=plan.get("deployment_kind"),
                install_commit_point=run.get("install_commit_point"),
            )
        )
    ]
    if len(recovery_matches) > 1:
        raise control_error(
            "DEPLOYMENT_BASELINE_AMBIGUOUS",
            "deployment recovery",
            "部署索引同时存在多个待恢复正式 journal",
            "不创建新 plan；核对并恢复唯一原正式事务",
        )
    if recovery_matches:
        plan, run = recovery_matches[0]
        # 正式预检可已将 .env 切成生产投影；意图查询只需自身受管 Profile，不读取候选环境。
        release_root = registered_release_root(plan, layout)
        verify_registered_release(plan, release_root)
        frozen_profile = load_profile(
            DeploymentReleaseLayout(release_root).profile_snapshot, profile_contract(release_root)
        )
        instance_root = Path(frozen_profile[deployment_input_specs_by_role()["instance_root"].name])
        intent_binding = validated_install_storage_intent(plan, run)
        control_present = os.path.lexists(instance_root / STORAGE_GENERATION_CONTROL_PATH)
        if intent_binding is None:
            if control_present or run.get("install_storage_binding") is not None:
                raise control_error(
                    "DEPLOYMENT_BASELINE_AMBIGUOUS",
                    "install recovery",
                    "首装正式存储已发生变化但 journal 缺少先行 owner intent",
                    "保留全部存储并核对原始 plan/run journal",
                )
        else:
            recovery_phase, _revision = install_storage_recovery_state(
                instance_root,
                expected_binding=intent_binding,
            )
            active_binding = validated_install_storage_binding(
                run,
                expected_binding=intent_binding,
            )
            if active_binding is not None and (recovery_phase is not _InstallStorageRecoveryPhase.ACTIVE):
                raise control_error(
                    "DEPLOYMENT_BASELINE_AMBIGUOUS",
                    "install recovery",
                    "首装 journal 声明 active binding，但正式存储尚未进入 active 状态",
                    "保留全部存储并核对原 journal 与存储控制文件",
                )
            if run.get("status") == DeploymentRunStatus.COMMITTED_NEEDS_ATTENTION.value and (
                recovery_phase is not _InstallStorageRecoveryPhase.ACTIVE or active_binding is None
            ):
                raise control_error(
                    "DEPLOYMENT_BASELINE_AMBIGUOUS",
                    "install recovery",
                    "已提交首装 journal 缺少已激活且耐久绑定的正式存储",
                    "保留运行态与数据并核对原 journal 后 fix-forward",
                )
        return plan, run

    candidate_statuses = {
        DeploymentRunStatus.RUNNING.value,
        DeploymentRunStatus.FAILED.value,
        DeploymentRunStatus.FAILED_CANDIDATE_CLEANED.value,
        DeploymentRunStatus.CANDIDATE_CLEANUP_FAILED.value,
        DeploymentRunStatus.CANDIDATE_PASSED.value,
    }
    eligible = [
        (plan_id, plan, run)
        for plan_id, plan, run in registered
        if (run.get("status") in candidate_statuses and run.get("promotion_attempt") is None)
        or (
            run.get("status") == DeploymentRunStatus.PROMOTED.value
            and active_release is not None
            and isinstance((release := plan.get("release")), Mapping)
            and release.get("release_id") == active_release.name
        )
    ]
    if not eligible:
        return None

    # 当前请求身份只参与可重验候选与活动已发布 journal 的匹配，不阻断前向事务恢复。
    commit, _build_time, tree_digest, _tracked_files, package = deployment_input_snapshot(
        source_root,
        runner,
        package_input=package_input,
    )
    profile_digest = sha256_bytes(render_env(profile))
    roles = deployment_input_specs_by_role()
    try:
        edge_identity = load_edge_public_identity(
            Path(profile[roles["edge_tls_root"].name]),
            require_host_contract=False,
        )
    except (KeyError, EdgePublicIdentityError) as exc:
        raise control_error(
            "EDGE_PUBLIC_IDENTITY_INVALID",
            "TLS public identity",
            "部署恢复请求无法读取与原 plan 对照的公共身份",
            "恢复受控 TLS 公共身份后重试",
        ) from exc

    request_matches: list[tuple[dict[str, Any], dict[str, Any]]] = []
    promoted_matches: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for plan_id, plan, run in eligible:
        status = run.get("status")
        source = plan.get("source")
        inputs = plan.get("inputs")
        request_matches_plan = (
            isinstance(source, Mapping)
            and source.get("commit") == commit
            and source.get("tree_digest") == tree_digest
            and isinstance(inputs, Mapping)
            and inputs.get("profile_digest") == profile_digest
            and inputs.get("edge_public_identity_digest") == edge_identity.digest
            and (
                (plan_package_input(plan) is None and package is None)
                or (package is not None and plan_package_input(plan) is not None
                    and plan["package"]["description_sha256"] == package.description_digest)
            )
        )
        if not request_matches_plan:
            continue
        if status in candidate_statuses:
            assert isinstance(inputs, Mapping)
            history = install_plan_history_snapshot(layout)
            original_history = plan_history_digest(
                tuple(entry for entry in history.entries if entry.plan_id != plan_id)
            )
            if inputs.get("install_plan_history_digest") != original_history:
                continue
            context = _registered_candidate_context(plan, layout)
            _require_candidate_preserved_production(context, runner)
            request_matches.append((plan, run))
            continue
        require_registered_terminal_run(
            run,
            plan,
            expected_status=DeploymentRunStatus.PROMOTED,
        )
        promoted_matches.append((plan, run))
    if len(request_matches) > 1:
        raise control_error(
            "DEPLOYMENT_BASELINE_AMBIGUOUS",
            "deployment recovery",
            "同一部署请求匹配多个候选 journal",
            "不执行正式切换；核对索引并保留唯一原 plan",
        )
    if request_matches:
        return request_matches[0]
    if len(promoted_matches) > 1:
        raise control_error(
            "DEPLOYMENT_BASELINE_AMBIGUOUS",
            "deployment recovery",
            "当前活动 release 匹配多个已发布 journal",
            "不返回幂等成功；核对活动指针与部署索引",
        )
    if promoted_matches:
        index.require_unchanged()
        return promoted_matches[0]
    return None


def load_registered_terminal_run(
    plan_path: Path,
    *,
    expected_status: DeploymentRunStatus,
) -> tuple[dict[str, Any], DeploymentLayout, dict[str, Any]]:
    """从规范登记路径读取并闭合验证正式事务终态。

    参数:
        plan_path（Path）表示部署索引指向的规范 plan 文件。
        expected_status（DeploymentRunStatus）表示调用方要求的已发布终态。

    返回:
        tuple[dict[str, Any], DeploymentLayout, dict[str, Any]]: 内容身份有效的 plan、所属布局和与其
        Schema、索引身份及完整终态证据闭合的 run journal。

    异常:
        DeploymentControlError: plan、索引、run 身份或正式事务终态任一证据漂移时抛出。
        ValueError: 调用方要求的状态不是已发布终态时抛出。
    """

    plan, layout, run = load_registered_run(plan_path)
    require_registered_terminal_run(
        run,
        plan,
        expected_status=expected_status,
    )
    return plan, layout, run


def _run_edge_runtime(
    release_root: Path,
    policy: EdgeRuntimePolicyDocument,
    runner: CommandRunner,
    *,
    command: str = "validate",
) -> None:
    """使用 release 自有解释器和冻结策略执行边缘验证或网络规则操作。

    参数:
        release_root（Path）表示同时提供运行源码、策略投影和 resolved env 的受控 release。
        policy（EdgeRuntimePolicyDocument）表示定位该 Schema 实际运行入口的类型化策略文档。
        runner（CommandRunner）表示以控制面登记解释器和隔离环境执行入口的命令边界。
        command（str）表示材料验证或现有 ACL/MSS 执行原语，不启动 gateway。

    异常:
        DeploymentControlError: release 的材料验证或网络规则操作失败时抛出。
    """

    if command not in {"validate", "acl-apply", "acl-check", "acl-remove"}:
        raise ValueError("部署阶段只允许材料验证和网络规则操作")
    release_layout = DeploymentReleaseLayout(release_root)
    runtime_source = release_root / policy.policy.systemd.runtime_source
    runtime_policy_path = release_input_path(
        release_root,
        "runtime_policy_digest",
    )
    try:
        runner.run(
            (
                RegisteredPythonExecutable(str(registered_management_python(release_root))),
                str(runtime_source),
                "--policy",
                str(runtime_policy_path),
                "--release-root",
                str(release_root),
                command,
            ),
            cwd=release_root,
            env=isolated_host_python_environment(),
        )
    except DeploymentControlError as exc:
        raise control_error(
            "EDGE_RUNTIME_PREFLIGHT_FAILED" if command == "validate" else "EDGE_NETWORK_PROTECTION_FAILED",
            "edge runtime",
            "release 的正式监听、TLS 或边缘运行材料未通过实际入口验收"
            if command == "validate" else "release 的 ACL/MSS 网络规则操作失败",
            "不停止服务；修复该 release 的 resolved env 与边缘材料"
            if command == "validate" else "保持网关关闭，核对本实例规则并按原发布 journal 恢复",
            human_locations=diagnostic_locations(
                exc,
                runtime_source,
                runtime_policy_path,
                release_layout.resolved_environment,
            ),
        ) from exc


def _validate_gateway_route_configuration(
    *,
    image_reference: str,
    gateway_release: Path,
    policy: EdgeRuntimePolicyDocument,
    environment: Mapping[str, str],
    workspace: DeploymentPromotionPreflightLayout,
    runner: CommandRunner,
    temporary_owner: TemporaryContainerOwner | None = None,
) -> None:
    """用精确 gateway 镜像执行 Caddy 语法与 adapter 路由语义验收。

    参数:
        image_reference（str）表示已由登记容器或候选证据闭合的精确 gateway 镜像 ID。
        gateway_release（Path）表示同时提供公开面、边缘策略、拓扑身份和执行树治理器的被校验 release。
        policy（EdgeRuntimePolicyDocument）表示 gateway 角色、TLS 挂载和来源键的类型化边缘策略。
        environment（Mapping[str, str]）表示被校验 release 的完整 resolved env 内存投影。
        workspace（DeploymentPromotionPreflightLayout）表示保存 adapter JSON 的 plan 专属目录。
        runner（CommandRunner）表示执行禁网、只读 gateway 验收容器的命令边界。
        temporary_owner（TemporaryContainerOwner | None）表示登记本事务未完成临时容器清理的 journal。

    异常:
        DeploymentControlError: gateway 运行规格、实际 TLS、语法或路由执行树不闭合时抛出。
    """

    gateway_role = policy.policy.compose.gateway_role
    image_spec = deployment_image_specs_by_role().get(gateway_role)
    command = image_spec.validation_command if image_spec is not None else None
    runtime = image_spec.compose_runtime if image_spec is not None else None
    if command is None or runtime is None:
        raise control_error(
            "GATEWAY_VALIDATION_CONTRACT_INVALID",
            "gateway",
            "gateway 镜像未登记唯一验收命令或运行规格",
            "修复 DeploymentImageSpec 后重试",
        )
    if not isinstance(image_reference, str) or DOCKER_IMAGE_ID_PATTERN.fullmatch(image_reference) is None:
        raise control_error(
            "GATEWAY_VALIDATION_CONTRACT_INVALID",
            "gateway image",
            "gateway 路由验收缺少精确镜像身份",
            "从候选或活动容器证据恢复精确 gateway 镜像 ID",
        )
    source_environment = policy.policy.acl.source_cidr_environment
    source_value = environment.get(source_environment)
    if not isinstance(source_value, str) or not source_value:
        raise control_error(
            "GATEWAY_VALIDATION_CONTRACT_INVALID",
            source_environment,
            "正式 resolved env 缺少 gateway 来源边界",
            "从 Profile 与边缘策略重新生成完整环境",
        )
    # 来源列表不含凭据，作为独立 Docker 参数传入；Compose env 的引号不是 Docker env-file 语法。
    base_arguments = [
        "docker",
        "create",
        "--rm",
        "--network",
        "none",
        "--read-only",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges:true",
        "--user",
        str(runtime.compose_runtime_projection()["user"]),
        "--env",
        f"{source_environment}={source_value}",
    ]
    for mount in runtime.tmpfs:
        base_arguments.extend(("--tmpfs", mount.compose_value))
    for binding in DEPLOYMENT_TLS_BINDINGS:
        host_file = environment.get(binding.host_environment_name)
        if not isinstance(host_file, str) or not host_file:
            raise control_error(
                "GATEWAY_VALIDATION_CONTRACT_INVALID",
                binding.host_environment_name,
                "正式 resolved env 缺少 gateway TLS 文件",
                "从 DeploymentTlsBinding 重新生成完整环境",
            )
        base_arguments.extend(
            (
                "--mount",
                (f"type=bind,src={host_file}," f"dst={binding.container_path},readonly"),
            )
        )
    validation_arguments = (
        *base_arguments,
        "--entrypoint",
        command[0],
        image_reference,
        *command[1:],
    )
    try:
        run_temporary_container(
            validation_arguments,
            runner=runner,
            owner=temporary_owner,
            execution_policy=CommandExecutionPolicy(DEPLOYMENT_TRANSACTION_EXTERNAL_COMMAND_TIMEOUT_SECONDS),
        )
        adaptation_command = DEPLOYMENT_GATEWAY_COMMAND_SPEC.adaptation_command
        adapted_arguments = (
            *base_arguments,
            "--entrypoint",
            adaptation_command[0],
            image_reference,
            *adaptation_command[1:],
        )
        adapted = run_temporary_container(
            adapted_arguments,
            runner=runner,
            owner=temporary_owner,
            execution_policy=CommandExecutionPolicy(DEPLOYMENT_TRANSACTION_EXTERNAL_COMMAND_TIMEOUT_SECONDS),
        )
        atomic_write(
            workspace.gateway_adapted_configuration,
            adapted.stdout.encode("utf-8"),
            mode=0o600,
        )
        runner.run(
            (
                RegisteredPythonExecutable(str(registered_management_python(gateway_release))),
                "-m",
                _CADDY_ADAPTED_CONFIG_VALIDATOR_MODULE,
                "--policy",
                str(
                    release_input_path(
                        gateway_release,
                        "public_surface_policy_digest",
                    )
                ),
                "--edge-policy",
                str(
                    release_input_path(
                        gateway_release,
                        "runtime_policy_digest",
                    )
                ),
                "--topology",
                str(
                    release_input_path(
                        gateway_release,
                        "runtime_topology_digest",
                    )
                ),
                "--adapted-json",
                str(workspace.gateway_adapted_configuration),
                "--expected-source-cidrs",
                source_value,
            ),
            cwd=gateway_release,
            env=isolated_host_python_environment(
                import_root=gateway_release,
            ),
        )
    except (DeploymentControlError, OSError) as exc:
        raise control_error(
            "GATEWAY_IMAGE_PREFLIGHT_FAILED",
            "gateway",
            "gateway 镜像未通过实际 TLS、正式来源或路由执行树验收",
            "不停止服务；修复镜像、TLS、Caddy 配置或发布面策略",
            human_locations=diagnostic_locations(exc),
        ) from exc


def _remove_promotion_preflight_workspace(
    layout: DeploymentLayout,
    plan_id: str,
) -> None:
    """删除一个 plan 登记的正式预检临时目录。

    参数:
        layout（DeploymentLayout）表示限定 evidence 根与安全清理父目录的部署布局。
        plan_id（str）表示待清理短生命周期材料所属的登记计划身份。

    副作用:
        仅当该 plan 的预检目录存在时，按布局归属执行抗链接递归清理。
    """

    workspace = layout.promotion_preflight_layout(plan_id)
    if path_entry_exists(workspace.root):
        safe_remove_tree(
            workspace.root,
            layout.evidence_root(plan_id),
        )


def _validate_promotion_readiness_receipt(value: object) -> dict[str, object]:
    """验证 candidate run 中可授权正式确认的发布资格回执闭集。

    参数:
        value（object）表示 run journal 中尚未信任的发布资格投影。

    返回:
        dict[str, object]: 字段、摘要、存储与边缘证据均通过校验的独立回执。
    """

    fields = {
        "schema",
        "status",
        "deployment_kind",
        "checked_at",
        "plan_digest",
        "candidate_digest",
        "candidate_verification",
        "storage",
        "warning_codes",
    }
    if not isinstance(value, dict) or set(value) != fields:
        raise control_error(
            "PROMOTION_READINESS_REQUIRED",
            "promotion readiness",
            "candidate 尚未形成完整发布资格回执",
            "核对本计划原发布资格回执的完整字段、摘要与绑定证据",
        )
    storage = value.get("storage")
    warning_codes = value.get("warning_codes")
    digests = (
        value.get("plan_digest"),
        value.get("candidate_digest"),
    )
    candidate_verification = value.get("candidate_verification")
    deployment_kind = value.get("deployment_kind")
    install_evidence_valid = (
        deployment_kind == "install"
        and isinstance(storage, dict)
        and storage == {"revision": 0, "phase": "absent"}
    )
    if (
        value.get("schema") != PROMOTION_READINESS_SCHEMA
        or value.get("status") != "ready"
        or not valid_readiness_timestamp(value.get("checked_at"))
        or not install_evidence_valid
        or any(not isinstance(digest, str) or SHA256_HEX_PATTERN.fullmatch(digest) is None for digest in digests)
        or not isinstance(candidate_verification, dict)
        or set(candidate_verification)
        != {
            "mode",
            "external_dependencies_contacted",
            "receipt_sha256",
            "tool_catalog_version",
            "tool_catalog_hash",
            "supported_tool_count",
            "supported_sha256",
            "active_tool_count",
            "active_sha256",
        }
        or candidate_verification.get("mode") != "in_image_deterministic"
        or candidate_verification.get("external_dependencies_contacted") is not False
        or not isinstance(candidate_verification.get("receipt_sha256"), str)
        or SHA256_HEX_PATTERN.fullmatch(str(candidate_verification.get("receipt_sha256"))) is None
        or not isinstance(candidate_verification.get("tool_catalog_version"), str)
        or _SAFE_REF_PATTERN.fullmatch(str(candidate_verification.get("tool_catalog_version"))) is None
        or not isinstance(candidate_verification.get("tool_catalog_hash"), str)
        or SHA256_HEX_PATTERN.fullmatch(str(candidate_verification.get("tool_catalog_hash"))) is None
        or type(candidate_verification.get("supported_tool_count")) is not int
        or not 1 <= int(candidate_verification.get("supported_tool_count", 0)) <= 256
        or not isinstance(candidate_verification.get("supported_sha256"), str)
        or SHA256_HEX_PATTERN.fullmatch(str(candidate_verification.get("supported_sha256"))) is None
        or type(candidate_verification.get("active_tool_count")) is not int
        or not 0 <= int(candidate_verification.get("active_tool_count", -1)) <= 256
        or not isinstance(candidate_verification.get("active_sha256"), str)
        or SHA256_HEX_PATTERN.fullmatch(str(candidate_verification.get("active_sha256"))) is None
        or not isinstance(warning_codes, list)
        or warning_codes != sorted(set(warning_codes))
        or any(not isinstance(code, str) or _DIAGNOSTIC_CODE_PATTERN.fullmatch(code) is None for code in warning_codes)
    ):
        raise control_error(
            "PROMOTION_READINESS_INVALID",
            "promotion readiness",
            "发布资格回执的身份、摘要或存储证据不符合合同",
            "核对本计划原发布资格回执的完整字段、摘要与绑定证据",
        )
    return dict(value)


def _runtime_log_event_counts(streams: Sequence[str]) -> tuple[int, int]:
    """按字符串 level 区分关键与普通错误；没有该级别时才检查消息文本。

    参数:
        streams（Sequence[str]）表示一个容器命令的 stdout/stderr 完整有界文本。

    返回:
        tuple[int, int]: 关键错误事件数与普通错误事件数。

    约束:
        JSON 对象中的字符串 ``level`` 决定严重度，空字符串或未知级别不触发消息回退。缺少字符串级别时，
        只检查对象的字符串 ``message``；其他行按原文检查。logger 名称与 INFO 消息中的 ``error``
        不计为告警，critical/fatal 等结构化级别直接触发关键错误路径。
    """

    critical = 0
    ordinary = 0
    for stream in streams:
        for line in stream.split("\n"):
            try:
                decoded = json.loads(line)
            except (json.JSONDecodeError, RecursionError):
                decoded = None
            if isinstance(decoded, dict):
                level = decoded.get("level")
                if isinstance(level, str):
                    normalized_level = level.strip().casefold()
                    if normalized_level in _CRITICAL_LOG_LEVELS:
                        critical += 1
                    elif normalized_level == "error":
                        ordinary += 1
                    continue
                message = decoded.get("message")
                candidate = message if isinstance(message, str) else ""
            else:
                candidate = line
            if _CRITICAL_LOG_PATTERN.search(candidate):
                critical += 1
            elif _ORDINARY_ERROR_LOG_PATTERN.search(candidate):
                ordinary += 1
    return critical, ordinary


class PromotionExecutor:
    """沿唯一阶段图执行首装，失败按提交点与数据结构决定恢复路径。"""

    def __init__(
        self,
        *,
        plan: Mapping[str, Any],
        layout: DeploymentLayout,
        run: dict[str, Any],
        run_path: Path,
        new_release: Path,
        new_policy: EdgeRuntimePolicyDocument,
        production_environment: Mapping[str, str],
        edge_public_identity_ipv4s: tuple[str, ...],
        edge_public_identity_root: Path | None,
        verified_image_ids: Mapping[str, str],
        runner: CommandRunner,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """绑定发布事务的全部冻结新旧对象。

        参数:
            plan（Mapping[str, Any]）表示已经通过候选验收和漂移复核的生产计划。
            layout（DeploymentLayout）表示该 plan 的控制目录边界。
            run（dict[str, Any]）表示原地记录正式阶段和 inverse 证据的 journal。
            run_path（Path）表示 journal 的唯一规范文件。
            new_release（Path）表示待接管的新 release 源码快照与受控运行材料根。
            new_policy（EdgeRuntimePolicyDocument）表示新 release 的边缘生命周期策略。
            production_environment（Mapping[str, str]）表示绑定当前活动存储的新完整环境。
            edge_public_identity_ipv4s（tuple[str, ...]）表示仅供证书校验、不进入容器环境的外部 IPv4 集合。
            edge_public_identity_root（Path | None）表示持锁复核使用的登记 TLS 根。
            verified_image_ids（Mapping[str, str]）表示安装前复核通过的新镜像 ID。
            runner（CommandRunner）表示 Docker、systemd 和安装原语的唯一命令边界。
            monotonic（Callable[[], float]）表示不可用预算使用的单调时钟，测试可注入确定性实现。
            sleep（Callable[[float], None]）表示 5/15 分钟观察间隔的等待函数，测试可注入无等待替身。

        异常:
            DeploymentControlError: journal 阶段前缀或 inflight 后继与注册图不一致时抛出。
        """

        operations_contract = plan_operations_contract(plan)
        self.plan = plan
        deployment_kind = plan.get("deployment_kind")
        if deployment_kind != "install":
            raise control_error(
                "DEPLOYMENT_KIND_INVALID",
                "deployment plan",
                "当前正式事务缺少首装类型",
                "使用当前控制面重新生成并验收 plan",
            )
        self.deployment_kind = str(deployment_kind)
        self._observation_duration_seconds = operations_contract.observation_duration_seconds
        self._observation_checkpoint_seconds = operations_contract.observation_checkpoint_seconds
        self.layout = layout
        self.run = run
        self.run_path = run_path
        self.temporary_owner = TemporaryContainerOwner(self.run, self._persist)
        self.new_release = new_release
        self.new_policy = new_policy
        self.production_environment = production_environment
        self.edge_public_identity_ipv4s = edge_public_identity_ipv4s
        self.edge_public_identity_root = edge_public_identity_root
        self.verified_image_ids = verified_image_ids
        self.runner = runner
        self._monotonic = monotonic
        self._sleep = sleep
        self._application_publication: KnowledgeApplicationPublicationV2 | None = None
        self._prepared_preflight_evidence: dict[str, object] | None = None
        self._rollback_journal_durability_lost = False
        self.journal = PromotionJournal(run, self.phases)

    @property
    def phases(self) -> tuple[DeploymentPhaseSpec[PromotionExecutor], ...]:
        """读取当前进程登记的唯一正式阶段图。

        返回:
            tuple[DeploymentPhaseSpec[PromotionExecutor], ...]: 当前线性正式阶段链。
        """

        return PROMOTION_PHASES

    @property
    def completed(self) -> tuple[str, ...]:
        """返回当前完成前缀的只读快照。"""
        return self.journal.read().completed

    @property
    def evidence(self) -> Mapping[str, Any]:
        """读取当前阶段证据，写入必须绑定唯一在途阶段。"""
        return self.journal.read().evidence

    def _validated_install_commit_point(self) -> Mapping[str, Any] | None:
        """验证首装提交点及其在唯一阶段前缀中的位置。

        返回:
            Mapping[str, Any] | None: 当前 journal 中与 plan 精确绑定的提交点；尚未到达首次
            edge 激活边界时返回 ``None``。

        异常:
            DeploymentControlError: 提交点字段漂移，或提交点与阶段前缀不闭合时
            抛出。该判断用于决定是否仍允许自动 inverse，不能只依赖字段存在性。
        """

        value = self.run.get("install_commit_point")
        commit_phase_index = next(
            (index for index, phase in enumerate(self.phases) if phase.name == "new_edge_started"),
            None,
        )
        if commit_phase_index is None:
            raise control_error(
                "PROMOTION_JOURNAL_DRIFT",
                "install commit phase",
                "首装阶段图缺少唯一 edge 激活提交边界",
                "修复阶段注册表后按原 journal 恢复",
            )
        status = self.run.get("status")
        if value is None:
            if (
                status == DeploymentRunStatus.COMMITTED_NEEDS_ATTENTION.value
                or len(self.completed) > commit_phase_index
            ):
                raise control_error(
                    "PROMOTION_JOURNAL_DRIFT",
                    "install commit point",
                    "首装 journal 已越过首次 edge 激活边界但缺少耐久提交点",
                    "保留运行态与数据并核对原 journal，不得自动 inverse",
                )
            return None
        release = self.plan.get("release")
        release_id = release.get("release_id") if isinstance(release, Mapping) else None
        expected = {
            "schema": "lyraflockDeploymentInstallCommitPoint/v1",
            "plan_sha256": sha256_bytes(canonical_json_bytes(self.plan)),
            "release_id": release_id,
            "traffic_may_have_started": True,
        }
        if (
            self.run.get("schema") != RUN_SCHEMA
            or not isinstance(value, Mapping)
            or dict(value) != expected
            or self.journal.read().rollback is not None
            or len(self.completed) < commit_phase_index
            or (
                len(self.completed) == commit_phase_index
                and self.journal.read().inflight != "new_edge_started"
            )
        ):
            raise control_error(
                "PROMOTION_JOURNAL_DRIFT",
                "install commit point",
                "首装提交点与 plan 身份、阶段前缀或 inverse 游标不一致",
                "保留运行态与数据并核对原 journal，不得自动 inverse",
            )
        return value

    def _persist(self) -> None:
        """原子持久化正式发布 journal 并刷新统一更新时间。"""

        persist_run_document(self.run_path, self.run)

    def _persist_rollback_progress(self) -> bool:
        """尽力持久化 inverse 进度，但不让控制卷故障阻断原阶段 inverse。

        返回:
            bool: 本次原子写成功时为真；失败时进入 durability-lost 模式并返回假。
        """

        try:
            self._persist()
        except Exception:
            self._rollback_journal_durability_lost = True
            # journal 本身的告警字段漂移也不能抢在紧急 inverse 前成为第二个阻断点；
            # 最终 durability 诊断仍会明确拒绝伪报已持久回退。
            with contextlib.suppress(DeploymentControlError):
                self._append_operational_warning(
                    OperationalWarningCode.PROMOTION_JOURNAL_DURABILITY_LOST,
                )
            return False
        return True

    def _require_durable_rollback_terminal(self, persisted: bool) -> None:
        """在全部 inverse 完成后拒绝把未耐久终态伪报为成功。

        参数:
            persisted（bool）表示最后一次回退终态原子写是否成功。

        异常:
            DeploymentControlError: 阶段 inverse 已执行但终态仍无法原子持久化时抛出。
        """

        if persisted:
            return
        if not self._rollback_journal_durability_lost:
            raise AssertionError("回退终态写失败却没有进入 journal durability-lost 模式")
        raise control_error(
            "PROMOTION_JOURNAL_DURABILITY_LOST",
            "deployment run",
            "阶段 inverse 已执行，但回退终态无法原子持久化",
            (
                "保留正式存储与当前运行态，修复控制目录后从同一 plan 的发布入口续跑"
            ),
        )

    def _append_operational_warning(self, warning: OperationalWarningCode) -> None:
        """向 run 追加去重的稳定运维告警码。

        参数:
            warning（OperationalWarningCode）表示可持久化到 run journal 的告警身份。
        """

        if not isinstance(warning, OperationalWarningCode):
            raise TypeError("run journal 告警必须使用 OperationalWarningCode")
        warnings = self.run.setdefault("operational_warnings", [])
        if not isinstance(warnings, list):
            raise control_error(
                "PROMOTION_JOURNAL_DRIFT",
                "operational warnings",
                "正式 journal 告警集合结构非法",
                "保持服务状态并核对 run journal",
            )
        try:
            decode_journal_operational_warnings(warnings)
        except ValueError as exc:
            raise control_error(
                "PROMOTION_JOURNAL_DRIFT",
                "operational warnings",
                "正式 journal 告警集合不属于登记闭集",
                "保持服务状态并核对 run journal",
            ) from exc
        if warning.source is not OperationalWarningSource.RUN_JOURNAL:
            raise AssertionError("现场查询告警不得写入 run journal")
        if warning.value not in warnings:
            warnings.append(warning.value)

    def _phase_command_timeout(
        self,
        phase: DeploymentPhaseSpec[PromotionExecutor],
        phase_started: float,
    ) -> float | None:
        """按当前单调时钟计算本阶段下一条命令可使用的剩余预算。

        参数:
            phase（DeploymentPhaseSpec[PromotionExecutor]）表示需要计算命令上限的登记阶段。
            phase_started（float）表示本阶段 action 开始时的单调时钟值。

        返回:
            float | None: 阶段的剩余时间，未设置阶段期限时为空。

        异常:
            DeploymentControlError: 任一适用的绝对期限已经耗尽时抛出，调用方不得启动命令。
        """

        if phase.timeout_seconds is not None:
            stage_remaining = phase.timeout_seconds - (self._monotonic() - phase_started)
            if stage_remaining <= 0:
                raise control_error(
                    "PROMOTION_STAGE_DEADLINE_BREACHED",
                    phase.name,
                    "正式发布阶段绝对期限已耗尽，未启动后续外部命令",
                    "核对该阶段外部依赖与登记期限",
                )
            return stage_remaining
        return None

    def _recover_forward_failure(
        self,
        phase: DeploymentPhaseSpec[PromotionExecutor],
        error: BaseException,
        *,
        current_phase: DeploymentPhaseSpec[PromotionExecutor] | None,
    ) -> None:
        """记录前向失败，并按提交点保留首装或沿原阶段图恢复服务。

        参数:
            phase（DeploymentPhaseSpec[PromotionExecutor]）表示发生失败的阶段或终态检查所属阶段。
            error（BaseException）表示触发恢复的控制错误或未归类异常。
            current_phase（DeploymentPhaseSpec[PromotionExecutor] | None）表示已完成写前登记、尚未登记完成的当前阶段，
                需回退时先执行其 inverse；写前登记失败、阶段已登记完成或终态检查失败时为空。
        """

        try:
            append_failure_evidence(
                self.run,
                phase_name=phase.name,
                error=error,
                runner=self.runner,
            )
            self._persist()
        except BaseException:
            # 失败证据暂时无法写入时仍按原恢复路径继续，后续 journal 持久化会带出告警。
            with contextlib.suppress(DeploymentControlError):
                self._append_operational_warning(OperationalWarningCode.FAILURE_EVIDENCE_PERSIST_RETRY_REQUIRED)
        if isinstance(self.run.get("install_commit_point"), Mapping):
            self.run["status"] = DeploymentRunStatus.COMMITTED_NEEDS_ATTENTION.value
            self._append_operational_warning(OperationalWarningCode.INSTALL_COMMITTED_NEEDS_ATTENTION)
            self._persist()
            recovery = "首装已越过提交点，运行态与数据已保留；修复后沿同一 plan 执行 fix-forward"
        else:
            self._undo_incomplete_install(
                current_phase=current_phase,
                failure_status=DeploymentRunStatus.ROLLBACK_FAILED_AFTER_FAILED_PROMOTE,
            )
            recovery = (
                "本计划运行对象已撤回；保留正式存储并沿原计划继续部署"
            )
        if isinstance(error, DeploymentControlError):
            error.diagnostics = tuple(
                replace(diagnostic, remediation=f"{recovery}。{diagnostic.remediation}")
                for diagnostic in error.diagnostics
            )

    def _assert_install_edge_inactive(self) -> None:
        """首装 inverse 只接受已证明非活动或已移除的边缘 unit。"""

        for unit in edge_unit_names(self.new_policy):
            result = self.runner.run(("systemctl", "is-active", unit), check=False)
            if result.returncode <= 0 or result.stdout.strip() not in {"inactive", "failed", "unknown"}:
                raise control_error(
                    "PROMOTION_INVERSE_FAILED",
                    unit,
                    "首装 inverse 无法证明 edge unit 非活动",
                    "保留正式存储并核对 systemd 运行态",
                )

    def _verify_install_cleanup(self) -> None:
        """撤销未完成的安装后确认边缘服务已停止。"""

        self._assert_install_edge_inactive()
        self.run["install_inverse_completed"] = {
            "storage_preserved": True,
            "traffic_started": False,
        }
        return

    def _require_promoted_commit_postcondition(self) -> None:
        """在写入 ``promoted`` 前闭合阶段终态并重新采集活动新服务证据。

        异常:
            DeploymentControlError: 阶段、运行对象或活动 release 任一不闭合时抛出；不能提交
                正式终态，须按首装提交点保留运行态或沿原阶段图恢复。
        """

        if self.run.get("status") != DeploymentRunStatus.PROMOTING.value or "promoted_at" in self.run:
            raise control_error(
                "PROMOTION_COMMIT_POSTCONDITION_FAILED",
                "deployment run status",
                "正式阶段完成后 journal 没有保持唯一待提交状态",
                "核对当前 run 状态、已完成阶段和 promoted_at，不得改写终态掩盖冲突",
            )
        _require_terminal_promotion_journal(
            self.run,
            self.plan,
            DeploymentRunStatus.PROMOTED,
        )
        require_index_registration(
            self.layout,
            self.plan,
            require_registered=True,
        )
        self._new_release_observation()

    def execute(self) -> None:
        """在所属知识实例的原应用维护锁内执行发布和 inverse。"""
        with self._application_transition():
            self._execute_phases()

    @contextmanager
    def _application_transition(self) -> Iterator[None]:
        """在所属知识实例的维护锁内绑定本次应用发布归属。"""
        instance = Path(self.production_environment[deployment_input_specs_by_role()["instance_root"].name])
        with hold_knowledge_application_publication_v2(
            self.new_release,
            deployment_root=self.layout.root,
            application_root=instance,
        ) as publication:
            self._application_publication = publication
            try:
                yield
            finally:
                self._application_publication = None

    def _application_binding(self, *, remove: bool = False, verify_only: bool = False) -> None:
        """使用本次阶段已核容器；恢复时仍取原 release 和完整 ID，不按服务名接管。"""
        try:
            publication = self._application_publication
            if publication is None:
                raise ValueError("knowledge_application_transition_missing")
            if remove:
                publication.remove(self.new_release)
                return
            backend = self.run["new_backend"]
            gateway = self.run["new_gateway"]
            record = publication.capture(
                self.new_release,
                backend_id=str(backend["container_id"]),
                gateway_id=str(gateway["container_id"]),
                expected_images=self.verified_image_ids,
                runner=self.runner,
            )
            if verify_only:
                if publication.read_owned() != record:
                    raise ValueError("knowledge_application_publication_changed")
            else:
                publication.publish(record)
        except (OSError, ValueError) as error:
            raise control_error(
                "KNOWLEDGE_APPLICATION_BINDING_INVALID",
                "knowledge application binding",
                "当前阶段的应用绑定与原实例、容器或存储身份不一致",
                "核对原应用绑定、精确容器身份与当前存储绑定",
            ) from error

    def _execute_phases(self) -> None:
        """复核续跑状态并沿唯一正式阶段图执行已准入的发布。"""

        self.journal.read()
        self.temporary_owner.recover(self.runner)
        install_commit_point = self._validated_install_commit_point()
        run_status = self.run.get("status")
        resume_install_inverse = (
            isinstance(run_status, str) and DeploymentRunStatus(run_status).allows_install_inverse_recovery(
                deployment_kind=self.deployment_kind,
                install_commit_point=install_commit_point,
            )
        )
        rollback_inflight = self.journal.read().rollback
        if isinstance(rollback_inflight, str) or resume_install_inverse:
            self._verify_inverse_resume_state()
            current_inflight = self.journal.read().inflight
            current_phase = (
                next(phase for phase in self.phases if phase.name == current_inflight)
                if isinstance(current_inflight, str) and (
                    current_inflight == rollback_inflight
                    or (resume_install_inverse and rollback_inflight is None)
                )
                else None
            )
            self._undo_incomplete_install(
                current_phase=current_phase,
                failure_status=DeploymentRunStatus.ROLLBACK_FAILED_AFTER_INTERRUPTED_PROMOTE,
            )
            raise control_error(
                "PROMOTION_INTERRUPTED_ROLLED_BACK",
                rollback_inflight if isinstance(rollback_inflight, str) else "deployment run",
                (
                    "首装未完成的 inverse 已继续完成，本计划运行对象已撤回"
                ),
                (
                    "保留正式存储并从同一 plan 继续部署"
                ),
            )
        inflight = self.journal.read().inflight
        if isinstance(inflight, str):
            if install_commit_point is not None:
                # 首次 edge 激活前已经耐久记录提交点；重启后只能沿原 plan 幂等重放当前阶段，
                # 不得把可能已经接收流量的首版自动卸载。
                pass
            else:
                self._verify_inverse_resume_state()
                phase = next(item for item in self.phases if item.name == inflight)
                self._undo_incomplete_install(
                    current_phase=phase,
                    failure_status=DeploymentRunStatus.ROLLBACK_FAILED_AFTER_INTERRUPTED_PROMOTE,
                )
                raise control_error(
                    "PROMOTION_INTERRUPTED_ROLLED_BACK",
                    inflight,
                    (
                        "首装未完成的发布阶段已撤回，本计划运行对象已清理"
                    ),
                    (
                        "保留正式存储并从同一 plan 继续部署"
                    ),
                )
        if install_commit_point is not None and inflight == "new_edge_started":
            # 进程可能在部分 unit 已启动后中断；此时前一阶段的“edge 必须 inactive”不再成立。
            # 只复核耐久阶段证据，再幂等重放当前启动阶段，由该阶段闭合精确容器、网络与 unit 身份。
            self._verify_resume_evidence()
        else:
            self._verify_resume_state()
        subprocess_runner = self.runner if isinstance(self.runner, SubprocessCommandRunner) else None
        if subprocess_runner is not None:
            subprocess_runner.clear_failure_evidence()
        self.run["status"] = DeploymentRunStatus.PROMOTING.value
        try:
            self._persist()
        except BaseException as journal_error:
            if self.completed:
                self._recover_forward_failure(
                    self.phases[len(self.completed) - 1], journal_error, current_phase=None,
                )
            raise
        require_index_registration(
            self.layout,
            self.plan,
            require_registered=True,
        )
        for phase in self.phases:
            if phase.name in self.completed:
                continue
            previous_inflight = self.journal.begin(phase)
            if subprocess_runner is not None:
                subprocess_runner.clear_failure_evidence()
            try:
                self._persist()
            except BaseException as journal_error:
                # 本次尚未进入 action；恢复原游标，保留首装提交点后的中断阶段。
                self.journal.cancel_unpersisted_start(previous_inflight)
                self._recover_forward_failure(phase, journal_error, current_phase=None)
                raise
            completion_recorded = False
            try:
                phase_started = self._monotonic()

                def remaining_command_timeout(
                    current_phase: DeploymentPhaseSpec[PromotionExecutor] = phase,
                    started_at: float = phase_started,
                ) -> float | None:
                    """按已冻结阶段及其起点返回下一条命令的剩余预算。

                    参数:
                        current_phase（DeploymentPhaseSpec[PromotionExecutor]）表示当前阶段的期限合同。
                        started_at（float）表示该阶段 action 开始时的单调时钟值。

                    返回:
                        float | None: 阶段剩余秒数，未设置阶段期限时为空。

                    异常:
                        DeploymentControlError: 适用期限已耗尽时抛出，外部命令不会启动。
                    """

                    return self._phase_command_timeout(current_phase, started_at)

                timeout_scope = (
                    subprocess_runner.limit_command_timeout(remaining_command_timeout)
                    if subprocess_runner is not None
                    else contextlib.nullcontext()
                )
                with timeout_scope:
                    phase.action(self)
                phase_elapsed = self._monotonic() - phase_started
                if phase.timeout_seconds is not None and phase_elapsed > phase.timeout_seconds:
                    raise control_error(
                        "PROMOTION_STAGE_DEADLINE_BREACHED",
                        phase.name,
                        "正式发布阶段超过登记期限",
                        "核对该阶段外部依赖与登记期限",
                    )
                self.journal.complete(phase.name)
                completion_recorded = True
                try:
                    self._persist()
                except BaseException as journal_error:
                    journal_diagnostics = (
                        journal_error.diagnostics if isinstance(journal_error, DeploymentControlError) else ()
                    )
                    raise DeploymentControlError(
                        Diagnostic(
                            "PROMOTION_PHASE_COMPLETION_JOURNAL_FAILED",
                            phase.name,
                            "正式发布阶段已执行，但完成结果无法原子持久化",
                            "修复控制目录写入能力并保留原 journal，从同一计划恢复",
                        ),
                        *journal_diagnostics,
                        human_locations=diagnostic_locations(journal_error),
                    ) from journal_error
            except BaseException as phase_error:
                self._recover_forward_failure(
                    phase,
                    phase_error,
                    current_phase=(None if completion_recorded else phase),
                )
                raise
        try:
            self._require_promoted_commit_postcondition()
        except BaseException as postcondition_error:
            self._recover_forward_failure(self.phases[-1], postcondition_error, current_phase=None)
            raise

    @contextlib.contextmanager
    def _inverse_command_timeout_scope(
        self,
        phase: DeploymentPhaseSpec[PromotionExecutor],
    ) -> Iterator[None]:
        """按 inverse 合同临时收窄每条外部命令上限并恢复 runner。

        参数:
            phase（DeploymentPhaseSpec[PromotionExecutor]）表示当前 inverse 对应的登记阶段；每条
                命令最多执行 180 秒，阶段期限更短时以阶段期限为准。

        产出:
            非 subprocess runner 不改变行为；生产 runner 在退出后恢复此前默认上限。
        """

        runner = self.runner if isinstance(self.runner, SubprocessCommandRunner) else None
        if runner is None:
            yield
            return
        runner.clear_failure_evidence()
        previous_timeout = runner.command_timeout_seconds
        runner.command_timeout_seconds = min(phase.timeout_seconds or 180, 180)
        try:
            yield
        finally:
            runner.command_timeout_seconds = previous_timeout

    def _undo_incomplete_install(
        self,
        *,
        current_phase: DeploymentPhaseSpec[PromotionExecutor] | None,
        failure_status: DeploymentRunStatus,
    ) -> None:
        """逆序执行当前 inflight 与已完成阶段的登记 inverse。

        参数:
            current_phase（DeploymentPhaseSpec[PromotionExecutor] | None）表示可能只执行了一部分的进行中阶段。
            failure_status（DeploymentRunStatus）表示首个 inverse 失败时持久化的稳定状态。

        异常:
            DeploymentControlError: 任一 inverse 未成功完成时停止并保留剩余阶段前缀。
        """

        if (
            self.run.get("status") == DeploymentRunStatus.PROMOTED.value
            or self._validated_install_commit_point() is not None
        ):
            raise control_error(
                "INSTALL_ALREADY_COMMITTED",
                "install commit point",
                "已开始接收流量的安装不能自动撤销",
                "保留正式数据和运行对象，核对原安装计划后继续恢复",
            )
        self.journal.read()
        phase_by_name = {phase.name: phase for phase in self.phases}
        targets: list[DeploymentPhaseSpec[PromotionExecutor]] = []
        if current_phase is not None:
            targets.append(current_phase)
        targets.extend(phase_by_name[name] for name in reversed(self.completed))
        rollback_inflight = self.journal.read().rollback
        if rollback_inflight is not None and (not targets or targets[0].name != rollback_inflight):
            raise control_error(
                "PROMOTION_JOURNAL_DRIFT",
                "promotion rollback inflight phase",
                "正式 inverse 进行中阶段与唯一逆序后继不一致",
                "保持 gateway 关闭并核对 run journal",
            )
        try:
            self.temporary_owner.recover(self.runner)
        except BaseException as exc:
            self._raise_rollback_failure(cause=exc, failure_status=failure_status)
        for phase in targets:
            rollback = phase.rollback
            if rollback is None:
                continue
            if rollback_inflight is None:
                self.journal.begin_inverse(phase.name)
                # 已持久化的 forward inflight/completed 前缀仍能在重启后幂等重放；当前进程
                # 无论控制卷是否持续可写，仍须按原阶段完成 inverse。
                self._persist_rollback_progress()
            elif rollback_inflight != phase.name:
                raise AssertionError("正式 inverse 进行中阶段闭合检查失效")
            try:
                with self._inverse_command_timeout_scope(phase):
                    rollback(self)
            except BaseException as exc:
                self._raise_rollback_failure(
                    cause=exc,
                    failure_status=failure_status,
                )
            self.journal.finish_inverse(phase.name)
            self._persist_rollback_progress()
            rollback_inflight = None
        try:
            self._verify_install_cleanup()
        except BaseException as exc:
            self._raise_rollback_failure(
                cause=exc,
                failure_status=failure_status,
            )
        self.run["status"] = DeploymentRunStatus.PROMOTING.value
        try:
            self.journal.read()
        except BaseException as exc:
            self._raise_rollback_failure(
                cause=exc,
                failure_status=failure_status,
            )
        terminal_persisted = self._persist_rollback_progress()
        self._require_durable_rollback_terminal(terminal_persisted)
        require_index_registration(
            self.layout,
            self.plan,
            require_registered=True,
        )

    def _raise_rollback_failure(
        self,
        *,
        cause: BaseException,
        failure_status: DeploymentRunStatus,
    ) -> NoReturn:
        """保留 inverse 首错，并在可持久化时核对对象索引身份。

        参数:
            cause（BaseException）表示当前登记 inverse 的首个失败。
            failure_status（DeploymentRunStatus）表示本次安装清理对应的稳定失败状态。

        异常:
            DeploymentControlError: 始终携带 inverse 首错，附加 journal 或索引失败诊断。
        """

        primary = Diagnostic(
            "PROMOTION_ROLLBACK_FAILED",
            "deployment run",
            "正式发布 inverse 尚未完成",
            (
                "保留正式存储，从同一 plan 的发布入口续跑原 inverse"
            ),
        )
        details = list(cause.diagnostics if isinstance(cause, DeploymentControlError) else ())
        location_errors: list[BaseException] = [cause]
        self.run["status"] = failure_status.value
        rollback_phase = self.journal.read().rollback
        append_failure_evidence(
            self.run,
            phase_name=(f"inverse:{rollback_phase}" if isinstance(rollback_phase, str) else "inverse"),
            error=cause,
            runner=self.runner,
        )
        if not self._persist_rollback_progress():
            details.append(
                Diagnostic(
                    "PROMOTION_ROLLBACK_JOURNAL_FAILED",
                    "deployment run",
                    "inverse 首错及进行中阶段无法原子持久化",
                    (
                        "保持登记对象不变，修复控制目录后从同一 plan 的发布入口续跑原 inverse"
                    ),
                )
            )
        else:
            try:
                require_index_registration(
                    self.layout,
                    self.plan,
                    require_registered=True,
                )
            except DeploymentControlError as index_error:
                details.extend(index_error.diagnostics)
                location_errors.append(index_error)
        raise DeploymentControlError(
            primary,
            *details,
            human_locations=diagnostic_locations(*location_errors),
        ) from cause

    def _verify_resume_evidence(self) -> None:
        """复核已完成安装阶段的证据结构。"""

        by_name = {phase.name: phase for phase in self.phases}
        for name in self.completed:
            phase_evidence = self.evidence.get(name)
            phase = by_name[name]
            if not isinstance(phase_evidence, dict) or phase.resume_verifier is None:
                raise control_error(
                    "PROMOTION_PHASE_EVIDENCE_MISSING",
                    name,
                    "正式发布已完成阶段缺少结构化证据",
                    "核对原 journal 中该阶段的结构化证据",
                )

    def _verify_inverse_resume_state(self) -> None:
        """在 inverse 前只验证恢复所需的不可变证据，不要求故障新对象健康。"""

        self._verify_resume_evidence()

    def _verify_resume_state(self) -> None:
        """在继续前向发布前复核证据及各运行域的最新生产状态。"""

        self._verify_resume_evidence()
        by_name = {phase.name: phase for phase in self.phases}
        rollback_inflight = self.journal.read().rollback
        latest_by_domain = {
            phase.resume_verification_domain: phase.name
            for phase in self.phases
            if (
                phase.name in self.completed
                and phase.name != rollback_inflight
                and phase.resume_verification_domain is not None
            )
        }
        for name in self.completed:
            if name == rollback_inflight:
                continue
            phase = by_name[name]
            verifier = phase.resume_verifier
            phase_evidence = self.evidence[name]
            if verifier is None or not isinstance(
                phase_evidence,
                dict,
            ):
                raise AssertionError("阶段注册表闭合检查失效")
            if (
                phase.resume_verification_domain is not None
                and latest_by_domain[phase.resume_verification_domain] != phase.name
            ):
                continue
            verifier(self, phase, phase_evidence)

    def _assert_edge_inactive(self) -> None:
        """要求全部登记 edge unit 停止且正式监听端点可接管。"""

        _assert_unit_activity(
            self.new_policy,
            {unit: "inactive" for unit in edge_unit_names(self.new_policy)},
            self.runner,
        )
        exposure = ProductionEdgeExposure.from_environment(self.production_environment, self.new_policy.policy.acl)
        assert_public_endpoint_bindable(exposure)

    def _assert_registered_new_backend(self) -> dict[str, object]:
        """要求新 backend 与 journal 冻结的容器和镜像身份完全一致。

        返回:
            dict[str, object]: 已由当前 Docker 状态重新采集并与 journal、候选镜像核对的 backend
            证据。
        """

        expected = self.run.get("new_backend")
        if not isinstance(expected, dict) or not _valid_backend_runtime_evidence(
            expected,
        ):
            raise control_error(
                "PROMOTION_JOURNAL_DRIFT",
                "new backend",
                "正式 journal 缺少新 backend 的闭合容器证据",
                "核对原 journal 中的新 backend 容器与镜像证据",
            )
        backend_role = self.new_policy.policy.compose.backend_role
        expected_image_id = self.verified_image_ids.get(backend_role)
        if not isinstance(expected_image_id, str) or not expected_image_id:
            raise control_error(
                "PROMOTION_JOURNAL_DRIFT",
                backend_role,
                "正式 journal 缺少新 backend 的冻结镜像身份",
                "核对原候选验收冻结的 backend 镜像 ID",
            )
        actual = backend_runtime_evidence(
            self.new_release,
            self.runner,
        )
        assert_backend_runtime(
            actual,
            expected_image_id=expected_image_id,
            registered_backend=expected,
        )
        return actual

    def _assert_registered_new_gateway(
        self,
        *,
        running: bool,
    ) -> dict[str, object]:
        """要求新 gateway 保持 journal 冻结身份并处于指定运行态。

        参数:
            running（bool）表示当前阶段要求 gateway 正在运行还是保持停止。

        返回:
            dict[str, object]: 已与 journal 容器、镜像、重启次数和目标运行态核对的 gateway 证据。
        """

        expected = self.run.get("new_gateway")
        if (
            not isinstance(expected, dict)
            or not valid_gateway_runtime_evidence(expected)
            or expected.get("present") is not True
        ):
            raise control_error(
                "PROMOTION_JOURNAL_DRIFT",
                "new gateway",
                "正式 journal 缺少新 gateway 的闭合容器证据",
                "核对登记 gateway 的容器、镜像、重启次数和当前阶段要求的运行态",
            )
        actual = gateway_runtime_evidence(
            self.new_release,
            self.runner,
        )
        gateway_role = self.new_policy.policy.compose.gateway_role
        valid = (
            actual.get("present") is True
            and actual.get("container_id") == expected.get("container_id")
            and actual.get("image_id") == expected.get("image_id")
            and actual.get("restart_count") == expected.get("restart_count")
            and actual.get("image_id")
            == self.verified_image_ids.get(
                gateway_role,
            )
            and actual.get("running") is running
        )
        if not valid:
            raise control_error(
                "PROMOTION_PHASE_EVIDENCE_DRIFT",
                "new gateway",
                "新 gateway 的容器、镜像、重启次数或运行态发生漂移",
                "核对登记 gateway 的容器、镜像、重启次数和当前阶段要求的运行态",
            )
        return actual

    def _verify_production_preflight(
        self,
        phase: DeploymentPhaseSpec[PromotionExecutor],
        evidence: Mapping[str, Any],
    ) -> None:
        """复核正式环境、镜像、存储身份和临时材料。

        参数:
            phase（DeploymentPhaseSpec[PromotionExecutor]）表示当前恢复校验所属的正式阶段规格。
            evidence（Mapping[str, Any]）表示 journal 为该阶段保存的正式预检证据。

        异常:
            DeploymentControlError: 证据与冻结输入不一致，或仍处于无副作用边界时重跑预检失败时抛出。
        """

        expected_environment_digest = self.plan["inputs"].get(
            "production_resolved_env_digest",
        )
        workspace = self.layout.promotion_preflight_layout(
            str(self.plan["plan_id"]),
        )
        verified_images = _verify_registered_images(
            self.plan,
            self.run,
            self.runner,
        )
        instance_root = Path(self.production_environment[deployment_input_specs_by_role()["instance_root"].name])
        expected_binding = install_storage_expected_binding(self.plan)
        if (
            evidence.get("resolved_env_digest") != expected_environment_digest
            or evidence.get("compose_digest") is None
            or evidence.get("production_compose_override_digest") != self._expected_production_override_digest()
            or evidence.get("target_edge_validated") is not True
            or evidence.get("gateway_image_validated") is not True
            or path_entry_exists(workspace.root)
            or dict(verified_images) != dict(self.verified_image_ids)
            or validated_install_storage_intent(self.plan, self.run) != expected_binding
            or validated_install_storage_binding(self.run, expected_binding=expected_binding) != expected_binding
            or active_storage_binding(instance_root) != expected_binding
        ):
            raise control_error(
                "PROMOTION_PHASE_EVIDENCE_DRIFT",
                phase.name,
                "首装正式预检证据、镜像或已保留存储绑定发生漂移",
                "保留正式存储并从原 journal 恢复",
            )
        verify_registered_release_environment(
            self.new_release,
            allowed_digests={expected_environment_digest},
        )
        if sha256_bytes(
            read_entire_stable_file(DeploymentReleaseLayout(self.new_release).production_compose_override)
        ) != evidence.get("production_compose_override_digest"):
            raise control_error(
                "PROMOTION_PHASE_EVIDENCE_DRIFT",
                phase.name,
                "首装正式 Compose 投影发生漂移",
                "保留正式存储并从原 journal 恢复",
            )
        return

    def _verify_shared_network_ready(
        self,
        phase: DeploymentPhaseSpec[PromotionExecutor],
        evidence: Mapping[str, Any],
    ) -> None:
        """复核创建网络前的安装环境及边缘状态。

        参数:
            phase（DeploymentPhaseSpec[PromotionExecutor]）表示共享网络交接阶段的登记规格。
            evidence（Mapping[str, Any]）表示该阶段保存的网络创建前检查记录。

        异常:
            DeploymentControlError: 安装网络证据或边缘停止状态漂移时抛出。
        """

        if evidence.get("network_creation_deferred") is not True:
            raise control_error(
                "PROMOTION_PHASE_EVIDENCE_DRIFT",
                phase.name,
                "首装网络延迟创建证据非法",
                "保留正式存储并从原 journal 恢复",
            )
        self._assert_edge_inactive()
        return

    def _verify_new_backend_started(
        self,
        phase: DeploymentPhaseSpec[PromotionExecutor],
        evidence: Mapping[str, Any],
    ) -> None:
        """复核新 backend 仍由冻结镜像健康运行。

        参数:
            phase（DeploymentPhaseSpec[PromotionExecutor]）表示当前正式阶段登记。
            evidence（Mapping[str, Any]）表示 ``new_backend_started`` 阶段保存的镜像证据。

        异常:
            DeploymentControlError: 镜像 ID、健康或新项目 backend 身份漂移时抛出。
        """

        backend_role = self.new_policy.policy.compose.backend_role
        image_id = self.verified_image_ids.get(backend_role)
        if evidence.get("image_id") != image_id:
            raise control_error(
                "PROMOTION_PHASE_EVIDENCE_DRIFT",
                phase.name,
                "新 backend 镜像证据发生漂移",
                "核对该阶段保存的新 backend 镜像 ID 与冻结候选证据",
            )
        self._assert_edge_inactive()
        self._assert_registered_new_backend()
        self._assert_new_network_endpoints(include_gateway=False)
        _run_edge_runtime(self.new_release, self.new_policy, self.runner, command="acl-check")

    def _verify_new_gateway_created(
        self,
        phase: DeploymentPhaseSpec[PromotionExecutor],
        evidence: Mapping[str, Any],
    ) -> None:
        """复核新 gateway 容器仍是阶段登记的精确对象。

        参数:
            phase（DeploymentPhaseSpec[PromotionExecutor]）表示当前正式阶段登记。
            evidence（Mapping[str, Any]）表示 ``new_gateway_created`` 阶段保存的容器身份摘要。

        异常:
            DeploymentControlError: gateway 缺失或容器 ID 摘要变化时抛出。
        """

        gateway_role = self.new_policy.policy.compose.gateway_role
        gateway = self._assert_registered_new_gateway(running=False)
        gateway_id = gateway.get("container_id")
        if (
            not isinstance(gateway_id, str)
            or evidence.get("container_id_digest") != sha256_bytes(gateway_id.encode("utf-8"))
            or evidence.get("image_id")
            != self.verified_image_ids.get(
                gateway_role,
            )
        ):
            raise control_error(
                "PROMOTION_PHASE_EVIDENCE_DRIFT",
                phase.name,
                "新 gateway 容器镜像或停止状态发生漂移",
                "核对新 gateway 的容器、冻结镜像与创建后停止态证据",
            )
        self._assert_edge_inactive()
        self._assert_registered_new_backend()
        self._assert_new_network_endpoints(include_gateway=False)

    def _verify_new_edge_installed(
        self,
        phase: DeploymentPhaseSpec[PromotionExecutor],
        evidence: Mapping[str, Any],
    ) -> None:
        """复核活动 release 指针仍指向新 release。

        参数:
            phase（DeploymentPhaseSpec[PromotionExecutor]）表示当前正式阶段登记。
            evidence（Mapping[str, Any]）表示 ``new_edge_installed`` 阶段保存的指针更新证据。

        异常:
            DeploymentControlError: journal 标记无效或指针目标漂移时抛出。
        """

        if evidence.get("pointer_updated") is not True or active_release_path(self.new_policy) != self.new_release:
            raise control_error(
                "PROMOTION_PHASE_EVIDENCE_DRIFT",
                phase.name,
                "边缘 release 指针发生漂移",
                "核对该阶段的 release 指针与 pointer_updated 证据",
            )
        self._assert_edge_inactive()
        self._assert_registered_new_backend()
        self._assert_registered_new_gateway(running=False)
        self._assert_new_network_endpoints(include_gateway=False)

    def _verify_new_edge_started(
        self,
        phase: DeploymentPhaseSpec[PromotionExecutor],
        evidence: Mapping[str, Any],
    ) -> None:
        """复核新 release 的 ACL 与 gateway unit 均保持活动。

        参数:
            phase（DeploymentPhaseSpec[PromotionExecutor]）表示当前正式阶段登记。
            evidence（Mapping[str, Any]）表示 ``new_edge_started`` 阶段保存的活动证据。

        异常:
            DeploymentControlError: journal 标记或当前 systemd 活动状态不一致时抛出。
        """

        if evidence.get("units_active") is not True:
            raise control_error(
                "PROMOTION_PHASE_EVIDENCE_DRIFT",
                phase.name,
                "新边缘启动证据非法",
                "核对该阶段的 units_active 证据与登记 systemd unit 状态",
            )
        _assert_unit_activity(
            self.new_policy,
            {unit: "active" for unit in edge_unit_names(self.new_policy)},
            self.runner,
        )
        if active_release_path(self.new_policy) != self.new_release:
            raise control_error(
                "PROMOTION_PHASE_EVIDENCE_DRIFT",
                phase.name,
                "边缘 release 指针未保持在新 release",
                "核对活动 release 指针与本计划登记的 release",
            )
        self._assert_registered_new_backend()
        self._assert_registered_new_gateway(running=True)
        self._assert_new_network_endpoints(include_gateway=True)
        self._application_binding(verify_only=True)

    def _require_install_edge_baseline_absent(self) -> None:
        """持锁复核完整首装缺席基线，并只豁免当前 candidate 身份。"""

        release = self.plan.get("release")
        candidate = self.plan.get("candidate")
        candidate_ref = release.get("candidate_ref") if isinstance(release, Mapping) else None
        project_name = candidate.get("project_name") if isinstance(candidate, Mapping) else None
        if (
            not isinstance(candidate_ref, str)
            or not isinstance(project_name, str)
            or project_name != DEPLOYMENT_PROJECT_NAME_POLICY.candidate_from_ref(candidate_ref)
        ):
            raise control_error(
                "PLAN_REGISTRATION_INVALID",
                "install candidate",
                "首装 plan 缺少可复核的 candidate 项目身份",
                "保持正式环境不变并使用未修改的登记 plan",
            )
        exposure = ProductionEdgeExposure.from_environment(self.production_environment, self.new_policy.policy.acl)
        instance_root = Path(self.production_environment[deployment_input_specs_by_role()["instance_root"].name])
        allowed_storage_binding = validated_install_storage_intent(
            self.plan,
            self.run,
        )
        if allowed_storage_binding is None:
            if self.run.get("install_storage_binding") is not None:
                raise control_error(
                    "PROMOTION_JOURNAL_DRIFT",
                    "install storage binding",
                    "首装 journal 存在 active binding 但缺少先行 owner intent",
                    "保留全部正式存储并核对原始 plan/run journal",
                )
        else:
            validated_install_storage_binding(
                self.run,
                expected_binding=allowed_storage_binding,
            )
        require_install_baseline_absent(
            policy=self.new_policy,
            layout=self.layout,
            instance_root=instance_root,
            exposure=exposure,
            runner=self.runner,
            allowed_plan_id=str(self.plan["plan_id"]),
            allowed_candidate_project=project_name,
            allowed_storage_binding=allowed_storage_binding,
            formal_subnet=load_release_topology(self.new_release).network_subnet,
        )
        self._assert_edge_inactive()

    def _install_production_preflight_evidence(self) -> dict[str, object]:
        """在不创建正式存储或宿主服务的前提下验证首装目标配置。"""

        plan_id = str(self.plan["plan_id"])
        inputs = self.plan.get("inputs")
        expected_identity_digest = inputs.get("edge_public_identity_digest") if isinstance(inputs, Mapping) else None
        try:
            if self.edge_public_identity_root is None:
                raise EdgePublicIdentityError("当前首装缺少 TLS 公共身份根")
            current_identity = load_edge_public_identity(
                self.edge_public_identity_root,
                require_host_contract=True,
            )
        except EdgePublicIdentityError as exc:
            raise control_error(
                "EDGE_PUBLIC_IDENTITY_INVALID",
                "TLS public identity",
                "首装 readiness 无法验证外部调用 IPv4 身份文件",
                "保持正式环境不变；修复 TLS 身份材料后重试",
            ) from exc
        if (
            current_identity.digest != expected_identity_digest
            or current_identity.public_ipv4s != self.edge_public_identity_ipv4s
        ):
            raise control_error(
                "EDGE_PUBLIC_IDENTITY_DRIFT",
                "TLS public identity",
                "外部调用 IPv4 身份在 candidate 后发生漂移",
                "核对本计划冻结的 TLS 公共身份，恢复对应证书与外部 IPv4 身份材料",
            )
        self._require_install_edge_baseline_absent()
        builder_evidence = _project_builder_runtime_evidence(self.plan, self.runner)
        workspace = self.layout.promotion_preflight_layout(plan_id)
        _remove_promotion_preflight_workspace(self.layout, plan_id)
        ensure_private_directory_chain(self.layout.evidence, workspace.root)
        release_layout = DeploymentReleaseLayout(self.new_release)
        atomic_write(
            release_layout.resolved_environment,
            render_env(self.production_environment),
            mode=0o600,
        )
        install_override = production_bindings_override(topology=load_release_topology(self.new_release),
            exposure=ProductionEdgeExposure.from_environment(self.production_environment, self.new_policy.policy.acl))
        atomic_write(
            release_layout.production_compose_override,
            install_override,
            mode=0o600,
        )
        expected_environment_digest = self.plan["inputs"].get("production_resolved_env_digest")
        verify_registered_release_environment(
            self.new_release,
            allowed_digests={expected_environment_digest},
        )
        try:
            # 首装 readiness 只要求外部材料；实例 PG 凭据与治理密钥在确认后的存储初始化中生成。
            host_file_contract_preflight(
                self.production_environment,
                secret_bindings=tuple(
                    binding for binding in DEPLOYMENT_SECRET_BINDINGS
                    if not binding.instance_owned
                ),
            )
            _validate_edge_release_materials(
                self.new_release,
                runner=self.runner,
            )
            rendered = self.runner.run(
                compose_release_args(
                    self.new_release,
                    "config",
                    "--format",
                    "json",
                )
            ).stdout.encode("utf-8")
            _require_empty_target_compose_project(self.new_release, self.runner)
            atomic_write(workspace.rendered_compose, rendered, mode=0o600)
            gateway_role = self.new_policy.policy.compose.gateway_role
            target_gateway_image = self.verified_image_ids.get(gateway_role)
            if (
                not isinstance(target_gateway_image, str)
                or DOCKER_IMAGE_ID_PATTERN.fullmatch(target_gateway_image) is None
            ):
                raise control_error(
                    "GATEWAY_VALIDATION_CONTRACT_INVALID",
                    "gateway image",
                    "首装目标缺少精确 gateway 镜像身份",
                    "核对本计划候选验收冻结的精确镜像 ID 与当前镜像对象",
                )
            _validate_gateway_route_configuration(
                image_reference=target_gateway_image,
                gateway_release=self.new_release,
                policy=self.new_policy,
                environment=self.production_environment,
                workspace=workspace,
                runner=self.runner,
                temporary_owner=self.temporary_owner,
            )
            if dict(_verify_registered_images(self.plan, self.run, self.runner)) != dict(self.verified_image_ids):
                raise control_error(
                    "CANDIDATE_IMAGE_EVIDENCE_DRIFT",
                    "deployment images",
                    "首装 readiness 期间目标镜像 ID 发生变化",
                    "核对本计划候选验收冻结的精确镜像 ID 与当前镜像对象",
                )
            history = install_plan_history_snapshot(self.layout)
            other_plans = tuple(entry for entry in history.entries if entry.plan_id != plan_id)
            if (
                len(other_plans) + 1 != len(history.entries)
                or plan_history_digest(other_plans) != self.plan["inputs"].get("install_plan_history_digest")
            ):
                raise control_error(
                    "INSTALL_PLAN_HISTORY_DRIFT",
                    "install journal",
                    "正式安装前的计划登记已发生变化",
                    "保持已有实例不变，核对受管目录中的计划和任务记录",
                )
            return {
                "resolved_env_digest": expected_environment_digest,
                "compose_digest": sha256_bytes(rendered),
                "production_compose_override_digest": sha256_bytes(install_override),
                "target_edge_validated": True,
                "gateway_image_validated": True,
                "builder_identity_digest": sha256_bytes(canonical_json_bytes(builder_evidence)),
                "storage_revision": 0,
                "storage_phase": "absent",
                "warning_codes": [],
            }
        finally:
            if pending_temporary_container_id(self.run) is None:
                _remove_promotion_preflight_workspace(self.layout, plan_id)

    def _production_preflight_evidence(self) -> dict[str, object]:
        """复核首装所需的镜像、宿主、空存储和 Compose 部署材料。"""

        self.temporary_owner.recover(self.runner)
        return self._install_production_preflight_evidence()

    def _promotion_readiness_receipt(
        self,
        evidence: Mapping[str, object],
        *,
        checked_at: str | None = None,
    ) -> dict[str, object]:
        """把完整预检证据收窄为不含路径、端点和对象 ID 的发布资格回执。

        参数:
            evidence（Mapping[str, object]）表示控制面汇集 target operations、gateway 镜像与宿主状态
                后形成的正式预检证据。
            checked_at（str | None）表示复核既有回执时沿用的检查时间；为空时记录当前 UTC。

        返回:
            dict[str, object]: 绑定计划、候选、空存储的回执。
        """

        phase_evidence = self.run.get("phase_evidence")
        builder_identity_digest = evidence.get("builder_identity_digest")
        candidate_identity = {
            "candidate_evidence": _candidate_evidence_document(
                self.plan,
                self.run,
            ),
            "storage_prepared": (
                phase_evidence.get("storage_prepared") if isinstance(phase_evidence, Mapping) else None
            ),
            "builder_identity_digest": builder_identity_digest,
        }
        warning_codes = evidence.get("warning_codes", [])
        if (
            not isinstance(warning_codes, list)
            or any(not isinstance(code, str) for code in warning_codes)
            or not isinstance(builder_identity_digest, str)
            or SHA256_HEX_PATTERN.fullmatch(builder_identity_digest) is None
        ):
            raise control_error(
                "PROMOTION_READINESS_INVALID",
                "promotion evidence",
                "正式预检的 builder 身份或告警记录无效",
                "核对候选镜像、builder 身份与告警记录",
            )
        receipt = {
            "schema": PROMOTION_READINESS_SCHEMA,
            "status": "ready",
            "deployment_kind": self.deployment_kind,
            "checked_at": checked_at or utc_now(),
            "plan_digest": sha256_bytes(canonical_json_bytes(self.plan)),
            "candidate_digest": sha256_bytes(canonical_json_bytes(candidate_identity)),
            "candidate_verification": _candidate_self_check_projection(self.run, self.plan),
            "storage": {
                "revision": evidence.get("storage_revision"),
                "phase": evidence.get("storage_phase"),
            },
            "warning_codes": sorted(set(warning_codes)),
        }
        return _validate_promotion_readiness_receipt(receipt)

    def prepare_promotion_readiness(self) -> dict[str, object]:
        """在不停止生产服务的前提下生成并持久化正式发布资格。

        返回:
            dict[str, object]: 与当前 plan、candidate 和活动运行态绑定的 readiness 回执。
        """

        evidence = self._production_preflight_evidence()
        receipt = self._promotion_readiness_receipt(evidence)
        self.run["promotion_readiness"] = receipt
        self._persist()
        return receipt

    def rollback_unverifiable_promotion(self) -> None:
        """发布资格失效时在同一应用维护锁内恢复原实例。"""
        with self._application_transition():
            self._rollback_unverifiable_promotion()

    def _rollback_unverifiable_promotion(self) -> None:
        """正式资源已开始变化但发布回执不可验证时，只执行原阶段 inverse。"""

        inflight = self.journal.read().inflight
        current_phase = (
            next(phase for phase in self.phases if phase.name == inflight) if isinstance(inflight, str) else None
        )
        self._undo_incomplete_install(
            current_phase=current_phase,
            failure_status=DeploymentRunStatus.ROLLBACK_FAILED_AFTER_INTERRUPTED_PROMOTE,
        )

    def require_current_promotion_readiness(self) -> None:
        """持锁重跑无停机预检，并拒绝确认后出现的任一证据漂移。"""

        existing = _validate_promotion_readiness_receipt(self.run.get("promotion_readiness"))
        evidence = self._production_preflight_evidence()
        current = self._promotion_readiness_receipt(
            evidence,
            checked_at=str(existing["checked_at"]),
        )
        if current != existing:
            self.run["promotion_readiness"] = {
                **existing,
                "status": "stale",
            }
            self._persist()
            raise control_error(
                "PROMOTION_READINESS_DRIFT",
                "promotion readiness",
                "正式确认后的活动状态与发布资格回执不再一致",
                "核对当前运行态与原发布资格回执，恢复可核验的冻结证据后沿本计划接续",
            )
        self._prepared_preflight_evidence = evidence

    def _expected_production_override_digest(self) -> str:
        """返回冻结拓扑的正式覆盖摘要（str）。"""

        return sha256_bytes(production_bindings_override(topology=load_release_topology(self.new_release),
            exposure=ProductionEdgeExposure.from_environment(
                self.production_environment, self.new_policy.policy.acl)))

    def _ensure_install_storage_intent(self) -> tuple[str, str]:
        """在首个正式存储 mutation 前持久绑定 plan 与预期物理身份。

        返回:
            tuple[str, str]: 已写入 journal 并重新验证的 generation/instance 引用。

        异常:
            DeploymentControlError: 非首装调用、既有 intent 漂移或原子 journal 写入失败时抛出；此时
            尚未执行任何正式存储命令。
        """

        if self.run.get("install_storage_intent") is None:
            self.run["install_storage_intent"] = install_storage_intent_document(self.plan)
            self._persist()
        binding = validated_install_storage_intent(self.plan, self.run)
        if binding is None:
            raise AssertionError("首装存储 owner intent 持久化后缺失")
        return binding

    def _phase_preflight_production(self) -> None:
        """登记持锁发布预检证据；首装同时初始化、准备并激活正式空应用 PG 数据库。"""

        evidence = self._prepared_preflight_evidence
        if evidence is None:
            raise control_error(
                "PROMOTION_READINESS_REQUIRED",
                "production preflight",
                "正式阶段没有绑定刚完成的持锁 readiness 复核",
                "核对原发布资格回执与本次持锁预检的绑定证据",
            )
        generation_ref, instance_ref = self._ensure_install_storage_intent()
        instance_root = Path(self.production_environment[deployment_input_specs_by_role()["instance_root"].name])
        operations_image = self.verified_image_ids.get("operations")
        if not isinstance(operations_image, str) or not operations_image:
            raise control_error(
                "PRODUCTION_STORAGE_INPUT_INVALID",
                "install storage",
                "首装缺少已验证 operations 镜像",
                "核对本计划候选验收冻结的 operations 镜像 ID",
            )
        ensure_private_directory_chain(instance_root.parent, instance_root)
        _initialize_production_storage_control(
            release_root=self.new_release,
            instance_root=instance_root,
            operations_image=operations_image,
            runner=self.runner,
            expected_instance=instance_ref,
            expected_generation=generation_ref,
            temporary_owner=self.temporary_owner,
        )
        # 存储已交付实例凭据，准备或发布代次之前必须重新核验全部 Secret 和 TLS 合同。
        host_file_contract_preflight(self.production_environment)
        expected_binding = (generation_ref, instance_ref)
        recovery_phase, revision = install_storage_recovery_state(
            instance_root,
            expected_binding=expected_binding,
        )
        if recovery_phase is _InstallStorageRecoveryPhase.ABSENT:
            raise control_error(
                "PRODUCTION_STORAGE_INITIALIZATION_FAILED",
                "install storage",
                "正式存储初始化返回后仍没有可读取的控制目录",
                "保留实例根并从原 journal 重试初始化",
            )
        if recovery_phase in {_InstallStorageRecoveryPhase.CONTROL_ONLY, _InstallStorageRecoveryPhase.PREPARING}:
            self._production_storage_command(
                StorageGenerationCommand.PREPARE_EMPTY,
                "--expected-revision",
                str(revision),
            )
            recovery_phase, revision = install_storage_recovery_state(
                instance_root,
                expected_binding=expected_binding,
            )
            if recovery_phase is not _InstallStorageRecoveryPhase.PREPARED:
                raise control_error(
                    "STORAGE_EVIDENCE_INVALID",
                    "install storage",
                    "首装正式应用 PG 数据库 prepare 返回后未进入预期 prepared 状态",
                    "保留正式存储并从原 journal 恢复",
                )
        if recovery_phase is _InstallStorageRecoveryPhase.PREPARED:
            self._production_storage_command(
                StorageGenerationCommand.PROMOTE,
                "--expected-revision",
                str(revision),
            )
            recovery_phase, _revision = install_storage_recovery_state(
                instance_root,
                expected_binding=expected_binding,
            )
        if recovery_phase is not _InstallStorageRecoveryPhase.ACTIVE:
            raise control_error(
                "DEPLOYMENT_BASELINE_AMBIGUOUS",
                "install storage",
                "正式存储不是本 plan 冻结并创建的应用 PG 数据库绑定",
                "保留全部存储，不允许其他 plan 接管",
            )
        storage_binding = {
            "schema": INSTALL_STORAGE_BINDING_SCHEMA,
            "generation_ref": generation_ref,
            "instance_ref": instance_ref,
            "preserve_on_failure": True,
        }
        existing_binding = self.run.get("install_storage_binding")
        if existing_binding is not None and existing_binding != storage_binding:
            raise control_error(
                "PROMOTION_JOURNAL_DRIFT",
                "install storage",
                "journal 已绑定另一组首装正式存储",
                "保留全部存储并核对原 journal",
            )
        self.run["install_storage_binding"] = storage_binding
        self._persist()
        self._prepared_preflight_evidence = None
        self.journal.record(evidence)

    def _rollback_preflight_production(self) -> None:
        """清理正式预检短生命周期材料；inactive release env 保留生产投影。"""

        _remove_promotion_preflight_workspace(
            self.layout,
            str(self.plan["plan_id"]),
        )

    def _production_storage_command(
        self,
        command: StorageGenerationCommand,
        *arguments: str,
    ) -> dict[str, Any]:
        """通过正式实例登记的宿主入口执行代次或备份命令。

        参数:
            command（StorageGenerationCommand）表示正式实例允许执行的存储操作。
            arguments（str）表示该操作需要的安全引用、revision 或目录摘要参数。

        返回:
            dict[str, Any]: 受管宿主 CLI 返回并通过调用绑定核验的脱敏 JSON 证据。
        """

        instance_name = deployment_input_specs_by_role()["instance_root"].name
        instance_value = self.production_environment.get(instance_name)
        if not isinstance(instance_value, str) or not instance_value:
            raise control_error(
                "PRODUCTION_STORAGE_INPUT_INVALID",
                "active storage",
                "正式存储命令缺少实例根绑定",
                "保持服务状态并核对冻结 plan/run",
            )
        return _run_storage_command(
            instance=Path(instance_value),
            environment=self.production_environment,
            runner=self.runner,
            command=command,
            arguments=arguments,
        )

    def _phase_prepare_shared_network(self) -> None:
        """确认原容器均已停止，并冻结继续复用的原网络对象。"""

        self._assert_edge_inactive()
        _require_empty_target_compose_project(self.new_release, self.runner)
        self.journal.record({"network_creation_deferred": True})
        return

    def _rollback_verify_shared_network(self) -> None:
        """回退时要求原网络对象仍在且没有新项目端点。"""

        self._assert_edge_inactive()
        return

    def _assert_shared_network_endpoints(
        self,
        expected_endpoints: Mapping[str, ipaddress.IPv4Address],
    ) -> None:
        """按冻结 network ID 核对共享正式网络及运行端点闭集。

        参数:
            expected_endpoints（Mapping[str, ipaddress.IPv4Address]）表示容器 ID 到登记角色地址的精确
                期望映射；空映射表示网络必须没有运行端点。
        """

        install_network = self.run.get("install_network")
        if not isinstance(install_network, Mapping):
            if expected_endpoints:
                raise control_error(
                    "PROMOTION_JOURNAL_DRIFT",
                    "install network",
                    "首装运行端点出现前尚未冻结新网络身份",
                    "保持 edge 关闭并从原 journal 恢复",
                )
            return
        network_evidence = install_network
        release_root = self.new_release
        assert_install_network_state(
            release_root=release_root,
            evidence=network_evidence,
            expected_endpoints=expected_endpoints,
            runner=self.runner,
        )

    def _assert_new_network_endpoints(
        self,
        *,
        include_gateway: bool,
    ) -> None:
        """核对新 release 当前应占用的角色端点。

        参数:
            include_gateway（bool）表示阶段是否要求新 gateway 与 backend 同时连接正式网络。
        """

        topology = load_release_topology(self.new_release)
        backend = backend_runtime_evidence(
            self.new_release,
            self.runner,
        )
        backend_id = backend.get("container_id")
        if not isinstance(backend_id, str):
            raise control_error(
                "NEW_RUNTIME_NETWORK_INVALID",
                topology.backend.compose_service_name,
                "新 backend 缺少可绑定网络端点的精确容器身份",
                "核对 journal 登记的 backend 与 gateway 精确容器 ID",
            )
        expected = {
            backend_id: topology.backend_ipv4_address,
        }
        if include_gateway:
            gateway = gateway_runtime_evidence(
                self.new_release,
                self.runner,
            )
            gateway_id = gateway.get("container_id")
            if (
                gateway.get("present") is not True
                or gateway.get("running") is not True
                or not isinstance(gateway_id, str)
            ):
                raise control_error(
                    "NEW_RUNTIME_NETWORK_INVALID",
                    topology.gateway.compose_service_name,
                    "新 gateway 缺少运行端点的精确容器身份",
                    "核对精确容器端点与冻结网络拓扑的角色地址",
                )
            expected[gateway_id] = topology.gateway_ipv4_address
        self._assert_shared_network_endpoints(expected)
        self._verify_knowledge_backend(self.new_release, backend_id)

    def _require_knowledge_slot_available(self, release_root: Path, *, resume_new_backend: bool = False) -> None:
        """后端启动前要求原 KB 查询槽空闲；未知启动结果续跑仅豁免同身份原后端。"""
        from deploy.control_plane.knowledge_query import (
            load_release_query_binding,
            query_slot_owner_container_id,
            require_query_network_slot,
        )

        binding = load_release_query_binding(DeploymentReleaseLayout(release_root))
        owner = None
        if resume_new_backend:
            policy = load_release_runtime_policy(release_root).policy.compose
            topology = load_release_topology(release_root)
            identifiers = output_identifiers(
                compose_for_release(
                    release_root,
                    self.runner,
                    "ps",
                    "--all",
                    "-q",
                    topology.backend.compose_service_name,
                ).stdout
            )
            owner = query_slot_owner_container_id(
                binding,
                self.runner,
                identifiers,
                candidate=False,
                expected_image_id=self.verified_image_ids[policy.backend_role],
                expected_ai_attachment=(
                    f"{DEPLOYMENT_PROJECT_NAME_POLICY.production(release_root.name)}_{topology.compose_network_name}",
                    str(topology.backend_ipv4_address),
                ),
                expected_labels={
                    COMPOSE_PROJECT_LABEL: (DEPLOYMENT_PROJECT_NAME_POLICY.production(release_root.name)),
                    COMPOSE_SERVICE_LABEL: topology.backend.compose_service_name,
                    "com.docker.compose.project.config_files": ",".join(
                        str(path)
                        for path in policy.files(
                            release_root,
                            override_file=release_root / policy.production_override_file,
                        )
                    ),
                },
            )
        require_query_network_slot(binding, self.runner, candidate=False, owner_container_id=owner)

    def _verify_knowledge_backend(self, release_root: Path, container_id: str) -> None:
        """AI 全网证据之外，单独核 KB 原物理网络与该后端的两个查询附件。"""
        from deploy.control_plane.knowledge_query import load_release_query_binding, verify_query_container_networks

        document = single_inspect_document(self.runner.run(("docker", "container", "inspect", container_id)).stdout)
        verify_query_container_networks(
            load_release_query_binding(DeploymentReleaseLayout(release_root)),
            document,
            self.runner,
            candidate=False,
            running=True,
        )

    def _phase_start_new_backend(self) -> None:
        """仅启动新 backend 并核验已预检的正式 env 与冻结镜像。"""

        topology = load_release_topology(self.new_release)
        from deploy.control_plane.knowledge_query import load_release_query_binding, verify_knowledge_query_binding

        verify_knowledge_query_binding(
            load_release_query_binding(DeploymentReleaseLayout(self.new_release)),
            DeploymentReleaseLayout(self.new_release),
            self.runner,
        )
        self._require_knowledge_slot_available(self.new_release, resume_new_backend=True)
        verify_registered_release_environment(
            self.new_release,
            allowed_digests={
                self.plan["inputs"].get(
                    "production_resolved_env_digest",
                )
            },
        )
        # 外部连接可能在后端启动时立即发起；沿用唯一 ACL/MSS 实现提前准备网络保护。
        _run_edge_runtime(self.new_release, self.new_policy, self.runner, command="acl-apply")
        compose_for_release(
            self.new_release,
            self.runner,
            "up",
            "-d",
            "--no-build",
            "--no-recreate",
            "--wait",
            topology.backend.compose_service_name,
        )
        new_backend = backend_runtime_evidence(
            self.new_release,
            self.runner,
        )
        backend_role = self.new_policy.policy.compose.backend_role
        assert_backend_runtime(
            new_backend,
            expected_image_id=self.verified_image_ids[backend_role],
        )
        self.run["new_backend"] = new_backend
        install_network = capture_install_network_evidence(
            release_root=self.new_release,
            backend=new_backend,
            gateway=gateway_runtime_evidence(
                self.new_release,
                self.runner,
            ),
            runner=self.runner,
        )
        existing_install_network = self.run.get("install_network")
        if existing_install_network is not None and existing_install_network != install_network:
            raise control_error(
                "PROMOTION_JOURNAL_DRIFT",
                "install network",
                "首装正式网络身份与 journal 冻结值不一致",
                "保持 edge 关闭并从原 journal 恢复",
            )
        self.run["install_network"] = install_network
        self._assert_edge_inactive()
        self._assert_registered_new_backend()
        self._assert_new_network_endpoints(include_gateway=False)
        self.journal.record(
            {
                "image_id": self.verified_image_ids[backend_role],
            }
        )

    def _rollback_remove_new_project(self) -> None:
        """移除新项目并清理可重建索引，确认旧后端可按相同持久 Schema 恢复。"""

        removed_ids = output_identifiers(
            compose_for_release(
                self.new_release,
                self.runner,
                "ps",
                "--all",
                "-q",
            ).stdout
        )
        compose_for_release(
            self.new_release,
            self.runner,
            "down",
            "--remove-orphans",
        )
        if compose_for_release(
            self.new_release,
            self.runner,
            "ps",
            "--all",
            "-q",
        ).stdout.strip():
            raise control_error(
                "PROMOTION_INVERSE_FAILED",
                "new compose project",
                "新 Compose 项目仍存在登记容器",
                "保持 gateway 关闭并核对精确项目对象",
            )
        self.run.pop("new_backend", None)
        from deploy.control_plane.knowledge_query import (
            load_release_query_binding,
            require_query_network_containers_absent,
        )

        require_query_network_containers_absent(
            load_release_query_binding(DeploymentReleaseLayout(self.new_release)),
            self.runner,
            removed_ids,
        )
        install_network = self.run.get("install_network")
        network_id = install_network.get("network_id") if isinstance(install_network, Mapping) else None
        if isinstance(network_id, str):
            inspected = self.runner.run(
                ("docker", "network", "inspect", network_id),
                check=False,
            )
            if inspected.returncode == 0:
                raise control_error(
                    "PROMOTION_INVERSE_FAILED",
                    "install network",
                    "首装 Compose 项目删除后仍残留本 plan 创建的网络",
                    "保持 edge 关闭并核对精确项目对象",
                )
        self.run.pop("install_network", None)
        self._assert_edge_inactive()
        self._assert_shared_network_endpoints({})

        _run_edge_runtime(self.new_release, self.new_policy, self.runner, command="acl-remove")

    def _phase_create_new_gateway(self) -> None:
        """创建但不经 systemd 启动新 gateway 容器并冻结身份摘要。"""

        topology = load_release_topology(self.new_release)
        compose_for_release(
            self.new_release,
            self.runner,
            "create",
            "--no-build",
            topology.gateway.compose_service_name,
        )
        gateway = gateway_runtime_evidence(
            self.new_release,
            self.runner,
        )
        gateway_id = gateway.get("container_id")
        expected_image_id = self.verified_image_ids.get(
            self.new_policy.policy.compose.gateway_role,
        )
        if (
            not isinstance(gateway_id, str)
            or not isinstance(expected_image_id, str)
            or not expected_image_id
            or gateway.get("image_id") != expected_image_id
            or gateway.get("running") is not False
        ):
            raise control_error(
                "GATEWAY_CREATE_FAILED",
                topology.gateway.compose_service_name,
                "新 gateway 未绑定冻结镜像或创建后不是停止状态",
                "核对登记 gateway 创建后的停止态与 Compose 运行材料",
            )
        self.run["new_gateway"] = gateway
        self._assert_edge_inactive()
        self._assert_registered_new_backend()
        self._assert_registered_new_gateway(running=False)
        self._assert_new_network_endpoints(include_gateway=False)
        self.journal.record(
            {
                "container_id_digest": sha256_bytes(gateway_id.encode("utf-8")),
                "image_id": expected_image_id,
            }
        )

    def _rollback_remove_new_gateway(self) -> None:
        """按精确 Compose 身份收敛新 gateway 为不存在，缺失视为已完成。"""

        topology = load_release_topology(self.new_release)
        self.runner.run(
            compose_release_args(
                self.new_release,
                "rm",
                "--stop",
                "--force",
                topology.gateway.compose_service_name,
            ),
            check=False,
        )
        if compose_for_release(
            self.new_release,
            self.runner,
            "ps",
            "--all",
            "-q",
            topology.gateway.compose_service_name,
        ).stdout.strip():
            raise control_error(
                "PROMOTION_INVERSE_FAILED",
                topology.gateway.compose_service_name,
                "新 gateway 容器未移除",
                "保持 gateway 关闭并核对精确 Compose 项目",
            )
        self.run.pop("new_gateway", None)
        self._assert_edge_inactive()

    def _phase_install_new_edge(self) -> None:
        """原子安装新边缘材料和 release 指针并复核目标。"""

        _install_edge_release(
            self.new_release,
            runner=self.runner,
        )
        if active_release_path(self.new_policy) != self.new_release:
            raise control_error(
                "EDGE_RELEASE_INSTALL_FAILED",
                "current release",
                "边缘安装后 release 指针未指向新 release",
                "核对边缘安装回执与本计划登记的 release 指针",
            )
        self._assert_edge_inactive()
        self._assert_registered_new_backend()
        self._assert_registered_new_gateway(running=False)
        self._assert_new_network_endpoints(include_gateway=False)
        self.journal.record({"pointer_updated": True})

    def _remove_installed_edge(self) -> None:
        """仅移除本计划的边缘材料并复核指针。"""

        _remove_exact_edge_release(
            self.new_release,
            runner=self.runner,
        )
        if active_release_path(self.new_policy) is not None:
            raise control_error(
                "PROMOTION_INVERSE_FAILED",
                "current release",
                "首装 edge 精确移除后活动指针仍然存在",
                "保留正式存储并核对本 plan 的宿主材料",
            )
        self._assert_install_edge_inactive()
        self._application_binding(remove=True)
        return

    def _phase_start_new_edge(self) -> None:
        """按策略顺序启动新 ACL/gateway 并确认全部活动。"""

        if active_release_path(self.new_policy) != self.new_release:
            raise control_error(
                "EDGE_RELEASE_INSTALL_FAILED",
                "current release",
                "启动新边缘前 release 指针未保持在新 release",
                "核对活动 release 指针与本计划登记的 release",
            )
        commit_point = {
            "schema": "lyraflockDeploymentInstallCommitPoint/v1",
            "plan_sha256": sha256_bytes(canonical_json_bytes(self.plan)),
            "release_id": self.new_release.name,
            "traffic_may_have_started": True,
        }
        existing_commit_point = self.run.get("install_commit_point")
        if existing_commit_point is None:
            self.run["install_commit_point"] = commit_point
            self._persist()
        elif existing_commit_point != commit_point:
            raise control_error(
                "PROMOTION_JOURNAL_DRIFT",
                "install commit point",
                "首装提交点与当前 plan 身份不一致",
                "保留运行态与数据并核对原 journal",
            )
        _start_edge_units(self.new_policy, self.runner)
        expected = {unit: "active" for unit in edge_unit_names(self.new_policy)}
        _assert_unit_activity(self.new_policy, expected, self.runner)
        self._assert_registered_new_backend()
        self.run["new_gateway"] = self._assert_registered_new_gateway(
            running=True,
        )
        self._assert_new_network_endpoints(include_gateway=True)
        # Docker 首次启动会落实 HostConfig 默认值；只冻结已经启动并核对过的实际配置。
        self._application_binding()
        self.journal.record({"units_active": True})

    def _rollback_stop_new_edge(self) -> None:
        """按结果语义停止新 edge；对象已停或缺失时继续原阶段 inverse。"""

        for unit in self.new_policy.policy.systemd.stop_order:
            self.runner.run(("systemctl", "stop", unit), check=False)
        self._assert_edge_inactive()

    def _probe_new_release(self) -> dict[str, str]:
        """探测新正式边缘的 TLS、路由和认证拒绝边界。

        返回:
            dict[str, str]: 不含端点或运行身份的固定边缘通过证据。
        """

        operations_image = self.verified_image_ids.get("operations")
        if not isinstance(operations_image, str):
            raise control_error(
                "PROMOTION_PHASE_EVIDENCE_DRIFT",
                "operations image",
                "正式验收缺少已验证 operations 镜像",
                "核对 journal 中的 operations 镜像 ID 与 gateway 精确容器证据",
            )
        gateway = self._assert_registered_new_gateway(running=True)
        gateway_container_id = gateway.get("container_id")
        if not isinstance(gateway_container_id, str):
            raise control_error(
                "PROMOTION_PHASE_EVIDENCE_DRIFT",
                "gateway container",
                "正式验收缺少精确 gateway 容器身份",
                "核对 journal 中的 operations 镜像 ID 与 gateway 精确容器证据",
            )
        return probe_tls_edge(
            material_release_root=self.new_release,
            operations_image_release_root=self.new_release,
            policy=self.new_policy,
            environment=self.production_environment,
            tls_identity_ipv4s=self.edge_public_identity_ipv4s,
            operations_image=operations_image,
            gateway_container_id=gateway_container_id,
            runner=self.runner,
            temporary_owner=self.temporary_owner,
        )

    def _runtime_log_observation(self) -> dict[str, object]:
        """通过精确新容器 ID 核验 local 驱动并扫描有界关键异常。

        返回:
            dict[str, object]: 日志合同通过标记与普通 error 事件数量。
        """

        backend = self._assert_registered_new_backend()
        gateway = self._assert_registered_new_gateway(running=True)
        image_specs = deployment_image_specs_by_role()
        ordinary_errors = 0
        runtime_by_role = {
            self.new_policy.policy.compose.backend_role: backend,
            self.new_policy.policy.compose.gateway_role: gateway,
        }
        for role in DEPLOYMENT_SERVICE_ROLES:
            runtime = runtime_by_role[role]
            compose_runtime = image_specs[role].compose_runtime
            if compose_runtime is None:
                raise AssertionError(f"长期服务 {role} 缺少 Compose 运行合同")
            expected_logging = compose_runtime.logging.compose_projection()
            container_id = runtime.get("container_id")
            if not isinstance(container_id, str):
                raise control_error(
                    "NEW_RUNTIME_LOGGING_INVALID",
                    role,
                    "新服务缺少精确日志容器身份",
                    "核对登记 Compose 项目的精确服务与容器身份",
                )
            inspected = self.runner.run(
                (
                    "docker",
                    "container",
                    "inspect",
                    "--format",
                    "{{json .HostConfig.LogConfig}}",
                    container_id,
                )
            )
            try:
                log_config = json.loads(inspected.stdout)
            except json.JSONDecodeError as exc:
                raise control_error(
                    "NEW_RUNTIME_LOGGING_INVALID",
                    role,
                    "新服务日志配置证据不是 JSON",
                    "核对容器日志驱动与 Compose 冻结的日志轮转合同",
                ) from exc
            if (
                not isinstance(log_config, dict)
                or log_config.get("Type") != expected_logging["driver"]
                or log_config.get("Config") != expected_logging["options"]
            ):
                raise control_error(
                    "NEW_RUNTIME_LOGGING_INVALID",
                    role,
                    "新服务没有应用精确 local 日志轮转合同",
                    "核对并修复 Compose 日志配置与轮转参数",
                )
            logs = self.runner.run(
                (
                    "docker",
                    "logs",
                    "--tail",
                    "1000",
                    "--since",
                    "15m",
                    container_id,
                ),
                check=False,
            )
            if logs.returncode != 0:
                raise control_error(
                    "NEW_RUNTIME_LOGGING_UNAVAILABLE",
                    role,
                    "观察期无法读取新服务的登记日志",
                    "核对 Docker 日志驱动及其可读性",
                )
            log_streams = (logs.stdout, logs.stderr)
            critical_events, ordinary_events = _runtime_log_event_counts(log_streams)
            if critical_events:
                raise control_error(
                    "OBSERVATION_CRITICAL_LOG_EVENT",
                    role,
                    "观察期发现关键错误日志",
                    "从脱敏支持包定位关键错误事件及其失败阶段",
                )
            ordinary_errors += ordinary_events
        if ordinary_errors:
            self._append_operational_warning(OperationalWarningCode.OBSERVATION_ORDINARY_ERRORS_PRESENT)
        return {
            "logging_contract": "ok",
            "ordinary_error_count": ordinary_errors,
        }

    def _new_release_observation(self) -> dict[str, object]:
        """执行一次不依赖文本误判的运行态、TLS 边缘与日志检查。

        返回:
            dict[str, object]: 正式链、日志、重启计数和 systemd 均通过的单次观察证据。
        """

        _assert_unit_activity(
            self.new_policy,
            {unit: "active" for unit in edge_unit_names(self.new_policy)},
            self.runner,
        )
        if active_release_path(self.new_policy) != self.new_release:
            raise control_error(
                "OBSERVATION_RELEASE_POINTER_DRIFT",
                "current release",
                "观察期活动指针不再指向新 release",
                "核对活动指针与本计划登记的 release 身份",
            )
        self._assert_registered_new_backend()
        self._assert_registered_new_gateway(running=True)
        self._assert_new_network_endpoints(include_gateway=True)
        self._application_binding(verify_only=True)
        return {
            "probe": self._probe_new_release(),
            "logs": self._runtime_log_observation(),
            "restart_counts_unchanged": True,
            "systemd_active": True,
        }

    def _phase_accept_new_release(self) -> None:
        """在 45 秒验收窗内完成登记运行态与无凭据边缘验收。"""

        self.journal.record(self._new_release_observation())

    def _verify_new_release_accepted(
        self,
        phase: DeploymentPhaseSpec[PromotionExecutor],
        evidence: Mapping[str, Any],
    ) -> None:
        """复核已接受 release 仍保持相同运行合同。

        参数:
            phase（DeploymentPhaseSpec[PromotionExecutor]）表示 ``new_release_accepted`` 登记阶段。
            evidence（Mapping[str, Any]）表示首次验收持久化的运行态证据。
        """

        if evidence.get("restart_counts_unchanged") is not True:
            raise control_error(
                "PROMOTION_PHASE_EVIDENCE_DRIFT",
                phase.name,
                "新 release 验收证据非法",
                "核对验收回执与登记 backend 的重启次数证据",
            )
        self._new_release_observation()

    def _rollback_accept_new_release(self) -> None:
        """验收阶段自身没有资源；后续 inverse 负责停止新边缘。"""

    def _phase_observe_new_release(self) -> None:
        """在第 5 与第 15 分钟执行完整检查，失败由统一恢复入口按首装提交点处理。"""

        observation_started = self._monotonic()
        checkpoints: list[dict[str, object]] = []
        for checkpoint in self._observation_checkpoint_seconds:
            remaining = checkpoint - (self._monotonic() - observation_started)
            if remaining > 0:
                self._sleep(remaining)
            checkpoints.append(
                {
                    "elapsed_seconds": checkpoint,
                    **self._new_release_observation(),
                }
            )
        self.journal.record(
            {
                "duration_seconds": self._observation_duration_seconds,
                "checkpoints": checkpoints,
                "passed": True,
            }
        )

    def _verify_new_release_observed(
        self,
        phase: DeploymentPhaseSpec[PromotionExecutor],
        evidence: Mapping[str, Any],
    ) -> None:
        """续跑提交前复核观察回执结构并再次检查当前运行态。

        参数:
            phase（DeploymentPhaseSpec[PromotionExecutor]）表示 ``new_release_observed`` 登记阶段。
            evidence（Mapping[str, Any]）表示 5/15 分钟检查点及通过标记的持久回执。
        """

        checkpoints = evidence.get("checkpoints")
        if (
            evidence.get("passed") is not True
            or evidence.get("duration_seconds") != self._observation_duration_seconds
            or not isinstance(checkpoints, list)
            or [item.get("elapsed_seconds") for item in checkpoints if isinstance(item, dict)]
            != list(self._observation_checkpoint_seconds)
        ):
            raise control_error(
                "PROMOTION_PHASE_EVIDENCE_DRIFT",
                phase.name,
                "15 分钟观察回执不完整",
                "核对观察检查点、持续时间与通过标记的持久回执",
            )
        self._new_release_observation()

    def _rollback_observed_new_release(self) -> None:
        """观察阶段不创建资源；恢复动作由原阶段 inverse 继续执行。"""


PROMOTION_PHASES: Final[tuple[DeploymentPhaseSpec[PromotionExecutor], ...]] = linear_phase_registry(
    DeploymentPhaseSpec(
        name="production_preflight_passed",
        action=PromotionExecutor._phase_preflight_production,
        rollback=PromotionExecutor._rollback_preflight_production,
        resume_verifier=PromotionExecutor._verify_production_preflight,
        binds_production_environment=True,
        timeout_seconds=300,
    ),
    DeploymentPhaseSpec(
        name="shared_network_ready",
        action=PromotionExecutor._phase_prepare_shared_network,
        rollback=PromotionExecutor._rollback_verify_shared_network,
        resume_verifier=PromotionExecutor._verify_shared_network_ready,
        resume_verification_domain=DeploymentResumeVerificationDomain.PRODUCTION_RUNTIME,
        timeout_seconds=30,
    ),
    DeploymentPhaseSpec(
        name="new_backend_started",
        action=PromotionExecutor._phase_start_new_backend,
        rollback=PromotionExecutor._rollback_remove_new_project,
        resume_verifier=PromotionExecutor._verify_new_backend_started,
        resume_verification_domain=DeploymentResumeVerificationDomain.PRODUCTION_RUNTIME,
        timeout_seconds=90,
    ),
    DeploymentPhaseSpec(
        name="new_gateway_created",
        action=PromotionExecutor._phase_create_new_gateway,
        rollback=PromotionExecutor._rollback_remove_new_gateway,
        resume_verifier=PromotionExecutor._verify_new_gateway_created,
        resume_verification_domain=DeploymentResumeVerificationDomain.PRODUCTION_RUNTIME,
        timeout_seconds=20,
    ),
    DeploymentPhaseSpec(
        name="new_edge_installed",
        action=PromotionExecutor._phase_install_new_edge,
        rollback=PromotionExecutor._remove_installed_edge,
        resume_verifier=PromotionExecutor._verify_new_edge_installed,
        resume_verification_domain=DeploymentResumeVerificationDomain.PRODUCTION_RUNTIME,
        timeout_seconds=60,
    ),
    DeploymentPhaseSpec(
        name="new_edge_started",
        action=PromotionExecutor._phase_start_new_edge,
        rollback=PromotionExecutor._rollback_stop_new_edge,
        resume_verifier=PromotionExecutor._verify_new_edge_started,
        resume_verification_domain=DeploymentResumeVerificationDomain.PRODUCTION_RUNTIME,
        timeout_seconds=20,
    ),
    DeploymentPhaseSpec(
        name="new_release_accepted",
        action=PromotionExecutor._phase_accept_new_release,
        rollback=PromotionExecutor._rollback_accept_new_release,
        resume_verifier=PromotionExecutor._verify_new_release_accepted,
        resume_verification_domain=DeploymentResumeVerificationDomain.PRODUCTION_RUNTIME,
        timeout_seconds=45,
    ),
    DeploymentPhaseSpec(
        name="new_release_observed",
        action=PromotionExecutor._phase_observe_new_release,
        rollback=PromotionExecutor._rollback_observed_new_release,
        resume_verifier=PromotionExecutor._verify_new_release_observed,
        resume_verification_domain=DeploymentResumeVerificationDomain.PRODUCTION_RUNTIME,
        timeout_seconds=930,
    ),
)

_validate_phase_registries()


def _prepare_promotion_target(
    *,
    plan: Mapping[str, Any],
    layout: DeploymentLayout,
    run: Mapping[str, Any],
    runner: CommandRunner,
) -> _PromotionTargetPreparation:
    """在唯一正式路径内闭合登记候选、镜像、release 与活动绑定。

    参数:
        plan（Mapping[str, Any]）表示已经过内容身份校验的登记计划。
        layout（DeploymentLayout）表示计划所属的受控部署布局。
        run（Mapping[str, Any]）表示与计划身份一致的候选 journal。
        runner（CommandRunner）表示读取 Docker 镜像身份的原始命令边界。

    返回:
        _PromotionTargetPreparation: 已通过生产安全验证的目标 release 内存证据。
    """

    _verify_persisted_candidate_evidence(
        plan,
        layout,
        run,
    )
    verified_image_ids = _verify_registered_images(
        plan,
        run,
        runner,
    )
    release_root = registered_release_root(plan, layout)
    verify_registered_release(plan, release_root)
    profile_path = DeploymentReleaseLayout(release_root).profile_snapshot
    policy = load_release_runtime_policy(release_root)
    topology = load_topology(release_root)
    contract = profile_contract(release_root)
    profile = load_profile(profile_path, contract)
    from deploy.control_plane.knowledge_query import load_release_query_binding

    require_profile_protected_instances(
        profile, knowledge_binding=load_release_query_binding(DeploymentReleaseLayout(release_root)), plan=plan,
    )
    edge_public_identity = require_plan_edge_public_identity(
        profile=profile,
        plan=plan,
        require_host_contract=True,
    )
    instance_root_spec = deployment_input_specs_by_role()["instance_root"]
    instance_root = Path(profile[instance_root_spec.name])
    return _PromotionTargetPreparation(
        verified_image_ids=MappingProxyType(dict(verified_image_ids)),
        release_root=release_root,
        policy=policy,
        topology=topology,
        contract=contract,
        profile=MappingProxyType(dict(profile)),
        edge_public_identity=edge_public_identity,
        instance_root=instance_root,
        active_binding=active_storage_binding(instance_root),
        pointer_release=active_release_path(policy),
    )


def _prepare_promotion_environment(
    *,
    plan: Mapping[str, Any],
    target: _PromotionTargetPreparation,
    storage_generation: str,
) -> Mapping[str, str]:
    """在唯一正式路径内从目标真源和活动存储绑定派生生产环境。

    参数:
        plan（Mapping[str, Any]）表示冻结构建身份和生产环境摘要的登记计划。
        target（_PromotionTargetPreparation）表示已验证目标 release 的配置与拓扑真源。
        storage_generation（str）表示当前唯一活动的存储代次引用。

    返回:
        Mapping[str, str]: 与模板键闭集精确一致的生产运行环境。
    """

    return resolve_environment(
        profile=target.profile,
        source_root=target.release_root,
        contract=target.contract,
        policy=target.policy,
        commit=str(plan["source"]["commit"]),
        build_time=str(plan["build"]["build_time"]),
        recipe_digest=str(plan["build"]["recipe_digest"]),
        image_tag=str(plan["build"]["image_tag"]),
        project_name=DEPLOYMENT_PROJECT_NAME_POLICY.production(
            str(plan["release"]["release_id"]),
        ),
        instance_root=target.instance_root,
        storage_generation=storage_generation,
        candidate_policy=None,
        candidate_allocation=None,
    )


def _execute_registered_promotion(
    plan_path: Path,
    *,
    runner: CommandRunner,
    confirmation_prefix: str | None = None,
    confirmation: str | None = None,
    prepare_only: bool = False,
) -> Mapping[str, Any]:
    """共享登记读取、确认与加锁入口，并进入唯一正式发布实现。

    参数:
        plan_path（Path）表示内容摘要有效的规范登记 plan 路径。
        runner（CommandRunner）表示全部受控外部命令边界。
        confirmation_prefix（str | None）表示正式发布的确认职责前缀；准备模式为空。
        confirmation（str | None）表示与 plan ID 闭合的确认词。
        prepare_only（bool）表示是否仅生成发布资格回执。

    返回:
        Mapping[str, Any]: 发布资格回执或正式发布 run journal。
    """

    required_prefix: str | None = None
    if not prepare_only:
        required_prefix = PROMOTION_CONFIRMATION_PREFIX
        require_confirmation_prefix(
            confirmation_prefix,
            expected=required_prefix,
        )
        if confirmation is not None:
            require_confirmation_text(confirmation)
    plan, layout = load_registered_plan(plan_path)
    status: DeploymentRunStatus | None = None
    confirmation_digest: str | None = None
    if not prepare_only:
        run = load_json_file(
            layout.run_file(str(plan["plan_id"])),
            label="deployment run",
        )
        try:
            status = parse_str_enum(DeploymentRunStatus, run.get("status"))
        except (TypeError, ValueError):
            status = None
        resuming = (
            status is not None
            and status is not DeploymentRunStatus.CANDIDATE_PASSED
            and (
                status.allows_promotion
                or status.allows_install_inverse_recovery(
                    deployment_kind=plan.get("deployment_kind"),
                    install_commit_point=run.get("install_commit_point"),
                )
            )
        )
        if not resuming:
            require_confirmation_text(confirmation)
        if status is DeploymentRunStatus.CANDIDATE_PASSED:
            try:
                _validate_promotion_readiness_receipt(run.get("promotion_readiness"))
            except DeploymentControlError:
                _execute_registered_promotion(
                    plan_path,
                    runner=runner,
                    prepare_only=True,
                )
        if not resuming:
            if required_prefix is None:
                raise AssertionError("正式确认前缀初始化检查失效")
            expected_confirmation = confirmation_word(
                prefix=required_prefix,
                plan_id=plan.get("plan_id"),
            )
            verify_confirmation(expected_confirmation, confirmation)
            confirmation_digest = sha256_bytes(expected_confirmation.encode("utf-8"))
    ensure_control_layout(layout)
    with deployment_lock(layout):
        return _promote_registered_plan_locked(
            plan,
            layout,
            runner=runner,
            prepare_only=prepare_only,
            confirmation_digest=confirmation_digest,
        )


def promote_registered_plan(
    plan_path: Path,
    *,
    runner: CommandRunner,
    confirmation_prefix: str,
    confirmation: str | None = None,
) -> Mapping[str, Any]:
    """核对当前数据库基线及候选证据后正式接管服务。

    参数:
        plan_path（Path）表示 candidate 留存且内容摘要有效的登记 plan。
        runner（CommandRunner）表示 Docker、systemd 和安装原语的唯一命令边界。
        confirmation_prefix（str）表示命令合同登记的正式发布确认职责前缀。
        confirmation（str | None）表示与 plan ID 绑定的精确正式发布确认词。

    返回:
        Mapping[str, Any]: 状态为 ``promoted`` 的发布 run journal。

    异常:
        DeploymentControlError: 候选证据、输入、镜像、结构身份、活动状态或任一发布阶段失败时抛出。
    """

    return _execute_registered_promotion(
        plan_path,
        runner=runner,
        confirmation_prefix=confirmation_prefix,
        confirmation=confirmation,
    )


def prepare_registered_promotion(
    plan_path: Path,
    *,
    runner: CommandRunner,
) -> Mapping[str, Any]:
    """汇集目标镜像、活动运行态与宿主证据，生成无停机发布资格回执。

    参数:
        plan_path（Path）表示已完成隔离 candidate 的登记 plan。
        runner（CommandRunner）表示 Docker、systemd 和只读探针的唯一命令边界。

    返回:
        Mapping[str, Any]: 不含路径、端点、凭据和对象 ID 的 ``lyraflockDeploymentPromotionReadiness/v3``。
    """

    return _execute_registered_promotion(
        plan_path,
        runner=runner,
        prepare_only=True,
    )


def _promote_registered_plan_locked(
    plan: Mapping[str, Any],
    layout: DeploymentLayout,
    *,
    runner: CommandRunner,
    prepare_only: bool = False,
    confirmation_digest: str | None = None,
) -> Mapping[str, Any]:
    """在部署锁内通过唯一安全路径复核证据并执行正式发布。

    参数:
        plan（Mapping[str, Any]）表示确认词绑定且身份有效的登记计划。
        layout（DeploymentLayout）表示当前已持锁的控制目录布局。
        runner（CommandRunner）表示全部受控外部命令边界。
        prepare_only（bool）表示仅生成资格回执，不进入正式阶段图。
        confirmation_digest（str | None）表示首次正式切换确认文本的不可逆摘要；准备模式和续跑为空。

    返回:
        Mapping[str, Any]: 发布资格回执或正式发布 run journal。
    """

    run_path = layout.run_file(str(plan["plan_id"]))
    run = load_json_file(run_path, label="deployment run")
    require_registered_run_identity(run, plan)
    try:
        run_status = parse_str_enum(DeploymentRunStatus, run.get("status"))
    except (TypeError, ValueError) as exc:
        raise control_error(
            "PROMOTION_JOURNAL_DRIFT",
            "deployment run status",
            "run journal 状态不属于中央状态闭集",
            "保持现有服务状态并核对 run journal",
        ) from exc
    if prepare_only and run_status is not DeploymentRunStatus.CANDIDATE_PASSED:
        raise control_error(
            "PROMOTION_READINESS_STATE_INVALID",
            "deployment run",
            "只有 candidate_passed 状态可以生成新的发布资格回执",
            "保持服务状态并核对原 journal",
        )
    if run_status is not DeploymentRunStatus.PROMOTED and plan.get("mode") != "candidate":
        raise control_error(
            "PLAN_CANDIDATE_REQUIRED",
            "deployment plan",
            "正式切换只能消费完成隔离验收的当前 Schema candidate plan",
            "保持当前服务状态并通过 candidate 入口生成、验收和登记计划",
        )
    resume_install_inverse = run_status.allows_install_inverse_recovery(
        deployment_kind=plan.get("deployment_kind"),
        install_commit_point=run.get("install_commit_point"),
    )
    if run_status.allows_promotion or resume_install_inverse or run_status is DeploymentRunStatus.PROMOTED:
        TemporaryContainerOwner(run, lambda: persist_run_document(run_path, run)).recover(runner)
    if run_status.allows_promotion or resume_install_inverse:
        _require_candidate_phase_journal_closure(run, require_terminal=True)
    if run_status in {
        DeploymentRunStatus.PROMOTING,
        DeploymentRunStatus.COMMITTED_NEEDS_ATTENTION,
    } or resume_install_inverse:
        phase_progress(run, PROMOTION_PHASES, promotion=True)
    attempt_changed = (
        ensure_promotion_attempt(run) if run_status.allows_promotion or resume_install_inverse else False
    )
    confirmation_binding = run.get("promotion_confirmation")
    expected_plan_digest = sha256_bytes(canonical_json_bytes(plan))
    if prepare_only:
        if confirmation_digest is not None:
            raise control_error(
                "PROMOTION_CONFIRMATION_INVALID",
                "promotion confirmation",
                "发布资格准备不得登记正式切换确认",
                "仅在执行正式 promote 时提供确认",
            )
    elif run_status is DeploymentRunStatus.CANDIDATE_PASSED:
        if not isinstance(confirmation_digest, str) or SHA256_HEX_PATTERN.fullmatch(confirmation_digest) is None:
            raise control_error(
                "PROMOTION_CONFIRMATION_REQUIRED",
                "promotion confirmation",
                "正式切换前缺少与当前 plan 绑定的确认摘要",
                "重新读取 readiness 摘要并输入当前 PROMOTE 确认词",
            )
        if confirmation_binding is None:
            run["promotion_confirmation"] = {
                "schema": "lyraflockDeploymentPromotionConfirmation/v1",
                "plan_sha256": expected_plan_digest,
                "confirmation_sha256": confirmation_digest,
                "confirmed_at": utc_now(),
            }
            persist_run_document(run_path, run)
        elif (
            not isinstance(confirmation_binding, Mapping)
            or confirmation_binding.get("schema") != "lyraflockDeploymentPromotionConfirmation/v1"
            or confirmation_binding.get("plan_sha256") != expected_plan_digest
            or confirmation_binding.get("confirmation_sha256") != confirmation_digest
            or not isinstance(confirmation_binding.get("confirmed_at"), str)
        ):
            raise control_error(
                "PROMOTION_CONFIRMATION_DRIFT",
                "promotion confirmation",
                "既有正式确认与当前 plan 或确认词摘要不一致",
                "保持当前服务状态并核对原 journal",
            )
    elif run_status is not DeploymentRunStatus.PROMOTED and not (
        isinstance(confirmation_binding, Mapping)
        and confirmation_binding.get("schema") == "lyraflockDeploymentPromotionConfirmation/v1"
        and confirmation_binding.get("plan_sha256") == expected_plan_digest
        and isinstance(confirmation_binding.get("confirmation_sha256"), str)
        and SHA256_HEX_PATTERN.fullmatch(str(confirmation_binding["confirmation_sha256"])) is not None
        and isinstance(confirmation_binding.get("confirmed_at"), str)
    ):
        raise control_error(
            "PROMOTION_CONFIRMATION_DRIFT",
            "promotion confirmation",
            "续跑正式事务缺少与 plan 持久绑定的原确认事实",
            "保持当前运行态并核对原 journal",
        )
    if run_status is DeploymentRunStatus.PROMOTED:
        require_registered_terminal_run(
            run,
            plan,
            expected_status=DeploymentRunStatus.PROMOTED,
        )
        require_index_registration(
            layout,
            plan,
            require_registered=True,
        )
        return run
    if not (run_status.allows_promotion or resume_install_inverse):
        raise control_error(
            "CANDIDATE_EVIDENCE_REQUIRED",
            "deployment run",
            "plan 未处于候选通过或可恢复正式发布状态",
            "先执行 candidate，或按原 run journal 续跑",
        )
    _candidate_self_check_projection(run, plan)
    if attempt_changed:
        persist_run_document(run_path, run)
    require_index_registration(
        layout,
        plan,
        require_registered=True,
    )
    target = _prepare_promotion_target(
        plan=plan,
        layout=layout,
        run=run,
        runner=runner,
    )
    target_schemas = plan.get("schemas")
    if not isinstance(target_schemas, dict):
        raise control_error(
            "PLAN_SCHEMA_IDENTITY_INVALID",
            "storage migration",
            "plan 缺少目标应用 PG 数据库 Schema 身份",
            "使用未修改的登记 plan",
        )
    deployment_kind = plan.get("deployment_kind")
    if deployment_kind != "install":
        raise control_error(
            "DEPLOYMENT_KIND_INVALID",
            "deployment plan",
            "当前 plan 缺少首装类型",
            "使用当前控制面重新生成 plan",
        )
    active_binding = target.active_binding
    pointer_release = target.pointer_release
    expected_binding = install_storage_expected_binding(plan)
    intent_binding = validated_install_storage_intent(plan, run)
    control_present = os.path.lexists(target.instance_root / STORAGE_GENERATION_CONTROL_PATH)
    recovery_phase = _InstallStorageRecoveryPhase.ABSENT
    if control_present:
        if intent_binding is None:
            raise control_error(
                "DEPLOYMENT_BASELINE_AMBIGUOUS",
                "install storage",
                "正式存储已发生变化但当前首装 journal 缺少先行 owner intent",
                "保留该存储，不允许当前或其他 plan 自动接管",
            )
        recovery_phase, _revision = install_storage_recovery_state(
            target.instance_root,
            expected_binding=intent_binding,
        )
    elif intent_binding is not None:
        recovery_phase, _revision = install_storage_recovery_state(
            target.instance_root,
            expected_binding=intent_binding,
        )
    if intent_binding is not None and intent_binding != expected_binding:
        raise AssertionError("owner intent 验证后与 plan 预期身份发生漂移")
    journal_binding = (
        validated_install_storage_binding(
            run,
            expected_binding=expected_binding,
        )
        if intent_binding is not None
        else None
    )
    if intent_binding is None and run.get("install_storage_binding") is not None:
        raise control_error(
            "DEPLOYMENT_BASELINE_AMBIGUOUS",
            "install storage",
            "首装 journal 存在 active binding 但缺少先行 owner intent",
            "保留该存储，不允许当前或其他 plan 自动接管",
        )
    if (
        (recovery_phase is _InstallStorageRecoveryPhase.ACTIVE) != (active_binding == expected_binding)
        or (active_binding is not None and active_binding != expected_binding)
        or (journal_binding is not None and recovery_phase is not _InstallStorageRecoveryPhase.ACTIVE)
    ):
        raise control_error(
            "DEPLOYMENT_BASELINE_AMBIGUOUS",
            "install storage",
            "正式存储状态、活动绑定与当前首装 journal 所有权不一致",
            "保留该存储，不允许当前或其他 plan 自动接管",
        )
    normalized_pointer = Path(os.path.abspath(pointer_release)) if pointer_release is not None else None
    if normalized_pointer not in {
        None,
        Path(os.path.abspath(target.release_root)),
    }:
        raise control_error(
            "DEPLOYMENT_BASELINE_AMBIGUOUS",
            "install release pointer",
            "首装 journal 之外的活动 release 已出现",
            "保持现有对象不动并核对活动指针",
        )
    if run_status is DeploymentRunStatus.CANDIDATE_PASSED and (
        control_present
        or intent_binding is not None
        or journal_binding is not None
        or active_binding is not None
        or pointer_release is not None
    ):
        raise control_error(
            "CANDIDATE_PRODUCTION_BASELINE_DRIFT",
            "install baseline",
            "正式确认前首装缺席基线已发生变化",
            "保持现有对象不动并重新核对 journal",
        )
    if run_status is DeploymentRunStatus.COMMITTED_NEEDS_ATTENTION and (
        recovery_phase is not _InstallStorageRecoveryPhase.ACTIVE or journal_binding is None
    ):
        raise control_error(
            "DEPLOYMENT_BASELINE_AMBIGUOUS",
            "install storage",
            "已提交首装 journal 缺少已激活且耐久绑定的正式存储",
            "保留运行态与数据并核对原 journal 后 fix-forward",
        )
    active_generation, active_instance = expected_binding
    production_environment = _prepare_promotion_environment(
        plan=plan,
        target=target,
        storage_generation=active_generation,
    )
    if sha256_bytes(render_env(production_environment)) != plan["inputs"].get("production_resolved_env_digest"):
        raise control_error(
            "PLAN_INPUT_DRIFT",
            "production resolved env",
            "正式 resolved env 与候选时冻结摘要不一致",
            "保持现有服务，核对原计划冻结的生产环境摘要、活动存储绑定与目标运行材料",
        )
    production_environment_phase = next(
        phase for phase in PROMOTION_PHASES if phase.binds_production_environment
    )
    environment_digests: set[object] = {
        plan["inputs"].get("candidate_resolved_env_digest"),
        plan["inputs"].get("production_resolved_env_digest"),
    }
    progress = phase_progress(run, PROMOTION_PHASES, promotion=True)
    if production_environment_phase.name in progress.completed:
        environment_digests = {plan["inputs"].get("production_resolved_env_digest")}
    verify_registered_release_environment(
        target.release_root,
        allowed_digests=frozenset(environment_digests),
    )
    if run_status is DeploymentRunStatus.CANDIDATE_PASSED and (
        file_state_digest(registered_pointer_path(target.policy)) != plan["inputs"].get("active_release_digest")
        or directory_tree_digest(target.instance_root / STORAGE_GENERATION_CONTROL_PATH)
        != plan["inputs"].get("active_storage_digest")
    ):
        raise control_error(
            "PLAN_INPUT_DRIFT",
            "install baseline",
            "正式确认前首装缺席摘要发生变化",
            "保持现有对象不动并重新生成 plan",
        )

    executor = PromotionExecutor(
        plan=plan,
        layout=layout,
        run=run,
        run_path=run_path,
        new_release=target.release_root,
        new_policy=target.policy,
        production_environment=production_environment,
        edge_public_identity_ipv4s=target.edge_public_identity.public_ipv4s,
        edge_public_identity_root=target.edge_public_identity.path.parent,
        verified_image_ids=target.verified_image_ids,
        runner=runner,
    )
    if prepare_only:
        return executor.prepare_promotion_readiness()
    transition_started = resume_install_inverse or progress.transition_started
    try:
        _validate_promotion_readiness_receipt(run.get("promotion_readiness"))
    except DeploymentControlError as receipt_error:
        if transition_started:
            if executor._validated_install_commit_point() is not None:
                run["status"] = DeploymentRunStatus.COMMITTED_NEEDS_ATTENTION.value
                executor._append_operational_warning(OperationalWarningCode.INSTALL_COMMITTED_NEEDS_ATTENTION)
                persist_run_document(run_path, run)
                raise control_error(
                    "PROMOTION_READINESS_REQUIRED",
                    "promotion readiness",
                    "首装提交后发布资格回执不可验证，运行态与数据已保留",
                    "修复问题后沿同一 plan 执行 fix-forward",
                    human_locations=diagnostic_locations(receipt_error),
                ) from receipt_error
            executor.rollback_unverifiable_promotion()
            raise control_error(
                "PROMOTION_READINESS_REQUIRED",
                "promotion readiness",
                (
                    "首装发布资格回执不可验证，本计划运行对象已撤回"
                ),
                (
                    "保留正式存储，恢复本计划可核验的原发布资格回执后沿同一 plan 接续；不得伪造回执"
                ),
                human_locations=diagnostic_locations(receipt_error),
            ) from receipt_error
        raise
    if not transition_started:
        executor.require_current_promotion_readiness()
    executor.execute()
    _persist_promoted_terminal(run_path, run, plan)
    return run


def _require_empty_target_compose_project(
    release_root: Path,
    runner: CommandRunner,
) -> None:
    """安装前要求目标正式 Compose 项目没有任何既有容器。

    参数:
        release_root（Path）表示已经登记且即将接管的目标 release。
        runner（CommandRunner）表示查询该精确 Compose 项目的执行边界。

    异常:
        DeploymentControlError: 目标项目已有任意运行或停止容器时抛出，避免 ``--no-recreate``
            复用未由当前 journal 创建的对象。
    """

    existing = output_identifiers(
        compose_for_release(
            release_root,
            runner,
            "ps",
            "--all",
            "--quiet",
        ).stdout
    )
    if existing:
        raise control_error(
            "TARGET_COMPOSE_PROJECT_NOT_EMPTY",
            "target compose project",
            "目标正式 Compose 项目在切换前已存在未登记容器",
            "不改变现有服务；按精确项目核对并移除漂移对象后重跑 preflight",
        )


def backend_runtime_evidence(
    release_root: Path,
    runner: CommandRunner,
) -> dict[str, object]:
    """读取一个 release 精确 Compose 项目的唯一 backend 运行身份。

    参数:
        release_root（Path）表示需要查询的已登记 release 根。
        runner（CommandRunner）表示执行 Compose ps 与 Docker inspect 的命令边界。

    返回:
        dict[str, object]: 容器 ID、镜像 ID、运行、健康和重启次数的精确证据。

    异常:
        DeploymentControlError: backend 不存在或容器 inspect 结构不完整时抛出。
    """

    instance_id = registered_instance_id(release_root)
    topology = load_release_topology(release_root)
    identifiers = output_identifiers(
        compose_for_release(
            release_root,
            runner,
            "ps",
            "--all",
            "-q",
            topology.backend.compose_service_name,
        ).stdout
    )
    if len(identifiers) != 1:
        raise control_error(
            "BACKEND_RUNTIME_EVIDENCE_MISSING",
            topology.backend.compose_service_name,
            "登记 release 没有唯一 backend 容器",
            "停止事务并核对该 release 的 Compose 项目",
        )
    try:
        evidence = inspect_service_container_runtime(
            identifiers[0],
            RuntimeServiceRole.BACKEND,
            runner,
            expected_instance_id=instance_id,
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise control_error(
            "BACKEND_RUNTIME_EVIDENCE_INVALID",
            topology.backend.compose_service_name,
            "backend 容器证据结构不完整",
            "停止事务并检查 Docker Engine",
        ) from exc
    return evidence


def _valid_backend_runtime_evidence(
    evidence: Mapping[str, object],
) -> bool:
    """判断 backend 证据是否完整绑定容器、镜像、健康与重启次数。

    参数:
        evidence（Mapping[str, object]）表示待判断的 backend journal 或 Docker 运行投影。

    返回:
        bool: 键闭集、容器身份、镜像、运行态、健康态和非负重启次数全部有效时为真，否则为假。
    """

    restart_count = evidence.get("restart_count")
    return (
        set(evidence)
        == {
            "container_id",
            "image_id",
            "running",
            "health",
            "restart_count",
        }
        and isinstance(evidence.get("container_id"), str)
        and SHA256_HEX_PATTERN.fullmatch(str(evidence["container_id"])) is not None
        and isinstance(evidence.get("image_id"), str)
        and bool(evidence["image_id"])
        and isinstance(evidence.get("running"), bool)
        and isinstance(evidence.get("health"), str)
        and bool(evidence["health"])
        and isinstance(restart_count, int)
        and not isinstance(restart_count, bool)
        and restart_count >= 0
    )


def _assert_unit_activity(
    policy: EdgeRuntimePolicyDocument,
    expected: Mapping[str, str],
    runner: CommandRunner,
) -> None:
    """按活动/非活动语义核对全部边缘 unit。

    参数:
        policy（EdgeRuntimePolicyDocument）表示提供 unit 闭集的运行策略。
        expected（Mapping[str, str]）表示事务阶段要求的 unit 活动状态。
        runner（CommandRunner）表示执行 systemctl 状态查询的命令边界。

    异常:
        DeploymentControlError: 预期状态不是稳定活动/非活动，任一 unit 仍处于过渡态，或活动状态不符时抛出。
    """

    actual = unit_states(policy, runner)
    for unit in edge_unit_names(policy):
        if (
            expected.get(unit) not in {"active", "inactive"}
            or actual.get(unit) not in {"active", "inactive", "failed"}
            or (actual.get(unit) == "active") != (expected.get(unit) == "active")
        ):
            raise control_error(
                "SYSTEMD_STATE_RESTORE_FAILED",
                unit,
                "边缘 unit 活跃状态与当前阶段要求不一致",
                "核对登记 unit 的 systemd 活动状态与当前阶段要求",
            )


def _start_edge_units(policy: EdgeRuntimePolicyDocument, runner: CommandRunner) -> None:
    """按类型化生命周期顺序启动策略登记 unit。

    参数:
        policy（EdgeRuntimePolicyDocument）表示提供生命周期 unit 身份的运行策略。
        runner（CommandRunner）表示执行 systemctl start 的命令边界。
    """

    for unit in policy.policy.systemd.start_order:
        runner.run(("systemctl", "start", unit))


def _run_edge_install_primitive(
    release_root: Path,
    *,
    command: edge_install.EdgeInstallCommand,
    runner: CommandRunner,
) -> None:
    """只从本计划的登记目录加载并执行边缘安装器。

    参数:
        release_root（Path）表示提供登记解释器、策略、运行源码和发布指针内容的 release。
        command（edge_install.EdgeInstallCommand）表示安装原语登记的操作。
        runner（CommandRunner）表示执行 Python 模块安装命令的边界。
    """

    material_policy = load_release_runtime_policy(release_root).policy
    operator_executable = material_policy.systemd.operator_executable
    runner.run(
        (
            RegisteredPythonExecutable(str(registered_management_python(release_root))),
            "-m",
            edge_install.__name__,
            "--policy",
            str(
                release_input_path(
                    release_root,
                    "runtime_policy_digest",
                )
            ),
            "--release-root",
            str(release_root),
            "--operator-executable",
            str(operator_executable),
            command.value,
        ),
        cwd=release_root,
        env=isolated_host_python_environment(import_root=release_root),
    )


def _validate_edge_release_materials(
    release_root: Path,
    *,
    runner: CommandRunner,
) -> None:
    """安装前核对本计划的冻结材料、解释器和实例入口。

    参数:
        release_root（Path）表示提供待验证边缘材料的 release。
        runner（CommandRunner）表示执行只读材料验证命令的边界。
    """

    _run_edge_install_primitive(
        release_root,
        command=edge_install.EdgeInstallCommand.VALIDATE_MATERIALS,
        runner=runner,
    )


def _install_edge_release(
    release_root: Path,
    *,
    runner: CommandRunner,
) -> None:
    """用事务冻结安装器按材料 release 的入口、策略和运行源码原子安装。

    参数:
        release_root（Path）表示提供待安装边缘材料的 release。
        runner（CommandRunner）表示执行安装命令的边界。
    """

    _run_edge_install_primitive(
        release_root,
        command=edge_install.EdgeInstallCommand.INSTALL,
        runner=runner,
    )


def _remove_exact_edge_release(
    release_root: Path,
    *,
    runner: CommandRunner,
) -> None:
    """仅在宿主材料仍精确属于该 release 时执行首装 edge inverse。"""

    _run_edge_install_primitive(
        release_root,
        command=edge_install.EdgeInstallCommand.REMOVE_EXACT,
        runner=runner,
    )
