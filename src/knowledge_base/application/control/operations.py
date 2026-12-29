"""控制命令受理与只读状态应用服务。"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager, AsyncExitStack

from agent_contracts.knowledge.primitives import KnowledgeContractError
from agent_contracts.knowledge.purpose import KnowledgeUsePolicyV1
from agent_contracts.runtime.model_configuration import TaskModelBinding
from knowledge_base.application.control.continuation import operation_continuation_plan_v1
from knowledge_base.domain.governance.control import (
    ACTIVE_ADMINISTRATIVE_COMMANDS_V1,
    AdministrativeCommandRequestV1,
    AdministrativeCommandTypeV1,
    ControlTransactionIsolationV1,
    OperationFollowUpV1,
    OperationStatusV1,
    SpaceRegisterPayloadV1,
    operation_command_type_for_administrative_v1,
    require_caller_uid_v1,
    require_operation_ref_v1,
)
from knowledge_base.domain.governance.management import ManagementQueryV1
from knowledge_base.domain.governance.management_access_context import ManagementAccessContextV1
from knowledge_base.domain.governance.management_catalog import ManagementCatalogV1
from knowledge_base.domain.governance.operation_continuation import OperationContinuationPlanV1
from knowledge_base.ports.control import (
    ControlOperationRepositoryPort,
)
from knowledge_base.ports.errors import (
    KnowledgeReadError,
    KnowledgeReadFailureV1,
)


class ControlRepositoryIntegrityError(RuntimeError):
    """控制端口返回的身份或状态与本次调用不一致。"""


class KnowledgeControlService:
    """编排可受理命令、权威操作状态与接续计划；真实调用者认证由受信入口负责。"""

    def __init__(
        self,
        repository: ControlOperationRepositoryPort,
        *, use_policy: KnowledgeUsePolicyV1,
        resolve_model: Callable[[], AbstractAsyncContextManager[TaskModelBinding]] | None = None,
    ) -> None:
        """绑定唯一控制操作仓储，不接收可替换的命令执行器。

        参数:
            repository（ControlOperationRepositoryPort）表示原子受理命令并读取身份与授权状态的数据库端口。
            use_policy（KnowledgeUsePolicyV1）表示组合根固定的产品用途支持规则，业务请求不能替换。
            resolve_model 提供首次评测受理期间持有的模型绑定。
                原操作已有绑定时直接复用，缺少新绑定提供者时拒绝评测。
        """

        if type(use_policy) is not KnowledgeUsePolicyV1:
            raise TypeError("knowledge control requires a trusted use policy")
        self._use_policy = use_policy
        self._repository = repository
        self._resolve_model = resolve_model

    def plan_continuation(
        self, status: OperationStatusV1, *, follow_up: OperationFollowUpV1 | None = None,
    ) -> OperationContinuationPlanV1:
        """共享状态决定观察上限，执行使用当前后续事实收窄同一计划。"""
        return operation_continuation_plan_v1(status, follow_up=follow_up)

    async def accept(
        self,
        request: AdministrativeCommandRequestV1,
        *,
        caller_uid: int,
        authority: ManagementAccessContextV1 | None = None,
    ) -> OperationStatusV1:
        """原子受理状态变更，并在提交前复核数据库返回的业务身份。

        参数:
            request（AdministrativeCommandRequestV1）表示已经解析为冻结 DTO 的管理命令。
            caller_uid（int）表示受信入口确定的实际 Linux 调用者 UID；工作台账户身份由操作来源记录关联。
            authority（ManagementAccessContextV1 | None）表示入口提供的管理主体，适用范围与调用权限由仓储核验。

        返回:
            OperationStatusV1: 数据库提交后与请求操作及空间身份一致的初始状态。
        """

        if request.command_type not in ACTIVE_ADMINISTRATIVE_COMMANDS_V1:
            raise RuntimeError("administrative_command_unavailable")
        if (isinstance(request.payload, SpaceRegisterPayloadV1)
                and not self._use_policy.allows(request.payload.use_context)):
            raise KnowledgeContractError("knowledge_use_context_unsupported")
        trusted_uid = require_caller_uid_v1(caller_uid)
        # 模型锁须在知识库事务提交后释放，幂等重放不重新选模。
        async with (
            AsyncExitStack() as model_lock,
            self._repository.transaction(ControlTransactionIsolationV1.READ_COMMITTED) as transaction,
        ):
            model_binding = None
            if request.command_type is AdministrativeCommandTypeV1.KNOWLEDGE_VERSION_EVALUATE:
                model_binding = await transaction.read_evaluation_model_binding(
                    request.operation_ref, request.request_digest)
                if model_binding is None:
                    if self._resolve_model is None:
                        raise RuntimeError("evaluation_model_configuration_unavailable")
                    model_binding = await model_lock.enter_async_context(self._resolve_model())
            record = await transaction.apply_administrative_command(
                request,
                caller_uid=trusted_uid,
                verified_backup_inventories=None,
                authority=authority,
                model_binding=model_binding,
            )
            status = record.status
            if status.operation_ref != request.operation_ref:
                raise ControlRepositoryIntegrityError("控制端口返回了其他 operation_ref")
            expected_operation_type = operation_command_type_for_administrative_v1(request.command_type)
            if status.command_type is not expected_operation_type:
                raise ControlRepositoryIntegrityError("控制端口返回了其他 command_type")
            self._require_matching_space(request, status)
        return status

    async def read_management_page(self, query: ManagementQueryV1) -> ManagementCatalogV1:
        """委托权威目录读取页，不在工作台复制资料、版本和操作表。"""
        return await self._repository.read_management_page(query)

    async def read_status(
        self, operation_ref: str, *, authority: ManagementAccessContextV1 | None = None,
    ) -> OperationStatusV1:
        """读取既有操作状态，不构造状态变更请求。

        参数:
            operation_ref（str）表示待查询且必须为规范 UUIDv7 的操作引用。
            authority（ManagementAccessContextV1 | None）表示入口提供的当前管理主体，由仓储核对原操作的读取权限。

        返回:
            OperationStatusV1: 与请求引用完全一致的数据库权威操作状态。
        """

        expected_ref = require_operation_ref_v1(operation_ref)
        status = await self._repository.read_operation_status(expected_ref, authority=authority)
        if status.operation_ref != expected_ref:
            raise KnowledgeReadError(KnowledgeReadFailureV1.INTEGRITY_FAILED)
        return status

    async def read_follow_up(self, operation_ref: str) -> OperationFollowUpV1:
        """逐项核对原操作身份，返回共享存储已确认的可执行工作。"""
        expected = require_operation_ref_v1(operation_ref)
        result = await self._repository.read_operation_follow_up(expected)
        if result.operation_ref != expected:
            raise KnowledgeReadError(KnowledgeReadFailureV1.INTEGRITY_FAILED)
        return result

    @staticmethod
    def _require_matching_space(
        request: AdministrativeCommandRequestV1,
        status: OperationStatusV1,
    ) -> None:
        """复核端口没有把请求绑定到另一个知识空间。"""

        if request.command_type is AdministrativeCommandTypeV1.SPACE_REGISTER:
            return
        if status.space_ref != request.space_ref:
            raise ControlRepositoryIntegrityError("控制端口返回了其他 space_ref")
