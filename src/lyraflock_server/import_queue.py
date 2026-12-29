"""推进已完成交接准备的工作台批量上传，复用原操作身份、后台单元和阶段记录。"""

import time
from collections.abc import Awaitable
from datetime import datetime

from agent_contracts.observability.phases import write_runtime_phase_v1
from app.application.tasks.upload_questions import UploadImportOutcomes, UploadQuestionSources
from app.observability.diagnostics import emit_internal_failure
from app.observability.tracing import create_trace_id
from business_workbench.accounts import AccountError, AccountStore
from business_workbench.management_contracts import (
    KnowledgeManagementError,
    KnowledgeManagementPort,
    resolve_knowledge_space,
)
from business_workbench.operation_access import WorkbenchOperationAccess
from business_workbench.preview import read_preview_page
from business_workbench.preview_io import MaterialContentReader
from business_workbench.upload_contracts import UploadView
from business_workbench.upload_handoff import import_command, matches_import_receipt
from business_workbench.uploads import QueueResult, UploadStore
from knowledge_base.domain.execution.storage_capacity import ImportWaitReason
from knowledge_base.domain.governance.control import OperationCommandTypeV1, OperationProgressPhaseV1, OperationStateV1
from knowledge_base.domain.governance.management import ManagementQueryV1, ManagementViewV1
from knowledge_base.domain.governance.management_access_context import ManagementRoleV1
from knowledge_base.ports.control import ImportQueuePort, KnowledgeControlApplicationPort
from knowledge_base.ports.errors import (
    KnowledgeCommandError,
    KnowledgeCommandFailureV1,
    KnowledgeReadError,
    KnowledgeReadFailureV1,
)
from knowledge_base.ports.preview import SourcePreviewCatalogPortV1
from knowledge_base.ports.publication import PublicationRepositoryPortV1


class UploadQuestionReceipts:
    """把已收到的工作台文件绑定到知识原操作；会话只取得版本身份和明确结果。"""

    def __init__(self, uploads: UploadStore, control: KnowledgeControlApplicationPort) -> None:
        self._uploads, self._control = uploads, control

    async def bind_received_uploads(
        self, account_ref: str, operation_refs: tuple[str, ...],
    ) -> UploadQuestionSources | None:
        """使用原账户的已收件记录解析目标版本。"""
        return await self._uploads.bind_received_uploads(account_ref, operation_refs)

    async def import_outcomes(
        self, account_ref: str, selection: UploadQuestionSources,
    ) -> UploadImportOutcomes:
        """只采信本批原操作的明确结果；尚未进入控制面的文件可继续等待。"""
        staged = await self._uploads.handoff_outcomes(account_ref, selection)
        if any(row.failed for row in staged.values()):
            return UploadImportOutcomes(failed=True)
        imported: set[str] = set()
        manual: set[str] = set()
        publications: dict[str, list[str]] = {}
        for version in selection.versions:
            try:
                status = await self._control.read_status(version.operation_ref)
            except KnowledgeReadError as error:
                if error.reason is KnowledgeReadFailureV1.NOT_FOUND:
                    if version.operation_ref not in staged:
                        return UploadImportOutcomes(failed=True)
                    continue
                raise
            if (status.operation_ref != version.operation_ref or status.space_ref != selection.space_ref
                    or status.command_type.value != "import_package.accept.v1"):
                raise RuntimeError("upload_question_receipt_mismatch")
            if status.state in {OperationStateV1.FAILED_RETRYABLE, OperationStateV1.FAILED_TERMINAL}:
                return UploadImportOutcomes(failed=True)
            if status.state is OperationStateV1.SUCCEEDED:
                imported.add(version.operation_ref)
                handoff = staged.get(version.operation_ref)
                if not handoff or handoff.pending_rule:
                    continue
                if handoff.publication_ref:
                    publications.setdefault(handoff.publication_ref, []).append(version.operation_ref)
                else:
                    manual.add(version.operation_ref)
        for parent, operations in publications.items():
            status = await self._control.read_status(parent)
            if (status.operation_ref != parent or status.space_ref != selection.space_ref
                    or status.command_type is not OperationCommandTypeV1.SPACE_PUBLICATION):
                raise RuntimeError("upload_question_publication_mismatch")
            progress = status.status_detail.progress
            if (progress.phase in {OperationProgressPhaseV1.BLOCKED, OperationProgressPhaseV1.WAITING_REVIEW}
                    or progress.reason_code == "publication_stopped"):
                manual.update(operations)
        return UploadImportOutcomes(frozenset(imported), frozenset(manual))


