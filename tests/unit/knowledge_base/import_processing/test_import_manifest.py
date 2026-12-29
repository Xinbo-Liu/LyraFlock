"""验证当前不可变资料导入清单的规范字节、容量、权利依据、来源关系和 ACL 绑定。"""

from __future__ import annotations

import copy
from collections import UserDict
from collections.abc import Callable, ItemsView, Mapping
from hashlib import sha256

import pytest

from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    decode_canonical_json_object_v1,
)
from knowledge_base.domain.foundation.canonical import CanonicalSelfDigestObjectV1
from knowledge_base.domain.import_processing.imports import (
    ImmutableImportPackageV1,
)
from tests.unit.knowledge_base.import_processing._import_manifest_test_support import (
    _BASIS_REF,
    _PACKAGE_REF,
    _SOURCE_VERSION_REF,
    _acl_policy,
    _digest_without,
    _minimal_manifest,
    _uuid7,
)

_MAX_FILE_BYTES = 104_857_600
_MAX_PACKAGE_BYTES = 8_589_934_592
_SHA_B = "sha256:" + "b" * 64


def test_manifest_use_matches_its_rights_basis_without_a_product_default() -> None:
    """真实解析器保留合成用途，并拒绝声明超出对应依据；空间准入由受理事务另核。"""
    document = _minimal_manifest()
    bases, declarations = document["rights_bases"], document["rights_declarations"]
    assert isinstance(bases, list) and isinstance(bases[0], dict)
    assert isinstance(declarations, list) and isinstance(declarations[0], dict)
    bases[0]["permitted_use"] = ["synthetic_research"]
    declarations[0]["permitted_use"] = "synthetic_research"
    raw = _manifest_bytes(document)
    assert ImmutableImportPackageV1.from_canonical_bytes(raw).manifest_canonical_bytes == raw
    declarations[0]["permitted_use"] = "another_use"
    with pytest.raises(KnowledgeContractError, match="权利声明用途"):
        ImmutableImportPackageV1.from_canonical_bytes(_manifest_bytes(document))


@pytest.mark.parametrize("orphan", ["rights_bases", "rights_declarations"])
def test_pending_analysis_rejects_partial_or_orphan_rights(orphan: str) -> None:
    """待确认必须整组为空，不能留下半份权利记录误导后续构建。"""
    document = _minimal_manifest()
    objects = document["objects"]
    assert isinstance(objects, list) and isinstance(objects[0], dict)
    objects[0]["rights_basis_ref"] = None
    saved = document[orphan]
    document["rights_bases"] = document["rights_declarations"] = []
    assert ImmutableImportPackageV1.from_canonical_bytes(_manifest_bytes(document)).objects[0].rights_basis_ref is None
    document[orphan] = saved
    with pytest.raises(KnowledgeContractError):
        ImmutableImportPackageV1.from_canonical_bytes(_manifest_bytes(document))


@pytest.mark.parametrize("filename", ["../资料.pdf", "C:\\资料.pdf", "\u0085.pdf", "\n.pdf", " ", "a" * 256, 42])
def test_original_filename_is_metadata_and_cannot_supply_paths_or_controls(filename: object) -> None:
    """原名由不可变清单覆盖，路径或控制字符不能混进显示信息。"""
    document = _minimal_manifest()
    objects = document["objects"]
    assert isinstance(objects, list) and isinstance(objects[0], dict)
    objects[0]["original_filename"] = filename
    with pytest.raises(KnowledgeContractError, match="import_original_filename_invalid"):
        ImmutableImportPackageV1.from_canonical_bytes(_manifest_bytes(document))


def test_self_digest_envelope_uses_one_snapshot_when_nested_input_changes() -> None:
    """摘要输入与完整规范对象必须来自同次快照，嵌套原对象变化不能替换已验字节。"""

    class ChangingSelector(UserDict[str, object]):
        """返回本次成员后改变原对象，模拟规范化期间外部持有者的修改。"""

        def items(self) -> ItemsView[str, object]:
            snapshot = dict(self)
            self["allowed"] = True
            return snapshot.items()

    selector = ChangingSelector(allowed=False)
    digest_input = canonical_json_bytes_v1({"selector": {"allowed": False}})
    digest = "sha256:" + sha256(digest_input).hexdigest()
    envelope = CanonicalSelfDigestObjectV1.from_mapping(
        {"selector": selector, "canonical_digest": digest},
        digest_field="canonical_digest", field_name="policy",
    )
    assert envelope.digest_input_canonical_bytes == digest_input
    assert envelope.full_canonical_bytes == canonical_json_bytes_v1({
        "selector": {"allowed": False}, "canonical_digest": digest,
    })














