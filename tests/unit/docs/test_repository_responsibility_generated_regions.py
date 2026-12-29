"""README 职责导航生成区的解析、同步与敏感内容检查测试。"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from scripts.common.generated_documents import GENERATED_OWNERSHIP_MARKERS
from scripts.common.generated_regions import (
    MarkdownGeneratedRegionSpec,
    parse_markdown_generated_region,
    strip_markdown_generated_region,
    synchronize_markdown_generated_region,
)
from scripts.docs import sync_repository_responsibilities as responsibility_sync
from scripts.docs.repository_responsibility_contract import (
    RESPONSIBILITY_REGION_BODY_SIGNATURE,
    RESPONSIBILITY_REGION_SPEC,
)
from scripts.governance.check_sensitive_content import scan_text

_README_PATH = Path("README.md")


def _render_region(body: str, *, manual: str = "# 导航\n") -> str:
    """用共享同步器向手写正文追加一段合法职责导航。"""

    return synchronize_markdown_generated_region(
        _README_PATH,
        manual,
        spec=RESPONSIBILITY_REGION_SPEC,
        generated_body=f"{RESPONSIBILITY_REGION_SPEC.orphan_declarations[0]}\n\n{body}",
    )


@pytest.mark.parametrize(
    "source",
    (
        f"{RESPONSIBILITY_REGION_SPEC.begin_marker}\n",
        f"{RESPONSIBILITY_REGION_BODY_SIGNATURE}\n",
        f"{RESPONSIBILITY_REGION_SPEC.end_marker}\n",
        (
            f"{RESPONSIBILITY_REGION_SPEC.begin_marker}\n"
            f"{RESPONSIBILITY_REGION_BODY_SIGNATURE}\n"
            "正文\n"
            f"{RESPONSIBILITY_REGION_SPEC.end_marker}\n"
            f"{RESPONSIBILITY_REGION_SPEC.end_marker}\n"
        ),
        (
            f"{RESPONSIBILITY_REGION_SPEC.end_marker}\n"
            f"{RESPONSIBILITY_REGION_BODY_SIGNATURE}\n"
            f"{RESPONSIBILITY_REGION_SPEC.begin_marker}\n"
        ),
        RESPONSIBILITY_REGION_SPEC.orphan_declarations[0] + "\n",
        f"普通段落前缀 {RESPONSIBILITY_REGION_BODY_SIGNATURE} 后缀\n",
        f"- {RESPONSIBILITY_REGION_BODY_SIGNATURE}\n",
        f"普通段落前缀 {RESPONSIBILITY_REGION_SPEC.orphan_declarations[0]} 后缀\n",
        f"- {RESPONSIBILITY_REGION_SPEC.orphan_declarations[0]}\n",
    ),
)
def test_generated_region_parser_rejects_incomplete_or_misplaced_identity(source: str) -> None:
    """单边、重复、倒序、嵌入正文和孤儿精确身份都必须失败关闭。"""

    with pytest.raises(ValueError, match="Markdown 生成区"):
        parse_markdown_generated_region(
            _README_PATH,
            source,
            spec=RESPONSIBILITY_REGION_SPEC,
        )


def test_generated_region_parser_treats_missing_region_as_absent() -> None:
    """完全没有生成器身份的手写 README 保持可由 ``--write`` 首次接管。"""

    assert (
        parse_markdown_generated_region(
            _README_PATH,
            "# 手写导航\n\n没有生成区。\n",
            spec=RESPONSIBILITY_REGION_SPEC,
        )
        is None
    )


def test_plain_prose_can_document_the_canonical_write_command() -> None:
    """普通人工说明中的 CLI 不是完整 orphan notice，不得阻断命令文档。"""

    source = (
        "# 使用说明\n\n修改职责真源后运行\n"
        "`uv run python -m scripts.docs.sync_repository_responsibilities --write` "
        "一次性同步全部合法生成区；\n"
    )

    assert (
        parse_markdown_generated_region(
            _README_PATH,
            source,
            spec=RESPONSIBILITY_REGION_SPEC,
        )
        is None
    )


def test_synchronizer_replaces_owned_notice_inside_exact_region() -> None:
    """标记内的旧说明可以替换，标记外的相同文字仍属于人工正文。"""

    current_notice = RESPONSIBILITY_REGION_SPEC.orphan_declarations[0]
    prior_notice = "> 子目录及文件按名称排列。"
    source = (
        "# 导航\n\n"
        f"{RESPONSIBILITY_REGION_SPEC.begin_marker}\n"
        f"{RESPONSIBILITY_REGION_BODY_SIGNATURE}\n"
        f"{prior_notice}\n\n旧树。\n"
        f"{RESPONSIBILITY_REGION_SPEC.end_marker}\n"
    )

    synchronized = synchronize_markdown_generated_region(
        _README_PATH,
        source,
        spec=RESPONSIBILITY_REGION_SPEC,
        generated_body=f"{current_notice}\n\n新树。",
    )

    assert current_notice in synchronized
    assert prior_notice not in synchronized
    assert parse_markdown_generated_region(
        _README_PATH,
        f"# 导航\n\n{prior_notice}\n",
        spec=RESPONSIBILITY_REGION_SPEC,
    ) is None


def test_unchanged_preparsed_region_does_not_scan_the_same_document_twice(monkeypatch: pytest.MonkeyPatch) -> None:
    """实际解析过的相同输出复用结论，避免导航检查逐份重复扫描整篇 Markdown。"""
    from scripts.common import generated_regions

    source = synchronize_markdown_generated_region(_README_PATH, "# 导航\n", spec=RESPONSIBILITY_REGION_SPEC,
                                                    generated_body="正常目录说明。")
    region = parse_markdown_generated_region(_README_PATH, source, spec=RESPONSIBILITY_REGION_SPEC)

    def unexpected(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("unchanged validated input was rescanned")

    monkeypatch.setattr(generated_regions, "parse_markdown_generated_region", unexpected)
    monkeypatch.setattr(generated_regions, "_body_contains_reserved_identity", unexpected)
    assert generated_regions.synchronize_preparsed_markdown_generated_region(
        _README_PATH, source, spec=RESPONSIBILITY_REGION_SPEC, generated_body="正常目录说明。", region=region,
    ) == source


def test_generated_region_parser_ignores_unrelated_generated_style_comment() -> None:
    """其他工具的无关 HTML comment 不得仅凭词长或点号形态被误判为当前生成区。"""

    source = "<!-- my operation: config.foo_bar.json -->\n# 手写导航\n"

    assert (
        parse_markdown_generated_region(
            _README_PATH,
            source,
            spec=RESPONSIBILITY_REGION_SPEC,
        )
        is None
    )


def test_generated_region_parser_ignores_identity_inside_code_fence() -> None:
    """示例代码围栏内的完整 marker 合同不构成真实生成区。"""

    source = (
        "```html\n"
        f"{RESPONSIBILITY_REGION_SPEC.begin_marker}\n"
        f"{RESPONSIBILITY_REGION_BODY_SIGNATURE}\n"
        "示例正文\n"
        f"{RESPONSIBILITY_REGION_SPEC.end_marker}\n"
        "```\n"
    )

    assert (
        parse_markdown_generated_region(
            _README_PATH,
            source,
            spec=RESPONSIBILITY_REGION_SPEC,
        )
        is None
    )


@pytest.mark.parametrize("non_commonmark_separator", ["\x85", "\u2028"])
def test_non_commonmark_unicode_separator_cannot_shift_fence_line_indexes(
    non_commonmark_separator: str,
) -> None:
    """NEL 和 Unicode 行分隔符不得让围栏外保留身份借索引错位获得代码豁免。"""

    source = (
        f"前缀{non_commonmark_separator}仍属首行\n"
        f"{RESPONSIBILITY_REGION_BODY_SIGNATURE}\n"
        "```text\n"
        "围栏正文\n"
        "```\n"
    )

    with pytest.raises(ValueError, match="Markdown 生成区"):
        parse_markdown_generated_region(
            _README_PATH,
            source,
            spec=RESPONSIBILITY_REGION_SPEC,
        )


def test_generated_region_sync_preserves_manual_bytes_and_is_idempotent() -> None:
    """替换、strip 和 lifecycle cleanup 只触碰合法区域的精确字符。"""

    prefix = "# 导航\r\n\r\n人工前文 `v9`。\r\n"
    suffix = "\r\n人工后文保持原样。\r\n"
    original_region = "\r\n" + "\r\n".join(
        (
            RESPONSIBILITY_REGION_SPEC.begin_marker,
            RESPONSIBILITY_REGION_BODY_SIGNATURE,
            RESPONSIBILITY_REGION_SPEC.orphan_declarations[0],
            "旧正文",
            RESPONSIBILITY_REGION_SPEC.end_marker,
            "",
        )
    )
    source = prefix + original_region + suffix

    replaced = synchronize_markdown_generated_region(
        _README_PATH,
        source,
        spec=RESPONSIBILITY_REGION_SPEC,
        generated_body=f"{RESPONSIBILITY_REGION_SPEC.orphan_declarations[0]}\r\n\r\n新正文",
    )
    assert replaced.startswith(prefix)
    assert replaced.endswith(suffix)
    assert (
        synchronize_markdown_generated_region(
            _README_PATH,
            replaced,
            spec=RESPONSIBILITY_REGION_SPEC,
            generated_body=f"{RESPONSIBILITY_REGION_SPEC.orphan_declarations[0]}\r\n\r\n新正文",
        )
        == replaced
    )
    assert (
        strip_markdown_generated_region(
            _README_PATH,
            replaced,
            spec=RESPONSIBILITY_REGION_SPEC,
        )
        == prefix + suffix
    )
    assert (
        synchronize_markdown_generated_region(
            _README_PATH,
            replaced,
            spec=RESPONSIBILITY_REGION_SPEC,
            generated_body=None,
        )
        == prefix + suffix
    )


@pytest.mark.parametrize(
    "manual",
    (
        "# 导航\n\n人工正文。",
        "# 导航\n\n人工正文。\n",
        "# 导航\r\n\r\n人工正文。",
        "# 导航\r\n\r\n人工正文。\r\n",
        "# 导航\r\r人工正文。",
        "# 导航\r\r人工正文。\r",
    ),
)
def test_first_sync_and_cleanup_restore_exact_manual_bytes(manual: str) -> None:
    """首次接管须同时支持有无 EOF 换行，并在 cleanup 后逐字符恢复人工正文。"""

    synchronized = synchronize_markdown_generated_region(
        _README_PATH,
        manual,
        spec=RESPONSIBILITY_REGION_SPEC,
        generated_body=f"{RESPONSIBILITY_REGION_SPEC.orphan_declarations[0]}\n\n职责树。",
    )

    assert synchronized != manual
    assert (
        synchronize_markdown_generated_region(
            _README_PATH,
            synchronized,
            spec=RESPONSIBILITY_REGION_SPEC,
            generated_body=None,
        )
        == manual
    )
    assert strip_markdown_generated_region(
        _README_PATH,
        synchronized,
        spec=RESPONSIBILITY_REGION_SPEC,
    ) == manual


def test_cr_only_region_replacement_is_idempotent_and_byte_reversible() -> None:
    """既有 CR-only 生成区替换、strip 与 cleanup 必须保持人工区逐字符可逆。"""

    manual = "# 导航\r\r人工正文。\r"
    synchronized = synchronize_markdown_generated_region(
        _README_PATH,
        manual,
        spec=RESPONSIBILITY_REGION_SPEC,
        generated_body=f"{RESPONSIBILITY_REGION_SPEC.orphan_declarations[0]}\n\n旧树。",
    )
    replaced = synchronize_markdown_generated_region(
        _README_PATH,
        synchronized,
        spec=RESPONSIBILITY_REGION_SPEC,
        generated_body=f"{RESPONSIBILITY_REGION_SPEC.orphan_declarations[0]}\n\n新树。",
    )

    assert "\n" not in replaced
    assert (
        synchronize_markdown_generated_region(
            _README_PATH,
            replaced,
            spec=RESPONSIBILITY_REGION_SPEC,
            generated_body=f"{RESPONSIBILITY_REGION_SPEC.orphan_declarations[0]}\n\n新树。",
        )
        == replaced
    )
    assert strip_markdown_generated_region(
        _README_PATH,
        replaced,
        spec=RESPONSIBILITY_REGION_SPEC,
    ) == manual
    assert (
        synchronize_markdown_generated_region(
            _README_PATH,
            replaced,
            spec=RESPONSIBILITY_REGION_SPEC,
            generated_body=None,
        )
        == manual
    )


def test_readme_is_not_registered_as_whole_file_generated() -> None:
    """部分生成导航不得让同一 README 的手写正文获得整文件豁免。"""

    assert all(path.name != "README.md" for path in GENERATED_OWNERSHIP_MARKERS)


def test_sensitive_scan_does_not_exempt_generated_region() -> None:
    """合法职责生成区中的高置信凭据仍须由敏感内容治理命中。"""

    credential_line = "Author" + "ization: Bearer " + ("unit-credential-" * 4)
    source = _render_region(credential_line)

    findings = scan_text(source, path=_README_PATH.as_posix())

    assert any(finding.category == "authorization_header" for finding in findings)


def test_generated_region_rechecks_changed_body_at_same_path() -> None:
    """同一路径的每份正文独立判断，追加孤儿生成区标记后仍须拒绝。"""
    text = "# 正常正文\n\n```text\n保留示例\n```\n"
    assert parse_markdown_generated_region(_README_PATH, text, spec=RESPONSIBILITY_REGION_SPEC) is None
    with pytest.raises(ValueError, match="marker 与签名必须各出现一次"):
        parse_markdown_generated_region(
            _README_PATH, text + RESPONSIBILITY_REGION_SPEC.begin_marker, spec=RESPONSIBILITY_REGION_SPEC,
        )


def test_generated_region_checks_changed_spec_and_other_paths() -> None:
    """正文按当前规格独立裁决，更换孤儿声明或文件路径仍须执行身份检查。"""
    reserved = (
        "<!-- BEGIN: tests.identity.audit -->",
        "<!-- GENERATED BODY: tests.identity.audit -->",
        "<!-- END: tests.identity.audit -->",
        "> generated audit contract alpha notice",
    )
    spec = MarkdownGeneratedRegionSpec(*reserved[:3], orphan_declarations=reserved[3:])
    assert parse_markdown_generated_region(_README_PATH, "# 手写正文\n", spec=spec) is None

    notice = "> independent owner handoff omega"
    changed = replace(spec, orphan_declarations=(notice,))
    assert parse_markdown_generated_region(_README_PATH, notice + "\n", spec=spec) is None
    with pytest.raises(ValueError, match="marker 与签名必须各出现一次"):
        parse_markdown_generated_region(_README_PATH, notice + "\n", spec=changed)
    with pytest.raises(ValueError, match="marker 与签名必须各出现一次"):
        parse_markdown_generated_region(Path("nested/README.md"), spec.begin_marker + "\n", spec=spec)


def test_readme_drift_preview_shows_actionable_unified_diff() -> None:
    """检查模式直接显示当前值与期望值差异，避免只返回漂移文件名。"""

    lines = responsibility_sync._drift_preview_lines(
        Path("src/example/README.md"),
        b"# Title\nold line\n",
        "# Title\nnew line\n",
    )

    assert lines[0] == "--- src/example/README.md (current)"
    assert lines[1] == "+++ src/example/README.md (expected)"
    assert "-old line" in lines
    assert "+new line" in lines


def test_readme_drift_preview_is_bounded_for_ci_logs() -> None:
    """大范围生成漂移只输出固定上限并明确截断数量。"""

    current = "\n".join(f"old-{index}" for index in range(200)) + "\n"
    expected = "\n".join(f"new-{index}" for index in range(200)) + "\n"

    lines = responsibility_sync._drift_preview_lines(
        Path("README.md"),
        current.encode("utf-8"),
        expected,
    )

    assert len(lines) == responsibility_sync._CHECK_DIFF_MAX_LINES + 1
    assert lines[-1].startswith("... 职责导航 diff 已截断 ")
