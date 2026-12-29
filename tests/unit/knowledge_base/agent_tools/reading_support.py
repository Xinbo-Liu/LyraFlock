"""任务原文读取与目录采用测试世界；实际目录、ACL、冻结和正文仍由知识应用服务执行。"""

import json
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
from typing import Any

from pydantic import JsonValue

from agent_contracts.knowledge.context import CurrentUserAccessSnapshotV1
from agent_contracts.knowledge.documents import DocumentSourceChoice
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from agent_contracts.knowledge.purpose import GENERAL_KNOWLEDGE_POLICY_V1
from app.application.auth.task_identity_models import TaskExecutionIdentity
from app.application.conversation.knowledge_runtime import KnowledgeConversationRuntime
from app.application.tasks.authorization import task_identity_reference, task_owner
from app.application.tasks.knowledge_adapter import KnowledgeTaskAdapter
from app.application.tasks.models import TaskOrigin, TaskOwner
from app.application.tasks.ports import TaskToolContext
from app.composition.knowledge_tools import build_knowledge_task_tool
from app.schemas.context import TrustedContext, conversation_owner_partition_ref
from knowledge_base.application.query.relations import query_canonical_policy_v1
from knowledge_base.domain.analysis.documents import match_document_names
from knowledge_base.domain.query.models import QueryCatalogRecordV1
from knowledge_base.ports.analysis import AnalysisMaterialCursorV1, DocumentPolicyPageV1
from tests.identity_access_test_support import build_test_trusted_context
from tests.unit.knowledge_base.agent_tools.query_support import _Query
from tests.unit.knowledge_base.analysis._knowledge_reading_support import _AnalysisWorld
from tests.unit.knowledge_base.query._knowledge_query_service_test_support import _NOW, _ref, _request, _row


class _ReadingWorld(_AnalysisWorld):
    """只补目录调用观测，实际权限和原文校验继续由正式应用服务执行。"""

    async def header(self, **kwargs: object) -> QueryCatalogRecordV1:
        """记录新冻结是否重取当前版本，续读不得重建原范围。"""
        self.calls.append("active-header")
        return await super().header(**kwargs)


def _workbook(frames: list[bytes]) -> _ReadingWorld:
    """原生工作簿使用正式知识读取与原始行核验，仅替换测试储存中的文档类型。"""
    world = _ReadingWorld(nodes=1, bodies=(b"\n".join(frames).decode(),))
    only, = world.materials
    value = only.to_object()
    document, material = value["document"], value["material"]
    assert isinstance(document, dict) and isinstance(material, dict)
    source_identity = document["source_identity"]
    assert isinstance(source_identity, dict)
    source_identity["media_type"] = "xlsx"
    material["material_kind"] = "table"
    world.materials[0] = _row("analysis_material", only.record_ref, value)
    return world


class _HistoricalReadingWorld(_ReadingWorld):
    """全文与历史授权共享同一批真实原单元，允许逐项检验读取依赖的完整性。"""

    def __init__(self, *, nodes: int) -> None:
        """为原文目录补齐历史查询元数据，不模拟授权允许结果。"""
        super().__init__(
            nodes=nodes, bodies=tuple(f"第{index + 1}行，金额{100 + index}万元。" for index in range(nodes))
        )
        template = self.units[0].to_object()
        for index, row in enumerate(self.materials):
            value = row.to_object()
            material, binding, document = value["material"], value["binding"], value["document"]
            assert isinstance(material, dict) and isinstance(binding, dict) and isinstance(document, dict)
            evidence_ref = _ref(2000 + index)
            raw = self.raw[row.record_ref]
            unit = template | {
                "material_ref": row.record_ref,
                "evidence_unit_ref": evidence_ref,
                "content_digest_hex": sha256(raw).hexdigest(),
                "content_object_ref": "sha256:" + sha256(raw).hexdigest(),
                "content_byte_range": {"start_byte": 0, "end_byte_exclusive": len(raw)},
            }
            self.catalog.extend(
                (_row("material", row.record_ref, material), _row("material_acl_binding", row.record_ref, binding))
            )
            self.units.append(_row("evidence_unit", evidence_ref, unit))
        self.catalog = [
            row for row in self.catalog if not (row.record_kind == "canonical_document" and row.record_ref == _ref(103))
        ]
        document = self.materials[0].to_object()["document"]
        assert isinstance(document, dict)
        self.catalog.append(_row("canonical_document", _ref(103), document))


