"""评测题集的不可变定义、对象目录、内容校验与逐项装载。"""

from __future__ import annotations

import hashlib
from collections.abc import Awaitable, Callable, Iterator, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType

from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    decode_canonical_json_object_v1,
    require_uuidv7_v1,
)
from knowledge_base.evaluation.dataset import (
    EvaluationDatasetContextV1,
    EvaluationDatasetLoaderV1,
    EvaluationDatasetObjectKindV1,
    EvaluationSourcePreparationV1,
    FrozenEvaluationDatasetV1,
    load_evaluation_dataset_async_v1,
    read_evaluation_manifest_v1,
)
from knowledge_base.evaluation.evidence import require_evaluation_digest_v1

# 上限约束单个 JSON 对象及其索引，不限制整份资料集为同一个传输报文。
EVALUATION_OBJECT_MAXIMUM_BYTES_V1 = 1_048_576
EVALUATION_DEFINITION_MAXIMUM_BYTES_V1 = 1_048_576


class EvaluationObjectKindV1(StrEnum):
    """持久定义实际引用的内容种类，不接收路径或任意文件种类。"""

    SAMPLE = "sample"
    EVIDENCE_ATOM = "evidence_atom"
    QUALIFICATION = "qualification"
    COUNTERPART_MANIFEST = "counterpart_manifest"


def json_object(value: object, fields: set[str] | None = None) -> dict[str, object]:
    """限定对象字段，防止未知选择器混入清单。"""
    if not isinstance(value, dict) or (fields is not None and set(value) != fields):
        raise KnowledgeContractError("evaluation_definition_object_invalid")
    return value


def json_array(value: object) -> list[object]:
    """缺失清单不是空清单。"""
    if not isinstance(value, list):
        raise KnowledgeContractError("evaluation_definition_inventory_invalid")
    return value


def reference_text(value: object) -> str:
    """引用不接受数字、布尔值或隐式转换。"""
    if not isinstance(value, str) or not value:
        raise KnowledgeContractError("evaluation_definition_reference_invalid")
    return value


def content_digest(raw: bytes) -> str:
    """存储身份覆盖完整原字节，包含对象自身的业务摘要字段。"""
    return "sha256:" + hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True, slots=True)
class EvaluationObjectReferenceV1:
    """目录中的单个内容身份；取得引用不等于已获正文读取权限。"""

    kind: EvaluationObjectKindV1
    object_ref: str
    content_digest: str
    size_bytes: int
    source_version_refs: tuple[str, ...]
    material_refs: tuple[str, ...]

    def __post_init__(self) -> None:
        """拒绝任意路径、超大对象和不完整的身份。"""
        if type(self.kind) is not EvaluationObjectKindV1:
            raise KnowledgeContractError("evaluation_object_kind_invalid")
        require_uuidv7_v1(self.object_ref, field_name="evaluation_object_ref")
        require_evaluation_digest_v1(self.content_digest)
        if type(self.size_bytes) is not int or not 0 < self.size_bytes <= EVALUATION_OBJECT_MAXIMUM_BYTES_V1:
            raise KnowledgeContractError("evaluation_object_size_invalid")
        if not self.source_version_refs:
            raise KnowledgeContractError("evaluation_object_dependencies_missing")
        for refs in (self.source_version_refs, self.material_refs):
            if type(refs) is not tuple or refs != tuple(sorted(set(refs))):
                raise KnowledgeContractError("evaluation_object_dependencies_invalid")
            for ref in refs:
                require_uuidv7_v1(ref, field_name="evaluation_dependency_ref")

    def to_object(self) -> dict[str, object]:
        """持久清单复用此定义，不保存文件系统位置。"""
        return {"kind": self.kind.value, "object_ref": self.object_ref,
                "content_digest": self.content_digest, "size_bytes": self.size_bytes,
                "source_version_refs": list(self.source_version_refs), "material_refs": list(self.material_refs)}

    @classmethod
    def from_object(cls, original: object) -> EvaluationObjectReferenceV1:
        """从存储恢复同一严格引用。"""
        value = json_object(original, set(cls.__dataclass_fields__))
        size = value["size_bytes"]
        if type(size) is not int:
            raise KnowledgeContractError("evaluation_object_size_invalid")
        return cls(EvaluationObjectKindV1(reference_text(value["kind"])), reference_text(value["object_ref"]),
                   reference_text(value["content_digest"]), size,
                   tuple(reference_text(ref) for ref in json_array(value["source_version_refs"])),
                   tuple(reference_text(ref) for ref in json_array(value["material_refs"])))

    def matches_content(self, raw: bytes) -> bool:
        """按登记长度与摘要核对已取得的对象字节。"""
        return type(raw) is bytes and len(raw) == self.size_bytes and content_digest(raw) == self.content_digest

    def inherited_content(self, objects: Mapping[str, bytes]) -> bytes | None:
        """按内容摘要取得正文，也接受按唯一业务引用提供的对象映射。"""
        raw = objects.get(self.content_digest)
        return objects.get(self.object_ref) if raw is None else raw

    def decode(self, raw: bytes) -> Mapping[str, object]:
        """核对大小、内容摘要和业务引用，返回该对象的规范 JSON 内容。"""
        if not self.matches_content(raw):
            raise KnowledgeContractError("evaluation_object_content_mismatch")
        value = decode_canonical_json_object_v1(raw, field_name="evaluation_object")
        field = {EvaluationObjectKindV1.SAMPLE: "sample_ref", EvaluationObjectKindV1.EVIDENCE_ATOM: "evidence_atom_ref",
                 EvaluationObjectKindV1.QUALIFICATION: "qualification_ref",
                 EvaluationObjectKindV1.COUNTERPART_MANIFEST: "dataset_ref"}[self.kind]
        if value.get(field) != self.object_ref:
            raise KnowledgeContractError("evaluation_object_reference_mismatch")
        return value

    def verify(self, raw: bytes) -> bytes:
        """核对内容和业务引用，保留原始规范字节供存储或后续完整校验。"""
        self.decode(raw)
        return raw


