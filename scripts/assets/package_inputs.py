"""核对固定产品索引与标准包需求；只消费已选材料，不查询 Git、网络或执行宿主工具。"""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any

from agent_contracts.deployment.package import (
    DEPLOYMENT_PACKAGE_DESCRIPTION,
    DeploymentPackage,
    decode_deployment_package,
    parse_package_platform,
)
from agent_contracts.foundation.strict_json import canonical_json_bytes, loads_strict_json
from scripts.assets.files import AssetResult, asset_path, checked_root, group_files, status_group
from scripts.assets.groups import AssetFile, AssetGroup, AssetReference
from scripts.assets.locked_inputs import AssetPreparationError, canonical_digest, decode_json, safe_relative_path
from scripts.assets.locked_inputs import read_bytes as _read_bytes
from scripts.assets.materialization import materialize_group
from scripts.common.release_identity import require_document_contract_version
from scripts.common.source_urls import parse_https_source
from scripts.common.stable_file_input import (
    StableFileInputError,
    _bind_parent_chain,
    _mutation_stamp,
    _ParentBinding,
    _read_regular_file_metadata,
    _validate_parent_bindings,
    open_stable_regular_file_descriptor,
)

INDEX_NAME = "index.json"
INDEX_SCHEMA = "lyraflockOfflineDistribution/v2"
MAX_INDEX_BYTES = 16 * 1024**2
MAX_RELEASE_ASSET_BYTES = 2 * 1024**3 - 1
_SHA = re.compile(r"[0-9a-f]{64}")
_COMMIT = re.compile(r"[0-9a-f]{40}")
_REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


class DistributionError(RuntimeError):
    """以不含响应正文或凭据的类别报告分发失败。"""

    status = "failed"


def load_local_index(
    path: Path, *, repository: str | None = None, source: str | None = None,
    reader: Callable[[Path], bytes] | None = None,
) -> dict[str, Any]:
    """读取受信交付的固定描述，不查询 Git、凭据、远端或当前源码模板。

    可选身份约束来自调用方已冻结的选择；未提供时仍校验描述自身的完整身份。
    """
    raw = _read_bytes(path, max_bytes=MAX_INDEX_BYTES, reader=reader)
    return validate_index(raw, repository=repository, source=source)


def package_index_path(package: DeploymentPackage, asset_root: Path) -> Path:
    """安装包只定位其描述摘要对应的固定索引，不扫描资产根或其它发行。"""
    return _description_index_path(asset_root, package.description_digest)


def _description_index_path(asset_root: Path, digest: str) -> Path:
    """按已计算的包描述摘要定位保留索引。"""
    return asset_path(asset_root, f".releases/packages/{digest}/{INDEX_NAME}")


def load_package_index(
    package: DeploymentPackage, asset_root: Path, *, path: Path | None = None, repository: str | None = None,
    reader: Callable[[Path], bytes] | None = None,
) -> dict[str, Any]:
    """将 v2 产品索引与包的版本、源码、描述、变体和原资源选择闭合；只读且无需 Git。"""
    description = package.canonical_bytes()
    digest = hashlib.sha256(description).hexdigest()
    index = load_local_index(path if path is not None else _description_index_path(asset_root, digest),
                             repository=repository, source=package.source["commit"], reader=reader)
    has_runtime = any(
        item["kind"] == "runtime-package" and item["description_sha256"] == digest
        and item["platform"] == dict(package.platform) and sorted(item["modules"]) == sorted(package.modules)
        for item in index["artifacts"]
    )
    has_description = any(
        item["kind"] == "package-description" and item["sha256"] == digest and item["size_bytes"] == len(description)
        for item in index["artifacts"]
    )
    if index["release_version"] != package.release_version or not has_runtime or not has_description:
        raise DistributionError("release_package_index_mismatch")
    identities = {(item["platform"], item["module"], item["input_id"]) for item in index["groups"]}
    if any((item["platform"], item["module"], item["input_id"]) not in identities for item in package.resources):
        raise DistributionError("release_package_resource_missing")
    return index


