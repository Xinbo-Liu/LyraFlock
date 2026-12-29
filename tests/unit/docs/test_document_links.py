"""验证 Markdown 本地路径、锚点、编码和跳过规则。"""

from __future__ import annotations

from pathlib import Path

import pytest
from markdown_it.token import Token

from scripts.docs import check_document_links as links
from scripts.docs.markdown_text import iter_heading_sections
from tests.repository_test_support import write_repository_file as _write


def test_document_links_accept_relative_reference_image_and_unicode_anchor(
    tmp_path: Path,
) -> None:
    """相对文件、引用式图片和中文标题锚点应通过。"""

    readme = _write(
        tmp_path,
        "docs/README.md",
        "# 入口\n\n[![图 [说明](alt-only.md)][diagram]](guide.md#配置入口)\n\n[diagram]: assets/结构图.svg\n",
    )
    guide = _write(tmp_path, "docs/guide.md", "# 配置入口\n\n说明。\n")
    image = _write(tmp_path, "docs/assets/结构图.svg", "<svg></svg>\n")

    assert (
        links.audit_repository_links(
            tmp_path,
            candidate_files=(readme, guide, image),
        )
        == ()
    )


def test_document_links_report_missing_case_mismatch_and_anchor(
    tmp_path: Path,
) -> None:
    """目标缺失、大小写漂移和不存在锚点应分别诊断。"""

    readme = _write(
        tmp_path,
        "README.md",
        ("# 入口\n\n" "[缺失](docs/missing.md)\n" "[大小写](Docs/guide.md)\n" "[锚点](docs/guide.md#不存在)\n"),
    )
    guide = _write(tmp_path, "docs/guide.md", "# 真实标题\n\n说明。\n")

    violations = links.audit_repository_links(
        tmp_path,
        candidate_files=(readme, guide),
    )

    assert {violation.code for violation in violations} == {
        "LNK005",
        "LNK006",
        "LNK008",
    }


def test_archived_guide_checks_all_local_targets(
    tmp_path: Path,
) -> None:
    """归档文档的所有本地链接与当前文档使用相同检查规则。"""

    archived = _write(
        tmp_path,
        "docs/archive/guide.md",
        "# 归档说明\n\n[归档内缺失](missing.md)\n[历史源码](../../src/agent_contracts/old.py)\n",
    )

    violations = links.audit_repository_links(tmp_path, candidate_files=(archived,))

    assert {(violation.code, violation.target) for violation in violations} == {
        ("LNK005", "missing.md"),
        ("LNK005", "../../src/agent_contracts/old.py"),
    }


def test_document_links_skip_external_and_fenced_examples(tmp_path: Path) -> None:
    """外链与代码围栏中的示例链接不应触发本地目标检查。"""

    readme = _write(
        tmp_path,
        "README.md",
        (
            "# 入口\n\n"
            "[外部](https://example.invalid/missing.md#anchor)\n\n"
            "```markdown\n"
            "[示例](missing.md)\n"
            "```\n"
        ),
    )

    assert (
        links.audit_repository_links(
            tmp_path,
            candidate_files=(readme,),
        )
        == ()
    )


