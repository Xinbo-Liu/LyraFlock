"""按原锁准备 OCI 原始字节；复用精确本地来源，显式联网时才以匿名 ORAS 补齐缺件。"""

from __future__ import annotations

import hashlib
import os
import tempfile
from collections.abc import Callable, Sequence
from contextlib import ExitStack, suppress
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from scripts.assets.files import (
    _copy_source,
    _publish,
    asset_path,
    checked_root,
    find_previous_file,
    previous_group_roots,
)
from scripts.assets.groups import AssetFile, AssetGroup
from scripts.assets.locked_inputs import AssetPreparationError, decode_json, regular_digest, require_sha256
from scripts.assets.oci_components import (
    ComponentSource,
    component_blobs,
    component_index,
    component_layout_index,
    component_sources,
    materialize_component_group,
)

if TYPE_CHECKING:
    from scripts.assets.distribution import Oras


_JSON_BYTES = 16 * 1024**2
_LAYOUT = b'{"imageLayoutVersion":"1.0.0"}'


def _verify(path: Path, digest: str | None, size: int | None, *, metadata: bool) -> bytes:
    """同一稳定句柄核完整字节，保留无权限与缺失的原始区别，损坏绝不视为缺件。"""
    chunks: list[bytes] = []
    try:
        actual = regular_digest(
            path, maximum_bytes=size if size is not None else _JSON_BYTES,
            expected_bytes=size, captured=chunks if metadata else None,
        )
    except (OSError, AssetPreparationError) as error:
        cause: BaseException | None = error
        while cause is not None:
            if isinstance(cause, PermissionError):
                raise AssetPreparationError("oci_source_permission_denied") from error
            cause = cause.__cause__
        raise
    if digest is not None and actual != require_sha256(digest):
        raise AssetPreparationError("hash_mismatch")
    return b"".join(chunks)


