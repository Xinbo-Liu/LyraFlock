"""生产类型逃逸、检查关闭与测试 ignore 精确代码规则。"""

from __future__ import annotations

from pathlib import Path

import pytest

import scripts.governance.check_type_escape_policy as type_escape_policy
from scripts.governance.check_type_escape_policy import (
    TypeEscapeViolation,
    audit_python_source,
    audit_repository,
)


def _codes(source: str) -> tuple[str, ...]:
    """返回合成生产模块触发的稳定规则编号。

    参数:
        source（str）表示交给文档或类型策略审计器的合成 Python 源码。

    返回:
        tuple[str, ...]: 返回合成生产模块触发的稳定规则编号。
    """

    return tuple(
        violation.code
        for violation in audit_python_source(Path("src/app/sample.py"), source)
    )


def _test_codes(source: str) -> tuple[str, ...]:
    """返回合成测试模块触发的稳定规则编号。

    参数:
        source（str）表示交给文档或类型策略审计器的合成 Python 源码。

    返回:
        tuple[str, ...]: 返回合成测试模块触发的稳定规则编号。
    """

    return tuple(
        violation.code
        for violation in audit_python_source(Path("tests/test_sample.py"), source)
    )


def test_audit_rejects_direct_cast_imports_including_alias_and_star() -> None:
    """直接、别名和通配导入均不得把静态强转带入生产模块。"""

    assert _codes("from typing import cast as narrow\nvalue = narrow(str, object())\n") == (
        "TYP001",
    )
    assert _codes("from typing_extensions import *\n") == ("TYP001",)


def test_audit_rejects_module_qualified_cast_calls() -> None:
    """typing 与 typing_extensions 的模块别名调用不能绕过门禁。"""

    source = "\n".join(
        (
            "import typing as standard_types",
            "import typing_extensions as extension_types",
            "first = standard_types.cast(str, object())",
            "second = extension_types.cast(int, object())",
            "",
        )
    )

    assert _codes(source) == ("TYP001", "TYP001")


def test_audit_rejects_bare_and_coded_type_ignores() -> None:
    """裸 ignore 与带错误码 ignore 都属于生产类型逃逸。"""

    violations = audit_python_source(
        Path("src/app/sample.py"),
        "first = object()  # type: ignore\nsecond = object()  # type: ignore[arg-type]\n",
    )

    assert tuple(violation.code for violation in violations) == ("TYP002", "TYP002")
    assert violations[0].line == 1
    assert violations[1].line == 2
    assert "type: ignore[arg-type]" in violations[1].message


def test_audit_accepts_runtime_narrowing_and_protocols() -> None:
    """运行时校验和 Protocol 可表达真实约束，无需静态逃逸。"""

    source = "\n".join(
        (
            "from typing import Protocol",
            "class Named(Protocol):",
            "    name: str",
            "def require_text(value: object) -> str:",
            "    if not isinstance(value, str):",
            "        raise TypeError",
            "    return value",
            "",
        )
    )

    assert _codes(source) == ()


@pytest.mark.parametrize(
    ("comment", "expected_codes"),
    (
        ("# mypy: ignore-errors", ("TYP006",)),
        ("# mypy: disable-error-code=assignment", ("TYP006",)),
        ("# mypy: ignore_errors=True", ("TYP006",)),
        ("# mypy: disallow-untyped-defs=True, disable_error_code=assignment", ("TYP006",)),
        ("# mypy: ignore-errors=False", ()),
        ("# mypy: ignore-errors=True\n# mypy: ignore-errors=False", ()),
        ("# mypy: disable-error-code=assignment\n# mypy: enable-error-code=assignment", ()),
    ),
)
def test_audit_uses_mypy_option_values(comment: str, expected_codes: tuple[str, ...]) -> None:
    """原生多选项及下划线写法按最终生效值判断，覆盖关闭选项或重新启用错误码可正常接受。"""

    assert _codes(f"{comment}\nvalue = 1\n") == expected_codes
    assert _test_codes(f"{comment}\nvalue = 1\n") == expected_codes


def test_audit_rejects_no_type_check_import_and_decorator_forms() -> None:
    """直接导入和 typing 模块属性形式都不能关闭定义的类型检查。"""

    assert _codes("from typing import no_type_check\n") == ("TYP007",)
    assert _codes("import typing\n@typing.no_type_check\ndef f(value):\n    return value\n") == (
        "TYP007",
    )
    assert _codes("validator.no_type_check()\n") == ()


def test_audit_ignores_suppression_examples_inside_strings() -> None:
    """规则样本字符串不是解释器注释，不得制造误报。"""

    source = (
        'sample = "# mypy: ignore-errors\\n# noqa\\n# pragma: no cover"\n'
        'block = """\n# mypy: ignore-errors\n"""\n'
    )

    assert _codes(source) == ()
    assert _test_codes(source) == ()