def _manifest_bytes(document: Mapping[str, object]) -> bytes:
    """重新固定顶层自身摘要并返回原样规范字节。"""

    normalized_document = copy.deepcopy(dict(document))
    normalized_document["manifest_digest"] = _digest_without(
        normalized_document,
        "manifest_digest",
    )
    return canonical_json_bytes_v1(normalized_document)


def _reseal_acl(
    document: dict[str, object],
    *,
    index: int = 0,
    update_object_bindings: bool,
) -> None:
    """重新计算一项 ACL 摘要，并按需同步引用该身份的对象三元组。"""

    policies = document["acl_policies"]
    assert isinstance(policies, list)
    policy = policies[index]
    assert isinstance(policy, dict)
    old_digest = policy.get("canonical_digest")
    new_digest = _digest_without(policy, "canonical_digest")
    policy["canonical_digest"] = new_digest
    if not update_object_bindings:
        return
    objects = document["objects"]
    assert isinstance(objects, list)
    for item in objects:
        assert isinstance(item, dict)
        if (
            item.get("acl_policy_ref") == policy.get("acl_policy_ref")
            and item.get("acl_policy_version") == policy.get("policy_version")
            and item.get("acl_policy_digest") == old_digest
        ):
            item["acl_policy_digest"] = new_digest


def _append_second_version(
    document: dict[str, object],
    *,
    basis_ref: str = _BASIS_REF,
) -> str:
    """向同一来源追加一个完整、连续且有独立权利、来源关系和 ACL 声明的第二版本。"""

    second_version_ref = _uuid7(31)
    second_lineage_ref = _uuid7(32)
    objects = document["objects"]
    assert isinstance(objects, list) and objects
    second_object = copy.deepcopy(objects[0])
    assert isinstance(second_object, dict)
    second_object.update(
        {
            "citation_version_label": "2026-09",
            "relative_path": "documents/version-2.pdf",
            "rights_basis_ref": basis_ref,
            "sha256": _SHA_B,
            "source_lineage_ref": second_lineage_ref,
            "source_object_ref": _uuid7(33),
            "source_version_ref": second_version_ref,
        }
    )
    objects.append(second_object)

    declarations = document["rights_declarations"]
    assert isinstance(declarations, list) and declarations
    second_declaration = copy.deepcopy(declarations[0])
    assert isinstance(second_declaration, dict)
    second_declaration.update(
        {
            "basis_ref": basis_ref,
            "declaration_ref": _uuid7(34),
            "source_version_ref": second_version_ref,
        }
    )
    declarations.append(second_declaration)

    lineage = document["lineage_declarations"]
    assert isinstance(lineage, list) and lineage
    second_lineage = copy.deepcopy(lineage[0])
    assert isinstance(second_lineage, dict)
    second_lineage.update(
        {
            "effective_at": "2026-03-01T00:00:00.000000Z",
            "previous_source_version_ref": _SOURCE_VERSION_REF,
            "relation_kind": "replaces",
            "source_lineage_ref": second_lineage_ref,
            "source_version_ref": second_version_ref,
        }
    )
    lineage.append(second_lineage)
    return second_version_ref


def _append_second_basis(document: dict[str, object]) -> str:
    """增加一项按 UUID 排在首项之后的合法权利依据。"""

    second_basis_ref = _uuid7(40)
    bases = document["rights_bases"]
    assert isinstance(bases, list) and bases
    second_basis = copy.deepcopy(bases[0])
    assert isinstance(second_basis, dict)
    second_basis.update(
        {
            "basis_ref": second_basis_ref,
            "evidence_digest": _SHA_B,
            "evidence_location": "artifact:permission-2",
        }
    )
    bases.append(second_basis)
    return second_basis_ref


