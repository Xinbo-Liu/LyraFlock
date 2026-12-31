"""真实任务执行、PostgreSQL 和插件桥的同轮网页检索验收。模型和搜索服务只用本地替身。"""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address
from typing import Literal
from unittest.mock import AsyncMock

import httpx2
import pytest
from pydantic import JsonValue, TypeAdapter

from agent_contracts.plugins.models import PluginConfiguration
from agent_contracts.plugins.source_result import SOURCE_RESULT_CONTRACT
from agent_contracts.plugins.web import (
    WEB_AUTO_SCOPE,
    WEB_IMPLEMENTATION_REF,
    WEB_PLUGIN_ID,
    WEB_SCOPE,
    WEB_TOOL_REF,
    WebDeployment,
    web_request_bytes,
)
from agent_contracts.runtime.native_model import MessageRole, ModelMessage, ModelRequest, ModelTurn, ToolCall
from agent_contracts.tasks.models import TaskDirectQuote
from agent_runtime.state import RuntimeLimits
from app.application.answers.citations import quote_body
from app.application.auth.task_identity_models import TaskWorkbenchExecutionGrant, TaskWorkbenchIdentityReference
from app.application.plugins.manager import PluginManager
from app.application.plugins.task_bridge import PluginTaskTool
from app.application.tasks.authorization import TaskKnowledgeAuthorization, task_owner
from app.application.tasks.errors import TaskAuthorizationDenied, TaskContinuationNotAdmitted
from app.application.tasks.models import TaskMessageCommit, TaskRun, TaskState, TaskStep
from app.application.tasks.observation_projection import ModelObservation
from app.application.tasks.observation_references import read_task_observation
from app.application.tasks.ports import TaskReadGuard, TaskToolAccess
from app.application.tasks.result_authorization import ExecutionResultReadAuthorization, authorize_result_operation
from app.application.tasks.result_evidence import result_evidence_page
from app.application.tasks.runner import TaskRunner
from app.application.tasks.tools import TaskToolBindings
from app.application.tasks.web import WebControl, WebPolicy
from app.infrastructure.conversation_store.store import PostgresConversationStore
from app.infrastructure.plugins.policies import PostgresPluginPolicyStore
from app.infrastructure.postgres import PostgresDatabase, utc_microseconds
from app.infrastructure.task_store.store import PostgresTaskStore
from app.schemas.plugin_configuration import PluginActivationConfiguration
from app.schemas.web import WebDecision, WebStop
from internal_plugins.lyra_web.provider import WebProvider
from safe_upstream import SafeUpstreamJsonClient
from tests.identity_access_test_support import build_test_trusted_context
from tests.integration.tasks.support import AnswerModel, _run

pytestmark = pytest.mark.anyio
_HOST = "docs.example.com"
_ADDRESS = ".".join(("93", "184", "216", "34"))
_PROPOSAL = "公开发行说明"
_APPROVED = "公开发行说明 修订日期"
_FOLLOWUP = "标准版适用范围"
_TEXT = "本次公开发行说明适用于所有标准版。"
_DETAIL = "标准版包含长期维护版本。"
_OBSERVATION = TypeAdapter(ModelObservation)
type _Scenario = Literal[
    "review", "skip", "auto", "partial", "followup", "stop", "stop_next", "stop_adopt", "normalized", "timeout",
]


def _turn(ref: str, tool: str, arguments: object) -> ModelTurn:
    """生成模型单工具计划，保留调用号供恢复后按原消息取回执。"""
    call = ToolCall(call_ref=ref, tool_ref=tool, arguments_json=json.dumps(arguments, ensure_ascii=False))
    return ModelTurn(message=ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(call,)))


def _reply(request: ModelRequest, ref: str) -> ModelObservation | None:
    """只使用实际发给模型的投影，不能直接访问宿主存储的完整网页。"""
    for message in request.messages:
        if message.role is MessageRole.TOOL and message.tool_call_ref == ref and message.content_text:
            return _OBSERVATION.validate_json(message.content_text)
    return None