def test_document_links_check_repository_scope_and_source_line_anchors(
    tmp_path: Path,
) -> None:
    """源码行号核对候选字节，越界、倒序、空文件和目录锚点不能放行。"""

    targets = (
        ("../../outside.md", "LNK004"),
        ("data.json#field", "LNK007"),
        ("source.py#L1", None),
        ("source.py#L3", None),
        ("source.py#L1-L3", None),
        ("source.py#L2-L2", None),
        ("source.py#L0", "LNK007"),
        ("source.py#L4", "LNK007"),
        ("source.py#L1-L4", "LNK007"),
        ("source.py#L3-L1", "LNK007"),
        ("source.py#L1-L" + "9" * 5000, "LNK007"),
        ("empty.py#L1", "LNK007"),
        (".#L1", "LNK007"),
        ("#入口", None),
        ("#L1", "LNK008"),
    )
    readme = _write(
        tmp_path,
        "docs/README.md",
        "# 入口\n\n" + "\n\n".join(f"[目标]({target})" for target, _ in targets) + "\n",
    )
    data = _write(tmp_path, "docs/data.json", "{}\n")
    source = _write(tmp_path, "docs/source.py", "first = 1\r\nsecond = 2\r\nthird = 3")
    empty = _write(tmp_path, "docs/empty.py", "")

    violations = links.audit_repository_links(
        tmp_path,
        candidate_files=(readme, data, source, empty),
    )

    assert [(item.line, item.code) for item in violations] == [
        (3 + index * 2, code) for index, (_, code) in enumerate(targets) if code is not None
    ]


def test_duplicate_heading_anchors_follow_github_suffixes(tmp_path: Path) -> None:
    """重复标题应按 GitHub 的递增后缀形成可链接锚点。"""

    readme = _write(
        tmp_path,
        "README.md",
        "# 入口\n\n## 状态\n\n一。\n\n## 状态\n\n二。\n\n[第二处](#状态-1)\n",
    )

    assert (
        links.audit_repository_links(
            tmp_path,
            candidate_files=(readme,),
        )
        == ()
    )


def test_document_links_accept_repository_root_directory(tmp_path: Path) -> None:
    """从根目录或子目录指回仓库根的目录链接应解析为根目录。"""

    root_readme = _write(tmp_path, "README.md", "# 入口\n\n[当前目录](.)\n")
    docs_readme = _write(tmp_path, "docs/README.md", "# 文档\n\n[仓库根](..)\n")

    assert (
        links.audit_repository_links(
            tmp_path,
            candidate_files=(root_readme, docs_readme),
        )
        == ()
    )


def test_document_links_reject_malformed_percent_escape(tmp_path: Path) -> None:
    """不完整或非十六进制百分号转义不能被当作普通文件名。"""

    readme = _write(
        tmp_path,
        "README.md",
        (
            "# 入口\n\n"
            "[不完整](docs/guide%2.md)\n\n"
            "[非法](docs/guide%ZZ.md)\n\n"
            "[路径末尾](guide%#2F)\n\n"
            "[无效 UTF-8](docs/guide%FF.md)\n"
        ),
    )

    violations = links.audit_repository_links(
        tmp_path,
        candidate_files=(readme,),
    )

    assert [violation.code for violation in violations] == ["LNK003"] * 4


def test_heading_anchor_suffix_avoids_natural_slug_collision(
    tmp_path: Path,
) -> None:
    """重复标题后缀必须避让已经由自然标题占用的 slug。"""

    readme = _write(
        tmp_path,
        "README.md",
        "# Foo\n\n## Foo-1\n\n## Foo\n\n[第三处](#foo-2)\n",
    )

    assert (
        links.audit_repository_links(
            tmp_path,
            candidate_files=(readme,),
        )
        == ()
    )


def test_document_links_reject_percent_encoded_backslash(
    tmp_path: Path,
) -> None:
    """百分号解码后的反斜杠不能在 Windows 上偷偷变成目录分隔符。"""

    readme = _write(tmp_path, "README.md", "# 入口\n\n[歧义](docs%5Cguide.md)\n")
    guide = _write(tmp_path, "docs/guide.md", "# 指南\n\n解释运行入口。\n")

    violations = links.audit_repository_links(
        tmp_path,
        candidate_files=(readme, guide),
    )

    assert [violation.code for violation in violations] == ["LNK009"]


