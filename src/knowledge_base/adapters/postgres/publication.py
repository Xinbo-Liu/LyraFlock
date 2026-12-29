"""持久发布适配器；所有业务写入经固定函数，子命令复用控制事务实现。"""

import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import asdict

from agent_contracts.knowledge.primitives import KnowledgeContractError, canonical_json_bytes_v1
from knowledge_base.adapters.postgres.connection import open_postgres_async_transaction_connection
from knowledge_base.adapters.postgres.contract import PostgresCredentialProfileV1
from knowledge_base.adapters.postgres.control import _PostgresControlTransaction
from knowledge_base.adapters.postgres.credentials import PostgresHostControlBindingV1
from knowledge_base.adapters.postgres.errors import postgres_command_errors_v1
from knowledge_base.adapters.postgres.management_catalog import decode_publication_record_v1
from knowledge_base.adapters.postgres.protocol import AsyncPostgresTransactionConnectionPort
from knowledge_base.domain.execution.service_endpoints import KnowledgeServiceEndpointsV1
from knowledge_base.domain.governance.control import (
    AdministrativeCommandRequestV1,
    OperationStatusV1,
    parse_canonical_administrative_request_v1,
    require_caller_uid_v1,
)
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


def _authority(value: ManagementAccessContextV1) -> str:
    """授权参数独立于业务请求，由受信入口产生。"""
    return canonical_json_bytes_v1(value.to_json_object()).decode()


def _caller_uid() -> int:
    """记录发布服务进程的实际 Linux 调用 UID；组织规则的业务责任另由规则引用表达。"""
    return require_caller_uid_v1(os.getuid() if hasattr(os, "getuid") else None)


def _claim(value: PublicationClaimV1) -> tuple[str, str, int]:
    """持久租约与领取修订共同阻止停止、重试后的过期工作器写回。"""
    return value.publication.publication_ref, value.lease_ref, int(value.publication.revision)