@dataclass(frozen=True, slots=True, repr=False)
class EvaluationDatasetDefinitionV1:
    """不可变定义修订：清单和分组元数据独立于正文、构建与运行身份。"""

    canonical_bytes: bytes
    manifest_canonical_bytes: bytes
    objects: tuple[EvaluationObjectReferenceV1, ...]
    source_preparations: tuple[EvaluationSourcePreparationV1, ...]
    counterpart_dataset_bindings: tuple[tuple[str, str], ...]
    space_ref: str = field(init=False)
    dataset_ref: str = field(init=False)
    dataset_role: str = field(init=False)
    audience_kind: str = field(init=False)
    identity_digest: str = field(init=False)

    def __post_init__(self) -> None:
        """从原清单核对样本与证据清单，固定该定义的空间、题集、用途和修订摘要。"""
        manifest = read_evaluation_manifest_v1(self.manifest_canonical_bytes)
        for kind, name, ref_field in (
            (EvaluationObjectKindV1.SAMPLE, "samples", "sample_ref"),
            (EvaluationObjectKindV1.EVIDENCE_ATOM, "evidence_atoms", "evidence_atom_ref"),
        ):
            expected = [reference_text(json_object(item)[ref_field]) for item in json_array(manifest[name])]
            if [item.object_ref for item in self.objects if item.kind is kind] != expected:
                raise KnowledgeContractError("evaluation_definition_member_mismatch")
        object.__setattr__(self, "space_ref", reference_text(manifest["space_ref"]))
        object.__setattr__(self, "dataset_ref", reference_text(manifest["dataset_ref"]))
        object.__setattr__(self, "dataset_role", reference_text(manifest["dataset_role"]))
        object.__setattr__(self, "audience_kind", reference_text(manifest["audience_kind"]))
        object.__setattr__(self, "identity_digest", content_digest(self.canonical_bytes))

    @classmethod
    def from_canonical_bytes(cls, raw: bytes) -> EvaluationDatasetDefinitionV1:
        """读取有界目录并核完整引用集合；不加载任何样本正文。"""
        if type(raw) is not bytes or not 0 < len(raw) <= EVALUATION_DEFINITION_MAXIMUM_BYTES_V1:
            raise KnowledgeContractError("evaluation_definition_size_invalid")
        value = json_object(decode_canonical_json_object_v1(raw, field_name="evaluation_definition"), {
            "schema_version", "dataset_manifest", "objects", "source_preparations", "counterpart_dataset_bindings",
        })
        if value["schema_version"] != "kb.evaluation-dataset-definition/2":
            raise KnowledgeContractError("evaluation_definition_schema_invalid")
        manifest_bytes = canonical_json_bytes_v1(json_object(value["dataset_manifest"]))
        objects = tuple(EvaluationObjectReferenceV1.from_object(item) for item in json_array(value["objects"]))
        keys = [(item.kind.value, item.object_ref) for item in objects]
        if keys != sorted(set(keys)):
            raise KnowledgeContractError("evaluation_definition_inventory_order_invalid")
        if not any(item.kind is EvaluationObjectKindV1.SAMPLE for item in objects):
            raise KnowledgeContractError("evaluation_definition_samples_missing")
        if sum(item.kind is EvaluationObjectKindV1.QUALIFICATION for item in objects) > 1:
            raise KnowledgeContractError("evaluation_definition_qualification_ambiguous")
        preparations = []
        for original in json_array(value["source_preparations"]):
            item = json_object(original, set(EvaluationSourcePreparationV1.__dataclass_fields__))
            preparations.append(EvaluationSourcePreparationV1(**{name: reference_text(item[name])
                for name in EvaluationSourcePreparationV1.__dataclass_fields__}))
        refs = [item.source_object_ref for item in preparations]
        if not refs or refs != sorted(set(refs)):
            raise KnowledgeContractError("evaluation_definition_source_inventory_invalid")
        counterparts = []
        for original in json_array(value["counterpart_dataset_bindings"]):
            item = json_object(original, {"dataset_ref", "dataset_identity_digest"})
            ref, digest = reference_text(item["dataset_ref"]), reference_text(item["dataset_identity_digest"])
            require_uuidv7_v1(ref, field_name="counterpart_dataset_ref")
            require_evaluation_digest_v1(digest)
            counterparts.append((ref, digest))
        if counterparts != sorted(set(counterparts)) or len({ref for ref, _ in counterparts}) != len(counterparts):
            raise KnowledgeContractError("evaluation_definition_counterpart_inventory_invalid")
        if [item.object_ref for item in objects if item.kind is EvaluationObjectKindV1.COUNTERPART_MANIFEST] != [
            ref for ref, _ in counterparts
        ]:
            raise KnowledgeContractError("evaluation_definition_counterpart_inventory_invalid")
        return cls(raw, manifest_bytes, objects, tuple(preparations), tuple(counterparts))