def test_minimal_manifest_is_deterministic_and_preserves_both_canonical_byte_sets() -> None:
    """合法生成器不依赖二进制 fixture，并保留清单与摘要输入的精确原字节。"""

    first = _minimal_manifest()
    second = _minimal_manifest()
    raw = canonical_json_bytes_v1(first)

    package = ImmutableImportPackageV1.from_canonical_bytes(raw)

    digest_input = copy.deepcopy(first)
    digest_input.pop("manifest_digest")
    expected_input = canonical_json_bytes_v1(digest_input)
    assert first == second
    assert raw == canonical_json_bytes_v1(second)
    assert package.manifest_canonical_bytes == raw
    assert package.manifest_digest_input_canonical_bytes == expected_input
    assert package.manifest_digest == "sha256:" + sha256(expected_input).hexdigest()
    assert package.total_size_bytes == 1
    assert package.objects[0].business_effective_at is None
    with pytest.raises(KnowledgeContractError, match="schema_version 必须为整数 1"):
        ImmutableImportPackageV1.from_canonical_bytes(_manifest_bytes({**first, "schema_version": True}))


def test_decoder_accepts_only_original_canonical_object_bytes() -> None:
    """规范解码器接受 UTF-16 键序映射出的原样 UTF-8 对象。"""

    value = {"emoji": "😀", "plain": 7, "nested": {"allowed": True}}
    raw = canonical_json_bytes_v1(value)

    assert decode_canonical_json_object_v1(raw, field_name="fixture") == value


@pytest.mark.parametrize(
    "raw",
    (
        b' {"a":1}',
        b'{"b":1,"a":2}',
        b'{"a":1,"a":1}',
        b'{"a":{"nested":1,"nested":2}}',
        b'\xef\xbb\xbf{"a":1}',
        b'{"a":1.0}',
        b'{"a":NaN}',
    ),
    ids=(
        "leading-whitespace",
        "key-order",
        "duplicate-key",
        "nested-duplicate-key",
        "bom",
        "float",
        "non-finite",
    ),
)
def test_decoder_rejects_noncanonical_duplicate_bom_and_numeric_widening(raw: bytes) -> None:
    """解码不能通过重排、覆盖或宽松数值把其他原字节变成同一对象。"""

    with pytest.raises(KnowledgeContractError):
        decode_canonical_json_object_v1(raw, field_name="fixture")


def test_manifest_and_acl_self_digests_must_match_their_exact_input_bytes() -> None:
    """顶层或 ACL 的调用方摘要都不能替代对排除自身字段后字节的重算。"""

    manifest = _minimal_manifest()
    manifest["manifest_digest"] = _SHA_B
    with pytest.raises(KnowledgeContractError, match="自身摘要"):
        ImmutableImportPackageV1.from_canonical_bytes(canonical_json_bytes_v1(manifest))

    manifest = _minimal_manifest()
    policies = manifest["acl_policies"]
    objects = manifest["objects"]
    assert isinstance(policies, list) and isinstance(policies[0], dict)
    assert isinstance(objects, list) and isinstance(objects[0], dict)
    policies[0]["canonical_digest"] = _SHA_B
    objects[0]["acl_policy_digest"] = _SHA_B
    with pytest.raises(KnowledgeContractError, match="自身摘要"):
        ImmutableImportPackageV1.from_canonical_bytes(_manifest_bytes(manifest))


@pytest.mark.parametrize("bad_uuid", ("123e4567-e89b-42d3-a456-426614174000", _PACKAGE_REF.upper(), "not-a-uuid"))
def test_every_identity_requires_canonical_lowercase_uuidv7(bad_uuid: str) -> None:
    """UUIDv4、非规范大小写和任意文本均不能进入清单身份。"""

    manifest = _minimal_manifest()
    manifest["package_ref"] = bad_uuid
    with pytest.raises(KnowledgeContractError, match="UUIDv7"):
        ImmutableImportPackageV1.from_canonical_bytes(_manifest_bytes(manifest))


def test_objects_must_be_sorted_by_relative_path_utf8_bytes() -> None:
    """JSON 数组顺序属于清单身份，不能由领域层静默重排。"""

    manifest = _minimal_manifest(paths=("documents/z.pdf", "documents/a.pdf"))
    with pytest.raises(KnowledgeContractError, match="严格递增"):
        ImmutableImportPackageV1.from_canonical_bytes(_manifest_bytes(manifest))


