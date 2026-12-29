"""验证发布身份、运行常量与固定合同形成唯一闭合快照。"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from agent_contracts.release_identity import KNOWLEDGE_BASE_CONTRACT_VERSION
from scripts.docs.knowledge_base.documents import filesystem_snapshot, markdown

_REPOSITORY_ROOT = Path(__file__).resolve().parents[4]


def test_current_contract_matches_release_and_runtime_identities(
    candidate_document: dict[str, Any],
    current_contract_root_snapshot: filesystem_snapshot.KnowledgeRootSnapshot,
) -> None:
    """固定合同必须与发布快照及运行身份投影逐字一致。"""

    assert candidate_document["document_version"] == KNOWLEDGE_BASE_CONTRACT_VERSION

    assert (
        current_contract_root_snapshot.selected_snapshot.contract_root
        == _REPOSITORY_ROOT / "docs/knowledge_base/contract"
    )
    assert current_contract_root_snapshot.release_selected_version == KNOWLEDGE_BASE_CONTRACT_VERSION
    assert current_contract_root_snapshot.selected_snapshot.document_version == KNOWLEDGE_BASE_CONTRACT_VERSION


def test_contract_accepts_diagnostic_prose_and_inert_reference_examples(
    current_contract_root_snapshot: filesystem_snapshot.KnowledgeRootSnapshot,
) -> None:
    """在完整合同语义校验中保留诊断原文和反例，实际链接与 owner 约束仍由各自入口核验。"""
    examples = (
        "访问地址由实施者自行选择并写入安装配置。",
        "评测轴 `query_plan` 可在失败说明中再次引用 `query_plan`。",
        "> The client stopped before the response was received. The server may already have accepted "
        "the original request, "
        "so retain its identifier and inspect the recorded state before submitting another request. A missing response "
        "does not prove that execution never started.",
        "```text\ncandidate-lock.json#/components/0\n```",
        '<a id="/derived_bindings/local-note"></a>\n\n[本页说明](#/derived_bindings/local-note)',
        "```text\n#/derived_bindings/missing-example\n```\n\n"
        "<!-- #/derived_bindings/missing-example -->\n\n"
        "> 历史反例 `#/derived_bindings/missing-example`。\n\n"
        "[外部站点路由示例](https://docs.example.test/#/derived_bindings/missing-example)\n\n"
        "[包外引用](../../reference/candidate-lock.json#/derived_bindings/missing-example)",
    )
    snapshot = current_contract_root_snapshot.selected_snapshot
    payloads = dict(snapshot.payloads)
    path = Path("README.md")
    payloads[path] += ("\n\n" + "\n\n".join(examples) + "\n").encode("utf-8")
    # 故障注入仅改变已认证输入的内存说明，不修改仓库文件或放宽真实快照身份检查。
    records = markdown._validate_contract_content(replace(snapshot, payloads=payloads))

    assert records


@pytest.mark.parametrize(
    ("relative_path", "field", "registry"),
    (
        ("architecture_and_selection.md", "component_id", "components"),
        ("specifications/delivery_and_operations.md", "binding_id", "derived_bindings"),
    ),
)
def test_machine_tables_follow_markdown_structure(
    relative_path: str, field: str, registry: str, candidate_document: dict[str, Any],
    current_contract_root_snapshot: filesystem_snapshot.KnowledgeRootSnapshot,
) -> None:
    """完整合同允许表格说明中的转义竖线，并排除代码块、历史引文及注释里的示例表。"""
    snapshot = current_contract_root_snapshot.selected_snapshot
    payloads = dict(snapshot.payloads)
    path = Path(relative_path)
    source = payloads[path].decode("utf-8")
    identity = next(iter(candidate_document[registry]))
    row = next(line for line in source.splitlines() if line.startswith("|") and f"`{identity}`" in line)
    source = source.replace(row, row.replace("|", r"| 示例 \| 说明 ", 1), 1)
    example = f"| 中文说明 | 机器标识（`{field}`） |\n|---|---|\n| 示例 | `example-only` |\n"
    source += f"\n```markdown\n{example}```\n\n<!--\n{example}-->\n\n"
    source += "\n".join("> " + line for line in example.splitlines()) + "\n"
    # 只变更已认证快照的内存正文；真实文件身份及未改动合同仍由同一校验链核对。
    payloads[path] = source.encode("utf-8")
    assert markdown._validate_contract_content(replace(snapshot, payloads=payloads))
