"""验证“编辑后重新发送”仅从当前会话的原任务读取附件和资料范围。"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI, Request, Response
from httpx2 import ASGITransport, AsyncClient

from agent_contracts.knowledge.primitives import new_uuidv7_v1
from app.application.conversation.attachments import ConversationAttachments
from app.application.conversation.flow_state import MessageFlowContext
from app.application.tasks.authorization import TaskKnowledgeAuthorization, task_owner
from app.application.tasks.service import TaskService
from app.application.tasks.user import TaskUserUseCases
from app.schemas.attachments import AttachmentData, MessageAttachment
from app.schemas.conversation import ConversationMessageDisplay, NewTaskInteraction, WorkbenchMessageCreate
from business_workbench.tasks import register_task_routes
from business_workbench.transport import BUSINESS_WORKBENCH_CONVERSATIONS_PATH
from tests.integration.tasks.support import _run
from tests.unit.conversation.conversation_api_test_support import (
    _stored_conversation,
    _stored_user_message,
    _trusted_context,
)
from tests.unit.tasks.support import _UnusedTaskConversationAccess


@dataclass
class _Services:
    """只装配本例需要的任务应用用例。"""

    tasks: TaskUserUseCases


@pytest.mark.anyio
@pytest.mark.parametrize("field", ["attachment_refs", "offered_attachment_refs", "recent_attachment_refs"])
async def test_rerun_materials_http_reads_only_the_selected_task_files(field: str) -> None:
    """同一账号的另一会话也不能用此任务引用读取原附件或资料范围。"""
    trusted = _trusted_context()
    owner = task_owner(trusted)
    space, source = new_uuidv7_v1(), new_uuidv7_v1()
    original = _run(owner=owner).model_copy(update={
        "metadata": {"conversation_id": "conversation_original", "knowledge_mode": "required", "space_ref": space,
                     field: ["attachment_original"]},
        "source_scope": (source,),
    })
    task_service = Mock(spec=TaskService)
    task_service.get.return_value = original
    attachments = Mock(spec=ConversationAttachments)
    attachments.get.return_value = AttachmentData(
        attachment_ref="attachment_original", conversation_id="conversation_original", filename="原图.png",
        media_type="image/png", size_bytes=80, sha256="a" * 64, state="attached", expires_at=None,
    )
    app = FastAPI()
    cases = TaskUserUseCases(task_service, TaskKnowledgeAuthorization(None), _UnusedTaskConversationAccess(),
                            attachments=attachments)
    register_task_routes(app, _Services(cases), lambda _request: trusted)

    @app.middleware("http")
    async def trace(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        """只提供真实路由需要的请求追踪值。"""
        request.state.trace_id = trusted.trace_id
        return await call_next(request)

    async with AsyncClient(transport=ASGITransport(app), base_url="http://test.invalid") as client:
        suffix = f"/tasks/{original.task_ref}/rerun-materials"
        wrong = await client.get(BUSINESS_WORKBENCH_CONVERSATIONS_PATH + "/other_conversation" + suffix)
        assert wrong.status_code == 404
        attachments.get.assert_not_awaited()
        current = await client.get(BUSINESS_WORKBENCH_CONVERSATIONS_PATH + "/conversation_original" + suffix)
    assert current.status_code == 200 and current.headers["Cache-Control"] == "no-store"
    recent_only = field == "recent_attachment_refs"
    assert current.json()["data"] == {
        "task_ref": original.task_ref, "conversation_id": "conversation_original",
        "attachments": [] if recent_only else [{"attachment_ref": "attachment_original", "filename": "原图.png"}],
        "knowledge": {"mode": "required", "space_ref": space, "source_refs": [source]},
    }
    task_service.get.assert_awaited_with(owner, original.task_ref)
    if recent_only:
        attachments.get.assert_not_awaited()
    else:
        attachments.get.assert_awaited_once_with(trusted, "conversation_original", "attachment_original")


def test_rerun_without_selected_files_does_not_adopt_recent_files() -> None:
    """原附件移除后发送空选择；普通新消息仍可使用本会话的最近附件。"""
    trusted = _trusted_context()
    conversation = _stored_conversation("conversation_original")
    recent = _stored_user_message("recent", "另一份材料")
    conversation.messages.append(replace(recent, display=ConversationMessageDisplay(
        attachments=[MessageAttachment(attachment_ref="attachment_newer", filename="later.pdf")],
    )))
    request = WorkbenchMessageCreate(message_text="重新核对", interaction=NewTaskInteraction(origin_task_ref="origin"))
    flow = MessageFlowContext(
        authorization_space_ref=conversation.authorization_space_ref, conversation_id=conversation.conversation_id,
        request=request, trace_id=trusted.trace_id, trusted_context=trusted, conversation=conversation,
        user_message_id="resend", accepted_at=recent.created_at, idempotency_key_ref=None,
        idempotency_request_hash=None, execution_ref="execution",
    )
    assert flow.attachment_refs == []
    explicit = WorkbenchMessageCreate(message_text="重新核对", interaction=request.interaction,
                                      attachment_refs=["attachment_original"])
    assert replace(flow, request=explicit).attachment_refs == ["attachment_original"]
    assert replace(flow, request=WorkbenchMessageCreate(message_text="新问题")).attachment_refs == ["attachment_newer"]
