"""评测结构化对象与来源关联在同一知识控制库保存，按引用授权读取。"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Literal

from agent_contracts.foundation.references import is_wire_safe_reference
from agent_contracts.knowledge.context import CurrentUserAccessSnapshotV1
from agent_contracts.knowledge.primitives import KnowledgeContractError, require_uuidv7_v1
from knowledge_base.adapters.postgres.connection import (
    open_postgres_async_transaction_connection,
)
from knowledge_base.adapters.postgres.contract import PostgresCredentialProfileV1
from knowledge_base.adapters.postgres.credentials import PostgresHostControlBindingV1
from knowledge_base.adapters.postgres.errors import postgres_command_errors_v1, postgres_read_errors_v1
from knowledge_base.domain.execution.service_endpoints import KnowledgeServiceEndpointsV1
from knowledge_base.evaluation.dataset_assets import (
    EVALUATION_OBJECT_MAXIMUM_BYTES_V1,
    EvaluationDatasetDefinitionV1,
    EvaluationObjectKindV1,
    EvaluationObjectReferenceV1,
    PreparedEvaluationDatasetV1,
)
from knowledge_base.evaluation.evidence import require_evaluation_digest_v1
from knowledge_base.ports.evaluation_storage import (
    EvaluationAuthorizedContentV1,
    EvaluationContentAccessV1,
    EvaluationDefinitionStateV1,
)


def _identity(space_ref: str, dataset_ref: str, digest: str, organization: str) -> bytes:
    """输入只允许原业务引用，不允许数据库名、路径或自由筛选条件。"""
    require_uuidv7_v1(space_ref, field_name="space_ref")
    require_uuidv7_v1(dataset_ref, field_name="dataset_ref")
    require_evaluation_digest_v1(digest)
    if not is_wire_safe_reference(organization):
        raise KnowledgeContractError("evaluation_definition_organization_invalid")
    return bytes.fromhex(digest[7:])


class PostgresEvaluationDefinitionRepositoryV1:
    """每次目录请求使用一个短事务，复用既有知识控制或查询凭据。"""

    def __init__(self, *, endpoints: KnowledgeServiceEndpointsV1 | None = None,
                 profile: PostgresCredentialProfileV1 = PostgresCredentialProfileV1.CONTROL_SERVICE,
                 host_control: PostgresHostControlBindingV1 | None = None) -> None:
        if profile not in (PostgresCredentialProfileV1.CONTROL_SERVICE, PostgresCredentialProfileV1.QUERY_READER):
            raise KnowledgeContractError("evaluation_definition_profile_invalid")
        self._endpoints, self._profile = endpoints, profile
        self._host_control = host_control

    async def stage(self, prepared: PreparedEvaluationDatasetV1, *, organization_context_ref: str,
                   predecessor_digest: str | None, created_by: str,
                   created_by_identity_source: Literal["workbench"]) -> str:
        """按不可变清单续传；每批短事务，不在传输整份资料集时一直占用空间行锁。"""
        with postgres_command_errors_v1():
            if (self._profile is not PostgresCredentialProfileV1.CONTROL_SERVICE
                    or not is_wire_safe_reference(created_by)
                    or created_by_identity_source not in {"workbench"}):
                raise KnowledgeContractError("evaluation_definition_write_forbidden")
            if prepared.base_definition is not None and prepared.base_definition.identity_digest != predecessor_digest:
                raise KnowledgeContractError("evaluation_definition_predecessor_mismatch")
            definition = prepared.definition
            identity = _identity(definition.space_ref, definition.dataset_ref, definition.identity_digest,
                                 organization_context_ref)
            predecessor = None
            if predecessor_digest is not None:
                require_evaluation_digest_v1(predecessor_digest)
                predecessor = bytes.fromhex(predecessor_digest[7:])
            scope = (definition.space_ref, organization_context_ref, definition.dataset_ref, identity)
            async with open_postgres_async_transaction_connection(
                self._profile, endpoints=self._endpoints, host_control=self._host_control,
            ) as connection:
                async with connection.transaction(), connection.cursor() as cursor:
                    await cursor.execute("SET LOCAL statement_timeout='5s'")
                    await cursor.execute("SET LOCAL lock_timeout='3s'")
                    await cursor.execute("SELECT kb_control.prepare_evaluation_definition_v1(%s,%s,%s,%s,%s,%s,%s)",
                                         (*scope[:3], definition.canonical_bytes, predecessor,
                                          created_by_identity_source, created_by))
                    row = await cursor.fetchone()
                    if row is None or type(row[0]) is not bool:
                        raise KnowledgeContractError("evaluation_definition_saved_identity_mismatch")
                    already_complete = row[0]
                if already_complete:
                    return definition.identity_digest
                for batch in _object_batches(prepared):
                    async with connection.transaction(), connection.cursor() as cursor:
                        await cursor.execute("SET LOCAL statement_timeout='5s'")
                        await cursor.execute("SET LOCAL lock_timeout='3s'")
                        await cursor.execute("SELECT kb_control.save_evaluation_objects_v1(%s,%s,%s,%s,%s)",
                                             (*scope, batch))
            return definition.identity_digest

    async def confirm(self, *, space_ref: str, dataset_ref: str, definition_digest: str,
                      actor: CurrentUserAccessSnapshotV1) -> str:
        """确认与草稿传输分离；账户和内容身份均来自当前请求，响应丢失沿原修订对账。"""
        with postgres_command_errors_v1():
            if self._profile is not PostgresCredentialProfileV1.CONTROL_SERVICE:
                raise KnowledgeContractError("evaluation_definition_write_forbidden")
            actor.verify_at(datetime.now(UTC))
            identity = _identity(space_ref, dataset_ref, definition_digest, actor.organization_context_ref)
            async with (
                open_postgres_async_transaction_connection(
                    self._profile, endpoints=self._endpoints, host_control=self._host_control,
                ) as connection,
                connection.transaction(), connection.cursor() as cursor,
            ):
                await cursor.execute("SET LOCAL statement_timeout='5s'")
                await cursor.execute("SET LOCAL lock_timeout='3s'")
                await cursor.execute(
                    "SELECT kb_control.confirm_evaluation_definition_v1(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (space_ref, actor.organization_context_ref, dataset_ref, identity,
                     actor.identity_source, actor.user_account_ref,
                     list(actor.department_refs), list(actor.position_refs), list(actor.effective_scope_refs),
                     actor.expires_at),
                )
                row = await cursor.fetchone()
            if row is None or not isinstance(row[0], bytes | memoryview) or bytes(row[0]) != identity:
                raise KnowledgeContractError("evaluation_definition_saved_identity_mismatch")
            return definition_digest

    async def read_definition(self, *, space_ref: str, organization_context_ref: str,
                              dataset_ref: str, definition_digest: str) -> EvaluationDatasetDefinitionV1:
        """有界读取同一修订，返回值仍由原定义读取器验证规范字节和身份。"""
        state = await self.read_state(space_ref=space_ref, organization_context_ref=organization_context_ref,
                                      dataset_ref=dataset_ref, definition_digest=definition_digest)
        return state.definition

    async def read_state(self, *, space_ref: str, organization_context_ref: str,
                         dataset_ref: str, definition_digest: str) -> EvaluationDefinitionStateV1:
        """清单与保存、确认及当前头部来自同一次读取，响应中不存在拼装的成功状态。"""
        identity = _identity(space_ref, dataset_ref, definition_digest, organization_context_ref)
        result = await self._read_state(space_ref, organization_context_ref, dataset_ref, identity)
        if result is None or result.definition.identity_digest != definition_digest:
            raise KnowledgeContractError("evaluation_definition_identity_mismatch")
        return result

    async def read_current(self, *, space_ref: str, organization_context_ref: str,
                           dataset_ref: str) -> EvaluationDefinitionStateV1 | None:
        """只有页面装配使用当前头部；开发评测的执行和评阅绑定已受理的完整摘要。"""
        require_uuidv7_v1(space_ref, field_name="space_ref")
        require_uuidv7_v1(dataset_ref, field_name="dataset_ref")
        if not is_wire_safe_reference(organization_context_ref):
            raise KnowledgeContractError("evaluation_definition_organization_invalid")
        return await self._read_state(space_ref, organization_context_ref, dataset_ref, None)

    async def _read_state(self, space_ref: str, organization_context_ref: str, dataset_ref: str,
                          identity: bytes | None) -> EvaluationDefinitionStateV1 | None:
        """共用一次目录查询及解码；空摘要只表示明确请求头部，不回退指定修订。"""
        with postgres_read_errors_v1():
            async with (
                open_postgres_async_transaction_connection(
                    self._profile, endpoints=self._endpoints, host_control=self._host_control,
                ) as connection,
                connection.transaction(), connection.cursor() as cursor,
            ):
                await cursor.execute("SET TRANSACTION READ ONLY")
                await cursor.execute("SET LOCAL statement_timeout='3s'")
                await cursor.execute("SELECT * FROM kb_control.read_evaluation_definition_v1(%s,%s,%s,%s)",
                                     (space_ref, organization_context_ref, dataset_ref, identity))
                row = await cursor.fetchone()
            if row is None and identity is None:
                return None
            if (row is None or len(row) != 11 or type(row[10]) is not bool or not isinstance(row[0], bytes | memoryview)
                    or not isinstance(row[2], str) or not is_wire_safe_reference(row[2])
                    or not isinstance(row[4], datetime) or row[4].tzinfo is None
                    or ((row[5] is None) != (row[6] is None))
                    or ((row[5] is None) != (row[7] is None))
                    or (row[6] is not None and (not isinstance(row[6], str) or not is_wire_safe_reference(row[6])))
                    or (row[7] is not None and (not isinstance(row[7], datetime) or row[7].tzinfo is None))):
                raise KnowledgeContractError("evaluation_definition_missing")
            result = EvaluationDatasetDefinitionV1.from_canonical_bytes(bytes(row[0]))
            if (result.space_ref, result.dataset_ref) != (space_ref, dataset_ref):
                raise KnowledgeContractError("evaluation_definition_identity_mismatch")
            def digest(value: object) -> str | None:
                """仅接受真实数据库摘要或空头部；缺失不能伪装成当前版本。"""
                if value is None:
                    return None
                if not isinstance(value, bytes | memoryview) or len(value) != 32:
                    raise KnowledgeContractError("evaluation_definition_identity_mismatch")
                return "sha256:" + bytes(value).hex()

            def identity_source(value: object) -> Literal["workbench"]:
                """数据库读取值须为当前精确来源；不凭类型断言绕过校验。"""
                if type(value) is str and value == "workbench":
                    return "workbench"
                raise KnowledgeContractError("evaluation_definition_missing")

            created_by_identity_source = identity_source(row[3])
            confirmed_by_identity_source = None if row[5] is None else identity_source(row[5])

            return EvaluationDefinitionStateV1(
                result, digest(row[1]), row[2], row[4], row[6], row[7],
                digest(row[8]), digest(row[9]), row[10],
                created_by_identity_source=created_by_identity_source,
                confirmed_by_identity_source=confirmed_by_identity_source,
            )

    async def read_object(
        self, *, space_ref: str, organization_context_ref: str, dataset_ref: str,
        definition_digest: str, reference: EvaluationObjectReferenceV1,
    ) -> EvaluationObjectReferenceV1:
        """只读未退役对象的身份和关联；不把数据库服务凭据当成用户正文权限。"""
        with postgres_read_errors_v1():
            identity = _identity(space_ref, dataset_ref, definition_digest, organization_context_ref)
            async with (
                open_postgres_async_transaction_connection(
                    self._profile, endpoints=self._endpoints, host_control=self._host_control,
                ) as connection,
                connection.transaction(), connection.cursor() as cursor,
            ):
                await cursor.execute("SET TRANSACTION READ ONLY")
                await cursor.execute("SET LOCAL statement_timeout='3s'")
                await cursor.execute(
                    "SELECT content_digest,size_bytes,source_version_refs,material_refs "
                    "FROM kb_control.read_evaluation_object_v1(%s,%s,%s,%s,%s,%s)",
                    (space_ref, organization_context_ref, dataset_ref, identity,
                     reference.kind.value, reference.object_ref),
                )
                row = await cursor.fetchone()
            if row is None:
                raise KnowledgeContractError("evaluation_object_unavailable")
            if (not isinstance(row[0], bytes | memoryview)
                    or "sha256:" + bytes(row[0]).hex() != reference.content_digest
                    or type(row[1]) is not int or row[1] != reference.size_bytes
                    or not isinstance(row[2], list) or not isinstance(row[3], list)):
                raise KnowledgeContractError("evaluation_object_identity_mismatch")
            if (tuple(str(ref) for ref in row[2]), tuple(str(ref) for ref in row[3])) != (
                reference.source_version_refs, reference.material_refs,
            ):
                raise KnowledgeContractError("evaluation_object_dependencies_mismatch")
            return reference

    async def read_content(self, *, space_ref: str, dataset_ref: str, definition_digest: str,
                           reference: EvaluationObjectReferenceV1,
                           actor: CurrentUserAccessSnapshotV1) -> EvaluationAuthorizedContentV1:
        """正文权限与来源状态在同一只读事务核对；短期身份必须来自调用方本次账户读取。"""
        with postgres_read_errors_v1():
            actor.verify_at(datetime.now(UTC))
            identity = _identity(space_ref, dataset_ref, definition_digest, actor.organization_context_ref)
            async with (
                open_postgres_async_transaction_connection(
                    self._profile, endpoints=self._endpoints, host_control=self._host_control,
                ) as connection,
                connection.transaction(), connection.cursor() as cursor,
            ):
                await cursor.execute("SET TRANSACTION READ ONLY")
                await cursor.execute("SET LOCAL statement_timeout='3s'")
                await cursor.execute(
                    "SELECT * FROM kb_control.read_evaluation_content_v1(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (space_ref, actor.organization_context_ref, dataset_ref, identity, reference.kind.value,
                     reference.object_ref, actor.identity_source, actor.user_account_ref,
                     list(actor.department_refs), list(actor.position_refs),
                     list(actor.effective_scope_refs), actor.expires_at),
                )
                row = await cursor.fetchone()
            actor.verify_at(datetime.now(UTC))
            if (row is None or len(row) != 3 or not isinstance(row[0], bytes | memoryview)
                    or type(row[1]) is not int or row[1] < 1 or not isinstance(row[2], datetime)
                    or row[2].tzinfo is None or row[2] <= datetime.now(UTC)):
                raise KnowledgeContractError("evaluation_object_unavailable")
            return EvaluationAuthorizedContentV1(reference.verify(bytes(row[0])), row[1], row[2].astimezone(UTC))

    async def authorize_content(self, *, space_ref: str, dataset_ref: str, definition_digest: str,
                                kind: EvaluationObjectKindV1, object_ref: str,
                                actor: CurrentUserAccessSnapshotV1) -> EvaluationContentAccessV1:
        """权限续查只取索引和实际状态；SQL 与首次正文读取使用同一授权函数。"""
        with postgres_read_errors_v1():
            actor.verify_at(datetime.now(UTC))
            identity = _identity(space_ref, dataset_ref, definition_digest, actor.organization_context_ref)
            async with (
                open_postgres_async_transaction_connection(
                    self._profile, endpoints=self._endpoints, host_control=self._host_control,
                ) as connection,
                connection.transaction(), connection.cursor() as cursor,
            ):
                await cursor.execute("SET TRANSACTION READ ONLY")
                await cursor.execute("SET LOCAL statement_timeout='3s'")
                await cursor.execute(
                    "SELECT * FROM kb_control.authorize_evaluation_content_v1(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (space_ref, actor.organization_context_ref, dataset_ref, identity, kind.value,
                     require_uuidv7_v1(object_ref, field_name="object_ref"),
                     actor.identity_source, actor.user_account_ref,
                     list(actor.department_refs), list(actor.position_refs),
                     list(actor.effective_scope_refs), actor.expires_at),
                )
                row = await cursor.fetchone()
            actor.verify_at(datetime.now(UTC))
            if (row is None or len(row) != 3 or not isinstance(row[0], bytes | memoryview)
                    or len(row[0]) != 32
                    or type(row[1]) is not int or row[1] < 1 or not isinstance(row[2], datetime)
                    or row[2].tzinfo is None or row[2] <= datetime.now(UTC)):
                raise KnowledgeContractError("evaluation_object_unavailable")
            return EvaluationContentAccessV1("sha256:" + bytes(row[0]).hex(), row[1], row[2].astimezone(UTC))


def _object_batches(prepared: PreparedEvaluationDatasetV1) -> Iterator[list[bytes]]:
    """每批最多 50 个唯一对象且总正文不超过单对象预算；不构造整个数据集的传输包。"""
    batch: list[bytes] = []
    size = 0
    for raw in prepared.objects.values():
        if batch and (len(batch) == 50 or size + len(raw) > EVALUATION_OBJECT_MAXIMUM_BYTES_V1):
            yield batch
            batch, size = [], 0
        batch.append(raw)
        size += len(raw)
    if batch:
        yield batch