async def _read_prior_page(store: PostgresTaskStore, completed: TaskRun) -> None:
    """未开启检索的新任务可以按原轮和当前读权回看。缺任一项均拒绝读取。"""
    assert completed.result and completed.result.citations
    previous = completed.result.citations[0]
    following = _run(owner=completed.owner, ref="task_read_prior", key="conversation_web:message_local")
    following = following.model_copy(update={
        "metadata": {"conversation_id": "conversation_web", "user_message_id": "message_local"},
        "source_scope": (),
    })
    assert following.task_ref != completed.task_ref and "web_selection_v1" not in following.metadata
    location = await store.find_tool_result(following.owner, "conversation_web", previous.source_ref)
    assert location.task_ref == completed.task_ref
    contract = authorize_result_operation(
        following, location, current_tool_refs=(WEB_TOOL_REF,), current_scope_refs=(WEB_SCOPE,),
    )
    assert contract == SOURCE_RESULT_CONTRACT
    inspected, bindings = await store.inspect_sources(
        following.owner, location.task_ref, through_round=location.round.number,
    )
    guard = TaskReadGuard.capture(inspected, bindings, through_round=location.round.number)
    step = await store.tool_result_authorized(guard, location.step_ref)
    assert step.result_json
    original = read_task_observation(step.result_json)
    page = result_evidence_page(
        original, data_path=("data", "pages", 0, "text"), start=0, limit=100, observation_ref="reread_prior",
    )
    assert page is not None and page.data["value"] == _TEXT
    assert page.citations[0].source_ref == previous.source_ref
    for tools, scopes in (((WEB_TOOL_REF,), ()), ((), (WEB_SCOPE,))):
        with pytest.raises(TaskAuthorizationDenied):
            authorize_result_operation(following, location, current_tool_refs=tools, current_scope_refs=scopes)


class _Reader(AnswerModel):
    """首次提出检索词，执行后严格按模型可见的读页指引取得原句。"""

    def __init__(self, choice: _Scenario) -> None:
        super().__init__()
        self.choice = choice
        self.proposed = [_PROPOSAL, _FOLLOWUP] if choice in {"partial", "stop_next", "timeout"} else [_PROPOSAL]
        if choice == "normalized":
            self.proposed = [" 公开发行说明　Ｍ８ ", "公开发行说明  m8", "公开发行说明  m8"]
        self.proposals = 0
        self.observed: ModelObservation | None = None
        self.received: ModelObservation | None = None

    def validate_request(self, request: ModelRequest) -> None:
        """使用原生请求合同校验工具可见性和调用闭合。"""

    async def generate_turn(self, request: ModelRequest) -> ModelTurn:
        if not request.tools:
            return await self.generate_answer(request)
        self.received = _reply(request, "search")
        if self.received is None:
            assert any(tool.tool_ref == WEB_TOOL_REF for tool in request.tools)
            self.proposals += 1
            return _turn("search", WEB_TOOL_REF, {"queries": self.proposed})
        if self.choice in {"skip", "stop", "stop_next", "timeout"}:
            assert self.received.status != "success" and "result_reads" not in self.received.data
            note = "本次没有外发检索词。" if self.choice == "skip" else "本次停止后未采用检索结果。"
            if self.choice == "timeout":
                note = "本次检索超时，未能核实发行说明。"
            return await self.answer_turn(request, note, call_ref="local")
        assert self.received.status == "success" and _TEXT not in self.received.text
        reads = self.received.data["result_reads"]
        assert isinstance(reads, list) and len(reads) == 1
        self.observed = _reply(request, "read")
        if self.observed is None:
            return _turn("read", "task.observe", reads[0])
        assert self.observed.data.get("value") == _TEXT and self.observed.citations
        original, text = self.observed, _TEXT
        if self.choice == "followup":
            followup = _reply(request, "followup")
            if followup is None:
                assert any(tool.tool_ref == WEB_TOOL_REF for tool in request.tools)
                return _turn("followup", WEB_TOOL_REF, {"queries": [_FOLLOWUP]})
            extra = _reply(request, "extra")
            if extra is None:
                more = followup.data["result_reads"]
                assert isinstance(more, list) and len(more) == 1 and more != reads
                return _turn("extra", "task.observe", more[0])
            assert extra.data.get("value") == _DETAIL and extra.citations
            original, text = extra, _DETAIL
        citation_id = original.citations[0].citation_id
        quotes = (TaskDirectQuote(citation_id=citation_id, text=text),)
        evidence = self.declare_answer(request, quote_body(quotes), citation_ids=(citation_id,), direct_quotes=quotes)
        return _turn("finish", "task.prepare_answer", evidence)