def _validate_index_artifacts(artifacts: object) -> None:
    """核对附件的精确成员描述；包引用描述摘要，根索引不引用自身。"""
    if not isinstance(artifacts, list) or len(artifacts) >= 1000:
        raise ValueError
    names: set[str] = set()
    descriptions: set[str] = set()
    packages: list[str] = []
    variants: set[tuple[str, str, str, tuple[str, ...]]] = set()
    summaries = 0
    common = {"name", "kind", "size_bytes", "sha256"}
    for item in artifacts:
        if not isinstance(item, dict):
            raise ValueError
        kind = item.get("kind")
        fields = common | ({"platform", "modules", "description_sha256"} if kind == "runtime-package" else set())
        if (
            kind not in {"bootstrap", "package-description", "runtime-package", "verification-summary"}
            or set(item) != fields
            or not isinstance(item["name"], str)
            or not safe_relative_path(item["name"])
            or "/" in item["name"]
            or item["name"] == INDEX_NAME or item["name"] in names
            or type(item["size_bytes"]) is not int
            or not 0 < item["size_bytes"] <= MAX_RELEASE_ASSET_BYTES
            or not isinstance(item["sha256"], str)
            or _SHA.fullmatch(item["sha256"]) is None
        ):
            raise ValueError
        names.add(item["name"])
        if kind == "package-description":
            if item["sha256"] in descriptions or item["size_bytes"] > MAX_INDEX_BYTES:
                raise ValueError
            descriptions.add(item["sha256"])
        if kind == "verification-summary":
            summaries += 1
            if summaries > 1 or item["size_bytes"] > MAX_INDEX_BYTES:
                raise ValueError
        if kind == "runtime-package":
            platform = parse_package_platform(item["platform"])
            modules = item["modules"]
            if (
                not isinstance(modules, list) or not modules
                or any(not isinstance(value, str) or not safe_relative_path(value) for value in modules)
                or len(set(modules)) != len(modules)
                or not isinstance(item["description_sha256"], str)
                or _SHA.fullmatch(item["description_sha256"]) is None
            ):
                raise ValueError
            variant = (platform["os"], platform["architecture"], platform["runtime_mode"], tuple(sorted(modules)))
            if variant in variants:
                raise ValueError
            variants.add(variant)
            packages.append(item["description_sha256"])
    if not packages or len(packages) != len(set(packages)) or set(packages) != descriptions:
        raise ValueError


def validate_index(
    raw: bytes, *, repository: str | None = None, source: str | None = None, release_version: str | None = None,
) -> dict[str, Any]:
    """严格核验固定产品索引；产品身份与安装描述必须完整，未知字段不透传。

    参数:
        raw（bytes）表示需要重新计算身份的完整原始字节。
        repository（str | None）表示调用方限定的 GitHub owner/name；省略时核验索引自身的仓库归属。
        source（str | None）表示调用方限定的完整源码提交 SHA；省略时核验索引自身的提交身份。
        release_version（str | None）表示产品标签的版本约束；为空时仍校验索引中的产品版本。

    返回:
        dict[str, Any]: 通过仓库、源码和组引用结构核验的索引。
    """
    try:
        if len(raw) > MAX_INDEX_BYTES:
            raise ValueError
        value = decode_json(raw)
        repository = value["repository"] if repository is None else repository
        source = value["source_commit"] if source is None else source
        if not isinstance(repository, str) or not isinstance(source, str):
            raise ValueError
        keys = {"schema", "repository", "source_commit", "groups", "release_version", "artifacts"}
        if (
            set(value) != keys
            or value["schema"] != INDEX_SCHEMA
            or _REPOSITORY.fullmatch(repository) is None
            or _COMMIT.fullmatch(source) is None
            or value["repository"] != repository
            or value["source_commit"] != source
            or not isinstance(value["groups"], list)
        ):
            raise ValueError
        require_document_contract_version(f"v{value['release_version']}")
        if release_version is not None and value["release_version"] != release_version:
            raise ValueError
        _validate_index_artifacts(value["artifacts"])
        group_keys: set[tuple[str, str]] = set()
        for group in value["groups"]:
            if not isinstance(group, dict) or set(group) != {"platform", "module", "input_id", "artifact"}:
                raise ValueError
            if any(not isinstance(item, str) for item in group.values()):
                raise ValueError
            if not safe_relative_path(group["module"]) or not safe_relative_path(group["platform"]):
                raise ValueError
            if _SHA.fullmatch(group["input_id"]) is None:
                raise ValueError
            prefix = f"ghcr.io/{repository.lower()}-assets@sha256:"
            if not group["artifact"].startswith(prefix) or _SHA.fullmatch(group["artifact"][len(prefix):]) is None:
                raise ValueError
            key = (group["platform"], group["module"])
            if key in group_keys:
                raise ValueError
            group_keys.add(key)
        return value
    except (ValueError, TypeError, KeyError, AttributeError, AssetPreparationError, RecursionError) as error:
        raise DistributionError("release_index_invalid") from error


