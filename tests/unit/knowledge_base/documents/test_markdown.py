"""验证 Markdown 表格、标题间距、链接和合同所有权。"""

from __future__ import annotations

from typing import Any

import pytest

from scripts.docs.knowledge_base.documents import markdown, markdown_syntax
from scripts.docs.knowledge_base.schema.primitives import ContractOwnerRecord, KnowledgeContractError
from tests.unit.knowledge_base._version_test_support import GENERIC_DOCUMENT_VERSION


def _owner_record() -> ContractOwnerRecord:
    """构造一个只保护单个真实机器对象的最小 owner 记录。"""

    return ContractOwnerRecord(
        contract_id="KB-ONE-001",
        protected_terms=("ExampleTerm",),
        owner_anchors=("owner.md#owner",),
        consumers=("使用方",),
        machine_bindings=("scripts.docs.knowledge_base.check_contracts:example_owner",),
        line=1,
    )


def _candidate_bound_owner_record(*, binding: str) -> ContractOwnerRecord:
    """构造受保护术语与候选对象绑定的最小 owner 记录。"""

    return ContractOwnerRecord(
        contract_id="KB-CAND-001",
        protected_terms=("LockedBuildToolProviderV1",),
        owner_anchors=("architecture_and_selection.md#unique-champion-and-artifact-lock",),
        consumers=("使用方",),
        machine_bindings=(binding,),
        line=1,
    )


def test_contract_links_can_reference_repository_implementation_without_copying_it() -> None:
    """合同可链接其他职责面；越过仓库根的相对路径仍被拒绝。"""
    assert (
        markdown_syntax.normalize_local_target(
            "specifications/delivery.md",
            "../../../../deploy/knowledge_base/install_linux.py",
        )
        is None
    )
    with pytest.raises(KnowledgeContractError, match="越过仓库根"):
        markdown_syntax.normalize_local_target("specifications/delivery.md", "../../../../../outside")


def test_machine_field_table_requires_chinese_field_column() -> None:
    """普通中文表与机器字段表都完整覆盖列数，后者还必须显式提供中文列。"""

    valid = "| 机器字段 | 中文字段 | 类型 |\n" "| --- | --- | --- |\n" "| `field_name` | 字段名称 | `string` |\n"
    assert markdown_syntax.markdown_tables(valid, path="fixture.md")
    invalid = "| 机器字段 | 类型说明 |\n" "| --- | --- |\n" "| `field_name` | `string` |\n"
    with pytest.raises(KnowledgeContractError, match="中文字段列"):
        markdown_syntax.markdown_tables(invalid, path="fixture.md")
    hidden_label = "| [Key][中文名] | 说明 |\n| --- | --- |\n| value | 记录 |\n\n[中文名]: guide.md\n"
    with pytest.raises(KnowledgeContractError, match="表头每列必须包含中文职责名"):
        markdown_syntax.markdown_tables(hidden_label, path="fixture.md")


def test_code_first_semantic_matrix_is_not_misclassified_as_field_schema() -> None:
    """状态码或追踪 ID 索引已有中文场景/结果列时，不把它误判成对象字段表。"""

    source = (
        "| 状态码 | 适用场景 | 处理结果 |\n"
        "| --- | --- | --- |\n"
        "| `accepted` | 请求已受理 | 进入工作队列 |\n"
        "| `failed_retryable` | 暂时资源不足 | 使用新操作重试 |\n"
    )
    assert markdown_syntax.markdown_tables(source, path="fixture.md")
    hidden_meaning = "| 状态码 | 处理结果 |\n| --- | --- |\n| `ok` | [ok][中文示例] |\n\n[中文示例]: guide.md\n"
    with pytest.raises(KnowledgeContractError, match="中文字段列"):
        markdown_syntax.markdown_tables(hidden_meaning, path="fixture.md")


def test_object_field_table_cannot_substitute_chinese_description_for_name() -> None:
    """对象字段表即使有中文约束说明，也仍需逐字段中文名称列。"""

    source = "| 机器字段 | 类型 | 约束说明 |\n" "| --- | --- | --- |\n" "| `field_name` | `string` | 必填且非空 |\n"
    with pytest.raises(KnowledgeContractError, match="中文字段列"):
        markdown_syntax.markdown_tables(source, path="fixture.md")


