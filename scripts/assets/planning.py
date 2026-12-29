"""按平台和模块投影原锁输入；规划只读，不下载、不安装、不创建运行目录。"""

from __future__ import annotations

import base64
import hashlib
import importlib
import importlib.abc
import importlib.machinery
import importlib.util
import io
import re
import sys
import tokenize
import zipfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from functools import cache, partial
from pathlib import Path, PurePosixPath
from types import ModuleType
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, unquote

from scripts.assets.groups import AssetFile, AssetGroup, AssetReference
from scripts.assets.locked_inputs import (
    CANDIDATE_LOCK_PATH,
    AssetPreparationError,
    KnowledgeCandidate,
    canonical_digest,
    normalized_package_name,
    project_dependency_selection,
    python_target_platform,
    read_bytes,
    read_catalog,
    read_json,
    read_toml,
    regular_digest,
    require_sha256,
    safe_relative_path,
)
from scripts.assets.project_image_inputs import plan_project_image_group, read_project_image_snapshot
from scripts.common.source_urls import parse_https_source

if TYPE_CHECKING:
    from packaging.tags import Tag


def group_input_paths(group: AssetGroup) -> tuple[str, ...]:
    """列出原组解释所需的仓内输入；候选沿既有摘要清单和产品版本闭合。"""

    paths = {reference.source_lock for reference in group.references if reference.source_lock != "git"}
    paths.add("scripts/assets/catalog.toml")
    if CANDIDATE_LOCK_PATH in paths:
        paths.update((str(PurePosixPath(CANDIDATE_LOCK_PATH).with_name("SHA256SUMS.txt")), "release/current.json"))
    return tuple(sorted(paths))


def module_names(source_root: Path) -> tuple[str, ...]:
    """从唯一模块声明列出选择项，不在 CLI 复制模块列表。

    参数:
        source_root（Path）表示原模块声明所在仓库。
    返回:
        tuple[str, ...]: 按声明顺序排列的模块名称。
    """
    return tuple(read_catalog(source_root)["modules"])


def selected_modules(
    source_root: Path, modules: Sequence[str], platform: str, *, catalog: Mapping[str, Any] | None = None,
) -> tuple[str, ...]:
    """按声明展开必要工具，依赖先于消费者；拒绝循环、未知模块和不支持的平台。

    参数:
        source_root（Path）表示原模块声明所在仓库。
        modules（Sequence[str]）表示调用者明确选择的用途集合。
        platform（str）表示本次已登记的消费平台。
        catalog 表示同次选择已读取的模块声明，独立调用时从 source_root 取得。
    返回:
        tuple[str, ...]: 无重复且依赖先于消费者的模块顺序。
    """
    if catalog is None:
        catalog = read_catalog(source_root)
    if platform not in catalog["platforms"] or not modules:
        raise AssetPreparationError("asset_selection_invalid")
    result: dict[str, None] = {}
    visiting: set[str] = set()

    def visit(module: str) -> None:
        if module in visiting:
            raise AssetPreparationError("asset_dependency_cycle")
        if module in result:
            return
        if module not in catalog["modules"] or not safe_relative_path(module):
            raise AssetPreparationError("asset_module_invalid")
        spec = catalog["modules"][module]
        if platform not in spec.get("platforms", catalog["platforms"]):
            raise AssetPreparationError("platform_mismatch")
        visiting.add(module)
        for dependency in spec.get("requires", ()):
            visit(dependency)
        visiting.remove(module)
        result[module] = None

    for module in modules:
        visit(module)
    return tuple(result)


def selected_module_matrix(
    source_root: Path, modules: Sequence[str], platforms: Sequence[str],
    *, catalog: Mapping[str, Any] | None = None,
) -> dict[str, tuple[str, ...]]:
    """按声明展开所选平台的适用用途，每个明确请求的用途必须至少在一个平台成立。

    参数:
        source_root（Path）表示唯一平台和用途声明所在仓库。
        modules（Sequence[str]）表示裸用途或 platform:module 限定用途，不自动加入其他业务模块。
        platforms（Sequence[str]）表示本次准备或发布覆盖的平台集合。
        catalog 表示同次源码操作已读取的声明，独立调用时从 source_root 读取。
    返回:
        dict[str, tuple[str, ...]]: 仅含适用组合的依赖顺序；单平台不支持的请求仍失败。
    """
    if catalog is None:
        catalog = read_catalog(source_root)
    if not platforms or any(platform not in catalog["platforms"] for platform in platforms) or not modules:
        raise AssetPreparationError("asset_selection_invalid")
    requests: dict[str, list[str]] = {platform: [] for platform in platforms}
    for requested in modules:
        limited_platform, separator, module = requested.partition(":")
        if separator:
            if ":" in module:
                raise AssetPreparationError("asset_module_invalid")
            if limited_platform not in requests:
                raise AssetPreparationError("asset_selection_invalid")
        else:
            module = requested
        if module not in catalog["modules"] or not safe_relative_path(module):
            raise AssetPreparationError("asset_module_invalid")
        supported = catalog["modules"][module].get("platforms", catalog["platforms"])
        eligible = [platform for platform in ((limited_platform,) if separator else requests) if platform in supported]
        if not eligible:
            raise AssetPreparationError(f"platform_mismatch:{module}")
        for platform in eligible:
            requests[platform].append(module)
    return {platform: selected_modules(source_root, applicable, platform, catalog=catalog)
            for platform, applicable in requests.items() if applicable}