def select_artifact(index: Mapping[str, Any], group: AssetGroup) -> str:
    """同一来源中查找所选组；输入改变只报对应组未发布，不尝试历史版本。

    参数:
        index（Mapping[str, Any]）表示已与精确源码及仓库绑定的分发索引。
        group（AssetGroup）表示接收端从原锁独立计算的单个资产组。

    返回:
        str: 与该组输入身份精确相符的固定 GHCR 摘要引用。
    """
    if any(
        ref.source_lock == "git" and ref.selector == "source_commit"
        and ref.digest != canonical_digest(index["source_commit"]) for ref in group.references
    ):
        raise DistributionError("project_image_release_source_mismatch")
    matches = [item for item in index["groups"] if (item["platform"], item["module"]) == (group.platform, group.module)]
    if len(matches) != 1:
        raise DistributionError(f"asset_group_unpublished:{group.module}")
    if matches[0]["input_id"] != group.input_id:
        raise DistributionError(f"asset_inputs_changed:{group.module}")
    return str(matches[0]["artifact"])


def _object(value: object, fields: set[str]) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != fields:
        raise AssetPreparationError("package_resource_requirements_invalid")
    return value


def _text(value: object) -> str:
    if not isinstance(value, str) or not value or any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise AssetPreparationError("package_resource_requirements_invalid")
    return value


def decode_package_resource(
    raw: bytes, resource: Mapping[str, str], *, source_commit: str,
) -> AssetGroup:
    """重建原规划器的输入身份；传输 URL 不改变原组摘要，未知字段不能进入消费。"""

    document = _object(loads_strict_json(raw.decode("utf-8")), set(AssetGroup.__dataclass_fields__))
    if any(document[name] != resource[name] for name in ("platform", "module", "input_id")):
        raise AssetPreparationError("package_resource_identity_mismatch")
    if not isinstance(document["files"], list) or not isinstance(document["references"], list):
        raise AssetPreparationError("package_resource_requirements_invalid")
    files = []
    for value in document["files"]:
        item = _object(value, set(AssetFile.__dataclass_fields__))
        for name in ("relative_path", "digest", "hash_algorithm"):
            _text(item[name])
        url = item["url"]
        if url is not None:
            parsed = parse_https_source(_text(url))
            if parsed is None or parsed.fragment:
                raise AssetPreparationError("package_resource_url_invalid")
        files.append(AssetFile(**item))
    references = []
    for value in document["references"]:
        item = _object(value, set(AssetReference.__dataclass_fields__))
        lock, selector, digest = (_text(item[name]) for name in ("source_lock", "selector", "digest"))
        if (not safe_relative_path(lock) or re.fullmatch(r"[0-9a-f]{64}", digest) is None
                or (lock == "git" and selector != "source_commit")):
            raise AssetPreparationError("package_resource_reference_invalid")
        references.append(AssetReference(lock, selector, digest))
        if lock == "git" and digest != canonical_digest(source_commit):
            raise AssetPreparationError("package_resource_source_mismatch")
    if (not references or len({(item.source_lock, item.selector) for item in references}) != len(references)):
        raise AssetPreparationError("package_resource_reference_invalid")
    group = AssetGroup.from_inputs(resource["platform"], resource["module"], files, references)
    if group.input_id != resource["input_id"]:
        raise AssetPreparationError("package_resource_input_mismatch")
    if raw != canonical_json_bytes(asdict(group)) + b"\n":
        raise AssetPreparationError("package_resource_requirements_not_canonical")
    return group