def prepare_component_group(
    group: AssetGroup,
    source_root: Path,
    asset_root: Path,
    run_root: Path,
    *,
    source_group_roots: Sequence[Path] = (),
    source_blob_roots: Sequence[Path] = (),
    previous_sources: Sequence[Path] = (),
    allow_download: bool = False,
    oras_binary: Callable[[], Path] | None = None,
    transfer_timeout: float = 300,
    reader: Callable[[Path], bytes] | None = None,
) -> AssetGroup:
    """复用原布局及 blob 后才补缺件；保留原 index，单平台来源只生成本地定位 index。

    发布争用仍按原锁核验目标字节；本地定位文件由完整 OCI 闭包核对其指向与布局格式。

    参数:
        group（AssetGroup）表示从原锁规划的 Linux OCI 组。
        source_root（Path）表示拥有供应链或候选锁的仓库根。
        asset_root（Path）表示已存在的持久资产根，输出位于组的 relative_root。
        run_root（Path）表示同文件系统的临时根，仅本次临时文件会被清理。
        source_group_roots（Sequence[Path]）表示组件子目录所在的既有标准布局组根。
        source_blob_roots（Sequence[Path]）表示显式原始 SHA256 根，只尝试平铺和 registry 两种精确叶。
        previous_sources（Sequence[Path]）表示明确统一来源根中的旧同用途组，只按当前所需摘要复用成员。
        allow_download（bool）表示是否允许从原锁的仓库匿名补齐确切缺件，默认离线。
        oras_binary（Callable[[], Path] | None）表示缺件下载首次发生时取得已校验 ORAS 的延迟入口。
        transfer_timeout（float）表示一次 ORAS 操作的总秒预算；较大层只能由调用方显式给定有限正预算。
    返回:
        AssetGroup: 所有字节通过原 OCI 闭包核验后的可消费组；失败不覆盖或删除已有来源。
    """
    sources = component_sources(group, source_root, reader=reader)
    asset_root, run_root = checked_root(asset_root), checked_root(run_root)
    roots = tuple(checked_root(root) for root in source_group_roots)
    blob_roots = tuple(checked_root(root) for root in source_blob_roots)
    previous = (*previous_group_roots(group, asset_root), *(checked_root(root) for root in previous_sources))
    if asset_root.stat().st_dev != run_root.stat().st_dev:
        raise AssetPreparationError("asset_run_filesystem_mismatch")

    # 完整离线复用不需要解析工具，更不会读取用户已有的 Docker/GHCR 认证配置。
    with ExitStack() as stack:
        client: Oras | None = None
        verified_members: dict[str, Path] = {}

        def fetch(source: ComponentSource, digest: str, destination: Path, kind: Literal["manifest", "blob"]) -> None:
            nonlocal client
            if not allow_download:
                raise AssetPreparationError("oci_source_missing")
            from scripts.assets.distribution import Oras
            from scripts.assets.package_inputs import DistributionError

            if client is None:
                if oras_binary is None:
                    raise AssetPreparationError("oci_tool_missing")
                binary = oras_binary()
                directory = Path(stack.enter_context(
                    tempfile.TemporaryDirectory(prefix="oci-anonymous-", dir=run_root)
                ))
                configuration = directory / "config.json"
                with configuration.open("xb") as stream:
                    stream.write(b'{"auths":{}}')
                os.chmod(configuration, 0o600)
                client = Oras(binary, configuration=configuration, transfer_timeout=transfer_timeout)
            reference = source.reference.rsplit("@", 1)[0] + "@" + digest
            try:
                client.raw([kind, "fetch", "--output", str(destination), reference])
            except DistributionError as error:
                codes = {
                    "registry_authentication_denied": "oci_source_permission_denied",
                    "registry_artifact_missing": "oci_source_missing",
                }
                raise AssetPreparationError(codes.get(str(error), "oci_source_transport_failed")) from error

        def _acquire(
            source: ComponentSource, relative: str, digest: str, size: int | None,
            *, kind: Literal["manifest", "blob"], metadata: bool,
        ) -> bytes:
            target_relative = f"{group.relative_root}/{relative}"
            target = asset_path(asset_root, target_relative)
            try:
                raw = _verify(target, digest, size, metadata=metadata)
            except FileNotFoundError:
                pass
            else:
                verified_members.setdefault(digest, target)
                return raw
            # 同次组内已有组件验证过的原件可复制复用；不写第二个全局 blob 索引。
            candidates = [verified_members[digest]] if digest in verified_members else []
            candidates.extend(asset_path(root, relative) for root in roots)
            hex_digest = require_sha256(digest)
            for root in blob_roots:
                candidates.extend((
                    asset_path(root, hex_digest),
                    asset_path(root, f"{hex_digest[:2]}/{hex_digest}/data"),
                ))
            original: Path | None = None
            for candidate in candidates:
                try:
                    _verify(candidate, digest, size, metadata=False)
                except FileNotFoundError:
                    continue
                original = candidate
                break
            if original is None:
                original = find_previous_file(
                    AssetFile(relative, hex_digest, maximum_bytes=max(1, size) if size is not None else _JSON_BYTES),
                    previous,
                )
            with tempfile.TemporaryDirectory(prefix="oci-member-", dir=run_root) as temporary:
                staged = Path(temporary) / "payload"
                if original is not None:
                    _copy_source(original, staged, maximum_bytes=size if size is not None else _JSON_BYTES)
                else:
                    fetch(source, digest, staged, kind)
                raw = _verify(staged, digest, size, metadata=metadata)
                try:
                    _publish(staged, asset_root, target_relative)
                except FileExistsError:
                    raw = _verify(target, digest, size, metadata=metadata)
                verified_members.setdefault(digest, target)
                return raw

        def acquire(
            source: ComponentSource, relative: str, digest: str, size: int | None,
            *, kind: Literal["manifest", "blob"], metadata: bool,
        ) -> bytes:
            # 仅增加调用方已知的组件相对叶；不输出 registry 响应或宿主绝对路径。
            try:
                return _acquire(source, relative, digest, size, kind=kind, metadata=metadata)
            except AssetPreparationError as error:
                raise AssetPreparationError(f"{error}:{relative}") from error
            except PermissionError as error:
                raise AssetPreparationError(f"oci_source_permission_denied:{relative}") from error
            except OSError as error:
                raise AssetPreparationError(f"oci_source_changed:{relative}") from error

        for source in sources:
            component = source.component
            relative = f"{group.relative_root}/{component}/oci-layout"
            target = asset_path(asset_root, relative)
            # 标准布局声明不是来源内容身份；已有源声明仍必须合法，不能静默覆盖。
            paths = [target, *(asset_path(root, f"{component}/oci-layout") for root in roots)]
            present = False
            for path in paths:
                try:
                    layout = _verify(path, None, None, metadata=True)
                except FileNotFoundError:
                    continue
                if decode_json(layout) != {"imageLayoutVersion": "1.0.0"}:
                    raise AssetPreparationError("oci_layout_invalid")
                if path == target:
                    present = True
                    break
            pending_index: bytes | None = None
            if source.index_digest is not None:
                index = acquire(
                    source, f"{component}/index.json", source.index_digest, None, kind="manifest", metadata=True
                )
                lock, manifest_size = component_index(source, index)
                manifest = acquire(
                    source, f"{component}/blobs/sha256/{lock.linux_amd64_manifest_digest[7:]}",
                    lock.linux_amd64_manifest_digest, manifest_size, kind="manifest", metadata=True,
                )
            else:
                assert source.manifest_digest is not None
                index_target = asset_path(asset_root, f"{group.relative_root}/{component}/index.json")
                candidates = [index_target, *(asset_path(root, f"{component}/index.json") for root in roots)]
                retained = False
                existing_index: bytes | None = None
                expected_size: int | None = None
                for path in candidates:
                    try:
                        existing = _verify(path, None, None, metadata=True)
                    except FileNotFoundError:
                        continue
                    _, expected_size = component_index(source, existing)
                    existing_index = existing
                    retained = path == index_target
                    break
                manifest = acquire(
                    source, f"{component}/blobs/sha256/{source.manifest_digest[7:]}",
                    source.manifest_digest, expected_size, kind="manifest", metadata=True,
                )
                index = existing_index if existing_index is not None else component_layout_index(source, manifest)
                lock, _ = component_index(source, index)
                if not retained:
                    pending_index = index
            config, layers = component_blobs(lock, manifest)
            config_raw = acquire(
                source, f"{component}/blobs/sha256/{config.digest[7:]}", config.digest, config.size,
                kind="blob", metadata=True,
            )
            configuration = decode_json(config_raw)
            if configuration.get("os") != "linux" or configuration.get("architecture") != "amd64":
                raise AssetPreparationError("platform_mismatch")
            for layer in layers:
                acquire(
                    source, f"{component}/blobs/sha256/{layer.digest[7:]}", layer.digest, layer.size,
                    kind="blob", metadata=False,
                )
            if pending_index is not None:
                with tempfile.TemporaryDirectory(prefix="oci-index-", dir=run_root) as temporary:
                    staged = Path(temporary) / "payload"
                    staged.write_bytes(pending_index)
                    _verify(staged, "sha256:" + hashlib.sha256(pending_index).hexdigest(),
                            len(pending_index), metadata=False)
                    with suppress(FileExistsError):
                        _publish(staged, asset_root, f"{group.relative_root}/{component}/index.json")
            if not present:
                with tempfile.TemporaryDirectory(prefix="oci-layout-", dir=run_root) as temporary:
                    staged = Path(temporary) / "payload"
                    staged.write_bytes(_LAYOUT)
                    _verify(staged, "sha256:" + hashlib.sha256(_LAYOUT).hexdigest(), len(_LAYOUT), metadata=False)
                    with suppress(FileExistsError):
                        _publish(staged, asset_root, relative)
    return materialize_component_group(group, source_root, asset_root / group.relative_root, reader=reader)
