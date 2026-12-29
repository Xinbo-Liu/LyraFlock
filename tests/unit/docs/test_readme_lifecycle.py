"""README 生命周期声明的首行约束和代码示例边界。"""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts.common.readme_lifecycle import (
    ReadmeLifecycle,
    parse_readme_lifecycle_metadata,
)

_README_PATH = Path("docs/example/README.md")


@pytest.mark.parametrize("lifecycle", (ReadmeLifecycle.FROZEN, ReadmeLifecycle.ARCHIVE))
def test_parse_readme_lifecycle_metadata_accepts_closed_values(
    lifecycle: ReadmeLifecycle,
) -> None:
    """物理首行的两种只读生命周期声明均返回类型化结果。"""

    source = f"<!-- document-lifecycle: {lifecycle.value} -->\n\n# 示例\n"

    assert parse_readme_lifecycle_metadata(_README_PATH, source) is lifecycle


def test_parse_readme_lifecycle_metadata_allows_missing_declaration() -> None:
    """没有声明候选的活动 README 由上层规则决定，解析器不擅自推断。"""

    assert parse_readme_lifecycle_metadata(_README_PATH, "# 示例\n\n正文。\n") is None


@pytest.mark.parametrize(
    "source",
    (
        "\n<!-- document-lifecycle: archive -->\n\n# 示例\n",
        "# 示例\n\n<!-- document-lifecycle: archive -->\n",
    ),
)
def test_parse_readme_lifecycle_metadata_rejects_nonfirst_declaration(source: str) -> None:
    """声明不得从任意正文位置被宽松扫描为有效元数据。"""

    with pytest.raises(ValueError, match="物理首行"):
        parse_readme_lifecycle_metadata(_README_PATH, source)


@pytest.mark.parametrize(
    "source",
    (
        "<!-- document-lifecycle: active -->\n# 示例\n",
        "<!-- document-lifecycle: current -->\n# 示例\n",
        " <!-- document-lifecycle: archive -->\n# 示例\n",
        "<!-- DOCUMENT-LIFECYCLE: archive -->\n# 示例\n",
        "<!--document-lifecycle: archive -->\n# 示例\n",
        "\ufeff<!-- document-lifecycle: archive -->\n# 示例\n",
    ),
)
def test_parse_readme_lifecycle_metadata_rejects_noncanonical_declaration(source: str) -> None:
    """未知值、缩进、大小写和空格漂移不得静默降级成未声明。"""

    with pytest.raises(ValueError, match="规范格式"):
        parse_readme_lifecycle_metadata(_README_PATH, source)


@pytest.mark.parametrize(
    "source",
    (
        (
            "<!-- document-lifecycle: archive -->\n"
            "<!-- document-lifecycle: archive -->\n"
        ),
        (
            "<!-- document-lifecycle: frozen -->\n"
            "<!-- document-lifecycle: archive -->\n"
        ),
    ),
)
def test_parse_readme_lifecycle_metadata_rejects_duplicate_or_conflicting_values(
    source: str,
) -> None:
    """同值重复与异值冲突都必须失败，不能采用先到或后到覆盖。"""

    with pytest.raises(ValueError, match="必须唯一"):
        parse_readme_lifecycle_metadata(_README_PATH, source)


@pytest.mark.parametrize(
    "source",
    (
        "# 示例\n\n正文 <!-- document-lifecycle: frozen --> 尾部。\n",
        "# 示例\n\n- <!-- document-lifecycle: archive -->\n",
        (
            "<!-- document-lifecycle: frozen -->\n"
            "# 示例\n\n正文 <!-- document-lifecycle: active --> 尾部。\n"
        ),
    ),
)
def test_parse_readme_lifecycle_metadata_rejects_embedded_html_declarations(source: str) -> None:
    """普通段落或列表中的保留 HTML comment 也属于错误位置或冲突声明。"""

    with pytest.raises(ValueError, match="物理首行"):
        parse_readme_lifecycle_metadata(_README_PATH, source)


def test_parse_readme_lifecycle_metadata_ignores_prose_mentions() -> None:
    """正文中的内联示例不是行级 HTML 元数据候选。"""

    source = "# 示例\n\n请使用 `<!-- document-lifecycle: archive -->` 标记历史文档。\n"

    assert parse_readme_lifecycle_metadata(_README_PATH, source) is None


def test_parse_readme_lifecycle_metadata_ignores_plain_html_code_prose() -> None:
    """没有 comment shell 的 HTML code 文字仍只是普通正文提及。"""

    source = "# 示例\n\n使用 <code>document-lifecycle: archive</code> 说明只读元数据。\n"

    assert parse_readme_lifecycle_metadata(_README_PATH, source) is None


@pytest.mark.parametrize(
    "source",
    (
        "# 示例\n\n`<!-- document-lifecycle: archive -->\ncontinued`\n",
        "# 示例\n\nprefix `<!-- document-lifecycle: archive -->\ncontinued` suffix\n",
        "# 示例\n\n``<!-- document-lifecycle: archive -->\ncontinued``\n",
    ),
)
def test_parse_readme_lifecycle_metadata_ignores_multiline_inline_code(
    source: str,
) -> None:
    """跨物理行 code span 仍是示例，不得被逐行重解析为真实元数据。"""

    assert parse_readme_lifecycle_metadata(_README_PATH, source) is None


def test_dangling_backtick_does_not_exempt_following_html_block() -> None:
    """上一行未闭合反引号不能让下一行的 CommonMark HTML block 绕过元数据治理。"""

    source = "# 示例\n\n`continued\n<!-- document-lifecycle: archive -->`\n"

    with pytest.raises(ValueError, match="物理首行"):
        parse_readme_lifecycle_metadata(_README_PATH, source)


def test_unmatched_html_code_tag_does_not_exempt_following_lifecycle() -> None:
    """未成对的 ``<code>`` 开标签不能把其后错误位置的生命周期声明变成示例。"""

    source = "# 示例\n\n<code><!-- document-lifecycle: frozen -->\n"

    with pytest.raises(ValueError, match="物理首行"):
        parse_readme_lifecycle_metadata(_README_PATH, source)


def test_parse_readme_lifecycle_metadata_ignores_unrelated_same_shape_comment() -> None:
    """无关元数据不得仅因分段或长度相似而被升级为 lifecycle 声明。"""

    source = "<!-- customer-experience: enabled -->\n# 示例\n"

    assert parse_readme_lifecycle_metadata(_README_PATH, source) is None


def test_parse_readme_lifecycle_metadata_ignores_fenced_examples() -> None:
    """代码围栏中的 lifecycle 示例不构成实际 HTML 元数据。"""

    source = "```html\n<!-- document-lifecycle: archive -->\n```\n"

    assert parse_readme_lifecycle_metadata(_README_PATH, source) is None


@pytest.mark.parametrize(
    "source",
    (
        "<!-- document-lifecycle: archive -\n->\n# 示例\n",
        "<!-- document-lifecycle: fro\nzen -->\n# 示例\n",
        "<!-- document-lifecycle\n: archive -->\n# 示例\n",
    ),
)
def test_parse_readme_lifecycle_metadata_rejects_cross_line_declaration(source: str) -> None:
    """保留键所在注释必须为独占首行，结束符、冒号或值折行均无效。"""

    with pytest.raises(ValueError, match="物理首行"):
        parse_readme_lifecycle_metadata(_README_PATH, source)
