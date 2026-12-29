"""验证职责文本解析器对真实说明、前置指令和无效输入的失败关闭边界。"""

from __future__ import annotations

from pathlib import Path
from typing import cast

import pytest

from scripts.common import responsibility_text as responsibilities
from scripts.common.repository_files import HeaderStyle


def test_python_module_responsibility_rejects_missing_or_invalid_docstring() -> None:
    """Python 模块职责应来自首段，并拒绝缺失说明或无法解析的源码。"""

    assert (
        responsibilities.python_module_responsibility(
            Path("src/app/service.py"),
            '"""装配运行服务并\n返回公开端口。\n\n后续细节。"""\n',
        )
        == "装配运行服务并返回公开端口。"
    )

    with pytest.raises(ValueError, match="缺少具体职责说明"):
        responsibilities.python_module_responsibility(Path("src/app/empty.py"), "VALUE = 1\n")

    with pytest.raises(ValueError, match="源码无法解析"):
        responsibilities.python_module_responsibility(Path("src/app/broken.py"), "if:\n")


def test_markdown_title_skips_empty_heading_and_requires_visible_h1() -> None:
    """纯图片 H1 不应冒充标题，后续可见 H1 才是文档标题。"""

    source = (
        "# ![装饰](badge.svg)\n\n# **[运行入口][guide]**\n\n说明如何启动 `AI` &amp; Web。\n"
        "\n[guide]: guide.md\n"
    )

    assert responsibilities.markdown_title(Path("README.md"), source) == "运行入口"
    assert responsibilities.markdown_title_and_responsibility(
        Path("README.md"),
        source,
    ) == ("运行入口", "说明如何启动 AI & Web。")

    with pytest.raises(ValueError, match="缺少非空 H1"):
        responsibilities.markdown_title(Path("README.md"), "普通正文。\n")


def test_markdown_responsibility_normalizes_cjk_softbreaks() -> None:
    """用途段换行不得切断中文词句，英文词间空格仍需保留。"""

    assert responsibilities.markdown_title_and_responsibility(
        Path("README.md"),
        "# 入口\n\n第一行，  \n第二行 and  \nEnglish words\n",
    ) == ("入口", "第一行，第二行 and English words")


@pytest.mark.parametrize("style", ("markdown", "python"))
def test_source_header_rejects_styles_with_dedicated_parsers(
    style: HeaderStyle,
) -> None:
    """Python 与 Markdown 必须使用各自解析器，不能降级为通用文件头。"""

    with pytest.raises(ValueError, match="应使用专用职责解析器"):
        responsibilities.source_header_responsibility(
            Path("README.md"),
            "# 说明\n",
            style,
        )


@pytest.mark.parametrize("source", ("", "\n \n"))
def test_source_header_rejects_content_free_files(source: str) -> None:
    """空文件和纯空白文件都不能形成职责说明。"""

    with pytest.raises(ValueError, match="文件缺少职责头"):
        responsibilities.source_header_responsibility(
            Path("deploy/config.yml"),
            source,
            "hash",
        )


@pytest.mark.parametrize(
    ("path", "source", "style", "expected"),
    (
        (
            Path("scripts/check.sh"),
            "\n#!/usr/bin/env bash\n\n# 校验发布契约并报告漂移。\n",
            "hash",
            "校验发布契约并报告漂移。",
        ),
        (
            Path("scripts/run.ps1"),
            "#Requires -Version 7.4\n\n# 校验配置后启动本地服务。\n",
            "hash",
            "校验配置后启动本地服务。",
        ),
        (
            Path("deploy/backend.Dockerfile"),
            "# syntax=docker/dockerfile:1\n\n# 构建锁定依赖的后端镜像。\n",
            "hash",
            "构建锁定依赖的后端镜像。",
        ),
        (
            Path("deploy/knowledge_base/Dockerfile.docling-worker"),
            "# syntax=docker/dockerfile:1\n\n# 构建锁定依赖的资料解析镜像。\n",
            "hash",
            "构建锁定依赖的资料解析镜像。",
        ),
        (
            Path("frontend/check.mjs"),
            "/**\n * 检查前端导出声明和\n * 顶层内部函数。\n */\n",
            "c",
            "检查前端导出声明和顶层内部函数。",
        ),
        (
            Path("deploy/knowledge_base/postgres/init_roles.sql"),
            "-- 离线创建固定 PostgreSQL 角色和数据库。\n\\set ON_ERROR_STOP on\n",
            "sql",
            "离线创建固定 PostgreSQL 角色和数据库。",
        ),
    ),
)
def test_source_header_skips_blank_lines_around_known_prefixes(
    path: Path,
    source: str,
    style: HeaderStyle,
    expected: str,
) -> None:
    """空行与已登记解释器或工具指令可位于真实职责头之前。"""

    assert responsibilities.source_header_responsibility(path, source, style) == expected