class _ObjectMap(Mapping[str, bytes]):
    """只保留引用；取值时授权读取单个对象，不缓存正文或在遍历时全量加载。"""

    def __init__(self, refs: tuple[EvaluationObjectReferenceV1, ...],
                 reader: Callable[[EvaluationObjectReferenceV1], bytes]) -> None:
        self._refs = {item.object_ref: item for item in refs}
        self._reader = reader

    def __getitem__(self, key: str) -> bytes:
        ref = self._refs[key]
        return ref.verify(self._reader(ref))

    def __iter__(self) -> Iterator[str]:
        return iter(self._refs)

    def __len__(self) -> int:
        return len(self._refs)


@dataclass(frozen=True, slots=True, repr=False)
class EvaluationDatasetAssetsV1:
    """供现有资料集加载器消费的按引用读取视图，没有整包正文副本。"""

    manifest_canonical_bytes: bytes
    sample_objects: Mapping[str, bytes]
    evidence_atom_objects: Mapping[str, bytes]
    qualification_canonical_bytes: bytes | None
    source_preparations: tuple[EvaluationSourcePreparationV1, ...]
    counterpart_manifests: tuple[bytes, ...]
    counterpart_dataset_bindings: tuple[tuple[str, str], ...]

    @classmethod
    def open(cls, definition: EvaluationDatasetDefinitionV1,
             reader: Callable[[EvaluationObjectReferenceV1], bytes]) -> EvaluationDatasetAssetsV1:
        """资格和对应清单在此读取；样本及证据在原加载器逐项消费，枚举引用不触发正文读取。

        目录已绑定当前读取主体；读取器每次取正文仍须核对当前授权。
        """
        inventories = {kind: tuple(item for item in definition.objects if item.kind is kind)
                       for kind in EvaluationObjectKindV1}
        qualifications = inventories[EvaluationObjectKindV1.QUALIFICATION]
        counterparts = tuple(item.verify(reader(item))
                             for item in inventories[EvaluationObjectKindV1.COUNTERPART_MANIFEST])
        _require_counterparts(definition, counterparts)
        return cls(
            definition.manifest_canonical_bytes, _ObjectMap(inventories[EvaluationObjectKindV1.SAMPLE], reader),
            _ObjectMap(inventories[EvaluationObjectKindV1.EVIDENCE_ATOM], reader),
            None if not qualifications else qualifications[0].verify(reader(qualifications[0])),
            definition.source_preparations, counterparts, definition.counterpart_dataset_bindings,
        )