@pytest.mark.parametrize("choice", [
    "review", "skip", "auto", "partial", "followup", "stop", "stop_next", "stop_adopt", "normalized", "timeout",
])
async def test_same_round_web_search_through_task_and_plugin(
    factory: PostgresDatabase, choice: _Scenario, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """改词不重做模型步骤，跳过零外发，自主免审批，读页复用首次保存的正文。"""
    now = datetime.now(UTC)
    automatic = choice in {"auto", "followup", "stop", "stop_next", "stop_adopt", "timeout"}
    scopes = [WEB_SCOPE, WEB_AUTO_SCOPE] if automatic else [WEB_SCOPE]
    trusted = build_test_trusted_context(scope_refs=scopes, visible_tool_refs=(WEB_TOOL_REF,))
    owner = task_owner(trusted)
    policies = PostgresPluginPolicyStore(factory)
    previous = await policies.revisions(WEB_PLUGIN_ID)
    saved = await policies.append(
        WEB_PLUGIN_ID, PluginActivationConfiguration(enabled=True),
        expected_revision=previous[0].revision if previous else 0, modified_by="fixture",
    )
    configuration = PluginConfiguration(
        WEB_PLUGIN_ID, WEB_IMPLEMENTATION_REF, True,
        json.dumps({"auto": True, "sites": {"docs": _HOST}, "allowed_ip_cidrs": [f"{_ADDRESS}/32"]}),
        json.dumps({"api_key": "web-search"}),
    )
    deployment = WebDeployment.from_json(configuration.configuration_json)
    policy = WebPolicy(saved.revision, configuration.revision, deployment)
    sent: list[bytes] = []

    async def current() -> WebPolicy:
        return policy

    async def resolve(host: str, port: int) -> object:
        assert (host, port) == ("api.tavily.com", 443)
        return (ip_address(_ADDRESS),)

    async def send(request: httpx2.Request) -> httpx2.Response:
        sent.append(request.content)
        if choice in {"stop", "stop_next"}:
            active = await control.command(owner, task.task_ref, trusted)
            assert active.requests == 1 and active.can_stop
            await control.command(owner, task.task_ref, trusted, WebStop(
                grant_ref=active.grant_ref, idempotency_key_ref="stop_after_dispatch",
            ))
        if choice == "timeout" or choice == "partial" and len(sent) == 2:
            raise httpx2.ReadTimeout("synthetic")
        row = ({"url": f"https://{_HOST}/release", "title": "适用版本", "raw_content": _TEXT}
               if len(sent) == 1 else
               {"url": f"https://{_HOST}/details", "title": "标准版范围", "raw_content": _DETAIL})
        return httpx2.Response(200, json={"usage": {"credits": 1}, "results": [
            row,
            {"url": "https://other.example.com/release", "title": "站外页", "raw_content": "不可采用。"},
        ]})

    provider = WebProvider(lambda _: "synthetic-search-service",
                           lambda: SafeUpstreamJsonClient(resolver=resolve, transport=httpx2.MockTransport(send)))
    manager = PluginManager((provider,))
    await manager.start((configuration,))
    try:
        authority = TaskKnowledgeAuthorization(None)
        identity = AsyncMock(return_value=trusted)
        authorization = AsyncMock()
        authorization.authorize.return_value = TaskToolAccess.from_context(trusted)
        monkeypatch.setattr(authority, "execution_context", identity)
        tools = TaskToolBindings(
            (), plugins=manager, plugin_tool_factory=lambda item: PluginTaskTool(item, manager, authority),
        )
        async with factory.transaction() as tx:
            await tx.execute(
                "INSERT INTO conversations(authorization_space_ref,conversation_id,context_snapshot_ref,"
                "context_snapshot_hash,audit_ref,created_at,updated_at,deleted_at,next_sequence) "
                "VALUES (%s,'conversation_web','context_web','hash_web','audit_web',%s,%s,NULL,0)",
                (owner.namespace, utc_microseconds(now), utc_microseconds(now)),
            )
        conversations = PostgresConversationStore(factory, storage_generation=factory.profile.storage_generation)
        store = PostgresTaskStore(factory, message_writer=conversations.commit_task_message)
        scheduled: list[TaskRun] = []
        control = WebControl(store, current, store.inspect, scheduled.append)
        base = _run(owner=owner, key="conversation_web:message_web")
        deadline = now + timedelta(minutes=10)
        grant = TaskWorkbenchExecutionGrant(
            delegation_ref="delegation_test", task_ref=base.task_ref, round_number=1, admitted_at=now,
            deadline_at=deadline, authorization_space_ref=owner.namespace, principal_id=owner.principal_id,
            identity_reference=TaskWorkbenchIdentityReference(
                partition=owner.namespace, organization_ref="org_test", department_ref="dept_test",
                position_ref=None, scope_refs=scopes, tool_refs=[WEB_TOOL_REF],
                catalog_version="test", catalog_hash="a" * 64,
            ),
        )
        metadata: dict[str, JsonValue] = {
            "conversation_id": "conversation_web", "user_message_id": "message_web",
            "identity_ref": {**grant.identity_reference.model_dump(mode="json"),
                             "permission_epoch": trusted.permission_epoch},
            "web_choice": {"mode": "auto" if automatic else "review",
                           "policy_ref": policy.reference, "site_ref": "docs"},
        }
        await control.freeze(metadata, goal="请引用发行说明中的适用版本原句。")
        metadata = tools.admit_mcp_selection(metadata)
        assert not metadata["mcp_tool_refs"]
        stale = replace(TaskToolAccess.from_context(trusted), permission_epoch="account_changed")
        assert not tools.definitions_for(metadata, current=stale, tool_ref=WEB_TOOL_REF)
        initial = base.model_copy(update={
            "round": base.round.model_copy(update={
                "started_at": now, "deadline_at": deadline, "execution_identity": grant,
                "limits": RuntimeLimits(delegations=0), "tool_catalog_json": tools.capture(metadata),
            }),
            "goal": "请引用发行说明中的适用版本原句。", "metadata": metadata,
            "source_scope": (), "created_at": now, "updated_at": now,
        })
        message = TaskMessageCommit(conversation_id="conversation_web", message_id="message_web", text=initial.goal,
                                    created_at=now, execution_ref="execution_web")
        task = await store.admit(initial, message=message, expected_control_version="empty")
        if choice == "stop_adopt":
            save = store.save

            async def stop_before_commit(
                run: TaskRun, *, expected_revision: int, claim_ref: str | None, step: TaskStep | None = None,
            ) -> TaskRun:
                """模拟收包核权完成后、正式采用提交前用户停止。"""
                if step and step.kind == "tool" and step.state == "completed":
                    active = await control.command(owner, run.task_ref, trusted)
                    await store.web_stop(owner, run.task_ref, request_key="before_commit", grant_ref=active.grant_ref)
                return await save(run, expected_revision=expected_revision, claim_ref=claim_ref, step=step)

            monkeypatch.setattr(store, "save", stop_before_commit)
        model = _Reader(choice)
        runner = TaskRunner(store, model, tools, authorization, web_policy=current,
                            result_authorization=ExecutionResultReadAuthorization(authority))
        result = await runner.run(task)
        approved = [_APPROVED, _FOLLOWUP] if choice == "partial" else [_APPROVED]
        if choice == "normalized":
            approved = ["公开发行说明  Ｍ８ 标准版"]
        if not automatic:
            assert result.state is TaskState.WAITING_INPUT and result.reason == "web_review_required"
            assert result.round.tool_calls == 0 and result.round.model_calls == 1 and not sent
            card = await control.command(owner, task.task_ref, trusted)
            expected_card = ["公开发行说明 M8"] if choice == "normalized" else model.proposed
            assert card.queries == expected_card and card.approval_ref and card.can_approve and card.can_skip
            changed = trusted.model_copy(update={"permission_epoch": "account_changed"})
            assert not (await control.command(owner, task.task_ref, changed)).can_approve
            decision = WebDecision(
                grant_ref=card.grant_ref, idempotency_key_ref="web_decision", expected_revision=card.revision,
                expected_web_revision=card.web_revision, approval_ref=card.approval_ref, round_number=card.round_number,
                policy_ref=card.policy_ref, site_ref=card.site_ref,
                action="skip" if choice == "skip" else "approve", queries=None if choice == "skip" else approved,
            )
            if choice == "skip":
                rejected = decision.model_copy(update={
                    "action": "approve", "queries": approved, "idempotency_key_ref": "expired_approval",
                })
                with pytest.raises(TaskContinuationNotAdmitted, match="web_policy_changed"):
                    await control.command(owner, task.task_ref, changed, rejected)
                assert not scheduled and not sent
            await control.command(owner, task.task_ref, trusted, decision)
            # 权限变化后原键只回读，不重复唤醒。首次拒绝的批准也不妨碍显式跳过。
            await control.command(owner, task.task_ref, changed, decision)
            queued, = scheduled
            assert queued.round.number == 1 and queued.round.model_calls == 1 and not sent
            result = await runner.run(queued)
        assert model.proposals == 1 and result.round.number == 1
        final = await control.command(owner, task.task_ref, trusted)
        assert not final.can_approve and not final.can_skip
        if choice in {"stop", "stop_next", "stop_adopt"}:
            assert final.reason == "web_stopped" and final.phase == "closed" and not final.pages
            assert result.state is not TaskState.RUNNING and result.claim_ref is None
            if choice == "stop_adopt":
                assert result.state is TaskState.WAITING_INPUT and result.reason == "tool_result_unknown"
            else:
                assert model.received is not None and model.received.status == "rejected"
            assert sent == [web_request_bytes(_PROPOSAL, _HOST)] and final.requests == 1
            steps = await store.steps(owner, task.task_ref)
            assert all(_TEXT not in (step.result_json or "") for step in steps)
            assert model.observed is None and not (result.result and result.result.citations)
            return
        assert model.received is not None
        if choice == "timeout":
            # 首词传输未知，后词、自动重试和未登记词均不得外发。
            assert sent == [web_request_bytes(_PROPOSAL, _HOST)] and final.sent_queries == [_PROPOSAL]
            assert final.phase == "closed" and final.requests == 1 and not final.pages
            assert model.received.status == "unavailable" and model.observed is None
        elif choice == "skip":
            assert not sent and not final.sent_queries and final.requests == 0
            assert model.observed is None and model.received.status == "rejected"
        else:
            expected = ([_PROPOSAL, _FOLLOWUP] if choice == "followup" else [_PROPOSAL]) if automatic else approved
            assert sent == [web_request_bytes(query, _HOST) for query in expected] and final.sent_queries == expected
            assert final.requests == len(expected) and final.pages == (2 if choice == "followup" else 1)
            assert model.observed and model.observed.citations and identity.await_count >= 3
            if choice == "partial":
                assert model.received.data.get("result_status") == "degraded"
                assert model.received.limitations and final.phase == "closed"
            else:
                assert result.state is TaskState.COMPLETED
            assert result.result is not None and "站外" not in result.result.text
            assert (_DETAIL if choice == "followup" else _TEXT) in result.result.text
            if choice == "review":
                await policies.append(WEB_PLUGIN_ID, PluginActivationConfiguration(enabled=False),
                                      expected_revision=saved.revision, modified_by="fixture")
                operation = manager.submit("disable", configuration)
                assert (await manager.wait(operation.operation_id)).state == "completed"
                assert not manager.snapshot()
                await _read_prior_page(store, result)
                assert sent == [web_request_bytes(_APPROVED, _HOST)]
    finally:
        await manager.aclose()
