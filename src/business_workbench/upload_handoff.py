"""工作台上传交接的唯一协调者；PG 受理事实优先，本地账本只记录交接。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Protocol

from agent_contracts.foundation.exceptions import await_owned_task, create_boundary_task
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from agent_contracts.observability.phases import observe_runtime_phase_v1
from business_workbench.management_contracts import (
    KnowledgeIntakePort,
    KnowledgeManagementError,
    ManagementOperationOrigin,
    resolve_knowledge_space,
)
from business_workbench.upload_contracts import UploadReconfirmation, UploadView
from business_workbench.uploads import UploadStore
from knowledge_base.domain.governance.control import (
    AdministrativeCommandRequestV1,
    OperationCommandTypeV1,
    OperationStatusV1,
    parse_canonical_administrative_request_v1,
)
from knowledge_base.domain.governance.management import ManagementQueryV1, ManagementViewV1
from knowledge_base.domain.governance.management_access_context import ManagementAccessContextV1, ManagementRoleV1
from knowledge_base.domain.governance.management_catalog import SpaceCatalogRowV1
from knowledge_base.ports.errors import (
    KnowledgeReadError,
    KnowledgeReadFailureV1,
)


class ImportPreparationPort(Protocol):
    """宿主交接只接受上传引用，不接收路径、数据库凭据或任意参数。"""

    async def prepare(self, upload_ref: str) -> str:
        """交接已完成的上传，返回经核实的内容摘要。"""
        ...


def import_command(operation_ref: str, space_ref: str, revision: str, digest: str) -> AdministrativeCommandRequestV1:
    """入队登记与后台提交按同一组不可变字段形成命令和摘要。"""
    return parse_canonical_administrative_request_v1(canonical_json_bytes_v1({
        "schema_version": 1, "operation_ref": operation_ref, "command_type": "import_package.accept.v1",
        "space_ref": space_ref, "expected_access_revision": revision, "payload": {"manifest_digest": digest},
    }))


def matches_import_receipt(status: OperationStatusV1, upload: UploadView, manifest_digest: str) -> bool:
    """首次受理与重放都核对原操作、空间、命令和资料包。"""
    return (status.operation_ref == upload.operation_ref and status.space_ref == upload.space_ref
            and status.command_type is OperationCommandTypeV1.IMPORT_PACKAGE_ACCEPT
            and status.status_detail.to_json_object().get("import_manifest_digest") == manifest_digest)


class UploadHandoffCoordinator:
    """按原上传身份对账、准备及受理；认证适配器只交付当前管理主体与来源登记能力。"""

    def __init__(
        self, *, store: UploadStore | None, management: KnowledgeIntakePort | None,
        preparation: ImportPreparationPort | None,
        authorize: Callable[[], Awaitable[ManagementOperationOrigin]], require_capability: Callable[[], None],
    ) -> None:
        self._store, self._management, self._preparation = store, management, preparation
        self._authorize, self._require_capability = authorize, require_capability

    def storage(self) -> UploadStore:
        """返回上传账本；未装配时报告环境不可用。"""
        if self._store is None:
            raise KnowledgeManagementError("knowledge_environment_unavailable")
        return self._store

    async def require_space(
        self, space_ref: str, authority: ManagementAccessContextV1, *, analysis_only: bool = False,
    ) -> tuple[KnowledgeIntakePort, SpaceCatalogRowV1]:
        """按当前主体和产品用途解析空间；未附使用依据的受限分析只允许组织私有空间。"""
        self._require_capability()
        if self._management is None:
            raise KnowledgeManagementError("knowledge_not_configured", 409)
        _, space = await resolve_knowledge_space(self._management, authority, space_ref)
        if space.audience_kind.value == "platform_public" and authority.role is not ManagementRoleV1.PLATFORM_ADMIN:
            raise KnowledgeManagementError("management_capability_denied", 403)
        if analysis_only and space.audience_kind.value != "organization_private":
            raise KnowledgeManagementError("upload_requires_private_space", 422)
        return self._management, space


    async def submit(self, upload_ref: str) -> UploadView:
        """先查原操作并准备包；重新认证且账户、组织一致后受理，最后补本地标记。"""
        origin = await self._authorize()
        authority = origin.authority
        account = authority.actor.user_account_ref
        view = await self.storage().read(upload_ref, account)
        if view.state in {"accepted", "queued"}:
            # 本地交接标记不是授权事实；重放也须经过当前组织的空间读取边界。
            await self.require_space(view.space_ref, authority)
            return view
        draft, package = await self.storage().import_request(upload_ref, account)
        service, _ = await self.require_space(package.space_ref, authority,
                                      analysis_only=any(item.rights_basis_ref is None for item in package.objects))
        if await self._was_accepted(service, view, package.manifest_digest, authority):
            return await self.storage().mark_accepted(upload_ref, account)
        if draft.source_ref is not None and draft.public_rights is None:
            matches = await service.page(ManagementQueryV1(
                ManagementViewV1.CONTENT_MATCH, authority.actor.organization_context_ref, package.space_ref,
                subject_ref=draft.source_ref, limit=1, content_digest=view.content_digest, authority=authority,
            ))
            if matches.view != "content_match":
                raise KnowledgeManagementError("knowledge_catalog_view_conflict")
            if matches.items:
                raise KnowledgeManagementError(
                    "upload_content_already_exists", 409, draft.operation_ref, draft.source_ref,
                )
        with observe_runtime_phase_v1("upload_prepare", operation_ref=view.operation_ref):
            digest = await await_owned_task(create_boundary_task(self._prepare_upload(upload_ref, account)))
        if digest != package.manifest_digest:
            raise KnowledgeManagementError("upload_handoff_identity_conflict", 409)
        current_origin = await self._authorize()
        current_actor = current_origin.authority.actor
        if (current_actor.user_account_ref != account
                or current_actor.organization_context_ref != authority.actor.organization_context_ref):
            raise KnowledgeManagementError("upload_handoff_identity_conflict", 409)
        command = import_command(draft.operation_ref, package.space_ref, draft.expected_access_revision, digest)
        if draft.batch_ref is not None:
            await current_origin.bind(command.operation_ref, command.request_digest)
            return await self.storage().enqueue(upload_ref, account, draft.expected_access_revision)
        status = await service.accept(command, origin=current_origin)
        if not matches_import_receipt(status, view, digest):
            raise KnowledgeManagementError("upload_handoff_identity_conflict", 409)
        return await self.storage().mark_accepted(upload_ref, account)


    async def _prepare_upload(self, upload_ref: str, account_ref: str) -> str:
        """运行身份领取发布租约；固定准备进程退出后按原代次释放。"""
        preparation = self._preparation
        if preparation is None:
            raise KnowledgeManagementError("upload_handoff_unavailable")
        lease = await self.storage().begin_publication(upload_ref, account_ref)
        try:
            return await preparation.prepare(upload_ref)
        finally:
            await self.storage().release_publication(lease)

    @staticmethod
    async def _was_accepted(
        service: KnowledgeIntakePort, view: UploadView, manifest_digest: str, authority: ManagementAccessContextV1,
    ) -> bool:
        """只把缺行视作尚未受理；不可用、损坏或未知结果继续传播，保留原上传身份。"""
        try:
            operation = await service.status(view.operation_ref, authority=authority)
        except KnowledgeReadError as error:
            if error.reason is KnowledgeReadFailureV1.NOT_FOUND:
                return False
            raise
        if not matches_import_receipt(operation, view, manifest_digest):
            raise KnowledgeManagementError("upload_handoff_identity_conflict", 409)
        return True


    async def confirm_revision(self, upload_ref: str, body: UploadReconfirmation) -> UploadView:
        """资料信息继续可见，操作者确认刷新后的修订；已受理上传只返回原关联。"""
        origin = await self._authorize()
        authority = origin.authority
        account = authority.actor.user_account_ref
        view = await self.storage().read(upload_ref, account)
        service, _ = await self.require_space(view.space_ref, authority)
        if view.state == "accepted":
            return view
        _, package = await self.storage().import_request(upload_ref, account)
        if await self._was_accepted(service, view, package.manifest_digest, authority):
            return await self.storage().mark_accepted(upload_ref, account)
        page = await service.page(ManagementQueryV1(
            ManagementViewV1.SPACE, authority.actor.organization_context_ref, view.space_ref,
            authority=authority))
        if page.view != "space" or not page.items:
            raise KnowledgeManagementError("knowledge_space_unavailable", 404)
        current = page.items[0]
        if (current.access_revision != body.expected_access_revision or current.pending_access_revision
                or current.state != "active"):
            raise KnowledgeManagementError("space_access_revision_conflict", 409)
        return await self.storage().confirm_access_revision(
            upload_ref,
            account,
            expected_upload_revision=body.expected_upload_revision,
            access_revision=body.expected_access_revision,
        )
