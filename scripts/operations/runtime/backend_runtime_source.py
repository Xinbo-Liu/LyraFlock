"""按运行入口的 Python import 闭包生成角色镜像所需的最小 ``scripts`` 源码树。

运行镜像中的诊断与业务闭环入口不是应用启动依赖，不能依靠 Dockerfile 手工同步其传递依赖。本模块读取
字段闭合的 staging 根合同，使用 Python AST 递归解析仓库内 ``scripts`` 依赖，并把根模块、依赖及各级 package
``__init__.py`` 发布到一个全新目录。Docker builder 可以读取完整源码，但 runtime stage 只复制该闭包。
调用方须在闭包解析至发布结束期间保持源码根只读；单文件的稳定消费不代表整棵源码树的原子快照。

本模块不导入应用、网络客户端或部署配置，不执行目标入口，也不读取环境变量。规范的 importlib、
pkgutil、runpy 与 builtin 动态加载入口不属于允许的运行入口合同；入口闭包若持有这些能力，或引用无法
静态解析的 ``scripts`` 模块，会失败关闭。
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import shutil
import stat
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Literal, overload

from agent_contracts.deployment.runtime_modules import (
    RUNTIME_SCRIPTS_DIRECTORY_MODE,
    RUNTIME_SCRIPTS_FILE_MODE,
    RuntimeModuleContract,
    is_canonical_runtime_module_name,
    parse_runtime_module_contract_json,
)
from scripts.common.file_identity import is_filesystem_link_or_reparse_point
from scripts.common.python_dynamic_loading import (
    DYNAMIC_CODE_SYMBOLS,
    DYNAMIC_IMPORT_SYMBOLS,
    DYNAMIC_LOADING_BUILTIN_NAMES,
    DYNAMIC_LOADING_MODULE_ROOTS,
    DYNAMIC_LOADING_REFLECTION_SYMBOLS,
)
from scripts.common.python_layout import repository_layout_declarations
from scripts.common.stable_file_input import StableFileInputError, StableFileReader, consume_stable_regular_file


class BackendRuntimeSourceError(RuntimeError):
    """表示运行入口合同、import 闭包或源码发布边界不成立。"""


def load_backend_runtime_source_contract(path: Path) -> RuntimeModuleContract:
    """读取字段闭合、无重复键的当前运行模块入口合同。

    参数:
        path（Path）表示 UTF-8 JSON 合同文件；必须是可读取的普通文件且不得是符号链接。

    返回:
        RuntimeModuleContract: 已验证版本和入口引用的不可变合同。

    异常:
        BackendRuntimeSourceError: 文件身份、JSON、字段闭集、版本、重复项或模块引用非法时抛出。

    安全:
        合同只允许 ``scripts.<module>`` 绝对引用，不接受路径、通配符或调用方环境插值。
    """

    try:
        metadata = path.lstat()
        if not stat.S_ISREG(metadata.st_mode) or path.is_symlink():
            raise BackendRuntimeSourceError("backend runtime 入口合同必须是普通文件")
        return parse_runtime_module_contract_json(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise BackendRuntimeSourceError(f"无法读取 backend runtime 入口合同: {exc}") from exc
    except (OSError, UnicodeError) as exc:
        raise BackendRuntimeSourceError("无法读取 backend runtime 入口合同") from exc


def resolve_backend_runtime_source_files(
    repository_root: Path,
    contract: RuntimeModuleContract,
) -> tuple[Path, ...]:
    """递归解析入口可达的仓库 ``scripts`` 源码及 package 文件。

    参数:
        repository_root（Path）表示包含 ``scripts`` 的真实仓库根目录。
        contract（RuntimeModuleContract）表示当前可执行入口与源码闭包根合同。

    返回:
        tuple[Path, ...]: 按 POSIX 相对路径排序的源码文件；每项均相对仓库根且包含所需
        ``__init__.py``。

    异常:
        BackendRuntimeSourceError: 仓库根、入口、语法、相对 import、模块唯一性或无链接边界非法时抛出。

    边界:
        只复制 ``scripts`` 内依赖；布局声明中的 wheel 包由安装制品提供。其他仓库 distribution
        不得进入运行闭包。声明解析不要求构建上下文包含开发工具或完整部署源码。
    """

    root = _validated_repository_root(repository_root)
    try:
        distributions = {
            package.import_name: package.distribution
            for package in repository_layout_declarations(root / "pyproject.toml", repository_root=root)
        }
    except ValueError as exc:
        raise BackendRuntimeSourceError(f"backend runtime 仓库布局声明非法: {exc}") from exc
    pending = list(contract.entry_modules)
    visited_modules: set[str] = set()
    files: set[Path] = set()
    while pending:
        module = pending.pop()
        if module in visited_modules:
            continue
        source = _resolve_module_file(root, module, required=True)
        visited_modules.add(module)
        relative_source = source.relative_to(root)
        files.add(relative_source)
        pending.extend(
            initializer
            for initializer in _package_initializer_modules(root, relative_source)
            if initializer not in visited_modules
        )
        pending.extend(
            dependency
            for dependency in _script_dependencies(root, module, source, distributions=distributions)
            if dependency not in visited_modules
        )
    return tuple(sorted(files, key=lambda path: path.as_posix()))


def stage_backend_runtime_sources(
    repository_root: Path,
    contract_path: Path,
    output_root: Path,
) -> tuple[Path, ...]:
    """把已解析闭包复制到全新输出根并发布内容摘要清单。

    参数:
        repository_root（Path）表示在闭包解析至发布结束期间保持只读的源码根。
        contract_path（Path）表示入口合同文件。
        output_root（Path）表示必须尚不存在的输出目录。

    返回:
        tuple[Path, ...]: 已复制的仓库相对源码路径，与生成清单顺序一致。

    异常:
        BackendRuntimeSourceError: 输出已存在、路径越界、源读取期间身份漂移或复制失败时抛出。

    副作用:
        创建输出目录、源码父目录、文件和 ``manifest.json``。源文件只读；任一步失败会尝试清除当前调用创建的
        输出，禁止覆盖或合并既有目录。
    """

    root = _validated_repository_root(repository_root)
    contract_file = _validated_file_below(root, contract_path, label="backend runtime 入口合同")
    contract = load_backend_runtime_source_contract(contract_file)
    sources = resolve_backend_runtime_source_files(root, contract)
    lexical_output = Path(os.path.abspath(output_root))
    if lexical_output.exists() or lexical_output.is_symlink():
        raise BackendRuntimeSourceError("backend runtime 输出目录必须尚不存在")
    manifest_entries: list[dict[str, str]] = []
    created_output_identity: os.stat_result | None = None
    try:
        # 早期 exists 只提供清晰诊断；真正的清理所有权从本次 mkdir 成功并冻结目录身份后才成立。
        lexical_output.mkdir(parents=True, mode=RUNTIME_SCRIPTS_DIRECTORY_MODE)
        created_output_identity = lexical_output.lstat()
        if not stat.S_ISDIR(created_output_identity.st_mode):
            raise BackendRuntimeSourceError("backend runtime 输出创建后不是目录")
        _normalize_owned_stage_directory_modes(lexical_output, lexical_output)
        for relative in sources:
            source = _validated_file_below(root, root / relative, label="backend runtime 源码")
            destination = lexical_output / relative
            destination.parent.mkdir(
                parents=True,
                exist_ok=True,
                mode=RUNTIME_SCRIPTS_DIRECTORY_MODE,
            )
            _normalize_owned_stage_directory_modes(lexical_output, destination.parent)
            source_digest = _copy_runtime_source(source, destination)
            destination.chmod(RUNTIME_SCRIPTS_FILE_MODE)
            manifest_entries.append(
                {
                    "path": relative.relative_to("scripts").as_posix(),
                    "sha256": source_digest,
                }
            )
        manifest = {
            "version": contract.version,
            "staging_modules": list(contract.entry_modules),
            "files": manifest_entries,
        }
        (lexical_output / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n",
            encoding="utf-8",
        )
        (lexical_output / "manifest.json").chmod(RUNTIME_SCRIPTS_FILE_MODE)
    except (OSError, StableFileInputError, BackendRuntimeSourceError) as exc:
        _remove_owned_stage_output(
            lexical_output,
            created_identity=created_output_identity,
        )
        if isinstance(exc, BackendRuntimeSourceError):
            raise
        raise BackendRuntimeSourceError("无法发布 backend runtime 源码闭包") from exc
    return sources


def _copy_runtime_source(source: Path, destination: Path) -> str:
    """从稳定源句柄分块复制到新文件，返回同次写入字节的 SHA-256。

    读取限额绑定开始时的文件大小，空 package 文件使用最小正预算。固定块读取不积存完整源码；
    读取后的身份复核失败时，由调用方清除本次输出。
    """

    def copy(reader: StableFileReader) -> str:
        digest = hashlib.sha256()
        with destination.open("xb") as writer:
            while block := reader.read(1024 * 1024):
                writer.write(block)
                digest.update(block)
        return digest.hexdigest()

    return consume_stable_regular_file(
        source,
        max_bytes=max(1, source.lstat().st_size),
        allow_empty=True,
        consumer=copy,
    )


def _normalize_owned_stage_directory_modes(output: Path, directory: Path) -> None:
    """把本次输出内从根到目标的所有目录显式规范为 ``0755``。

    ``mkdir(mode=...)`` 仍会受进程 umask 影响，不能作为镜像 COPY 权限合同的证据。调用方只传入
    本次新建且身份受保护的输出树；每一级在 chmod 前重新拒绝链接或非目录对象。
    """

    try:
        relative = directory.relative_to(output)
    except ValueError as exc:
        raise BackendRuntimeSourceError("backend runtime 输出目录越过本次发布根") from exc
    current = output
    candidates = [current]
    for part in relative.parts:
        current /= part
        candidates.append(current)
    for candidate in candidates:
        metadata = candidate.lstat()
        if (
            not stat.S_ISDIR(metadata.st_mode)
            or is_filesystem_link_or_reparse_point(candidate)
        ):
            raise BackendRuntimeSourceError("backend runtime 输出目录身份非法")
        candidate.chmod(RUNTIME_SCRIPTS_DIRECTORY_MODE)


def _remove_owned_stage_output(
    output: Path,
    *,
    created_identity: os.stat_result | None,
) -> None:
    """仅在最终路径仍指向本次创建目录时清理失败的源码闭包。

    参数:
        output（Path）表示本次调用请求创建的最终输出目录。
        created_identity（os.stat_result | None）表示本次 ``mkdir`` 成功后冻结的目录身份；空值证明
            本调用从未取得输出所有权。

    安全:
        ``exists`` 与 ``mkdir`` 之间可能由竞争者创建目录；本调用未成功创建时不得删除该目录。创建后
        路径若被替换也保留现场，避免按旧路径名递归删除另一文件系统对象。
    """

    if created_identity is None:
        return
    try:
        current = output.lstat()
    except OSError:
        return
    if (
        not stat.S_ISDIR(current.st_mode)
        or not os.path.samestat(created_identity, current)
    ):
        return
    shutil.rmtree(output, ignore_errors=True)


def _script_dependencies(
    repository_root: Path,
    module: str,
    source: Path,
    *,
    distributions: Mapping[str, str],
) -> tuple[str, ...]:
    """解析一个源码文件直接引用的仓库 ``scripts`` 模块。

    参数:
        repository_root（Path）表示已验证且不可经链接绕行的仓库根。
        module（str）表示 ``source`` 对应的绝对 Python 模块名。
        source（Path）表示待解析的 UTF-8 Python 普通文件。

    返回:
        tuple[str, ...]: 已确认存在的直接 ``scripts`` 依赖，按模块名稳定排序并去重。

    异常:
        BackendRuntimeSourceError: 源码不可读取、语法非法，或引用了非法、歧义、缺失模块时抛出。
    """

    try:
        tree = ast.parse(source.read_text(encoding="utf-8"), filename=source.as_posix())
    except (OSError, UnicodeError, SyntaxError) as exc:
        raise BackendRuntimeSourceError("backend runtime 源码无法解析") from exc
    is_package = source.name == "__init__.py"
    package_parts = module.split(".") if is_package else module.split(".")[:-1]
    dependencies: set[str] = set()

    def require_allowed_import(import_name: str) -> bool:
        """识别 scripts 依赖并拒绝布局声明中的其他非 wheel 包。"""

        root_name = import_name.split(".", 1)[0]
        if root_name == "scripts":
            return True
        distribution = distributions.get(root_name)
        if distribution is not None and distribution != "wheel":
            raise BackendRuntimeSourceError(
                f"backend runtime 模块 {module} 引用了越界仓库包 {root_name} ({distribution})"
            )
        return False

    for node in _static_imports(tree, module=module):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if require_allowed_import(alias.name):
                    _resolve_module_file(repository_root, alias.name, required=True)
                    dependencies.add(alias.name)
        else:
            base = _import_from_base(module, package_parts, node)
            if not base or not require_allowed_import(base):
                continue
            _resolve_module_file(repository_root, base, required=True)
            dependencies.add(base)
            for alias in node.names:
                if alias.name == "*":
                    continue
                candidate = f"{base}.{alias.name}"
                if _resolve_module_file(repository_root, candidate, required=False) is not None:
                    dependencies.add(candidate)
    return tuple(sorted(dependencies))


def _static_imports(tree: ast.AST, *, module: str) -> tuple[ast.Import | ast.ImportFrom, ...]:
    """收集导入声明并核对整份源码。先建立全部导入别名，使声明顺序不影响动态加载判定。"""
    nodes = tuple(ast.walk(tree))
    imports = tuple(node for node in nodes if isinstance(node, (ast.Import, ast.ImportFrom)))
    bindings: dict[str, str] = {}
    for node in imports:
        if isinstance(node, ast.Import):
            for alias in node.names:
                bound_name = alias.asname or alias.name.split(".", 1)[0]
                bindings[bound_name] = alias.name if alias.asname else alias.name.split(".", 1)[0]
        elif node.level == 0 and node.module:
            for alias in node.names:
                if alias.name == "*":
                    continue
                bindings[alias.asname or alias.name] = f"{node.module}.{alias.name}"
    if any(_is_dynamic_import_entry(node, bindings=bindings) for node in nodes):
        raise BackendRuntimeSourceError(f"backend runtime 模块 {module} 禁止动态 import")
    return imports


def _literal_subscript_name(node: ast.expr) -> str | None:
    """读取反射字典访问使用的普通字符串键。"""

    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _static_reflection_path(node: ast.AST, bindings: Mapping[str, str]) -> str | None:
    """规范化有限的 loader/namespace 反射表达式，不解释任意 Python 对象图。"""

    if isinstance(node, ast.Name):
        return bindings.get(node.id, node.id)
    if isinstance(node, ast.Attribute):
        base = _static_reflection_path(node.value, bindings)
        return None if base is None else f"{base}.{node.attr}"
    if isinstance(node, ast.Call):
        callable_path = _static_reflection_path(node.func, bindings)
        if callable_path == "globals" and not node.args and not node.keywords:
            return "globals()"
        if callable_path == "locals" and not node.args and not node.keywords:
            return "locals()"
        if callable_path == "vars" and not node.args and not node.keywords:
            return "locals()"
        if callable_path == "getattr" and len(node.args) >= 2:
            base = _static_reflection_path(node.args[0], bindings)
            attribute = _literal_subscript_name(node.args[1])
            if base is not None and attribute is not None:
                return f"{base}.{attribute}"
        if callable_path == "vars" and len(node.args) == 1:
            base = _static_reflection_path(node.args[0], bindings)
            if base is not None:
                return f"{base}.__dict__"
        if callable_path is not None and callable_path.endswith(".get") and node.args:
            item = _literal_subscript_name(node.args[0])
            if item is not None:
                return f"{callable_path.removesuffix('.get')}.{item}"
        return None
    if isinstance(node, ast.Subscript):
        base = _static_reflection_path(node.value, bindings)
        item = _literal_subscript_name(node.slice)
        if base is not None and item is not None:
            return f"{base}.{item}"
    return None


def _path_exposes_dynamic_loading(path: str) -> bool:
    """判断规范符号路径是否暴露动态 loader 或有限反射逃逸入口。"""

    normalized = path.replace(".__dict__.", ".")
    dynamic_symbols = DYNAMIC_IMPORT_SYMBOLS | DYNAMIC_CODE_SYMBOLS
    if normalized in dynamic_symbols or normalized in DYNAMIC_LOADING_REFLECTION_SYMBOLS:
        return True
    if normalized == "globals()" or normalized.startswith("globals()."):
        return True
    for root in DYNAMIC_LOADING_REFLECTION_SYMBOLS:
        if "." in root and normalized.startswith(f"{root}."):
            return True
    parts = normalized.split(".")
    return bool(
        set(parts) & DYNAMIC_LOADING_BUILTIN_NAMES
        or "__loader__" in parts
        or "__spec__" in parts
    )


def _is_dynamic_import_entry(
    node: ast.AST,
    *,
    bindings: Mapping[str, str] | None = None,
) -> bool:
    """判断 AST 节点是否暴露规范动态代码加载入口。

    参数:
        node（ast.AST）表示待分类的单个语法树节点。

    返回:
        bool: 节点导入动态加载 module 或其子模块，或直接读取动态执行 builtin 时为真。
    """

    resolved_bindings = {} if bindings is None else bindings
    if isinstance(node, ast.Import):
        return any(alias.name.split(".", 1)[0] in DYNAMIC_LOADING_MODULE_ROOTS for alias in node.names)
    if isinstance(node, ast.ImportFrom) and node.level == 0:
        module_root = (node.module or "").split(".", 1)[0]
        if module_root in DYNAMIC_LOADING_MODULE_ROOTS:
            return True
        return any(
            _path_exposes_dynamic_loading(f"{node.module}.{alias.name}")
            for alias in node.names
            if node.module and alias.name != "*"
        )
    if (
        isinstance(node, ast.Name)
        and isinstance(node.ctx, ast.Load)
        and node.id in DYNAMIC_LOADING_BUILTIN_NAMES
    ):
        return True
    path = _static_reflection_path(node, resolved_bindings)
    return path is not None and _path_exposes_dynamic_loading(path)


def _import_from_base(module: str, package_parts: list[str], node: ast.ImportFrom) -> str:
    """把 AST ``ImportFrom`` 规范为绝对模块引用。

    参数:
        module（str）表示包含该 import 的绝对模块名，用于形成脱敏错误语境。
        package_parts（list[str]）表示当前模块所属 package 的逐级名称。
        node（ast.ImportFrom）表示待解析的 ``from ... import ...`` AST 节点。

    返回:
        str: 解析后的绝对模块名；相对引用至少保留 ``scripts`` package 根。

    异常:
        BackendRuntimeSourceError: 相对 import 越过 ``scripts`` package 根时抛出。
    """

    if node.level == 0:
        return node.module or ""
    if node.level > len(package_parts):
        raise BackendRuntimeSourceError(f"backend runtime 模块 {module} 的相对 import 越界")
    parent_count = node.level - 1
    prefix = package_parts[: len(package_parts) - parent_count]
    suffix = [] if node.module is None else node.module.split(".")
    return ".".join((*prefix, *suffix))


@overload
def _resolve_module_file(repository_root: Path, module: str, *, required: Literal[True]) -> Path: ...


@overload
def _resolve_module_file(repository_root: Path, module: str, *, required: Literal[False]) -> Path | None: ...


def _resolve_module_file(repository_root: Path, module: str, *, required: bool) -> Path | None:
    """把模块引用解析为唯一无链接 ``.py`` 或 package 文件。

    参数:
        repository_root（Path）表示已验证的仓库根。
        module（str）表示待解析的 ``scripts`` 绝对模块引用。
        required（bool）表示模块缺失时是否必须失败；用于区分真实子模块与导入符号。

    返回:
        Path | None: 唯一普通源码文件的仓库内真实路径；允许缺失且没有文件时返回 ``None``。

    异常:
        BackendRuntimeSourceError: 模块名非法、必需模块缺失、文件与 package 同名歧义或路径越界时抛出。
    """

    if module != "scripts" and not is_canonical_runtime_module_name(module):
        if required:
            raise BackendRuntimeSourceError("backend runtime scripts 模块引用非法")
        return None
    module_path = repository_root.joinpath(*module.split("."))
    candidates = tuple(
        candidate
        for candidate in (module_path.with_suffix(".py"), module_path / "__init__.py")
        if candidate.is_file() and not candidate.is_symlink()
    )
    if len(candidates) > 1:
        raise BackendRuntimeSourceError("backend runtime 模块引用不唯一")
    if not candidates:
        if required:
            raise BackendRuntimeSourceError("backend runtime scripts 模块不存在")
        return None
    return _validated_file_below(repository_root, candidates[0], label="backend runtime 模块")


def _package_initializer_modules(repository_root: Path, source: Path) -> tuple[str, ...]:
    """收集源码父目录到 ``scripts`` 根之间现存的 package 模块。

    参数:
        repository_root（Path）表示已验证的仓库根，用于检查初始化文件是否真实存在。
        source（Path）表示相对仓库根的闭包源码路径。

    返回:
        tuple[str, ...]: 从源码父目录向上直到 ``scripts`` 的全部现存 canonical package 模块名，
        按字典序稳定排列。

    边界:
        返回模块名而不是直接把初始化文件加入输出，使这些运行时必然执行的文件与普通入口进入同一
        pending/visited、静态依赖和动态 import 拒绝流程。
    """

    initializers: set[str] = set()
    cursor = source.parent
    while cursor != Path("."):
        initializer = cursor / "__init__.py"
        if (repository_root / initializer).is_file():
            initializers.add(".".join(cursor.parts))
        if cursor == Path("scripts"):
            break
        cursor = cursor.parent
    return tuple(sorted(initializers))


def _validated_repository_root(path: Path) -> Path:
    """验证仓库根真实存在、无链接别名且包含 ``scripts`` package。

    参数:
        path（Path）表示调用方声明的仓库根路径。

    返回:
        Path: 严格解析后的绝对仓库根。

    异常:
        BackendRuntimeSourceError: 路径不存在、不是目录、经过链接或缺少 ``scripts`` package 时抛出。
    """

    lexical_root = Path(os.path.abspath(path))
    try:
        root = lexical_root.resolve(strict=True)
    except OSError as exc:
        raise BackendRuntimeSourceError("backend runtime 仓库根不存在") from exc
    if (
        root != lexical_root
        or is_filesystem_link_or_reparse_point(lexical_root)
        or not root.is_dir()
        or not (root / "scripts" / "__init__.py").is_file()
    ):
        raise BackendRuntimeSourceError("backend runtime 仓库根结构非法")
    return root


def _validated_file_below(repository_root: Path, path: Path, *, label: str) -> Path:
    """验证一个普通文件真实位于仓库根下且路径不经符号链接。

    参数:
        repository_root（Path）表示已验证的绝对仓库根。
        path（Path）表示待验证的候选文件路径。
        label（str）表示固定错误语境，不得包含外部文件内容。

    返回:
        Path: 位于仓库根内、无链接且类型为普通文件的真实绝对路径。

    异常:
        BackendRuntimeSourceError: 文件不存在、越界、经链接访问或不是普通文件时抛出。
    """

    try:
        resolved = path.resolve(strict=True)
        resolved.relative_to(repository_root)
        metadata = path.lstat()
    except (OSError, ValueError) as exc:
        raise BackendRuntimeSourceError(f"{label} 不位于仓库根内") from exc
    if resolved != Path(os.path.abspath(path)) or path.is_symlink() or not stat.S_ISREG(metadata.st_mode):
        raise BackendRuntimeSourceError(f"{label} 必须是无链接普通文件")
    return resolved


def build_parser() -> argparse.ArgumentParser:
    """构造只接受显式仓库根、合同和全新输出目录的解析器。

    返回:
        argparse.ArgumentParser: 不接受环境推断入口或覆盖既有输出的命令行解析器。
    """

    parser = argparse.ArgumentParser(description="生成角色镜像的 Python 源码闭包")
    parser.add_argument("--repository-root", type=Path, required=True)
    parser.add_argument("--contract", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """运行闭包生成入口并只输出文件数量与不可逆清单摘要。

    参数:
        argv（Sequence[str] | None）表示可选测试参数；为空时读取进程命令行。

    返回:
        int: 成功返回 0；输入或闭包错误通过 argparse 返回 2。
    """

    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        files = stage_backend_runtime_sources(
            args.repository_root,
            args.contract,
            args.output,
        )
        manifest_digest = hashlib.sha256((args.output / "manifest.json").read_bytes()).hexdigest()
    except BackendRuntimeSourceError as exc:
        parser.error(str(exc))
    print(
        json.dumps(
            {"status": "generated", "file_count": len(files), "manifest_sha256": manifest_digest},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
