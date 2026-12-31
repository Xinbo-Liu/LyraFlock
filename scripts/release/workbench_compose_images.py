"""从同一干净提交构建 Linux amd64 单机 Compose 工作台与初始化镜像。"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from scripts.assets.dependency_inputs import base_image_contexts, prepare_backend_dependency_context
from scripts.assets.distribution import source_identity
from scripts.assets.files import checked_root, prepare_files
from scripts.assets.locked_inputs import read_bytes, read_catalog, read_json
from scripts.assets.planning import enable_planner_dependencies, plan_groups
from scripts.assets.system_packages import plan_system_package_group, system_package_context
from scripts.common.cli_arguments import OperationsArgumentParser
from scripts.common.frontend_artifact import materialize_frontend_artifact, read_frontend_artifact
from scripts.common.repository_layout import REPOSITORY_ROOT
from scripts.operations.runtime.backend_runtime_source import stage_backend_runtime_sources

_PLATFORM = "linux/amd64"
_BASES = {
    "backend_python": "PYTHON_BASE_IMAGE", "backend_uv": "UV_BASE_IMAGE", "application_postgres": "POSTGRES_BASE_IMAGE",
}


def _local_base(reference: str, locked: str) -> None:
    """只接受当前引擎已有的 amd64 本地标签。无仓库摘要的离线导入需由构建者先核验原镜像。"""
    if not re.fullmatch(r"[a-z0-9][a-z0-9._:/-]*:[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", reference):
        raise ValueError("本地基础镜像应含明确标签")
    result = subprocess.run(
        ["docker", "image", "inspect", "--format", "{{json .}}", reference],
        stdout=subprocess.PIPE, check=True,
    )
    info = json.loads(result.stdout)
    if (info.get("Os"), info.get("Architecture")) != ("linux", "amd64"):
        raise ValueError("本地基础镜像平台不符")
    digests = info.get("RepoDigests") or []
    if digests and not any(item.partition("@")[2] == locked.partition("@")[2] for item in digests):
        raise ValueError("本地基础镜像与供应链锁不一致")
    image_id = info.get("Id", "")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
        raise ValueError("本地基础镜像 ID 无效")
    if not digests:
        print(f"{reference} 无仓库摘要，仅用于本地候选，请确认已从可信原件核验 {image_id}", file=sys.stderr)


def _base_arguments(root: Path, assets: Path, args: argparse.Namespace) -> list[str]:
    """镜像站允许改变仓库路径，摘要必须与原锁相同。离线时只使用已核验的 OCI 输入。"""
    images = read_json(root / "release/supply-chain.lock.json")["container_images"]
    overrides = {"backend_python": args.python_base, "backend_uv": args.uv_base,
                 "application_postgres": args.postgres_image}
    if args.offline_bases and any(overrides.values()):
        raise ValueError("离线基础镜像不能同时指定镜像站")
    contexts = base_image_contexts(root, assets, tuple(_BASES)) if args.offline_bases else {}
    result: list[str] = []
    for key, name in _BASES.items():
        locked = images[key]
        reference = overrides[key] or locked
        if "@" not in reference:
            if args.builder:
                raise ValueError("本地标签只支持默认 Docker 构建器")
            _local_base(reference, locked)
        elif (not re.fullmatch(r"[a-z0-9][a-z0-9._:/-]*@sha256:[0-9a-f]{64}", reference)
              or reference.partition("@")[2] != locked.partition("@")[2]):
            raise ValueError(f"{name} 需要使用供应链锁中的镜像摘要")
        result.extend(("--build-arg", f"{name}={reference}"))
        if args.offline_bases:
            result.extend(("--build-context", f"{reference}={contexts[key]}"))
    return result


def _stage_wheels(root: Path, assets: Path, wheels: Path, destination: Path) -> None:
    """复用原锁的 musllinux 选择器，仅从自备目录复制基础运行依赖和 uv_build。"""
    catalog = read_catalog(root)
    # 与 backend/build 共用目标平台，单机工作台无需知识库导入构建的可选依赖。
    catalog["modules"]["backend/build"].pop("extras", None)
    with enable_planner_dependencies(assets, root, _PLATFORM):
        groups = plan_groups(
            root, platform=_PLATFORM, modules=("backend/build", "backend/build-system"), catalog=catalog,
        )
    destination.mkdir(mode=0o700)
    target = destination / "wheels"
    target.mkdir(mode=0o700)
    results = prepare_files(
        tuple(item for group in groups for item in group.files),
        asset_root=target, source_roots=(wheels,), run_root=destination, allow_download=False,
    )
    for result in results:
        if result.status not in {"ready", "imported"}:
            raise ValueError(f"缺少已锁定的 wheel 或内容损坏，请核对 {result.relative_path}")
    system = plan_system_package_group(root, _PLATFORM, "backend/system-packages", "alpine")
    system_package_context(root, assets / system.relative_root, destination / "system", profile="alpine")


def render_compose(root: Path, images: dict[str, str], postgres: str | None = None, *, public: bool = False) -> bytes:
    """只替换模板里的三个镜像引用，保留 Compose 的环境变量及原始字节布局。"""
    locked = read_json(root / "release/supply-chain.lock.json")["container_images"]["application_postgres"]
    if postgres in images.values():
        raise ValueError("数据库镜像标签不能与待构建目标重复")
    template = read_bytes(root / "deploy/standalone/compose.template.yaml", max_bytes=128 * 1024)
    if public:
        if postgres is not None or not re.fullmatch(r"postgres@sha256:[0-9a-f]{64}", locked):
            raise ValueError("公开单机发行只能引用锁定数据库镜像")
        for role in ("workbench", "setup"):
            if not re.fullmatch(rf"ghcr\.io/xinbo-liu/lyraflock-{role}@sha256:[0-9a-f]{{64}}", images[role]):
                raise ValueError("公开单机镜像必须使用对应项目的完整仓库摘要")
        template = template.replace(b"pull_policy: never", b"pull_policy: missing")
    for key, reference in (("WEB", images["workbench"]), ("SETUP", images["setup"]), ("POSTGRES", postgres or locked)):
        token = f"@@{key}@@".encode("ascii")
        if template.count(token) != 1:
            raise ValueError(f"单机 Compose 模板必须恰好包含一个 {key} 镜像占位符")
        template = template.replace(token, reference.encode("ascii"))
    if b"@@" in template:
        raise ValueError("单机 Compose 模板仍有未识别的占位符")
    return template


def _build(root: Path, args: argparse.Namespace, stage: Path) -> None:
    """固定输入后分别构建两个目标，加载到本地 Docker 或导出正式发行的 OCI 目录。"""
    assets = checked_root(args.asset_root.absolute())
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", args.tag):
        raise ValueError("镜像标签无效")
    commit = source_identity(root, clean=True)
    if args.source_commit and args.source_commit != commit:
        raise ValueError("源码提交与指定值不一致")
    images = {role: f"lyraflock-{role}:{args.tag}" for role in ("setup", "workbench")}
    output: Path | None = args.compose_output
    oci: Path | None = args.oci_output
    if output is not None and (not output.is_absolute() or output.parent.resolve(strict=True) != output.parent
                               or not output.parent.is_dir() or output.exists() or output.is_symlink()):
        raise ValueError("请指定已有目录下尚未占用的 Compose 文件绝对路径")
    if oci is not None and (output or args.postgres_image or args.python_base or args.uv_base or not oci.is_absolute()
                            or oci.resolve() != oci or oci.is_relative_to(root) or "," in str(oci)):
        raise ValueError("正式镜像需要仓库外的独立 OCI 目录，不能混用本地标签或 Compose 输出")
    base_arguments = _base_arguments(root, assets, args)
    candidate = render_compose(root, images, args.postgres_image) if output is not None else None
    frontend = read_frontend_artifact(args.frontend_artifact.absolute(), expected_source_commit=commit)
    if "assets/dependency-licenses.txt" not in frontend.files:
        raise ValueError("工作台前端缺少依赖许可，请重新运行 npm run build")
    materialize_frontend_artifact(frontend, stage / "frontend", files_subdirectory="site")
    stage_backend_runtime_sources(root, root / "deploy/workbench-compose-setup-modules.json", stage / "setup")
    dependencies = stage / "dependencies"
    if args.wheel_dir:
        _stage_wheels(root, assets, args.wheel_dir.absolute(), dependencies)
    else:
        prepare_backend_dependency_context(root, assets, dependencies)
    command = ["--pull=false", "--platform", _PLATFORM, "--network", "none"]
    if args.builder:
        command.extend(("--builder", args.builder))
    command.extend(base_arguments)
    if oci is not None:
        oci.mkdir(mode=0o700)
        version = read_json(root / "release/current.json")["release_version"]
        command.extend(("--provenance=false", "--sbom=false", "--label", f"org.opencontainers.image.version={version}",
                        "--label", "org.opencontainers.image.source=https://github.com/Xinbo-Liu/LyraFlock"))
    command.extend((
        "--file", str(root / "deploy/workbench-compose.Dockerfile"),
        "--build-context", f"backend-dependencies={dependencies}",
        "--build-context", f"setup-scripts={stage / 'setup'}",
        "--build-context", f"workbench-frontend={stage / 'frontend'}",
        "--build-arg", f"SOURCE_COMMIT={commit}",
        "--build-arg", f"BUILD_TIME={datetime.now(UTC).isoformat(timespec='seconds')}",
    ))
    for role, reference in images.items():
        export = ["--load"] if oci is None else ["--output", f"type=oci,tar=false,dest={oci / role}"]
        subprocess.run(
            ["docker", "buildx", "build", *command, *export, "--target", role, "--tag", reference, str(root)],
            check=True,
        )
        if source_identity(root, clean=True) != commit:
            raise ValueError("构建过程中源码发生变化，不能使用本次生成的镜像")
        print(f"已构建 {reference}，源码提交 {commit}")
    if output is not None and candidate is not None:
        # 构建可能耗时较长，落盘时仍须排他创建，保护期间由他人创建的文件。
        with output.open("xb") as stream:
            stream.write(candidate)
        print(f"已生成本地候选 {output}")


def main(argv: Sequence[str] | None = None) -> int:
    """从预备的资产根和前端构建本地候选镜像。"""
    parser = OperationsArgumentParser(description=__doc__)
    parser.add_argument("--asset-root", type=Path, required=True, help="已准备 backend/build 的仓库外资产根")
    parser.add_argument("--tag", required=True, help="工作台和初始化镜像共用的本地标签")
    parser.add_argument("--source-commit", help="可选的预期完整 Git 提交")
    parser.add_argument(
        "--frontend-artifact", type=Path, default=REPOSITORY_ROOT / "frontend/dist", help="同一提交的前端构建目录",
    )
    parser.add_argument("--wheel-dir", type=Path, help="自备 wheel 平铺目录，资产根仍须有 packaging 和系统包")
    parser.add_argument("--builder", help="已准备的 Docker Buildx 构建器")
    parser.add_argument("--offline-bases", action="store_true", help="使用资产根中的 backend/components")
    parser.add_argument("--python-base", help="Python 镜像站同摘要完整引用，或已核验的本地标签")
    parser.add_argument("--uv-base", help="uv 镜像站同摘要完整引用，或已核验的本地标签")
    parser.add_argument("--compose-output", type=Path, help="双镜像构建成功后新建本地 Compose 文件，须为绝对路径")
    parser.add_argument("--postgres-image", help="已核验的本地 PostgreSQL 标签，默认使用供应链锁中的摘要引用")
    parser.add_argument("--oci-output", type=Path, help="将正式单机镜像导出到新的 OCI 目录，不加载本地标签")
    args = parser.parse_args(argv)
    try:
        assets = checked_root(args.asset_root.absolute())
        temporary = assets / "tmp"
        created = not temporary.exists()
        checked_root(temporary, create=True)
        try:
            with TemporaryDirectory(dir=temporary, prefix="workbench-images-") as work:
                _build(REPOSITORY_ROOT, args, Path(work))
        finally:
            if created and not any(temporary.iterdir()):
                temporary.rmdir()
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        print(f"单机镜像构建失败，{error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
