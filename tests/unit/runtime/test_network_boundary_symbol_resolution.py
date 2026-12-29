"""仓库符号解析的前缀遮蔽、重导出和索引遍历成本回归。"""

import ast
from collections.abc import Iterator
from pathlib import Path

import pytest

from scripts.governance import check_network_client_boundary as boundary

_Bindings = dict[str, dict[str, set[str]]]


class _LookupOnlyBindings(dict[str, dict[str, set[str]]]):
    """允许按键查找，禁止为一次符号解析枚举整个仓库索引。"""

    def __iter__(self) -> Iterator[str]:
        """将全索引遍历转换为稳定失败，不使用机器相关的耗时断言。"""
        raise AssertionError("符号解析不得遍历全仓模块索引")


def _index(bindings: _Bindings) -> boundary._RepositorySymbolIndex:
    """用实际 import 声明构造指定模块的符号绑定。"""
    return _source_index({
        module: "\n".join(f"import {target} as {name}" for name, targets in names.items() for target in sorted(targets))
        for module, names in bindings.items()
    })


@pytest.mark.parametrize(
    ("bindings", "symbol_path", "expected"),
    [
        pytest.param({}, "external.client", {"external.client"}, id="unknown-symbol"),
        pytest.param(
            {"package": {"client": {"httpx.Client"}}},
            "package.client.send",
            {"httpx.Client.send"},
            id="suffix-preserved",
        ),
        pytest.param(
            {"package": {"bridge": {"httpx"}}, "package.bridge": {"run": {"subprocess.run"}}},
            "package.bridge.run",
            {"subprocess.run"},
            id="longest-module-first",
        ),
        pytest.param(
            {"package": {"bridge": {"httpx"}}, "package.bridge": {}},
            "package.bridge.run",
            {"package.bridge.run"},
            id="present-empty-module-shadows-shorter",
        ),
        pytest.param(
            {"package": {"bridge": {"httpx"}}, "package.bridge": {"other": {"socket.socket"}}},
            "package.bridge.run",
            {"package.bridge.run"},
            id="missing-member-shadows-shorter",
        ),
        pytest.param(
            {"package": {"bridge": {"httpx"}}},
            "package.bridge.run",
            {"httpx.run"},
            id="absent-longer-module-falls-back",
        ),
        pytest.param(
            {"package": {"run": {"subprocess.run"}}},
            "package_extra.run",
            {"package_extra.run"},
            id="dot-boundary-required",
        ),
        pytest.param(
            {"package.bridge": {"run": {"subprocess.run"}}},
            "package.bridge",
            {"package.bridge"},
            id="exact-module-is-not-member",
        ),
        pytest.param(
            {"left": {"entry": {"right.entry"}}, "right": {"entry": {"left.entry"}}},
            "left.entry",
            {"left.entry"},
            id="cycle-retains-origin",
        ),
        pytest.param(
            {"left": {"entry": {"right.entry", "httpx.Client"}}, "right": {"entry": {"left.entry"}}},
            "left.entry",
            {"left.entry", "httpx.Client"},
            id="cycle-does-not-hide-other-target",
        ),
        pytest.param(
            {"source": {"entry": {"left.entry", "right.entry"}},
             "left": {"entry": {"right.entry", "httpx.Client"}}, "right": {"entry": {"left.entry"}}},
            "source.entry",
            {"left.entry", "right.entry", "httpx.Client"},
            id="cycle-retains-each-entry-path",
        ),
        pytest.param(
            {"package": {"entry": {"httpx.Client"}}},
            "package.entry.",
            {"httpx.Client."},
            id="trailing-separator-preserved",
        ),
    ],
)
def test_symbol_resolution_preserves_precedence_and_cycles(
    bindings: _Bindings,
    symbol_path: str,
    expected: set[str],
) -> None:
    """保持原解析器的最长前缀、路径后缀、候选并集及逐链循环语义。"""
    assert _index(bindings).resolve(symbol_path) == frozenset(expected)


def _source_index(modules: dict[str, str]) -> boundary._RepositorySymbolIndex:
    """从实际导入语句建立完整符号索引，用于核对跨模块路径改写。"""

    sources = []
    for module_name, statement in modules.items():
        path = Path(*module_name.split(".")).with_suffix(".py")
        tree = ast.parse(statement)
        sources.append(boundary._ParsedSource(
            path, path, module_name, module_name.rpartition(".")[0], tree,
        ))
    return boundary._RepositorySymbolIndex(sources)


