"""解析宿主 Python 导入关系，生成应用入口和标准库的确定性归档。"""

from __future__ import annotations

import ast
import io
import marshal
import stat
import sys
import zipfile
from collections.abc import Iterable, Iterator, Sequence
from functools import lru_cache
from importlib.util import MAGIC_NUMBER, resolve_name, source_hash
from pathlib import Path
from typing import Final

from scripts.common.candidate_wheel import read_stable_bytes

_HOST_SOURCE_BOOTSTRAP: Final[bytes] = b'''import sys
import posix
import _frozen_importlib_external

# /dev/null cannot contain a source cache; this also covers imports before __main__.
_null = posix.lstat("/dev/null")
if (not sys.flags.isolated or not sys.flags.no_site or not sys.flags.dont_write_bytecode
        or sys.pycache_prefix != "/dev/null" or _null.st_mode & 0o170000 != 0o020000
        or (posix.major(_null.st_rdev), posix.minor(_null.st_rdev)) != (1, 3)):
    raise SystemExit(78)

def _reject_sourceless_bytecode(self, fullname):
    sys.stderr.write("host_python_sourceless_bytecode_forbidden\\n")
    raise SystemExit(78)

_frozen_importlib_external.SourcelessFileLoader.get_code = _reject_sourceless_bytecode
del _null
'''

type _ImportPlanV1 = tuple[tuple[tuple[str, ...], tuple[str, ...]], ...]


def python_module_members_v1(module_path: str) -> tuple[str, str]:
    """按解释器导入顺序给出归档相对路径对应的包入口和单文件模块。"""
    return module_path + "/__init__.py", module_path + ".py"


def build_host_zipapp_archive_v1(main_source: bytes, members: Iterable[tuple[str, bytes]]) -> bytes:
    """把固定启动检查、入口源码与排序后的成员写入同一可复现 ZIP。"""
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        _write_member_v1(archive, "__main__.py", _HOST_SOURCE_BOOTSTRAP + main_source)
        for name, payload in sorted(members):
            _write_member_v1(archive, name, payload)
    return output.getvalue()


def build_host_python_archive_v1(
    runtime_root: Path, files: Sequence[tuple[Path, Path, int]], helpers: Sequence[bytes],
) -> bytes:
    """复用安装清单与两个入口的导入关系，不执行候选源码、不复制缓存或扩展。

    包的全部源码和资源保留在同一归档，避免 ZIP 包的 ``__path__`` 遮蔽未预编译子模块。
    仅编译入口可达模块和解释器启动必需的编码包；其余源码按原导入语义使用。
    """
    stdlib = runtime_root / "lib/python3.12"
    inventory = {
        source.relative_to(stdlib).as_posix(): source
        for source, _target, _mode in files
        if source.is_relative_to(stdlib)
    }
    available = {
        name for name in inventory
        if name.endswith(".py") and name.partition("/")[0].removesuffix(".py") in sys.stdlib_module_names
    }
    snapshots: dict[str, bytes] = {}

    def read(name: str) -> bytes:
        if name not in snapshots:
            snapshots[name] = read_stable_bytes(inventory[name], allow_empty=True)
        return snapshots[name]

    pending: list[tuple[str, bytes]] = []
    for helper in helpers:
        with zipfile.ZipFile(io.BytesIO(helper)) as archive:
            pending.extend((name, archive.read(name)) for name in archive.namelist() if name.endswith(".py"))
    selected = {name for name in available if name.startswith("encodings/")}
    pending.extend((name, read(name)) for name in sorted(selected))
    while pending:
        name, raw = pending.pop()
        module = name.removesuffix("/__init__.py").removesuffix(".py").replace("/", ".")
        for required, optional in source_import_plan_v1(module, name, raw):
            for imported in (*required, *optional):
                parts = imported.split(".")
                for length in range(1, len(parts) + 1):
                    path = "/".join(parts[:length])
                    found = next((candidate for candidate in python_module_members_v1(path)
                                  if candidate in available), None)
                    if found is not None and found not in selected:
                        selected.add(found)
                        pending.append((found, read(found)))
    packages = {name.partition("/")[0] for name in selected if "/" in name}
    members = selected | {name for name in inventory if name.partition("/")[0] in packages}
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        for name in sorted(members):
            if name.endswith(".pyc") or "__pycache__" in Path(name).parts:
                continue
            if name.endswith(".so"):
                raise ValueError("host_python_package_extension_outside_lib_dynload")
            if name in selected:
                _write_member_v1(archive, name, read(name), bytecode_compression=zipfile.ZIP_STORED)
            else:
                _write_archive_bytes_v1(archive, name, read(name))
    return output.getvalue()


