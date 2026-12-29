"""解析合同 owner 注册表并建立所有者锚点索引。

本模块验证表格语法、身份唯一性和机器绑定语法；不保存合同编号、受保护术语
或候选指针的批准清单。
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence

from scripts.docs.knowledge_base.documents.markdown_syntax import (
    is_table_delimiter,
    normalize_local_target,
    split_markdown_row,
    split_registry_values,
)
from scripts.docs.knowledge_base.documents.paths import SPECIFICATIONS_INDEX_PATH
from scripts.docs.knowledge_base.schema.primitives import (
    ContractOwnerRecord,
    KnowledgeContractError,
    require_contract_id,
)

_PROTECTED_TERM = re.compile(r"[A-Za-z][A-Za-z0-9_]*")
_MARKDOWN_LINK = re.compile(r"\[[^\]]+\]\(([^)]+)\)")
_CHECKER_BINDING = re.compile(r"scripts\.docs\.knowledge_base\.check_contracts:[a-z][a-z0-9_]*")
_CANDIDATE_BINDING = re.compile(r"\.\./candidate-lock\.json#(?:/.*)?")
_HEADER_TOKENS = ("contract_id", "protected_terms", "owner_anchor", "consumers", "machine_binding")
_NO_PROTECTED_TERMS = "—"


def _find_registry_header(lines: Sequence[str]) -> tuple[int, tuple[str, ...]]:
    """定位唯一含五个机器字段名的合同注册表表头。"""

    matches: list[tuple[int, tuple[str, ...]]] = []
    for index, line in enumerate(lines[:-1]):
        cells = split_markdown_row(line)
        if cells is None or len(cells) != len(_HEADER_TOKENS):
            continue
        if not all(token in cell for token, cell in zip(_HEADER_TOKENS, cells, strict=True)):
            continue
        delimiter = split_markdown_row(lines[index + 1])
        if delimiter is None or not is_table_delimiter(delimiter, width=len(cells)):
            raise KnowledgeContractError("合同 owner 注册表表头后缺少等宽分隔行")
        matches.append((index, cells))
    if len(matches) != 1:
        raise KnowledgeContractError("specifications/README.md 必须且只能包含一张合同 owner 注册表")
    return matches[0]


def _parse_owner_links(value: str, *, contract_id: str) -> tuple[str, ...]:
    """解析一个或多个带片段的本地 Markdown owner 链接。"""

    raw_links = split_registry_values(value)
    targets: list[str] = []
    for raw_link in raw_links:
        match = _MARKDOWN_LINK.fullmatch(raw_link)
        if match is None:
            raise KnowledgeContractError(f"合同 {contract_id} 的 owner_anchor 必须是本地 Markdown 链接")
        target = match.group(1)
        if "#" not in target or target.startswith(("http://", "https://", "/")):
            raise KnowledgeContractError(f"合同 {contract_id} 的 owner_anchor 必须含本地片段")
        targets.append(target)
    if len(targets) != len(set(targets)):
        raise KnowledgeContractError(f"合同 {contract_id} 包含重复 owner_anchor")
    return tuple(targets)


def _parse_machine_bindings(value: str, *, contract_id: str) -> tuple[str, ...]:
    """接受唯一检查器逻辑绑定或稳定候选指针，不要求 Python 导出同名函数。"""

    bindings = split_registry_values(value)
    if len(bindings) != len(set(bindings)):
        raise KnowledgeContractError(f"合同 {contract_id} 包含重复 machine_binding")
    for binding in bindings:
        if _CHECKER_BINDING.fullmatch(binding) is None and _CANDIDATE_BINDING.fullmatch(binding) is None:
            raise KnowledgeContractError(f"合同 {contract_id} 的 machine_binding 不是稳定检查器 ID 或候选指针")
        if re.search(r"#/[^\s]*/[0-9]+(?:/|$)", binding):
            raise KnowledgeContractError(f"合同 {contract_id} 的候选 machine_binding 禁止数字身份指针")
    return bindings


def parse_contract_owner_registry(source: str) -> tuple[ContractOwnerRecord, ...]:
    """解析唯一 owner 表并验证合同、术语全局唯一与机器绑定行内语法。

    参数:
        source（str）表示 specifications/README.md 的稳定完整正文。

    返回:
        tuple[ContractOwnerRecord, ...]: 保持表格顺序且已完整覆盖合同、术语和绑定身份的记录。
    """

    lines = source.splitlines()
    header_index, header = _find_registry_header(lines)
    records: list[ContractOwnerRecord] = []
    for line_index in range(header_index + 2, len(lines)):
        cells = split_markdown_row(lines[line_index])
        if cells is None:
            break
        if len(cells) != len(header):
            raise KnowledgeContractError(f"合同注册表第 {line_index + 1} 行列数不完整覆盖")
        contract_id, terms_cell, anchors_cell, consumers_cell, bindings_cell = cells
        require_contract_id(contract_id, label=f"合同注册表第 {line_index + 1} 行 contract_id")
        raw_terms = split_registry_values(terms_cell)
        if raw_terms == (_NO_PROTECTED_TERMS,):
            terms: tuple[str, ...] = ()
        else:
            terms = raw_terms
            if (
                not terms
                or _NO_PROTECTED_TERMS in terms
                or len(terms) != len(set(terms))
                or any(_PROTECTED_TERM.fullmatch(term) is None for term in terms)
            ):
                raise KnowledgeContractError(f"合同 {contract_id} 的受保护术语非法或重复")
        consumers = split_registry_values(consumers_cell)
        records.append(
            ContractOwnerRecord(
                contract_id=contract_id,
                protected_terms=terms,
                owner_anchors=_parse_owner_links(anchors_cell, contract_id=contract_id),
                consumers=consumers,
                machine_bindings=_parse_machine_bindings(bindings_cell, contract_id=contract_id),
                line=line_index + 1,
            )
        )
    if not records:
        raise KnowledgeContractError("合同 owner 注册表不得为空")
    contract_ids = [record.contract_id for record in records]
    if len(contract_ids) != len(set(contract_ids)):
        raise KnowledgeContractError("合同 owner 注册表包含重复 contract_id")
    term_owner: dict[str, str] = {}
    for record in records:
        for term in record.protected_terms:
            folded = term.casefold()
            previous = term_owner.setdefault(folded, record.contract_id)
            if previous != record.contract_id:
                raise KnowledgeContractError(f"受保护术语 {term} 同时由 {previous} 与 {record.contract_id} 登记")
    return tuple(records)


def validate_machine_binding_ownership(
    records: Sequence[ContractOwnerRecord],
) -> None:
    """验证 machine_binding 只能由一个合同 owner 登记。

    参数:
        records（Sequence[ContractOwnerRecord]）表示固定合同解析出的全部 owner 登记。
    """

    binding_owner: dict[str, str] = {}
    for record in records:
        for binding in record.machine_bindings:
            previous = binding_owner.setdefault(binding, record.contract_id)
            if previous != record.contract_id:
                raise KnowledgeContractError(
                    f"machine_binding {binding} 同时由 {previous} 与 {record.contract_id} 登记"
                )


def build_owner_anchor_targets(
    records: Sequence[ContractOwnerRecord],
    *,
    document_anchors: Mapping[str, frozenset[str]] | None = None,
) -> Mapping[str, frozenset[str]]:
    """建立 contract_id 到注册锚点的精确映射，并验证每个锚点真实存在。

    参数:
        records（Sequence[ContractOwnerRecord]）表示已经通过唯一性检查的 owner 合同记录。
        document_anchors（Mapping[str, frozenset[str]] | None）表示可选的文档路径到真实锚点固定集合，
            只用于验证注册值，不扩大合同可拥有的锚点范围。

    返回:
        Mapping[str, frozenset[str]]: 每个合同可合法拥有的固定合同相对锚点集合。
    """

    result: dict[str, frozenset[str]] = {}
    for record in records:
        registered = set()
        for link in record.owner_anchors:
            normalized = normalize_local_target(SPECIFICATIONS_INDEX_PATH.as_posix(), link)
            if normalized is None:
                raise KnowledgeContractError("owner_anchor 必须位于固定合同根内")
            path, fragment = normalized
            if not fragment:
                raise KnowledgeContractError("owner_anchor 片段不得为空")
            target = f"{path}#{fragment}"
            if document_anchors is not None and fragment not in document_anchors.get(path, frozenset()):
                raise KnowledgeContractError(f"合同 {record.contract_id} 的 owner_anchor 不存在: {target}")
            if target in registered:
                raise KnowledgeContractError(f"合同 {record.contract_id} 包含重复 owner_anchor")
            registered.add(target)
        result[record.contract_id] = frozenset(registered)
    return result