def validation_asset_cache_identity(
    source_root: Path,
    modules: Sequence[str],
    platforms: Sequence[str],
) -> str:
    """计算 CI 资产传输缓存身份；缓存仅作候选来源，正式准备仍逐件验真。

    该身份只覆盖当前明确选择的模块闭包。支持的 kind 与无需运行外部工具即可确定的原锁输入一一
    对应；出现新的 kind 时失败关闭，禁止在未定义缓存输入语义时复用旧缓存。
    """

    catalog = read_catalog(source_root)
    selection = selected_module_matrix(source_root, modules, platforms, catalog=catalog)
    source_paths: set[Path] = set()
    supply_inputs: list[dict[str, Any]] = []
    read_document = cache(read_json)

    def include(relative: str | Path) -> None:
        path = Path(relative)
        if not safe_relative_path(path.as_posix()):
            raise AssetPreparationError("asset_cache_input_invalid")
        source_paths.add(path)

    for platform, selected_modules in selection.items():
        for module in selected_modules:
            spec = catalog["modules"][module]
            kind = spec.get("kind")
            if kind == "python":
                include("pyproject.toml")
                include("uv.lock")
                include("release/current.json")
            elif kind == "npm":
                lock = spec.get("lock")
                if not isinstance(lock, str):
                    raise AssetPreparationError("asset_cache_input_invalid")
                include(lock)
            elif kind == "packaging":
                include("uv.lock")
            elif kind == "system-packages":
                include("deploy/system-packages.lock.json")
            elif kind in {"tool", "build-backend", "buildx", "supply-components"}:
                if kind in {"tool", "build-backend"}:
                    group = _tool_group(source_root, platform, module, spec, read_document)
                else:
                    supply = read_document(source_root / "release/supply-chain.lock.json")
                    group = _supply_group(supply, platform, module, kind)
                supply_inputs.extend(
                    {"source": ref.source_lock, "selector": ref.selector, "digest": ref.digest}
                    for ref in group.references
                )
                if kind == "build-backend":
                    include("pyproject.toml")
                    include("release/current.json")
            else:
                raise AssetPreparationError(f"asset_cache_identity_unsupported:{kind}")

    inputs = [
        {
            "path": path.as_posix(),
            "sha256": regular_digest(source_root / path, maximum_bytes=128 * 1024**2),
        }
        for path in sorted(source_paths, key=lambda item: item.as_posix())
    ]
    identity = {
        "schema": "lyraflockAssetCacheIdentity/v1",
        "selection": {
            platform: sorted(selected_modules)
            for platform, selected_modules in sorted(selection.items())
        },
        "catalog": {
            "platforms": {platform: catalog["platforms"][platform] for platform in selection},
            "modules": {
                module: catalog["modules"][module]
                for selected_modules in selection.values()
                for module in selected_modules
            },
        },
        "inputs": inputs,
        "supply_inputs": sorted(
            supply_inputs,
            key=lambda item: (item["source"], item["selector"], item["digest"]),
        ),
    }
    return canonical_digest(identity)


def _wheel_file(wheel: Mapping[str, Any]) -> AssetFile:
    url = wheel.get("url")
    if not isinstance(url, str):
        raise AssetPreparationError("asset_lock_invalid")
    parsed = parse_https_source(url)
    if parsed is None or parsed.query or parsed.fragment:
        raise AssetPreparationError("asset_lock_invalid")
    filename = unquote(PurePosixPath(parsed.path).name)
    size = wheel.get("size")
    if not filename.endswith(".whl") or type(size) is not int or size <= 0:
        raise AssetPreparationError("asset_lock_invalid")
    return AssetFile(filename, require_sha256(wheel.get("hash")), url, size)


def _packaging_group(lock: Mapping[str, Any], platform: str) -> AssetGroup:
    """纯标准库选择 uv.lock 中唯一 packaging 通用 wheel，解开规划器自举循环。"""
    packages = [item for item in lock["package"] if item["name"] == "packaging"]
    if len(packages) != 1:
        raise AssetPreparationError("planner_dependency_ambiguous")
    files = [_wheel_file(item) for item in packages[0].get("wheels", ())]
    files = [item for item in files if item.relative_path.endswith("-py3-none-any.whl")]
    if len(files) != 1:
        raise AssetPreparationError("planner_dependency_ambiguous")
    reference = AssetReference.from_value(
        "uv.lock", "package:packaging", {"version": packages[0]["version"], "sha256": files[0].digest}
    )
    return AssetGroup.from_inputs(platform, "toolchain/packaging", files, [reference])


