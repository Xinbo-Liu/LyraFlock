"""协调来源登记、控制受理和原操作接续；身份与宿主事实由入口适配器提供。"""

import logging
from collections.abc import Awaitable, Callable
from time import monotonic

from business_workbench.management_contracts import (
    MANAGEMENT_COMMAND_POLICIES,
    KnowledgeManagementError,
    ManagementOperationOrigin,
)
from business_workbench.operation_contracts import OperationExecution, OperationRuntimePort
from knowledge_base.domain.execution.storage_capacity import ImportWaitReason
from knowledge_base.domain.governance.control import (
    AdministrativeCommandRequestV1,
    OperationCommandTypeV1,
    OperationFollowUpV1,
    OperationStateV1,
    OperationStatusV1,
)
from knowledge_base.domain.governance.management import ManagementQueryV1
from knowledge_base.domain.governance.management_access_context import ManagementAccessContextV1
from knowledge_base.domain.governance.management_catalog import ManagementCatalogV1
from knowledge_base.ports.control import KnowledgeControlApplicationPort
from knowledge_base.ports.errors import KnowledgeReadError


class KnowledgeManagementCoordinator:
    """只消费可信主体登记、控制端口和有限宿主动作，不持有账户库或可执行路径。"""

    def __init__(
        self, control: KnowledgeControlApplicationPort, runtime: OperationRuntimePort, *,
        next_imports: Callable[[], Awaitable[tuple[str, ...]]], caller_uid: int | None,
    ) -> None:
        self._service, self._runtime, self._caller_uid = control, runtime, caller_uid
        self._next_imports = next_imports
        self._import_wait: tuple[ImportWaitReason, float] | None = None

    @property
    def import_wait_reason(self) -> ImportWaitReason | None:
        """返回本实例最近确认的资源阻断，过期后由队首文件重新探测。"""
        if self._import_wait is not None and monotonic() < self._import_wait[1]:
            return self._import_wait[0]
        return None

    async def page(self, query: ManagementQueryV1) -> ManagementCatalogV1:
        """每页读取当前权威目录，缺少管理上下文时拒绝。"""
        if query.authority is None:
            raise KnowledgeManagementError("management_access_context_required", 403)
        return await self._service.read_management_page(query)

    async def status(self, operation_ref: str, *, authority: ManagementAccessContextV1) -> OperationStatusV1:
        """按本次可信主体重新读取原操作状态。"""
        return await self._service.read_status(operation_ref, authority=authority)

    async def accept(
        self, command: AdministrativeCommandRequestV1, *, origin: ManagementOperationOrigin,
    ) -> OperationStatusV1:
        """登记失败不进入核心；未取得回执不唤醒，已受理回执不因唤醒失败撤回。"""
        if self._caller_uid is None:
            raise KnowledgeManagementError("knowledge_environment_unavailable")
        await origin.bind(command.operation_ref, command.request_digest)
        status = await self._service.accept(command, caller_uid=self._caller_uid, authority=origin.authority)
        # 单文件、批次和重试的受理均可立即返回，实际唤醒统一按数据库的队首顺序执行。
        if (status.command_type is not OperationCommandTypeV1.IMPORT_PACKAGE_ACCEPT
                and self._service.plan_continuation(status).wake_after_accept):
            try:
                await self.resume(status)
            except KnowledgeManagementError as error:
                # 当前没有可唤醒工作时，原受理回执仍然有效。
                if error.reason != "knowledge_operation_has_no_background_action":
                    logging.getLogger(__name__).warning(
                        "management_followup_unavailable operation_ref=%s", command.operation_ref,
                    )
        return status

    async def execution(self, status: OperationStatusV1) -> list[OperationExecution]:
        """控制计划决定观察对象和接续资格，宿主适配器只返回执行事实。"""
        plan = self._service.plan_continuation(status)
        observations = await self._runtime.inspect(plan.actions)
        policy = MANAGEMENT_COMMAND_POLICIES.get(status.command_type.value)
        for result in observations:
            result.can_resume = (
                policy is not None and policy.can_resume and plan.can_resume
                and result.state in {"failed", "not_started", "stopped"}
            )
        return observations

    async def resume(
        self, status: OperationStatusV1, *, follow_up: OperationFollowUpV1 | None = None,
    ) -> ImportWaitReason | None:
        """按本轮控制面读取的依赖事实唤醒原操作，领取时仍由控制面复核。"""
        plan = self._service.plan_continuation(status)
        if plan.failure_code is not None:
            raise KnowledgeManagementError(plan.failure_code, 409)
        new_import = (status.command_type is OperationCommandTypeV1.IMPORT_PACKAGE_ACCEPT
                      and status.state is OperationStateV1.ACCEPTED)
        try:
            if new_import:
                if (wait := self.import_wait_reason) is not None:
                    return wait
                if status.operation_ref not in await self._next_imports():
                    return None
            if follow_up is None:
                follow_up = await self._service.read_follow_up(status.operation_ref)
        except (KnowledgeReadError, OSError):
            raise KnowledgeManagementError("management_followup_unavailable", 503, status.operation_ref) from None
        plan = self._service.plan_continuation(status, follow_up=follow_up)
        if plan.failure_code is not None:
            raise KnowledgeManagementError(plan.failure_code, 409)
        try:
            wait = await self._runtime.wake(plan.actions)
            if new_import:
                self._import_wait = (wait, monotonic() + 30) if wait is not None else None
            return wait
        except OSError:
            raise KnowledgeManagementError("management_followup_unavailable", 503, status.operation_ref) from None
