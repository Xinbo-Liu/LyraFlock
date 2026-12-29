"""验证 Linux 安装输入与候选身份，执行白名单命令并写入受管文件。"""

from __future__ import annotations

import hashlib
import os
import re
import stat
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent_contracts.deployment.runtime_layout import (
    HOST_CONTROL_SECURE_PATH_V1,
    HOST_DOCKER_EXECUTABLE_PATH,
    HOST_FINDMNT_EXECUTABLE_PATH,
    HOST_GROUPADD_EXECUTABLE_PATH,
    HOST_IP_EXECUTABLE_PATH,
    HOST_MOUNT_EXECUTABLE_PATH,
    HOST_NVIDIA_CTK_EXECUTABLE_PATH,
    HOST_SYSTEMCTL_EXECUTABLE_PATH,
    HOST_SYSTEMD_ESCAPE_EXECUTABLE_PATH,
    HOST_SYSTEMD_TMPFILES_EXECUTABLE_PATH,
    HOST_USERADD_EXECUTABLE_PATH,
    HOST_USERMOD_EXECUTABLE_PATH,
    HOST_VISUDO_EXECUTABLE_PATH,
    KNOWLEDGE_HOST_PYTHON_ISOLATION_ARGUMENT_V1,
)
from agent_contracts.deployment.runtime_layout import (
    WORKBENCH_MANAGED_FILE_HEADER as _MANAGED,
)
from agent_contracts.foundation.strict_json import loads_strict_json
from deploy.knowledge_base import KnowledgeInstallationError
from scripts.common.candidate_wheel import (
    CandidateWheel,
)


def read_install_json(path: Path, maximum: int = 4 * 1024 * 1024) -> dict[str, Any]:
    """有界读取真实配置文件；重复键及非对象输入均拒绝。"""
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 0 < info.st_size <= maximum:
        raise KnowledgeInstallationError("installation_file_invalid")
    value = loads_strict_json(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise KnowledgeInstallationError("installation_json_object_required")
    return value


@dataclass(frozen=True, slots=True)
class RuntimeCandidateIdentity:
    """绑定宿主和项目镜像使用的同一份构建清单与 wheel。"""

    manifest_digest: str
    wheel_digest: str

    @classmethod
    def from_candidate(cls, candidate: CandidateWheel) -> RuntimeCandidateIdentity:
        """从已经验证的选定 wheel 派生运行身份，不接受调用方拼接摘要。"""
        return cls(
            manifest_digest=candidate.manifest_digest,
            wheel_digest="sha256:" + hashlib.sha256(candidate.content).hexdigest(),
        )

    @classmethod
    def from_object(cls, value: object) -> RuntimeCandidateIdentity:
        """严格读取持久化的两项 wheel 摘要。"""
        if not isinstance(value, dict) or set(value) != {"manifest_digest", "wheel_digest"}:
            raise KnowledgeInstallationError("installation_runtime_candidate_identity_invalid")
        manifest_digest, wheel_digest = value.get("manifest_digest"), value.get("wheel_digest")
        digest_pattern = r"sha256:[0-9a-f]{64}"
        if (not isinstance(manifest_digest, str) or re.fullmatch(digest_pattern, manifest_digest) is None
                or not isinstance(wheel_digest, str) or re.fullmatch(digest_pattern, wheel_digest) is None):
            raise KnowledgeInstallationError("installation_runtime_candidate_identity_invalid")
        return cls(manifest_digest, wheel_digest)

    def as_object(self) -> dict[str, str]:
        """返回写入安装记录的固定摘要对象。"""
        return {"manifest_digest": self.manifest_digest, "wheel_digest": self.wheel_digest}


_INSTALL_EXECUTABLES = frozenset(
    {
        str(HOST_DOCKER_EXECUTABLE_PATH),
        str(HOST_FINDMNT_EXECUTABLE_PATH),
        str(HOST_MOUNT_EXECUTABLE_PATH),
        str(HOST_IP_EXECUTABLE_PATH),
        str(HOST_NVIDIA_CTK_EXECUTABLE_PATH),
        str(HOST_SYSTEMCTL_EXECUTABLE_PATH),
        str(HOST_SYSTEMD_ESCAPE_EXECUTABLE_PATH),
        str(HOST_SYSTEMD_TMPFILES_EXECUTABLE_PATH),
        str(HOST_GROUPADD_EXECUTABLE_PATH),
        str(HOST_USERADD_EXECUTABLE_PATH),
        str(HOST_USERMOD_EXECUTABLE_PATH),
        str(HOST_VISUDO_EXECUTABLE_PATH),
    }
)


PYTHON_CAPABILITY_PROBE = (
    "import sys,fcntl,os,ssl,hashlib,subprocess,json,socket,array,grp,pwd,threading,zlib,zipfile;"
    "fd=os.memfd_create('lyraflock-kb-install',os.MFD_ALLOW_SEALING);"
    "fcntl.fcntl(fd,fcntl.F_ADD_SEALS,fcntl.F_SEAL_WRITE|fcntl.F_SEAL_GROW|fcntl.F_SEAL_SHRINK|fcntl.F_SEAL_SEAL);"
    "os.close(fd);pidfd=os.pidfd_open(os.getpid());os.close(pidfd);"
    "print(sys.version.split()[0]);print(sys.base_prefix);"
    "print('\\n'.join(sorted(set(line.split()[-1] for line in open('/proc/self/maps') "
    "if 'libpython3.12.so' in line))))"
)


def require_candidate_python_source(runtime_root: Path) -> None:
    """候选解释器、共享库及父链必须由 root 独占，路径不能拆分动态库搜索项。"""

    root_text = str(runtime_root)
    if (
        not runtime_root.is_absolute()
        or ":" in root_text
        or any(ord(character) < 32 or ord(character) == 127 for character in root_text)
    ):
        raise KnowledgeInstallationError("task_python_candidate_source_invalid")
    try:
        resolved_root = runtime_root.resolve(strict=True)
    except (OSError, RuntimeError) as error:
        raise KnowledgeInstallationError("task_python_candidate_source_invalid") from error
    if resolved_root != runtime_root:
        raise KnowledgeInstallationError("task_python_candidate_source_invalid")
    directories = (
        *runtime_root.parents,
        runtime_root,
        runtime_root / "bin",
        runtime_root / "lib",
    )
    files = (
        runtime_root / "bin/python3.12",
        runtime_root / "lib/libpython3.12.so.1.0",
    )
    try:
        for path in directories:
            metadata = path.lstat()
            if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != 0 or stat.S_IMODE(metadata.st_mode) & 0o022:
                raise KnowledgeInstallationError("task_python_candidate_source_invalid")
        for path in files:
            metadata = path.lstat()
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_uid != 0
                or stat.S_IMODE(metadata.st_mode) & 0o022
                or metadata.st_nlink != 1
            ):
                raise KnowledgeInstallationError("task_python_candidate_source_invalid")
    except OSError as error:
        raise KnowledgeInstallationError("task_python_candidate_source_invalid") from error


