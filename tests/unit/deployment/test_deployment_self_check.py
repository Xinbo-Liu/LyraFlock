"""验证候选镜像内自检的结构语义、Docker 沙箱与可恢复清理。"""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from pydantic import TypeAdapter

import deploy.control_plane.candidate as control
import scripts.operations.runtime.deployment_self_check as self_check_module
from agent_contracts.deployment.container import deployment_image_specs_by_role
from agent_contracts.deployment.probes.self_check import (
    DEPLOYMENT_SELF_CHECK_TMPFS_BYTES,
    DeploymentSelfCheckContractError,
    DeploymentSelfCheckReceipt,
    parse_deployment_self_check_receipt_bytes,
    render_deployment_self_check_receipt,
)
from agent_contracts.deployment.runtime_layout import CONTAINER_APPLICATION_ROOT
from agent_contracts.release_identity import TOOL_CATALOG_VERSION
from agent_contracts.runtime.native_model import MessageRole, ModelMessage, ModelRequest, ModelTurn, ToolDefinition
from app.application.auth.task_identity_models import CurrentTaskIdentity, TaskWorkbenchExecutionGrant
from app.application.tasks.control_tool_specs import ANSWER_PREPARATION, EXPAND_TOOLS, TaskAnswerPreparation
from app.application.tasks.models import TaskOwner
from app.application.tasks.observation_projection import ModelObservation
from app.infrastructure.postgres import PostgresDatabase
from app.infrastructure.task_store.store import PostgresTaskStore
from app.schemas.conversation import ConversationMessageData
from app.schemas.tasks import TaskResultData
from business_workbench.context import BusinessWorkbenchRequestContextProvider
from deploy.control_plane.contracts import (
    CommandExecutionPolicy,
    CompletedCommand,
    DeploymentControlError,
)
from deploy.control_plane.local_io import SubprocessCommandRunner
from scripts.common.repository_layout import REPOSITORY_ROOT
from scripts.operations.runtime.deployment_self_check import DeploymentSelfCheckError, run_self_check
from tests.postgres_resources import PostgresTestResource
from tests.unit.deployment.self_check_support import sample_self_check_receipt
from tests.unit.deployment.support import (
    TEST_CONTROL_ENVIRONMENT,
    allow_executor_owned_deployment_layout,
    build_candidate_context,
    diagnostic_code,
)
from tests.unit.deployment.support import isolated_knowledge_query_host as isolated_knowledge_query_host