@pytest.mark.parametrize("modules", (
    {"source": "import source.entry.more as entry"},
    {"source": "import bridge.entry.more as entry", "bridge": "import source.entry as entry"},
))
def test_reexport_rejects_provably_growing_cycles(modules: dict[str, str]) -> None:
    """完整路径虽不重复，但同一后缀可被无限延长时必须明确拒绝。"""

    with pytest.raises(ValueError, match="仓库重导出路径循环增长"):
        _source_index(modules).resolve("source.entry")


def test_reexport_keeps_finite_growth_and_shrinking_paths() -> None:
    """更长模块前缀仍可接管有限增长路径，缩短后缀也不能被视为增长环。"""

    growing = _source_index({
        "source": "import source.entry.more as entry",
        "source.entry.more.more": "import external.client as more",
    })
    assert growing.resolve("source.entry") == frozenset({"external.client"})

    shrinking = _source_index({"source": "import source as entry"})
    assert shrinking.resolve("source.entry.entry.entry") == frozenset({"source"})


def test_reexport_long_finite_chain_uses_no_python_recursion() -> None:
    """静态重导出链的长度不受 Python 调用栈深度影响。"""

    modules = {f"module_{number}": f"import module_{number + 1}.entry as entry" for number in range(1200)}
    modules["module_1200"] = "import external.client as entry"
    assert _source_index(modules).resolve("module_0.entry") == frozenset({"external.client"})


def test_symbol_resolution_does_not_enumerate_repository() -> None:
    """汇合路径只展开共享节点一次；解析仍不枚举整个仓库索引。"""
    index = _index({
        "source": {"entry": {"left.entry", "right.entry"}},
        "left": {"entry": {"bridge.entry"}},
        "right": {"entry": {"bridge.entry"}},
        "bridge": {"entry": {"subprocess.run"}},
        "unrelated.module": {"entry": {"httpx.Client"}},
    })
    expansions = 0

    class CountedTargets(set[str]):
        """记录共享节点的实际展开次数，不改变候选目标。"""

        def __iter__(self) -> Iterator[str]:
            """遍历共享目标时累计一次，不使用机器相关的耗时断言。"""
            nonlocal expansions
            expansions += 1
            return super().__iter__()

    index._module_bindings["bridge"]["entry"] = CountedTargets(index._module_bindings["bridge"]["entry"])
    index._module_bindings = _LookupOnlyBindings(index._module_bindings)
    assert index.resolve("source.entry") == frozenset({"subprocess.run"})
    assert expansions == 1


def test_symbol_resolution_has_no_cross_index_cache() -> None:
    """相同入口在不同检查索引中使用各自绑定，不共享解析结果。"""
    first = _index({"source": {"entry": {"subprocess.run"}}})
    second = _index({"source": {"entry": {"httpx.Client"}}})
    assert first.resolve("source.entry") == frozenset({"subprocess.run"})
    assert second.resolve("source.entry") == frozenset({"httpx.Client"})
    assert first.resolve("source.entry") == frozenset({"subprocess.run"})


def test_symbol_resolution_reuses_results_within_one_source_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同一源码快照内的重复符号不再次展开，重新扫描仍建立独立索引。"""

    index = _index({
        "source": {"entry": {"bridge.entry"}},
        "bridge": {"entry": {"subprocess.run"}},
    })
    real_resolve = boundary._RepositorySymbolIndex._resolve
    calls = 0

    def recording_resolve(
        self: boundary._RepositorySymbolIndex,
        symbol_path: str,
    ) -> set[str]:
        nonlocal calls
        calls += 1
        return real_resolve(self, symbol_path)

    monkeypatch.setattr(boundary._RepositorySymbolIndex, "_resolve", recording_resolve)

    expected = frozenset({"subprocess.run"})
    assert index.resolve("source.entry") == expected
    assert calls == 1
    assert index.resolve("source.entry") == expected
    assert calls == 1
    assert _index({}).resolve("source.entry") == frozenset({"source.entry"})
    assert calls == 2
