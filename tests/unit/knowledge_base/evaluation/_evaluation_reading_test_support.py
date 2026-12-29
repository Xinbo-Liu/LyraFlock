"""完整评测读资料路径的合成候选目录与模型输出。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta
from hashlib import sha256
from itertools import count

from pydantic import TypeAdapter

from agent_contracts.knowledge.context import CurrentUserAccessSnapshotV1, KnowledgeCallerDeadlineV1
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from agent_contracts.knowledge.purpose import GENERAL_KNOWLEDGE_POLICY_V1
from agent_contracts.knowledge.reauthorization import (
    CommitRecoveryReauthorizationRequestV1,
    FinalizationReauthorizationRequestV1,
    HistoryReauthorizationRequestV1,
)
from agent_contracts.runtime.native_model import MessageRole, ModelRequest
from agent_contracts.tasks.models import TaskFinish
from app.application.conversation.commands import UuidReferenceFactory
from app.application.tasks.observation_projection import ModelObservation
from app.composition.knowledge_tools import build_knowledge_task_tools
from app.evaluation.flow import EvaluationApplicationFlowV1
from app.infrastructure.postgres import PostgresDatabase
from knowledge_base.application.query.evaluation import EvaluationQuerySessionV1
from knowledge_base.application.query.relations import query_canonical_policy_v1
from knowledge_base.domain.query.models import QueryCatalogRecordV1
from tests.unit.knowledge_base.analysis._knowledge_reading_support import _AnalysisWorld
from tests.unit.knowledge_base.evaluation._evaluation_end_to_end_test_support import (
    _open_test_conversations,
    _time_configuration,
)
from tests.unit.knowledge_base.evaluation._evaluation_query_catalog_test_support import _Catalog
from tests.unit.knowledge_base.query._knowledge_query_service_test_support import _NOW, _ref, _request, _row
from tests.unit.tasks.support import ScriptModel, ScriptResult, native_tool_turn, task_answer_turns

_OBSERVATION = TypeAdapter(ModelObservation)


def _model_observations(request: ModelRequest) -> tuple[ModelObservation, ...]:
    """读取原生模型输入中的知识工具结果，复用其中真实目录及原文引用。"""

    return tuple(
        _OBSERVATION.validate_json(message.content_text)
        for message in request.messages
        if (
            message.role is MessageRole.TOOL
            and message.tool_ref is not None
            and message.tool_ref.startswith("knowledge.")
        )
    )


class _EvaluationReadingWorld(_AnalysisWorld):
    """同一固定候选同时服务原文读取与最终引用授权。"""

    def __init__(self, *, body: str) -> None:
        super().__init__(nodes=1, bodies=(body,))
        self.authorized_read_material_refs: list[tuple[str, ...]] = []

    @asynccontextmanager
    async def adoption_guard(
        self, *, report_material_refs: tuple[str, ...] | None = None, **kwargs: object,
    ) -> AsyncIterator[tuple[QueryCatalogRecordV1, ...]]:
        """记录全文真实授权边界采用的材料，权限事实仍由共享目录及正式算法核验。"""
        if report_material_refs is not None:
            self.authorized_read_material_refs.append(report_material_refs)
        async with super().adoption_guard(report_material_refs=report_material_refs, **kwargs) as records:
            yield records

    async def reauthorization_records(
        self,
        request: object,
        *,
        related: tuple[object, ...] = (),
    ) -> AsyncIterator[QueryCatalogRecordV1]:
        """把分析目录的同一材料、ACL 与原范围投影给正式 query 授权算法。"""
        if not isinstance(
            request,
            FinalizationReauthorizationRequestV1
            | HistoryReauthorizationRequestV1
            | CommitRecoveryReauthorizationRequestV1,
        ):
            raise AssertionError("reading fixture received an unsupported reauthorization request")
        self.calls.append("reauthorization-metadata")
        yield _row(
            "reauthorization_context",
            _ref(1),
            {
                "space_ref": _ref(1),
                "knowledge_version_ref": _ref(2),
                "access_revision": 1 + len(self.policy_changes),
                "observed_at": self.observed.isoformat(),
                "status": "available",
                "accepted_attempt_ref": _ref(3),
                "authorization_expiry": "2027-01-01T00:00:00.000000Z",
            },
        )

        for index, row in enumerate(self.materials):
            value = row.to_object()
            material = value["material"]
            document = value["document"]
            source = value["source"]
            version = value["version"]
            binding = value["binding"]
            policy = value["policy"]
            assert isinstance(material, dict) and isinstance(document, dict)
            assert isinstance(source, dict) and isinstance(version, dict)
            assert isinstance(binding, dict) and isinstance(policy, dict)
            material_ref = str(material["material_ref"])
            source_ref = str(version["source_ref"])
            version_ref = str(version["source_version_ref"])
            document_ref = str(material["canonical_document_ref"])
            policy_ref = str(binding["acl_policy_ref"])
            policy_version = int(binding["acl_policy_version"])

            yield _row("source", source_ref, source)
            yield _row("source_version", version_ref, version)
            yield _row("material", material_ref, material)
            yield _row("canonical_document", document_ref, document)
            yield _row("material_acl_binding", material_ref, binding)
            yield _row("acl_policy", f"{policy_ref}:{policy_version}", policy)

            raw = self.raw[material_ref]
            evidence_ref = _ref(2000 + index)
            yield _row(
                "evidence_unit", evidence_ref,
                {
                    "evidence_unit_ref": evidence_ref,
                    "source_ref": source_ref,
                    "material_ref": material_ref,
                    "attempt_ref": _ref(3),
                    "knowledge_version_ref": _ref(2),
                    "content_digest_hex": sha256(raw).hexdigest(),
                    "unit_identity_digest_hex": "a" * 64,
                    "content_byte_range": {"start_byte": 0, "end_byte_exclusive": len(raw)},
                },
            )

    def revoke_user_access(self) -> None:
        """在原文读取后签入真实 ACL 变更，让采用和引用授权都看到撤权。"""
        row = self.materials[0]
        value = row.to_object()
        policy = deepcopy(value["policy"])
        binding = _object_fields(value["binding"])
        material = value["material"]
        assert isinstance(policy, dict) and isinstance(binding, dict) and isinstance(material, dict)
        policy_ref = _ref(904)
        policy["acl_policy_ref"] = policy_ref
        policy["deny_user_account_refs"] = deepcopy(policy["allow_user_account_refs"])
        canonical = query_canonical_policy_v1(policy, space_ref=_ref(1))
        canonical.pop("canonical_digest")
        policy["canonical_digest_hex"] = sha256(canonical_json_bytes_v1(canonical)).hexdigest()
        binding.update(
            acl_policy_ref=policy_ref,
            effective_access_revision=2,
        )
        value["policy"] = policy
        value["binding"] = binding
        self.materials[0] = _row(row.record_kind, row.record_ref, value)
        self.report_policy_override = policy
        self.policy_changes = [
            {
                "material_ref": material["material_ref"],
                "access_revision": 2,
                "effective_at": self.observed.isoformat(),
                "next_assignment_at": None,
                "policy": policy,
            }
        ]


class _ReadingAuthority:
    """为整个评测任务返回与合成 ACL 同主体的当前成员访问快照。"""

    def __init__(self) -> None:
        self._snapshot = _request().current_user_access_snapshot
        self.snapshots: list[CurrentUserAccessSnapshotV1] = []

    async def current_snapshot(
        self,
        scenario_ref: str,
        *,
        caller_deadline: KnowledgeCallerDeadlineV1,
    ) -> CurrentUserAccessSnapshotV1:
        assert scenario_ref == _ref(80)
        assert self._snapshot.expires_at > caller_deadline.expires_at
        snapshot = replace(self._snapshot)
        self.snapshots.append(snapshot)
        return snapshot


class _CatalogReadGateway(ScriptModel):
    """只根据原生目录和原文工具返回决定下一步，不使用评测标签。"""

    def __init__(self, world: _EvaluationReadingWorld, *, revoke_after_read: bool = False) -> None:
        self.world = world
        self.revoke_after_read = revoke_after_read
        self.actions: list[str] = []
        super().__init__(self._next_turn, self._next_turn, self._next_turn)
        self.inputs = self.requests

    def _next_turn(self, request: ModelRequest) -> ScriptResult:
        """依照实际收到的目录或原文结果选择知识工具或提交引用。"""

        observations = _model_observations(request)
        if not observations:
            self.actions.append("knowledge.catalog")
            return native_tool_turn(("knowledge.catalog", {}))

        observation = observations[-1]
        if observation.tool_ref == "knowledge.catalog":
            documents = observation.data["documents"]
            assert isinstance(documents, list) and documents
            document = documents[0]
            assert isinstance(document, dict) and isinstance(document["source_ref"], str)
            self.actions.append("knowledge.read")
            return native_tool_turn(("knowledge.read", {"source_refs": [document["source_ref"]]}))

        assert observation.tool_ref == "knowledge.read" and observation.status == "success"
        assert observation.citations
        self.actions.append("finish")
        if self.revoke_after_read:
            self.world.revoke_user_access()
        return task_answer_turns(TaskFinish(
            answer="原文确认了所需事实。" + "".join(f"[^{item.citation_id}]" for item in observation.citations),
            citation_ids=tuple(item.citation_id for item in observation.citations),
        ))


def _object_fields(value: object) -> dict[str, object]:
    """窄化固定候选 JSON 对象；fixture 形状漂移时立即失败。"""
    if not isinstance(value, dict):
        raise AssertionError("reading fixture JSON object is invalid")
    fields: dict[str, object] = {}
    for key, item in value.items():
        if not isinstance(key, str):
            raise AssertionError("reading fixture JSON key is invalid")
        fields[key] = item
    return fields


def _reading_flow(
    world: _EvaluationReadingWorld,
    gateway: _CatalogReadGateway,
    database: PostgresDatabase,
) -> tuple[EvaluationApplicationFlowV1, _ReadingAuthority, EvaluationQuerySessionV1]:
    """保留正式任务、消息、候选授权核心和分析服务，只替换候选 I/O 与模型输出。"""
    ticks, references = count(1_000_000_000, 100), count(90)

    def clock() -> tuple[datetime, int]:
        return _NOW, next(ticks)

    candidate_catalog = _Catalog(world)
    query = EvaluationQuerySessionV1(
        use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
        core=world.service()._core,
        catalog=candidate_catalog,
        analysis=world.analysis_service(),
        require_verification_valid=candidate_catalog.require_valid,
        boottime_ns=lambda: 1_000_000_000,
        utc_now=lambda: world.observed,
    )
    authority = _ReadingAuthority()
    flow = EvaluationApplicationFlowV1(
        query,
        authority,
        gateway,
        space_ref=_ref(1),
        clock=clock,
        time_configuration=_time_configuration,
        new_uuidv7=lambda: _ref(next(references)),
        new_ref=UuidReferenceFactory.new_ref,
        as_of_label=lambda _material: None,
        knowledge_tool_factory=build_knowledge_task_tools,
        open_conversations=lambda: _open_test_conversations(database, clock),
        run_ref=_ref(81),
        target_digest="sha256:" + "e" * 64,
        display_timezone="UTC",
    )
    return flow, authority, query


def _reading_deadline() -> KnowledgeCallerDeadlineV1:
    return KnowledgeCallerDeadlineV1(_NOW + timedelta(seconds=40), 40_000_000_000)