@pytest.mark.parametrize(
    "source",
    (
        "# 标题\n正文\n",
        "正文\n# 标题\n\n后文\n",
        "正文\n\n# 标题\n后文\n",
    ),
)
def test_heading_spacing_rejects_attached_blocks(source: str) -> None:
    """标题前后缺空行时拒绝，覆盖段落、表格和代码块黏连的共同根因。"""

    with pytest.raises(KnowledgeContractError, match="标题"):
        markdown._validate_heading_spacing(source, path="fixture.md")


def test_relative_links_and_candidate_pointers_must_be_reachable() -> None:
    """可见相对链接命中真实文件/锚点，候选片段按 RFC 6901 解析。"""

    sources = {
        "README.md": "[专题](specifications/README.md#owner) [候选](candidate-lock.json#/components/example)\n",
        "specifications/README.md": '<a id="owner"></a>\n',
    }
    candidate: dict[str, Any] = {"components": {"example": {}}}
    anchors = {path: markdown_syntax._document_anchors(source, path=path) for path, source in sources.items()}
    markdown_syntax._validate_links(sources, candidate, anchors)
    sources["README.md"] = "[缺失](specifications/README.md#missing)\n"
    with pytest.raises(KnowledgeContractError, match="锚点不存在"):
        markdown_syntax._validate_links(sources, candidate, anchors)
    sources["README.md"] = "[无效序号](candidate-lock.json#/components/0)\n"
    with pytest.raises(KnowledgeContractError, match="指向不存在的键"):
        markdown_syntax._validate_links(sources, candidate, anchors)


def test_local_references_distinguish_invalid_utf8_from_an_encoded_replacement_character() -> None:
    """真实的替换字符可作文件名、锚点和 JSON 键，无效字节须在引用处报错。"""
    sources = {"guide.md": "[专题](%EF%BF%BD.md#%EF%BF%BD) [候选](candidate-lock.json#/%EF%BF%BD)", "�.md": ""}
    anchors = {"guide.md": frozenset[str](), "�.md": frozenset({"�"})}
    markdown_syntax._validate_links(sources, {"�": 1}, anchors)
    for target in ("%FF.md", "%EF%BF%BD.md#%C0%AF", "candidate-lock.json#/%FF"):
        sources["guide.md"] = f"[引用]({target})"
        with pytest.raises(KnowledgeContractError, match="guide.md.*UTF-8"):
            markdown_syntax._validate_links(sources, {"�": 1}, anchors)
    with pytest.raises(KnowledgeContractError, match="guide.md.*UTF-8"):
        markdown_syntax.candidate_markdown_pointers("`#/%FF`", path="guide.md")


def test_document_views_follow_content_and_preserve_quoted_links() -> None:
    """变更正文更新引用和锚点；引文链接参与检查，代码块示例不参与。"""
    source = (
        '# 缓存边界\n\n<a id="cache-owner"></a>\n\n'
        '`#/components/first` [当前](first.md)\n\n'
        '> `#/components/history` [历史](history.md)\n\n'
        '![图 [说明](alt-only.md)](image.png)\n\n'
        '```text\n[示例](ignored.md)\n```\n'
    )

    def views(content: str) -> tuple[object, ...]:
        """覆盖当前引用、全体可见链接与当前章节的不同语义。"""
        return (
            markdown_syntax.candidate_markdown_pointers(content, path="owner.md"),
            markdown_syntax._visible_links(content),
            markdown_syntax.explicit_anchor_lines(content),
            markdown_syntax.heading_sections(content),
        )

    assert views(source) == (
        ("#/components/first",), ("first.md", "history.md"),
        ((3, "cache-owner"),), ((1, 1, "缓存边界"),),
    )
    changed = views(source.replace("first", "second").replace("cache-owner", "changed-owner"))
    assert changed[:3] == (
        ("#/components/second",), ("second.md", "history.md"), ((3, "changed-owner"),),
    )


