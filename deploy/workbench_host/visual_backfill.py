"""宿主按空间顺序补建仍缺少视觉内容的当前来源。正常导入回执负责幂等、重试与发布资格。"""

import argparse
import asyncio
import errno
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from agent_contracts.deployment.runtime_layout import (
    HOST_RUNUSER_EXECUTABLE_PATH,
    HOST_SUDO_EXECUTABLE_PATH,
    KNOWLEDGE_CAS_ROOT_PATH,
    KNOWLEDGE_KBCTL_LAUNCH_PATH,
)
from agent_contracts.knowledge.primitives import require_uuidv7_v1
from app.composition.workbench.application_resources import workbench_host_environment
from app.composition.workbench.installation import knowledge_host, load_bound_installation
from host_filesystem.durability import fsync_directory
from host_filesystem.path_safety import has_redirect_path_component
from knowledge_base.adapters.execution.deployment_paths import DeploymentPathsV1, bind_isolated_deployment_paths_v1
from knowledge_base.adapters.filesystem.content_addressed_store import (
    PosixContentAddressedStore,
    Sha256TwoLevelContentAddressedPathPolicyV1,
)
from knowledge_base.adapters.postgres.visual_backfill import next_candidate
from knowledge_base.application.import_processing.visual_backfill import Candidate, backfill_ref, reparse_manifest
from knowledge_base.domain.build.build_broker import IMPORT_BUILD_WORKER_GID_V1, IMPORT_BUILD_WORKER_UID_V1
from knowledge_base.domain.foundation.cas_space import canonical_space_cas_leaf_v1
from knowledge_base.domain.import_processing.imports import ImmutableImportPackageV1


def prepare(candidate: Candidate, *, attempt: int, inbox: Path, cas: Path) -> ImmutableImportPackageV1:
    """原子移交完整原件集；固定包已存在时重新绑定清单，原导入器仍核对全部字节。"""
    ref = backfill_ref(candidate.version, "package", attempt)
    target = inbox / ref
    if has_redirect_path_component(inbox) or inbox.stat().st_uid or inbox.stat().st_mode & 0o022:
        raise ValueError("visual_backfill_inbox_invalid")

    def manifest(at: datetime) -> ImmutableImportPackageV1:
        return reparse_manifest(
            candidate.original,
            version=candidate.version,
            attempt=attempt,
            at=at,
            rights_basis=candidate.basis,
            rights_declaration=candidate.declaration,
        )

    def existing() -> ImmutableImportPackageV1:
        path = target / "manifest.json"
        if has_redirect_path_component(path) or path.stat().st_uid or path.stat().st_size > 16 * 1024**2:
            raise ValueError("visual_backfill_manifest_invalid")
        package = ImmutableImportPackageV1.from_canonical_bytes(path.read_bytes())
        if package.manifest_digest != manifest(datetime.fromisoformat(package.produced_at)).manifest_digest:
            raise ValueError("visual_backfill_manifest_conflict")
        return package

    if target.exists():
        return existing()
    staging = inbox / ".staging"
    staging.mkdir(mode=0o700, exist_ok=True)
    if has_redirect_path_component(staging) or staging.stat().st_uid or staging.stat().st_mode & 0o077:
        raise ValueError("visual_backfill_staging_invalid")
    package = manifest(datetime.now(UTC))
    temp = Path(tempfile.mkdtemp(dir=staging, prefix=ref + "-"))
    store = PosixContentAddressedStore(root=cas, path_policy=Sha256TwoLevelContentAddressedPathPolicyV1())
    try:
        for item in package.objects:
            path = temp / item.relative_path
            path.parent.mkdir(parents=True, exist_ok=True)
            with (
                store.open(
                    expected_digest=item.sha256,
                    expected_size_bytes=item.size_bytes,
                    expected_owner_uid=IMPORT_BUILD_WORKER_UID_V1,
                ) as source,
                path.open("xb") as output,
            ):
                checksum = hashlib.sha256()
                for chunk in source.iter_chunks():
                    checksum.update(chunk)
                    output.write(chunk)
                if "sha256:" + checksum.hexdigest() != item.sha256:
                    raise ValueError("visual_backfill_original_changed")
        (temp / "manifest.json").write_bytes(package.manifest_canonical_bytes)
        for directory, _, files in os.walk(temp, topdown=False):
            folder = Path(directory)
            for name in files:
                member = folder / name
                os.chown(member, 0, IMPORT_BUILD_WORKER_GID_V1)
                member.chmod(0o440)
                with member.open("rb") as stream:
                    os.fsync(stream.fileno())
            os.chown(folder, 0, IMPORT_BUILD_WORKER_GID_V1)
            folder.chmod(0o750)
            fsync_directory(folder)
        try:
            temp.rename(target)
        except OSError as error:
            if error.errno not in (errno.EEXIST, errno.ENOTEMPTY):
                raise
            return existing()
        fsync_directory(inbox)
        return package
    finally:
        if temp.exists():
            shutil.rmtree(temp)