def test_paths_must_remain_unique_after_unicode_casefold() -> None:
    """逐字不同但大小写折叠相同的路径不得形成两个对象。"""

    manifest = _minimal_manifest(paths=("Documents/A.pdf", "documents/a.PDF"))
    with pytest.raises(KnowledgeContractError, match="折叠别名"):
        ImmutableImportPackageV1.from_canonical_bytes(_manifest_bytes(manifest))


@pytest.mark.parametrize(
    "path",
    (
        "/absolute.pdf",
        "../escape.pdf",
        "documents/../escape.pdf",
        "documents//empty.pdf",
        "documents/./dot.pdf",
        "documents\\windows.pdf",
        "documents/e\u0301.pdf",
    ),
)
def test_paths_reject_absolute_escape_empty_dot_backslash_and_non_nfc(path: str) -> None:
    """清单路径不能逃逸固定包根或依赖平台路径解析差异。"""

    manifest = _minimal_manifest(paths=(path,))
    with pytest.raises(KnowledgeContractError):
        ImmutableImportPackageV1.from_canonical_bytes(_manifest_bytes(manifest))


@pytest.mark.parametrize(
    ("path", "media_type"),
    (
        ("documents/source.pdf", "text_pdf"),
        ("documents/source.docx", "docx"),
        ("documents/source.xlsx", "xlsx"),
    ),
)
def test_three_frozen_formats_accept_only_their_matching_extension(path: str, media_type: str) -> None:
    """PDF、DOCX、XLSX 共用同一清单实现但保持声明格式与扩展名一致。"""

    package = ImmutableImportPackageV1.from_canonical_bytes(
        canonical_json_bytes_v1(_minimal_manifest(paths=(path,), media_types=(media_type,)))
    )
    assert package.objects[0].media_type.value == media_type


def test_declared_media_type_cannot_be_bound_to_another_format_extension() -> None:
    """媒体类型不能借其他允许扩展名绕过后续确定性格式识别。"""

    manifest = _minimal_manifest(paths=("documents/source.docx",), media_types=("text_pdf",))
    with pytest.raises(KnowledgeContractError, match="扩展名"):
        ImmutableImportPackageV1.from_canonical_bytes(_manifest_bytes(manifest))


def test_file_size_accepts_exact_100_mib_and_rejects_the_next_byte() -> None:
    """单对象容量边界按字节闭区间执行，不创建相应大小的 fixture。"""

    accepted = _minimal_manifest(sizes=(_MAX_FILE_BYTES,))
    assert (
        ImmutableImportPackageV1.from_canonical_bytes(canonical_json_bytes_v1(accepted)).total_size_bytes
        == _MAX_FILE_BYTES
    )

    rejected = _minimal_manifest(sizes=(_MAX_FILE_BYTES + 1,))
    with pytest.raises(KnowledgeContractError, match="104857600"):
        ImmutableImportPackageV1.from_canonical_bytes(_manifest_bytes(rejected))


def test_package_size_accepts_exact_8_gib_and_rejects_the_next_byte() -> None:
    """包容量只累计清单 size_bytes；测试不分配或写入 8 GiB 数据。"""

    full_files, remainder = divmod(_MAX_PACKAGE_BYTES, _MAX_FILE_BYTES)
    paths = tuple(f"documents/file-{index:03d}.pdf" for index in range(full_files + 1))
    sizes = tuple([_MAX_FILE_BYTES] * full_files + [remainder])
    accepted = _minimal_manifest(paths=paths, sizes=sizes)
    assert (
        ImmutableImportPackageV1.from_canonical_bytes(canonical_json_bytes_v1(accepted)).total_size_bytes
        == _MAX_PACKAGE_BYTES
    )

    rejected_sizes = (*sizes[:-1], sizes[-1] + 1)
    rejected = _minimal_manifest(paths=paths, sizes=rejected_sizes)
    with pytest.raises(KnowledgeContractError, match="8 GiB"):
        ImmutableImportPackageV1.from_canonical_bytes(_manifest_bytes(rejected))