@contextmanager
def enable_planner_dependencies(asset_root: Path, source_root: Path, platform: str) -> Iterator[None]:
    """仅临时启用已按原锁核验的 packaging wheel；退出恢复导入查找器和既有模块。

    参数:
        asset_root（Path）表示已准备 wheel 的资产根。
        source_root（Path）表示锁定 packaging 身份的原仓库。
        platform（str）表示该工具组的消费平台。
    返回:
        Iterator[None]: 在上下文内部开放已核验解析器，退出恢复原导入状态。
    """
    group = _packaging_group(read_toml(source_root / "uv.lock"), platform)
    item = group.files[0]
    path = asset_root / group.relative_root / item.relative_path
    payload = read_bytes(path, max_bytes=item.maximum_bytes)
    if hashlib.sha256(payload).hexdigest() != item.digest:
        raise AssetPreparationError("planner_dependency_hash_mismatch")
    prior_modules = {
        key: value for key, value in sys.modules.items() if key == "packaging" or key.startswith("packaging.")
    }
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        finder = _PackagingLoader(archive)
        for key in prior_modules:
            del sys.modules[key]
        sys.meta_path.insert(0, finder)
        try:
            yield
        finally:
            sys.meta_path.remove(finder)
            for key in tuple(sys.modules):
                if key == "packaging" or key.startswith("packaging."):
                    del sys.modules[key]
            sys.modules.update(prior_modules)