def test_candidate_pointers_follow_document_location_and_preserve_inline_shorthand() -> None:
    """同名相对链接随文档移动，行内代码中的包根简写始终指向候选锁。"""
    source = (
        "`candidate-lock.json#/inline` `../candidate-lock.json#/relative` "
        "[同目录](candidate-lock.json#/near) [上级](../candidate-lock.json#/parent) "
        "[本页](#/local) [外部](https://example.test/candidate-lock.json#/external)"
    )
    pointers = markdown_syntax.candidate_markdown_pointers
    assert pointers(source, path="specifications/owner.md") == ("#/inline", "#/relative", "#/parent")
    assert pointers(source, path="owner.md") == ("#/inline", "#/near")


def test_table_views_recheck_content_and_report_the_current_path() -> None:
    """复用表格不能保留旧单元格或把另一文件的错误位置带入当前诊断。"""
    source = "| 中文职责 | 机器字段 |\n|---|---|\n| 首项说明 | `first` |\n"
    tables = markdown_syntax.markdown_tables(source, path="first.md")
    assert tables == ((1, ("中文职责", "机器字段"), (("首项说明", "`first`"),)),)
    assert markdown_syntax.markdown_tables(source, path="first.md") == tables
    changed = markdown_syntax.markdown_tables(source.replace("`first`", "`second`"), path="first.md")
    assert changed[0][2][0][1] == "`second`"
    for path in ("first.md", "second.md"):
        with pytest.raises(KnowledgeContractError) as failure:
            markdown_syntax.markdown_tables(source.replace("中文职责", "field"), path=path)
        assert str(failure.value).startswith(f"{path}:1 ")


def test_parse_scope_restores_parent_after_error_and_resets_on_exit() -> None:
    """嵌套校验失败后恢复父范围，退出校验后恢复进入前的解析范围。"""
    source = "# 范围内正文\n\n`ScopedOwner`\n"
    previous_scope = markdown_syntax._PARSE_SCOPE.get()
    with markdown_syntax.markdown_parse_scope((source,)):
        parent_scope = markdown_syntax._PARSE_SCOPE.get()
        assert parent_scope is not None and source in parent_scope
        assert markdown_syntax.markdown_code_references(source) == ("ScopedOwner",)
        with (
            pytest.raises(KnowledgeContractError, match="子范围拒绝"),
            markdown_syntax.markdown_parse_scope(("另一个正文",)),
        ):
            raise KnowledgeContractError("子范围拒绝")
        assert markdown_syntax._PARSE_SCOPE.get() is parent_scope
        assert markdown_syntax.markdown_code_references(source) == ("ScopedOwner",)
    assert markdown_syntax._PARSE_SCOPE.get() is previous_scope
    assert markdown_syntax.markdown_code_references(source) == ("ScopedOwner",)


@pytest.mark.parametrize(
    "heading",
    (
        "删除任务表 `kb_control.deletion_obligation`",
        "**删除任务表** `kb_control.deletion_obligation`",
        "删除任务表 [定义 `kb_control.deletion_obligation`](https://example.com)",
        "删除任务表 [定义 `kb_control.deletion_obligation`][source]",
    ),
)
def test_heading_anchor_preserves_machine_identifier_underscores(heading: str) -> None:
    """代码和链接文字中的下划线属于可见标识，不能按强调标记删除而拒绝正确链接。"""
    expected = "删除任务表-" + ("定义-" if "[定义" in heading else "") + "kb_controldeletion_obligation"
    sources = {"README.md": f"[删除任务](owner.md#{expected})\n",
               "owner.md": f"# {heading}\n\n[source]: https://example.com\n"}
    anchors = {path: markdown_syntax._document_anchors(source, path=path) for path, source in sources.items()}
    assert expected in anchors["owner.md"]
    markdown_syntax._validate_links(sources, {}, anchors)