def run_install_command(*arguments: str, timeout: int = 30, candidate_python_root: Path | None = None) -> str:
    """只调用固定宿主命令，或以精确探针调用已预检的候选 Python。"""
    if not arguments or any(
        not isinstance(argument, str) or not argument or "\x00" in argument for argument in arguments
    ):
        raise KnowledgeInstallationError("installation_command_not_registered")
    if candidate_python_root is None:
        if arguments[0] not in _INSTALL_EXECUTABLES:
            raise KnowledgeInstallationError("installation_command_not_registered")
        cwd: Path | None = None
        env: dict[str, str] | None = None
    else:
        if (
            not isinstance(candidate_python_root, Path)
            or not candidate_python_root.is_absolute()
            or arguments
            != (
                str(candidate_python_root / "bin/python3.12"),
                KNOWLEDGE_HOST_PYTHON_ISOLATION_ARGUMENT_V1,
                "-c",
                PYTHON_CAPABILITY_PROBE,
            )
        ):
            raise KnowledgeInstallationError("installation_command_not_registered")
        require_candidate_python_source(candidate_python_root)
        cwd = candidate_python_root
        env = {
            "PATH": HOST_CONTROL_SECURE_PATH_V1,
            "LD_LIBRARY_PATH": str(candidate_python_root / "lib"),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "TZ": "UTC",
        }
    result = subprocess.run(
        arguments,
        capture_output=True,
        text=True,
        encoding="utf-8" if candidate_python_root is not None else None,
        timeout=timeout,
        check=False,
        cwd=cwd,
        env=env,
    )
    if result.returncode:
        raise KnowledgeInstallationError("installation_command_failed:" + Path(arguments[0]).name)
    return result.stdout.strip()


def ensure_directory(path: Path, *, uid: int = 0, gid: int = 0, mode: int = 0o750) -> Path:
    """只创建实例内实目录；已有目录的所有者必须与所需身份一致。"""
    if path.resolve() != path:
        raise KnowledgeInstallationError("installation_directory_redirected")
    if not path.exists():
        path.mkdir(mode=mode, parents=True)
        os.chown(path, uid, gid)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or (info.st_uid, info.st_gid) != (uid, gid):
        raise KnowledgeInstallationError("installation_directory_owner_conflict")
    if stat.S_IMODE(info.st_mode) != mode:
        path.chmod(mode)
    return path


def write_install_file(
    path: Path,
    raw: bytes,
    *,
    uid: int = 0,
    gid: int = 0,
    mode: int = 0o444,
    managed: bool = False,
    replace_existing: bool = False,
) -> None:
    """原子写入已核对所有权的文件，受管内容按调用方声明替换。"""
    if path.resolve() != path:
        raise KnowledgeInstallationError("installation_file_redirected")
    if path.exists():
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or (info.st_uid, info.st_gid) != (uid, gid):
            raise KnowledgeInstallationError("installation_file_owner_conflict")
        previous = path.read_bytes()
        if previous == raw:
            # 相同内容保留 ctime，避免使已核验的签名失效。
            if stat.S_IMODE(info.st_mode) != mode:
                path.chmod(mode)
            return
        if not replace_existing and (not managed or not previous.startswith(_MANAGED.encode())):
            raise KnowledgeInstallationError("installation_input_changed:" + path.name)
    descriptor, temporary = tempfile.mkstemp(prefix=".install-", dir=path.parent)
    staged = Path(temporary)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
            os.fchown(stream.fileno(), uid, gid)
            os.fchmod(stream.fileno(), mode)
        os.replace(staged, path)
        directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        staged.unlink(missing_ok=True)


def require_trusted_input(path: Path) -> None:
    """只在安装时检查资产路径和父目录，不能由普通用户替换 root 将执行的输入。"""
    if path.resolve() != path:
        raise KnowledgeInstallationError("task_installation_input_redirected")
    for entry in (path, *path.parents):
        info = entry.lstat()
        if info.st_uid != 0 or stat.S_IMODE(info.st_mode) & 0o022:
            raise KnowledgeInstallationError("task_installation_input_not_root_owned")