@dataclass(frozen=True, slots=True, repr=False)
class PreparedEvaluationDatasetV1:
    """已校验定义与待保存的结构化对象；准备阶段无持久写入副作用。"""

    definition: EvaluationDatasetDefinitionV1
    objects: Mapping[str, bytes]
    base_definition: EvaluationDatasetDefinitionV1 | None = None

    def __post_init__(self) -> None:
        """核验同一份待保存对象快照，继承的内容沿用原定义的登记身份。"""
        objects = dict(self.objects)
        base = self.base_definition
        expected: set[str] = set()
        if base is None:
            expected = {item.content_digest for item in self.definition.objects}
        elif base is not self.definition:
            if (base.space_ref, base.dataset_ref) != (self.definition.space_ref, self.definition.dataset_ref):
                raise KnowledgeContractError("evaluation_definition_predecessor_mismatch")
            inherited = {(item.kind, item.object_ref): item for item in base.objects}
            expected = {item.content_digest for item in self.definition.objects
                        if inherited.get((item.kind, item.object_ref)) != item}
        if objects.keys() != expected:
            raise KnowledgeContractError("evaluation_prepared_object_inventory_invalid")
        if objects:
            for reference in self.definition.objects:
                if reference.content_digest in objects:
                    reference.verify(objects[reference.content_digest])
        object.__setattr__(self, "objects", MappingProxyType(objects))