@pytest.mark.parametrize(
    "example",
    (
        '````markdown\n```html\n<a id="owner"></a>\n# 示例标题\n示例正文\n```\n````',
        '<!--\n<a id="owner"></a>\n# 示例标题\n示例正文\n-->',
        '    <a id="owner"></a>\n    # 示例标题\n    示例正文',
        '> <a id="owner"></a>\n> # 示例标题\n> 示例正文',
        '`<a id="owner"></a>`',
    ),
)
def test_example_anchors_and_headings_do_not_change_current_sections(example: str) -> None:
    """示例可重复当前锚点，嵌套围栏和历史标题不改变真实章节或触发间距检查。"""
    source = f'<a id="owner"></a>\n\n# 当前说明\n\n{example}\n\n## 当前子节\n\n正文。\n'
    assert markdown_syntax._document_anchors(source, path="owner.md") == frozenset({"owner", "当前说明", "当前子节"})
    markdown._validate_heading_spacing(source, path="owner.md")
    with pytest.raises(KnowledgeContractError, match="重复锚点"):
        markdown_syntax._document_anchors(source + '\n<a id="owner"></a>\n', path="owner.md")
    assert "owner" not in markdown_syntax._document_anchors(example, path="example.md")
    with pytest.raises(KnowledgeContractError, match="无法定位唯一章节"):
        markdown._owner_section_ranges(example, frozenset({"owner"}))


def test_owner_sections_follow_indented_and_setext_heading_levels() -> None:
    """合法标题缩进和 Setext 标题沿真实层级划分所有者，子节有效而同级章节无效。"""
    source = '<a id="owner"></a>\n\n所有者\n------\n\n   ### 子职责\n\n`ExampleTerm` 保存结果。\n'
    assert markdown_syntax.heading_sections(source) == ((3, 2, "所有者"), (6, 3, "子职责"))
    markdown._validate_heading_spacing(source, path="owner.md")
    markdown._validate_protected_term_ownership(
        {"owner.md": source}, (_owner_record(),), {"KB-ONE-001": frozenset({"owner.md#owner"})},
    )
    with pytest.raises(KnowledgeContractError, match="owner_anchor 章节说明"):
        markdown._validate_protected_term_ownership(
            {"owner.md": source.replace("   ### 子职责", "   ## 其他职责")},
            (_owner_record(),), {"KB-ONE-001": frozenset({"owner.md#owner"})},
        )


def test_document_states_cannot_borrow_a_table_from_another_section() -> None:
    """四状态表必须位于登记章节，下一章节的合法表格不能填补缺失定义。"""
    heading = '<a id="文档状态固定集合"></a>\n\n## 文档状态\n\n'
    table = '| 状态码 | 中文职责 |\n|---|---|\n' + ''.join(
        f'| `{state}` | 状态说明 |\n' for state in ("draft", "review", "approved", "retired")
    )
    source = heading + table
    markdown._validate_document_status_table(source, markdown_syntax.markdown_tables(source, path="owner.md"))
    source = heading + '状态定义暂缺。\n\n## 其他职责\n\n' + table
    with pytest.raises(KnowledgeContractError, match="文档状态定义"):
        markdown._validate_document_status_table(source, markdown_syntax.markdown_tables(source, path="owner.md"))


@pytest.mark.parametrize(
    "binding",
    (
        "../candidate-lock.json#/fixed_policies/binding_probe_registry",
        "../candidate-lock.json#/fixed_policies/binding_probe_registry/locked_build_tool_provider",
    ),
)
def test_protected_candidate_object_accepts_owner_ancestor_or_exact_binding(binding: str) -> None:
    """受保护候选对象可由 owner 的精确指针或祖先指针覆盖。"""

    candidate = {
        "document_version": GENERIC_DOCUMENT_VERSION,
        "fixed_policies": {
            "binding_probe_registry": {
                "locked_build_tool_provider": {
                    "owner_contract_id": "KB-CAND-001",
                    "schema_id": "LockedBuildToolProviderV1",
                }
            },
            "policy_registry": {"binding_probe_registry": {"owner_contract_id": "KB-CAND-001"}},
        },
    }
    markdown._validate_registry_machine_bindings(
        (_candidate_bound_owner_record(binding=binding),),
        candidate,
    )