def _receipt(argv: list[str], *, operation: str, space: str) -> dict[str, object]:
    result = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, check=True,
                            env=workbench_host_environment())
    value = json.loads(result.stdout)
    if (not isinstance(value, dict) or value.get("operation_ref") != operation or value.get("space_ref") != space
            or value.get("command_type") != "import_package.accept.v1" or not isinstance(value.get("state"), str)):
        raise ValueError("visual_backfill_receipt_invalid")
    return value


def run_batch(paths: DeploymentPathsV1, inbox: Path, args: argparse.Namespace, *, operator: str) -> bool:
    """复用导入回执推进补建，逐项输出状态并返回本批是否全部成功。"""
    space = require_uuidv7_v1(args.space, field_name="space")
    after, source = (require_uuidv7_v1(v, field_name="source") if v else None for v in (args.after, args.source))
    if not 1 <= args.limit <= 100 or args.attempt < 1:
        raise ValueError("visual_backfill_batch_invalid")
    launcher = paths.host_path(Path(KNOWLEDGE_KBCTL_LAUNCH_PATH))
    cas = paths.host_path(Path(KNOWLEDGE_CAS_ROOT_PATH)) / canonical_space_cas_leaf_v1(space)
    # 登记和回执读取沿用已绑定的 sudo 操作员，处理命令由物理 root 直接发起。
    administrative = [str(HOST_RUNUSER_EXECUTABLE_PATH), "-u", operator, "--",
                      str(HOST_SUDO_EXECUTABLE_PATH), "-n", "--", str(launcher)]
    success = True
    for _ in range(args.limit):
        candidate = asyncio.run(next_candidate(paths, space, after, source))
        if candidate is None:
            break
        after = candidate.source
        operation = backfill_ref(candidate.version, "operation", args.attempt)
        report = {"source": after, "previous_version": candidate.version, "operation": operation}
        try:
            package = prepare(candidate, attempt=args.attempt, inbox=inbox, cas=cas)
            command = [
                *administrative,
                "import_package.accept.v1",
                "--operation-ref",
                operation,
                "--space-ref",
                space,
                "--expected-access-revision",
                str(candidate.revision),
                "--manifest-digest",
                package.manifest_digest,
            ]

            try:
                receipt = _receipt(command, operation=operation, space=space)
            except subprocess.CalledProcessError:
                receipt = _receipt(
                    [*administrative, "operation", "status", "--operation-ref", operation],
                    operation=operation,
                    space=space,
                )
            if receipt["state"] in {"accepted", "running", "failed_retryable"}:
                receipt = _receipt(
                    [str(launcher), "internal", "process-import-package", "--operation-ref", operation],
                    operation=operation,
                    space=space,
                )
            state = str(receipt["state"])
            report.update(state=state, failure_code=str(receipt.get("failure_code") or ""))
            success &= state == "succeeded"
        except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
            report.update(state="unconfirmed", failure_code=type(error).__name__)
            success = False
        print(json.dumps(report), flush=True)
        if source:
            break
    print(json.dumps({"after": after, "success": success}), flush=True)
    return success


def main(*, installation_file: Path) -> int:
    """从绑定安装配置运行宿主补建；仅允许 Linux root 入口。"""
    if sys.platform != "linux" or os.geteuid() != 0:
        return 2
    parser = argparse.ArgumentParser(description="按当前空间权限补齐媒体识别与覆盖核验")
    parser.add_argument("--space", required=True)
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--source")
    parser.add_argument("--after")
    parser.add_argument("--attempt", type=int, default=1)
    args = parser.parse_args()
    installation = load_bound_installation(installation_file)
    with bind_isolated_deployment_paths_v1(**knowledge_host(installation)) as paths:
        operator = installation.application_instance_resources.service("backend")[1]
        return 0 if run_batch(paths, installation.knowledge_inbox_root, args, operator=operator) else 1