def test_html_links_are_checked_and_commented_anchors_are_ignored(
    tmp_path: Path,
) -> None:
    """原始 HTML 的 href/src 必须检查，HTML 注释中的 id 不能生成锚点。"""

    readme = _write(
        tmp_path,
        "README.md",
        (
            "# 入口\n\n"
            '<a href="guide.md#目标">指南</a>\n'
            '<img src="asset.svg" alt="结构图">\n'
            '<!-- <a id="hidden"></a> -->\n'
            "[隐藏](#hidden)\n"
        ),
    )
    guide = _write(tmp_path, "guide.md", "# 目标\n\n解释验证入口。\n")
    asset = _write(tmp_path, "asset.svg", "<svg></svg>\n")

    violations = links.audit_repository_links(
        tmp_path,
        candidate_files=(readme, guide, asset),
    )

    assert [violation.code for violation in violations] == ["LNK008"]


def test_link_diagnostics_omit_query_and_fragment_values(tmp_path: Path) -> None:
    """坏链诊断不得把查询或片段内容原样写入本地及 CI 日志。"""

    readme = _write(
        tmp_path,
        "README.md",
        "# 入口\n\n[坏链](missing.md?credential=private-value#private-fragment)\n",
    )

    violation = links.audit_repository_links(
        tmp_path,
        candidate_files=(readme,),
    )[0]

    assert violation.target == "missing.md?<omitted>#<omitted>"
    assert "private-value" not in violation.render()
    assert "private-fragment" not in violation.render()


def test_document_links_skip_external_scheme_and_reject_site_absolute_path(
    tmp_path: Path,
) -> None:
    """任意外部 scheme 不属于本地核验范围，站点绝对路径仍须失败。"""

    readme = _write(
        tmp_path,
        "README.md",
        "[未知](custom:target.md)\n\n[相对](docs%2Fguide.md)\n\n"
        "[绝对](/docs/guide.md)\n\n[编码绝对](%2fdocs/guide.md)\n\n"
        "[外站](https://[example.invalid)\n\n<a href=\"//[example.invalid\">外站</a>\n\n[缺页](missing.md)\n",
    )
    guide = _write(tmp_path, "docs/guide.md", "# 使用指南\n")

    violations = links.audit_repository_links(
        tmp_path,
        candidate_files=(readme, guide),
    )

    assert [(item.line, item.code) for item in violations] == [(5, "LNK002"), (7, "LNK002"), (13, "LNK005")]


def test_html_metadata_accepts_explicit_anchors_and_self_closing_sources(
    tmp_path: Path,
) -> None:
    """HTML 的 id/name 锚点与自闭合 src 应被纳入同一链接闭集。"""

    readme = _write(
        tmp_path,
        "README.md",
        (
            "# 入口\n\n"
            '<div id="visible" name="legacy"></div>\n'
            '<a id="link-without-target"></a>\n'
            "<span />\n"
            '<img src="asset.svg" />\n\n'
            "[ID](#visible)\n"
            "[name](#legacy)\n"
        ),
    )
    asset = _write(tmp_path, "asset.svg", "<svg></svg>\n")

    assert (
        links.audit_repository_links(
            tmp_path,
            candidate_files=(readme, asset),
        )
        == ()
    )


def test_heading_anchors_preserve_visible_text_and_skip_empty_slugs() -> None:
    """Setext 标题取换行、图片替代文字和强调正文；纯标点标题没有可链接的片段。"""
    source = "运行  \n![结构**图**](asset.svg)*入口！*\n===\n\n## !!!\n\n## 条目\n## 条目-1\n## 条目\n"
    assert tuple(iter_heading_sections(links._PARSER.parse(source))) == (
        (1, 1, "运行-结构图入口"), (7, 2, "条目"), (8, 2, "条目-1"), (9, 2, "条目-2"),
    )


def test_safe_target_replaces_controls_truncates_path_and_hides_values() -> None:
    """诊断目标应替换控制字符、截断长路径并隐藏查询与片段值。"""

    target = ("a" * 170) + "\x01?token=private-invalid#fragment"
    displayed = links._safe_target(target)

    assert displayed == ("a" * 157) + "...?<omitted>#<omitted>"
    assert "private" not in displayed
    assert "fragment" not in displayed
    assert "\x01" not in displayed