def test_protected_candidate_object_rejects_uncovered_owner_binding() -> None:
    """指向其他候选节点的 owner 绑定不能冒充受保护对象覆盖关系。"""

    candidate = {
        "document_version": GENERIC_DOCUMENT_VERSION,
        "fixed_policies": {
            "binding_probe_registry": {
                "locked_build_tool_provider": {
                    "owner_contract_id": "KB-CAND-001",
                    "schema_id": "LockedBuildToolProviderV1",
                }
            },
            "version_baseline": {},
            "policy_registry": {
                "binding_probe_registry": {"owner_contract_id": "KB-CAND-001"},
                "version_baseline": {"owner_contract_id": "KB-CAND-001"},
            },
        },
    }
    owner = _candidate_bound_owner_record(
        binding="../candidate-lock.json#/fixed_policies/version_baseline",
    )
    with pytest.raises(KnowledgeContractError, match="祖先 machine_binding"):
        markdown._validate_registry_machine_bindings((owner,), candidate)


def test_current_top_level_policy_binding_must_match_policy_registry_owner() -> None:
    """固定合同顶层政策导航不能登记给与机器 owner 不同的合同。"""

    candidate = {
        "document_version": GENERIC_DOCUMENT_VERSION,
        "fixed_policies": {
            "generation": {},
            "policy_registry": {"generation": {"owner_contract_id": "KB-API-001"}},
        },
    }
    owner = ContractOwnerRecord(
        contract_id="KB-EVD-001",
        protected_terms=(),
        owner_anchors=("runtime/README.md#evidence",),
        consumers=("使用方",),
        machine_bindings=("../candidate-lock.json#/fixed_policies/generation",),
        line=1,
    )

    with pytest.raises(KnowledgeContractError, match="policy_registry owner"):
        markdown._validate_registry_machine_bindings((owner,), candidate)


@pytest.mark.parametrize(
    "explanation",
    (
        "`ExampleTerm` 保存本次操作的实际结果。",
        "调用方读取 `ExampleTerm`，失败原因可再次从 `ExampleTerm` 查询。",
        "| 对象 | 职责 |\n| --- | --- |\n| `ExampleTerm` | 保存实际结果 |",
    ),
)
def test_ownership_follows_registered_section_without_prescribed_prose(explanation: str) -> None:
    """换措辞、改表格和正常重复引用不改变唯一职责登记。"""
    sources = {
        "owner.md": '<a id="owner"></a>\n\n## 所有者\n\n' + explanation,
        "consumer.md": "`ExampleTerm` 是调用方读取的操作结果；执行轴 `query_plan` 可以准确重复引用。",
    }
    markdown._validate_protected_term_ownership(
        sources,
        (_owner_record(),),
        {"KB-ONE-001": frozenset({"owner.md#owner"})},
    )


@pytest.mark.parametrize(
    "explanation",
    (
        "这里只说明其他对象。",
        "```md\n`ExampleTerm` 是历史示例。\n```",
        "> 历史引用 `ExampleTerm`。",
        "## 其他职责\n\n`ExampleTerm` 保存结果。",
    ),
)
def test_ownership_requires_current_explanation_in_registered_section(explanation: str) -> None:
    """示例、历史或其他章节不能替代正式职责说明。"""
    with pytest.raises(KnowledgeContractError, match="owner_anchor 章节说明"):
        markdown._validate_protected_term_ownership(
            {"owner.md": '<a id="owner"></a>\n\n## 所有者\n\n' + explanation},
            (_owner_record(),),
            {"KB-ONE-001": frozenset({"owner.md#owner"})},
        )


@pytest.mark.parametrize(
    ("source", "cells"),
    (
        ("", None),
        ("ordinary prose", None),
        ("|", ("",)),
        ("||", ("",)),
        ("a|b", ("a", "b")),
        ("a|||b", ("a", "", "", "b")),
        ("| a | 中 |", ("a", "中")),
        ("\u00a0| `a_b` | <br>正文 |\u3000", ("`a_b`", "<br>正文")),
        (r"a\|b", None),
        (r"| a\|b | c |", (r"a\|b", "c")),
        (r"| a\\| b |", ("a\\\\", "b")),
        (r"a|b\|", ("a", r"b\|")),
        (r"a|b\\|", ("a", "b\\\\")),
    ),
)
def test_markdown_row_preserves_empty_cells_unicode_spacing_and_escaped_delimiters(
    source: str, cells: tuple[str, ...] | None,
) -> None:
    """直接拆列与转义扫描保持相同的空列、可见文本和反斜线奇偶边界。"""
    assert markdown_syntax.split_markdown_row(source) == cells