def prepare_evaluation_dataset_definition_v1(
    *, manifest_canonical_bytes: bytes, sample_objects: Mapping[str, bytes], evidence_atom_objects: Mapping[str, bytes],
    qualification_canonical_bytes: bytes | None, source_preparations: tuple[EvaluationSourcePreparationV1, ...],
    counterpart_manifests: tuple[bytes, ...], counterpart_dataset_bindings: tuple[tuple[str, str], ...],
    expected_context: EvaluationDatasetContextV1,
) -> PreparedEvaluationDatasetV1:
    """形成不可变定义和对象集合；已确认定义仅由后续操作者确认事务推进。

    资料关联由独立取得的当前目录及原加载器核定，不能由待保存清单自己声明。
    加载器不证明标准答案真值；当前账户权限仍由调用服务检查，这里不推进当前定义。
    """
    loader = EvaluationDatasetLoaderV1(
        manifest_canonical_bytes, sample_refs=sample_objects, atom_refs=evidence_atom_objects,
        qualification_canonical_bytes=qualification_canonical_bytes, expected_context=expected_context,
        counterpart_manifests=counterpart_manifests,
    )
    atom_bytes: dict[str, bytes] = {}
    for ref in loader.manifest.atoms:
        raw = evidence_atom_objects[ref]
        loader.add_atom(ref, raw)
        atom_bytes[ref] = raw
    dataset = loader.load_samples(sample_objects)
    manifest = loader.manifest.document
    if counterpart_dataset_bindings != expected_context.counterpart_dataset_bindings:
        raise KnowledgeContractError("evaluation_definition_counterpart_inventory_invalid")
    sources = {item.source_object_ref: item for item in expected_context.source_objects}
    prepared = {item.source_object_ref: item for item in source_preparations}
    if (len(prepared) != len(source_preparations) or set(prepared) != set(sources) or any(
        (item.source_object_digest, item.source_version_ref, item.source_family_ref, item.frozen_dataset_role) !=
        (sources[ref].source_object_digest, sources[ref].source_version_ref,
         sources[ref].source_family_ref, sources[ref].frozen_dataset_role)
        for ref, item in prepared.items()
    )):
        raise KnowledgeContractError("evaluation_definition_preparation_mismatch")
    refs: list[EvaluationObjectReferenceV1] = []
    objects: dict[str, bytes] = {}

    def source_refs(manifest_value: dict[str, object]) -> dict[str, tuple[str, ...]]:
        """分组关系已经由原加载器核验，沿同一来源对象取得实际版本关联。"""
        partition = json_object(manifest_value["split_and_near_duplicate_result"])
        return {reference_text(json_object(item)["sample_ref"]): tuple(
                    reference_text(ref) for ref in json_array(json_object(item)["source_object_refs"]))
                for item in json_array(partition["assignments"])}

    def dependencies(
        refs: tuple[str, ...], atom_refs: set[str] | None = None,
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """保留划分与证据的来源版本。有证据时登记原材料，其余对象登记所选来源的全部材料。"""
        selected = [sources[ref] for ref in refs]
        observations = [loader.atoms[ref].expected for ref in atom_refs] if atom_refs else []
        versions = {item.source_version_ref for item in selected}
        versions.update(item.source_version_ref for item in observations)
        materials = ({item.material_ref for item in observations} if observations
                     else {ref for item in selected for ref in item.material_refs})
        return tuple(sorted(versions)), tuple(sorted(materials))

    def save(kind: EvaluationObjectKindV1, ref: str, raw: bytes,
             source_versions: tuple[str, ...], materials: tuple[str, ...]) -> None:
        """收集内容和来源引用，供完整定义定稿时一并核验。"""
        item = EvaluationObjectReferenceV1(kind, ref, content_digest(raw), len(raw), source_versions, materials)
        objects[item.content_digest] = raw
        refs.append(item)

    assignments = source_refs(manifest)
    for sample in dataset.samples:
        atom_refs = set(sample.relevance_grades).union(sample.gold_evidence_atom_refs)
        save(EvaluationObjectKindV1.SAMPLE, sample.sample_ref, sample.canonical_bytes,
             *dependencies(assignments[sample.sample_ref], atom_refs))
    for atom in dataset.evidence_atoms:
        save(EvaluationObjectKindV1.EVIDENCE_ATOM, atom.evidence_atom_ref,
             atom_bytes.pop(atom.evidence_atom_ref),
             (atom.expected.source_version_ref,), (atom.expected.material_ref,))
    if qualification_canonical_bytes is not None:
        qualification = decode_canonical_json_object_v1(qualification_canonical_bytes, field_name="qualification")
        save(EvaluationObjectKindV1.QUALIFICATION, reference_text(qualification.get("qualification_ref")),
             qualification_canonical_bytes, *dependencies(tuple(sources)))
    for raw in counterpart_manifests:
        other = read_evaluation_manifest_v1(raw)
        other_sources = tuple(sorted({ref for refs in source_refs(other).values() for ref in refs}))
        save(EvaluationObjectKindV1.COUNTERPART_MANIFEST, reference_text(other["dataset_ref"]), raw,
             *dependencies(other_sources))
    definition = EvaluationDatasetDefinitionV1.from_canonical_bytes(canonical_json_bytes_v1({
        "schema_version": "kb.evaluation-dataset-definition/2", "dataset_manifest": manifest,
        "objects": [item.to_object() for item in sorted(refs, key=lambda item: (item.kind.value, item.object_ref))],
        "source_preparations": [{name: getattr(item, name) for name in item.__dataclass_fields__}
                                for item in source_preparations],
        "counterpart_dataset_bindings": [{"dataset_ref": ref, "dataset_identity_digest": digest}
                                         for ref, digest in counterpart_dataset_bindings],
    }))
    return PreparedEvaluationDatasetV1(definition, objects)


def _require_counterparts(definition: EvaluationDatasetDefinitionV1, counterparts: tuple[bytes, ...]) -> None:
    """对应清单与本次冻结绑定一致；同步准备和异步读取复用同一身份核验。"""
    for raw, (ref, digest) in zip(counterparts, definition.counterpart_dataset_bindings, strict=True):
        manifest = read_evaluation_manifest_v1(raw)
        if (manifest["dataset_ref"], manifest["dataset_identity_digest"], manifest["space_ref"]) != (
            ref, digest, definition.space_ref,
        ):
            raise KnowledgeContractError("evaluation_definition_counterpart_mismatch")


async def load_stored_evaluation_dataset_v1(
    definition: EvaluationDatasetDefinitionV1, *, expected_context: EvaluationDatasetContextV1,
    read_object: Callable[[EvaluationObjectReferenceV1], Awaitable[bytes]],
) -> FrozenEvaluationDatasetV1:
    """沿冻结清单逐项等待当前授权读取，再交唯一验证器；权限拒绝后不读取剩余对象。"""
    references = {(item.kind.value, item.object_ref): item for item in definition.objects}
    qualifications: list[bytes] = []
    counterparts: list[bytes] = []
    for item in definition.objects:
        if item.kind in {EvaluationObjectKindV1.QUALIFICATION, EvaluationObjectKindV1.COUNTERPART_MANIFEST}:
            raw = item.verify(await read_object(item))
            (qualifications if item.kind is EvaluationObjectKindV1.QUALIFICATION else counterparts).append(raw)
    _require_counterparts(definition, tuple(counterparts))

    async def read(kind: EvaluationDatasetObjectKindV1, ref: str) -> bytes:
        reference = references[(kind, ref)]
        return reference.verify(await read_object(reference))

    return await load_evaluation_dataset_async_v1(
        definition.manifest_canonical_bytes,
        sample_refs=tuple(ref for kind, ref in references if kind == EvaluationObjectKindV1.SAMPLE),
        atom_refs=tuple(ref for kind, ref in references if kind == EvaluationObjectKindV1.EVIDENCE_ATOM),
        read_object=read, qualification_canonical_bytes=qualifications[0] if qualifications else None,
        expected_context=expected_context, counterpart_manifests=tuple(counterparts),
    )
