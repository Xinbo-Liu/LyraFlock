"""验证宿主 launcher 因候选锁不合格而拒绝启动、绑定记录时效与自包含制品。"""

from __future__ import annotations

import copy
import io
import json
import os
import subprocess
import sys
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from textwrap import dedent

import pytest

from agent_contracts.deployment.runtime_layout import HOST_PYTHON312_EXECUTABLE_PATH, TASK_MODEL_CONFIGURATION_PATH
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from deploy.knowledge_base import kbctl_launch_artifact as artifact_builder
from deploy.knowledge_base.host_python_archive import source_import_plan_v1
from deploy.knowledge_base.kbctl_launch_artifact import (
    KBCTL_LAUNCH_TARGET,
    build_kbctl_launch_install_artifact_v1,
)
from knowledge_base import composition
from knowledge_base.adapters.build import build_wake as _build_wake
from knowledge_base.adapters.execution import linux_launcher as linux_launcher_adapter
from knowledge_base.adapters.execution import linux_launcher_proofs
from knowledge_base.adapters.execution.deployment_paths import PRODUCTION_DEPLOYMENT_PATHS_V1, DeploymentPathsV1
from knowledge_base.adapters.execution.linux_launcher import (
    PosixInvocationScopedTaskBrokerFactoryV1,
)
from knowledge_base.adapters.execution.linux_launcher_proofs import (
    CandidateLockedLauncherProofsV1,
    CandidateLockedOneShotProducerRegistryV1,
    _artifact_image_digest_input_v1,
    _canonical_digest_v1,
    _launcher_digest_input_v1,
)
from knowledge_base.adapters.execution.linux_task_engine import (
    PosixDockerOneShotHostTaskEngineV1,
)
from knowledge_base.adapters.execution.one_shot_docker_drivers import (
    registered_one_shot_docker_drivers_v1,
)
from knowledge_base.adapters.governance.binding_record_verifier import (
    RegisteredBindingProofV1,
    RootRuntimeBindingRecordVerifierV1,
)
from knowledge_base.application.control.kbctl_runtime import parse_kbctl_invocation_v1
from knowledge_base.application.control.local_launcher import (
    build_local_command_plan_from_invocation_v1,
    build_local_command_plan_v1,
)
from knowledge_base.cli import linux_launcher as linux_launcher_cli
from knowledge_base.cli.linux_launcher import (
    host_launcher_bootstrap_main_v1 as host_launcher_main,
)
from knowledge_base.composition import (
    build_linux_local_launcher_v1,
)
from knowledge_base.domain.execution.execution_output import (
    AccessPublicationHintV1,
    KbctlExecutionEnvelopeV1,
    LauncherExecutionResultV1,
)
from knowledge_base.domain.execution.local_launcher import (
    LauncherTerminationRequestedV1,
    LocalCommandFamilyV1,
    LocalCommandPlanV1,
    LocalLauncherFailure,
    ManagementFollowUpV1,
    OneShotDirectTaskTypeV1,
)
from knowledge_base.domain.foundation.version import (
    KnowledgeContractBaselineV1,
    selected_knowledge_base_contract_version_v1,
)
from knowledge_base.domain.governance.control import (
    AdministrativeProcessingKindV1,
)
from knowledge_base.domain.governance.outbox import OutboxTaskTypeV1
from knowledge_base.ports.content_task_broker_host import CONTENT_TASK_BROKER_EXEC_SELECTOR_V1
from knowledge_base.ports.local_launcher import (
    AuthenticatedLocalCallerV1,
    LocalCallerSourceV1,
    OneShotProducerProfileV1,
)
from scripts.common.candidate_wheel import CandidateWheel
from tests.repository_test_support import REPOSITORY_ROOT
from tests.unit.host_runtime.knowledge_base.execution._deployment_paths_test_support import isolated_paths
from tests.unit.knowledge_base._version_test_support import (
    FOREIGN_DOCUMENT_VERSION,
    GENERIC_DOCUMENT_VERSION,
    make_knowledge_contract_baseline,
)

__all__ = ["isolated_paths"]

ROOT = REPOSITORY_ROOT
_CANDIDATE_LOCK = ROOT / "docs/knowledge_base/contract/candidate-lock.json"
_SHA_A = "sha256:" + "a" * 64
_SHA_B = "sha256:" + "b" * 64
_SHA_D = "sha256:" + "d" * 64
_NOW = datetime(2026, 8, 30, 8, 0, tzinfo=UTC)
_GENERIC_BASELINE = make_knowledge_contract_baseline(_SHA_A, _SHA_B)


def test_zipapp_main_enters_caller_bootstrap_before_full_composition() -> None:
    """制品入口只加载轻量分流器，普通命令与 broker 再各自延迟组合。"""

    source = artifact_builder._MAIN_SOURCE  # noqa: SLF001
    assert b"cli.linux_launcher import host_zipapp_main_v1" in source
    assert b"knowledge_base.composition" not in source


def test_host_artifact_dependency_discovery_uses_imports_and_package_parents() -> None:
    """新中立模块和延迟导入随声明进入制品；类型专用和外部库不扩张安装边界。"""
    source = {
        "pyproject.toml": (ROOT / "pyproject.toml").read_bytes(),
        "knowledge_base/__init__.py": b'"""package"""',
        "knowledge_base/entry.py": (
            b"from typing import TYPE_CHECKING\n"
            b"if TYPE_CHECKING:\n from knowledge_base.unused import Unused\n"
            b"class Loaded:\n from agent_contracts.deployment import paths\n"
            b"from host_filesystem.identity import VALUE\n"
            b"def deferred():\n import knowledge_base.optional_runtime\n import json\n"
            b"try:\n import knowledge_base.primary\n"
            b"except ImportError:\n import knowledge_base.fallback\n"
            b"match 1:\n case 1:\n  import knowledge_base.matched\n"
        ),
        "agent_contracts/__init__.py": b'"""package"""',
        "agent_contracts/deployment.py": b"import knowledge_base.shadowed_module\n",
        "agent_contracts/deployment/__init__.py": b'"""package"""',
        "agent_contracts/deployment/paths.py": b"from .detail import VALUE\n",
        "agent_contracts/deployment/detail.py": b"VALUE = 1\n",
        "knowledge_base/optional_runtime.py": b"from agent_contracts.deployment.detail import VALUE\n",
        "knowledge_base/primary.py": b"VALUE = 1\n",
        "knowledge_base/fallback.py": b"VALUE = 1\n",
        "knowledge_base/matched.py": b"VALUE = 1\n",
        "host_filesystem/__init__.py": b'"""package"""',
        "host_filesystem/identity.py": b"VALUE = 1\n",
    }

    def read(relative: str) -> bytes:
        if relative not in source:
            raise artifact_builder._ReleaseSourceNotFoundV1(relative)
        return source[relative]

    members = dict(artifact_builder._read_module_closure_v1(
        read, ("knowledge_base.entry",),
    ))
    assert set(members) == set(source) - {"pyproject.toml", "agent_contracts/deployment.py"}
    original_entry = source["knowledge_base/entry.py"]
    for forbidden in (b"import deploy.knowledge_base\n", b"from business_workbench import api\n"):
        for container in (b"try:\n pass\nexcept ImportError:\n %s", b"match 1:\n case 1:\n  %s"):
            source["knowledge_base/entry.py"] = original_entry + container % forbidden
            with pytest.raises(ValueError, match="越界仓库包"):
                artifact_builder._read_module_closure_v1(read, ("knowledge_base.entry",))
    for missing in (b"try:\n pass\nexcept ImportError:\n import knowledge_base.missing\n",
                    b"match 1:\n case 1:\n  import knowledge_base.missing\n"):
        source["knowledge_base/entry.py"] = original_entry + missing
        with pytest.raises(ValueError, match="宿主入口依赖不存在"):
            artifact_builder._read_module_closure_v1(read, ("knowledge_base.entry",))
    source["knowledge_base/entry.py"] = original_entry
    # 父模块的导入文本没有变化，依赖成员被移除仍须在当前读取器上失败，不能沿用上次闭包。
    dependency = source.pop("knowledge_base/optional_runtime.py")
    try:
        with pytest.raises(ValueError, match="宿主入口依赖不存在"):
            artifact_builder._read_module_closure_v1(read, ("knowledge_base.entry",))
    finally:
        source["knowledge_base/optional_runtime.py"] = dependency
    source["agent_contracts/deployment/paths.py"] = b"from .missing import VALUE\n"
    with pytest.raises(ValueError, match="宿主入口依赖不存在"):
        artifact_builder._read_module_closure_v1(read, ("knowledge_base.entry",))