class _TwoSourceReadingWorld(_ReadingWorld):
    """同号的两个来源共享真实查询与全文目录，便于验证候选定位后的连续取证。"""

    def __init__(self) -> None:
        """每个来源各有一份完整原文；最终历史核权也使用同一材料与单元元数据。"""
        super().__init__(nodes=2, bodies=("星桥方案采用风电技术。", "北辰方案采用光伏技术。"))
        for index, row in enumerate(self.materials):
            value = row.to_object()
            material, document, binding = value["material"], value["document"], value["binding"]
            version, declaration = value["version"], value["declaration"]
            assert isinstance(material, dict) and isinstance(document, dict) and isinstance(binding, dict)
            assert isinstance(version, dict) and isinstance(declaration, dict)
            source_ref, version_ref, document_ref = (
                _ref(100 + 10 * index),
                _ref(101 + 10 * index),
                _ref(103 + 10 * index),
            )
            raw = self.raw[row.record_ref]
            material.update(source_version_ref=version_ref, canonical_document_ref=document_ref)
            metadata = material["metadata"]
            assert isinstance(metadata, dict)
            metadata["parent_locator"] = {
                "locator_kind": "canonical_node",
                "node_ordinal": 1,
                "node_path": ["document", "node-1"],
                "byte_range": {"start_byte": 0, "end_byte_exclusive": len(raw)},
            }
            document.update(
                canonical_document_ref=document_ref,
                source_version_ref=version_ref,
                content_object_ref="sha256:" + sha256(raw).hexdigest(),
                size_bytes=len(raw),
            )
            value["source"] = {"source_ref": source_ref, "access_state": "readable"}
            version.update(self.sources[index])
            policy = next(
                item.to_object()
                for item in self.catalog
                if item.record_kind == "acl_policy" and item.record_ref == _ref(104 + 10 * index) + ":1"
            )
            value["policy"] = policy
            binding["acl_policy_ref"] = policy["acl_policy_ref"]
            declaration.update(source_ref=source_ref, source_version_ref=version_ref)
            self.materials[index] = _row("analysis_material", row.record_ref, value)
            self.catalog = [item for item in self.catalog if item.record_ref != document_ref]
            self.catalog.extend(
                (
                    _row("material", row.record_ref, material),
                    _row("material_acl_binding", row.record_ref, binding),
                    _row("canonical_document", document_ref, document),
                )
            )
            evidence_ref = _ref(2000 + index)
            unit = self.units[index].to_object()
            unit.update(
                source_ref=source_ref,
                material_ref=row.record_ref,
                evidence_unit_ref=evidence_ref,
                content_digest_hex=sha256(raw).hexdigest(),
                content_byte_range={"start_byte": 0, "end_byte_exclusive": len(raw)},
                content_object_ref="sha256:" + sha256(raw).hexdigest(),
            )
            self.units.append(_row("evidence_unit", evidence_ref, unit))
        self.header_value["selected_source_versions"] = [
            {"source_ref": _ref(100 + 10 * index), "source_version_ref": _ref(101 + 10 * index)} for index in range(2)
        ]

    async def document_candidates(
        self, *, name: str | None = None, source_refs: tuple[str, ...] = (), **_: object,
    ) -> tuple[DocumentSourceChoice, ...]:
        """双来源目录与实际材料一致；受理核权和读取仍经过真实资料服务。"""
        original, = await super().document_candidates()
        choices = []
        for row in self.materials:
            value = row.to_object()
            source, version, document = value["source"], value["version"], value["document"]
            assert isinstance(source, dict) and isinstance(version, dict) and isinstance(document, dict)
            source_ref, version_ref, document_ref = (source["source_ref"], version["source_version_ref"],
                                                     document["canonical_document_ref"])
            assert isinstance(source_ref, str) and isinstance(version_ref, str) and isinstance(document_ref, str)
            if source_refs and source_ref not in source_refs:
                continue
            label, business_at, timezone = (version["citation_version_label"], version["business_effective_at"],
                                           version["business_timezone"])
            assert isinstance(label, str) and (business_at is None or isinstance(business_at, str))
            assert isinstance(timezone, str)
            same_source = source_ref == original.source_ref
            choices.append(DocumentSourceChoice(source_ref, version_ref,
                original.source_label if same_source else "项目方案",
                original.original_filename if same_source else None, published=True,
                original_filenames=original.original_filenames if same_source else (),
                canonical_document_refs=(document_ref,), version_label=label,
                business_effective_at=business_at, business_timezone=timezone))
        result = tuple(choices)
        return result if not name else match_document_names(name, result)

    async def material_page(
        self, *, after: AnalysisMaterialCursorV1 | None, source_version_refs: tuple[str, ...] = (),
        material_refs: tuple[str, ...] | None = None, **kwargs: object,
    ) -> tuple[QueryCatalogRecordV1, ...]:
        """按真实全文端口的版本参数隔离两份目录，不把另一个来源混进当前分页。"""
        assert isinstance(source_version_refs, tuple) and all(isinstance(item, str) for item in source_version_refs)
        rows = await super().material_page(after=after, source_version_refs=source_version_refs,
                                          material_refs=material_refs, **kwargs)
        selected = []
        for row in rows:
            material = row.to_object()["material"]
            assert isinstance(material, dict)
            if material["source_version_ref"] in source_version_refs:
                selected.append(row)
        return tuple(selected)


