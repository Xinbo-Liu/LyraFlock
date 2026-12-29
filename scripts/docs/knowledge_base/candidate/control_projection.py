"""校验控制面必要命令与候选锁的人类意图边界一致。"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any, Final

from scripts.docs.knowledge_base.documents.markdown_syntax import MarkdownTable, markdown_tables
from scripts.docs.knowledge_base.schema.primitives import (
    KnowledgeContractError,
    require_mapping,
    require_sequence,
)

_CONTROL_PATH: Final = "specifications/control_plane.md"
_CODE_CELL = re.compile(r"`(?P<value>[^`]+)`")


def _single_code(cell: str, *, label: str) -> str:
    """读取恰由一个反引号包围的机器值。"""

    match = _CODE_CELL.fullmatch(cell)
    if match is None:
        raise KnowledgeContractError(f"{label} 必须是单个反引号机器值")
    return match.group("value")


def _request_fields(tables: Sequence[MarkdownTable]) -> tuple[str, ...]:
    """从状态变更请求的字段表读取机器名及其声明顺序。"""
    matches: list[tuple[str, ...]] = []
    for _, header, rows in tables:
        if not {"中文字段", "机器字段", "类型", "固定约束"}.issubset(header):
            continue
        column = header.index("机器字段")
        fields = tuple(match["value"] for row in rows if (match := _CODE_CELL.fullmatch(row[column])))
        if len(fields) == len(rows) and {"schema_version", "command_type", "payload"}.issubset(fields):
            matches.append(fields)
    if len(matches) != 1:
        raise KnowledgeContractError("控制面必须恰有一张状态变更请求字段表")
    return matches[0]


def _candidate_commands(root: Mapping[str, Any]) -> Mapping[str, tuple[str, ...]]:
    """读取候选锁中的状态变更命令及其最小参数。"""

    fixed_policies = require_mapping(root.get("fixed_policies"), label="fixed_policies")
    access = require_mapping(fixed_policies.get("local_command_access"), label="local_command_access")
    raw_commands = require_mapping(
        access.get("external_state_change_commands"),
        label="local_command_access/external_state_change_commands",
    )
    commands: dict[str, tuple[str, ...]] = {}
    for command, raw_record in raw_commands.items():
        record = require_mapping(raw_record, label=f"external_state_change_commands/{command}")
        if set(record) != {"payload_fields"}:
            raise KnowledgeContractError(f"{command} 只能声明 payload_fields")
        payload = require_sequence(record.get("payload_fields"), label=f"{command}/payload_fields")
        if any(not isinstance(item, str) or not item for item in payload) or len(payload) != len(set(payload)):
            raise KnowledgeContractError(f"{command} 的 payload_fields 必须是无重复机器字段")
        commands[command] = tuple(payload)
    # JSON 对象成员顺序不决定命令语义；读取后统一排序，不要求手工文档保持同一排版。
    return dict(sorted(commands.items()))


def validate_control_plane_projection(
    root: Mapping[str, Any],
    owner_sources: Mapping[str, str],
) -> None:
    """核对管理命令、参数及请求字段与候选合同的结构一致性。

    参数:
        root（Mapping[str, Any]）表示候选锁根对象。
        owner_sources（Mapping[str, str]）表示按包内路径索引的所有者文档正文。
    """

    source = owner_sources.get(_CONTROL_PATH)
    if source is None:
        raise KnowledgeContractError("控制面命令 owner 文档未纳入候选锁一致性检查")
    tables = markdown_tables(source, path=_CONTROL_PATH)
    command_tables = [
        (header, rows) for _, header, rows in tables
        if {"中文命令职责", "机器命令", "服务端结果或动作"}.issubset(header)
        and any("参数键" in cell for cell in header)
    ]
    if len(command_tables) != 1:
        raise KnowledgeContractError("控制面必须恰有一张必要命令表")
    header, rows = command_tables[0]
    command_column = header.index("机器命令")
    payload_column = next(index for index, cell in enumerate(header) if "参数键" in cell)
    commands: dict[str, tuple[str, ...]] = {}
    for row in rows:
        command = _single_code(row[command_column], label="控制面机器命令")
        if command in commands:
            raise KnowledgeContractError(f"控制面命令重复: {command}")
        payload_cell = row[payload_column]
        payload = (
            ()
            if payload_cell == "无"
            else tuple(_single_code(payload_cell, label=f"{command} 参数键").split(","))
        )
        if len(payload) != len(set(payload)):
            raise KnowledgeContractError(f"控制面命令 {command} 含重复参数")
        commands[command] = payload

    candidate_commands = _candidate_commands(root)
    if commands != candidate_commands:
        raise KnowledgeContractError("控制面命令表与候选锁必要命令集合不一致")
    fixed_policies = require_mapping(root.get("fixed_policies"), label="fixed_policies")
    acl = require_mapping(fixed_policies.get("acl"), label="fixed_policies/acl")
    persistence = require_mapping(acl.get("persistence"), label="fixed_policies/acl/persistence")
    assignment = persistence.get("assignment_command_code")
    assignment_fields = tuple(
        require_sequence(persistence.get("assignment_payload_fields"), label="acl/assignment_payload_fields")
    )
    if not isinstance(assignment, str) or candidate_commands.get(assignment) != assignment_fields:
        raise KnowledgeContractError("材料访问策略命令参数必须直接投影 ACL 持久化合同")
    recovery = require_mapping(fixed_policies.get("recovery"), label="fixed_policies/recovery")
    global_backup = require_mapping(recovery.get("global_backup"), label="recovery/global_backup")
    backup_fields = tuple(
        require_sequence(global_backup.get("command_payload_fields"), label="global_backup/command_payload_fields")
    )
    if candidate_commands.get("backup.create.v1") != backup_fields:
        raise KnowledgeContractError("全实例备份命令参数必须直接投影恢复合同")
    access = require_mapping(fixed_policies.get("local_command_access"), label="local_command_access")
    request_contract = require_mapping(
        access.get("state_change_request_contract"),
        label="local_command_access/state_change_request_contract",
    )
    expected_request_fields = tuple(
        require_sequence(
            request_contract.get("required_envelope_fields"),
            label="state_change_request_contract/required_envelope_fields",
        )
    )
    if _request_fields(tables) != expected_request_fields:
        raise KnowledgeContractError("控制面状态变更请求字段表与候选锁不一致")