class ImportQueue:
    """数据库中的上传行持有排队意图，知识控制面的原操作决定能否推进下一份。"""

    def __init__(
        self,
        uploads: UploadStore,
        accounts: AccountStore,
        control: KnowledgeControlApplicationPort,
        queue: ImportQueuePort,
        management: KnowledgeManagementPort,
        *,
        publications: PublicationRepositoryPortV1,
        caller_uid: int | None,
    ) -> None:
        self._uploads, self._accounts = uploads, accounts
        self._control, self._management = control, management
        self._queue = queue
        self._publications = publications
        self._caller_uid = caller_uid
        self._wake_after: dict[str, float] = {}

    async def reconcile(self) -> bool:
        """核对上传交接。控制面返回非空发布集合时通知调度器，首次冻结和回执重放均可触发。"""
        await self._attempt(self._uploads.advance_queue(self._try_handoff))
        batches = await self._attempt(self._uploads.pending_rule_uploads())
        frozen = False
        for batch in batches or ():
            accepted = await self._attempt(self._publications.offer_uploads(
                batch.publication_ref, batch.space_ref, batch.rule_ref, batch.operations,
            ))
            if accepted is not None:
                # 控制面已冻结的原发布可以立即推进。本地回执失败时下轮重放同一集合。
                frozen = frozen or bool(accepted)
                await self._attempt(self._uploads.finish_rule_offer(batch, accepted=accepted))
        return frozen

    async def _attempt[T](self, action: Awaitable[T]) -> T | None:
        """每项持久交接独立恢复，单项暂时失败不阻塞其他已就绪的工作。"""
        try:
            return await action
        except (RuntimeError, OSError, ValueError) as error:
            emit_internal_failure(error, trace_id=create_trace_id(), operation_id="file-import-queue.periodic",
                                  context={"failure_stage": "periodic_maintenance"})
            return None

    async def wake_next(self) -> None:
        """按数据库给出的空余名额唤醒原操作，丢失宿主回执后可重新核对。"""
        if self._management.import_wait_reason is not None:
            return
        ready = await self._attempt(self._queue.next_workbench_imports())
        if ready is None:
            return
        now = time.monotonic()
        self._wake_after = {ref: after for ref, after in self._wake_after.items() if ref in ready and after > now}
        for ref in ready:
            if ref not in self._wake_after and await self._attempt(self._wake_import(ref)) is not None:
                return

    async def _wake_import(self, ref: str) -> ImportWaitReason | None:
        """已唤醒的文件按操作限频。共享容量不足时整批等待下一次宿主检查。"""
        status = await self._control.read_status(ref)
        if status.state is OperationStateV1.ACCEPTED:
            wait = await self._management.resume(status)
            if wait is None:
                self._wake_after[ref] = time.monotonic() + 30
            return wait
        return None

    async def _try_handoff(self, upload: UploadView, digest: str, siblings: tuple[str, ...]) -> QueueResult | None:
        """缺少控制面回执时保留该上传的状态，继续核对其余操作。"""
        return await self._attempt(self._advance(upload, digest, siblings))

    async def _advance(self, upload: UploadView, digest: str, siblings: tuple[str, ...]) -> QueueResult:
        """只提交已经登记并仍有权限的原命令；已受理操作只观察或唤醒。"""
        command = import_command(upload.operation_ref, upload.space_ref, upload.expected_access_revision, digest)
        try:
            status = await self._control.read_status(upload.operation_ref)
        except KnowledgeReadError as error:
            if error.reason is not KnowledgeReadFailureV1.NOT_FOUND or upload.state != "queued":
                raise
            try:
                actor = await self._accounts.read_operation_actor(
                    operation_ref=upload.operation_ref,
                    request_digest=command.request_digest,
                )
                authority = await WorkbenchOperationAccess(
                    self._accounts,
                    operation_ref=upload.operation_ref,
                    actor=actor,
                ).current_management_access_context()
                _, space = await resolve_knowledge_space(self._management, authority, upload.space_ref)
                if (
                    space.audience_kind.value == "platform_public"
                    and authority.role is not ManagementRoleV1.PLATFORM_ADMIN
                ):
                    return "ready_to_accept", "upload_access_revoked"
                if self._caller_uid is None:
                    raise KnowledgeManagementError("knowledge_environment_unavailable")
                revision = str(space.access_revision)
                if (siblings and revision != upload.expected_access_revision
                        and await self._queue.batch_owns_revisions(
                            upload.space_ref, upload.expected_access_revision, revision, siblings,
                        )):
                    revised = import_command(upload.operation_ref, upload.space_ref, revision, digest)
                    await self._accounts.bind_batch_revision(
                        upload.operation_ref, command.request_digest, revised.request_digest,
                    )
                    command = revised
                status = await self._control.accept(command, caller_uid=self._caller_uid, authority=authority)
            except (AccountError, KnowledgeManagementError) as denied:
                if denied.status not in {403, 404}:
                    raise
                return "ready_to_accept", "upload_access_revoked"
            except KnowledgeCommandError as rejected:
                if rejected.reason is not KnowledgeCommandFailureV1.REJECTED:
                    raise
                return "ready_to_accept", rejected.failure_code or "upload_submission_rejected"
        if not matches_import_receipt(status, upload, digest):
            return "ready_to_accept", "upload_handoff_identity_conflict"
        if status.state in {OperationStateV1.ACCEPTED, OperationStateV1.RUNNING, OperationStateV1.RESULT_UNKNOWN}:
            return "analyzing", None
        if status.completed_at and upload.created_at:
            elapsed = status.completed_at - datetime.fromisoformat(upload.created_at)
            write_runtime_phase_v1(
                "upload_to_import_end",
                "completed" if status.state is OperationStateV1.SUCCEEDED else "failed",
                operation_ref=upload.operation_ref,
                duration_ms=int(elapsed.total_seconds() * 1000),
            )
        return "accepted", status.failure_code


