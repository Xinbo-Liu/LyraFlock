"""在后端镜像内对显式候选 PG 执行部署自检，不读取活动应用绑定。

入口使用合成认证、受控模型、固定样本插件和显式候选 PostgreSQL，通过 ASGI TestClient 验证正式任务链路。
候选控制面绑定候选网络和运行 Secret，并以只读根、非 root 和临时 tmpfs 运行该模块。
输出只含稳定检查名与工具投影摘要。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import secrets
import sys
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import asdict, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal, Protocol

from fastapi.testclient import TestClient
from pydantic import TypeAdapter

from agent_contracts.deployment.probes.self_check import (
    DeploymentSelfCheckReceipt,
    deployment_tool_refs_sha256,
    render_deployment_self_check_receipt,
)
from agent_contracts.deployment.runtime_layout import CONTAINER_APPLICATION_ROOT
from agent_contracts.knowledge.context import CurrentUserAccessSnapshotV1, KnowledgeScopeV1
from agent_contracts.knowledge.sources import ActiveSourceSnapshotV1
from agent_contracts.observability.runtime_logs import RuntimeLogQueryV1
from agent_contracts.plugins.models import (
    PluginCallContext,
    PluginConfiguration,
    PluginManifest,
    PluginResult,
    PluginToolContribution,
)
from agent_contracts.runtime.model_output import emit_model_content
from agent_contracts.runtime.native_model import MessageRole, ModelMessage, ModelRequest, ModelTurn, ToolCall
from agent_contracts.runtime.tool_catalog import ToolOperation, define_tool
from agent_runtime.errors import ModelInputTooLarge
from app.application.auth.catalog import AuthorizationCatalogState
from app.application.capabilities import CapabilityCatalogService
from app.application.conversation.message_actor import http_message_actor
from app.application.conversation.message_execution import MessageExecutionCoordinator
from app.application.plugins.catalog import PluginCapabilityProvider
from app.application.plugins.manager import PluginManager
from app.application.plugins.task_bridge import PluginTaskTool
from app.application.runtime_resources import AsyncClosePort
from app.application.tasks.control_tool_specs import ANSWER_PREPARATION, EXPAND_TOOLS, TaskAnswerPreparation
from app.application.tasks.history_views import TaskHistoryEvents
from app.application.tasks.observation_projection import ModelObservation
from app.composition.paths import freeze_runtime_local_paths
from app.composition.runtime import LazyConversationService
from app.composition.services import (
    TaskToolBundle,
    build_application_readiness_service,
    build_conversation_services,
    build_in_memory_request_governor,
)
from app.composition.settings_plan import project_application_runtime_plan
from app.composition.tool_catalog import build_authorization_catalog
from app.infrastructure.async_io import InlineBlockingIoRunner
from app.infrastructure.conversation_store.store import PostgresConversationStore
from app.infrastructure.postgres import PostgresDatabase, load_postgres_profile
from app.main import build_runtime_lifespan
from app.policies.material_readiness import load_default_material_readiness_registry
from app.schemas.conversation import (
    ConversationCreateData,
    ConversationDeleteData,
    ConversationListData,
    ConversationMessageData,
    MessageFinishReason,
)
from app.schemas.task_stream import TaskAnswerStreamEvent
from app.schemas.tasks import TaskResultData, ToolResultPage, WorkbenchTaskSummaryData
from app.settings.config import Settings
from business_workbench.account_contracts import AccountRole
from business_workbench.accounts import (
    CSRF_HEADER,
    SESSION_COOKIE,
    AccountError,
    AccountIdentity,
    AccountSession,
    AccountStore,
)
from business_workbench.citations import WorkbenchTaskResult
from business_workbench.context import BusinessWorkbenchRequestContextProvider
from business_workbench.contracts import BusinessWorkbenchBootstrapData, BusinessWorkbenchConversationDetail
from business_workbench.ports import WorkbenchApplicationServices
from business_workbench.transport import BUSINESS_WORKBENCH_API_VERSION_ROOT as API
from host_filesystem.path_safety import normalize_absolute_path
from lyraflock_server.workbench_http import create_business_workbench_schema_application

_SELF_CHECK_PLAIN_INPUT = "现在有哪些功能"
_SELF_CHECK_PLAIN_ANSWER = "可通过只读能力处理问题，并依据执行结果回答。"
_SELF_CHECK_PLUGIN_INPUT = "验证插件固定样本"
_SELF_CHECK_TOOL_REF = "plugin.self_check.read"
_SELF_CHECK_AUTHORIZATION_REF = "self_check.read"
_SELF_CHECK_SCOPE = "ai.conversations.read"
_ORIGIN = "https://workbench.invalid"
_OBSERVATION = TypeAdapter(ModelObservation)

_SYNTHETIC_SETTINGS: Mapping[str, object] = {
    "conversation_postgres_secret_file": ".self_check/app_core_postgres",
    "wb_identity_postgres_secret_file": ".self_check/wb_identity_postgres",
    "wb_upload_postgres_secret_file": ".self_check/wb_upload_postgres",
    "wb_ocr_postgres_secret_file": ".self_check/wb_ocr_postgres",
    "workbench_agents_enabled": False,
}


class DeploymentSelfCheckError(RuntimeError):
    """表示镜像内任一确定性业务检查未通过。"""


class _ProbeAccounts(AccountStore):
    """仅在无监听的进程内自检中模拟一位独立成员，凭据每轮随机生成。"""

    def __init__(self, database: PostgresDatabase) -> None:
        super().__init__(database)
        self.token = secrets.token_urlsafe(32)
        self._account = AccountIdentity(
            account_ref=secrets.token_hex(32), username="probe",
            authorization_space_ref=secrets.token_hex(32), credential_revision=1,
            authorization_revision=1, organization_context_ref="probe_org", department_ref="probe_group",
            role=AccountRole.MEMBER, enabled=True,
        )
        expiry = self.clock() + 180
        self.session = AccountSession(
            session_ref=secrets.token_hex(32), account_ref=self._account.account_ref,
            username=self._account.username, authorization_space_ref=self._account.authorization_space_ref,
            credential_revision=1, authorization_revision=1, organization_context_ref="probe_org",
            department_ref="probe_group", role=AccountRole.MEMBER, csrf_token=secrets.token_urlsafe(32),
            idle_expires_at=expiry, expires_at=expiry,
        )

    async def read_session(
        self, *, token: str | None = None, ref: str | None = None, touch: bool = False,
    ) -> AccountSession:
        """只接受这次检查创建的单个本地会话。"""
        if (token, ref) not in {
            (self.token, None),
            (None, self.session.session_ref),
        } or self.clock() >= self.session.expires_at:
            raise AccountError("login_required")
        return self.session

    async def read_authorization_session(
        self, *, ref: str, account_ref: str, authorization_space_ref: str, permission_epoch: str,
    ) -> AccountSession:
        """重新验证原始责任主体、稳定分区和授权修订。"""
        if (account_ref, authorization_space_ref, permission_epoch) != (
            self.session.account_ref, self.session.authorization_space_ref, str(self.session.authorization_revision),
        ):
            raise AccountError("session_context_changed")
        return await self.read_session(ref=ref)

    @asynccontextmanager
    async def current_account_checkpoint(
        self, *, account_ref: str, organization_context_ref: str, authorization_space_ref: str,
    ) -> AsyncIterator[AccountIdentity]:
        """拒绝对本轮自检账号以外的代理执行。"""
        if (account_ref, organization_context_ref, authorization_space_ref) != (
            self._account.account_ref, self._account.organization_context_ref, self._account.authorization_space_ref,
        ):
            raise AccountError("session_context_changed")
        yield self._account


class _ProbeUnavailable:
    """隔离检查不能越过当前进程读取诊断记录或知识内容。"""

    async def read[T](
        self, action: Literal["overview", "events", "export"], result_type: type[T], query: RuntimeLogQueryV1,
    ) -> T:
        raise DeploymentSelfCheckError("diagnostics:unexpected_access")

    async def inspect(
        self, scope: KnowledgeScopeV1, selected_refs: tuple[str, ...] = (), *, snapshot: CurrentUserAccessSnapshotV1,
    ) -> ActiveSourceSnapshotV1:
        raise DeploymentSelfCheckError("knowledge:unexpected_access")


class _SelfCheckPlugin:
    """提供安装自检固定样本，通过正式插件桥接验证任务执行与持久化。"""

    manifest = PluginManifest("self_check", "1.0.0", "self_check_v1")
    health_code: str | None = None
    refresh_required = False
    catalog_notifications: Literal["not_applicable"] = "not_applicable"
    contributions = (PluginToolContribution("self_check",
        define_tool(tool_ref=_SELF_CHECK_TOOL_REF, owner="self_check", category="business",
            description="读取安装自检的七条固定记录。", parameters={"type": "object", "additionalProperties": False},
            operations=(ToolOperation("execute", effect="pure", authorization="scoped", recovery="safe_retry",
                                      required_scopes=(_SELF_CHECK_SCOPE,),
                                      authorization_ref=_SELF_CHECK_AUTHORIZATION_REF),)),
        "self_check.result.v1", '{"type":"object","required":["records"],"properties":{"records":{"type":"array"}}}',
        "self_check_fixture_v1"),)

    async def invoke(self, tool_ref: str, arguments_json: str, context: PluginCallContext) -> PluginResult:
        """返回七条已知记录，默认卡片只有五条，完整载荷供分页验证。"""
        if tool_ref != _SELF_CHECK_TOOL_REF or json.loads(arguments_json) != {}:
            raise ValueError("self_check_plugin_arguments_invalid")
        records = [{"sequence": number, "value": number * 10} for number in range(1, 8)]
        return PluginResult("success", "已读取七条固定记录。", "self_check.result.v1",
            json.dumps({"records": records}), json.dumps({"record_count": 7, "rows": records[:5],
                                                         "result_path": ["records"]}))

    async def aclose(self) -> None:
        """该纯插件没有网络资源，只记录自身生命周期已结束。"""
        self.health_code = "self_check_closed"


class _SelfCheckProvider:
    """唯一固定测试实现，只接受安装自检的受控身份和空配置。"""

    implementation_ref = "self_check_v1"

    def validate(self, configuration: PluginConfiguration) -> None:
        """不使用外部配置，也不访问文件或网络。"""
        if (configuration.plugin_id != "self_check" or configuration.configuration_json != "{}"
                or configuration.credential_refs_json != "{}"):
            raise ValueError("self_check_configuration_invalid")

    async def open(self, configuration: PluginConfiguration) -> _SelfCheckPlugin:
        """在应用 lifespan 创建测试资源。"""
        self.validate(configuration)
        return _SelfCheckPlugin()


class _SelfCheckPluginLifecycle:
    """把测试插件与生产相同的管理器接入应用启停顺序。"""

    def __init__(self, authorization_catalog: AuthorizationCatalogState) -> None:
        """登记阶段不创建任何运行资源，模拟插件遵守宿主登记的权限合同。"""
        self.manager = PluginManager(
            (_SelfCheckProvider(),),
            contribution_validator=lambda item: authorization_catalog.require_plugin_permissions(
                item.plugin_id, item.spec),
        )

    async def astart(self) -> None:
        """在会话任务恢复前发布固定目录。"""
        await self.manager.start((PluginConfiguration("self_check", "self_check_v1", True),))

    async def aclose(self) -> None:
        """在会话任务关闭后释放管理器。"""
        await self.manager.aclose()


class _SelfCheckModelGateway:
    """为固定样本生成模型轮次；任务执行、授权和插件桥接均使用正式链路。"""

    def __init__(self) -> None:
        """只记录无网络模型步骤次数，不保存用户身份或凭据。"""
        self.step_count = 0

    def validate_request(self, request: ModelRequest) -> None:
        """原生合同已经检查完整调用关联；自检额外检查持久消息的输入容量。"""
        if len(json.dumps(asdict(request), ensure_ascii=False).encode("utf-8")) > request.max_input_bytes:
            raise ModelInputTooLarge("model_context_capacity_exhausted")

    def _finish_turn(self, request: ModelRequest, *, check: str) -> ModelTurn:
        """工具观察存在时显式声明依据，正文由下一次无工具轮生成。"""
        if "task.prepare_answer" not in {tool.tool_ref for tool in request.tools}:
            raise DeploymentSelfCheckError(f"{check}:finish_tool_unavailable")
        preparation = TaskAnswerPreparation(body_complete=False)
        return ModelTurn(
            message=ModelMessage(
                role=MessageRole.ASSISTANT,
                tool_calls=(
                    ToolCall(
                        call_ref=f"self_check_{check}_finish",
                        tool_ref="task.prepare_answer",
                        arguments_json=ANSWER_PREPARATION.dump_json(preparation).decode("utf-8"),
                    ),
                ),
            )
        )

    async def generate_turn(self, request: ModelRequest) -> ModelTurn:
        """普通样本直接回答；插件样本核验执行观察后声明回答依据。"""
        self.step_count += 1
        goal = next(message.content_text for message in reversed(request.messages) if message.role is MessageRole.USER)
        if goal == _SELF_CHECK_PLAIN_INPUT:
            if any(message.role is MessageRole.TOOL for message in request.messages):
                raise DeploymentSelfCheckError("deterministic_message:unexpected_tool")
            if "task.prepare_answer" in {tool.tool_ref for tool in request.tools}:
                raise DeploymentSelfCheckError("deterministic_message:unexpected_preparation")
            await emit_model_content(_SELF_CHECK_PLAIN_ANSWER)
            return ModelTurn(message=ModelMessage(role=MessageRole.ASSISTANT, content_text=_SELF_CHECK_PLAIN_ANSWER))
        if not request.tools:
            if not any(
                message.role is MessageRole.TOOL and message.tool_ref == "task.prepare_answer"
                for message in request.messages
            ):
                raise DeploymentSelfCheckError("model_tool_unavailable")
            if goal != _SELF_CHECK_PLUGIN_INPUT:
                raise DeploymentSelfCheckError("model_input_invalid")
            answer = "已完成插件固定样本读取。"
            await emit_model_content(answer)
            return ModelTurn(message=ModelMessage(role=MessageRole.ASSISTANT, content_text=answer))
        if goal != _SELF_CHECK_PLUGIN_INPUT:
            raise DeploymentSelfCheckError("plugin_execution:model_input_invalid")
        observations = tuple(
            _OBSERVATION.validate_json(message.content_text)
            for message in request.messages
            if message.role is MessageRole.TOOL and message.tool_ref == _SELF_CHECK_TOOL_REF
        )
        if not observations:
            offered = {spec.tool_ref for spec in request.tools}
            if _SELF_CHECK_TOOL_REF in offered:
                call = ToolCall(call_ref="self_check_plugin", tool_ref=_SELF_CHECK_TOOL_REF, arguments_json="{}")
            elif EXPAND_TOOLS.tool_ref in offered:
                call = ToolCall(call_ref="self_check_catalog", tool_ref=EXPAND_TOOLS.tool_ref, arguments_json="{}")
            else:
                raise DeploymentSelfCheckError("plugin_execution:model_tool_unavailable")
            return ModelTurn(message=ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(call,)))
        if (
            len(observations) != 1
            or observations[0].tool_ref != _SELF_CHECK_TOOL_REF
            or observations[0].status != "success"
            or observations[0].data.get("record_count") != 7
        ):
            raise DeploymentSelfCheckError("plugin_execution:actual_observation_invalid")
        return self._finish_turn(request, check="plugin_execution")

class _Response(Protocol):
    """描述自检只读消费的最小 HTTP 响应接口。"""

    @property
    def status_code(self) -> int:
        """返回 HTTP 状态码。"""

    @property
    def text(self) -> str:
        """返回完整响应文本。"""

    def json(self) -> object:
        """返回已解析 JSON 值。"""


def _require_success(response: _Response, *, check: str) -> Mapping[str, object]:
    """要求 TestClient 响应为成功响应体，并返回 data 对象。"""

    try:
        parsed = response.json()
    except (TypeError, ValueError) as exc:
        raise DeploymentSelfCheckError(f"{check}:response_invalid") from exc
    if (
        response.status_code != 200
        or not isinstance(parsed, Mapping)
        or parsed.get("success") is not True
        or not isinstance(parsed.get("data"), Mapping)
    ):
        raise DeploymentSelfCheckError(f"{check}:failed")
    data = parsed["data"]
    if not isinstance(data, Mapping):
        raise DeploymentSelfCheckError(f"{check}:data_invalid")
    return data


def _tool_catalog_projection(
    snapshot: object,
) -> tuple[tuple[str, ...], tuple[str, ...], str, str]:
    """从授权快照读取 supported 与 Catalog identity；active 仅登记隔离自检工具。"""

    if not isinstance(snapshot, AuthorizationCatalogState):
        raise DeploymentSelfCheckError("authorization_catalog_projection:state_unavailable")
    captured = snapshot.snapshot()
    return (captured.supported_tool_refs, (_SELF_CHECK_TOOL_REF,),
            captured.tool_catalog_version, captured.tool_catalog_hash)


def _parse_sse(response: _Response) -> tuple[TaskAnswerStreamEvent, ...]:
    """严格解析 TestClient 返回的每个 SSE data JSON 对象。"""

    if response.status_code != 200:
        raise DeploymentSelfCheckError("task_answer_stream:failed")
    events: list[TaskAnswerStreamEvent] = []
    for line in response.text.splitlines():
        if not line.startswith("data: "):
            continue
        try:
            document: object = json.loads(line.removeprefix("data: "))
            events.append(TaskAnswerStreamEvent.model_validate(document))
        except (TypeError, ValueError) as exc:
            raise DeploymentSelfCheckError("task_answer_stream:event_invalid") from exc
    if not events:
        raise DeploymentSelfCheckError("task_answer_stream:empty")
    return tuple(events)


def run_self_check(
    *, application_root: Path, database: PostgresDatabase | None = None
) -> DeploymentSelfCheckReceipt:
    """构造显式候选 PostgreSQL 应用，验证认证、任务消息、真实工具执行和公开结果。

    参数:
        application_root（Path）表示调用方显式传入的运行数据根；本地测试使用仓库根，容器使用
            ``/app``。
        database（PostgresDatabase | None）表示已核验的候选会话职责连接；缺失时拒绝，
            不从合成配置的占位路径加载连接。

    返回:
        DeploymentSelfCheckReceipt: 仅包含 Catalog、工具投影摘要和固定检查闭集的成功收据。
    """

    try:
        resolved_application_root = normalize_absolute_path(
            application_root,
            field_name="application_root",
        )
    except ValueError as exc:
        raise DeploymentSelfCheckError("application_root:invalid") from exc
    if not resolved_application_root.is_dir() or resolved_application_root.is_symlink():
        raise DeploymentSelfCheckError("application_root:invalid")
    if database is None or database.profile.domain != "app_core" or database.profile.purpose != "runtime":
        raise DeploymentSelfCheckError("postgres_candidate_binding:required")
    settings = Settings.model_validate(
        {
            **_SYNTHETIC_SETTINGS,
            "storage_generation": database.profile.storage_generation,
        }
    )
    store = PostgresConversationStore(database, storage_generation=database.profile.storage_generation)
    return _check_application(settings, resolved_application_root, store)


def _task_result(
    client: TestClient, message: ConversationMessageData, headers: dict[str, str], *, goal: str, check: str
) -> TaskResultData:
    """按正式任务卡片绑定读取正文流终态，再读取校验通过的结果。"""
    bindings = [(card.task_ref, card.task_round_number) for card in message.display.cards if card.task_ref]
    if len(bindings) != 1:
        raise DeploymentSelfCheckError(f"{check}:task_reference_invalid")
    task_ref, round_number = bindings[0]
    events = _parse_sse(client.get(f"{API}/tasks/{task_ref}/rounds/{round_number}/stream", headers=headers))
    if not any(event.event_type == "round.finished" and event.state == "completed" for event in events):
        raise DeploymentSelfCheckError(f"{check}:task_answer_incomplete")
    summary = WorkbenchTaskSummaryData.model_validate(
        _require_success(client.get(f"{API}/tasks/{task_ref}", headers=headers), check=check)
    )
    result = WorkbenchTaskResult.model_validate(
        _require_success(client.get(f"{API}/tasks/{task_ref}/result", headers=headers), check=check)
    )
    if summary.goal != goal or result.state != "completed" or not result.outputs:
        raise DeploymentSelfCheckError(f"{check}:task_result_invalid")
    return result


def _check_application(
    settings: Settings, resolved_application_root: Path, store: PostgresConversationStore,
) -> DeploymentSelfCheckReceipt:
    """使用同源工作台、真实 PostgreSQL 和可核查的本地工具，对隔离副本执行端到端检查。"""
    with TemporaryDirectory(prefix="lyraflock-check-") as temporary:
        static_root = Path(temporary).resolve()
        (static_root / "assets").mkdir()
        (static_root / "index.html").write_text("<!doctype html>", encoding="utf-8")
        return _check_workbench(settings, resolved_application_root, store, static_root)


def _check_workbench(
    settings: Settings, resolved_application_root: Path, store: PostgresConversationStore, static_root: Path,
) -> DeploymentSelfCheckReceipt:
    """复用正式会话、任务、执行授权、插件和 HTTP 装配。"""
    model = _SelfCheckModelGateway()
    authorization_catalog = build_authorization_catalog()
    authorization_catalog.replace_plugin_permissions("self_check", {
        _SELF_CHECK_AUTHORIZATION_REF: (_SELF_CHECK_SCOPE,),
    })
    accounts = _ProbeAccounts(store.database)
    contexts = BusinessWorkbenchRequestContextProvider(accounts, authorization_catalog)
    fixture = _SelfCheckPluginLifecycle(authorization_catalog)
    capability = CapabilityCatalogService(
        capability_contribution_providers=(PluginCapabilityProvider(fixture.manager),))
    runtime_settings = freeze_runtime_local_paths(settings, application_root=resolved_application_root)
    plan = replace(project_application_runtime_plan(runtime_settings, runtime_root=resolved_application_root),
                   authorization_catalog=authorization_catalog)
    registry = load_default_material_readiness_registry()
    resources: list[AsyncClosePort] = [fixture]
    conversation = LazyConversationService()
    conversation.bind(build_conversation_services(
        plan=plan, store=store, task_identity_reader=contexts, workbench_execution_identity=contexts,
        blocking_io_runner=InlineBlockingIoRunner(), model_gateway=model, material_registry=registry,
        runtime_resources=resources,
        task_tool_factory=lambda authorization: TaskToolBundle(
            fixture.manager, lambda item: PluginTaskTool(item, fixture.manager, authorization)),
    ))
    unsupported = _ProbeUnavailable()
    services = WorkbenchApplicationServices(
        conversation=conversation,
        execution=MessageExecutionCoordinator(
            conversation, build_in_memory_request_governor(plan.request_governance), plan.message_execution,
            actor_for=http_message_actor,
        ),
        readiness=build_application_readiness_service(plan, registry), capabilities=capability,
        inspect_active_sources=unsupported.inspect, knowledge_ready=lambda: False, diagnostics=unsupported,
    )
    app = create_business_workbench_schema_application(
        services=services, contexts=contexts, account_store=accounts, static_root=static_root, base_url=_ORIGIN,
    )
    app.router.lifespan_context = build_runtime_lifespan(tuple(resources))
    supported_refs, active_refs, catalog_version, catalog_hash = _tool_catalog_projection(authorization_catalog)
    headers = {"Origin": _ORIGIN, CSRF_HEADER: accounts.session.csrf_token}

    with TestClient(app, base_url=_ORIGIN, backend_options={"loop_factory": asyncio.SelectorEventLoop}) as client:
        unauthenticated = client.get(f"{API}/bootstrap")
        if unauthenticated.status_code != 401:
            raise DeploymentSelfCheckError("unauthenticated_boundary:failed")

        client.cookies.set(SESSION_COOKIE, accounts.token)
        if client.post(f"{API}/conversations", headers={"Origin": _ORIGIN}, json={}).status_code != 403:
            raise DeploymentSelfCheckError("csrf_boundary:failed")
        capabilities = BusinessWorkbenchBootstrapData.model_validate(
            _require_success(client.get(f"{API}/bootstrap", headers=headers), check="capability_catalog")
        ).capabilities
        plugin_capabilities = tuple(item for item in capabilities.items if item.plugin_id == "self_check")
        if len(plugin_capabilities) != 1 or plugin_capabilities[0].kind != "tool":
            raise DeploymentSelfCheckError("authorization_catalog_projection:catalog_mismatch")

        created = ConversationCreateData.model_validate(
            _require_success(
                client.post(f"{API}/conversations", json={}, headers=headers),
                check="conversation_create",
            )
        )
        conversation_id = created.conversation_id
        listed = ConversationListData.model_validate(
            _require_success(
                client.get(f"{API}/conversations", headers=headers),
                check="conversation_list",
            )
        )
        if conversation_id not in {item.conversation_id for item in listed.conversations}:
            raise DeploymentSelfCheckError("conversation_list:identity_missing")
        detail = BusinessWorkbenchConversationDetail.model_validate(
            _require_success(
                client.get(f"{API}/conversations/{conversation_id}", headers=headers),
                check="conversation_get",
            )
        )
        if detail.conversation_id != conversation_id:
            raise DeploymentSelfCheckError("conversation_get:identity_invalid")
        message = ConversationMessageData.model_validate(
            _require_success(
                client.post(
                    f"{API}/conversations/{conversation_id}/messages",
                    json={"message_text": _SELF_CHECK_PLAIN_INPUT},
                    headers=headers,
                ),
                check="deterministic_message",
            )
        )
        if message.finish_reason is not MessageFinishReason.TASK_HANDOFF or not message.answer:
            raise DeploymentSelfCheckError("deterministic_message:answer_invalid")
        plain_result = _task_result(
            client,
            message,
            headers,
            goal=_SELF_CHECK_PLAIN_INPUT,
            check="deterministic_message",
        )
        if model.step_count != 1 or plain_result.text != _SELF_CHECK_PLAIN_ANSWER:
            raise DeploymentSelfCheckError("deterministic_message:model_step_invalid")

        tool_message = ConversationMessageData.model_validate(
            _require_success(
                client.post(
                    f"{API}/conversations/{conversation_id}/messages",
                    json={"message_text": _SELF_CHECK_PLUGIN_INPUT},
                    headers=headers,
                ),
                check="plugin_execution",
            )
        )
        if tool_message.finish_reason is not MessageFinishReason.TASK_HANDOFF or not tool_message.answer:
            raise DeploymentSelfCheckError("plugin_execution:answer_invalid")
        result = _task_result(
            client,
            tool_message,
            headers,
            goal=_SELF_CHECK_PLUGIN_INPUT,
            check="plugin_execution",
        )
        task_detail = WorkbenchTaskSummaryData.model_validate(
            _require_success(
                client.get(f"{API}/tasks/{result.task_ref}", headers=headers),
                check="plugin_execution:task",
            )
        )
        events_wire = _require_success(
                client.get(f"{API}/tasks/{result.task_ref}/rounds/{task_detail.round_number}/events", headers=headers),
                check="plugin_execution:events",
        )
        # 内部不可变元组、日期和枚举通过 HTTP 以 JSON 形态返回。往返校验防止类型强制转换掩盖响应异常。
        events = TaskHistoryEvents.model_validate(events_wire, strict=False)
        if json.dumps(events.model_dump(mode="json"), sort_keys=True) != json.dumps(events_wire, sort_keys=True):
            raise DeploymentSelfCheckError("plugin_execution:events_wire_mismatch")
        tool_events = tuple(event for event in events.items if event.kind == "tool")
        tool_refs = tuple(event.tool_ref for event in tool_events)
        required = (_SELF_CHECK_TOOL_REF, "task.prepare_answer")
        if (
            tool_refs not in (required, (EXPAND_TOOLS.tool_ref, *required))
            or task_detail.tool_calls != len(tool_refs)
            or task_detail.model_calls != len(tool_refs) + 1
            or model.step_count != task_detail.model_calls + 1
            or any(event.state != "completed" for event in tool_events)
        ):
            raise DeploymentSelfCheckError("plugin_execution:execution_invalid")
        if (
            len(result.cards) != 1
            or not result.cards[0].card_ref.startswith("card_")
            or not result.cards[0].rows
            or not result.outputs
        ):
            raise DeploymentSelfCheckError("plugin_execution:result_card_invalid")
        result_ref = result.cards[0].result_ref
        if not result_ref or len(result.cards[0].rows) != 5:
            raise DeploymentSelfCheckError("plugin_execution:preview_boundary_invalid")
        page = ToolResultPage.model_validate(_require_success(client.post(
            f"{API}/conversations/{conversation_id}/tool-results/{result_ref}/read",
            json={"data_path": ["records"], "start": 5, "limit": 2}, headers=headers),
            check="plugin_execution:complete_result"))
        if (page.total != 7 or page.has_more or page.end_exclusive != 7
                or json.loads(page.value_json) != [{"sequence": 6, "value": 60}, {"sequence": 7, "value": 70}]):
            raise DeploymentSelfCheckError("plugin_execution:complete_result_mismatch")

        deleted = ConversationDeleteData.model_validate(
            _require_success(
                client.delete(f"{API}/conversations/{conversation_id}", headers=headers),
                check="conversation_delete",
            )
        )
        if deleted.conversation_id != conversation_id or not deleted.deleted:
            raise DeploymentSelfCheckError("conversation_delete:identity_invalid")

    return DeploymentSelfCheckReceipt(
        plugin_api_version=1,
        tool_catalog_version=catalog_version,
        tool_catalog_hash=catalog_hash,
        supported_tool_count=len(supported_refs),
        supported_sha256=deployment_tool_refs_sha256(tuple(sorted(supported_refs))),
        active_tool_count=len(active_refs),
        active_sha256=deployment_tool_refs_sha256(active_refs),
        checks=(
            "unauthenticated_boundary",
            "capability_catalog",
            "conversation_crud",
            "deterministic_message",
            "plugin_execution",
        ),
    )


def build_parser() -> argparse.ArgumentParser:
    """构造接收应用根、候选 PostgreSQL 连接文件与存储身份的自检参数解析器。"""

    parser = argparse.ArgumentParser(description="执行显式 PostgreSQL 候选的部署自检")
    parser.add_argument(
        "--application-root",
        type=Path,
        default=Path(CONTAINER_APPLICATION_ROOT.as_posix()),
    )
    parser.add_argument("--postgres-secret-file", required=True, type=Path)
    parser.add_argument("--postgres-instance-id", required=True)
    parser.add_argument("--postgres-database-id", required=True)
    parser.add_argument("--storage-generation", required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """执行自检并只向 stdout 输出严格成功收据。

    参数:
        argv（Sequence[str] | None）表示测试可注入的参数序列；为空时读取进程参数。

    返回:
        int: 自检通过返回 ``0``；受控检查或合同失败返回 ``2``。
    """

    args = build_parser().parse_args(argv)
    try:
        profile = load_postgres_profile(args.postgres_secret_file)
        if (profile.instance_id, profile.database_id, profile.storage_generation) != (
            args.postgres_instance_id,
            args.postgres_database_id,
            args.storage_generation,
        ):
            raise DeploymentSelfCheckError("postgres_candidate_binding:mismatch")
        receipt = run_self_check(
            application_root=args.application_root,
            database=PostgresDatabase(profile),
        )
    except DeploymentSelfCheckError as exc:
        print(f"[失败] DEPLOYMENT_SELF_CHECK_FAILED {exc}", file=sys.stderr)
        return 2
    except (OSError, RuntimeError, TypeError, ValueError):
        print("[失败] DEPLOYMENT_SELF_CHECK_FAILED", file=sys.stderr)
        return 2
    sys.stdout.buffer.write(render_deployment_self_check_receipt(receipt))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["DeploymentSelfCheckError", "build_parser", "main", "run_self_check"]