def test_host_import_plan_preserves_runtime_branch_and_deferred_import_order() -> None:
    """类型分支只排除 body；异常组、模式分支和异步延迟定义仍按源码顺序进入闭包。"""
    source = b"""
import knowledge_base.first
if TYPE_CHECKING:
    import knowledge_base.type_only
elif enabled:
    from .branch import VALUE
else:
    import knowledge_base.alternative
if typing.TYPE_CHECKING:
    import knowledge_base.attribute_type_only
else:
    class Deferred:
        async def load(self):
            async with resource():
                import knowledge_base.context
            async for item in items:
                import knowledge_base.loop
            else:
                import knowledge_base.loop_else
if __name__ == "__main__":
    import knowledge_base.script_only
else:
    import knowledge_base.module_only
try:
    import knowledge_base.attempt
except* ValueError:
    import knowledge_base.exception_group
else:
    import knowledge_base.success
finally:
    import knowledge_base.cleanup
match subject:
    case {"value": value} if value:
        import knowledge_base.matched
    case _:
        import knowledge_base.default
import knowledge_base.last
"""
    plan = source_import_plan_v1(
        "knowledge_base.entry", "knowledge_base/entry.py", source,
    )
    required = tuple(name for imports, _optional in plan for name in imports)
    assert required == (
        "knowledge_base.first", "knowledge_base.branch", "knowledge_base.alternative",
        "knowledge_base.context", "knowledge_base.loop", "knowledge_base.loop_else",
        "knowledge_base.module_only",
        "knowledge_base.attempt", "knowledge_base.exception_group", "knowledge_base.success",
        "knowledge_base.cleanup", "knowledge_base.matched", "knowledge_base.default", "knowledge_base.last",
    )
    assert tuple(name for _required, imports in plan for name in imports) == ("knowledge_base.branch.VALUE",)


def test_host_import_plan_rechecks_source_package_and_archive_path() -> None:
    """复用导入文本不能混淆模块归属或包入口；新源码及语法错误仍使用本次归档路径。"""
    source = b"from . import sibling\n"
    expected = ((("knowledge_base",), ("knowledge_base.sibling",)),)
    for _ in range(2):
        assert source_import_plan_v1(
            "knowledge_base.entry", "knowledge_base/entry.py", source,
        ) == expected
    assert source_import_plan_v1("agent_contracts.entry", "agent_contracts/entry.py", source) == (
        (("agent_contracts",), ("agent_contracts.sibling",)),
    )
    assert source_import_plan_v1(
        "knowledge_base.entry", "knowledge_base/entry/__init__.py", source,
    ) == ((("knowledge_base.entry",), ("knowledge_base.entry.sibling",)),)
    assert source_import_plan_v1(
        "knowledge_base.entry", "knowledge_base/entry.py", b"import knowledge_base.changed\n",
    ) == ((("knowledge_base.changed",), ()),)
    for relative in ("knowledge_base/first.py", "knowledge_base/second.py"):
        with pytest.raises(SyntaxError) as failure:
            source_import_plan_v1("knowledge_base.entry", relative, b"from . import\n")
        assert failure.value.filename == relative


@pytest.mark.platform_linux
@pytest.mark.skipif(sys.platform != "linux", reason="宿主制品入口绑定 Linux posix 解释器模块")
def test_deploy_artifact_actually_starts_isolated_on_linux(
    tmp_path: Path, real_kbctl_launcher_artifact: artifact_builder.KbctlLaunchInstallArtifactV1,
) -> None:
    """隔离 zipapp 的普通拒绝与唯一 broker 分流都必须可真实导入。"""

    artifact = real_kbctl_launcher_artifact
    assert artifact.content.splitlines()[0] == (
        f"#!{HOST_PYTHON312_EXECUTABLE_PATH} -IBSXpycache_prefix=/dev/null".encode("ascii")
    )
    executable = tmp_path / "kbctl-launch.pyz"
    executable.write_bytes(artifact.content)
    forbidden_path = str(tmp_path / "caller-request.json")
    completed = subprocess.run(
        (sys.executable, "-IBSXpycache_prefix=/dev/null", str(executable), "--request-file", forbidden_path),
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="strict",
        timeout=15,
    )

    assert completed.returncode == 78
    assert completed.stdout == ""
    assert json.loads(completed.stderr.splitlines()[0]) == {"failure_code": "launcher_contract_invalid"}
    assert "ModuleNotFoundError" not in completed.stderr
    assert forbidden_path not in completed.stderr

    broker = subprocess.run(
        (sys.executable, "-IBSXpycache_prefix=/dev/null", str(executable), CONTENT_TASK_BROKER_EXEC_SELECTOR_V1),
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="strict",
        timeout=15,
    )
    assert broker.returncode == 78
    assert broker.stdout == ""
    broker_failure = json.loads(broker.stderr.splitlines()[0])["failure_code"]
    assert broker_failure.startswith("content_task_broker_")
    assert "ModuleNotFoundError" not in broker.stderr


def test_host_diagnostic_does_not_disclose_exception_message(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """启动失败保留退出码和固定回执；附加定位不输出原因中的正文或凭据。"""
    def unavailable(_arguments: tuple[str, ...], **_kwargs: object) -> int:
        try:
            raise OSError(13, "sensitive-content-must-stay-private")
        except OSError as cause:
            raise LocalLauncherFailure("launcher_contract_invalid") from cause

    monkeypatch.setattr(linux_launcher_cli, "_authenticated_launcher_bootstrap_v1", unavailable)
    assert host_launcher_main(()) == 78
    captured = capsys.readouterr()
    failure, diagnostic = map(json.loads, captured.err.splitlines())
    assert failure == {"failure_code": "launcher_contract_invalid"}
    assert [item["exception_type"] for item in diagnostic["causes"]] == ["LocalLauncherFailure", "PermissionError"]
    assert diagnostic["causes"][1]["errno"] == 13
    assert "private" not in captured.err
    assert captured.out == ""


def test_deploy_artifact_constructs_direct_engine_and_default_inbox_resolver_isolated(
    tmp_path: Path, real_kbctl_launcher_artifact: artifact_builder.KbctlLaunchInstallArtifactV1,
) -> None:
    """自包含制品实际执行引擎与视觉回执路径，不借宿主包补齐依赖。"""

    executable = tmp_path / "kbctl-launch.pyz"
    executable.write_bytes(real_kbctl_launcher_artifact.content)
    script = "\n".join(
        (
            "import json, sys",
            "sys.path.insert(0, sys.argv[1])",
            "from knowledge_base.adapters.execution.linux_task_engine import PosixDockerOneShotHostTaskEngineV1",
            "from knowledge_base.adapters.filesystem.evaluation_verification import (",
            "    require_host_evaluation_calibration_v1)",
            "from knowledge_base.domain.foundation.version import KnowledgeContractBaselineV1",
            f"digest_a = {_SHA_A!r}",
            f"digest_b = {_SHA_B!r}",
            "engine = PosixDockerOneShotHostTaskEngineV1(",
            f"    launcher_invocation_ref={'018f0a12-3456-7abc-8123-456789abcdef'!r},",
            f"    version_baseline=KnowledgeContractBaselineV1({GENERIC_DOCUMENT_VERSION!r}, digest_a, digest_b),",
            "    project_image_reference='example.invalid/lyraflock-kb/project@' + digest_a,",
            "    project_image_manifest_digest=digest_a,",
            ")",
            "result = {'resolver': callable(engine._import_package_ref_resolver),",
            "          'calibration': callable(require_host_evaluation_calibration_v1)}",
        )
    )
    script += dedent('''

        from dataclasses import asdict
        from agent_contracts.foundation.strict_json import dumps_canonical_json, loads_strict_json
        from agent_contracts.foundation.visual_index import VisualReading, VisualText
        reading = VisualReading(complete=True, blocks=(VisualText(
            method="ocr", model_ref="fixture", revision=1, deployment="a" * 64,
            text="原文", bbox=(0, 0, 1, 1)),))
        wire = dumps_canonical_json(asdict(reading))
        restored = VisualReading.from_object(loads_strict_json(wire))
        assert restored == reading and restored.blocks[0].bbox == (0, 0, 1, 1)
        assert VisualReading.from_object({}) == VisualReading()
        try:
            VisualReading.from_object({"complete": True, "blocks": []})
        except ValueError:
            pass
        else:
            raise AssertionError("accepted complete visual reading without blocks")
        assert "pydantic" not in sys.modules
        result["visual"] = True
        print(json.dumps(result))
    ''')
    completed = subprocess.run(
        (sys.executable, "-I", "-B", "-S", "-c", script, str(executable)),
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="strict",
        timeout=15,
    )

    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout) == {"resolver": True, "calibration": True, "visual": True}
    assert completed.stderr == ""


