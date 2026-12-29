"""空间发布持久化与后台接续的窄端口；事务原子性由存储适配器负责。"""

from typing import Protocol

from knowledge_base.domain.governance.control import AdministrativeCommandRequestV1, OperationStatusV1
from knowledge_base.domain.governance.management_access_context import ManagementAccessContextV1
from knowledge_base.domain.governance.publication import (
    PublicationActionV1,
    PublicationClaimV1,
    PublicationDraftChangeV1,
    PublicationDraftV1,
    PublicationExceptionTermsV1,
    PublicationPhaseV1,
    PublicationPolicyV1,
    PublicationPreflightV1,
    PublicationSourcePageV1,
    PublicationStepKindV1,
    PublicationViewV1,
    SpaceRulePublicationV1,
)
from knowledge_base.domain.governance.rights import SourceUseTermsV1


class PublicationRepositoryPortV1(Protocol):
    """发布存储负责修订、租约、空间互斥及子操作受理与停止的串行化。"""

    async def offer_uploads(
        self, publication_ref: str, space_ref: str, rule_ref: str, operations: tuple[str, ...],
    ) -> tuple[str, ...] | None:
        """返回已冻结的原上传，空集合转人工，尚在处理或空间忙时返回 None。"""
        ...

    async def policy(self, space_ref: str, authority: ManagementAccessContextV1) -> PublicationPolicyV1:
        """读取当前策略，未设置时返回默认关闭二次确认的零修订。"""
        ...

    async def save_policy(
        self, space_ref: str, expected_revision: str, second_confirmation: bool, authority: ManagementAccessContextV1
    ) -> PublicationPolicyV1:
        """核验当前管理员并保存不可变的策略修订及操作者。"""
        ...

    async def draft(self, space_ref: str, authority: ManagementAccessContextV1) -> PublicationDraftV1:
        """读取当前操作者自己的草稿。"""
        ...

    async def save_draft(
        self,
        space_ref: str,
        expected_revision: str,
        selection: PublicationDraftChangeV1,
        authority: ManagementAccessContextV1,
    ) -> PublicationDraftV1:
        """保存草稿不会确认使用条件或启动构建。"""
        ...

    async def draft_exception(
        self, space_ref: str, source_version_ref: str, authority: ManagementAccessContextV1
    ) -> SourceUseTermsV1 | None:
        """读取当前操作者某个版本的使用例外。"""
        ...

    async def save_draft_exception(
        self, space_ref: str, source_version_ref: str, expected_revision: str,
        terms: SourceUseTermsV1 | None, authority: ManagementAccessContextV1,
    ) -> PublicationDraftV1:
        """按预期草稿修订保存或移除单个使用例外。"""
        ...

    async def preflight(self, space_ref: str, authority: ManagementAccessContextV1) -> PublicationPreflightV1:
        """在同一数据库快照读取采用范围、确认依据和逐版本条款阻断。"""
        ...

    async def sources_page(
        self, space_ref: str, authority: ManagementAccessContextV1, after_ref: str | None = None
    ) -> PublicationSourcePageV1:
        """按服务端游标浏览可发布版本，不以页面内容决定完整集合。"""
        ...

    async def start(
        self,
        publication_ref: str,
        space_ref: str,
        snapshot_digest: str,
        draft_revision: str,
        authority: ManagementAccessContextV1,
        *,
        caller_uid: int,
    ) -> PublicationViewV1:
        """固定确认快照并受理；同空间已有流程时返回其入口。"""
        ...

    async def read(
        self, space_ref: str, authority: ManagementAccessContextV1, publication_ref: str | None = None
    ) -> PublicationViewV1 | None:
        """当前权限决定是否可见，缺省读取空间活动流程。"""
        ...

    async def act(
        self,
        publication_ref: str,
        action: PublicationActionV1,
        expected_revision: str,
        command_ref: str,
        authority: ManagementAccessContextV1,
        *,
        snapshot_digest: str | None = None,
        draft_revision: str | None = None,
    ) -> PublicationViewV1:
        """人工动作携带幂等身份；停止不撤回已经受理的子操作。"""
        ...

    async def claim_due(self, lease_ref: str) -> tuple[PublicationClaimV1, ...]:
        """最多领取一个到期流程；过期租约可恢复，两个工作器不能同时推进同一流程。"""
        ...

    async def checkpoint(
        self,
        claim: PublicationClaimV1,
        phase: PublicationPhaseV1,
        *,
        blocker: str | None = None,
        candidate_ref: str | None = None,
    ) -> None:
        """租约及修订匹配才更新业务阶段；终态释放空间活动占用。"""
        ...

    async def prepare_step(
        self, claim: PublicationClaimV1, kind: PublicationStepKindV1, request: AdministrativeCommandRequestV1
    ) -> AdministrativeCommandRequestV1 | None:
        """先持久化唯一请求；重试领取同一步骤时恢复原命令，不另建身份。"""
        ...

    async def accept_step(
        self, claim: PublicationClaimV1, request: AdministrativeCommandRequestV1,
        authority: ManagementAccessContextV1 | SpaceRulePublicationV1,
    ) -> OperationStatusV1 | None:
        """在锁定发布的同一事务调用控制受理，停止先提交时不受理新步骤。"""
        ...

    async def remaining_usage(self, claim: PublicationClaimV1) -> tuple[str, ...]:
        """核验原租约及已确认快照，再返回尚未确认用途的版本；资料或权限变化必须阻断。"""
        ...

    async def frozen_exceptions(
        self, claim: PublicationClaimV1, source_version_refs: tuple[str, ...]
    ) -> PublicationExceptionTermsV1:
        """只读取已确认修订中本批所需的例外，并核验固定摘要。"""
        ...

    async def verify_result(self, claim: PublicationClaimV1, candidate_ref: str) -> bool:
        """同时核对启用终态、活动指针和封存成员；三者一致才算发布完成。"""
        ...


class PublicationWakePortV1(Protocol):
    """仅唤醒原操作需要的后台单元，不接受任意命令或目标。"""

    async def wake(self, status: OperationStatusV1) -> bool:
        """先交接已就绪的发布动作。当前操作需要为独占收尾让出导入槽时返回真。"""
        ...