class _NamedReadingWorld(_ReadingWorld):
    """同一来源包含两份真实原文件，以正文和文档身份区分文件选择。"""

    def __init__(self, *, duplicate_name: bool = False) -> None:
        """分别构造原文范围，并保留共享来源、版本及授权身份。"""
        super().__init__(nodes=2, bodies=("第一份资料第1节。", "第一份资料第2节。"))
        additional = _AnalysisWorld(nodes=2, bodies=("第二份资料第1节。", "第二份资料第2节。"))
        for index, row in enumerate(additional.materials):
            value = row.to_object()
            material, binding, document = value["material"], value["binding"], value["document"]
            assert isinstance(material, dict) and isinstance(binding, dict) and isinstance(document, dict)
            material_ref = _ref(5000 + index)
            material.update(material_ref=material_ref, canonical_document_ref=_ref(900))
            binding["material_ref"] = material_ref
            document["canonical_document_ref"] = _ref(900)
            identity = document["source_identity"]
            assert isinstance(identity, dict)
            identity["source_object_ref"] = _ref(901)
            self.materials.append(_row("analysis_material", material_ref, value))
            self.raw[material_ref] = additional.raw[row.record_ref]
        self.filenames = ("Première.docx", "Première.docx" if duplicate_name else "Deuxième.docx")
        self.candidate_version_ref = _ref(101)
        self.candidate_document_refs = (_ref(103), _ref(900))
        self.candidate_source_refs = (_ref(100), _ref(100))

    def deny_document(self, document_ref: str) -> None:
        """只撤回指定文件的实际策略，共享来源的其他文件仍属于原授权。"""
        for index, row in enumerate(self.materials):
            value = row.to_object()
            material, policy, binding = value["material"], value["policy"], value["binding"]
            assert isinstance(material, dict) and isinstance(policy, dict) and isinstance(binding, dict)
            if material["canonical_document_ref"] != document_ref:
                continue
            policy["acl_policy_ref"] = _ref(904 if document_ref == _ref(900) else 905)
            policy["deny_user_account_refs"] = policy["allow_user_account_refs"]
            canonical = query_canonical_policy_v1(policy, space_ref=_ref(1))
            canonical.pop("canonical_digest")
            policy["canonical_digest_hex"] = sha256(canonical_json_bytes_v1(canonical)).hexdigest()
            binding["acl_policy_ref"] = policy["acl_policy_ref"]
            self.materials[index] = _row(row.record_kind, row.record_ref, value)

    async def document_candidates(
        self, *, name: str | None = None, source_refs: tuple[str, ...] = (), **_: object
    ) -> tuple[DocumentSourceChoice, ...]:
        """模拟正式目录按文件名筛选后聚合同一来源的文件身份，不模拟冻结或正文读取。"""
        self.calls.append("document-candidates")
        per_file = tuple(
            DocumentSourceChoice(
                source,
                self.candidate_version_ref,
                "共享来源",
                filename,
                published=True,
                canonical_document_refs=(document,),
                original_filenames=(filename,),
            )
            for filename, document, source in zip(
                self.filenames, self.candidate_document_refs, self.candidate_source_refs, strict=True
            )
            if not source_refs or source in source_refs
        )
        selected = per_file if name is None else match_document_names(name, per_file)
        if not selected:
            return ()
        choices = []
        for source in sorted({item.source_ref for item in selected}):
            source_files = tuple(item for item in selected if item.source_ref == source)
            filenames = tuple(sorted({item.original_filename for item in source_files if item.original_filename}))
            choices.append(
                DocumentSourceChoice(
                    source,
                    self.candidate_version_ref,
                    "共享来源",
                    filenames[0] if len(filenames) == 1 else None,
                    published=True,
                    canonical_document_refs=tuple(
                        sorted({ref for item in source_files for ref in item.canonical_document_refs})
                    ),
                    original_filenames=filenames,
                )
            )
        return tuple(choices)