def test_authenticated_bootstrap_reuses_one_parsed_host_plan(monkeypatch: pytest.MonkeyPatch) -> None:
    """第二阶段认证完成后，同一 argv 只能形成一次宿主计划。"""

    arguments = ("internal", "database-migrate")
    caller = AuthenticatedLocalCallerV1(
        source_code=LocalCallerSourceV1.DIRECT_ROOT,
        caller_uid=0,
        caller_gid=0,
        identity_code="verified_direct_root_exact_environment",
        facts_digest=_SHA_A,
    )
    parse_calls: list[tuple[str, ...]] = []
    executed_plans: list[LocalCommandPlanV1] = []

    def build_plan(selected_arguments: tuple[str, ...]) -> LocalCommandPlanV1:
        parse_calls.append(selected_arguments)
        return build_local_command_plan_v1(selected_arguments)

    class Authenticator:
        def authenticate_or_exec(self, **_kwargs: object) -> AuthenticatedLocalCallerV1:
            return caller

    def execute(plan: LocalCommandPlanV1, *,
                authenticated_caller: AuthenticatedLocalCallerV1,
                termination_control: object) -> LauncherExecutionResultV1:
        assert authenticated_caller is caller
        assert termination_control is not None
        executed_plans.append(plan)
        return LauncherExecutionResultV1(0, KbctlExecutionEnvelopeV1(
            "018f0a12-3456-7abc-8123-456789abcdef", plan.invocation_digest, "",
        ))

    monkeypatch.setattr(linux_launcher_cli, "build_local_command_plan_v1", build_plan)
    monkeypatch.setattr(composition, "run_host_launcher_plan_v1", execute)

    exit_code = linux_launcher_cli.host_launcher_bootstrap_main_v1(
        arguments,
        authenticator=Authenticator(),
    )

    assert exit_code == 0
    assert parse_calls == [arguments]
    assert len(executed_plans) == 1
    assert executed_plans[0].arguments == arguments


