"""登记静态治理无法闭合的 Python 规范动态加载入口。

网络能力门禁按可解析符号拒绝具体调用；角色运行源码闭包则失败关闭地拒绝持有这些入口的整个标准库
module，因为即使延迟回调中的字符串目标也不会出现在静态 import 图中。两种治理消费同一组规范符号，
任何登记变化同时作用于网络能力与角色运行源码闭包。
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

DYNAMIC_IMPORT_SYMBOLS: Final[frozenset[str]] = frozenset(
    {
        "__import__",
        "builtins.__import__",
        "importlib.import_module",
        "importlib.machinery.SourceFileLoader.load_module",
        "importlib.util.spec_from_file_location",
        "pkgutil.resolve_name",
        "runpy.run_module",
    }
)
DYNAMIC_CODE_SYMBOLS: Final[frozenset[str]] = frozenset(
    {"eval", "exec", "builtins.eval", "builtins.exec", "runpy.run_path"}
)
_DYNAMIC_SYMBOLS: Final[frozenset[str]] = DYNAMIC_IMPORT_SYMBOLS | DYNAMIC_CODE_SYMBOLS
DYNAMIC_LOADING_MODULE_ROOTS: Final[frozenset[str]] = frozenset(
    symbol.split(".", 1)[0] for symbol in _DYNAMIC_SYMBOLS if "." in symbol
)
DYNAMIC_LOADING_BUILTIN_NAMES: Final[frozenset[str]] = frozenset(
    {"__builtins__", *(symbol for symbol in _DYNAMIC_SYMBOLS if "." not in symbol)}
)
DYNAMIC_LOADING_DIRECT_NAMES: Final[frozenset[str]] = frozenset(
    symbol for symbol in _DYNAMIC_SYMBOLS if "." not in symbol
)
DYNAMIC_LOADING_FALLBACK_ATTRIBUTES: Final[Mapping[str, str]] = MappingProxyType(
    {
        **{name: name for name in DYNAMIC_LOADING_DIRECT_NAMES},
        "import_module": "importlib.import_module",
    }
)

# 角色源码闭包只承诺覆盖规范 loader 与有限、可静态识别的反射获取路径。这里登记的是能绕过
# 普通 import AST 的能力入口，不笼统禁止业务代码合法使用 getattr、vars 或 sys。
DYNAMIC_LOADING_REFLECTION_SYMBOLS: Final[frozenset[str]] = frozenset(
    {
        "__loader__",
        "__spec__",
        "globals",
        "sys.meta_path",
        "sys.modules",
        "sys.path_hooks",
    }
)