class _PackagingLoader(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    """仅从同次已核验内存 wheel 加载 packaging 命名空间，不再次打开资产路径。"""

    def __init__(self, archive: zipfile.ZipFile) -> None:
        """持有本次已核验字节形成的内存归档。

        参数:
            archive（zipfile.ZipFile）表示上下文负责关闭的只读归档。
        """
        self.archive = archive

    def find_spec(
        self, fullname: str, path: Sequence[str] | None = None, target: ModuleType | None = None
    ) -> importlib.machinery.ModuleSpec | None:
        """仅解析 packaging 内的唯一 Python 文件，其他命名空间交还原查找器。

        参数:
            fullname（str）表示解释器请求的完整模块名。
            path（Sequence[str] | None）表示解释器传入的父包路径，本查找器不读取它。
            target（ModuleType | None）表示重载对象，本查找器仍使用原内存字节。
        返回:
            importlib.machinery.ModuleSpec | None: 本命名空间的模块声明或不接管标记。
        """
        if fullname != "packaging" and not fullname.startswith("packaging."):
            return None
        stem = fullname.replace(".", "/")
        candidates = [name for name in (stem + "/__init__.py", stem + ".py") if name in self.archive.namelist()]
        if len(candidates) != 1:
            raise ImportError("locked packaging module unavailable")
        spec = importlib.util.spec_from_loader(fullname, self, is_package=candidates[0].endswith("/__init__.py"))
        if spec is None:
            raise ImportError("locked packaging spec unavailable")
        spec.loader_state = candidates[0]
        return spec

    def create_module(self, spec: importlib.machinery.ModuleSpec) -> None:
        """沿解释器原机制创建模块对象。

        参数:
            spec（importlib.machinery.ModuleSpec）表示已解析的原模块声明。
        返回:
            None: 交由解释器创建默认模块对象。
        """
        return None

    def exec_module(self, module: ModuleType) -> None:
        """在解释器创建的模块中执行同次已核验的归档成员字节。

        参数:
            module（ModuleType）表示本查找器声明的目标模块。
        返回:
            None: 模块初始化成功后不返回额外结果。
        """
        if module.__spec__ is None or not isinstance(module.__spec__.loader_state, str):
            raise ImportError("locked packaging spec unavailable")
        entry = module.__spec__.loader_state
        module.__file__ = "verified-wheel:/" + entry
        exec(compile(self.archive.read(entry), module.__file__, "exec"), module.__dict__)


def _wheel_tag_rank(python: str, platform: str, abi: str) -> dict[Tag, int]:
    """将同一 Python 版本与用途 ABI 转为原生 wheel 优先顺序。

    参数:
        python（str）表示原发布身份中的 Python 版本。
        platform（str）表示本次消费平台。
        abi（str）表示该用途在原 catalog 中登记的解释器目标。
    返回:
        dict[Tag, int]: 按原生兼容规则排序的 wheel 标签。
    """
    from packaging.tags import compatible_tags, cpython_tags

    version = tuple(int(part) for part in python.split(".")[:2])
    if platform == "windows/amd64":
        platforms = ["win_amd64"]
    else:
        matched = re.fullmatch(r"x86_64-(manylinux|musllinux)_([0-9]+)_([0-9]+)", abi)
        if matched is None:
            raise AssetPreparationError("platform_mismatch")
        family, major, minor = matched[1], int(matched[2]), int(matched[3])
        if family == "manylinux" and major == 2:
            platforms = [f"manylinux_2_{value}_x86_64" for value in range(minor, 4, -1)]
            platforms += ["manylinux2014_x86_64", "manylinux2010_x86_64", "manylinux1_x86_64"]
        elif family == "musllinux" and major == 1:
            platforms = [f"musllinux_1_{value}_x86_64" for value in range(minor, -1, -1)]
        else:
            raise AssetPreparationError("platform_mismatch")
    tags = [
        *cpython_tags(version, platforms=platforms),
        *compatible_tags(version, interpreter=f"cp{version[0]}{version[1]}", platforms=platforms),
    ]
    return {tag: index for index, tag in enumerate(tags)}


@dataclass(frozen=True, slots=True)
class _PythonLock:
    """同一次资产规划的项目、解释器与锁定依赖图，按需从当前工作树取得。"""

    project: dict[str, Any]
    version: str
    root: dict[str, Any]
    packages: dict[str, list[dict[str, Any]]]

    @classmethod
    def from_documents(cls, project: dict[str, Any], lock: Mapping[str, Any], version: str) -> _PythonLock:
        """核对项目根和解释器版本，按包名保留锁内的全部候选。"""
        if project["project"]["requires-python"] != f"=={version}" or lock.get("requires-python") != f"=={version}":
            raise AssetPreparationError("python_version_mismatch")
        roots = [item for item in lock["package"] if item.get("source") == {"editable": "."}]
        if len(roots) != 1 or roots[0]["name"] != project["project"]["name"]:
            raise AssetPreparationError("project_dependency_lock_invalid")
        packages: dict[str, list[dict[str, Any]]] = {}
        for package in lock["package"]:
            packages.setdefault(normalized_package_name(package["name"]), []).append(package)
        return cls(project, version, roots[0], packages)


def _python_group(inputs: _PythonLock, catalog: Mapping[str, Any], module: str, platform: str) -> AssetGroup:
    """沿 uv 已锁定依赖图选择目标 wheel；不求解新版本或执行 uv/export。"""
    try:
        from packaging.dependency_groups import DependencyGroupResolver
        from packaging.markers import Marker
        from packaging.requirements import Requirement
        from packaging.specifiers import SpecifierSet
        from packaging.utils import parse_wheel_filename
    except ImportError as error:
        raise AssetPreparationError("planner_dependency_missing:toolchain/packaging") from error

    project, python, root = inputs.project, inputs.version, inputs.root
    extras, groups = project_dependency_selection(catalog["modules"][module], project)
    environment = {
        "os_name": "nt" if platform == "windows/amd64" else "posix",
        "sys_platform": "win32" if platform == "windows/amd64" else "linux",
        "platform_machine": "AMD64" if platform == "windows/amd64" else "x86_64",
        "platform_system": "Windows" if platform == "windows/amd64" else "Linux",
        "implementation_name": "cpython",
        "platform_python_implementation": "CPython",
        "python_full_version": python,
        "python_version": ".".join(python.split(".")[:2]),
        "implementation_version": python,
        "extra": "",
        "platform_release": "",
        "platform_version": "",
    }

    @cache
    def matches(marker: str | Marker | None, extra: str = "") -> bool:
        if not marker:
            return True
        parsed = Marker(marker) if isinstance(marker, str) else marker
        expression = str(parsed)
        unbound = ("platform_release", "platform_version")
        if any(name in expression for name in unbound):
            tokens = tokenize.generate_tokens(io.StringIO(expression).readline)
            if any(token.type == tokenize.NAME and token.string in unbound for token in tokens):
                raise AssetPreparationError("unsupported_target_marker")
        return parsed.evaluate({**environment, "extra": extra})

    parse_requirement = cache(Requirement)

    def requirement_identity(value: Requirement) -> tuple[str, str, tuple[str, ...]]:
        if value.url:
            raise AssetPreparationError("project_dependency_lock_invalid")
        required_extras = {normalized_package_name(name) for name in value.extras}
        return normalized_package_name(value.name), str(value.specifier), tuple(sorted(required_extras))

    expected: set[tuple[str, str, tuple[str, ...]]] = set()
    actual: set[tuple[str, str, tuple[str, ...]]] = set()
    metadata = root.get("metadata", {})
    for active_extra in ("", *extras):
        declarations = list(map(parse_requirement, project["project"].get("dependencies", ())))
        locked = list(metadata.get("requires-dist", ()))
        if active_extra:
            declarations.extend(map(parse_requirement, extras[active_extra]))
        elif groups:
            # 开发组独立选择，不继承项目 extra。普通根依赖在基础及每个已选 extra 下生效。
            try:
                resolver = DependencyGroupResolver(project["dependency-groups"])
                for group in groups:
                    declarations.extend(resolver.resolve(group))
                    locked.extend(metadata.get("requires-dev", {}).get(group, ()))
            except ExceptionGroup as error:
                raise AssetPreparationError("dependency_selection_invalid") from error
        for value in declarations:
            if matches(value.marker, active_extra):
                expected.add(requirement_identity(value))
        for item in locked:
            if matches(item.get("marker"), active_extra):
                extra_names = "[" + ",".join(item["extras"]) + "]" if item.get("extras") else ""
                requirement = parse_requirement(item["name"] + extra_names + item.get("specifier", ""))
                actual.add(requirement_identity(requirement))
    if expected != actual:
        raise AssetPreparationError("project_dependency_lock_stale")

    queue = list(root.get("dependencies", ()))
    for extra in extras:
        queue.extend(root.get("optional-dependencies", {}).get(extra, ()))
    for group in groups:
        queue.extend(root.get("dev-dependencies", {}).get(group, ()))
    selected: dict[str, dict[str, Any]] = {}
    selected_extras: dict[str, set[str]] = {}
    while queue:
        edge = queue.pop()
        if not matches(edge.get("marker")):
            continue
        name = normalized_package_name(edge["name"])
        candidates = [
            item
            for item in inputs.packages.get(name, ())
            if (
                ("version" not in edge or edge["version"] == item["version"])
                and ("source" not in edge or edge["source"] == item["source"])
                and (
                    not item.get("resolution-markers") or any(matches(marker) for marker in item["resolution-markers"])
                )
            )
        ]
        if len(candidates) != 1:
            raise AssetPreparationError("project_dependency_lock_ambiguous")
        package = candidates[0]
        prior = selected.get(name)
        if prior is None:
            selected[name] = package
            queue.extend(package.get("dependencies", ()))
        elif prior is not package:
            raise AssetPreparationError("project_dependency_lock_ambiguous")
        active = selected_extras.setdefault(name, set())
        for extra in sorted(set(edge.get("extra", ())) - active):
            if extra not in package.get("optional-dependencies", {}):
                raise AssetPreparationError("project_dependency_extra_missing")
            active.add(extra)
            queue.extend(package["optional-dependencies"][extra])

    # 根声明和 metadata 相等仍不足以证明解析边存在；必须确实选中满足声明的版本及 extras。
    for name, specifier, required_extras in expected:
        selected_package = selected.get(name)
        if (
            selected_package is None
            or selected_package["version"] not in SpecifierSet(specifier)
            or not set(required_extras).issubset(selected_extras[name])
        ):
            raise AssetPreparationError("project_dependency_lock_stale")

    abi = python_target_platform(catalog, module, platform)
    rank = _wheel_tag_rank(python, platform, abi)
    files: list[AssetFile] = []
    for package in selected.values():
        available: list[tuple[int, str, AssetFile]] = []
        for raw in package.get("wheels", ()):
            item = _wheel_file(raw)
            name, wheel_version, _, wheel_tags = parse_wheel_filename(item.relative_path)
            if (
                normalized_package_name(name) != normalized_package_name(package["name"])
                or str(wheel_version) != package["version"]
            ):
                raise AssetPreparationError("wheel_package_identity_mismatch")
            matched_tags = [rank[tag] for tag in wheel_tags if tag in rank]
            if matched_tags:
                available.append((min(matched_tags), item.relative_path, item))
        if not available:
            raise AssetPreparationError("platform_mismatch")
        files.append(min(available, key=lambda item: item[:2])[2])
    refs = [
        AssetReference.from_value("pyproject.toml", module, {"dependencies": sorted(expected), "python": python}),
        AssetReference.from_value("scripts/assets/catalog.toml", "python_target", abi),
        AssetReference.from_value(
            "uv.lock",
            module,
            [
                {"path": item.relative_path, "sha256": item.digest}
                for item in sorted(files, key=lambda item: item.relative_path)
            ],
        ),
    ]
    return AssetGroup.from_inputs(platform, module, files, refs)


def _npm_platform_matches(values: object, target: str | None) -> bool:
    if values is None:
        return True
    if not isinstance(values, list) or not values or any(not isinstance(value, str) for value in values):
        raise AssetPreparationError("npm_platform_invalid")
    positives = [value for value in values if not value.startswith("!")]
    return (
        target is not None
        and f"!{target}" not in values
        and (not positives or target in positives or "any" in positives)
    )


def _npm_files(
    source_root: Path, lock_path: str, target: Mapping[str, Any]
) -> tuple[list[AssetFile], list[AssetReference]]:
    """只读取所选前端锁，按目标筛选原生 npm CAS 输入，不扫描其它前端。"""
    if not safe_relative_path(lock_path):
        raise AssetPreparationError("asset_path_invalid")
    lock = read_json(source_root / lock_path)
    if lock.get("lockfileVersion") != 3 or not isinstance(lock.get("packages"), dict):
        raise AssetPreparationError("npm_lock_invalid")
    versions = read_json(source_root / "release/current.json")["toolchain_versions"]
    expected = {key: versions[key] for key in ("node", "npm")}
    if lock["packages"].get("", {}).get("engines") != expected:
        raise AssetPreparationError("npm_toolchain_mismatch")
    files: dict[str, AssetFile] = {}
    selected: dict[str, object] = {}
    for name, package in lock["packages"].items():
        if not name:
            continue
        if not isinstance(package, dict) or package.get("link"):
            raise AssetPreparationError("npm_lock_invalid")
        if not all(_npm_platform_matches(package.get(key), target.get(f"npm_{key}")) for key in ("os", "cpu", "libc")):
            if package.get("optional") is True:
                continue
            raise AssetPreparationError("platform_mismatch")
        integrity, url = package.get("integrity"), package.get("resolved")
        if not isinstance(integrity, str) or not isinstance(url, str):
            raise AssetPreparationError("npm_lock_invalid")
        algorithm, separator, encoded = integrity.partition("-")
        try:
            raw = base64.b64decode(encoded, validate=True)
        except ValueError as error:
            raise AssetPreparationError("npm_integrity_invalid") from error
        if algorithm != "sha512" or not separator or len(raw) != 64 or parse_https_source(url) is None:
            raise AssetPreparationError("npm_integrity_invalid")
        digest = raw.hex()
        relative = f"npm-cache/_cacache/content-v2/sha512/{digest[:2]}/{digest[2:4]}/{digest[4:]}"
        files.setdefault(relative, AssetFile(relative, digest, url, 256 * 1024**2, "sha512"))
        selected[name] = {key: value for key, value in package.items() if key != "resolved"}
    refs = [
        AssetReference.from_value(lock_path, "target_packages", selected),
        AssetReference.from_value("release/current.json", "toolchain_versions:node/npm", expected),
    ]
    return list(files.values()), refs


def _knowledge_groups(
    platform: str,
    module: str,
    spec: Mapping[str, Any],
    inputs: KnowledgeCandidate,
) -> tuple[AssetGroup, ...]:
    candidate = inputs.document
    path = CANDIDATE_LOCK_PATH
    if spec["kind"] == "build-components":
        from scripts.assets.oci_components import build_component_inputs

        build_refs, _ = build_component_inputs(inputs)
        return (AssetGroup.from_inputs(platform, module, (), build_refs),)
    if spec["kind"] == "docling":
        choices = [
            (key, value["artifact"])
            for key, value in candidate["components"].items()
            if value["artifact"]["kind"] == "python_worker_input"
        ]
        if len(choices) != 1:
            raise AssetPreparationError("parser_component_ambiguous")
        component, artifact = choices[0]
        wheels = artifact["wheel_resolution"]["wheels"]
        if len(wheels) != artifact["wheel_resolution"]["wheel_count"]:
            raise AssetPreparationError("parser_wheel_inventory_invalid")
        files = [
            AssetFile(item["filename"], require_sha256("sha256:" + item["sha256"].removeprefix("sha256:")))
            for item in wheels
        ]
        return (
            AssetGroup.from_inputs(
                platform,
                module,
                files,
                [
                    AssetReference.from_value(
                        path,
                        f"components/{component}/artifact/wheel_resolution",
                        {"wheels": wheels, "target": artifact["wheel_resolution"]["target"]},
                    )
                ],
            ),
        )
    if spec["kind"] == "models":
        components: dict[str, list[dict[str, Any]]] = {}
        for item in candidate["model_files"].values():
            # 只分发原model_files登记的解析/embedding模型，Ollama生成模型无此入口。
            components.setdefault(item["component_id"], []).append(item)
        groups: list[AssetGroup] = []
        for component, rows in sorted(components.items()):
            files = [
                AssetFile(
                    item["mount_path"],
                    item["sha256"].removeprefix("sha256:"),
                    "https://huggingface.co/{}/resolve/{}/{}".format(
                        quote(item["repository"], safe="/"),
                        quote(item["revision"], safe=""),
                        quote(item["repository_path"], safe="/"),
                    ),
                )
                for item in rows
            ]
            groups.append(
                AssetGroup.from_inputs(
                    "shared/noarch",
                    f"models/{component}",
                    files,
                    [AssetReference.from_value(
                        path, f"model_files/{component}", sorted(rows, key=lambda item: item["mount_path"]),
                    )],
                )
            )
        return tuple(groups)
    refs = [
        AssetReference.from_value(path, f"components/{key}/artifact", value["artifact"])
        for key, value in candidate["components"].items()
        if value["artifact"]["kind"] == "oci_image"
    ]
    return (AssetGroup.from_inputs(platform, module, (), refs),)


def _tool_version(
    source_root: Path, reference: object, read_document: Callable[[Path], dict[str, Any]],
) -> object:
    """使用登记的版本字面量，或沿 RFC 6901 指针读取原版本字段。"""
    if not isinstance(reference, str) or not reference:
        raise AssetPreparationError("tool_version_source_invalid")
    if reference.startswith("literal:"):
        return reference.removeprefix("literal:")
    filename, separator, pointer = reference.partition("#/")
    if not separator or not safe_relative_path(filename):
        raise AssetPreparationError("tool_version_source_invalid")
    value: Any = read_document(source_root / filename)
    for key in pointer.split("/"):
        if re.search(r"~(?![01])", key):
            raise AssetPreparationError("tool_version_source_invalid")
        decoded = key.replace("~1", "/").replace("~0", "~")
        try:
            value = value[decoded]
        except (KeyError, TypeError) as error:
            raise AssetPreparationError("tool_version_source_invalid") from error
    return value


def plan_tool_group(
    source_root: Path, platform: str, module: str, spec: Mapping[str, Any],
    *, reader: Callable[[Path], bytes] | None = None,
) -> AssetGroup:
    """纯标准库消费供应链中已有工具归档；不自行推导未锁定下载链接。"""
    return _tool_group(source_root, platform, module, spec, partial(read_json, reader=reader))


def _tool_group(
    source_root: Path, platform: str, module: str, spec: Mapping[str, Any],
    read_document: Callable[[Path], dict[str, Any]],
) -> AssetGroup:
    """按当前平台的归档与版本生成工具组，调用方可在同次选择中复用锁文档。"""
    supply = read_document(source_root / "release/supply-chain.lock.json")
    declaration = supply.get("tool_archives", {}).get(spec.get("tool"))
    if not isinstance(declaration, dict):
        raise AssetPreparationError("tool_archive_not_locked")
    archive_platform = spec.get("archive_platform", platform)
    if not isinstance(archive_platform, str) or "/".join(archive_platform.split("/")[:2]) != platform:
        raise AssetPreparationError("tool_archive_platform_mismatch")
    artifact = declaration.get("platforms", {}).get(archive_platform)
    if not isinstance(artifact, dict):
        raise AssetPreparationError("tool_archive_not_locked")
    digest = artifact["sha256"].removeprefix("sha256:")
    file = AssetFile(artifact["filename"], digest, artifact["url"], artifact["size"])
    version = _tool_version(source_root, declaration.get("version_source"), read_document)
    return AssetGroup.from_inputs(
        platform,
        module,
        [file],
        [
            AssetReference.from_value(
                "release/supply-chain.lock.json",
                f"tool_archives/{spec['tool']}/{archive_platform}",
                {"version": version, "archive": {key: value for key, value in artifact.items() if key != "url"}},
            )
        ],
    )


def _build_backend_group(
    source_root: Path, platform: str, module: str, catalog: Mapping[str, Any], *,
    read_document: Callable[[Path], dict[str, Any]], read_project: Callable[[Path], dict[str, Any]],
) -> AssetGroup:
    """为原项目构建依赖选择供管 wheel，不把构建依赖伪装成 uv.lock 中的运行依赖。

    参数:
        source_root（Path）表示原项目、发布及供应链锁所在仓库。
        platform（str）表示已登记的实际安装平台。
        module（str）表示构建后端的资产用途。
        catalog 表示本次规划中同时确定工具归档与 Python 目标平台的模块声明。
    返回:
        AssetGroup: 绑定原 build-system 与当前平台的构建 wheel 组。
    """
    from packaging.utils import parse_wheel_filename

    spec = catalog["modules"][module]
    project = read_project(source_root / "pyproject.toml")
    build = project.get("build-system")
    versions = read_document(source_root / "release/current.json")["toolchain_versions"]
    if (
        spec.get("tool") != "uv-build"
        or not isinstance(build, dict)
        or build != {"requires": [f"uv_build=={versions['uv']}"], "build-backend": "uv_build"}
    ):
        raise AssetPreparationError("build_backend_requirement_mismatch")
    group = _tool_group(source_root, platform, module, spec, read_document)
    item = group.files[0]
    name, version, _, tags = parse_wheel_filename(item.relative_path)
    if normalized_package_name(name) != "uv-build" or str(version) != versions["uv"]:
        raise AssetPreparationError("build_backend_wheel_mismatch")
    target = python_target_platform(catalog, module, platform)
    rank = _wheel_tag_rank(versions["python"], platform, target)
    if not any(tag in rank for tag in tags):
        raise AssetPreparationError("platform_mismatch")
    return AssetGroup.from_inputs(
        platform,
        module,
        group.files,
        [
            *group.references,
            AssetReference.from_value("pyproject.toml", "build-system", build),
            AssetReference.from_value("scripts/assets/catalog.toml", "python_target", target),
        ],
    )


def _signature_groups(source_root: Path, spec: Mapping[str, Any]) -> tuple[AssetGroup, ...]:
    """逐份 CVD 派生固定资产，daily 更新不重取未变化的 main 与 bytecode。"""
    from agent_contracts.deployment.supply_chain import parse_signature_database

    database = spec.get("database")
    if not isinstance(database, str) or re.fullmatch(r"[a-z][a-z0-9-]*", database) is None:
        raise AssetPreparationError("signature_database_invalid")
    supply = read_json(source_root / "release/supply-chain.lock.json")
    databases = supply.get("signature_databases")
    raw = databases.get(database) if isinstance(databases, dict) else None
    if not isinstance(raw, dict):
        raise AssetPreparationError("signature_database_lock_invalid")
    try:
        members = parse_signature_database(raw)
    except ValueError as error:
        raise AssetPreparationError("signature_database_lock_invalid") from error
    return tuple(
        AssetGroup.from_inputs(
            "shared/noarch", f"signatures/{database}/{name}",
            [AssetFile(name, member.archive.sha256, member.archive.url, member.archive.size)],
            [AssetReference.from_value(
                "release/supply-chain.lock.json", f"signature_databases/{database}/{name}",
                {key: value for key, value in raw[name].items() if key != "url"},
            )],
        )
        for name, member in members.items()
    )


def plan_dataset_group(
    source_root: Path, module: str, spec: Mapping[str, Any], *, reader: Callable[[Path], bytes] | None = None,
) -> AssetGroup:
    """只沿外部资料清单摘要规划共享组，不读取候选、正文或业务来源快照。

    参数:
        source_root（Path）表示登记外部清单摘要的供应链锁所在仓库。
        module（str）表示本次选择的资料用途。
        spec（Mapping[str, Any]）表示 catalog 中该资料集合的名称声明。
    返回:
        AssetGroup: 使用 shared/noarch、尚待原清单展开的组。
    """
    dataset = spec.get("dataset")
    if not isinstance(dataset, str) or not safe_relative_path(dataset) or "/" in dataset:
        raise AssetPreparationError("dataset_declaration_invalid")
    supply = read_json(source_root / "release/supply-chain.lock.json", reader=reader)
    snapshots = supply.get("dataset_snapshots")
    declaration = snapshots.get(dataset) if isinstance(snapshots, dict) else None
    if not isinstance(declaration, dict) or set(declaration) != {"manifest_sha256"}:
        raise AssetPreparationError("dataset_snapshot_not_locked")
    digest = declaration["manifest_sha256"]
    if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        raise AssetPreparationError("dataset_manifest_digest_invalid")
    reference = AssetReference.from_value("release/supply-chain.lock.json", f"dataset_snapshots/{dataset}", digest)
    return AssetGroup.from_inputs("shared/noarch", module, (), [reference])


def _supply_group(supply: Mapping[str, Any], platform: str, module: str, kind: str) -> AssetGroup:
    """投影既有构建器与镜像锁，不把相同 SHA 再登记到工具归档表。"""
    if kind == "buildx":
        tools = supply["deployment_tools"]
        version = tools["buildx_version"]
        filename = f"buildx-v{version}.linux-amd64"
        file = AssetFile(
            filename,
            tools["buildx_linux_amd64_sha256"],
            f"https://github.com/docker/buildx/releases/download/v{version}/{filename}",
        )
        return AssetGroup.from_inputs(
            platform,
            module,
            [file],
            [
                AssetReference.from_value(
                    "release/supply-chain.lock.json",
                    "deployment_tools/buildx",
                    {"version": version, "sha256": file.digest},
                )
            ],
        )
    refs = [
        AssetReference.from_value("release/supply-chain.lock.json", f"container_images/{name}", value)
        for name, value in supply["container_images"].items()
    ]
    refs.append(
        AssetReference.from_value(
            "release/supply-chain.lock.json",
            "deployment_tools/buildkit_image",
            supply["deployment_tools"]["buildkit_image"],
        )
    )
    return AssetGroup.from_inputs(platform, module, (), refs)


def plan_groups(
    source_root: Path,
    *,
    platform: str,
    modules: Sequence[str],
    candidate_lock: Path | None = None,
    version_manifest: Path | None = None,
    catalog: Mapping[str, Any] | None = None,
) -> tuple[AssetGroup, ...]:
    """只读派生选择的模块；不执行资产工具、不创建目录，依赖组身份不包含源码提交。

    参数:
        source_root（Path）表示原锁与唯一模块声明所在的仓库根。
        platform（str）表示当前已登记的 Linux 或 Windows amd64 消费平台。
        modules（Sequence[str]）表示调用方明确选择的模块名称，不隐式选择全部模块。
        candidate_lock（Path | None）表示知识库模块的既有候选原件；其它模块不读取。
        version_manifest（Path | None）表示候选摘要清单，默认使用候选同目录的 SHA256SUMS.txt。
        catalog 表示同次源码选择已读取的模块声明，独立调用时从 source_root 读取。

    返回:
        tuple[AssetGroup, ...]: 选中且平台兼容的组，平台无关模型使用 shared/noarch 根。
    """
    if catalog is None:
        catalog = read_catalog(source_root)
    if platform not in catalog["platforms"] or not modules or len(set(modules)) != len(modules):
        raise AssetPreparationError("asset_selection_invalid")
    target = catalog["platforms"][platform]
    groups: list[AssetGroup] = []
    python_inputs = None
    candidate = None
    read_document = cache(read_json)
    read_manifest = cache(read_toml)
    read_project_snapshot = cache(read_project_image_snapshot)
    for module in modules:
        if module not in catalog["modules"] or not safe_relative_path(module):
            raise AssetPreparationError("asset_module_invalid")
        spec = catalog["modules"][module]
        if platform not in spec.get("platforms", catalog["platforms"]):
            raise AssetPreparationError("platform_mismatch")
        if spec["kind"] == "python":
            if python_inputs is None:
                python_inputs = _PythonLock.from_documents(
                    read_manifest(source_root / "pyproject.toml"), read_manifest(source_root / "uv.lock"),
                    read_document(source_root / "release/current.json")["toolchain_versions"]["python"],
                )
            groups.append(_python_group(python_inputs, catalog, module, platform))
        elif spec["kind"] == "project-image":
            groups.append(plan_project_image_group(source_root, platform, module, spec=spec,
                                                  read_snapshot=read_project_snapshot))
        elif spec["kind"] == "system-packages":
            from scripts.assets.system_packages import plan_system_package_group

            groups.append(plan_system_package_group(source_root, platform, module, spec["profile"]))
        elif spec["kind"] == "go-cache":
            from scripts.assets.go_modules import plan_go_cache_group

            groups.append(plan_go_cache_group(source_root, platform, module, spec))
        elif spec["kind"] == "npm":
            files, refs = _npm_files(source_root, spec["lock"], target)
            groups.append(AssetGroup.from_inputs(platform, module, files, refs))
        elif spec["kind"] == "packaging":
            groups.append(_packaging_group(read_manifest(source_root / "uv.lock"), platform))
        elif spec["kind"] == "tool":
            groups.append(_tool_group(source_root, platform, module, spec, read_document))
        elif spec["kind"] == "build-backend":
            groups.append(_build_backend_group(source_root, platform, module, catalog,
                                               read_document=read_document, read_project=read_manifest))
        elif spec["kind"] in {"buildx", "supply-components"}:
            supply = read_document(source_root / "release/supply-chain.lock.json")
            groups.append(_supply_group(supply, platform, module, spec["kind"]))
        elif spec["kind"] == "dataset":
            groups.append(plan_dataset_group(source_root, module, spec))
        elif spec["kind"] == "signature-database":
            groups.extend(_signature_groups(source_root, spec))
        elif spec["kind"] in {"models", "docling", "components", "build-components"}:
            if candidate is None:
                candidate = KnowledgeCandidate.read(source_root, candidate_lock, version_manifest)
            groups.extend(_knowledge_groups(platform, module, spec, candidate))
        else:
            raise AssetPreparationError("asset_module_kind_invalid")
    return tuple(groups)