def test_acl_envelope_preserves_exact_full_and_digest_input_bytes() -> None:
    """最终事务取得的是策略两份规范字节，而不是可换绑的摘要文本。"""

    manifest = _minimal_manifest()
    package = ImmutableImportPackageV1.from_canonical_bytes(canonical_json_bytes_v1(manifest))
    policies = manifest["acl_policies"]
    assert isinstance(policies, list) and isinstance(policies[0], dict)
    policy_input = copy.deepcopy(policies[0])
    policy_input.pop("canonical_digest")
    [envelope] = package.acl_validation_envelopes()

    assert bytes.fromhex(str(envelope["full_canonical_bytes_hex"])) == canonical_json_bytes_v1(policies[0])
    assert bytes.fromhex(str(envelope["digest_input_canonical_bytes_hex"])) == canonical_json_bytes_v1(policy_input)


def test_acl_rejects_untyped_legacy_selector_even_when_digest_is_valid() -> None:
    """完整来源是当前格式必填字段，重新封摘要也不能接受旧字符串选择项。"""
    manifest = _minimal_manifest()
    policies = manifest["acl_policies"]
    assert isinstance(policies, list) and isinstance(policies[0], dict)
    allowed = policies[0]["allow"]
    assert isinstance(allowed, dict)
    allowed["user_account_refs"] = ["user-one"]
    _reseal_acl(manifest, update_object_bindings=True)

    with pytest.raises(KnowledgeContractError):
        ImmutableImportPackageV1.from_canonical_bytes(_manifest_bytes(manifest))


@pytest.mark.parametrize("mutation", ("missing", "unreferenced", "digest-mismatch"))
def test_acl_policy_set_and_object_binding_are_bidirectionally_exact(mutation: str) -> None:
    """策略集合不得缺项、多项或与对象三元组摘要不一致。"""

    manifest = _minimal_manifest()
    policies = manifest["acl_policies"]
    objects = manifest["objects"]
    assert isinstance(policies, list) and isinstance(objects, list)
    if mutation == "missing":
        objects[0]["acl_policy_ref"] = _uuid7(41)
    elif mutation == "unreferenced":
        policies.append(_acl_policy(policy_ref=_uuid7(41)))
    else:
        objects[0]["acl_policy_digest"] = _SHA_B

    with pytest.raises(KnowledgeContractError):
        ImmutableImportPackageV1.from_canonical_bytes(_manifest_bytes(manifest))


def test_internal_confidential_object_requires_restricted_acl() -> None:
    """内部机密资料不能绑定对整个空间认证用户开放的策略。"""

    manifest = _minimal_manifest(
        classification_ref="internal_confidential",
        policy_kind="space_authenticated",
    )
    with pytest.raises(KnowledgeContractError, match="restricted"):
        ImmutableImportPackageV1.from_canonical_bytes(canonical_json_bytes_v1(manifest))


def test_internal_confidential_object_accepts_a_self_digested_restricted_acl() -> None:
    """合法 restricted 策略应通过相同入口，避免分类规则退化为全拒绝。"""

    manifest = _minimal_manifest(
        classification_ref="internal_confidential",
        policy_kind="restricted",
    )
    package = ImmutableImportPackageV1.from_canonical_bytes(canonical_json_bytes_v1(manifest))
    assert package.objects[0].classification_ref == "internal_confidential"


@pytest.mark.parametrize(
    "mutate",
    (
        lambda document: document["rights_declarations"][0].update({"source_version_ref": _uuid7(50)}),
        lambda document: document["lineage_declarations"][0].update({"source_version_ref": _uuid7(50)}),
        lambda document: document["rights_declarations"][0].update({"basis_ref": _uuid7(50)}),
        lambda document: document["lineage_declarations"][0].update({"source_lineage_ref": _uuid7(50)}),
    ),
    ids=("rights-version-set", "lineage-version-set", "basis-binding", "lineage-binding"),
)
def test_rights_and_lineage_sets_must_exactly_match_object_versions(
    mutate: Callable[[dict[str, object]], None],
) -> None:
    """权利依据、权利声明、来源关系和对象引用必须双向完全对应。"""

    manifest = _minimal_manifest()
    mutate(manifest)
    with pytest.raises(KnowledgeContractError):
        ImmutableImportPackageV1.from_canonical_bytes(_manifest_bytes(manifest))