@contextmanager
def _fixed_metadata(reader: Callable[[Path], bytes] | None) -> Iterator[Callable[[Path], bytes]]:
    """小材料只读一次；操作结束复核文件及父链，Windows 保持原只读排他句柄。"""

    contents: dict[Path, bytes] = {}
    identities: dict[Path, os.stat_result] = {}
    parents: dict[Path, _ParentBinding] = {}
    try:
        with ExitStack() as stack:
            def fixed(path: Path) -> bytes:
                if path in contents:
                    return contents[path]
                path.lstat()  # 初次真实缺件保留 FileNotFoundError，不能吞成内容损坏。
                bindings = _bind_parent_chain(path)
                before = _read_regular_file_metadata(path, max_bytes=MAX_INDEX_BYTES, allow_empty=True)
                if os.name == "nt":
                    descriptor = open_stable_regular_file_descriptor(path)
                    stack.callback(os.close, descriptor)
                    if not os.path.samestat(before, os.fstat(descriptor)):
                        raise StableFileInputError("package_metadata_changed")
                content = _read_bytes(path, max_bytes=MAX_INDEX_BYTES, reader=reader)
                after = _read_regular_file_metadata(path, max_bytes=MAX_INDEX_BYTES, allow_empty=True)
                _validate_parent_bindings(bindings)
                if (not os.path.samestat(before, after) or _mutation_stamp(before) != _mutation_stamp(after)
                        or before.st_mode != after.st_mode):
                    raise StableFileInputError("package_metadata_changed")
                for binding in bindings:
                    original = parents.setdefault(binding.path, binding)
                    if not os.path.samestat(original.metadata, binding.metadata):
                        raise StableFileInputError("package_metadata_parent_changed")
                identities[path], contents[path] = before, content
                return content

            yield fixed
            _validate_parent_bindings(tuple(parents.values()))
            for path, before in identities.items():
                after = _read_regular_file_metadata(path, max_bytes=MAX_INDEX_BYTES, allow_empty=True)
                if (not os.path.samestat(before, after) or _mutation_stamp(before) != _mutation_stamp(after)
                        or before.st_mode != after.st_mode):
                    raise StableFileInputError("package_metadata_changed")
    except StableFileInputError as error:
        raise AssetPreparationError("package_resource_inputs_changed") from error


@contextmanager
def open_package_inputs(
    package_root: Path, expected_description_sha256: str | None = None,
    read_bytes: Callable[[Path], bytes] | None = None,
) -> Iterator[tuple[DeploymentPackage, tuple[AssetGroup, ...], Callable[[Path], bytes]]]:
    """固定包描述和资源需求，按描述中的摘要核对解析器实际读取的包内小文件。"""

    checked_root(package_root)
    if expected_description_sha256 is not None and (
        not isinstance(expected_description_sha256, str)
        or re.fullmatch(r"[0-9a-f]{64}", expected_description_sha256) is None
    ):
        raise AssetPreparationError("package_description_digest_invalid")
    with _fixed_metadata(read_bytes) as captured:
        description = package_root / DEPLOYMENT_PACKAGE_DESCRIPTION
        raw = captured(description)
        package = decode_deployment_package(raw)
        if raw != package.canonical_bytes() or (
            expected_description_sha256 is not None and hashlib.sha256(raw).hexdigest() != expected_description_sha256
        ):
            raise AssetPreparationError("package_description_digest_mismatch")
        members = {item.path: item for item in package.files}
        verified = {description}

        def fixed_bytes(path: Path) -> bytes:
            if path in verified:
                return captured(path)
            member = None
            if path.is_relative_to(package_root):
                relative = path.relative_to(package_root).as_posix()
                member = members.get(relative)
                if member is None:
                    raise AssetPreparationError("package_resource_source_not_declared")
                if member.size_bytes > MAX_INDEX_BYTES:
                    raise AssetPreparationError("package_resource_source_too_large")
            try:
                content = captured(path)
            except FileNotFoundError as error:
                if member is not None:
                    raise AssetPreparationError("package_resource_member_missing") from error
                raise
            if member is not None and (
                len(content) != member.size_bytes or hashlib.sha256(content).hexdigest() != member.sha256
            ):
                raise AssetPreparationError("package_resource_member_mismatch")
            verified.add(path)
            return content

        groups = tuple(
            decode_package_resource(fixed_bytes(asset_path(package_root, item["requirements"])), item,
                                    source_commit=package.source["commit"])
            for item in package.resources
        )
        yield package, groups, fixed_bytes