class PostgresPublicationRepositoryV1:
    """发布元数据放在知识控制库，工作台账户库只保留原受理主体关联。"""

    def __init__(
        self,
        *,
        endpoints: KnowledgeServiceEndpointsV1 | None = None,
        host_control: PostgresHostControlBindingV1 | None = None,
        build_profile_loader: Callable[[], bytes] | None = None,
    ) -> None:
        self._endpoints, self._host_control, self._build_profile = endpoints, host_control, build_profile_loader

    @asynccontextmanager
    async def _transaction(
        self, *, repeatable_read: bool = False,
    ) -> AsyncIterator[AsyncPostgresTransactionConnectionPort]:
        """预检可固定读取快照；外部身份读取和宿主唤醒在事务之外执行。"""
        with postgres_command_errors_v1():
            async with (
                open_postgres_async_transaction_connection(
                    PostgresCredentialProfileV1.CONTROL_SERVICE,
                    endpoints=self._endpoints,
                    host_control=self._host_control,
                ) as connection,
                connection.transaction(),
            ):
                async with connection.cursor() as cursor:
                    if repeatable_read:
                        await cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                    await cursor.execute("SET LOCAL statement_timeout='5s'")
                yield connection

    async def _value(self, sql: str, params: tuple[object, ...], *, repeatable_read: bool = False) -> object:
        """只执行本模块固定语句，不向调用者暴露 SQL 执行端口。"""
        async with self._transaction(repeatable_read=repeatable_read) as connection, connection.cursor() as cursor:
            await cursor.execute(sql, params)
            row = await cursor.fetchone()
        if row is None or len(row) != 1:
            raise KnowledgeContractError("publication_record_invalid")
        return row[0]

    async def offer_uploads(
        self, publication_ref: str, space_ref: str, rule_ref: str, operations: tuple[str, ...],
    ) -> tuple[str, ...] | None:
        """由数据库重新检查原上传、活动版本和发布规则，工作台只提供收件引用。"""
        outcome = await self._value(
            "SELECT kb_control.offer_rule_uploads_v1(%s,%s,%s,%s::uuid[],%s)",
            (publication_ref, space_ref, rule_ref, list(operations), _caller_uid()),
        )
        if outcome is None:
            return None
        if isinstance(outcome, list):
            accepted = tuple(str(ref) for ref in outcome)
            if set(accepted).issubset(operations):
                return accepted
        raise KnowledgeContractError("publication_rule_outcome_invalid")

    async def policy(self, space_ref: str, authority: ManagementAccessContextV1) -> PublicationPolicyV1:
        """读取当前空间策略；默认值由数据库唯一维护。"""
        return decode_publication_record_v1(
            PublicationPolicyV1,
            await self._value(
                "SELECT kb_control.publication_policy_v1(%s,%s::jsonb)", (space_ref, _authority(authority))
            ),
        )

    async def save_policy(
        self, space_ref: str, expected_revision: str, second_confirmation: bool, authority: ManagementAccessContextV1
    ) -> PublicationPolicyV1:
        """策略修订保留操作者，并与首次确认事务串行化。"""
        return decode_publication_record_v1(
            PublicationPolicyV1,
            await self._value(
                "SELECT kb_control.publication_policy_v1(%s,%s::jsonb,%s,%s)",
                (space_ref, _authority(authority), int(expected_revision), second_confirmation),
            ),
        )

    async def draft(self, space_ref: str, authority: ManagementAccessContextV1) -> PublicationDraftV1:
        """读取当前操作者及组织内的独立草稿。"""
        return decode_publication_record_v1(
            PublicationDraftV1,
            await self._value(
                "SELECT kb_control.publication_draft_v1(%s,%s::jsonb)", (space_ref, _authority(authority))
            ),
        )

    async def save_draft(
        self,
        space_ref: str,
        expected_revision: str,
        selection: PublicationDraftChangeV1,
        authority: ManagementAccessContextV1,
    ) -> PublicationDraftV1:
        """仅保存修订草稿，不产生任何使用条件确认或构建操作。"""
        return decode_publication_record_v1(
            PublicationDraftV1,
            await self._value(
                "SELECT kb_control.publication_draft_v1(%s,%s::jsonb,%s,%s::jsonb)",
                (
                    space_ref,
                    _authority(authority),
                    int(expected_revision),
                    canonical_json_bytes_v1(asdict(selection)).decode(),
                ),
            ),
        )

    async def draft_exception(
        self, space_ref: str, source_version_ref: str, authority: ManagementAccessContextV1
    ) -> SourceUseTermsV1 | None:
        """当前操作者按版本读取自己的草稿例外。"""
        raw = await self._value(
            "SELECT kb_control.publication_draft_exception_v1(%s,%s::jsonb,%s)",
            (space_ref, _authority(authority), source_version_ref),
        )
        return None if raw is None else decode_publication_record_v1(SourceUseTermsV1, raw)

    async def save_draft_exception(
        self, space_ref: str, source_version_ref: str, expected_revision: str,
        terms: SourceUseTermsV1 | None, authority: ManagementAccessContextV1,
    ) -> PublicationDraftV1:
        """逐项写入例外并推进共同草稿修订。"""
        return decode_publication_record_v1(
            PublicationDraftV1,
            await self._value(
                "SELECT kb_control.publication_draft_exception_v1(%s,%s::jsonb,%s,%s,%s::jsonb)",
                (space_ref, _authority(authority), source_version_ref, int(expected_revision),
                 None if terms is None else canonical_json_bytes_v1(terms.to_canonical_object()).decode()),
            ),
        )

    async def preflight(self, space_ref: str, authority: ManagementAccessContextV1) -> PublicationPreflightV1:
        """在同一事务快照读取采用范围、草稿、策略和可修正的条款阻断。"""
        return decode_publication_record_v1(
            PublicationPreflightV1,
            await self._value(
                "SELECT kb_control.publication_preflight_v1(%s,%s::jsonb)", (space_ref, _authority(authority)),
                repeatable_read=True,
            ),
        )

    async def sources_page(
        self, space_ref: str, authority: ManagementAccessContextV1, after_ref: str | None = None
    ) -> PublicationSourcePageV1:
        """分页仅投影范围元数据；草稿与确认快照仍在服务端确定。"""
        return decode_publication_record_v1(
            PublicationSourcePageV1,
            await self._value(
                "SELECT kb_control.publication_source_page_v1(%s,%s::jsonb,%s)",
                (space_ref, _authority(authority), after_ref),
            ),
        )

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
        """受理固定快照，同空间已活动时返回原流程，不能新建并行发布。"""
        return decode_publication_record_v1(
            PublicationViewV1,
            await self._value(
                "SELECT kb_control.start_publication_v1(%s,%s,%s,%s,%s::jsonb,%s)",
                (publication_ref, space_ref, snapshot_digest, int(draft_revision), _authority(authority), caller_uid),
            ),
        )

    async def read(
        self, space_ref: str, authority: ManagementAccessContextV1, publication_ref: str | None = None
    ) -> PublicationViewV1 | None:
        """关闭浏览器后仍按服务端活动流程恢复上下文。"""
        raw = await self._value(
            "SELECT kb_control.read_publication_v1(%s,%s::jsonb,%s)",
            (space_ref, _authority(authority), publication_ref),
        )
        return None if raw is None else decode_publication_record_v1(PublicationViewV1, raw)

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
        """当前管理员执行人工动作，后台仍保留原发起人的权限上限。"""
        return decode_publication_record_v1(
            PublicationViewV1,
            await self._value(
                "SELECT kb_control.publication_action_v1(%s,%s,%s,%s,%s::jsonb,%s,%s)",
                (
                    publication_ref,
                    action,
                    int(expected_revision),
                    command_ref,
                    _authority(authority),
                    snapshot_digest,
                    None if draft_revision is None else int(draft_revision),
                ),
            ),
        )

    async def claim_due(self, lease_ref: str) -> tuple[PublicationClaimV1, ...]:
        """只领取即将推进的一个流程；跳过其他工作器仍持有的有效租约。"""
        async with self._transaction() as connection, connection.cursor() as cursor:
            await cursor.execute("SELECT kb_control.claim_publications_v1(%s)", (lease_ref,))
            rows = []
            while (row := await cursor.fetchone()) is not None:
                rows.append(row)
        return tuple(decode_publication_record_v1(PublicationClaimV1, row[0]) for row in rows)

    async def checkpoint(
        self,
        claim: PublicationClaimV1,
        phase: PublicationPhaseV1,
        *,
        blocker: str | None = None,
        candidate_ref: str | None = None,
    ) -> None:
        """保存阶段并释放本轮租约；终态仍由数据库核验实际操作与结果。"""
        await self._value(
            "SELECT kb_control.checkpoint_publication_v1(%s,%s,%s,%s,%s,%s)",
            (*_claim(claim), phase, blocker, candidate_ref),
        )

    async def prepare_step(
        self, claim: PublicationClaimV1, kind: PublicationStepKindV1, request: AdministrativeCommandRequestV1
    ) -> AdministrativeCommandRequestV1 | None:
        """持久身份在受理之前固定；断连重试恢复原请求而不是重新计算载荷。"""
        raw = await self._value(
            "SELECT kb_control.prepare_publication_step_v1(%s,%s,%s,%s,%s)",
            (*_claim(claim), kind, request.canonical_bytes),
        )
        if raw is None:
            return None
        if not isinstance(raw, bytes | memoryview):
            raise KnowledgeContractError("publication_step_record_invalid")
        return parse_canonical_administrative_request_v1(bytes(raw))

    async def accept_step(
        self, claim: PublicationClaimV1, request: AdministrativeCommandRequestV1,
        authority: ManagementAccessContextV1 | SpaceRulePublicationV1,
    ) -> OperationStatusV1 | None:
        """复用原控制事务，父流程锁跨越停止检查及子命令受理，不留竞争窗口。"""
        async with self._transaction() as connection:
            async with connection.cursor() as cursor:
                await cursor.execute(
                    "SELECT stop_requested FROM kb_control.require_publication_lease_v1(%s,%s,%s)", _claim(claim)
                )
                row = await cursor.fetchone()
                if row is None or len(row) != 1 or type(row[0]) is not bool:
                    raise KnowledgeContractError("publication_lease_record_invalid")
                if row[0]:
                    return None
            record = await _PostgresControlTransaction(
                connection, build_profile_loader=self._build_profile
            ).apply_administrative_command(
                request,
                caller_uid=_caller_uid(),
                verified_backup_inventories=None,
                authority=authority,
            )
        return record.status

    async def remaining_usage(self, claim: PublicationClaimV1) -> tuple[str, ...]:
        """同一事务核验原租约及已确认快照，再读取尚未确认用途的版本。"""
        raw = await self._value("SELECT kb_control.publication_remaining_usage_v1(%s,%s,%s)", _claim(claim))
        if not isinstance(raw, list) or not all(isinstance(ref, str) for ref in raw):
            raise KnowledgeContractError("publication_usage_record_invalid")
        return tuple(raw)

    async def frozen_exceptions(
        self, claim: PublicationClaimV1, source_version_refs: tuple[str, ...]
    ) -> PublicationExceptionTermsV1:
        """按持久租约与确认修订读取本批已冻结例外。"""
        return decode_publication_record_v1(
            PublicationExceptionTermsV1,
            await self._value(
                "SELECT kb_control.publication_frozen_exceptions_v1(%s,%s,%s,%s::uuid[])",
                (*_claim(claim), list(source_version_refs)),
            ),
        )

    async def verify_result(self, claim: PublicationClaimV1, candidate_ref: str) -> bool:
        """核心数据库核对启用终态、活动版本及封存成员。"""
        value = await self._value(
            "SELECT kb_control.verify_publication_result_v1(%s,%s)", (claim.publication.publication_ref, candidate_ref)
        )
        if type(value) is not bool:
            raise KnowledgeContractError("publication_result_record_invalid")
        return value

    async def parent(self, operation_ref: str, request_digest: bytes) -> tuple[str, bytes] | None:
        """宿主只能从真实已受理子操作反查父身份，不能委托任意客户端声明的账号。"""
        async with self._transaction() as connection, connection.cursor() as cursor:
            await cursor.execute(
                "SELECT * FROM kb_control.read_publication_parent_v1(%s,%s)", (operation_ref, request_digest)
            )
            row = await cursor.fetchone()
        if row is None:
            return None
        if len(row) != 2 or not isinstance(row[1], bytes | memoryview):
            raise KnowledgeContractError("publication_parent_record_invalid")
        return str(row[0]), bytes(row[1])