def test_audit_reports_unparseable_source_without_echoing_content() -> None:
    """语法损坏必须稳定失败，并只报告位置与规则而不回显源码。"""

    violations = audit_python_source(Path("src/app/broken.py"), "def broken(:\n")

    assert len(violations) == 1
    assert violations[0].line == 1
    assert violations[0].code == "TYP000"
    assert "def broken" not in violations[0].render()


def test_test_ignore_requires_exact_nonempty_error_code() -> None:
    """测试 ignore 不能使用裸标记、空代码或附带自由文本的模糊代码。"""

    assert _test_codes(
        "value = None  # type: ignore\n"
    ) == ("TYP003",)
    assert _test_codes(
        "value = None  # type: ignore[]\n"
    ) == ("TYP003",)
    assert _test_codes(
        "value = None  # type: ignore[arg-type] temporary\n"
    ) == ("TYP003",)
    assert _test_codes("value = None  # type: ignore[arg-type, assignment]\n") == ()


def test_repository_governs_test_casts_and_ignores(
    tmp_path: Path,
) -> None:
    """生产禁止静态逃逸；测试 cast 与精确 ignore 不依赖注释格式。"""

    production_path = tmp_path / "src" / "app" / "service.py"
    production_path.parent.mkdir(parents=True)
    production_path.write_text("value = object()  # type: ignore[arg-type]\n", encoding="utf-8")
    test_path = tmp_path / "tests" / "test_service.py"
    test_path.parent.mkdir(parents=True)
    test_path.write_text(
        "from typing import cast\n"
        "value = cast(str, object())\n"
        "invalid = None  # type: ignore[arg-type]\n",
        encoding="utf-8",
    )

    violations = audit_repository(
        tmp_path,
        candidate_files=(Path("src/app/service.py"), Path("tests/test_service.py")),
    )

    assert len(violations) == 1
    assert violations[0].path == Path("src/app/service.py")
    assert violations[0].code == "TYP002"


def test_repository_rejects_python_suffixed_directories(tmp_path: Path) -> None:
    """候选清单中的同名目录必须失败关闭，不能被静默当成缺失源码。"""

    directory = tmp_path / "tests" / "fixtures.py"
    directory.mkdir(parents=True)

    with pytest.raises(ValueError, match="候选不是普通文件"):
        audit_repository(
            tmp_path,
            candidate_files=(Path("tests/fixtures.py"),),
        )


def test_repository_rejects_candidate_escape(tmp_path: Path) -> None:
    """注入候选不能用点段逃逸仓库根或伪装成测试路径。"""

    with pytest.raises(ValueError, match="候选路径不安全"):
        audit_repository(
            tmp_path,
            candidate_files=(Path("tests/../../outside.py"),),
        )


def test_repository_excludes_only_generated_python_from_handwritten_policy(
    tmp_path: Path,
) -> None:
    """派生文件按分类排除，手写代码即使位于文档目录也必须审计。"""

    generated = tmp_path / "src" / "agent_contracts" / "release_identity.py"
    frozen = tmp_path / "docs" / "examples" / "invalid_fixture.py"
    handwritten = tmp_path / "src" / "app" / "service.py"
    for path in (generated, frozen, handwritten):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "from typing import cast\nvalue = cast(str, object())\n",
            encoding="utf-8",
        )

    violations = audit_repository(
        tmp_path,
        candidate_files=(
            Path("src/agent_contracts/release_identity.py"),
            frozen.relative_to(tmp_path),
            Path("src/app/service.py"),
        ),
    )

    assert {violation.path for violation in violations} == {Path("src/app/service.py"), frozen.relative_to(tmp_path)}


def test_main_reports_each_violation_and_returns_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CLI 失败路径必须逐项输出稳定诊断并返回非零状态。"""

    violations = (
        TypeEscapeViolation(Path("src/app/first.py"), 2, "TYP001", "禁止静态强转"),
        TypeEscapeViolation(Path("tests/test_second.py"), 4, "TYP003", "缺少精确错误码"),
    )
    failures: list[str] = []
    passes: list[str] = []
    monkeypatch.setattr(type_escape_policy, "audit_repository", lambda: violations)
    monkeypatch.setattr(type_escape_policy, "print_fail", failures.append)
    monkeypatch.setattr(type_escape_policy, "print_pass", passes.append)

    assert type_escape_policy.main() == 1
    assert failures == [violation.render() for violation in violations]
    assert passes == []


def test_main_reports_success_and_returns_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    """CLI 成功路径只能输出一次通过信息并返回零状态。"""

    failures: list[str] = []
    passes: list[str] = []
    monkeypatch.setattr(type_escape_policy, "audit_repository", lambda: ())
    monkeypatch.setattr(type_escape_policy, "print_fail", failures.append)
    monkeypatch.setattr(type_escape_policy, "print_pass", passes.append)

    assert type_escape_policy.main() == 0
    assert failures == []
    assert passes == ["Python 静态检查逃逸与测试精确例外门禁通过"]