def _materialized(
    group: AssetGroup, package_root: Path, asset_root: Path, reader: Callable[[Path], bytes],
    *, verify_payload: bool, index: Mapping[str, Any] | None,
) -> AssetGroup:
    if group.files:
        return group
    manifest = None
    if any(item.source_lock == "git" for item in group.references) and index is not None:
        manifest = select_artifact(index, group).rpartition("@")[2]
    return materialize_group(
        group, package_root, asset_path(asset_root, f"{group.relative_root}/entry").parent,
        verify_payload=verify_payload, reader=reader, published_manifest=manifest,
    )


def _retained_index(
    package: DeploymentPackage, asset_root: Path, reader: Callable[[Path], bytes],
) -> Mapping[str, Any] | None:
    try:
        return load_package_index(package, asset_root, reader=reader)
    except FileNotFoundError:
        return None
    except DistributionError as error:
        raise AssetPreparationError(str(error)) from error


def package_resource_groups(
    package_root: Path, *, expected_description_sha256: str, asset_root: Path | None = None,
    read_bytes: Callable[[Path], bytes] | None = None,
) -> tuple[AssetGroup, ...]:
    """核对冻结需求；提供资产根时仅展开已核小型清单，不读取大载荷或创建目录。

    缺少清单的组保留空 files，不能据此认定准备完成。read_bytes 可复用同一次导出采集，包内输入
    仍逐件比对描述成员摘要；外部 OCI 与快照元数据仍由原锁验证器解释。
    """

    with open_package_inputs(package_root, expected_description_sha256, read_bytes) as (package, groups, reader):
        if asset_root is None:
            return groups
        if not asset_root.is_absolute() or asset_root.resolve() != asset_root:
            raise AssetPreparationError("asset_root_invalid")
        index = _retained_index(package, asset_root, reader)
        result = []
        for group in groups:
            try:
                result.append(_materialized(group, package_root, asset_root, reader, verify_payload=False, index=index))
            except FileNotFoundError:
                result.append(group)
        return tuple(result)


def status_package_resources(
    package_root: Path, asset_root: Path, *, expected_description_sha256: str,
) -> tuple[tuple[AssetGroup, tuple[AssetResult, ...]], ...]:
    """恢复准备时核验当前资源；成功物化的组复用同次验证，不再次散列完整镜像。

    本函数不安装、下载或执行工具。缺小型清单保留 metadata_missing；已具备清单但载荷缺损时，
    返回原逐文件状态，管理材料可以继续保留而不宣称业务已可启动。
    """

    with open_package_inputs(package_root, expected_description_sha256) as (package, groups, reader):
        if not asset_root.is_absolute() or asset_root.resolve() != asset_root:
            raise AssetPreparationError("asset_root_invalid")
        index = _retained_index(package, asset_root, reader)
        result = []
        for group in groups:
            if group.files:
                result.append((group, status_group(group, asset_root=asset_root)))
                continue
            try:
                observed = _materialized(group, package_root, asset_root, reader, verify_payload=False, index=index)
            except FileNotFoundError:
                result.append((group, status_group(group, asset_root=asset_root)))
                continue
            try:
                verified = _materialized(group, package_root, asset_root, reader, verify_payload=True, index=index)
            except (OSError, AssetPreparationError):
                states = status_group(observed, asset_root=asset_root)
                if all(item.status == "ready" for item in states):
                    raise
                result.append((observed, states))
            else:
                if verified != observed:
                    raise AssetPreparationError("package_resource_metadata_changed")
                states = tuple(AssetResult(item.relative_path, "ready") for item in group_files(verified))
                result.append((verified, states))
        return tuple(result)