def test_document_link_cli_reports_violations_success_and_invalid_input(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CLI 应分别返回违规、通过和输入异常三种稳定终态。"""

    violation = links.DocumentLinkViolation(
        Path("README.md"),
        2,
        "LNK005",
        "missing.md",
        "本地链接目标不存在",
    )
    monkeypatch.setattr(links, "audit_repository_links", lambda: (violation,))
    assert links.main() == 1

    monkeypatch.setattr(links, "audit_repository_links", lambda: ())
    assert links.main() == 0

    def fail_audit() -> tuple[links.DocumentLinkViolation, ...]:
        raise ValueError("候选闭集无效")

    monkeypatch.setattr(links, "audit_repository_links", fail_audit)
    assert links.main() == 1


@pytest.mark.parametrize("target_source", ("# 目标\n", "没有标题的正文。\n"))
def test_document_links_parse_each_document_once_for_links_and_anchors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    target_source: str,
) -> None:
    """链接与锚点共用每份文档的一次解析，重复引用和空锚点仍逐链接验证。"""

    readme_source = "[一](guide.md#目标)\n\n[二](guide.md#缺失)\n"
    other_source = "[三](guide.md#目标)\n"
    readme = _write(tmp_path, "README.md", readme_source)
    other = _write(tmp_path, "other.md", other_source)
    guide = _write(tmp_path, "guide.md", target_source)
    parsed_sources: list[str] = []
    parse_markdown = links._PARSER.parse

    def observe_parse(source: str) -> list[Token]:
        """统计真实 Markdown 解析次数，保留实际节点与链接判定。"""

        parsed_sources.append(source)
        return parse_markdown(source)

    monkeypatch.setattr(links._PARSER, "parse", observe_parse)
    violations = links.audit_repository_links(tmp_path, candidate_files=(readme, other, guide))

    expected_lines = [(Path("README.md"), 3)]
    if not target_source.startswith("#"):
        expected_lines = [(Path("README.md"), 1), *expected_lines, (Path("other.md"), 1)]
    assert [(item.path, item.line) for item in violations] == expected_lines
    assert all(item.code == "LNK008" for item in violations)
    assert sorted(parsed_sources) == sorted((readme_source, other_source, target_source))


def test_document_links_keep_distinct_targets_and_check_each_fragment(tmp_path: Path) -> None:
    """锚点集合按目标文件区分，每个链接仍单独核对片段。"""

    readme = _write(
        tmp_path,
        "README.md",
        "[一](first.md#甲)\n[二](first.md#乙)\n[三](second.md#乙)\n[四](second.md#甲)\n",
    )
    first = _write(tmp_path, "first.md", "# 甲\n")
    second = _write(tmp_path, "second.md", "# 乙\n")

    violations = links.audit_repository_links(tmp_path, candidate_files=(readme, first, second))

    assert [(item.code, item.target) for item in violations] == [
        ("LNK008", "first.md#<omitted>"),
        ("LNK008", "second.md#<omitted>"),
    ]


def test_document_links_recheck_changed_sources_and_repository_roots(tmp_path: Path) -> None:
    """每轮审计重新读取正文，按当前仓库和实际内容核对同名文件的锚点。"""

    roots = (tmp_path / "first", tmp_path / "second")
    for index, root in enumerate(roots):
        readme = _write(root, "README.md", "[目标](guide.md#目标)\n")
        guide = _write(root, "guide.md", "# 目标\n" if index == 0 else "# 其他\n")
        violations = links.audit_repository_links(root, candidate_files=(readme, guide))
        assert [item.code for item in violations] == ([] if index == 0 else ["LNK008"])

    readme = Path("README.md")
    guide = _write(roots[0], "guide.md", "# 已变更\n")
    violations = links.audit_repository_links(roots[0], candidate_files=(readme, guide))
    assert [item.code for item in violations] == ["LNK008"]