def test_rights_expiry_must_be_inside_the_bound_basis_window() -> None:
    """来源权利到期时间必须晚于依据生效且不得越过依据到期。"""

    manifest = _minimal_manifest()
    declarations = manifest["rights_declarations"]
    assert isinstance(declarations, list) and isinstance(declarations[0], dict)
    declarations[0]["rights_expires_at"] = "2027-01-01T00:00:00.000001Z"
    with pytest.raises(KnowledgeContractError, match="有效窗口"):
        ImmutableImportPackageV1.from_canonical_bytes(_manifest_bytes(manifest))


def test_two_version_source_accepts_one_continuous_append_chain() -> None:
    """同一来源的第二版本可指向本包较早版本并形成唯一头部。"""

    manifest = _minimal_manifest()
    _append_second_version(manifest)
    package = ImmutableImportPackageV1.from_canonical_bytes(_manifest_bytes(manifest))
    assert {item.source_version_ref for item in package.objects} == {
        _SOURCE_VERSION_REF,
        _uuid7(31),
    }


def test_lineage_rejects_a_self_cycle_even_when_all_reference_sets_match() -> None:
    """集合相等不足以证明来源链连续；当前版本不得把自己声明为前序。"""

    manifest = _minimal_manifest()
    second_version_ref = _append_second_version(manifest)
    lineage = manifest["lineage_declarations"]
    assert isinstance(lineage, list) and isinstance(lineage[1], dict)
    lineage[1]["previous_source_version_ref"] = second_version_ref
    with pytest.raises(KnowledgeContractError, match="来源|前序|环"):
        ImmutableImportPackageV1.from_canonical_bytes(_manifest_bytes(manifest))


def test_rights_bases_require_uuid_byte_order_not_merely_set_equality() -> None:
    """同一集合的不同数组顺序不能获得另一份有效清单身份。"""

    manifest = _minimal_manifest()
    second_basis_ref = _append_second_basis(manifest)
    _append_second_version(manifest, basis_ref=second_basis_ref)
    bases = manifest["rights_bases"]
    assert isinstance(bases, list)
    bases.reverse()
    with pytest.raises(KnowledgeContractError, match="rights_bases.*严格递增"):
        ImmutableImportPackageV1.from_canonical_bytes(_manifest_bytes(manifest))


@pytest.mark.parametrize(
    "timestamp",
    (
        "2026-08-30T08:00:00.123456789Z",
        "20260830T080000Z",
        "2026-08-30T16:00:00.000000+08:00",
        "2026-08-30T08:00:00.000000",
    ),
    ids=("nanosecond", "basic-form", "offset", "missing-z"),
)
def test_manifest_timestamps_require_rfc3339_z_with_microsecond_precision(timestamp: str) -> None:
    """本地时间、basic form 和会被静默截断的纳秒时间均不得进入 timestamptz(6)。"""

    manifest = _minimal_manifest()
    manifest["produced_at"] = timestamp
    with pytest.raises(KnowledgeContractError):
        ImmutableImportPackageV1.from_canonical_bytes(_manifest_bytes(manifest))


@pytest.mark.parametrize("timezone", ("Not/AZone", "../UTC", ""))
def test_business_timezone_must_exist_in_the_bound_iana_database(timezone: str) -> None:
    """业务时区不能是任意显示文本或路径。"""

    manifest = _minimal_manifest()
    objects = manifest["objects"]
    assert isinstance(objects, list) and isinstance(objects[0], dict)
    objects[0]["business_timezone"] = timezone
    with pytest.raises(KnowledgeContractError):
        ImmutableImportPackageV1.from_canonical_bytes(_manifest_bytes(manifest))


@pytest.mark.parametrize("timezone", ("UTC", "Asia/Shanghai"))
def test_business_effective_at_preserves_null_or_valid_utc_with_known_timezone(timezone: str) -> None:
    """空业务时点保留为空；非空时点与已知 IANA 时区均保持原样。"""

    manifest = _minimal_manifest()
    objects = manifest["objects"]
    assert isinstance(objects, list) and isinstance(objects[0], dict)
    objects[0]["business_effective_at"] = "2026-08-01T00:00:00.000000Z"
    objects[0]["business_timezone"] = timezone
    package = ImmutableImportPackageV1.from_canonical_bytes(_manifest_bytes(manifest))

    assert package.objects[0].business_effective_at == "2026-08-01T00:00:00.000000Z"
    assert package.objects[0].business_timezone == timezone
