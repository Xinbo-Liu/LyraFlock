"""按原 Caddy 版本和构建镜像物化准备态 Go 模块缓存，不下载或推断构建已通过。"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from scripts.assets.files import asset_path, snapshot_group_files
from scripts.assets.groups import AssetGroup, AssetReference
from scripts.assets.locked_inputs import (
    AssetPreparationError,
    decode_json,
    read_bytes,
    read_catalog,
    read_json,
    safe_relative_path,
)

_MANIFEST = "go-cache-manifest.json"


def _inputs(
    source_root: Path, platform: str, spec: Mapping[str, object],
    *, reader: Callable[[Path], bytes] | None = None,
) -> tuple[str, str, str, tuple[AssetReference, ...]]:
    """只读取所选工具的原快照、版本字段和构建镜像，不加载知识库候选。"""

    tool, builder, build_module = spec.get("tool"), spec.get("builder_image"), spec.get("build_module")
    if (
        spec.get("kind") != "go-cache" or platform != "linux/amd64"
        or not isinstance(tool, str) or not safe_relative_path(tool) or "/" in tool
        or not isinstance(builder, str) or not safe_relative_path(builder) or "/" in builder
        or not isinstance(build_module, str) or not safe_relative_path(build_module)
    ):
        raise AssetPreparationError("go_cache_declaration_invalid")
    supply = read_json(source_root / "release/supply-chain.lock.json", reader=reader)
    try:
        declaration = supply["native_tools"][tool]
        digest = declaration["platforms"][platform]["manifest_sha256"]
        pointer = declaration["version_source"]
        builder_image = supply["container_images"][builder]
        version = supply["source_tools"][tool]
    except (KeyError, TypeError) as error:
        raise AssetPreparationError("go_cache_not_locked") from error
    if (
        not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None
        or pointer != f"release/supply-chain.lock.json#/source_tools/{tool}"
        or not isinstance(builder_image, str)
        or re.fullmatch(r"[^\s@]+@sha256:[0-9a-f]{64}", builder_image) is None
    ):
        raise AssetPreparationError("go_cache_lock_invalid")
    if not isinstance(version, str) or re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version) is None:
        raise AssetPreparationError("go_cache_version_invalid")
    return digest, "v" + version, builder_image, (
        AssetReference.from_value("release/supply-chain.lock.json", f"native_tools/{tool}/{platform}", digest),
        AssetReference.from_value("release/supply-chain.lock.json", f"source_tools/{tool}", version),
        AssetReference.from_value("release/supply-chain.lock.json", f"container_images/{builder}", builder_image),
        *(
            AssetReference.from_value(
                f"{build_module}/{name}", "sha256",
                hashlib.sha256(read_bytes(source_root / build_module / name, max_bytes=1024**2,
                                          reader=reader)).hexdigest(),
            )
            for name in ("go.mod", "go.sum")
        ),
    )


def plan_go_cache_group(
    source_root: Path, platform: str, module: str, spec: Mapping[str, object],
) -> AssetGroup:
    """从工具、镜像、缓存清单和项目 Go 锁规划输入，尚未物化时不声称缓存已经具备。

    参数:
        source_root（Path）表示供应链锁和模块声明所在的源码根。
        platform（str）表示已选择的构建平台。
        module（str）表示唯一 catalog 中的 Go 缓存用途。
        spec（Mapping[str, object]）表示该用途选择的原工具和构建镜像键。
    返回:
        AssetGroup: 尚待固定清单物化、身份由原锁片段决定的资产组。
    """

    _, _, _, references = _inputs(source_root, platform, spec)
    return AssetGroup.from_inputs(platform, module, (), references)


def materialize_go_cache_group(
    group: AssetGroup, source_root: Path, group_root: Path, *, verify_payload: bool = True,
    reader: Callable[[Path], bytes] | None = None, catalog: Mapping[str, Any] | None = None,
) -> AssetGroup:
    """核对原清单、Go 源锁和普通缓存字节，保持输入身份，不安装或运行 Go。

    参数:
        group（AssetGroup）表示原 catalog 和供应链引用规划的资产组。
        source_root（Path）表示当前源码与唯一供应链锁的根。
        group_root（Path）表示固定清单和原生缓存文件所在的实际目录。
        catalog 表示本次来源已读取的模块目录，独立展开时通过 reader 取得。
        verify_payload（bool）为假时仅核原清单和 Go 模块声明，不扫描缓存正文。
        reader 表示清单、供应链锁及 Go 模块声明的固定字节读取器；为空时稳定读取对应文件。
    返回:
        AssetGroup: 保留原输入摘要和固定文件集；轻量模式只表达原清单要求。
    """

    if catalog is None:
        catalog = read_catalog(source_root, reader=reader)
    spec = catalog["modules"].get(group.module, {})
    if group.platform not in spec.get("platforms", catalog["platforms"]):
        raise AssetPreparationError("go_cache_platform_invalid")
    digest, version, image, references = _inputs(source_root, group.platform, spec, reader=reader)
    expected = AssetGroup.from_inputs(group.platform, group.module, (), references)
    if (group.input_id, group.references) != (expected.input_id, expected.references):
        raise AssetPreparationError("go_cache_reference_mismatch")
    raw = read_bytes(asset_path(group_root, _MANIFEST), max_bytes=4 * 1024**2, reader=reader)
    if hashlib.sha256(raw).hexdigest() != digest:
        raise AssetPreparationError("go_cache_manifest_hash_mismatch")
    manifest = decode_json(raw)
    upstream, rows = manifest.get("upstream"), manifest.get("files")
    if (
        set(manifest) != {"schema", "tool", "platform", "state", "upstream", "builder_image", "files"}
        # 清单的格式身份与完整字节由供应链摘要共同固定。
        or manifest["schema"] != "itsGoModuleCacheSnapshot/v1"
        or manifest["tool"] != spec["tool"] or manifest["platform"] != group.platform
        or manifest["state"] != "prepared" or manifest["builder_image"] != image
        or not isinstance(upstream, dict) or set(upstream) != {"module", "version", "go_mod", "go_sum"}
        or upstream["version"] != version
        or upstream["go_mod"] != "source/go.mod" or upstream["go_sum"] != "source/go.sum"
        or not isinstance(upstream["module"], str) or not safe_relative_path(upstream["module"])
        or not isinstance(rows, list) or not rows
    ):
        raise AssetPreparationError("go_cache_manifest_invalid")
    # 缓存锁是当前 Go 进程的本机协调对象；不能由资料快照分发或伪造。
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("path"), str):
            raise AssetPreparationError("go_cache_member_invalid")
        name = row["path"]
        if (
            name not in {"source/go.mod", "source/go.sum"} and not name.startswith("cache/download/")
            or name.endswith(".lock") or row.get("executable") is not False
        ):
            raise AssetPreparationError("go_cache_member_invalid")
    actual = snapshot_group_files(group, group_root, _MANIFEST, raw, rows, verify_payload=verify_payload, reader=reader)
    names = {item.relative_path for item in actual.files}
    if not {"source/go.mod", "source/go.sum"} <= names or not any(
        name.startswith("cache/download/") for name in names
    ):
        raise AssetPreparationError("go_cache_source_missing")
    go_mod_bytes = read_bytes(asset_path(group_root, "source/go.mod"), max_bytes=1024**2, reader=reader)
    go_mod_file = next(item for item in actual.files if item.relative_path == "source/go.mod")
    if hashlib.sha256(go_mod_bytes).hexdigest() != go_mod_file.digest:
        raise AssetPreparationError("hash_mismatch")
    go_mod = go_mod_bytes.decode("utf-8")
    declarations = re.findall(r"(?m)^module[ \t]+([^\s]+)[ \t]*$", go_mod)
    if declarations != [upstream["module"]]:
        raise AssetPreparationError("go_cache_module_mismatch")
    # Go proxy 对模块路径的大写 ASCII 使用 !小写转义；此处只定位主模块，不解析 MVS 依赖。
    escaped_module = "".join("!" + char.lower() if "A" <= char <= "Z" else char for char in upstream["module"])
    proxy_mod = f"cache/download/{escaped_module}/@v/{version}.mod"
    if proxy_mod not in names:
        raise AssetPreparationError("go_cache_main_module_missing")
    if read_bytes(asset_path(group_root, proxy_mod), max_bytes=1024**2, reader=reader) != go_mod_bytes:
        raise AssetPreparationError("go_cache_main_module_mismatch")
    # 构建先由官方 sumdb 认证主模块原件，再消费该原件内的 go.mod/go.sum；
    # source/go.sum 是来源证据副本，不能将其声明为构建命令直接读取的输入。
    return actual
