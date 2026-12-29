"""当前身份缓存有界且不缓存授权结论；淘汰任务通过非秘密原身份引用重新核验。"""

import asyncio
from dataclasses import replace

import pytest
from pydantic import JsonValue

from agent_contracts.knowledge.context import CurrentUserAccessSnapshotV1
from app.application.tasks.authorization import TaskKnowledgeAuthorization, task_identity_reference, task_owner
from app.application.tasks.errors import TaskAuthorizationUnavailable
from app.application.tasks.policy import TASK_POLICY
from app.schemas.context import TrustedContext
from tests.identity_access_test_support import build_test_trusted_context
from tests.unit.knowledge_base.agent_tools.query_support import _Auth


def test_evicted_identity_restores_nonsecret_reference_and_reauthenticates() -> None:
    """超过上限后旧 context 不驻留，回退恢复后每次 snapshot 仍调用当前认证源。"""
    async def scenario() -> None:
        """逐个主体填满缓存，并通过真实身份投影合同恢复第一个主体。"""
        from tests.unit.tasks.identity_support import CredentialReader
        from tests.unit.tasks.support import Clock

        clock = Clock()

        class Reader(CredentialReader):
            """记录调用时的恢复身份，返回与 owner 一致的当前认证快照。"""

            def __init__(self) -> None:
                """只保留测试断言需要的调用定位。"""
                super().__init__(clock)
                self.calls: list[TrustedContext] = []

            async def current_knowledge_access_snapshot(self, context: TrustedContext) -> CurrentUserAccessSnapshotV1:
                """每次核验生成新的当前快照，身份缓存不替代认证源。"""
                self.calls.append(context)
                return replace(await super().current_knowledge_access_snapshot(context),
                               identity_source=context.identity_source, user_account_ref=context.identity.principal_id)

        reader = Reader()
        authorization = TaskKnowledgeAuthorization(None, identity_reader=reader, clock=clock)
        original = build_test_trusted_context(scope_refs=(), principal_id="first")
        owner = task_owner(original)
        metadata: dict[str, JsonValue] = {"identity_ref": task_identity_reference(original),
                                          "trace_id": original.trace_id}
        authorization.bind(original)
        for index in range(TASK_POLICY.identity_cache_entries):
            authorization.bind(build_test_trusted_context(scope_refs=(), principal_id=f"user_{index}"))
        assert len(authorization._contexts) == TASK_POLICY.identity_cache_entries
        assert owner not in authorization._contexts
        await authorization.snapshot(owner, metadata)
        await authorization.snapshot(owner, metadata)
        assert len(reader.calls) == 2 and task_owner(reader.calls[0]) == owner
        assert reader.calls[0].credential_ref == original.credential_ref
        assert reader.calls[0] is not original
    asyncio.run(scenario())


def test_snapshot_wrong_principal_is_unavailable_integrity_failure() -> None:
    """认证源返回另一个主体只能停止并报告完整性故障，不能永久擦除原任务。"""
    async def scenario() -> None:
        """原测试快照主体与新 owner 不符，区分故障和明确撤权。"""
        authorization = TaskKnowledgeAuthorization(None, identity_reader=_Auth())
        original = build_test_trusted_context(scope_refs=(), principal_id="another")
        authorization.bind(original)
        with pytest.raises(TaskAuthorizationUnavailable):
            await authorization.snapshot(task_owner(original), {
                "identity_ref": task_identity_reference(original), "trace_id": original.trace_id,
            })
    asyncio.run(scenario())


@pytest.mark.parametrize("original_scopes", ((), ("business.read",)))
def test_new_login_refreshes_credentials_without_expanding_original_scope(original_scopes: tuple[str, ...]) -> None:
    """重登更新凭据并交集原任务范围，工具目录保留认证源的当前完整快照。"""
    original = build_test_trusted_context(scope_refs=original_scopes, principal_id="same_owner").model_copy(
        update={"visible_tool_refs": ("Recognition",)})
    current = build_test_trusted_context(scope_refs=("business.read", "ai.conversations.write"),
                                        principal_id="same_owner").model_copy(update={
        "credential_ref": "credential_new", "visible_tool_refs": ("Recognition", "other_tool"),
    })
    authorization = TaskKnowledgeAuthorization(None)
    authorization.bind(current)
    restored = authorization.context(task_owner(original), {
        "identity_ref": task_identity_reference(original), "trace_id": original.trace_id,
    })
    assert restored.credential_ref == "credential_new"
    assert restored.effective_scope.scope_refs == list(original_scopes)
    assert restored.visible_tool_refs == original.visible_tool_refs
    authorization.bind(current.model_copy(update={"visible_tool_refs": (),
        "effective_scope": current.effective_scope.model_copy(update={"scope_refs": []})}))
    reduced = authorization.context(task_owner(original), {
        "identity_ref": task_identity_reference(original), "trace_id": original.trace_id,
    })
    assert reduced.effective_scope.scope_refs == [] and reduced.visible_tool_refs == ()


def test_cached_identity_cannot_bypass_original_task_metadata_integrity() -> None:
    """当前合法登录不能掩盖持久化任务身份损坏。"""
    trusted = build_test_trusted_context(scope_refs=(), principal_id="cached_owner")
    authorization = TaskKnowledgeAuthorization(None)
    authorization.bind(trusted)
    with pytest.raises(TaskAuthorizationUnavailable, match="task_identity_invalid"):
        authorization.context(task_owner(trusted), {"trace_id": trusted.trace_id})


@pytest.mark.parametrize("corruption", ("missing", "wrong_source", "missing_field", "invalid_field"))
def test_corrupt_recovery_identity_is_unavailable_without_calling_authentication(corruption: str) -> None:
    """恢复引用损坏不能伪称认证源已撤权，也不能把损坏字段交给认证源。"""
    async def scenario() -> None:
        """缓存为空模拟重启，四种损坏均在当前认证调用前停止。"""
        class Reader(_Auth):
            """损坏引用不得驱动任何外部认证调用。"""

            async def current_knowledge_access_snapshot(self, context: TrustedContext) -> CurrentUserAccessSnapshotV1:
                """若调用发生，说明恢复校验已被绕过。"""
                raise AssertionError("损坏的任务身份不能交给认证源")

        trusted = build_test_trusted_context(scope_refs=(), principal_id="recovery_owner")
        value = task_identity_reference(trusted)
        if corruption == "wrong_source":
            value["source"] = "unknown"
        elif corruption == "missing_field":
            value.pop("credential_ref")
        elif corruption == "invalid_field":
            value["permission_epoch"] = {}
        metadata: dict[str, JsonValue] = {"trace_id": trusted.trace_id}
        if corruption != "missing":
            metadata["identity_ref"] = value
        authorization = TaskKnowledgeAuthorization(None, identity_reader=Reader())
        with pytest.raises(TaskAuthorizationUnavailable, match="task_identity_invalid"):
            await authorization.snapshot(task_owner(trusted), metadata)
    asyncio.run(scenario())