@pytest.mark.parametrize("stage,cleanup_failed", (("authentication", False), ("execution", False), ("execution", True)))
def test_bootstrap_termination_closes_before_restoring_handlers(
    stage: str, cleanup_failed: bool, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """实际入口在恢复信号前裁决真实清理失败或停止，不执行成功 follow-up。"""
    import signal

    previous = signal.getsignal(signal.SIGTERM)
    caller = AuthenticatedLocalCallerV1(
        source_code=LocalCallerSourceV1.DIRECT_ROOT, caller_uid=0, caller_gid=0,
        identity_code="verified_direct_root_exact_environment", facts_digest=_SHA_A,
    )
    calls: list[str] = []

    class Authenticator:
        def authenticate_or_exec(self, **_kwargs: object) -> AuthenticatedLocalCallerV1:
            calls.append("authenticated")
            if stage == "authentication":
                signal.raise_signal(signal.SIGTERM)
                raise AssertionError("停止请求必须在认证重执行前交付")
            return caller

    def execute(_plan: LocalCommandPlanV1, *, authenticated_caller: object, termination_control: object) -> None:
        from typing import cast

        from knowledge_base.ports.local_launcher import LauncherTerminationControlPort

        assert authenticated_caller is caller
        # 故障注入替身：执行入口保留真实 termination control，仅收窄本例动态参数类型。
        control = cast(LauncherTerminationControlPort, termination_control)
        with control.protect():
            signal.raise_signal(signal.SIGTERM)
            calls.append("resource-closed")
            if cleanup_failed:
                raise LocalLauncherFailure("launcher_cleanup_failed")
        control.checkpoint()

    monkeypatch.setattr(composition, "run_host_launcher_plan_v1", execute)
    monkeypatch.setattr(linux_launcher_cli, "_follow_up_tasks_v1", lambda *_a, **_k: calls.append("follow-up"))
    code = host_launcher_main(("internal", "database-migrate"), authenticator=Authenticator())
    assert code == (78 if cleanup_failed else 128 + signal.SIGTERM)
    diagnostic = capsys.readouterr().err
    assert ("launcher_cleanup_failed" in diagnostic) is cleanup_failed
    assert calls == (["authenticated"] if stage == "authentication" else ["authenticated", "resource-closed"])
    assert signal.getsignal(signal.SIGTERM) is previous


@pytest.mark.parametrize("stage", ("enter", "exit"))
def test_launcher_resource_context_closes_on_first_stop(stage: str) -> None:
    """等待时可停止、首次退出信号可延期，原上下文在停止交接后恰好关闭一次。"""
    import signal
    from contextlib import contextmanager

    from knowledge_base.adapters.execution.launcher_termination import hold_launcher_termination_v1
    from knowledge_base.application.control.local_launcher import hold_launcher_resource_v1

    events: list[str] = []

    @contextmanager
    def resource() -> Iterator[None]:
        try:
            if stage == "enter":
                signal.raise_signal(signal.SIGTERM)
            yield
        finally:
            if stage == "exit":
                signal.raise_signal(signal.SIGTERM)
            events.append("closed")

    with (hold_launcher_termination_v1() as control, pytest.raises(LauncherTerminationRequestedV1),
          hold_launcher_resource_v1(resource(), control)):
        events.append("body")
    assert events == (["closed"] if stage == "enter" else ["body", "closed"])


def test_confirmed_task_service_starts_after_composition_releases_control_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """调用真实宿主组合边界，后续服务启动必须发生在原控制槽退出后。"""
    events: list[str] = []
    caller = AuthenticatedLocalCallerV1(
        source_code=LocalCallerSourceV1.DIRECT_ROOT, caller_uid=0, caller_gid=0,
        identity_code="verified_direct_root_exact_environment", facts_digest=_SHA_A,
    )

    class Authenticator:
        def authenticate_or_exec(self, **_kwargs: object) -> AuthenticatedLocalCallerV1:
            return caller

    @contextmanager
    def slot(_paths: DeploymentPathsV1, _plan: LocalCommandPlanV1) -> Iterator[None]:
        events.append("slot-acquire")
        yield
        events.append("slot-release")

    class Launcher:
        def execute_plan(self, plan: LocalCommandPlanV1) -> LauncherExecutionResultV1:
            events.append("launcher")
            return LauncherExecutionResultV1(0, KbctlExecutionEnvelopeV1(
                "018f0a12-3456-7abc-8123-456789abcdef", plan.invocation_digest, "",
                (OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH,), AccessPublicationHintV1.REQUIRED,
                ("018f0a12-3456-7abc-8123-456789abcdef",),
            ))

    def wake(task_type: OutboxTaskTypeV1, **_kwargs: object) -> None:
        assert task_type is OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH and events[-1] == "slot-release"
        events.append("wake")

    def build_wake(follow_up: ManagementFollowUpV1, **_kwargs: object) -> None:
        assert follow_up.operation_ref == "018f0a12-3456-7abc-8123-456789abcdef"
        assert follow_up.processing_kind is AdministrativeProcessingKindV1.BUILD
        assert events[-1] == "wake"
        events.append("build-wake")

    monkeypatch.setattr(linux_launcher_adapter, "hold_control_container_slot_v1", slot)
    monkeypatch.setattr(linux_launcher_adapter, "start_task_followup_v1", wake)
    monkeypatch.setattr(linux_launcher_adapter, "start_processing_followup_v1", build_wake)
    monkeypatch.setattr(composition, "build_linux_local_launcher_v1", lambda **_kwargs: Launcher())
    monkeypatch.setattr(linux_launcher_cli, "_recover_build_wakes_after_deletion_v1", lambda *_a, **_k: None)
    assert host_launcher_main(
        ("internal", "run-due", "--task-set", "deletion", "--reconcile-result-unknown"),
        authenticator=Authenticator(),
    ) == 0
    assert events == ["slot-acquire", "launcher", "slot-release", "wake", "build-wake"]


def test_deletion_bootstrap_recovers_build_wakes_even_when_due_fails(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """无关 deletion 故障不阻断独立唤醒扫描，扫描失败也不吞原错误。"""

    caller = AuthenticatedLocalCallerV1(
        source_code=LocalCallerSourceV1.DIRECT_ROOT, caller_uid=0, caller_gid=0,
        identity_code="verified_direct_root_exact_environment", facts_digest=_SHA_A,
    )

    class Authenticator:
        def authenticate_or_exec(self, **_kwargs: object) -> AuthenticatedLocalCallerV1:
            return caller

    def failed_due(
        _plan: LocalCommandPlanV1, *, authenticated_caller: AuthenticatedLocalCallerV1,
        termination_control: object,
    ) -> int:
        assert authenticated_caller is caller
        assert termination_control is not None
        raise LocalLauncherFailure("launcher_runtime_failed")

    scans: list[str] = []

    def failed_scan(_plan: LocalCommandPlanV1, *, deployment_paths: DeploymentPathsV1) -> None:
        assert deployment_paths is PRODUCTION_DEPLOYMENT_PATHS_V1
        scans.append("attempted")
        raise LocalLauncherFailure("management_followup_unavailable")

    monkeypatch.setattr(composition, "run_host_launcher_plan_v1", failed_due)
    monkeypatch.setattr(linux_launcher_cli, "_recover_build_wakes_after_deletion_v1", failed_scan)
    result = host_launcher_main(
        ("internal", "run-due", "--task-set", "deletion", "--reconcile-result-unknown"),
        authenticator=Authenticator(),
    )
    assert result == 78 and scans == ["attempted"]
    assert "launcher_runtime_failed" in capsys.readouterr().err


def test_bootstrap_renders_caller_denial_before_opening_deployment_root(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """未通过宿主身份认证时只返回稳定失败 JSON 响应体，不开部署根或进入组合。"""

    class DeniedAuthenticator:
        def authenticate_or_exec(self, **_kwargs: object) -> AuthenticatedLocalCallerV1:
            raise LocalLauncherFailure("caller_not_permitted")

    def unexpected_dependency(**_kwargs: object) -> None:
        pytest.fail("调用方拒绝后不应打开部署根或进入组合")

    monkeypatch.setattr(linux_launcher_cli, "bind_isolated_deployment_paths_v1", unexpected_dependency)
    monkeypatch.setattr(composition, "run_host_launcher_plan_v1", unexpected_dependency)

    from tests.unit.deployment._instance_test_support import WORKBENCH_RESOURCES

    exit_code = host_launcher_main(
        ("operation", "status", "--operation-ref", "018f0a12-3456-7abc-8123-456789abcdef"),
        authenticator=DeniedAuthenticator(),
        instance_resources=WORKBENCH_RESOURCES.to_json_object(),
        approved_test_root="/tmp/lyraflock-kb-followup",
        run_ref="018f0a12-3456-7abc-8123-456789abcdef",
    )

    captured = capsys.readouterr()
    assert exit_code == 78
    assert captured.out == ""
    assert json.loads(captured.err) == {"failure_code": "caller_not_permitted"}


@pytest.mark.skipif(os.name != "posix", reason="生产宿主装配只接受 POSIX 绝对路径")
def test_production_host_composition_injects_real_invocation_broker_and_engine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """生产 builder 零参数绑定真实组件；候选文件由仓库合同注入，无须预装宿主。"""

    from knowledge_base.adapters.execution import storage_capacity
    from knowledge_base.domain.execution.storage_capacity import StorageCapacityProfileV1

    monkeypatch.setattr(storage_capacity, "read_installed_capacity_profile_v1",
                        lambda _paths: StorageCapacityProfileV1.PRODUCTION)

    candidate_bytes = _test_candidate_bytes()
    monkeypatch.setattr(
        linux_launcher_proofs, "read_trusted_root_regular_v1", lambda *_args, **_kwargs: candidate_bytes,
    )
    launcher = build_linux_local_launcher_v1()
    factory = launcher._broker_factory
    assert isinstance(factory, PosixInvocationScopedTaskBrokerFactoryV1)
    baseline = _current_candidate_baseline(candidate_bytes)
    engine = factory._engine_factory(
        "018f0a12-3456-7abc-8123-456789abcdef",
        baseline,
        "example.invalid/lyraflock-kb/project@" + _SHA_A,
        _SHA_A,
        None,
    )
    assert isinstance(engine, PosixDockerOneShotHostTaskEngineV1)


def _test_candidate_bytes() -> bytes:
    """读取固定合同候选锁，避免测试另造版本生成链。"""

    return _CANDIDATE_LOCK.read_bytes()


def _current_candidate_baseline(
    candidate_bytes: bytes,
    *,
    candidate_lock_digest: str | None = None,
    version_manifest_digest: str = _SHA_B,
) -> KnowledgeContractBaselineV1:
    """把真实候选字节绑定到生产选择的当前合同版本。"""

    from knowledge_base.domain.build.build_reuse import file_index_inputs_digest

    return make_knowledge_contract_baseline(
        candidate_lock_digest or "sha256:" + sha256(candidate_bytes).hexdigest(),
        version_manifest_digest,
        document_version=selected_knowledge_base_contract_version_v1(),
        vector_profile_digest=file_index_inputs_digest(_candidate_document()),
    )


def _candidate_document() -> dict[str, object]:
    """解析内存测试候选，只为候选字段读取测试提供材料。"""

    value = json.loads(_test_candidate_bytes())
    assert isinstance(value, dict)
    return value


def _binding(document: dict[str, object], binding_id: str) -> dict[str, object]:
    """从测试候选文档读取一项 binding 对象。"""

    bindings = document["derived_bindings"]
    assert isinstance(bindings, dict)
    selected = bindings[binding_id]
    assert isinstance(selected, dict)
    return selected


def test_resolved_input_digests_cover_only_each_frozen_binding_digest_input() -> None:
    """无关字段不改变摘要；登记输入或指针目标变化必须改变摘要。"""

    original = _candidate_document()
    launcher_binding = _binding(original, "knowledge-local-command-launcher")
    image_binding = _binding(original, "knowledge-project-service-image-digest")
    launcher_digest = _canonical_digest_v1(_launcher_digest_input_v1(original, launcher_binding))
    image_digest = _canonical_digest_v1(_artifact_image_digest_input_v1(original, image_binding))

    unrelated = copy.deepcopy(original)
    unrelated["reviewed_at"] = "2099-01-01T00:00:00Z"
    assert launcher_digest == _canonical_digest_v1(
        _launcher_digest_input_v1(
            unrelated,
            _binding(unrelated, "knowledge-local-command-launcher"),
        )
    )
    assert image_digest == _canonical_digest_v1(
        _artifact_image_digest_input_v1(
            unrelated,
            _binding(unrelated, "knowledge-project-service-image-digest"),
        )
    )

    launcher_mismatch = copy.deepcopy(original)
    target = launcher_mismatch["target_platform"]
    assert isinstance(target, dict)
    target["python"] = "3.12.11"
    assert launcher_digest != _canonical_digest_v1(
        _launcher_digest_input_v1(
            launcher_mismatch,
            _binding(launcher_mismatch, "knowledge-local-command-launcher"),
        )
    )

    image_mismatch = copy.deepcopy(original)
    image_build = _binding(image_mismatch, "knowledge-project-service-image-digest")["build_inputs"]
    assert isinstance(image_build, dict)
    image_build["containerfile_path"] = "deploy/knowledge_base/Other.Dockerfile"
    assert image_digest != _canonical_digest_v1(
        _artifact_image_digest_input_v1(
            image_mismatch,
            _binding(image_mismatch, "knowledge-project-service-image-digest"),
        )
    )


@pytest.mark.parametrize("identity_mismatch", ("candidate_digest", "document_version"))
def test_candidate_bound_proofs_reject_baseline_identity_mismatch(
    identity_mismatch: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """候选原始字节、摘要与版本三者必须同属一份已验证基线。"""

    candidate_bytes = _test_candidate_bytes()
    baseline = make_knowledge_contract_baseline(
        _SHA_A if identity_mismatch == "candidate_digest" else "sha256:" + sha256(candidate_bytes).hexdigest(),
        _SHA_B,
        document_version=(
            FOREIGN_DOCUMENT_VERSION
            if identity_mismatch == "document_version"
            else selected_knowledge_base_contract_version_v1()
        ),
    )
    monkeypatch.setattr(
        linux_launcher_proofs,
        "read_trusted_root_regular_v1",
        lambda *_args, **_kwargs: candidate_bytes,
    )

    with pytest.raises(LocalLauncherFailure) as captured:
        CandidateLockedLauncherProofsV1().prove_project_image(baseline, _NOW)

    assert captured.value.failure_code == "launcher_binding_unavailable"


@pytest.mark.parametrize("constant", (b"NaN", b"Infinity", b"-Infinity"))
def test_candidate_decoder_rejects_nonstandard_numeric_constants_before_probe(
    constant: bytes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """候选解码必须在调用独立 probe 前拒绝 JSON 规范外数字。"""

    candidate_bytes = _test_candidate_bytes()
    changed = candidate_bytes[:-1] + b',"nonstandard_number":' + constant + b"}"
    baseline = _current_candidate_baseline(changed)
    monkeypatch.setattr(
        linux_launcher_proofs,
        "read_trusted_root_regular_v1",
        lambda *_args, **_kwargs: changed,
    )

    def forbidden_probe(_request: bytes) -> tuple[bytes, str]:
        pytest.fail("非标准数字不得到达 probe")

    with pytest.raises(LocalLauncherFailure, match="launcher_binding_unavailable"):
        CandidateLockedLauncherProofsV1(probe_runner=forbidden_probe).prove_launcher(baseline, _NOW)


@pytest.mark.parametrize(
    ("binding_id", "procedure_id", "proof_method"),
    [
        (
            "knowledge-project-service-image-digest",
            "bind:knowledge-project-service-image-digest:v1",
            "prove_project_image",
        ),
        (
            "docling-worker-image-digest",
            "bind:docling-worker-image-digest:v1",
            "prove_parser_image",
        ),
    ],
)
def test_artifact_image_proof_adopts_exact_typed_probe_result(
    binding_id: str,
    procedure_id: str,
    proof_method: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """项目与解析器镜像 proof 都必须来自固定 runner 的规范身份及完整 evidence。"""

    candidate_bytes = _test_candidate_bytes()
    document = json.loads(candidate_bytes)
    baseline = _current_candidate_baseline(candidate_bytes)
    image_binding = document["derived_bindings"][binding_id]
    evidence = {
        field: "c" * 40 if field == "source_commit" else _SHA_A for field in image_binding["required_evidence_fields"]
    }
    observed_requests: list[dict[str, object]] = []

    def probe_runner(request: bytes) -> tuple[bytes, str]:
        parsed = json.loads(request)
        observed_requests.append(parsed)
        result: dict[str, object] = {
            "schema_version": 1,
            "procedure_id": parsed["procedure_id"],
            "frozen_input_digest": parsed["frozen_input_digest"],
            "provider_entrypoint_sha256": _SHA_A,
            "source_commit": "c" * 40,
            "runner_artifact_digest": _SHA_B,
            "procedure_result": evidence,
        }
        result["inventory_digest"] = "sha256:" + sha256(canonical_json_bytes_v1(result)).hexdigest()
        return canonical_json_bytes_v1(result), _SHA_A

    monkeypatch.setattr(
        linux_launcher_proofs,
        "read_trusted_root_regular_v1",
        lambda *_args, **_kwargs: candidate_bytes,
    )

    proofs = CandidateLockedLauncherProofsV1(probe_runner=probe_runner)
    proof = getattr(proofs, proof_method)(baseline, _NOW)

    assert observed_requests == [
        {
            "frozen_input_digest": proof.resolved_input_digest,
            "procedure_id": procedure_id,
            "verification_scope": "runtime",
        }
    ]
    assert proof.evidence == evidence
    assert proof.validation_record_ttl_seconds is None


def test_launcher_proofs_share_only_the_same_instance_baseline_candidate_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同次组合只启动一个 probe；镜像结果一次消费，换时刻、完整基线或实例不能沿用。"""

    candidate_bytes = _test_candidate_bytes()
    document = json.loads(candidate_bytes)
    baseline = _current_candidate_baseline(candidate_bytes)
    changed_manifest_baseline = _current_candidate_baseline(
        candidate_bytes,
        version_manifest_digest=_SHA_A,
    )
    read_calls: list[Path] = []
    probe_calls: list[bytes] = []

    def read_candidate(path: Path, **_kwargs: object) -> bytes:
        read_calls.append(path)
        return candidate_bytes

    def single_result(request: bytes) -> tuple[bytes, str]:
        parsed = json.loads(request)
        procedure_id = parsed["procedure_id"]
        binding_id = {
            "bind:knowledge-local-command-launcher:v1": "knowledge-local-command-launcher",
            "bind:knowledge-project-service-image-digest:v1": "knowledge-project-service-image-digest",
            "bind:docling-worker-image-digest:v1": "docling-worker-image-digest",
        }[procedure_id]
        binding = document["derived_bindings"][binding_id]
        evidence = {
            field: (_SHA_A if field.endswith(("digest", "_sha256")) else "c" * 40 if field == "source_commit" else True)
            for field in binding["required_evidence_fields"]
        }
        result: dict[str, object] = {
            "schema_version": 1,
            "procedure_id": procedure_id,
            "frozen_input_digest": parsed["frozen_input_digest"],
            "provider_entrypoint_sha256": _SHA_A,
            "source_commit": "c" * 40,
            "runner_artifact_digest": _SHA_B,
            "procedure_result": evidence,
        }
        result["inventory_digest"] = "sha256:" + sha256(canonical_json_bytes_v1(result)).hexdigest()
        return canonical_json_bytes_v1(result), _SHA_A

    def probe_runner(request: bytes) -> tuple[bytes, str]:
        probe_calls.append(request)
        parsed = json.loads(request)
        if "requests" not in parsed:
            return single_result(request)
        return canonical_json_bytes_v1({
            "results": [json.loads(single_result(canonical_json_bytes_v1(item))[0]) for item in parsed["requests"]],
        }), _SHA_A

    monkeypatch.setattr(linux_launcher_proofs, "read_trusted_root_regular_v1", read_candidate)

    proofs = CandidateLockedLauncherProofsV1(probe_runner=probe_runner)
    proofs.prove_launcher(baseline, _NOW)
    proofs.prove_project_image(baseline, _NOW)
    assert len(probe_calls) == 1
    proofs.prove_project_image(baseline, _NOW)
    assert len(probe_calls) == 2
    proofs.prove_launcher(baseline, _NOW)
    proofs.prove_project_image(baseline, _NOW + timedelta(seconds=1))
    assert len(probe_calls) == 4
    proofs.prove_parser_image(baseline, _NOW)
    assert len(read_calls) == 1

    proofs.prove_project_image(changed_manifest_baseline, _NOW)
    assert len(read_calls) == 2

    CandidateLockedLauncherProofsV1(probe_runner=probe_runner).prove_project_image(baseline, _NOW)
    assert len(read_calls) == 3


@pytest.mark.parametrize(
    ("arguments", "task_types", "exit_code", "expected_calls"),
    [
        (("space.close.v1",), (), 0, 0),
        (("source.revoke.v1",), (OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH,), 78, 0),
        (("space.register.v1",), (OutboxTaskTypeV1.QDRANT_CONTROL,), 0, 1),
        (("internal", "run-due", "--task-set", "qdrant-control", "--reconcile-result-unknown"),
         (OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH, OutboxTaskTypeV1.DELETION), 0, 2),
        (("internal", "access-change-publish-due"), (OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH,), 0, 0),
    ],
)
def test_access_followup_is_fixed_nonrecursive_and_preserves_original_result(
    arguments: tuple[str, ...],
    task_types: tuple[OutboxTaskTypeV1, ...],
    exit_code: int,
    expected_calls: int,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """仅数据库阳性类型决定固定服务，零待办不唤醒；调度失败不覆盖原业务结果。"""
    administrative = arguments[0] != "internal"
    family = (
        LocalCommandFamilyV1.ADMINISTRATIVE_STATE_CHANGE
        if administrative
        else LocalCommandFamilyV1.INTERNAL_MAINTENANCE
        if arguments[1] == "run-due"
        else LocalCommandFamilyV1.INTERNAL_BACKUP_CONTROL
    )
    if administrative:
        plan = LocalCommandPlanV1(arguments, family, b"{}", b"{}")
    else:
        invocation = parse_kbctl_invocation_v1(arguments)
        plan = build_local_command_plan_from_invocation_v1(invocation, arguments=arguments)
    calls: list[OutboxTaskTypeV1] = []

    def unavailable_followup(task_type: OutboxTaskTypeV1, **_kwargs: object) -> None:
        calls.append(task_type)
        raise LocalLauncherFailure("management_followup_unavailable")

    monkeypatch.setattr(linux_launcher_adapter, "start_task_followup_v1", unavailable_followup)
    hint = AccessPublicationHintV1.REQUIRED if OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH in task_types else (
        AccessPublicationHintV1.NONE
    )
    envelope = KbctlExecutionEnvelopeV1("018f0a12-3456-7abc-8123-456789abcdef", plan.invocation_digest,
                                        "{}\r\n", task_types, hint) if exit_code == 0 else None
    linux_launcher_cli._follow_up_tasks_v1(plan, result=LauncherExecutionResultV1(exit_code, envelope))  # noqa: SLF001
    assert len(calls) == expected_calls
    captured = capsys.readouterr()
    assert captured.out == ""
    assert ("task_followup_unavailable" in captured.err) == bool(expected_calls)


@pytest.mark.parametrize("already_observed", (False, True))
def test_completed_build_wakes_original_maintenance_once(
    already_observed: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """工作器晚于控制观察完成时补齐撤权唤醒，同轮已有提示时去重，未派发回读不空唤醒。"""
    operation_ref = "018f0a12-3456-7abc-8123-456789abcdef"
    plan = build_local_command_plan_v1((
        "internal", "process-knowledge-version-build", "--operation-ref", operation_ref,
    ))
    calls: list[OutboxTaskTypeV1] = []
    monkeypatch.setattr(linux_launcher_adapter, "start_task_followup_v1",
                        lambda task_type, **_kwargs: calls.append(task_type))
    task_types = (OutboxTaskTypeV1.QDRANT_CONTROL,) if already_observed else ()
    envelope = KbctlExecutionEnvelopeV1(operation_ref, plan.invocation_digest, "{}\n", task_types)
    linux_launcher_cli._follow_up_tasks_v1(  # noqa: SLF001
        plan, result=LauncherExecutionResultV1(0, envelope, operation_ref),
    )
    assert calls == [OutboxTaskTypeV1.QDRANT_CONTROL]
    calls.clear()
    linux_launcher_cli._follow_up_tasks_v1(plan, result=LauncherExecutionResultV1(0, envelope))  # noqa: SLF001
    assert calls == list(task_types)
    with pytest.raises(LocalLauncherFailure, match="launcher_execution_output_invalid"):
        linux_launcher_cli._follow_up_tasks_v1(  # noqa: SLF001
            plan, result=LauncherExecutionResultV1(0, envelope, "018f0a12-3457-7abc-8123-456789abcdef"),
        )
    assert calls == list(task_types)


@pytest.mark.parametrize(
    ("arguments", "expected_kind"),
    (
        (
            (
                "import_package.accept.v1",
                "--operation-ref", "018f0a12-3456-7abc-8123-456789abcdef",
                "--space-ref", "018f0a12-3458-7abc-8123-456789abcdef",
                "--expected-access-revision", "1",
                "--manifest-digest", _SHA_A,
            ),
            AdministrativeProcessingKindV1.IMPORT,
        ),
        (
            (
                "knowledge_version.build.v1",
                "--operation-ref", "018f0a12-3456-7abc-8123-456789abcdef",
                "--space-ref", "018f0a12-3458-7abc-8123-456789abcdef",
                "--expected-access-revision", "1",
                "--build-scope", "space",
                "--review-source", "018f0a12-3460-7abc-8123-456789abcdef:none",
            ),
            AdministrativeProcessingKindV1.BUILD,
        ),
    ),
)
def test_import_build_followup_uses_typed_plan_without_reparsing_request(
    arguments: tuple[str, ...],
    expected_kind: AdministrativeProcessingKindV1,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """导入按原 DTO 唤醒；构建只消费数据库后续事实，不能从受理计划提前启动。"""

    plan = build_local_command_plan_v1(arguments)
    expected = ManagementFollowUpV1("018f0a12-3456-7abc-8123-456789abcdef", expected_kind)
    assert plan.management_follow_up == expected

    calls: list[ManagementFollowUpV1] = []

    def unavailable_followup(follow_up: ManagementFollowUpV1, **_kwargs: object) -> None:
        calls.append(follow_up)
        raise LocalLauncherFailure("management_followup_unavailable")

    monkeypatch.setattr(linux_launcher_adapter, "start_processing_followup_v1", unavailable_followup)
    linux_launcher_cli._follow_up_import_v1(plan, exit_code=0)  # noqa: SLF001
    assert calls == ([expected] if expected_kind is AdministrativeProcessingKindV1.IMPORT else [])
    captured = capsys.readouterr()
    assert captured.out == ""
    assert ("management_followup_unavailable" in captured.err) is (
        expected_kind is AdministrativeProcessingKindV1.IMPORT
    )

    calls.clear()
    linux_launcher_cli._follow_up_import_v1(plan, exit_code=78)  # noqa: SLF001
    assert calls == []


def test_deletion_timer_recovers_build_wakes_after_control_slot_released(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """现有 deletion 定时入口消费持久标记；启动被合并时标记不被 ACK。"""


    plan = build_local_command_plan_v1(
        ("internal", "run-due", "--task-set", "deletion", "--reconcile-result-unknown")
    )
    seen: list[DeploymentPathsV1] = []

    def recover(_start: object, *, deployment_paths: DeploymentPathsV1) -> tuple[str, ...]:
        seen.append(deployment_paths)
        return ()

    monkeypatch.setattr(_build_wake, "recover_build_wake_markers_v1", recover)
    linux_launcher_cli._recover_build_wakes_after_deletion_v1(plan)  # noqa: SLF001
    assert seen == [PRODUCTION_DEPLOYMENT_PATHS_V1]

    monkeypatch.setattr(_build_wake, "recover_build_wake_markers_v1", lambda *_args, **_kwargs: ("wake-failed",))
    with pytest.raises(LocalLauncherFailure, match="management_followup_unavailable"):
        linux_launcher_cli._recover_build_wakes_after_deletion_v1(plan)  # noqa: SLF001


@pytest.mark.parametrize("isolated", [False, True])
def test_current_verified_baseline_resolves_profile_from_bound_candidate(
    monkeypatch: pytest.MonkeyPatch,
    isolated_paths: DeploymentPathsV1,
    isolated: bool,
) -> None:
    """实际候选贯通安装与任务规格；隔离模型端点必须保留为只读挂载。"""

    candidate_bytes = _test_candidate_bytes()
    baseline = _current_candidate_baseline(candidate_bytes)
    monkeypatch.setattr(
        linux_launcher_proofs,
        "read_trusted_root_regular_v1",
        lambda *_args, **_kwargs: candidate_bytes,
    )

    profile = CandidateLockedOneShotProducerRegistryV1().resolve(
        OutboxTaskTypeV1.QDRANT_CONTROL,
        baseline=baseline,
    )
    direct = CandidateLockedOneShotProducerRegistryV1().resolve(
        OneShotDirectTaskTypeV1.IMPORT_BUILD_WORKER,
        baseline=baseline,
    )
    access_change = CandidateLockedOneShotProducerRegistryV1().resolve(
        OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH,
        baseline=baseline,
    )
    paths = isolated_paths if isolated else PRODUCTION_DEPLOYMENT_PATHS_V1
    evaluation = CandidateLockedOneShotProducerRegistryV1(deployment_paths=paths).resolve(
        OutboxTaskTypeV1.RELEASE_EVALUATION, baseline=baseline,
    )

    assert profile.task_type is OutboxTaskTypeV1.QDRANT_CONTROL
    assert profile.maximum_runtime_seconds == 900
    assert profile.locked_profile_canonical_bytes
    assert direct.task_type is OneShotDirectTaskTypeV1.IMPORT_BUILD_WORKER
    assert direct.maximum_runtime_seconds == 691_200
    assert direct.task_result_profile_id == "direct-worker-host-supervision-v1"
    assert access_change.maximum_runtime_seconds == 900
    assert access_change.task_result_profile_id == "access-change-publish"
    assert evaluation.task_result_profile_id == "version-evaluation-execution"
    resolved_evaluation = PosixDockerOneShotHostTaskEngineV1(
        launcher_invocation_ref="018f0a12-3456-7abc-8123-456789abcdef", version_baseline=baseline,
        project_image_reference="example.invalid/lyraflock-kb/project@" + _SHA_A, project_image_manifest_digest=_SHA_A,
        deployment_paths=paths,
    )._profile_resolver.resolve(evaluation)
    assert resolved_evaluation.uid == 10030
    assert resolved_evaluation.evaluation_mount_sources is not None
    assert "/run/lyraflock-kb/evaluation-control" in resolved_evaluation.evaluation_mount_sources
    assert set(resolved_evaluation.read_only_mounts) == set(resolved_evaluation.evaluation_mount_sources)
    model_configuration = str(TASK_MODEL_CONFIGURATION_PATH)
    assert model_configuration in resolved_evaluation.read_only_mounts
    assert resolved_evaluation.evaluation_mount_sources[model_configuration] == str(
        paths.host_path(Path(model_configuration)))
    locked_access = json.loads(access_change.locked_profile_canonical_bytes)
    assert locked_access["task_profile"]["artifact_binding_id"] == "knowledge-project-service-image-digest"
    assert locked_access["runtime_resource_profile"]["memory_limit"] == "4GiB"
    locked_direct = json.loads(direct.locked_profile_canonical_bytes)
    direct_driver = registered_one_shot_docker_drivers_v1()[OneShotDirectTaskTypeV1.IMPORT_BUILD_WORKER]
    assert locked_direct["producer_registry_entry"] == {
        "driver_code": direct_driver.driver_code,
        "absolute_entrypoint_argv": list(direct_driver.entrypoint),
        "allowed_action_codes": sorted(direct_driver.allowed_action_codes),
    }


def test_producer_registry_exposes_only_current_ab_profile_and_reuses_complete_baseline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """只允许当前 Qdrant producer；换完整基线或实例必须重读候选。"""

    candidate_bytes = _test_candidate_bytes()
    baseline = _current_candidate_baseline(candidate_bytes)
    changed_manifest_baseline = _current_candidate_baseline(
        candidate_bytes,
        version_manifest_digest=_SHA_A,
    )
    read_calls: list[Path] = []

    def read_candidate(path: Path, **_kwargs: object) -> bytes:
        read_calls.append(path)
        return candidate_bytes

    monkeypatch.setattr(linux_launcher_proofs, "read_trusted_root_regular_v1", read_candidate)
    registry = CandidateLockedOneShotProducerRegistryV1()
    task_type = OutboxTaskTypeV1.QDRANT_CONTROL

    profile = registry.resolve(task_type, baseline=baseline)
    repeated = registry.resolve(task_type, baseline=baseline)

    assert len(read_calls) == 1
    assert isinstance(profile, OneShotProducerProfileV1)
    assert repeated == profile
    assert profile.producer_profile_digest == "sha256:" + sha256(profile.locked_profile_canonical_bytes).hexdigest()
    for unavailable in (OutboxTaskTypeV1.POSTGRES_BACKUP, OutboxTaskTypeV1.QDRANT_SNAPSHOT):
        with pytest.raises(LocalLauncherFailure, match="task_profile_unavailable"):
            registry.resolve(unavailable, baseline=baseline)
    assert len(read_calls) == 1

    changed = registry.resolve(task_type, baseline=changed_manifest_baseline)
    assert len(read_calls) == 2
    assert changed == profile

    isolated = CandidateLockedOneShotProducerRegistryV1().resolve(task_type, baseline=baseline)
    assert len(read_calls) == 3
    assert isolated == profile


def test_binding_record_age_uses_post_probe_clock_for_live_and_content_digest(
    tmp_path: Path,
) -> None:
    """完成时钟负责判断 live TTL，也允许无 TTL 记录在 probe 开始后发布。"""

    baseline = _GENERIC_BASELINE
    binding_id = "synthetic-binding"
    raw_holder: dict[str, bytes] = {}

    def validation_record_bytes(
        proof: RegisteredBindingProofV1,
        *,
        checked_at: datetime,
        schema_version: int = 1,
    ) -> bytes:
        body: dict[str, object] = {
            "schema_version": schema_version,
            "binding_id": binding_id,
            "candidate_lock_digest": baseline.candidate_lock_digest,
            "version_manifest_digest": baseline.version_manifest_digest,
            "resolved_input_digest": proof.resolved_input_digest,
            "procedure_id": proof.procedure_id,
            "verifier_identity_digest": proof.verifier_identity_digest,
            "evidence": proof.evidence,
            "checked_at": checked_at.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            "outcome": "passed",
        }
        body["record_digest"] = "sha256:" + sha256(canonical_json_bytes_v1(body)).hexdigest()
        return canonical_json_bytes_v1(body)

    live_proof = RegisteredBindingProofV1(
        procedure_id="bind:synthetic:v1",
        resolved_input_digest=_SHA_A,
        verifier_identity_digest=_SHA_B,
        evidence={"probe": True},
        validation_record_ttl_seconds=300,
    )
    raw_holder["value"] = validation_record_bytes(
        live_proof,
        checked_at=_NOW.replace(minute=55, hour=7),
    )
    live_verifier = RootRuntimeBindingRecordVerifierV1(
        {binding_id: lambda _baseline, _observed_at: live_proof},
        record_reader=lambda _path: raw_holder["value"],
        binding_record_root=tmp_path,
        clock=lambda: _NOW,
    )
    with pytest.raises(LocalLauncherFailure, match="launcher_binding_unavailable"):
        live_verifier.verify(binding_id, baseline=baseline, observed_at=_NOW)

    content_proof = RegisteredBindingProofV1(
        procedure_id="bind:synthetic:v1",
        resolved_input_digest=_SHA_A,
        verifier_identity_digest=_SHA_B,
        evidence={"probe": True},
        validation_record_ttl_seconds=None,
    )
    raw_holder["value"] = validation_record_bytes(
        content_proof,
        checked_at=_NOW + timedelta(seconds=2),
    )

    content_verifier = RootRuntimeBindingRecordVerifierV1(
        {binding_id: lambda _baseline, _observed_at: content_proof},
        record_reader=lambda _path: raw_holder["value"],
        binding_record_root=tmp_path,
        clock=lambda: _NOW + timedelta(seconds=3),
    )
    adopted = content_verifier.verify(binding_id, baseline=baseline, observed_at=_NOW)
    assert adopted.binding_id == binding_id
    raw_holder["value"] = validation_record_bytes(
        content_proof, checked_at=_NOW + timedelta(seconds=2), schema_version=True,
    )
    with pytest.raises(LocalLauncherFailure, match="launcher_binding_unavailable"):
        content_verifier.verify(binding_id, baseline=baseline, observed_at=_NOW)


def test_host_artifact_imports_shared_qdrant_protocol_without_network_dependencies(
    tmp_path: Path, real_kbctl_launcher_artifact: artifact_builder.KbctlLaunchInstallArtifactV1,
) -> None:
    """固定成员隔离导入使用制品字节码，不加载网络依赖或运行时重编译源码。

    参数:
        tmp_path（Path）表示本例保存已生成 zipapp 的临时目录。
    """
    artifact = real_kbctl_launcher_artifact
    path = tmp_path / "kbctl-launch.pyz"
    path.write_bytes(artifact.content)
    completed = subprocess.run(
        [
            sys.executable, "-I", "-B", "-S", "-c",
            "import sys\n"
            "sys.path.insert(0,sys.argv[1])\n"
            "def reject_source_compilation(event, args):\n"
            "    if event == 'compile' and str(args[1]).startswith(sys.argv[1]):\n"
            "        raise AssertionError('packaged source recompiled: ' + str(args[1]))\n"
            "sys.addaudithook(reject_source_compilation)\n"
            "from knowledge_base.adapters.qdrant.protocol import consume_qdrant_writer_jwt_handoff_v1; "
            "from knowledge_base.adapters.qdrant.protocol import decode_json_object; "
            "from knowledge_base.adapters.document_processing._clamav_signature_source "
            "import observe_clamav_signature_source_v1; "
            "assert decode_json_object(b'{}') == {}; assert 'httpx2' not in sys.modules",
            str(path),
        ],
        cwd=tmp_path, capture_output=True, text=True, check=False,
    )
    assert completed.returncode == 0, completed.stderr


@pytest.mark.skipif(
    os.name != "posix" or not Path(HOST_PYTHON312_EXECUTABLE_PATH).is_file(),
    reason="需要 Linux openat 与知识任务专属解释器",
)
def test_deploy_artifact_is_self_contained_and_directly_isolated(
    tmp_path: Path,
    host_candidate_wheel: CandidateWheel,
    real_kbctl_launcher_artifact: artifact_builder.KbctlLaunchInstallArtifactV1,
) -> None:
    """固定制品可由内核直接执行，且 sitecustomize poison 不能进入进程。"""

    artifact = real_kbctl_launcher_artifact
    assert artifact.target == KBCTL_LAUNCH_TARGET
    assert (artifact.owner_uid, artifact.owner_gid, artifact.mode) == (0, 0, 0o750)

    with zipfile.ZipFile(io.BytesIO(artifact.content)) as archive:
        names = set(archive.namelist())
        assert "__main__.py" in names
        assert "knowledge_base/composition.py" in names
        assert "agent_contracts/deployment/oci.py" in names
        assert "host_filesystem/file_identity.py" in names
        assert "knowledge_base/adapters/execution/linux_launcher_proofs.py" in names
        assert "knowledge_base/adapters/execution/linux_launcher.py" in names
        assert "knowledge_base/adapters/execution/linux_task_engine.py" in names
        assert "knowledge_base/adapters/postgres/catalog_identity.py" in names
        assert "knowledge_base/adapters/postgres/migrations.py" in names
        baseline_prefix = "knowledge_base/adapters/postgres/baseline/"
        assert {name: archive.read(name) for name in names if name.startswith(baseline_prefix)} == {
            name: payload for name, payload in host_candidate_wheel.members.items() if name.startswith(baseline_prefix)
        }
        assert baseline_prefix + "manifest.json" in names
        assert not any(name.endswith("/baseline.sql") for name in names)
        assert "knowledge_base/adapters/qdrant/client.py" in names
        assert "knowledge_base/adapters/qdrant/protocol.py" in names
        assert "knowledge_base/application/control/kbctl_runtime.py" in names
        assert "knowledge_base/application/control/local_launcher.py" in names
        assert "knowledge_base/cli/kbctl.py" not in names
        assert "knowledge_base/adapters/filesystem/version_baseline.py" in names
        assert "knowledge_base/domain/governance/outbox.py" in names
        assert "knowledge_base/adapters/filesystem/evaluation_verification.py" in names
        assert all("site-packages" not in name and not name.endswith(".pth") for name in names)

    executable = tmp_path / "kbctl-launch"
    executable.write_bytes(artifact.content)
    executable.chmod(0o750)
    poison = tmp_path / "poison"
    poison.mkdir()
    poison_marker = tmp_path / "sitecustomize-loaded"
    (poison / "sitecustomize.py").write_text(
        f"from pathlib import Path\nPath({str(poison_marker)!r}).write_text('loaded')\n",
        encoding="utf-8",
    )
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(poison)
    environment["PYTHONNOUSERSITE"] = "0"
    forbidden_path = "/tmp/caller-request.json"
    completed = subprocess.run(
        (str(executable), "--request-file", forbidden_path),
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="strict",
        timeout=15,
        env=environment,
    )

    assert completed.returncode == 78
    assert completed.stdout == ""
    diagnostic_lines = completed.stderr.splitlines()
    assert json.loads(diagnostic_lines[0]) == {"failure_code": "launcher_contract_invalid"}
    assert len(diagnostic_lines) == 2
    diagnostic = json.loads(diagnostic_lines[1])
    assert diagnostic["diagnostic"] == "runtime_failure_location"
    assert "message" not in diagnostic
    assert artifact.content.splitlines()[0] == (
        f"#!{HOST_PYTHON312_EXECUTABLE_PATH} -IBSXpycache_prefix=/dev/null".encode("ascii")
    )
    assert not poison_marker.exists()
    assert forbidden_path not in completed.stderr
    assert "site-packages" not in completed.stderr


def test_deploy_artifact_is_reproducible_despite_conflicting_checkout(
    tmp_path: Path, host_candidate_wheel: CandidateWheel,
    real_kbctl_launcher_artifact: artifact_builder.KbctlLaunchInstallArtifactV1,
) -> None:
    """不同布局和冲突检出从同一 wheel 生成完全一致的启动器，Python 和 SQL 成员取自 wheel。"""
    candidate = host_candidate_wheel
    release = tmp_path / "release"
    source_root = release / "production/src"
    source = source_root / "knowledge_base/cli/linux_launcher.py"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"raise RuntimeError('checkout core must not execute')\n")
    sql = source_root / "knowledge_base/adapters/postgres/baseline/manifest.json"
    sql.parent.mkdir(parents=True)
    sql.write_bytes(b"checkout SQL must not be packed")
    part = next(name for name in candidate.members
                if name.startswith("knowledge_base/adapters/postgres/baseline/") and name.endswith(".sql"))
    (source_root / part).write_bytes(b"SELECT 'conflicting checkout';\n")
    layout = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    layout = layout.replace('source_path = "src/', 'source_path = "production/src/')
    layout = layout.replace('module-root = "src"', 'module-root = "production/src"')
    layout = layout.replace('["src", "devtools/src", "."]', '["production/src", "devtools/src", "."]')
    (release / "pyproject.toml").write_text(layout, encoding="utf-8")
    artifact = build_kbctl_launch_install_artifact_v1(release, candidate_wheel=candidate)
    assert artifact == real_kbctl_launcher_artifact
    with zipfile.ZipFile(io.BytesIO(artifact.content)) as archive:
        assert archive.read(part) == candidate.read_member(part)
        assert archive.read("knowledge_base/cli/linux_launcher.py") == candidate.read_member(
            "knowledge_base/cli/linux_launcher.py",
        )
        assert archive.read("knowledge_base/adapters/postgres/baseline/manifest.json") == candidate.read_member(
            "knowledge_base/adapters/postgres/baseline/manifest.json",
        )


@pytest.mark.parametrize("failure", ["extra", "nested", "missing", "empty", "encoding"])
def test_deploy_artifact_rejects_invalid_sql_despite_valid_wheel_record(
    tmp_path: Path, failure: str, host_candidate_wheel: CandidateWheel,
) -> None:
    """外层 wheel 身份合法也不能发布不完整或损坏的 PostgreSQL 基线。"""
    from knowledge_base.adapters.postgres.baseline_resources import PostgresBaselineResourceError
    from tests.unit.deployment.artifacts._candidate_wheel_test_support import candidate_context, wheel_bytes

    members = dict(host_candidate_wheel.members)
    prefix = "knowledge_base/adapters/postgres/baseline/"
    part = next(name for name in members if name.startswith(prefix) and name.endswith(".sql"))
    if failure in {"extra", "nested"}:
        members[prefix + ("extra.sql" if failure == "extra" else "nested/extra.sql")] = b"SELECT 1;"
    elif failure == "missing":
        del members[part]
    else:
        members[part] = b"" if failure == "empty" else b"\xff"
    candidate = candidate_context(tmp_path / "changed", wheel_content=wheel_bytes(members))
    with pytest.raises(PostgresBaselineResourceError):
        build_kbctl_launch_install_artifact_v1(ROOT, candidate_wheel=candidate)


def test_module_entry_rejects_generic_path_before_host_composition(monkeypatch: pytest.MonkeyPatch) -> None:
    """离线制品共享的 module main 在装配任何宿主对象前拒绝通用路径。"""

    monkeypatch.setattr(
        composition,
        "build_linux_local_launcher_v1",
        lambda **_kwargs: pytest.fail("非法 argv 不得构造宿主 launcher"),
    )
    assert host_launcher_main(("--request-file", "/tmp/forbidden")) == 78


def test_packaged_launcher_imports_canonical_evidence_without_workspace_fallback(
    tmp_path: Path, real_kbctl_launcher_artifact: artifact_builder.KbctlLaunchInstallArtifactV1,
) -> None:
    """实际 zipapp 独立加载正文封存依赖，不借源码目录或 site-packages 补齐缺失领域模块。"""
    archive = tmp_path / "kbctl-launch.pyz"
    archive.write_bytes(real_kbctl_launcher_artifact.content)
    script = (
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "from knowledge_base.adapters.filesystem import canonical_evidence; "
        "assert canonical_evidence.__file__.startswith(sys.argv[1]); "
        "assert canonical_evidence.CANONICAL_MATERIAL_MAXIMUM_BYTES_V1 == 8388608; "
        "assert 'psycopg' not in sys.modules and 'httpx2' not in sys.modules; "
        "print(canonical_evidence.PosixCanonicalEvidenceVerifierV1.__module__)"
    )
    result = subprocess.run(
        (sys.executable, "-I", "-B", "-S", "-c", script, str(archive)),
        cwd=tmp_path, check=False, capture_output=True, text=True, encoding="utf-8", timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    assert result.stdout == "knowledge_base.adapters.filesystem.canonical_evidence\n"


def test_build_worker_rejects_changed_vector_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    """分词器与实例输入必须仍属于已核实的索引配置。"""
    from dataclasses import replace

    raw = _test_candidate_bytes()
    baseline = _current_candidate_baseline(raw)
    monkeypatch.setattr(linux_launcher_proofs, "read_trusted_root_regular_v1", lambda *_a, **_kw: raw)
    assert baseline.vector_profile_digest != _SHA_A
    with pytest.raises(LocalLauncherFailure, match="task_profile_unavailable"):
        CandidateLockedOneShotProducerRegistryV1().resolve(
            OneShotDirectTaskTypeV1.IMPORT_BUILD_WORKER, baseline=replace(baseline, vector_profile_digest=_SHA_A),
        )
