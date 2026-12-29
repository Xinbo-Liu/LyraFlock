"""统一离线资产 CLI；显式准备、执行与发布，初始分派只依赖 Python 标准库。"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import stat
import sys
import tempfile
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

if __name__ == "__main__":
    # 按入口位置定位源码或标准包，并将禁写字节码的设置传给子进程。
    sys.dont_write_bytecode = True
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    _entry_root = Path(__file__).resolve().parents[2]
    sys.path[:0] = [str(_entry_root), str(_entry_root / "src")]

from scripts.assets.files import (  # noqa: E402
    AssetResult,
    asset_path,
    checked_root,
    group_files,
    prepare_group,
    previous_group_roots,
    status_group,
)
from scripts.assets.groups import AssetGroup, AssetManifest  # noqa: E402
from scripts.assets.locked_inputs import AssetPreparationError, read_catalog  # noqa: E402
from scripts.assets.materialization import materialize_group  # noqa: E402
from scripts.assets.oci_prepare import prepare_component_group  # noqa: E402
from scripts.assets.package_inputs import (  # noqa: E402
    DistributionError,
    load_local_index,
    load_package_index,
    open_package_inputs,
    select_artifact,
)
from scripts.assets.planning import (  # noqa: E402
    enable_planner_dependencies,
    plan_groups,
    plan_tool_group,
    selected_module_matrix,
    validation_asset_cache_identity,
)
from scripts.assets.runtime import (  # noqa: E402
    _child_environment_from_verified_groups,
    default_asset_root,
    execute,
    host_target,
    native_tool,
)

if TYPE_CHECKING:
    from agent_contracts.deployment.package import DeploymentPackage
    from scripts.assets.distribution import Oras
    from scripts.assets.project_images import ProjectContext


def _sources(values: list[str]) -> dict[str, tuple[Path, ...]]:
    """来源映射只负责实际位置；KEY 是模块名，不引入版本或成员声明。"""
    result: dict[str, tuple[Path, ...]] = {}
    for value in values:
        key, separator, path = value.partition("=")
        if not separator or not key or not path:
            raise AssetPreparationError("source_group_invalid")
        result[key] = (*result.get(key, ()), Path(path).absolute())
    return result


def _group_identity(group: AssetGroup) -> dict[str, str]:
    """返回不含路径、URL 或凭据的稳定资产组身份，用于成功报告和失败定位。"""
    return {
        "platform": group.platform,
        "module": group.module,
        "input_id": group.input_id,
    }


class Preparation:
    """一次命令内固定 Release 和认证会话，只有缺件且明确联网时建立网络客户端。"""

    def __init__(
        self, args: argparse.Namespace, stack: ExitStack, *,
        package: DeploymentPackage | None = None, reader: Callable[[Path], bytes] | None = None,
        index: dict[str, Any] | None = None, catalog: dict[str, Any] | None = None,
    ) -> None:
        """参数来自 CLI；已有损坏资产永远不触发下载补齐。

        参数:
            args（argparse.Namespace）表示CLI 已解析的选择、来源及显式联网模式。
            stack（ExitStack）表示持有本次准备临时目录和认证会话的退出栈。
        """
        self.args, self.stack = args, stack
        self.sources = _sources(args.source_group)
        self.package, self.reader, self.index = package, reader, index
        self.oras: Oras | None = None
        self.repository: str | None = index["repository"] if index is not None else None
        self._catalog = catalog
        self._project_context: ProjectContext | None = None
        self.runtime_tool_bindings: dict[
            tuple[str, str, str], tuple[Path, dict[str, Path]]
        ] = {}

    def catalog(self) -> dict[str, Any]:
        """同次操作复用所选源码或包内已核目录声明。"""
        if self._catalog is None:
            self._catalog = read_catalog(self.args.source_root, reader=self.reader)
        return self._catalog

    def published_manifest(self, group: AssetGroup) -> str | None:
        """标准包的项目镜像只取已绑定产品索引中的固定 manifest。"""
        if (self.package is None or self.index is None
                or not any(item.source_lock == "git" for item in group.references)):
            return None
        return select_artifact(self.index, group).rpartition("@")[2]

    def project_context(self, group: AssetGroup) -> ProjectContext | None:
        """只有项目镜像才读取原完整构建 context；不执行 Linux 工具或自动生成缺失 context。

        参数:
            group（AssetGroup）表示当前所选组，用于确定是否需要原项目构建上下文。
        返回:
            ProjectContext | None: 项目镜像返回当次完整核验结果，其它组不读取该输入。
        """
        if self.package is not None or self.catalog()["modules"].get(group.module, {}).get("kind") != "project-image":
            return None
        if self._project_context is None:
            from scripts.assets.project_images import verify_project_context

            self._project_context = verify_project_context(
                self.args.source_root, self.args.asset_root, self.args.build_context,
            )
        return self._project_context

    def staging(self) -> Path:
        """准备专用暂存只在所选资产根中创建，不写源码树或额外业务目录。

        返回:
            Path: 位于所选资产根内、按需建立的暂存目录。
        """
        return asset_path(self.args.asset_root, ".staging/entry", create_parent=True).parent

    def bootstrap_oras(self) -> Path:
        """优先复用资产根中原锁对应的本机 ORAS；首次分发从同一 Release 取得，原始准备仅按显式授权补齐。

        返回:
            Path: 经原包及入口核验的本机 ORAS 文件。
        """
        spec = self.catalog()["modules"]["toolchain/oras"]
        group = plan_tool_group(
            self.args.source_root, host_target(), "toolchain/oras", spec, reader=self.reader,
        )
        results = status_group(group, asset_root=self.args.asset_root)
        if any(item.status not in {"ready", "missing"} for item in results):
            raise DistributionError("oras_archive_invalid")
        if any(item.status == "missing" for item in results):
            results = prepare_group(
                group, asset_root=self.args.asset_root, source_roots=self.args.source_asset_root,
                run_root=self.staging(), allow_download=self.args.allow_download, source_group_roots=self.sources,
            )
            failure = next((
                item.status for item in results if item.status not in {"ready", "imported", "downloaded", "missing"}
            ), None)
            if failure is not None:
                raise DistributionError(f"oras_bootstrap_failed:{failure}")
        if any(item.status == "missing" for item in results):
            if not self.args.online:
                raise DistributionError("oras_archive_missing")
            if self.package is not None and self.index is None:
                raise DistributionError("package_product_index_missing")
            from scripts.assets.distribution import GitHub, credential, repository_identity, selected_release

            if self.index is not None or self.args.index is not None:
                index = self.index if self.index is not None else load_local_index(
                    self.args.index, repository=self.args.repository,
                )
                repository = index["repository"]
                source = index["source_commit"]
                tag = f"v{index['release_version']}"
            else:
                repository = repository_identity(self.args.source_root, self.args.repository)
                tag, source = selected_release(self.args.source_root, self.args.release)
            item = group.files[0]
            if self.package is not None:
                assert self.index is not None
                if not any(
                    record["kind"] == "bootstrap" and record["name"] == item.relative_path
                    and record["sha256"] == item.digest and record["size_bytes"] == item.maximum_bytes
                    for record in self.index["artifacts"]
                ):
                    raise DistributionError("oras_bootstrap_index_mismatch")
            client = GitHub(repository, credential())
            if client.json(f"/commits/{tag}")["sha"] != source:
                raise DistributionError("release_source_mismatch")
            release = client.json(f"/releases/tags/{tag}")
            if (release.get("draft") is not False or release.get("prerelease") is not False
                    or release.get("tag_name") != tag
                    or self.package is not None and type(release.get("id")) is not int):
                raise DistributionError("release_not_published")
            if self.package is not None:
                assert self.index is not None
                from scripts.assets.publication import release_assets

                assets = release_assets(client, release["id"], len(self.index["artifacts"]) + 1)
                matches = [assets[item.relative_path]] if item.relative_path in assets else []
            else:
                matches = [asset for asset in release["assets"] if asset["name"] == item.relative_path]
            if len(matches) != 1:
                raise DistributionError("oras_bootstrap_unpublished")
            if self.package is not None and (
                matches[0]["state"] != "uploaded" or matches[0]["size"] != item.maximum_bytes
                or matches[0].get("label") != item.digest
            ):
                raise DistributionError("oras_bootstrap_hash_mismatch")
            raw = client.request(
                f"/releases/assets/{int(matches[0]['id'])}", binary=True, maximum_bytes=item.maximum_bytes
            )
            if len(raw) != item.maximum_bytes or hashlib.sha256(raw).hexdigest() != item.digest:
                raise DistributionError("oras_bootstrap_hash_mismatch")
            with tempfile.TemporaryDirectory(prefix="oras-", dir=self.staging()) as temporary:
                stage = Path(temporary)
                (stage / item.relative_path).write_bytes(raw)
                results = prepare_group(
                    group,
                    asset_root=self.args.asset_root,
                    source_roots=(),
                    run_root=stage,
                    allow_download=False,
                    source_group_roots={group.module: (stage,)},
                )
                if any(value.status not in {"ready", "imported"} for value in results):
                    raise DistributionError("oras_bootstrap_publish_failed")
        return native_tool(group, self.args.asset_root, spec)[1]["oras"]

    def network(self) -> tuple[dict[str, Any], Oras]:
        """首次确实缺件时绑定一个发布索引；认证失败不转向原始来源。

        返回:
            tuple[dict[str, Any], Oras]: 固定的分发索引和本次认证客户端。
        """
        from scripts.assets.distribution import authenticated_oras, load_index, repository_identity

        if self.index is None:
            if self.package is not None:
                raise DistributionError("package_product_index_missing")
            if self.args.index is not None:
                self.index = load_local_index(
                    self.args.index, repository=self.args.repository,
                )
                self.repository = self.index["repository"]
            else:
                self.repository = repository_identity(self.args.source_root, self.args.repository)
                self.index = load_index(
                    self.args.source_root,
                    self.args.asset_root,
                    repository=self.repository,
                    release=self.args.release,
                    online=True,
                )
        if self.oras is None:
            assert self.repository is not None
            binary = self.bootstrap_oras()
            self.oras = self.stack.enter_context(authenticated_oras(
                binary, self.args.asset_root, self.repository, transfer_timeout=self.args.transfer_timeout
            ))
        assert self.oras is not None
        return self.index, self.oras

    def _materialized(self, group: AssetGroup) -> tuple[AssetGroup, bool]:
        """展开需要清单的资产，并标明是否刚在当前目标根完成了完整验真。

        参数:
            group（AssetGroup）表示接收端从原锁独立计算的单个资产组。

        返回:
            tuple[AssetGroup, bool]: 展开的精确文件组，以及本次 materialize 是否直接验证了当前
            asset_root/group。外部来源即使已验证也不能替代目标根的独立观察。
        """
        if group.files:
            return group, False
        target_root = self.args.asset_root / group.relative_root
        roots = [target_root, *self.sources.get(group.module, ())]
        roots.extend(root / group.relative_root for root in self.args.source_asset_root)
        for root in roots:
            if root.exists():
                context = None
                try:
                    context = self.project_context(group)
                    materialized = materialize_group(
                        group, self.args.source_root, root, project_context=context,
                        published_manifest=self.published_manifest(group), reader=self.reader, catalog=self.catalog(),
                    )
                    return materialized, root == target_root
                except FileNotFoundError:
                    if root == target_root:
                        try:
                            return materialize_group(
                                group, self.args.source_root, root, project_context=context,
                                published_manifest=self.published_manifest(group), reader=self.reader,
                                catalog=self.catalog(), verify_payload=False,
                            ), False
                        except FileNotFoundError:
                            pass
                    # 只有缺失才继续明确来源；损坏元数据、内容或权限错误保持原失败。
        return group, False

    def observe(self, group: AssetGroup) -> tuple[AssetGroup, tuple[AssetResult, ...]]:
        """取得当前目标组的完整状态；同次目标 materialize 已完成验真时不再重复摘要扫描。

        参数:
            group（AssetGroup）表示当前原锁规划的单个资产组。

        返回:
            tuple[AssetGroup, tuple[AssetResult, ...]]: 展开的精确组与当前目标根的逐文件状态。
        """
        materialized, target_verified = self._materialized(group)
        if target_verified:
            return materialized, tuple(
                AssetResult(item.relative_path, "ready") for item in group_files(materialized)
            )
        results = status_group(materialized, asset_root=self.args.asset_root)
        if (not group.files and materialized.files
                and all(item.status == "ready" for item in results)):
            materialized = materialize_group(
                group, self.args.source_root, self.args.asset_root / group.relative_root,
                project_context=self.project_context(group), published_manifest=self.published_manifest(group),
                reader=self.reader, catalog=self.catalog(),
            )
        return materialized, results

    def observe_for_execution(
        self,
        group: AssetGroup,
        spec: Mapping[str, Any],
    ) -> tuple[AssetGroup, tuple[AssetResult, ...]]:
        """为最终 exec 取得一次性验真结果；原生工具不重复扫描同一锁定原包。

        只有不含 native_tools 引用、仅一个原包且不携带 executable 授权的 tool/buildx 组走原生核验。
        native_tool 对原包普通文件做稳定完整摘要，再逐成员核验 .native 和入口；成功后无需重复
        执行 status_group。其余资产组通过 observe 完整核验。
        """

        if (
            spec.get("kind") not in {"tool", "buildx"}
            or len(group.files) != 1
            or group.files[0].executable
            or any(reference.selector.startswith("native_tools/") for reference in group.references)
        ):
            return self.observe(group)

        try:
            binding = native_tool(group, self.args.asset_root, spec)
        except FileNotFoundError:
            status = "missing"
        except AssetPreparationError as error:
            reason = str(error)
            if reason == "native_archive_hash_mismatch":
                status = "hash_mismatch"
            elif reason == "asset_file_invalid":
                status = "invalid_file"
            else:
                raise
        except OSError:
            status = "invalid_file"
        else:
            self.runtime_tool_bindings[(group.platform, group.module, group.input_id)] = binding
            return group, tuple(
                AssetResult(item.relative_path, "ready")
                for item in group_files(group)
            )

        return group, tuple(
            AssetResult(item.relative_path, status)
            for item in group_files(group)
        )

    def prepare(self, group: AssetGroup) -> tuple[AssetGroup, list[dict[str, str]]]:
        """先核已有目标、再导入明确来源，最后按单一网络模式补齐真正缺件。

        参数:
            group（AssetGroup）表示接收端从原锁独立计算的单个资产组。

        返回:
            tuple[AssetGroup, list[dict[str, str]]]: 实际展开的组与逐文件观察或补齐状态。
        """
        planned, target_verified = group, False
        kind = self.catalog()["modules"].get(group.module, {}).get("kind")
        if kind in {"components", "supply-components", "build-components"}:
            roots = [*self.sources.get(group.module, ())]
            roots.extend(
                root / group.relative_root for root in self.args.source_asset_root
                if (root / group.relative_root).exists()
            )
            try:
                group = prepare_component_group(
                    group, self.args.source_root, self.args.asset_root, self.staging(),
                    source_group_roots=roots, source_blob_roots=self.args.source_blob_root,
                    previous_sources=tuple(
                        previous for root in self.args.source_asset_root
                        for previous in previous_group_roots(group, root)
                    ),
                    allow_download=self.args.allow_download, oras_binary=self.bootstrap_oras,
                    transfer_timeout=self.args.transfer_timeout, reader=self.reader,
                )
            except AssetPreparationError as error:
                code, _, relative = str(error).partition(":")
                if code != "oci_source_missing":
                    raise
                if not self.args.online:
                    return group, [{"relative_path": relative or group.relative_root, "status": "missing"}]
            else:
                return group, [asdict(AssetResult(item.relative_path, "ready")) for item in group_files(group)]
            results = status_group(group, asset_root=self.args.asset_root)
        else:
            group, target_verified = self._materialized(group)
            results = (tuple(AssetResult(item.relative_path, "ready") for item in group_files(group))
                       if target_verified else status_group(group, asset_root=self.args.asset_root))
        if any(item.status not in {"missing", "metadata_missing"} for item in results if item.status != "ready"):
            return group, [asdict(item) for item in results]
        if group.files and not all(item.status == "ready" for item in results):
            results = prepare_group(
                group,
                asset_root=self.args.asset_root,
                source_roots=self.args.source_asset_root,
                run_root=self.staging(),
                allow_download=self.args.allow_download,
                source_group_roots=self.sources,
            )
        if self.args.online and any(item.status in {"missing", "metadata_missing"} for item in results):
            if any(item.status not in {"ready", "imported", "missing", "metadata_missing"} for item in results):
                return group, [asdict(item) for item in results]
            from scripts.assets.distribution import pull_group

            index, client = self.network()
            group = pull_group(
                client, select_artifact(index, planned), planned, self.args.asset_root,
                source_root=self.args.source_root, project_context=self.project_context(planned),
                published_manifest=self.published_manifest(planned), reader=self.reader,
            )
            results = tuple(AssetResult(item.relative_path, "ready") for item in group_files(group))
            target_verified = True
        if (not planned.files and not target_verified
                and all(item.status in {"ready", "imported", "downloaded"} for item in results)):
            group = materialize_group(
                planned, self.args.source_root, self.args.asset_root / planned.relative_root,
                project_context=self.project_context(planned), published_manifest=self.published_manifest(planned),
                reader=self.reader, catalog=self.catalog(),
            )
        return group, [asdict(item) for item in results]


def _parser() -> argparse.ArgumentParser:
    """所有子命令共享相同选择参数；不把模块清单复制进 argparse。"""
    parser = argparse.ArgumentParser(description="按平台和模块管理离线资产", allow_abbrev=False)
    commands = parser.add_subparsers(dest="operation", required=True)
    for operation in ("status", "cache-key", "prepare", "exec", "publish"):
        command = commands.add_parser(operation, allow_abbrev=False)
        origin = command.add_mutually_exclusive_group()
        origin.add_argument("--source-root", type=Path, default=Path.cwd())
        origin.add_argument("--package-root", type=Path, help="已解包或已安装的标准包根，仅用于 status / prepare")
        command.add_argument("--asset-root", type=Path)
        command.add_argument("--platform", action="append")
        command.add_argument(
            "--module", action="append", default=[], metavar="[PLATFORM:]MODULE",
            help="用途名称；可用已选择的 PLATFORM:MODULE 仅限定该平台，裸名称覆盖所有适用平台",
        )
        command.add_argument("--repository")
        release = command.add_mutually_exclusive_group()
        release.add_argument("--release", help="明确的规范产品标签；省略时读取源码发布身份")
        release.add_argument("--index", type=Path, help="受信交付的本地冻结产品索引，不搜索 Git 标签")
        command.add_argument("--source-asset-root", type=Path, action="append", default=[])
        command.add_argument("--source-group", action="append", default=[], metavar="MODULE=PATH")
        command.add_argument("--source-blob-root", type=Path, action="append", default=[])
        command.add_argument("--build-context", type=Path)
        command.add_argument("--transfer-timeout", type=float, default=300, metavar="SECONDS")
        network = command.add_mutually_exclusive_group()
        network.add_argument("--online", action="store_true")
        network.add_argument("--allow-download", action="store_true")
        if operation == "publish":
            command.add_argument("--dry-run", action="store_true")
            command.add_argument("--package", type=Path, action="append", required=True,
                                 help="标准 .tar.gz 包及同名 .json 描述；可重复指定已支持的运行方式或模块组合")
            command.add_argument("--verification-summary", type=Path,
                                 help="同一源码提交的正向字段验证摘要，不接受日志或现场报告")
        if operation == "exec":
            command.add_argument("command", nargs=argparse.REMAINDER)
    return parser


def main(argv: list[str] | None = None) -> int:
    """输出当前观察并返回真实命令退出码；status 只读，发布预览仅使用临时来源验证目录。

    参数:
        argv（list[str] | None）表示CLI 参数列表；为空时由 argparse 读取当前进程参数。

    返回:
        int: 真实子进程或本次资产操作的退出码。
    """
    args = _parser().parse_args(argv)
    active_group: AssetGroup | None = None
    try:
        if not math.isfinite(args.transfer_timeout) or args.transfer_timeout <= 0:
            raise AssetPreparationError("transfer_timeout_invalid")
        if args.operation != "prepare" and (args.online or args.allow_download):
            raise AssetPreparationError("network_only_in_prepare")
        if args.package_root is not None:
            if args.operation not in {"status", "prepare"}:
                raise AssetPreparationError("package_operation_invalid")
            if args.module or args.platform or args.release or args.build_context:
                raise AssetPreparationError("package_selection_is_fixed")
            args.package_root = args.package_root.absolute()
            args.source_root = args.package_root
        if args.index is not None:
            if args.operation not in {"status", "prepare"}:
                raise DistributionError("local_index_operation_invalid")
            args.index = args.index.absolute()
            if args.operation == "status" and args.package_root is None:
                index = load_local_index(args.index, repository=args.repository)
                print(json.dumps({"status": "available", "index": index}, ensure_ascii=False))
                return 0
        args.source_root = args.source_root.absolute()
        if not args.module and args.package_root is None and args.operation != "status":
            raise AssetPreparationError("module_required")
        platforms = (args.platform or [host_target()]) if args.package_root is None else []
        if args.operation == "cache-key":
            key = validation_asset_cache_identity(args.source_root, args.module, platforms)
            print(json.dumps({"schema": "lyraflockAssetCacheIdentity/v1", "cache_key": key}, ensure_ascii=False))
            return 0
        frozen_source = None
        if args.operation == "publish":
            from scripts.assets.distribution import source_identity

            frozen_source = source_identity(args.source_root, clean=True)
        using_default_root = args.asset_root is None
        args.asset_root = (args.asset_root or default_asset_root()).absolute()
        args.source_asset_root = [root.absolute() for root in args.source_asset_root]
        args.source_blob_root = [root.absolute() for root in args.source_blob_root]
        if args.build_context is not None:
            args.build_context = args.build_context.absolute()
        catalog = read_catalog(args.source_root) if args.package_root is None else None
        if catalog is not None and not args.module:
            print(
                json.dumps(
                    {
                        "asset_root": str(args.asset_root),
                        "platforms": list(catalog["platforms"]),
                        "modules": catalog["modules"],
                    },
                    ensure_ascii=False,
                )
            )
            return 0
        read_only = args.operation == "status" or (args.operation == "publish" and args.dry_run)
        selection = (selected_module_matrix(args.source_root, args.module, platforms, catalog=catalog)
                     if catalog is not None else {})
        report: list[dict[str, Any]] = []
        groups: list[AssetGroup] = []
        selected: set[tuple[str, str, str]] = set()
        with ExitStack() as stack:
            package: DeploymentPackage | None = None
            package_groups: tuple[AssetGroup, ...] = ()
            reader: Callable[[Path], bytes] | None = None
            package_index: dict[str, Any] | None = None
            if args.package_root is not None:
                package, package_groups, reader = stack.enter_context(open_package_inputs(args.package_root))
                if not read_only and args.asset_root.resolve().is_relative_to(args.package_root):
                    raise AssetPreparationError("package_asset_root_overlap")
                selection = {f"{package.platform['os']}/{package.platform['architecture']}": package.modules}
                if read_only or args.index is None:
                    try:
                        package_index = load_package_index(
                            package, args.asset_root, path=args.index, repository=args.repository, reader=reader,
                        )
                    except FileNotFoundError:
                        if args.index is not None:
                            raise
            if not read_only:
                if using_default_root:
                    args.asset_root = args.asset_root.resolve()
                if package is not None and args.index is not None:
                    from scripts.assets.distribution import retain_package_index

                    package_index = retain_package_index(
                        package, args.asset_root, args.index, repository=args.repository, reader=reader,
                    )
                else:
                    checked_root(args.asset_root, create=True)
            preparation = Preparation(args, stack, package=package, reader=reader, index=package_index, catalog=catalog)
            for platform, modules in selection.items():
                bootstrap: AssetGroup | None = None
                bootstrap_results: list[dict[str, str]] = []
                if package is None and "toolchain/packaging" in modules:
                    bootstrap = plan_groups(
                        args.source_root, platform=platform, modules=["toolchain/packaging"], catalog=catalog,
                    )[0]
                    active_group = bootstrap
                    if args.operation == "prepare":
                        bootstrap, bootstrap_results = preparation.prepare(bootstrap)
                    else:
                        bootstrap_results = [
                            asdict(item) for item in status_group(bootstrap, asset_root=args.asset_root)
                        ]
                    if any(item["status"] not in {"ready", "imported", "downloaded"} for item in bootstrap_results):
                        print(
                            json.dumps(
                                {"status": "incomplete", "reason": "planner_dependency_unavailable",
                                 "assets": bootstrap_results},
                                ensure_ascii=False,
                            )
                        )
                        return 1
                    stack.enter_context(enable_planner_dependencies(args.asset_root, args.source_root, platform))
                    active_group = None
                planned = package_groups if package is not None else plan_groups(
                    args.source_root, platform=platform, modules=modules, catalog=catalog,
                )
                for group in planned:
                    identity = (group.platform, group.module, group.input_id)
                    if identity in selected:
                        continue
                    selected.add(identity)
                    active_group = group
                    if group == bootstrap:
                        results = bootstrap_results
                    elif args.operation == "prepare":
                        group, results = preparation.prepare(group)
                    elif args.operation == "exec":
                        group, observed_results = preparation.observe_for_execution(
                            group,
                            preparation.catalog()["modules"].get(group.module, {}),
                        )
                        results = [asdict(item) for item in observed_results]
                    else:
                        group, observed_results = preparation.observe(group)
                        results = [asdict(item) for item in observed_results]
                    groups.append(group)
                    observed = []
                    for item in results:
                        try:
                            metadata = (args.asset_root / item["relative_path"]).lstat()
                            size = metadata.st_size if stat.S_ISREG(metadata.st_mode) else None
                        except OSError:
                            size = None
                        observed.append({**item, "size_bytes": size})
                    report.append(
                        {
                            **_group_identity(group),
                            "path": str(args.asset_root / group.relative_root),
                            "assets": observed,
                        }
                    )
                    active_group = None
            ready = all(
                item["status"] in {"ready", "imported", "downloaded"} for row in report for item in row["assets"]
            )
            if args.operation == "exec":
                if not ready or platforms != [host_target()]:
                    raise AssetPreparationError("execution_assets_not_ready")
                command = args.command[1:] if args.command[:1] == ["--"] else args.command
                execution_returncode = execute(
                    command,
                    _child_environment_from_verified_groups(
                        args.source_root,
                        args.asset_root,
                        groups,
                        verified_native_tools=preparation.runtime_tool_bindings,
                        catalog=preparation.catalog(),
                    ),
                    cwd=args.source_root,
                )
                # 子进程返回后复核原生工具；损坏现场保留，不能以再次解包修复来掩盖越界写入。
                for group in groups:
                    spec = preparation.catalog()["modules"][group.module]
                    if spec.get("kind") not in {"tool", "buildx"}:
                        continue
                    active_group = group
                    tree = (args.asset_root / group.relative_root / group.files[0].relative_path).parent / ".native"
                    if not tree.is_dir() or tree.is_symlink():
                        raise AssetPreparationError("execution_native_tree_removed")
                    native_tool(group, args.asset_root, spec)
                active_group = None
                return execution_returncode
            if args.operation == "publish":
                from scripts.assets import publication
                from scripts.assets.distribution import (
                    BlobVerification,
                    GitHub,
                    authenticated_oras,
                    credential,
                    freeze_group_manifest,
                    product_release_version,
                    push_group,
                    repository_identity,
                )

                source = source_identity(args.source_root, clean=True)
                if source != frozen_source:
                    raise DistributionError("source_changed")
                repository = repository_identity(args.source_root, args.repository)
                release_version = product_release_version(args.source_root)
                if args.release is not None and args.release != f"v{release_version}":
                    raise DistributionError("release_identity_mismatch")
                if not ready and not args.dry_run:
                    raise AssetPreparationError("publication_assets_not_ready")
                product = publication.freeze_product_artifacts(
                    args.package, source=source, release_version=release_version,
                    source_root=args.source_root, asset_root=args.asset_root,
                    verification_summary=args.verification_summary,
                )
                publication.require_product_resources(product, [_group_identity(group) for group in groups])
                if args.dry_run:
                    print(
                        json.dumps(
                            {"source_commit": source, "repository": repository,
                             "release_version": release_version, "groups": report,
                             "artifacts": list(product.records)}, ensure_ascii=False
                        )
                    )
                    return 0 if ready else 1
                attachments = []
                for platform in sorted(set(platforms)):
                    bootstrap = plan_groups(
                        args.source_root, platform=platform, modules=["toolchain/oras"], catalog=catalog,
                    )[0]
                    if any(item.status != "ready" for item in status_group(bootstrap, asset_root=args.asset_root)):
                        raise DistributionError(f"oras_bootstrap_missing:{platform}")
                    bootstrap_item = bootstrap.files[0]
                    attachments.append((
                        args.asset_root / bootstrap.relative_root / bootstrap_item.relative_path, bootstrap_item.digest,
                    ))
                github = GitHub(repository, credential())
                package_exists = github.require_private(allow_missing_package=True)
                binary = preparation.bootstrap_oras()
                client = stack.enter_context(authenticated_oras(
                    binary, args.asset_root, repository, transfer_timeout=args.transfer_timeout
                ))
                entries = []
                frozen: list[tuple[AssetManifest, ProjectContext | None]] = []
                for group in groups:
                    active_group = group
                    context = preparation.project_context(group)
                    manifest = freeze_group_manifest(
                        repository, group, args.asset_root, source_root=args.source_root, project_context=context,
                    )
                    frozen.append((manifest, context))
                    entries.append(
                        {
                            **_group_identity(group),
                            "artifact": f"ghcr.io/{repository.lower()}-assets@{manifest.manifest_digest}",
                        }
                    )
                    active_group = None
                if source_identity(args.source_root, clean=True) != source:
                    raise DistributionError("source_changed")

                def upload_resources() -> None:
                    """只由同版本锁内的已核草稿调用；正式发行的复核不触发资源写入。"""
                    nonlocal active_group, package_exists
                    verification = BlobVerification(client, f"ghcr.io/{repository.lower()}-assets")
                    for manifest, context in frozen:
                        active_group = manifest.group
                        artifact = push_group(
                            client, repository, manifest.group, args.asset_root, source_root=args.source_root,
                            project_context=context, frozen=manifest, verification=verification,
                        )
                        if artifact != f"ghcr.io/{repository.lower()}-assets@{manifest.manifest_digest}":
                            raise DistributionError("registry_publication_input_mismatch")
                        if not package_exists:
                            github.require_private()
                            package_exists = True
                        active_group = None
                    if source_identity(args.source_root, clean=True) != source:
                        raise DistributionError("source_changed")

                release = publication.publish_index(
                    github, source, entries, release_version=release_version, attachments=attachments,
                    asset_root=args.asset_root, product=product, registry=client, prepare_resources=upload_resources,
                )
                print(json.dumps({"status": "published", "release": release["html_url"]}, ensure_ascii=False))
                return 0
        print(json.dumps({"status": "ready" if ready else "incomplete", "groups": report}, ensure_ascii=False))
        return 0 if ready else 1
    except (OSError, ValueError, RuntimeError) as error:
        failure: dict[str, Any] = {
            "status": error.status if isinstance(error, DistributionError) else "failed", "reason": str(error),
        }
        if active_group is not None:
            failure["group"] = _group_identity(active_group)
        print(json.dumps(failure, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
