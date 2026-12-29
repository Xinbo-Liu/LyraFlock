"""校验知识库 Markdown 的链接、表格、标题间距和所有权。

本模块从固定合同快照和 owner 注册表推导关系，不保存正文摘要、章节字节数、术语
批准清单或候选字段表。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from scripts.docs.knowledge_base.candidate.review_relations import validate_candidate_owner_relations
from scripts.docs.knowledge_base.candidate.validator import validate_candidate_lock
from scripts.docs.knowledge_base.documents.filesystem_snapshot import (
    KnowledgeContractSnapshot,
    KnowledgeRootSnapshot,
)
from scripts.docs.knowledge_base.documents.markdown_syntax import (
    _CODE_FIELD,
    MarkdownTable,
    _document_anchors,
    _validate_links,
    current_markdown_blocks,
    explicit_anchor_lines,
    heading_sections,
    markdown_parse_scope,
    markdown_tables,
)
from scripts.docs.knowledge_base.documents.owner_registry import (
    build_owner_anchor_targets,
    parse_contract_owner_registry,
    validate_machine_binding_ownership,
)
from scripts.docs.knowledge_base.documents.paths import (
    CANDIDATE_LOCK_PATH,
    GOVERNED_CONTRACT_CONTENT_FILES,
    SPECIFICATIONS_INDEX_PATH,
)
from scripts.docs.knowledge_base.schema.primitives import (
    ContractOwnerRecord,
    KnowledgeContractError,
    iter_nodes,
    require_mapping,
    resolve_json_pointer,
)


def _decode_snapshot_text(snapshot: KnowledgeContractSnapshot, path: Path) -> str:
    """严格解码快照内文本；BOM 已由固定合同安全层统一拒绝。"""

    try:
        return snapshot.payloads[path].decode("utf-8")
    except (KeyError, UnicodeDecodeError) as exc:
        raise KnowledgeContractError(f"知识库快照缺失严格 UTF-8 文件: {path.as_posix()}") from exc


def _validate_document_status_table(
    spec_source: str, tables: Sequence[MarkdownTable]
) -> None:
    """从 owner 文档自身读取版本无关的四状态表。"""
    sections = _owner_section_ranges(spec_source, frozenset({"文档状态固定集合"}))
    following = [table for table in tables if any(start < table[0] < end for start, end in sections)]
    if len(following) != 1 or len(following[0][2]) != 4:
        raise KnowledgeContractError("文档状态定义必须由唯一四行状态表表达")
    states = [row[0] for row in following[0][2]]
    if len(states) != len(set(states)) or any(_CODE_FIELD.fullmatch(state.strip()) is None for state in states):
        raise KnowledgeContractError("文档四状态必须是互异机器字面量")


def _validate_heading_spacing(source: str, *, path: str) -> None:
    """要求标题与前后正文块用空行分隔，避免表格或代码块黏连标题。"""

    lines = source.splitlines()
    for token in current_markdown_blocks(source):
        if token.type != "heading_open" or token.map is None:
            continue
        index, end = token.map
        if index > 0 and lines[index - 1].strip():
            raise KnowledgeContractError(f"{path}:{index + 1} 标题前必须有空行")
        if end < len(lines) and lines[end].strip():
            raise KnowledgeContractError(f"{path}:{index + 1} 标题后必须有空行")


def _owner_section_ranges(source: str, fragments: frozenset[str]) -> tuple[tuple[int, int], ...]:
    """把 owner 片段解析为所属标题章节的闭开行区间。"""

    lines = source.splitlines()
    headings = heading_sections(source)
    explicit: dict[str, list[int]] = {}
    for line_number, fragment in explicit_anchor_lines(source):
        explicit.setdefault(fragment, []).append(line_number)

    ranges: list[tuple[int, int]] = []
    for fragment in fragments:
        matching_headings = [heading for heading in headings if heading[2] == fragment]
        if matching_headings:
            chosen = matching_headings[0]
        else:
            anchor_lines = explicit.get(fragment, [])
            if len(anchor_lines) != 1:
                raise KnowledgeContractError(f"owner_anchor 无法定位唯一章节: {fragment}")
            anchor_line = anchor_lines[0]
            previous = next((heading for heading in reversed(headings) if heading[0] < anchor_line), None)
            following = next((heading for heading in headings if heading[0] > anchor_line), None)
            if previous is not None and anchor_line - previous[0] <= 3:
                chosen = previous
            elif following is not None and following[0] - anchor_line <= 3:
                chosen = following
            elif previous is not None:
                chosen = previous
            elif following is not None:
                chosen = following
            else:
                ranges.append((anchor_line, len(lines) + 1))
                continue
        start, level, _ = chosen
        end = next(
            (line_number for line_number, next_level, _ in headings if line_number > start and next_level <= level),
            len(lines) + 1,
        )
        ranges.append((start, end))
    return tuple(ranges)


def _term_reference_index(source: str, terms: frozenset[str]) -> dict[str, tuple[int, ...]]:
    """一次解析所有者正文中的机器对象引用，忽略历史引文和代码示例。"""
    references: dict[str, list[int]] = {term: [] for term in terms}
    for token in current_markdown_blocks(source):
        if token.type != "inline" or token.map is None:
            continue
        for child in token.children or ():
            term = child.content.removesuffix("[]")
            if child.type == "code_inline" and term in references:
                references[term].append(token.map[0] + 1)
    return {term: tuple(lines) for term, lines in references.items()}


def _validate_protected_term_ownership(
    sources: Mapping[str, str],
    records: Sequence[ContractOwnerRecord],
    owner_targets: Mapping[str, frozenset[str]],
) -> None:
    """登记表拥有唯一职责绑定；核对对象确实在其所属章节得到说明。

    不用中文句式或引用次数判断重复定义。字段和事务约束由实际定义校验，说明之间的语义
    一致性由交叉复核处理；使用方可以准确引用同一个对象。
    """
    protected_terms = frozenset(term for record in records for term in record.protected_terms)
    paths = {target.split("#", 1)[0] for targets in owner_targets.values() for target in targets}
    references = {path: _term_reference_index(sources[path], protected_terms) for path in paths}
    for record in records:
        fragments_by_path: dict[str, set[str]] = {}
        for target in owner_targets.get(record.contract_id, frozenset()):
            path, fragment = target.split("#", 1)
            fragments_by_path.setdefault(path, set()).add(fragment)
        ranges = {
            path: _owner_section_ranges(sources[path], frozenset(fragments))
            for path, fragments in fragments_by_path.items()
        }
        for term in record.protected_terms:
            if not any(
                start <= line < end
                for path, sections in ranges.items()
                for start, end in sections
                for line in references[path][term]
            ):
                raise KnowledgeContractError(f"受保护术语 {term} 缺少 {record.contract_id} 的 owner_anchor 章节说明")


def _validate_registry_machine_bindings(
    records: Sequence[ContractOwnerRecord],
    candidate: Mapping[str, Any],
) -> None:
    """解析候选指针，并要求受保护候选对象由其 owner 指针覆盖。"""

    prefix = "../candidate-lock.json#"
    candidate_bindings_by_owner: dict[str, tuple[str, ...]] = {}
    for record in records:
        candidate_bindings: list[str] = []
        for binding in record.machine_bindings:
            if not binding.startswith(prefix):
                continue
            pointer = "#" + binding[len(prefix) :]
            resolve_json_pointer(candidate, pointer, label=f"{record.contract_id} machine_binding")
            candidate_bindings.append(pointer)
        candidate_bindings_by_owner[record.contract_id] = tuple(candidate_bindings)

    fixed_policies = require_mapping(candidate.get("fixed_policies"), label="fixed_policies")
    policy_registry = require_mapping(
        fixed_policies.get("policy_registry"),
        label="fixed_policies/policy_registry",
    )
    for record in records:
        for pointer in candidate_bindings_by_owner[record.contract_id]:
            segments = pointer.split("/")
            if len(segments) != 3 or segments[:2] != ["#", "fixed_policies"]:
                continue
            policy_id = segments[2].replace("~1", "/").replace("~0", "~")
            navigation = require_mapping(
                policy_registry.get(policy_id),
                label=f"fixed_policies/policy_registry/{policy_id}",
            )
            if navigation.get("owner_contract_id") != record.contract_id:
                raise KnowledgeContractError(f"顶层政策 {policy_id} 的 machine_binding 与 policy_registry owner 不一致")

    records_by_contract_id = {record.contract_id: record for record in records}
    for pointer, node in iter_nodes(candidate):
        if not isinstance(node, Mapping):
            continue
        owner_contract_id = node.get("owner_contract_id")
        schema_id = node.get("schema_id")
        if not isinstance(owner_contract_id, str) or not isinstance(schema_id, str):
            continue
        owner = records_by_contract_id.get(owner_contract_id)
        if owner is None or schema_id not in owner.protected_terms:
            continue
        bindings = candidate_bindings_by_owner.get(owner_contract_id, ())
        if not any(pointer == binding or pointer.startswith(f"{binding}/") for binding in bindings):
            raise KnowledgeContractError(
                f"受保护候选对象 {schema_id} 缺少 {owner_contract_id} 的祖先 machine_binding: {pointer}"
            )


def _validate_contract_content(snapshot: KnowledgeContractSnapshot) -> tuple[ContractOwnerRecord, ...]:
    """只消费已认证内存快照，深验固定合同的文档、owner 与候选关系。"""

    markdown_paths = tuple(path for path in snapshot.content_files if path.suffix.casefold() == ".md")
    expected_markdown = {path for path in GOVERNED_CONTRACT_CONTENT_FILES if path.suffix == ".md"}
    if set(markdown_paths) != expected_markdown:
        raise KnowledgeContractError("知识库 Markdown 正文必须与唯一内容清单一致")
    sources = {path.as_posix(): _decode_snapshot_text(snapshot, path) for path in markdown_paths}
    with markdown_parse_scope(sources.values()):
        return _validate_contract_sources(snapshot, sources)


def _validate_contract_sources(
    snapshot: KnowledgeContractSnapshot, sources: Mapping[str, str],
) -> tuple[ContractOwnerRecord, ...]:
    """在同一正文解析范围内核对所有合同关系；不缓存文件身份或校验结论。"""
    specification_path = SPECIFICATIONS_INDEX_PATH.as_posix()
    if specification_path not in sources:
        raise KnowledgeContractError("固定知识库合同缺少 specifications/README.md")
    records = parse_contract_owner_registry(sources[specification_path])
    owners = {record.contract_id: record for record in records}
    candidate_payload = snapshot.payloads.get(CANDIDATE_LOCK_PATH)
    if candidate_payload is None:
        raise KnowledgeContractError("固定知识库合同缺少 candidate-lock.json")

    anchors = {path: _document_anchors(source, path=path) for path, source in sources.items()}
    owner_targets = build_owner_anchor_targets(records, document_anchors=anchors)
    tables = {path: markdown_tables(source, path=path) for path, source in sources.items()}
    candidate = validate_candidate_lock(
        candidate_payload,
        expected_document_version=snapshot.document_version,
        owners=owners,
        owner_anchor_targets=owner_targets,
    )
    validate_machine_binding_ownership(records)
    validate_candidate_owner_relations(candidate, sources)
    _validate_links(sources, candidate, anchors)
    _validate_registry_machine_bindings(records, candidate)
    _validate_document_status_table(sources[specification_path], tables[specification_path])
    _validate_protected_term_ownership(sources, records, owner_targets)
    for path, source in sources.items():
        _validate_heading_spacing(source, path=path)
    return records


def validate_contract_snapshot(root_snapshot: KnowledgeRootSnapshot) -> tuple[ContractOwnerRecord, ...]:
    """校验同一次根快照中的固定合同、owner 与候选关系完整性。

    参数:
        root_snapshot（KnowledgeRootSnapshot）表示不可拆分的发布身份与固定合同快照。

    返回:
        tuple[ContractOwnerRecord, ...]: 已确认 owner 唯一、锚点可达且机器绑定完整覆盖的合同记录。
    """

    root_snapshot.require_unchanged()
    records = _validate_contract_content(root_snapshot.selected_snapshot)
    root_snapshot.require_unchanged()
    return records