class _MixedCatalogWorld(_NamedReadingWorld):
    """同名目录包含已解析文件和合法未解析来源，后者只提供元数据与默认 ACL。"""

    def __init__(self) -> None:
        """未解析来源不伪造原文件身份，也不借用已解析文件的可读结论。"""
        super().__init__()
        self.unparsed_choice = DocumentSourceChoice(
            _ref(120), _ref(121), "未解析来源", "Première.docx", published=False, original_filenames=("Première.docx",)
        )
        value = self.materials[0].to_object()
        policy = value["policy"]
        assert isinstance(policy, dict)
        self.unparsed_policy = _row("acl_policy", str(policy["acl_policy_ref"]) + ":1", policy)

    async def document_candidates(
        self, *, name: str | None = None, source_refs: tuple[str, ...] = (), **kwargs: object
    ) -> tuple[DocumentSourceChoice, ...]:
        """目录数据仍经过正式名称层与权限裁决，不模拟任务采用或结果读取。"""
        choices = await super().document_candidates(name=name, source_refs=source_refs, **kwargs)
        if not source_refs or self.unparsed_choice.source_ref in source_refs:
            choices = (*choices, self.unparsed_choice)
        return choices if name is None else match_document_names(name, choices)

    async def document_policies(
        self, *, source_version_ref: str | None = None, canonical_document_refs: tuple[str, ...] = (), **kwargs: Any
    ) -> DocumentPolicyPageV1:
        """独立未解析来源使用实际策略记录，已解析文件继续读取原文件策略。"""
        if source_version_ref == self.unparsed_choice.source_version_ref:
            assert not canonical_document_refs
            return DocumentPolicyPageV1(_ref(1), self.observed, (self.unparsed_policy,), (), 1, _ref(2))
        return await super().document_policies(
            source_version_ref=source_version_ref, canonical_document_refs=canonical_document_refs, **kwargs
        )


class _ReaderIdentity:
    """为知识服务和任务适配器提供同一当前 ACL 输入，不承接任务受理或登录生命周期。"""

    def __init__(self, current_access: Callable[[], Awaitable[CurrentUserAccessSnapshotV1]] | None = None) -> None:
        self.current_access = current_access

    async def current_knowledge_access_snapshot(self, context: TrustedContext) -> CurrentUserAccessSnapshotV1:
        """以原账户绑定构造快照，身份不同立即拒绝。"""
        snapshot = (_request().current_user_access_snapshot if self.current_access is None
                    else await self.current_access())
        assert context.identity.principal_id == snapshot.user_account_ref
        return replace(
            snapshot, organization_context_ref=context.org_context_ref, auth_session_ref=context.auth_session_ref,
            department_refs=(context.organization.department_id,),
            position_refs=(context.organization.position_ref,) if context.organization.position_ref else (),
            effective_scope_refs=tuple(context.effective_scope.scope_refs),
        )

    async def snapshot(
        self, owner: TaskOwner, metadata: dict[str, JsonValue], *,
        execution_identity: TaskExecutionIdentity | None = None, execution: bool = False,
    ) -> CurrentUserAccessSnapshotV1:
        """适配器用例只替换当前权限端口，资料查询、冻结、采用与错误映射均保持真实。"""
        snapshot = (_request().current_user_access_snapshot if self.current_access is None
                    else await self.current_access())
        assert (owner.source, owner.principal_id) == (snapshot.identity_source, snapshot.user_account_ref)
        return snapshot


def _setup(world: _ReadingWorld) -> tuple[KnowledgeTaskAdapter, TaskToolContext, KnowledgeConversationRuntime]:
    """连接真实资料服务与服务端选择范围，模型无法注入权限上下文。"""
    identity = _ReaderIdentity()
    runtime = KnowledgeConversationRuntime(
        _Query(change_before_write=False),
        identity,
        lambda: (_NOW, 1_000_000_000),
        lambda: _ref(91),
        lambda _: None,
        world.analysis_service(),
        use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
    )
    original = build_test_trusted_context(principal_id="user-one", scope_refs=())
    trusted = TrustedContext.model_validate(
        {
            **original.model_dump(),
            "identity_source": "workbench", "org_context_ref": "org-one",
            "authorization_space_ref": conversation_owner_partition_ref("workbench", original.identity_partition_ref),
        }
    )
    context = TaskToolContext(
        task_ref="task_read",
        step_ref="step_first",
        owner=task_owner(trusted),
        source_scope=(_ref(100),),
        deadline_at=_NOW + timedelta(seconds=600),
        origin=TaskOrigin(trusted.trace_id, None, task_identity_reference(trusted)),
        knowledge_scope=json.loads(_request().knowledge_scope.canonical_bytes()),
        space_ref=_ref(1), conversation_id="conv_read", user_message_id="msg_read",
    )
    return build_knowledge_task_tool("read", runtime, identity), context, runtime