class ImportPreviewObserver:
    """独立轮询首次预览；正文读取不占用导入队列的推进周期。"""

    def __init__(
        self, accounts: AccountStore, queue: ImportQueuePort, management: KnowledgeManagementPort,
        catalog: SourcePreviewCatalogPortV1, material_reader: MaterialContentReader,
    ) -> None:
        self._accounts, self._queue, self._management = accounts, queue, management
        self._catalog, self._material_reader = catalog, material_reader

    async def run_once(self, *, current_time: datetime | None = None) -> None:
        """暂时的目录、正文或连接故障保留下一轮的核验资格。"""
        try:
            await self._observe()
        except (OSError, RuntimeError, ValueError) as error:
            emit_internal_failure(error, trace_id=create_trace_id(), operation_id="file-import-preview.periodic",
                                  context={"failure_stage": "periodic_maintenance"})

    async def _observe(self) -> None:
        """即使浏览器已关闭，也用原账户的当前权限实际查询预览所需的资料版本。"""
        probe = await self._queue.claim_import_preview()
        if probe is None:
            return
        try:
            actor = await self._accounts.read_operation_actor(
                operation_ref=probe.operation_ref, request_digest=probe.request_digest,
            )
            access = WorkbenchOperationAccess(self._accounts, operation_ref=probe.operation_ref, actor=actor)
            authority = await access.current_management_access_context()
            versions: set[str] = set()
            after = None
            while True:
                page = await self._management.page(ManagementQueryV1(
                    ManagementViewV1.ANALYSIS, authority.actor.organization_context_ref, probe.space_ref,
                    probe.package_ref, after_ref=after, authority=authority,
                ))
                if page.view != "analysis":
                    raise RuntimeError("knowledge_catalog_view_conflict")
                versions.update(item.source_version_ref for item in page.items)
                after = page.next_after_ref
                if after is None or len(versions) > 1:
                    break
            if len(versions) != 1:
                return
            page_content = await read_preview_page(
                self._catalog, self._material_reader, access.current_preview_snapshot, probe.space_ref, versions.pop(),
            )
            if page_content.items:
                await self._queue.finish_import_preview(probe.space_ref, probe.package_ref, readable=True)
        except KnowledgeManagementError as error:
            if error.status not in {403, 404, 409}:
                raise
            # 资料授权或内容可能仍在生效，等待下次有界核验。
        except AccountError as error:
            if error.status not in {403, 404}:
                raise
            await self._queue.finish_import_preview(probe.space_ref, probe.package_ref, readable=False)