@lru_cache(maxsize=512)
def source_import_plan_v1(module: str, relative: str, raw: bytes) -> _ImportPlanV1:
    """按模块名、归档路径和完整源码有限复用不可变导入计划，不保留读取器或依赖存在性裁决。"""
    package = module if relative.endswith("/__init__.py") else module.rpartition(".")[0]
    imports: list[tuple[tuple[str, ...], tuple[str, ...]]] = []
    for statement in _loading_imports_v1(ast.parse(raw, filename=relative).body):
        if isinstance(statement, ast.Import):
            imports.append((tuple(alias.name for alias in statement.names), ()))
        else:
            base = resolve_name("." * statement.level + (statement.module or ""), package)
            imports.append(((base,), tuple(base + "." + alias.name for alias in statement.names
                                          if alias.name != "*")))
    return tuple(imports)


def _loading_imports_v1(statements: Iterable[ast.AST]) -> Iterator[ast.Import | ast.ImportFrom]:
    """保序扫描模块及延迟定义；类型声明和脚本专用分支不参与模块导入闭包。"""
    pending = list(reversed(tuple(statements)))
    while pending:
        statement = pending.pop()
        if isinstance(statement, ast.expr | ast.pattern):
            continue
        if isinstance(statement, ast.If):
            match statement.test:
                case (
                    ast.Name(id="TYPE_CHECKING") | ast.Attribute(attr="TYPE_CHECKING")
                    | ast.Compare(left=ast.Name(id="__name__"), ops=[ast.Eq()],
                                  comparators=[ast.Constant(value="__main__")])
                ):
                    pending.extend(reversed(statement.orelse))
                    continue
        if isinstance(statement, ast.Import | ast.ImportFrom):
            yield statement
        else:
            # 反向压栈保持源码顺序，仍沿全部容器字段覆盖 except、match case 等非语句节点。
            pending.extend(reversed(tuple(ast.iter_child_nodes(statement))))


def _write_member_v1(
    archive: zipfile.ZipFile, name: str, payload: bytes, *, bytecode_compression: int = zipfile.ZIP_DEFLATED,
) -> None:
    """源码与同源字节码均由制品摘要认证；导入时无需再次解压源码计算缓存哈希。"""

    _write_archive_bytes_v1(archive, name, payload)
    if name.endswith(".py"):
        code = compile(payload, name, "exec", dont_inherit=True, optimize=0)
        # PEP 552 的 unchecked-hash 仅省去重复源哈希，载荷信任仍来自整个受保护制品。
        bytecode = MAGIC_NUMBER + (1).to_bytes(4, "little") + source_hash(payload) + marshal.dumps(code)
        _write_archive_bytes_v1(archive, name + "c", bytecode, compression=bytecode_compression)


def _write_archive_bytes_v1(
    archive: zipfile.ZipFile, name: str, payload: bytes, *, compression: int = zipfile.ZIP_DEFLATED,
) -> None:
    """用固定时间、Unix 普通文件类型和 0644 权限写入精确成员字节。"""

    info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
    info.create_system = 3
    info.compress_type = compression
    info.external_attr = (stat.S_IFREG | 0o644) << 16
    archive.writestr(info, payload, compress_type=compression, compresslevel=9)