class _SelfCheckRunner:
    """模拟 self-check 容器并记录完整无 shell argv 与执行策略。"""

    def __init__(
        self,
        *,
        receipt: DeploymentSelfCheckReceipt,
        fail_after_start: bool = False,
        fail_inspect_after_start: bool = False,
    ) -> None:
        """保存严格回执；故障模式在 daemon 已登记 cidfile 后模拟超时。"""

        self.receipt = receipt
        self.fail_after_start = fail_after_start
        self.fail_inspect_after_start = fail_inspect_after_start
        self.commands: list[tuple[str, ...]] = []
        self.policies: list[CommandExecutionPolicy | None] = []
        self.container_id = "d" * 64
        self.container_name = ""
        self.image_id = ""
        self.labels: dict[str, str] = {}
        self.cidfile: Path | None = None
        self.container_present = False
        self.network_mode = ""

    @property
    def control_environment(self) -> Mapping[str, str]:
        """返回测试固定宿主命令环境。"""

        return TEST_CONTROL_ENVIRONMENT

    def run(
        self,
        args: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        check: bool = True,
        execution_policy: CommandExecutionPolicy | None = None,
    ) -> CompletedCommand:
        """按 Docker one-shot 生命周期返回确定性命令结果。"""

        del cwd, env, check
        command = tuple(args)
        self.commands.append(command)
        self.policies.append(execution_policy)
        if command[:7] == ("docker", "container", "ls", "--all", "--quiet", "--no-trunc", "--filter"):
            selector = command[7]
            assert selector == f"id={self.container_id}" or (
                selector.startswith("name=^/" + re.escape("lyraflock-candidate-self-check-")) and selector.endswith("$")
            )
            if self.container_present:
                assert selector in {f"id={self.container_id}", f"name=^/{re.escape(self.container_name)}$"}
            return CompletedCommand(command, 0, self.container_id if self.container_present else "", "")
        if command[:3] == ("docker", "run", "--rm"):
            self.container_name = command[command.index("--name") + 1]
            self.network_mode = command[command.index("--network") + 1]
            self.cidfile = Path(command[command.index("--cidfile") + 1])
            self.image_id = next(value for value in command if value.startswith("sha256:"))
            label_values = [command[index + 1] for index, value in enumerate(command) if value == "--label"]
            self.labels = dict(value.split("=", 1) for value in label_values)
            if self.fail_after_start:
                self.cidfile.write_text(self.container_id + "\n", encoding="ascii")
                self.container_present = True
                raise TimeoutError("synthetic self-check timeout")
            return CompletedCommand(
                command,
                0,
                render_deployment_self_check_receipt(self.receipt).decode("utf-8"),
                "",
            )
        if command[:3] == ("docker", "container", "inspect"):
            reference = command[3]
            if self.container_present and reference in {self.container_id, self.container_name}:
                if self.fail_inspect_after_start:
                    return CompletedCommand(command, 1, "", "object query failed")
                document = {
                    "Id": self.container_id,
                    "Name": f"/{self.container_name}",
                    "Image": self.image_id,
                    "Config": {"Labels": self.labels},
                    "HostConfig": {
                        "NetworkMode": self.network_mode,
                        "Init": True,
                        "PidsLimit": 128,
                        "Memory": 256 * 1024 * 1024,
                        "NanoCpus": 1_000_000_000,
                    },
                }
                return CompletedCommand(command, 0, json.dumps([document]), "")
            return CompletedCommand(command, 1, "", "not found")
        if command == ("docker", "container", "rm", "--force", self.container_id):
            self.container_present = False
            return CompletedCommand(command, 0, self.container_id + "\n", "")
        raise AssertionError(command)


@pytest.fixture(scope="module")
def self_check_receipt() -> DeploymentSelfCheckReceipt:
    """仅为控制面消费测试生成目录合同收据；真实执行由原生 PG 用例独立覆盖。"""

    return sample_self_check_receipt()


def test_self_check_plugin_uses_registered_synthetic_permission() -> None:
    """自检插件必须经过宿主权限登记，且真实能力入口只展示已授权的合成工具。"""
    from app.application.capabilities import CapabilityCatalogService
    from app.application.plugins.catalog import PluginCapabilityProvider
    from app.composition.tool_catalog import build_authorization_catalog
    from tests.identity_access_test_support import build_test_trusted_context

    async def scenario() -> None:
        """在同一事件循环验证未登记拒绝、正式启动、HTTP 投影及资源关闭。"""
        catalog = build_authorization_catalog()
        denied = self_check_module._SelfCheckPluginLifecycle(catalog)
        await denied.astart()
        try:
            assert denied.manager.status("self_check")[0]["error_code"] == "plugin_authorization_contract_unregistered"
        finally:
            await denied.aclose()

        catalog.replace_plugin_permissions("self_check", {
            self_check_module._SELF_CHECK_AUTHORIZATION_REF: (self_check_module._SELF_CHECK_SCOPE,),
        })
        fixture = self_check_module._SelfCheckPluginLifecycle(catalog)
        capabilities = CapabilityCatalogService(
            capability_contribution_providers=(PluginCapabilityProvider(fixture.manager),),
        )
        await fixture.astart()
        try:
            principal = build_test_trusted_context(
                scope_refs=(self_check_module._SELF_CHECK_SCOPE,),
                visible_tool_refs=(self_check_module._SELF_CHECK_AUTHORIZATION_REF,),
            )
            items = [item for item in capabilities.get_catalog(principal).items if item.plugin_id == "self_check"]
            assert len(items) == 1 and items[0].kind == "tool"
            assert fixture.manager.status("self_check")[0]["state"] == "ready"
        finally:
            await fixture.aclose()

    asyncio.run(scenario())