def test_source_header_rejects_invalid_batch_and_unknown_style() -> None:
    """批处理正文及未知注释语法不能被误判为职责注释。"""

    with pytest.raises(ValueError, match="批处理首条语义内容不是职责注释"):
        responsibilities.source_header_responsibility(
            Path("start.cmd"),
            "setlocal\n",
            "batch",
        )

    with pytest.raises(ValueError, match="不支持的职责头语法"):
        responsibilities._header_comment_bodies(
            Path("config.unknown"),
            # 负向类型测试：构造 HeaderStyle 联合类型之外的值，验证解析器失败关闭。
            cast(HeaderStyle, "unknown"),
            ("职责说明",),
            0,
        )


def test_source_header_rejects_content_after_block_closing_delimiter() -> None:
    """块注释闭合符后的可执行内容不得与职责头共占一行。"""

    with pytest.raises(ValueError, match="闭合符后不得包含语义内容"):
        responsibilities.source_header_responsibility(
            Path("frontend/start.mjs"),
            "/* 启动前端服务。 */ export {};\n",
            "c",
        )


@pytest.mark.parametrize(
    ("path", "source", "style", "expected"),
    (
        (
            Path("frontend/index.html"),
            "<!doctype html>\n<!--\n  挂载本地验收前端的唯一页面根。\n-->\n<div></div>\n",
            "html",
            "挂载本地验收前端的唯一页面根。",
        ),
        (
            Path("fixtures/example.cmd"),
            "@echo off\nREM 校验锁定工具链后启动本地验收前端。\nsetlocal\n",
            "batch",
            "校验锁定工具链后启动本地验收前端。",
        ),
        (
            Path("frontend/start.mjs"),
            "// 启动本地验收前端。\nexport {};\n",
            "c",
            "启动本地验收前端。",
        ),
    ),
)
def test_source_header_accepts_html_and_batch_preambles(
    path: Path,
    source: str,
    style: HeaderStyle,
    expected: str,
) -> None:
    """HTML doctype 与批处理 echo 前缀可以位于真实职责说明之前。"""

    assert responsibilities.source_header_responsibility(path, source, style) == expected


@pytest.mark.parametrize(
    ("path", "source", "style"),
    (
        (Path("deploy/backend.Dockerfile"), "# syntax=docker/dockerfile:1\nFROM python:3.12\n", "hash"),
        (Path("scripts/validate_local.ps1"), "#Requires -Version 7.4\nparam()\n", "hash"),
        (Path("frontend/start.mjs"), "// @ts-check\nexport {};\n", "c"),
        (Path("frontend/start.mjs"), "// TODO: 补充职责\nexport {};\n", "c"),
        (Path("frontend/start.mjs"), "// TBD\nexport {};\n", "c"),
        (Path("frontend/start.mjs"), "// placeholder\nexport {};\n", "c"),
        (Path("frontend/start.mjs"), "// 占位说明\nexport {};\n", "c"),
        (Path("file_reader.mjs"), "// file_reader.mjs\nexport {};\n", "c"),
        (Path("frontend/index.html"), "<!-- index.html -->\n<div></div>\n", "html"),
        (Path("scripts/check.sh"), "# shellcheck disable=SC2086\ntrue\n", "hash"),
        (Path("deploy/backend.Dockerfile"), "# hadolint ignore=DL3008\nFROM python:3.12\n", "hash"),
        (Path("deploy/docker-compose.yml"), "# yamllint disable rule:line-length\nservices: {}\n", "hash"),
        (
            Path("frontend/start.mjs"),
            "// noinspection JSUnusedLocalSymbols\nexport {};\n", "c",
        ),
        (Path("scripts/check.py"), "# noqa\nvalue = 1\n", "hash"),
        (Path("scripts/check.py"), "# type: ignore[assignment]\nvalue = 1\n", "hash"),
        (Path("scripts/check.py"), "# coding: utf-8\nvalue = 1\n", "hash"),
        (Path("frontend/start.mjs"), "// language=SQL\nexport {};\n", "c"),
        (Path("frontend/src/env.d.ts"), '/// <reference types="vite/client" />\n', "c"),
        (Path("frontend/start.mjs"), "/** @type {string} */\nconst value = '';\n", "c"),
        (Path("frontend/start.mjs"), "/**\n */\nexport {};\n", "c"),
        (Path("deploy/docker-compose.yml"), "services: {}\n# 编排正式服务。\n", "hash"),
        (Path("frontend/index.html"), "<!-- 挂载本地验收前端。\n<div></div>\n", "html"),
    ),
)
def test_source_header_rejects_directives_placeholders_and_late_comments(
    path: Path,
    source: str,
    style: HeaderStyle,
) -> None:
    """工具指令、占位文本、文件名复述、倒装说明与未闭合注释都不能成为职责头。"""

    with pytest.raises(ValueError):
        responsibilities.source_header_responsibility(path, source, style)
