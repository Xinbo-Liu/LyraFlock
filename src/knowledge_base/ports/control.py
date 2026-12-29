"""控制操作、数据库目录迁移与内部调度的供应商中立端口。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager
from typing import TYPE_CHECKING, Protocol

from agent_contracts.runtime.model_configuration import TaskModelBinding

if TYPE_CHECKING:
    from knowledge_base.domain.governance.backup_source_inventory import BackupImportManifestsV1
    from knowledge_base.domain.governance.control import (
        AdministrativeCommandRequestV1,
        AdministrativeOperationRecordV1,
        BackupInventoryCaptureV1,
        ControlTransactionIsolationV1,
        DatabaseMigrationBindingV1,
        DatabaseMigrationResultV1,
        ImportPackageProcessingRequestV1,
        InternalControlTaskResultV1,
        InternalScheduledInvocationV1,
        KbctlInvocationV1,
        KnowledgeVersionBuildProcessingRequestV1,
        LauncherInvocationV1,
        OperationFollowUpV1,
        OperationStatusV1,
        VerifiedBackupInventoriesV1,
    )
    from knowledge_base.domain.governance.management import ManagementQueryV1
    from knowledge_base.domain.governance.management_access_context import ManagementAccessContextV1
    from knowledge_base.domain.governance.management_catalog import ManagementCatalogV1
    from knowledge_base.domain.governance.operation_continuation import OperationContinuationPlanV1
    from knowledge_base.domain.governance.processing import ImportPreviewProbeV1


class ControlOperationTransactionPort(Protocol):
    """同一 PostgreSQL 连接和事务内允许的控制写入操作。"""

    async def capture_backup_inventory(self, operation_ref: str) -> BackupInventoryCaptureV1:
        """在 SERIALIZABLE 快照中取得同一备份身份与两份结构化清单。

        参数:
            operation_ref（str）表示创建本次备份清单的管理操作 UUIDv7。

        返回:
            BackupInventoryCaptureV1: 返回同一串行化快照中的冻结基线、空间清单和来源清单。
        """

        ...

    async def read_backup_import_manifests(self, operation_ref: str) -> BackupImportManifestsV1:
        """在 apply 已持久创建备份后读取该备份清单限定的原包，不通过 GUC 授权。

        参数:
            operation_ref（str）表示同事务实际已关联 creating 备份集合的创建操作。

        返回:
            BackupImportManifestsV1: 绑定实际备份引用和来源清单摘要的完整原导入清单字节集合。
        """
        ...

    async def read_evaluation_model_binding(self, operation_ref: str, request_digest: bytes) -> TaskModelBinding | None:
        """读取同一已受理请求的模型快照；重放不重新解析当前默认策略。"""
        ...

    async def apply_administrative_command(
        self,
        request: AdministrativeCommandRequestV1,
        *,
        caller_uid: int,
        verified_backup_inventories: VerifiedBackupInventoriesV1 | None,
        model_binding: TaskModelBinding | None = None,
        authority: ManagementAccessContextV1 | None = None,
    ) -> AdministrativeOperationRecordV1:
        """调用唯一管理函数；非备份命令的备份上下文和清单必须传 SQL NULL。

        参数:
            request（AdministrativeCommandRequestV1）表示已经形成身份、范围与期限约束的调用请求。
            caller_uid（int）表示受信入口确定的实际 Linux 执行 UID；入口负责认证，工作台账户另由操作来源关联。
            verified_backup_inventories（VerifiedBackupInventoriesV1 | None）表示备份命令已核验的
                三份清单；其他命令必须为空。

        返回:
            AdministrativeOperationRecordV1: 返回数据库幂等创建或复用的管理操作权威记录。
        """

        ...


class ImportQueuePort(Protocol):
    """工作台批量导入的排队、修订归属和预览回执，不承担行政命令受理。"""

    async def claim_import_preview(self) -> ImportPreviewProbeV1 | None:
        """领取一个已成功导入、尚待核验可读性的资料包。"""
        ...

    async def finish_import_preview(
        self, space_ref: str, package_ref: str, readable: bool | None, viewer: ManagementAccessContextV1 | None = None,
    ) -> str | None:
        """记录原资料包的首次可读观测，重复读取返回已登记的时间。"""
        ...

    def file_work_notifications(self) -> AsyncIterator[None]:
        """订阅本库已提交的进展提示，所有领取及授权仍走原事务。"""
        ...

    async def next_workbench_imports(self) -> tuple[str, ...]:
        """回收过期包租约，按受理顺序返回当前空余名额可唤醒的工作台操作。"""
        ...

    async def batch_owns_revisions(self, space_ref: str, base: str, current: str, siblings: tuple[str, ...]) -> bool:
        """核对修订区间中的全部访问变化是否来自指定的已登记上传。"""
        ...


class ControlOperationRepositoryPort(Protocol):
    """通过 PostgreSQL 受控函数保持操作幂等、事务边界与状态读取。"""

    async def read_management_page(self, query: ManagementQueryV1) -> ManagementCatalogV1:
        """读取一个有界目录页；权限过滤在持有当前状态的数据库执行。"""
        ...

    def transaction(
        self,
        isolation: ControlTransactionIsolationV1,
    ) -> AbstractAsyncContextManager[ControlOperationTransactionPort]:
        """打开由应用选择固定隔离级别的单连接事务。

        参数:
            isolation（ControlTransactionIsolationV1）表示该控制事务必须使用的数据库隔离级别。

        返回:
            AbstractAsyncContextManager[ControlOperationTransactionPort]:
                返回保证当前控制操作原子提交或整体回滚的事务上下文。
        """

        ...

    async def read_operation_status(
        self, operation_ref: str, *, authority: ManagementAccessContextV1 | None = None,
    ) -> OperationStatusV1:
        """读取既有操作，不创建请求或操作行。

        参数:
            operation_ref（str）表示需要读取状态的管理操作 UUIDv7。

        返回:
            OperationStatusV1: 返回权威存储中当前操作的生命周期状态。
        """

        ...


    async def read_operation_follow_up(self, operation_ref: str) -> OperationFollowUpV1:
        """只读原操作的到期依赖事实，供受信调度入口安排下一轮。"""
        ...


class DatabaseMigrationPort(Protocol):
    """使用独立 migrator 凭据安装空目录或核对当前目录的边界。"""

    async def migrate_database(self, binding: DatabaseMigrationBindingV1) -> DatabaseMigrationResultV1:
        """在 advisory lock 内安装或核对当前目录，再读取完整身份逐项核对。

        参数:
            binding（DatabaseMigrationBindingV1）表示经上游校验、待用于建立运行隔离关系的绑定记录。

        返回:
            DatabaseMigrationResultV1: 返回结构采用结果及重新读取的 Schema、权限身份和说明同步结果。
        """

        ...


class InternalControlSchedulerPort(Protocol):
    """读取数据库已提交任务的固定内部命令边界。"""

    async def run_fixed_due_command(
        self,
        invocation: InternalScheduledInvocationV1,
        *,
        caller_uid: int,
    ) -> InternalControlTaskResultV1:
        """执行固定路由及其必要对账，不接受任意任务范围或路径。

        参数:
            invocation（InternalScheduledInvocationV1）表示已限定命令和任务集合的不可变调用。
            caller_uid（int）表示由本机对端凭据证明的调用进程用户编号。

        返回:
            InternalControlTaskResultV1: 返回固定命令对应任务的状态、处置结论与安全详情。
        """

        ...


class ImportBuildOperationStatusReaderPort(Protocol):
    """资料处理父工作器按操作引用读取导入或索引构建状态。"""

    async def read_operation_status(self, operation_ref: str) -> OperationStatusV1:
        """按 UUIDv7 读取唯一已提交操作，不提供列表、领取或写入入口。

        参数:
            operation_ref（str）表示需要读取状态的已提交管理操作 UUIDv7。

        返回:
            OperationStatusV1: 返回权威存储中当前操作的生命周期状态。
        """

        ...


class ImportPackageProcessorPort(Protocol):
    """处理已由数据库关联到清单摘要的一个导入包。"""

    async def run_import_package(
        self,
        operation: ImportPackageProcessingRequestV1,
        *,
        space_ref: str,
        manifest_digest: str,
    ) -> None:
        """只读取数据库返回的身份；实现自行使用固定 inbox、服务和允许动作集合。

        参数:
            operation（ImportPackageProcessingRequestV1）表示本次需要执行或核验的知识库操作。
            space_ref（str）表示该资料包所属知识空间的 UUIDv7。
            manifest_digest（str）表示 ``manifest_digest`` 对应制品或记录的预期 SHA-256 摘要。

        副作用:
            在当前导入操作范围内写入不可变对象、索引与数据库阶段事实；失败必须进入受控清理路径。
        """

        ...


class KnowledgeVersionBuildProcessorPort(Protocol):
    """从数据库业务身份处理一个知识版本构建操作。"""

    async def run(
        self,
        operation: KnowledgeVersionBuildProcessingRequestV1,
        *,
        caller_uid: int,
    ) -> OperationStatusV1:
        """执行一次构建并返回数据库重新读取的状态。

        参数:
            operation（KnowledgeVersionBuildProcessingRequestV1）表示本次需要执行或核验的知识库操作。
            caller_uid（int）表示由本机对端凭据证明的调用进程用户编号。

        返回:
            OperationStatusV1: 返回构建处理结束后从数据库重新读取的权威操作状态。
        """

        ...



class LauncherRuntimeProvider(Protocol):
    """由 composition 注入且仅由 root launcher 实现的调用边界。"""

    async def resolve(self, invocation: KbctlInvocationV1) -> LauncherInvocationV1:
        """返回已验证 launcher 绑定、可信调用者 UID 与固定请求文件结果。

        参数:
            invocation（KbctlInvocationV1）表示命令行已解析但尚未获得宿主信任的类型化调用。

        返回:
            LauncherInvocationV1: 由 root 启动器重建并认证的调用身份与请求绑定。
        """

        ...



class KnowledgeControlApplicationPort(Protocol):
    """kbctl 与受管工作台共用的控制应用端口；各入口负责认证与命令准入。"""

    async def read_follow_up(self, operation_ref: str) -> OperationFollowUpV1:
        """读取原操作可执行的下一步，不向工作台暴露独立调度命令。"""
        ...

    def plan_continuation(
        self, status: OperationStatusV1, *, follow_up: OperationFollowUpV1 | None = None,
    ) -> OperationContinuationPlanV1:
        """根据身份与授权状态形成观察计划；执行再以当前后续事实收窄，不执行宿主调用。"""
        ...

    async def accept(
        self,
        request: AdministrativeCommandRequestV1,
        *,
        caller_uid: int,
        authority: ManagementAccessContextV1 | None = None,
    ) -> OperationStatusV1:
        """受理一条已认证状态变更。

        参数:
            request（AdministrativeCommandRequestV1）表示已验证的类型化管理命令。
            caller_uid（int）表示受信入口确定的实际 Linux 调用者 UID，不代表工作台账户身份。

        返回:
            OperationStatusV1: 数据库原子受理后返回的权威操作状态。
        """

        ...

    async def read_management_page(self, query: ManagementQueryV1) -> ManagementCatalogV1:
        """读取当前调用范围内的一页管理目录。"""
        ...

    async def read_status(
        self, operation_ref: str, *, authority: ManagementAccessContextV1 | None = None,
    ) -> OperationStatusV1:
        """以只读方式重新读取既有操作。

        参数:
            operation_ref（str）表示待读取的规范 UUIDv7 操作引用。

        返回:
            OperationStatusV1: 数据库中与请求引用一致的当前操作状态。
        """

        ...



class DatabaseMigrationApplicationPort(Protocol):
    """独立数据库目录安装与核对服务的 CLI 表面。"""

    async def migrate(self) -> DatabaseMigrationResultV1:
        """安装空业务目录或核对当前目录；精确匹配时不变更结构。

        返回:
            DatabaseMigrationResultV1: 包含结构是否因初装而变更，以及完整身份回读和说明同步结果。
        """

        ...



class InternalControlApplicationPort(Protocol):
    """固定内部任务服务的 CLI 表面。"""

    async def run(
        self,
        invocation: InternalScheduledInvocationV1,
        *,
        caller_uid: int,
    ) -> InternalControlTaskResultV1:
        """执行一条不接受范围选择的内部路由。

        参数:
            invocation（InternalScheduledInvocationV1）表示解析后的固定命令与适用任务集合。
            caller_uid（int）表示启动器认证后的本机维护账户 UID。

        返回:
            InternalControlTaskResultV1: 已处理任务数量与安全摘要组成的固定结果。
        """

        ...



class ImportPackageProcessingApplicationPort(Protocol):
    """按操作引用处理一个固定导入包的唯一 CLI 表面。"""

    async def run(
        self,
        operation: ImportPackageProcessingRequestV1,
        *,
        caller_uid: int,
    ) -> OperationStatusV1:
        """按数据库绑定身份执行一次资料导入并返回重新读取的最终状态。

        参数:
            operation（ImportPackageProcessingRequestV1）表示待处理导入操作的唯一数据库引用。
            caller_uid（int）表示必须为 direct-root 的已认证调用者 UID。

        返回:
            OperationStatusV1: 一次性工作器退出后从数据库重读并核验的最终操作状态。
        """

        ...



class KnowledgeVersionBuildProcessingApplicationPort(Protocol):
    """按操作引用构建一个固定知识版本的唯一 CLI 表面。"""

    async def run(
        self,
        operation: KnowledgeVersionBuildProcessingRequestV1,
        *,
        caller_uid: int,
    ) -> OperationStatusV1:
        """按数据库身份运行一次索引构建并返回重新读取的状态。

        参数:
            operation（KnowledgeVersionBuildProcessingRequestV1）表示待调度知识版本构建的唯一操作引用。
            caller_uid（int）表示必须为 direct-root 的已认证调用者 UID。

        返回:
            OperationStatusV1: broker 接受构建后从数据库重新读取并核验的操作状态。
        """

        ...



class KbctlApplicationFactoryPort(Protocol):
    """按已认证调用的执行与后续观察需求构造应用服务。"""

    def build_control(self) -> KnowledgeControlApplicationPort:
        """构造行政状态变更、状态读取及后续观察服务。

        返回:
            KnowledgeControlApplicationPort: 绑定生产控制仓储的类型化应用端口。
        """

        ...

    def build_database_migration(
        self,
        binding: DatabaseMigrationBindingV1,
    ) -> DatabaseMigrationApplicationPort:
        """只消费 launcher 已认证并注入的独立数据库迁移绑定。

        参数:
            binding（DatabaseMigrationBindingV1）表示启动器从当前发布真源形成的迁移身份。

        返回:
            DatabaseMigrationApplicationPort: 绑定迁移专用凭据和该身份的应用端口。
        """

        ...

    def build_internal_control(self) -> InternalControlApplicationPort:
        """构造实际消费一次性外部任务的内部调度服务。

        返回:
            InternalControlApplicationPort: 绑定待办仓储与一次性任务运行时的内部端口。
        """

        ...

    def build_import_package_processing(self) -> ImportPackageProcessingApplicationPort:
        """构造不经过无 payload scheduler 的导入包处理服务。

        返回:
            ImportPackageProcessingApplicationPort: 按数据库操作引用处理一个导入包的应用端口。
        """

        ...

    def build_knowledge_version_build_processing(
        self,
    ) -> KnowledgeVersionBuildProcessingApplicationPort:
        """构造不经过通用调度器的知识版本构建服务。

        返回:
            KnowledgeVersionBuildProcessingApplicationPort: 按数据库密封身份启动一次构建的应用端口。
        """

        ...