@pytest.mark.integration
def test_postgres_self_check_uses_actual_task_and_plugin_execution(
    postgres_core_database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """受控模型与固定样本插件经过正式任务链路，在真实 PostgreSQL 中持久化观察与公开卡片。"""
    steps: list[tuple[ModelRequest, ModelTurn]] = []
    task_results: list[TaskResultData] = []
    persisted_identity_tasks: set[str] = set()
    original = self_check_module._SelfCheckModelGateway.generate_turn
    original_task_result = self_check_module._task_result
    original_identity_read = BusinessWorkbenchRequestContextProvider.current_task_identity

    async def observe_identity(
        source: BusinessWorkbenchRequestContextProvider, grant: TaskWorkbenchExecutionGrant, trace_id: str,
    ) -> CurrentTaskIdentity:
        """复核自检执行时使用的身份正是当前轮次持久化的工作台委托。"""
        owner = TaskOwner(source="workbench", namespace=grant.authorization_space_ref, principal_id=grant.principal_id)
        run = await PostgresTaskStore(postgres_core_database).inspect(owner, grant.task_ref)
        assert run.round.execution_identity == grant
        persisted_identity_tasks.add(grant.task_ref)
        return await original_identity_read(source, grant, trace_id)

    async def observe(model: self_check_module._SelfCheckModelGateway, request: ModelRequest) -> ModelTurn:
        """记录正式执行器交给模型的完整消息和工具，不干预实际工具结果。"""
        result = await original(model, request)
        steps.append((request, result))
        return result

    def observe_task_result(
        client: TestClient,
        message: ConversationMessageData,
        headers: dict[str, str],
        *,
        goal: str,
        check: str,
    ) -> TaskResultData:
        """记录原公开 API 读取的真实结果，不把模型投影或测试卡片替换为业务产物。"""
        result = original_task_result(client, message, headers, goal=goal, check=check)
        task_results.append(result)
        return result

    monkeypatch.setattr(self_check_module._SelfCheckModelGateway, "generate_turn", observe)
    monkeypatch.setattr(self_check_module, "_task_result", observe_task_result)
    monkeypatch.setattr(BusinessWorkbenchRequestContextProvider, "current_task_identity", observe_identity)
    receipt = run_self_check(
        application_root=REPOSITORY_ROOT, database=postgres_core_database
    )
    assert receipt.plugin_api_version == 1
    assert receipt.active_tool_count == 1
    assert len(receipt.supported_sha256) == len(receipt.active_sha256) == len(receipt.tool_catalog_hash) == 64
    assert len(task_results) == 2
    assert persisted_identity_tasks == {result.task_ref for result in task_results}
    assert not steps[0][1].message.tool_calls
    assert "task.prepare_answer" not in {tool.tool_ref for tool in steps[0][0].tools}
    assert not any(message.role is MessageRole.TOOL for message in steps[0][0].messages)
    assert steps[0][1].message.content_text == task_results[0].text
    plugin_steps = steps[1:]
    first_request, first_turn = plugin_steps[0]
    assert next(m.content_text for m in reversed(first_request.messages) if m.role is MessageRole.USER) == (
        self_check_module._SELF_CHECK_PLUGIN_INPUT
    )
    if self_check_module._SELF_CHECK_TOOL_REF not in {tool.tool_ref for tool in first_request.tools}:
        discovery, = first_turn.message.tool_calls
        assert discovery.tool_ref == EXPAND_TOOLS.tool_ref
        assert json.loads(discovery.arguments_json) == {}
        assert discovery.tool_ref in {tool.tool_ref for tool in first_request.tools}
        plugin_steps = plugin_steps[1:]
    (request, result), (result_context, preparation), (writing, answer) = plugin_steps
    assert self_check_module._SELF_CHECK_TOOL_REF in {tool.tool_ref for tool in request.tools}
    (call,) = result.message.tool_calls
    assert call.tool_ref == "plugin.self_check.read" and json.loads(call.arguments_json) == {}
    (reply,) = (message for message in result_context.messages
                if message.role is MessageRole.TOOL and message.tool_ref == call.tool_ref)
    assert reply.tool_call_ref == call.call_ref and reply.tool_ref == call.tool_ref
    observation = TypeAdapter(ModelObservation).validate_json(reply.content_text)
    assert observation.status == "success" and observation.data["record_count"] == 7
    assert "display" not in observation.data and "result_payload" not in json.loads(reply.content_text)
    assert "artifacts" not in json.loads(reply.content_text)
    finish_call, = preparation.message.tool_calls
    assert finish_call.tool_ref == "task.prepare_answer"
    assert ANSWER_PREPARATION.validate_json(
        finish_call.arguments_json, strict=True, extra="forbid"
    ) == TaskAnswerPreparation(body_complete=False)
    assert not writing.tools and not answer.message.tool_calls
    assert answer.message.content_text == task_results[1].text
    public_result = task_results[-1]
    assert public_result.task_ref == result_context.trace_id and public_result.state == "completed"
    (artifact,) = public_result.cards
    assert artifact.result_ref == observation.data["result_ref"]
    assert artifact.title and artifact.rows


@pytest.mark.integration
def test_postgres_self_check_requires_explicit_execution_identity(
    postgres_core_database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """会话中途失效会在发送首条消息前终止自检，不会越权调用模型。"""
    from business_workbench.accounts import AccountSession

    def revoked(accounts: self_check_module._ProbeAccounts) -> None:
        accounts.token = "expired"

    original = self_check_module._ProbeAccounts.read_session
    generated: list[str] = []

    async def expire(
        accounts: self_check_module._ProbeAccounts, *, token: str | None = None, ref: str | None = None,
        touch: bool = False,
    ) -> AccountSession:
        session = await original(accounts, token=token, ref=ref, touch=touch)
        revoked(accounts)
        return session

    async def record(model: self_check_module._SelfCheckModelGateway, request: ModelRequest) -> ModelTurn:
        generated.append(request.trace_id)
        raise AssertionError("会话过期后仍派发了模型请求")

    monkeypatch.setattr(self_check_module._ProbeAccounts, "read_session", expire)
    monkeypatch.setattr(self_check_module._SelfCheckModelGateway, "generate_turn", record)
    with pytest.raises(DeploymentSelfCheckError, match="capability_catalog:failed"):
        run_self_check(application_root=REPOSITORY_ROOT, database=postgres_core_database)
    assert generated == []


@pytest.mark.integration
def test_self_check_retains_real_capacity_rejection_and_reports_check(
    postgres_core_database: PostgresDatabase,
    postgres_admin_database: PostgresDatabase,
) -> None:
    """真实 PG 主机采样显示余量不足时仍阻断业务写入，不读取测试客户端磁盘。"""

    async def exhaust_capacity() -> None:
        await postgres_admin_database.astart()
        try:
            async with postgres_admin_database.transaction() as connection:
                await connection.execute("UPDATE app_ops.capacity_sample SET disk_free_bytes=1 WHERE singleton=1")
        finally:
            await postgres_admin_database.aclose()

    asyncio.run(exhaust_capacity())
    with pytest.raises(DeploymentSelfCheckError, match="conversation_create:failed"):
        run_self_check(application_root=REPOSITORY_ROOT, database=postgres_core_database)


@pytest.mark.parametrize(
    ("text", "tool_ref", "reason"),
    [
        ("买入 240206.IB 1000万", "plugin.self_check.read", "model_input_invalid"),
        ("验证插件固定样本", "records.lookup", "model_tool_unavailable"),
        ("验证插件固定样本", None, "model_tool_unavailable"),
    ],
)
def test_self_check_model_only_accepts_exact_sample_and_registered_tool(
    text: str,
    tool_ref: str | None,
    reason: str,
) -> None:
    """本地受控模型只接受固定样本和真实登记能力，不能伪装为通用业务语义路由。"""
    request = ModelRequest(
        trace_id="trace_self_check",
        messages=(ModelMessage(role=MessageRole.USER, content_text=text),),
        tools=()
        if tool_ref is None
        else (ToolDefinition(tool_ref=tool_ref, description="自检工具", parameters_json='{"type":"object"}'),),
    )
    model = self_check_module._SelfCheckModelGateway()
    with pytest.raises(DeploymentSelfCheckError, match=reason):
        asyncio.run(model.generate_turn(request))


@pytest.mark.integration
def test_self_check_module_entry_uses_explicit_root_from_external_cwd(
    tmp_path: Path,
    postgres_core_database: PostgresDatabase,
    postgres_test_binding: PostgresTestResource,
) -> None:
    """真实模块入口从外部 CWD 只使用受控搜索闭包，并消费显式运行根。"""

    environment = os.environ.copy()
    environment["PYTHONPATH"] = os.pathsep.join((str(REPOSITORY_ROOT / "src"), str(REPOSITORY_ROOT)))
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    profile_file = str(dict(postgres_test_binding.profile_files)["app_core"])
    profile = postgres_core_database.profile
    completed = subprocess.run(
        (
            sys.executable,
            "-P",
            "-B",
            "-m",
            "scripts.operations.runtime.deployment_self_check",
            "--application-root",
            str(REPOSITORY_ROOT),
            "--postgres-secret-file",
            profile_file,
            "--postgres-instance-id",
            profile.instance_id,
            "--postgres-database-id",
            profile.database_id,
            "--storage-generation",
            profile.storage_generation,
        ),
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        encoding="utf-8",
        check=False,
        timeout=30,
    )

    assert completed.returncode == 0, completed.stderr
    receipt = parse_deployment_self_check_receipt_bytes(completed.stdout.encode("utf-8"))
    assert receipt.plugin_api_version == 1
    assert receipt.active_tool_count == 1


def test_self_check_receipt_rejects_enabled_empty_active_tools_and_unknown_fields(
    self_check_receipt: DeploymentSelfCheckReceipt,
) -> None:
    """开启 bundle 不得伪造空 active 集合，严格回执也拒绝扩展字段。"""

    with pytest.raises(DeploymentSelfCheckError, match="application_root:invalid"):
        run_self_check(application_root=Path("."))
    with pytest.raises(DeploymentSelfCheckContractError):
        DeploymentSelfCheckReceipt(
            plugin_api_version=1,
            tool_catalog_version=TOOL_CATALOG_VERSION,
            tool_catalog_hash="0" * 64,
            supported_tool_count=11,
            supported_sha256="1" * 64,
            active_tool_count=0,
            active_sha256="2" * 64,
            checks=(
                "unauthenticated_boundary",
                "capability_catalog",
                "conversation_crud",
                "deterministic_message",
                "plugin_execution",
            ),
        )
    document = json.loads(render_deployment_self_check_receipt(self_check_receipt))
    document["unexpected"] = True
    with pytest.raises(DeploymentSelfCheckContractError):
        parse_deployment_self_check_receipt_bytes(json.dumps(document).encode("utf-8"))


@pytest.mark.usefixtures("isolated_knowledge_query_host")
def test_candidate_self_check_uses_explicit_python_and_bound_candidate_postgres(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    self_check_receipt: DeploymentSelfCheckReceipt,
) -> None:
    """backend runtime 没有 ENTRYPOINT 时仍以 python 启动，并绑定镜像、配置和工具快照。"""

    context = build_candidate_context(tmp_path, materialize_layout=True)
    monkeypatch.setattr(
        control,
        "load_application_postgres_binding",
        lambda _path: SimpleNamespace(
            instance_id=context.plan["candidate"]["instance_ref"],
            storage_generation=context.plan["candidate"]["generation_ref"],
            database_id="database_self_check",
            profiles={"app_core": tmp_path / "core-profile.json"},
        ),
    )
    context.candidate_root.mkdir(parents=True, exist_ok=True)
    runner = _SelfCheckRunner(receipt=self_check_receipt)
    monkeypatch.setattr(control, "_CANDIDATE_DAEMON_SETTLE_INTERVAL_SECONDS", 0)
    backend_image_id = "sha256:" + "b" * 64

    binding = control._run_candidate_self_check(
        context,
        runner,
        backend_image_id=backend_image_id,
    )

    docker_run = next(command for command in runner.commands if command[:3] == ("docker", "run", "--rm"))
    image_index = docker_run.index(backend_image_id)
    assert docker_run[docker_run.index("--entrypoint") : image_index + 3] == (
        "--entrypoint",
        "python",
        backend_image_id,
        "-m",
        "scripts.operations.runtime.deployment_self_check",
    )
    assert docker_run[docker_run.index("--application-root") + 1] == CONTAINER_APPLICATION_ROOT.as_posix()
    for required in (
        "--cidfile",
        "--network",
        "--read-only",
        "--user",
        "10001:10001",
        "--init",
        "--pids-limit",
        "--memory",
        "--cpus",
    ):
        assert required in docker_run
    assert docker_run[docker_run.index("--postgres-secret-file") + 1] == "/run/secrets/self_check_postgres"
    assert docker_run[docker_run.index("--network") + 1] == (
        f"{context.plan['candidate']['project_name']}_{context.topology.compose_network_name}"
    )
    assert f"size={DEPLOYMENT_SELF_CHECK_TMPFS_BYTES}," in docker_run[docker_run.index("--tmpfs") + 1]
    policy = next(policy for policy in runner.policies if policy is not None)
    assert policy.hard_timeout_seconds == 30
    assert policy.inactivity_timeout_seconds == 30
    assert binding["backend_image_id"] == backend_image_id
    assert binding["candidate_environment_sha256"] == context.plan["inputs"]["candidate_resolved_env_digest"]
    receipt_document = binding["receipt"]
    assert isinstance(receipt_document, Mapping)
    assert receipt_document["tool_catalog_version"] == self_check_receipt.tool_catalog_version
    assert receipt_document["tool_catalog_hash"] == self_check_receipt.tool_catalog_hash
    assert receipt_document["supported_sha256"] == self_check_receipt.supported_sha256
    assert receipt_document["active_sha256"] == self_check_receipt.active_sha256


@pytest.mark.usefixtures("isolated_knowledge_query_host")
def test_candidate_self_check_rejects_missing_backend_contract_before_docker(
    tmp_path: Path,
    self_check_receipt: DeploymentSelfCheckReceipt,
) -> None:
    """冻结候选缺少 backend 入口合同时不得先查询或创建 Docker 对象。"""

    context = build_candidate_context(tmp_path, materialize_layout=True)
    spec = deployment_image_specs_by_role()["backend"]
    assert spec.runtime_module_contract is not None
    (context.release_root / spec.runtime_module_contract).unlink()
    runner = _SelfCheckRunner(receipt=self_check_receipt)

    with pytest.raises(DeploymentControlError) as captured:
        control._run_candidate_self_check(
            context,
            runner,
            backend_image_id="sha256:" + "b" * 64,
        )

    assert diagnostic_code(captured) == "RUNTIME_MODULE_AUTHORIZATION_INVALID"
    assert runner.commands == []


@pytest.mark.parametrize("inspect_fails", [False, True])
@pytest.mark.usefixtures("isolated_knowledge_query_host")
def test_candidate_self_check_timeout_removes_only_exact_owned_container(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    self_check_receipt: DeploymentSelfCheckReceipt,
    inspect_fails: bool,
) -> None:
    """CLI 超时后按完整身份清理；对象查询失败且仍存在时保留 cidfile，不回执消失。"""

    allow_executor_owned_deployment_layout(monkeypatch)
    context = build_candidate_context(tmp_path, materialize_layout=True)
    monkeypatch.setattr(
        control,
        "load_application_postgres_binding",
        lambda _path: SimpleNamespace(
            instance_id=context.plan["candidate"]["instance_ref"],
            storage_generation=context.plan["candidate"]["generation_ref"],
            database_id="database_self_check",
            profiles={"app_core": tmp_path / "core-profile.json"},
        ),
    )
    context.candidate_root.mkdir(parents=True, exist_ok=True)
    runner = _SelfCheckRunner(
        receipt=self_check_receipt,
        fail_after_start=True,
        fail_inspect_after_start=inspect_fails,
    )
    monkeypatch.setattr(control, "_CANDIDATE_DAEMON_SETTLE_INTERVAL_SECONDS", 0)

    with pytest.raises(DeploymentControlError if inspect_fails else TimeoutError) as failure:
        control._run_candidate_self_check(
            context,
            runner,
            backend_image_id="sha256:" + "b" * 64,
        )

    if inspect_fails:
        assert isinstance(failure.value, DeploymentControlError)
        assert failure.value.diagnostics[0].code == "CANDIDATE_CLEANUP_FAILED"
        cause = failure.value.__cause__
        assert isinstance(cause, DeploymentControlError)
        assert cause.diagnostics[0].code == "CANDIDATE_PROBE_CLEANUP_FAILED"
    else:
        assert str(failure.value) == "synthetic self-check timeout"
    assert (("docker", "container", "rm", "--force", runner.container_id) in runner.commands) is not inspect_fails
    assert runner.container_present is inspect_fails
    assert runner.cidfile is not None
    assert runner.cidfile.exists() is inspect_fails


@pytest.mark.parametrize("cleanup_fails", [False, True])
@pytest.mark.usefixtures("isolated_knowledge_query_host")
def test_self_check_cleanup_preserves_failure_that_terminates_phase(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cleanup_fails: bool,
) -> None:
    """预期的容器缺失不覆盖自检原错；清理本身失败则报告清理错误。"""
    context = build_candidate_context(tmp_path, materialize_layout=True)
    runner = SubprocessCommandRunner(control_environment=TEST_CONTROL_ENVIRONMENT)

    def fail_run(*_args: object, **_kwargs: object) -> CompletedCommand:
        """记录实际自检的退出摘要，随后模拟执行器抛错。"""
        runner._record_external_failure(exit_code=2, stdout="", stderr="self-check failed")
        raise RuntimeError("self-check failed")

    def cleanup(*_args: object, **_kwargs: object) -> None:
        """模拟正常缺失观察与真正的清理失败。"""
        runner._record_external_failure(exit_code=1, stdout="", stderr="container absent")
        if cleanup_fails:
            raise RuntimeError("cleanup failed")

    monkeypatch.setattr(runner, "run", fail_run)
    monkeypatch.setattr(control, "_candidate_self_check_container_cleanup", cleanup)
    with pytest.raises(DeploymentControlError if cleanup_fails else RuntimeError):
        control._run_managed_candidate_self_check_container(
            context,
            runner,
            command=("docker", "run"),
            probe_name="self-check",
            cidfile=tmp_path / "self-check.cid",
            backend_image_id="sha256:" + "b" * 64,
        )
    assert runner.last_failure_evidence is not None
    assert runner.last_failure_evidence.exit_code == (1 if cleanup_fails else 2)
    assert runner.last_failure_evidence.summary == (("container absent",) if cleanup_fails else ("self-check failed",))
