"""安装任务在更改实例和服务前拒绝损坏的离线制品。"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import zipfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import MappingProxyType, SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from agent_contracts.deployment.clamav import CLAMAV_ENGINE_UNITS_V1, CLAMAV_SIGNATURE_MEMBER_NAMES_V1
from agent_contracts.deployment.oci_artifact_files import (
    OciExportVerificationError,
    verify_linux_amd64_oci_export_files_v1,
)
from agent_contracts.deployment.python_runtime import RELEASE_IDENTITY_SCHEMA
from agent_contracts.deployment.runtime_layout import (
    CONTAINER_SECRET_ROOT_PATH,
    HOST_CONTROL_SECURE_PATH_V1,
    HOST_PYTHON312_EXECUTABLE_PATH,
    HOST_SYSTEMCTL_EXECUTABLE_PATH,
    KNOWLEDGE_HOST_PYTHON_ROOT_PATH,
    KNOWLEDGE_MAINTENANCE_UID_V1,
    KNOWLEDGE_RUNTIME_SERVICE_UNIT_V1,
    KNOWLEDGE_SERVICE_GID_V1,
    KNOWLEDGE_SYSTEMD_TARGET_UNIT_V1,
)
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from deploy.knowledge_base import install_linux, install_support
from scripts.common import install_candidate
from scripts.common.candidate_wheel import CandidateWheel, CandidateWheelError, read_candidate_wheel
from scripts.common.install_source_identity import wheel_source_git_exclusions
from scripts.common.python_layout import repository_layout_declarations
from scripts.common.repository_layout import REPOSITORY_ROOT
from tests.unit.deployment._instance_test_support import (
    WORKBENCH_ENDPOINTS,
    WORKBENCH_RESOURCES,
    knowledge_installation_input,
)
from tests.unit.deployment.artifacts._candidate_wheel_test_support import candidate_context, project_wheel_bytes


@pytest.mark.parametrize(
    ("mode", "owner", "directory", "trusted"),
    (
        (stat.S_IFDIR | 0o755, 0, True, True),
        (stat.S_IFREG | 0o644, 0, False, True),
        (stat.S_IFDIR | 0o775, 0, True, False),
        (stat.S_IFREG | 0o646, 0, False, False),
        (stat.S_IFREG | 0o644, 1000, False, False),
        (stat.S_IFLNK | 0o777, 0, False, False),
    ),
)
def test_install_source_requires_root_owned_nonredirected_readonly_entries(
    mode: int,
    owner: int,
    directory: bool,
    trusted: bool,
) -> None:
    """目录和源码叶文件均只许 root 改写，链接不能伪装为普通文件。"""

    metadata = os.stat_result((mode, 0, 0, 1, owner, 0, 0, 0, 0, 0))
    assert install_linux._trusted_source_metadata(metadata, directory=directory) is trusted


def test_final_install_recovers_runtime_mounts_before_baseline_and_target_activation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """核验并激活新实例前必须确认任务挂载，避免写入 tmpfs 下层。"""
    if sys.platform != "linux":
        pytest.skip("知识任务宿主安装模块仅在 Linux 导入")
    from deploy.knowledge_base import install_tasks

    calls: list[object] = []
    installer = object.__new__(install_linux.LinuxKnowledgeInstaller)
    installer.resources = WORKBENCH_RESOURCES
    installer.run_root = tmp_path
    monkeypatch.setattr(install_tasks, "run_install_command", lambda *args: calls.append(args))
    monkeypatch.setattr(install_tasks, "require_persistent_task_mounts_v1", lambda root: calls.append(("mounts", root)))
    monkeypatch.setattr(install_tasks, "_verify_installed_bindings", lambda *_args, **_kw: calls.append("verify"))
    install_tasks.finalize_task_runtime(installer)
    assert calls == [
        (str(HOST_SYSTEMCTL_EXECUTABLE_PATH), "start", KNOWLEDGE_RUNTIME_SERVICE_UNIT_V1),
        ("mounts", tmp_path),
        "verify",
        (str(HOST_SYSTEMCTL_EXECUTABLE_PATH), "enable",
         *(installer.unit(unit) for _, unit in CLAMAV_ENGINE_UNITS_V1)),
        (str(HOST_SYSTEMCTL_EXECUTABLE_PATH), "enable", "--now", KNOWLEDGE_SYSTEMD_TARGET_UNIT_V1),
    ]


def _source_git(root: Path, *arguments: str) -> str:
    """在样本仓库执行 Git，隔离宿主的配置和提交身份。"""
    environment = {name: value for name, value in os.environ.items() if not name.upper().startswith("GIT_")}
    environment.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    return subprocess.run(
        ("git", "-C", str(root), "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *arguments),
        env=environment, check=True, capture_output=True, text=True, encoding="utf-8", timeout=10,
    ).stdout.strip()


def test_install_source_rejects_wrong_revision_and_dirty_checkout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """安装配置的提交必须等于真实干净检出；未跟踪文件同样阻断。"""

    root = tmp_path / "source"
    root.mkdir()
    _source_git(root, "init", "--quiet")
    _source_git(root, "config", "core.autocrlf", "false")
    _source_git(root, "config", "core.excludesFile", os.devnull)
    tracked = root / "tracked.txt"
    tracked.write_text("initial\n", encoding="utf-8")
    (root / "pyproject.toml").write_text(
        (REPOSITORY_ROOT / "pyproject.toml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    _source_git(root, "add", "tracked.txt", "pyproject.toml")
    _source_git(root, "commit", "--quiet", "-m", "initial")
    revision = _source_git(root, "rev-parse", "HEAD")
    monkeypatch.setattr(install_linux, "__file__", str(root / "deploy/knowledge_base/install_linux.py"))
    monkeypatch.setattr(install_linux, "_verify_source_tree", lambda _root:
                        repository_layout_declarations(_root / "pyproject.toml", repository_root=_root))
    monkeypatch.setattr(install_linux, "HOST_CONTROL_SECURE_PATH_V1", os.environ["PATH"])
    # 此例断言 Git 身份；文件形态仍真实核验，POSIX 属主由权限专项负责。
    monkeypatch.setattr(install_linux, "_trusted_source_metadata",
        lambda info, *, directory: stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))

    install_linux._verify_install_source(root, revision)
    with pytest.raises(install_linux.KnowledgeInstallationError, match="installation_source_revision_mismatch"):
        install_linux._verify_install_source(root, "0" * len(revision))
    tracked.write_text("changed\n", encoding="utf-8")
    with pytest.raises(install_linux.KnowledgeInstallationError, match="installation_source_checkout_dirty"):
        install_linux._verify_install_source(root, revision)
    tracked.write_text("initial\n", encoding="utf-8")
    (root / "untracked.txt").write_text("new\n", encoding="utf-8")
    with pytest.raises(install_linux.KnowledgeInstallationError, match="installation_source_checkout_dirty"):
        install_linux._verify_install_source(root, revision)


@pytest.mark.parametrize("linked_boundary", ("code", "parent"))
def test_install_source_tree_rejects_linked_code_before_git(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    linked_boundary: str,
    symlink_path: Callable[..., None],
) -> None:
    """源码或迁移包的中间父目录出现链接时，即使 Git 可读也不得进入安装身份查询。"""

    root = tmp_path / "source"
    for name in ("src", "deploy", "scripts", ".git"):
        (root / name).mkdir(parents=True)
    layout = (REPOSITORY_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    link = root / "scripts/injected.py"
    outside = tmp_path / "outside.py"
    if linked_boundary == "parent":
        layout = layout.replace('source_path = "deploy"', 'source_path = "ops/python/deploy"')
        layout = layout.replace('["src", "."]', '["src", ".", "ops/python"]')
        outside = tmp_path / "outside-parent"
        (outside / "deploy").mkdir(parents=True)
        (root / "ops").mkdir()
        link = root / "ops/python"
    else:
        outside.write_text("pass\n", encoding="utf-8")
    (root / "pyproject.toml").write_text(layout, encoding="utf-8")
    symlink_path(link, outside, target_is_directory=linked_boundary == "parent")
    monkeypatch.setattr(
        install_linux,
        "_trusted_source_metadata",
        lambda info, *, directory: (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)),
    )
    with pytest.raises(install_linux.KnowledgeInstallationError, match="installation_source_tree_untrusted"):
        install_linux._verify_source_tree(root)


@pytest.fixture(scope="module")
def source_trust_wheel(tmp_path_factory: pytest.TempPathFactory) -> CandidateWheel:
    """以结构样本提供已核验的制品身份；源码信任场景只改变各自隔离的角色目录。"""
    return candidate_context(tmp_path_factory.mktemp("source-trust-wheel"))


@pytest.mark.parametrize(("role_root", "deployment_root"), (
    ("src", "deploy"), ("internal/src", "ops/python/deploy"),
))
@pytest.mark.parametrize("change", ("tracked", "untracked", "assume-unchanged", "skip-worktree", "replacement"))
def test_install_identity_follows_declared_wheel_packages_without_hiding_role_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source_trust_wheel: CandidateWheel,
    role_root: str, deployment_root: str, change: str,
) -> None:
    """仅忽略声明的 wheel 包；角色修改不能被索引标志或替换提交隐藏。"""
    for name in tuple(os.environ):
        if name.upper().startswith("GIT_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    root = tmp_path / "source"
    root.mkdir()
    source = (REPOSITORY_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    source = source.replace('source_path = "src/', 'source_path = "production/src/')
    source = source.replace('module-root = "src"', 'module-root = "production/src"')
    import_roots = f'["production/src", "{role_root}", "."'
    if deployment_root != "deploy":
        import_roots += f', "{Path(deployment_root).parent.as_posix()}"'
    source = source.replace('["src", "."]', import_roots + "]")
    source = source.replace('source_path = "scripts"', f'source_path = "{role_root}/scripts"')
    source = source.replace('source_path = "deploy"', f'source_path = "{deployment_root}"')
    configuration = root / "pyproject.toml"
    configuration.write_text(source, encoding="utf-8")
    layout = repository_layout_declarations(configuration, repository_root=root)
    for package in layout:
        directory = root / package.source_path
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "__init__.py").write_text("# 初始声明包\n", encoding="utf-8")
    role_filename = "extra.py" if change == "untracked" else "__init__.py"
    if os.name == "posix" and role_root == "src" and change == "assume-unchanged":
        # POSIX 允许这些文件名字符；Git 的 NUL 记录不能经过通用换行转换。
        role_filename = "source\rwith-tab\t.py"
        (root / role_root / "scripts" / role_filename).write_text("# 初始角色源码\n", encoding="utf-8")
    contracts = root / "docs/knowledge_base/contract"
    contracts.mkdir(parents=True)
    candidate, version = b"candidate", b"version"
    (contracts / "candidate-lock.json").write_bytes(candidate)
    (contracts / "SHA256SUMS.txt").write_bytes(version)
    _source_git(root, "init", "--quiet")
    _source_git(root, "config", "core.autocrlf", "false")
    if "\r" in role_filename:
        included = root / ".git/trusted\rinclude\t.config"
        included.write_text("", encoding="utf-8")
        _source_git(root, "config", "include.path", str(included))
    _source_git(root, "add", ".")
    _source_git(root, "commit", "--quiet", "-m", "initial")
    revision = _source_git(root, "rev-parse", "HEAD")
    wheel = replace(source_trust_wheel, source_commit=revision,
        candidate_lock_digest="sha256:" + hashlib.sha256(candidate).hexdigest(),
        version_manifest_digest="sha256:" + hashlib.sha256(version).hexdigest())
    executable = shutil.which("git")
    assert executable is not None
    actual_run = install_candidate._run_installation_command

    def run_git(
        arguments: list[str], **kwargs: Any,
    ) -> subprocess.CompletedProcess[bytes]:
        """Windows 隔离安全 PATH 的平台差异；Git 进程、查询参数与输出保持真实。"""
        assert arguments[0] == "git"
        return actual_run([executable, *arguments[1:]], **kwargs)

    monkeypatch.setattr(install_candidate, "_run_installation_command", run_git)
    # 此例只验证跨平台 Git 身份；POSIX 属主、链接及模式由独立平台场景核验。
    monkeypatch.setattr(install_candidate, "_require_root_input", lambda _path: None)
    monkeypatch.setattr(install_linux, "__file__", str(root / deployment_root / "knowledge_base/install_linux.py"))
    monkeypatch.setattr(install_linux, "_verify_source_tree", lambda _root: layout)
    monkeypatch.setattr(install_linux, "HOST_CONTROL_SECURE_PATH_V1", os.environ["PATH"])
    monkeypatch.setattr(install_linux, "_trusted_source_metadata",
        lambda info, *, directory: stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))

    checkers: tuple[Callable[[], None], ...] = (
        lambda: install_candidate._verify_candidate_source(root, wheel),
        lambda: install_linux._verify_install_source(root, revision),
    )

    core = root / "production/src/app/__init__.py"
    role = root / role_root / "scripts" / role_filename
    if change in {"assume-unchanged", "skip-worktree"}:
        _source_git(root, "update-index", f"--{change}",
                    core.relative_to(root).as_posix(), role.relative_to(root).as_posix())
    index = root / ".git/index"
    initial_index = index.read_bytes()
    # 未跟踪文件和替换提交在角色文件改变前，与普通索引场景的工作树相同。
    baseline_checks = () if change in {"untracked", "replacement"} else checkers
    for verify in baseline_checks:
        verify()
        assert index.read_bytes() == initial_index
    core.write_text("# 核心由已核 wheel 提供\n", encoding="utf-8")
    for verify in baseline_checks:
        verify()
        assert index.read_bytes() == initial_index
    role.write_text("# 未核的角色修改\n", encoding="utf-8")
    if change == "replacement":
        _source_git(root, "add", role.relative_to(root).as_posix())
        _source_git(root, "commit", "--quiet", "-m", "replacement")
        replacement = _source_git(root, "rev-parse", "HEAD")
        _source_git(root, "reset", "--soft", revision)
        _source_git(root, "replace", revision, replacement)
        initial_index = index.read_bytes()
    for verify in checkers:
        with pytest.raises((CandidateWheelError, install_linux.KnowledgeInstallationError),
                           match="candidate_role_source_identity_mismatch|installation_source_checkout_dirty"):
            verify()
        assert index.read_bytes() == initial_index


def test_install_git_projection_rejects_a_role_inside_a_wheel_exclusion() -> None:
    """尚未导入核心解析器时，也不能让错误布局把活动角色吞入 wheel 排除面。"""
    with pytest.raises(ValueError, match="installation_source_layout_overlaps_roles"):
        wheel_source_git_exclusions([
            {"source_path": "python/app", "distribution": "wheel"},
            {"source_path": "python/app/internal_tools", "distribution": "none"},
        ])


def _source_tree_with_frontend(root: Path, symlink_path: Callable[..., None]) -> Path:
    """安装过程验证维护脚本。独立前端依赖目录不参与 Python 源码装配。"""
    for name in ("deploy", "scripts", ".git", "docs/knowledge_base/contract"):
        (root / name).mkdir(parents=True, exist_ok=True)
    (root / "pyproject.toml").write_text(
        (REPOSITORY_ROOT / "pyproject.toml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    for package in repository_layout_declarations(root / "pyproject.toml", repository_root=root):
        if package.distribution != "wheel":
            (root / package.source_path).mkdir(parents=True, exist_ok=True)
    (root / "docs/knowledge_base/contract/candidate-lock.json").write_bytes(b"candidate")
    (root / "docs/knowledge_base/contract/SHA256SUMS.txt").write_bytes(b"version")
    dependencies = root / "frontend/node_modules"
    (dependencies / ".bin").mkdir(parents=True)
    (dependencies / "js-yaml/bin").mkdir(parents=True)
    (dependencies.parent / "package.json").write_text("{}", encoding="utf-8")
    (dependencies.parent / "package-lock.json").write_text("{}", encoding="utf-8")
    (dependencies / "js-yaml/bin/js-yaml.js").write_text("export {};\n", encoding="utf-8")
    symlink_path(dependencies / ".bin/js-yaml", Path("../js-yaml/bin/js-yaml.js"))
    protected = root / "scripts/common"
    protected.mkdir()
    (protected / "__init__.py").write_text("", encoding="utf-8")
    return protected.parent


def _verify_source_trust(
    root: Path, checker: str, wheel: CandidateWheel, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """两个安装阶段都执行真实目录遍历，仅替换与权限用例无关的 Git 身份命令。"""
    def git_identity(arguments: list[str] | tuple[str, ...], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        """目录信任通过后提供选定 wheel 的提交，不模拟文件类型或访问权限。"""
        assert arguments[0] == "git"
        identity = tuple(arguments[-2:])
        output = (
            wheel.source_commit if identity == ("rev-parse", "HEAD")
            else str(root) if identity == ("rev-parse", "--show-toplevel") else ""
        )
        assert output or "status" in arguments or "config" in arguments or "ls-files" in arguments
        return subprocess.CompletedProcess(arguments, 0, output.encode("utf-8"), b"")

    if checker == "knowledge":
        monkeypatch.setattr(install_linux, "__file__", str(root / "deploy/knowledge_base/install_linux.py"))
        monkeypatch.setattr(subprocess, "run", git_identity)
        install_linux._verify_install_source(root, wheel.source_commit)
        return
    monkeypatch.setattr(install_candidate, "_run_installation_command", git_identity)
    install_candidate._verify_candidate_source(root, wheel)


def test_candidate_source_uses_the_declared_frontend_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source_trust_wheel: CandidateWheel,
    symlink_path: Callable[..., None],
) -> None:
    """迁移后的 web 目录继续排除，邻近 Python 源码仍须通过原信任检查。"""
    root = tmp_path / "source"
    _source_tree_with_frontend(root, symlink_path)
    configuration = root / "pyproject.toml"
    business = root / "scripts"
    web = root / "frontend/node_modules/example"
    web.mkdir(parents=True)
    (web / "third_party.py").write_text("# 非 Python 执行面\n", encoding="utf-8")
    module = business / "application.py"
    module.write_text("# 受信角色源码\n", encoding="utf-8")
    inspected: list[Path] = []

    def require_source(path: Path) -> None:
        """隔离 POSIX 属主事实，但保留遍历对象及排除边界的真实路径判定。"""
        if path.is_relative_to(root / "frontend"):
            pytest.fail("已声明包的前端内容不得进入 Python 源码扫描")
        if path == module and module.read_text(encoding="utf-8") == "untrusted":
            raise CandidateWheelError("candidate_install_input_not_root_owned")
        inspected.append(path)

    def git_identity(arguments: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        """只替换本例不验证的 Git 身份命令，不替换源码扫描。"""
        output = (
            source_trust_wheel.source_commit if arguments[-2:] == ["rev-parse", "HEAD"]
            else str(root) if arguments[-2:] == ["rev-parse", "--show-toplevel"] else ""
        )
        return subprocess.CompletedProcess(arguments, 0, output.encode("utf-8"), b"")

    monkeypatch.setattr(install_candidate, "_require_root_input", require_source)
    monkeypatch.setattr(install_candidate, "_run_installation_command", git_identity)
    install_candidate._verify_candidate_source(root, source_trust_wheel)
    assert business in inspected and module in inspected
    assert inspected.index(configuration) < inspected.index(business)
    module.write_text("untrusted", encoding="utf-8")
    with pytest.raises(CandidateWheelError, match="candidate_install_input_not_root_owned"):
        install_candidate._verify_candidate_source(root, source_trust_wheel)


@pytest.mark.parametrize("checker", ("knowledge", "bootstrap"))
@pytest.mark.parametrize("extra_link", (
    None, "scripts/injected.py", "scripts/other/node_modules/injected.py", ".git/HEAD",
))
def test_install_source_allows_frontend_links_outside_python_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source_trust_wheel: CandidateWheel,
    checker: str, extra_link: str | None, symlink_path: Callable[..., None],
) -> None:
    """真实 npm 链接仅在登记依赖根内允许；普通源码、Git 及其他 node_modules 仍拒绝链接。"""
    root = tmp_path / "source"
    _source_tree_with_frontend(root, symlink_path)
    if extra_link is not None:
        target = root / extra_link
        target.parent.mkdir(parents=True, exist_ok=True)
        symlink_path(target, root / "pyproject.toml")
    # Windows 没有 POSIX 属主/模式；此组只隔离类型和遍历边界，下一组核真实 root 权限。
    monkeypatch.setattr(install_linux, "_trusted_source_metadata",
        lambda info, *, directory: stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))

    def require_nonredirected_input(path: Path) -> None:
        """保留源码及父链的真实非链接检查，只不在此跨平台组断言 POSIX 所有权。"""
        if path.resolve() != path or any(entry.is_symlink() for entry in (path, *path.parents)):
            raise CandidateWheelError("candidate_install_input_invalid")

    monkeypatch.setattr(install_candidate, "_require_root_input", require_nonredirected_input)
    if extra_link is None:
        _verify_source_trust(root, checker, source_trust_wheel, monkeypatch)
    else:
        expected = install_linux.KnowledgeInstallationError if checker == "knowledge" else CandidateWheelError
        with pytest.raises(expected, match=(
            "installation_source_(tree_untrusted|identity_unavailable)"
            "|candidate_install_(input_invalid|git_metadata_untrusted)"
        )):
            _verify_source_trust(root, checker, source_trust_wheel, monkeypatch)


@pytest.mark.skipif(sys.platform != "linux" or getattr(os, "geteuid", lambda: -1)() != 0,
                    reason="需要真实 Linux root 属主、目录模式及符号链接")
@pytest.mark.parametrize("checker", ("knowledge", "bootstrap"))
@pytest.mark.parametrize("fault", (None, "root-link", "root-writable", "root-owner", "root-file",
                                   "parent-link", "parent-writable"))
@pytest.mark.requires_root
def test_install_script_package_root_keeps_native_trust_boundary(
    monkeypatch: pytest.MonkeyPatch, source_trust_wheel: CandidateWheel, checker: str, fault: str | None,
    symlink_path: Callable[..., None],
) -> None:
    """两个安装器均要求声明的脚本包是目录，根与父链换绑、开放写入或非 root 属主均阻断。"""
    with TemporaryDirectory(prefix="lyraflock-install-source-trust-", dir="/root") as temporary:
        parent = Path(temporary)
        root = parent / "source"
        package = _source_tree_with_frontend(root, symlink_path)
        if fault in {"root-link", "root-file", "parent-link"}:
            replaced = package.parent if fault == "parent-link" else package
            moved = parent / "replaced"
            replaced.rename(moved)
            if fault == "root-file":
                replaced.write_text("not a directory", encoding="utf-8")
            else:
                replaced.symlink_to(moved, target_is_directory=True)
        elif fault in {"root-writable", "parent-writable"}:
            (package.parent if fault == "parent-writable" else package).chmod(0o775)
        elif fault == "root-owner":
            os.chown(package, 10001, 0)
        if fault is None:
            _verify_source_trust(root, checker, source_trust_wheel, monkeypatch)
        else:
            expected = install_linux.KnowledgeInstallationError if checker == "knowledge" else CandidateWheelError
            with pytest.raises(expected, match="installation_source_tree_untrusted|candidate_install_input"):
                _verify_source_trust(root, checker, source_trust_wheel, monkeypatch)


if TYPE_CHECKING:
    from deploy.knowledge_base import install_tasks


def _digest(raw: bytes) -> str:
    """形成测试 OCI 描述符和构建记录使用的真实字节摘要。"""

    return "sha256:" + hashlib.sha256(raw).hexdigest()


def test_candidate_python_uses_only_fixed_install_command(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """预检只允许已选发行件执行固定能力探针，不能借安装命令执行任意 Python。"""

    calls: list[tuple[tuple[str, ...], dict[str, Any]]] = []

    def fake_run(arguments: tuple[str, ...], **kwargs: Any) -> SimpleNamespace:
        calls.append((arguments, kwargs))
        return SimpleNamespace(returncode=0, stdout="verified")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(install_support, "require_candidate_python_source", lambda _root: None)
    runtime_root = tmp_path / "runtime"
    command = (
        str(runtime_root / "bin/python3.12"),
        "-IBSXpycache_prefix=/dev/null",
        "-c",
        install_support.PYTHON_CAPABILITY_PROBE,
    )
    assert install_support.run_install_command(*command, candidate_python_root=runtime_root) == "verified"
    assert len(calls) == 1
    assert calls[0][0] == command
    assert calls[0][1]["cwd"] == runtime_root
    assert calls[0][1]["env"]["LD_LIBRARY_PATH"] == str(runtime_root / "lib")
    assert calls[0][1]["env"]["PATH"] == HOST_CONTROL_SECURE_PATH_V1

    with pytest.raises(install_linux.KnowledgeInstallationError, match="installation_command_not_registered"):
        install_support.run_install_command(command[0],
            "-IBS", "-c", "print('unapproved')", candidate_python_root=runtime_root)
    with pytest.raises(install_linux.KnowledgeInstallationError, match="installation_command_not_registered"):
        install_support.run_install_command(*command)
    assert len(calls) == 1


def test_host_python_install_targets_only_knowledge_runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """原发行件按相对目录安装，解释器探针只接受知识任务专属前缀。"""

    if sys.platform != "linux":
        pytest.skip("知识任务宿主安装模块仅在 Linux 导入")
    from deploy.knowledge_base import install_tasks

    source_root = tmp_path / "source"
    release = source_root / "release"
    release.mkdir(parents=True)
    expected_version = "3.12.99"
    (release / "current.json").write_text(
        json.dumps({"schema": RELEASE_IDENTITY_SCHEMA, "toolchain_versions": {"python": expected_version}}),
        encoding="utf-8",
    )
    runtime_root = tmp_path / "runtime"
    stdlib = runtime_root / "lib/python3.12"
    for directory in (
        runtime_root / "bin",
        runtime_root / "lib",
        stdlib / "encodings",
        stdlib / "importlib",
        stdlib / "json",
        stdlib / "lib-dynload",
    ):
        directory.mkdir(parents=True, exist_ok=True)
    for relative in (
        "bin/python3.12",
        "lib/libpython3.12.so.1.0",
        "lib/python3.12/encodings/__init__.py",
        "lib/python3.12/importlib/__init__.py",
        "lib/python3.12/os.py",
        "lib/python3.12/json/__init__.py",
        *(
            f"lib/python3.12/lib-dynload/{name}.so"
            for name in ("fcntl", "_posixsubprocess", "_ssl", "_hashlib", "_socket", "array", "grp", "zlib")
        ),
    ):
        (runtime_root / relative).write_bytes(relative.encode())
    cached_source = stdlib / "ssl.py"
    cached_source.write_bytes(b"# source-owned runtime member\n")
    cached_source.with_suffix(".pyc").write_bytes(b"inert source-adjacent cache")
    # 故障注入替身：仅验证安装步骤的文件与命令顺序，不构造完整宿主安装器。
    installer = cast(
        install_linux.LinuxKnowledgeInstaller,
        SimpleNamespace(
            inputs=SimpleNamespace(source_root=source_root),
            host_path=WORKBENCH_RESOURCES.host_path,
        ),
    )
    directories: list[Path] = []
    writes: list[Path] = []
    inspected: list[Path] = []
    commands: list[tuple[str, ...]] = []
    root = Path(WORKBENCH_RESOURCES.host_path(KNOWLEDGE_HOST_PYTHON_ROOT_PATH))

    monkeypatch.setattr(install_tasks, "require_trusted_input", lambda _path: None)
    monkeypatch.setattr(install_tasks, "ensure_directory", lambda path, **_kwargs: directories.append(path))
    monkeypatch.setattr(install_tasks, "write_install_file", lambda path, _raw, **_kwargs: writes.append(path))
    monkeypatch.setattr(
        install_tasks, "_remove_host_python_caches", lambda _root: writes.append(root / "cache-cleanup"),
    )
    monkeypatch.setattr(install_tasks, "require_candidate_python_source", inspected.append)

    def probe(*arguments: str, **_kwargs: object) -> str:
        commands.append(arguments)
        return "\n".join((expected_version, str(root), str(root / "lib/libpython3.12.so.1.0")))

    monkeypatch.setattr(install_tasks, "run_install_command", probe)
    install_tasks.install_host_python(installer, runtime_root, standard_library=b"built standard library")

    assert root / "bin/python3.12" in writes
    assert root / "lib/libpython3.12.so.1.0" in writes
    assert root / "lib/python3.12/ssl.py" in writes
    assert not any(target.suffix == ".pyc" for target in writes)
    assert all(target.is_relative_to(root) for target in writes)
    assert writes[-3:] == [root / "cache-cleanup", root / "lib/python312.zip", root / "bin/python3.12"]
    assert root.parent in directories and root in directories
    assert inspected == [root]
    assert commands == [(str(root / "bin/python3.12"), "-IBSXpycache_prefix=/dev/null",
                         "-c", install_support.PYTHON_CAPABILITY_PROBE)]

    monkeypatch.setattr(
        install_tasks,
        "run_install_command",
        lambda *_arguments, **_kwargs: f"{expected_version}\n/usr\n/usr/lib/libpython3.12.so.1.0",
    )
    with pytest.raises(install_linux.KnowledgeInstallationError, match="task_python_runtime_identity_mismatch"):
        install_tasks.install_host_python(installer, runtime_root, standard_library=b"built standard library")

    retained_writes = list(writes)
    cached_source.unlink()
    with pytest.raises(install_linux.KnowledgeInstallationError, match="^task_python_sourceless_bytecode_forbidden$"):
        install_tasks.install_host_python(installer, runtime_root, standard_library=b"built standard library")
    assert writes == retained_writes
    cached_source.write_bytes(b"# source-owned runtime member\n")
    library = runtime_root / "lib/libpython3.12.so.1.0"
    saved_library = library.read_bytes()
    library.unlink()
    with pytest.raises(install_linux.KnowledgeInstallationError, match="^task_python_runtime_incomplete$"):
        install_tasks.install_host_python(installer, runtime_root, standard_library=b"built standard library")
    assert writes == retained_writes
    library.write_bytes(saved_library)

    for unsupported_version in (None, 31299, "3.13.1"):
        (release / "current.json").write_text(
            json.dumps({"schema": RELEASE_IDENTITY_SCHEMA, "toolchain_versions": {"python": unsupported_version}}),
            encoding="utf-8",
        )
        with pytest.raises(install_linux.KnowledgeInstallationError, match="^task_python_release_version_unsupported$"):
            install_tasks.install_host_python(installer, runtime_root, standard_library=b"built standard library")
    assert writes == retained_writes


@pytest.mark.skipif(os.name != "posix", reason="宿主归档启动策略使用 POSIX 和 /dev/null")
def test_host_python_archive_keeps_package_sources_and_resources(tmp_path: Path) -> None:
    """预编译成员直接执行，包内其余源码与资源仍可用；不可达资料不成为编译前提。"""
    from deploy.knowledge_base.host_python_archive import build_host_python_archive_v1
    from deploy.knowledge_base.kbctl_launch_artifact import _assemble_kbctl_launch_install_artifact_v1

    runtime = tmp_path / "python"
    stdlib = runtime / "lib/python3.12"
    contents = {
        "email.py": b"import webbrowser\n",
        "email/__init__.py": b"",
        "email/active.py": b"VALUE = 'installed-source'\n",
        "email/passive.py": b"VALUE = 'source-child'\n",
        "email/notes.py": b"invalid Python documentation\n",
        "email/resource.txt": b"package-data",
        "email/active.pyc": b"untrusted bytecode",
        "webbrowser.py": b"unreferenced invalid source\n",
    }
    files = []
    for name, raw in contents.items():
        path = stdlib / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        files.append((path, path, 0o644))
    archive = tmp_path / "python312.zip"
    helper = _assemble_kbctl_launch_install_artifact_v1(
        (("host_entry.py", b"from email.active import VALUE\n"),),
        main_source=(f"sys.path.insert(0, {str(archive)!r})\n"
                     "def reject_compile(event, args):\n"
                     "    if event == 'compile' and str(args[1]).endswith('/email/active.py'):\n"
                     "        raise AssertionError('archive source recompiled')\n"
                     "sys.addaudithook(reject_compile)\n"
                     "from host_entry import VALUE\nfrom importlib import import_module\n"
                     "passive = import_module('email.passive')\n"
                     "from importlib.resources import files\n"
                     "print(VALUE, passive.VALUE, files('email').joinpath('resource.txt').read_text())\n").encode(),
    )
    payload = build_host_python_archive_v1(runtime, files, (helper.content,))
    with zipfile.ZipFile(io.BytesIO(payload)) as packaged:
        assert "email/__init__.pyc" in packaged.namelist()
        assert "email.py" not in packaged.namelist()
        assert packaged.read("email/notes.py") == contents["email/notes.py"]
        assert "email/passive.pyc" not in packaged.namelist()
        assert "webbrowser.py" not in packaged.namelist()
        assert packaged.read("email/active.pyc") != contents["email/active.pyc"]
    archive.write_bytes(payload)
    executable = tmp_path / "host.pyz"
    executable.write_bytes(helper.content)
    completed = subprocess.run(
        (sys.executable, "-IBSXpycache_prefix=/dev/null", str(executable)),
        cwd=tmp_path, capture_output=True, text=True, check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout == "installed-source source-child package-data\n"
    invalid = _assemble_kbctl_launch_install_artifact_v1((("host_entry.py", b"import email.notes\n"),))
    with pytest.raises(SyntaxError):
        build_host_python_archive_v1(runtime, files, (invalid.content,))


@pytest.mark.parametrize("kind", ("file", "directory", "broken_link"))
def test_python_source_archive_is_rejected_before_candidate_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, symlink_path: Callable[..., None],
) -> None:
    """候选源码树中的优先 ZIP 不能改变探针与安装来源，包括悬空链接。"""
    from deploy.knowledge_base import install_tasks

    archive = tmp_path / "lib/python312.zip"
    archive.parent.mkdir()
    if kind == "file":
        archive.write_bytes(b"foreign standard library")
    elif kind == "directory":
        archive.mkdir()
    else:
        symlink_path(archive, tmp_path / "missing")
    monkeypatch.setattr(install_tasks,
        "run_install_command", lambda *_args, **_kwargs: pytest.fail("candidate was executed"))
    with pytest.raises(install_linux.KnowledgeInstallationError, match="^task_python_source_archive_not_allowed$"):
        install_tasks._probe_candidate_python(tmp_path, "3.12.10")


@pytest.mark.requires_root
@pytest.mark.skipif(sys.platform != "linux" or os.geteuid() != 0, reason="验证真实 root 安装文件及写入保护")
def test_host_python_rejects_overwriting_existing_runtime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """拒绝覆盖运行文件，内容、归属与权限保持首次安装值。"""
    from deploy.knowledge_base import install_tasks

    with TemporaryDirectory(prefix="lyraflock-kb-python-init-", dir="/root") as directory:
        root = Path(directory)
        source, target = root / "source", root / "installed"
        source_module = source / "lib/python3.12/example.py"
        source_python = source / "bin/python3.12"
        for path in (source_module, source_python):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"original")
        (target / "lib/python3.12").mkdir(parents=True)
        installer = cast(install_linux.LinuxKnowledgeInstaller, SimpleNamespace(
            host_path=lambda path: target / path.relative_to(KNOWLEDGE_HOST_PYTHON_ROOT_PATH),
        ))
        files = [(path, target / path.relative_to(source), mode)
                 for path, mode in ((source_module, 0o644), (source_python, 0o755))]
        # 本例只隔离 ABI 清单及能力子进程；目录、owner、mode 和文件发布均使用真实内核与安装实现。
        monkeypatch.setattr(install_tasks, "host_python_install_files", lambda *_args: ("3.12.10", files))
        monkeypatch.setattr(install_tasks, "require_candidate_python_source", lambda _root: None)
        monkeypatch.setattr(install_tasks, "run_install_command", lambda *_args, **_kwargs:
                            f"3.12.10\n{target}\n{target}/lib/libpython3.12.so.1.0")
        install_tasks.install_host_python(installer, source, standard_library=b"stdlib-original")
        source_module.write_bytes(b"updated")
        source_python.write_bytes(b"updated")
        with pytest.raises(install_linux.KnowledgeInstallationError, match="installation_input_changed"):
            install_tasks.install_host_python(installer, source, standard_library=b"stdlib-updated")
        assert (target / "lib/python3.12/example.py").read_bytes() == b"original"
        assert (target / "bin/python3.12").read_bytes() == b"original"
        for path, mode in ((target / "lib/python3.12/example.py", 0o644), (target / "bin/python3.12", 0o755)):
            assert path.read_bytes() == b"original"
            metadata = path.stat()
            assert (metadata.st_uid, metadata.st_gid, stat.S_IMODE(metadata.st_mode), metadata.st_nlink) == (
                0, 0, mode, 1,
            )
        assert (target / "lib/python312.zip").read_bytes() == b"stdlib-original"


def test_host_python_update_removes_only_managed_caches(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """旧缓存全部退休，源码保留；缓存内的链接不能删除受管目录之外的文件。"""

    if sys.platform != "linux":
        pytest.skip("知识任务宿主安装模块仅在 Linux 导入")
    from deploy.knowledge_base import install_tasks

    runtime = tmp_path / "runtime"
    stdlib = runtime / "lib/python3.12"
    cache = stdlib / "urllib/__pycache__"
    cache.mkdir(parents=True)
    source = cache.parent / "__init__.py"
    source.write_bytes(b"")
    (cache / "__init__.cpython-312.pyc").write_bytes(b"old bytecode")
    outside = tmp_path / "outside"
    outside.mkdir()
    protected = outside / "protected"
    protected.write_bytes(b"keep")
    (cache / "external").symlink_to(outside, target_is_directory=True)

    def trusted(path: Path) -> None:
        if path.resolve() != path:
            raise OSError("redirected")

    monkeypatch.setattr(install_tasks, "require_trusted_input", trusted)

    install_tasks._remove_host_python_caches(runtime)
    assert not cache.exists() and source.read_bytes() == b"" and protected.read_bytes() == b"keep"

    cache.symlink_to(outside, target_is_directory=True)
    with pytest.raises(OSError, match="redirected"):
        install_tasks._remove_host_python_caches(runtime)
    assert protected.read_bytes() == b"keep"


@pytest.mark.requires_root
def test_candidate_python_source_rejects_writable_linked_or_colon_path() -> None:
    """候选入口独立拒绝可改写、硬链接和会拆分动态库搜索路径的来源。"""

    if sys.platform != "linux" or os.geteuid() != 0:
        pytest.skip("候选 Python 的宿主 root 身份只在 Linux root 测试环境验证")
    with TemporaryDirectory(prefix="lyraflock-kb-python-source-", dir="/root") as directory:
        runtime_root = Path(directory) / "runtime"
        binary = runtime_root / "bin/python3.12"
        library = runtime_root / "lib/libpython3.12.so.1.0"
        binary.parent.mkdir(parents=True)
        library.parent.mkdir()
        binary.write_bytes(b"candidate")
        binary.chmod(0o755)
        library.write_bytes(b"library")
        install_support.require_candidate_python_source(runtime_root)

        runtime_root.chmod(0o775)
        with pytest.raises(install_linux.KnowledgeInstallationError, match="task_python_candidate_source_invalid"):
            install_support.require_candidate_python_source(runtime_root)
        runtime_root.chmod(0o755)
        binary.chmod(0o775)
        with pytest.raises(install_linux.KnowledgeInstallationError, match="task_python_candidate_source_invalid"):
            install_support.require_candidate_python_source(runtime_root)
        binary.chmod(0o755)
        linked = Path(directory) / "linked-python"
        os.link(binary, linked)
        with pytest.raises(install_linux.KnowledgeInstallationError, match="task_python_candidate_source_invalid"):
            install_support.require_candidate_python_source(runtime_root)
        linked.unlink()
        with pytest.raises(install_linux.KnowledgeInstallationError, match="task_python_candidate_source_invalid"):
            install_support.require_candidate_python_source(runtime_root.with_name("runtime:extra"))


def _oci_layout(root: Path) -> tuple[str, str, Path]:
    """建立带一个 config 和 layer 的可独立损坏的 linux/amd64 布局。"""

    blobs = root / "blobs/sha256"
    blobs.mkdir(parents=True)
    config, layer = b'{"architecture":"amd64","os":"linux"}', b"verified-layer"
    config_digest, layer_digest = _digest(config), _digest(layer)
    config_path = blobs / config_digest.removeprefix("sha256:")
    layer_path = blobs / layer_digest.removeprefix("sha256:")
    config_path.write_bytes(config)
    layer_path.write_bytes(layer)
    manifest = canonical_json_bytes_v1(
        {
            "schemaVersion": 2,
            "config": {
                "mediaType": "application/vnd.oci.image.config.v1+json",
                "digest": config_digest,
                "size": len(config),
            },
            "layers": [
                {"mediaType": "application/vnd.oci.image.layer.v1.tar+gzip", "digest": layer_digest, "size": len(layer)}
            ],
        }
    )
    manifest_digest = _digest(manifest)
    (blobs / manifest_digest.removeprefix("sha256:")).write_bytes(manifest)
    index = canonical_json_bytes_v1(
        {
            "schemaVersion": 2,
            "manifests": [
                {
                    "mediaType": "application/vnd.oci.image.manifest.v1+json",
                    "digest": manifest_digest,
                    "size": len(manifest),
                    "platform": {"os": "linux", "architecture": "amd64"},
                }
            ],
        }
    )
    (root / "index.json").write_bytes(index)
    return _digest(index), manifest_digest, layer_path


def _assets(
    tmp_path: Path,
) -> tuple[install_linux.KnowledgeInstallation, install_tasks.KnowledgeTaskAssets, Path]:
    """提供完整但很小的安装输入，只有指定样本会被故障注入。"""

    from deploy.knowledge_base import install_tasks

    source = tmp_path / "source"
    (source / "release").mkdir(parents=True)
    verification = tmp_path / "verification"
    verification.mkdir()
    candidate = candidate_context(tmp_path / "candidate")
    context = candidate.context_root
    (source / "pyproject.toml").write_bytes((REPOSITORY_ROOT / "pyproject.toml").read_bytes())
    python = tmp_path / "python"
    python.mkdir()
    # 镜像构建清单与验证包中的副本必须逐字节一致。
    manifest = tmp_path / "project-image-build-input-manifest.json"
    manifest_raw = candidate.manifest_path.read_bytes()
    manifest.write_bytes(manifest_raw)
    (verification / "build-input-manifest.json").write_bytes(manifest_raw)
    (verification / "docling-worker-runtime-check.json").write_bytes(b"{}")
    layers: dict[str, Path] = {}
    roots: dict[str, Path] = {}
    for code in ("project-service", "docling-worker"):
        root = tmp_path / code
        index_digest, manifest_digest, layer = _oci_layout(root)
        roots[code] = root
        layers[code] = layer
        body: dict[str, Any] = {
            "schema_version": 1,
            "source_commit": candidate.source_commit,
            "final_oci_index_digest": index_digest,
            "final_linux_amd64_manifest_digest": manifest_digest,
        }
        record = {**body, "record_digest": _digest(canonical_json_bytes_v1(body))}
        (verification / f"{code}-image.json").write_bytes(canonical_json_bytes_v1(record))
    signatures = {}
    lock = {}
    for name in CLAMAV_SIGNATURE_MEMBER_NAMES_V1:
        path = tmp_path / name
        raw = name.encode()
        path.write_bytes(raw)
        signatures[name] = path
        lock[name] = {"size": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}
    (source / "release/supply-chain.lock.json").write_text(
        json.dumps({"signature_databases": {"clamav": lock}}),
        encoding="utf-8",
    )
    (source / "release/current.json").write_text(
        json.dumps({"schema": RELEASE_IDENTITY_SCHEMA, "toolchain_versions": {"python": "3.12.10"}}),
        encoding="utf-8",
    )
    inputs = install_linux.KnowledgeInstallation(
        instance_resources=WORKBENCH_RESOURCES,
        source_root=source,
        project_build_manifest=manifest,
        source_commit=candidate.source_commit,
        image_references={},
        runtime_candidate_identity=install_support.RuntimeCandidateIdentity.from_candidate(candidate),
        isolated_root=Path("/srv/lyraflock-kb-asset-unit"),
        run_ref="01900000-0000-7000-8000-000000000001",
        embedding_model_root=tmp_path / "embedding-model",
        embedding_gpu_uuid="GPU-00000000-0000-0000-0000-000000000000",
    )
    assets = install_tasks.KnowledgeTaskAssets(
        python_runtime_root=python,
        project_build_context=context,
        image_verification_root=verification,
        project_oci_root=roots["project-service"],
        docling_oci_root=roots["docling-worker"],
        clamav_signature_files=MappingProxyType(signatures),
        operator_account="lyraflock_workbench",
    )
    return inputs, assets, layers["project-service"]


@pytest.mark.parametrize("case", [
    "same_context", "regular_lock_matches", "regular_lock_differs", "host_commit_changed",
    "image_commit_changed", "manifest_label_changed", "wheel_label_changed", "manifest_changed", "wheel_changed",
])
def test_project_image_preflight_enforces_the_selected_release(
    tmp_path: Path, case: str,
) -> None:
    """镜像、宿主、清单和锁文件都应绑定同一次构建。"""
    image_candidate = candidate_context(tmp_path / "image", source_commit="a" * 40)
    host_candidate = image_candidate
    source = tmp_path / "source"
    lock = source / "docs/knowledge_base/contract/candidate-lock.json"
    lock.parent.mkdir(parents=True)
    lock.write_bytes(b"changed" if case == "regular_lock_differs" else b"candidate")
    installer = object.__new__(install_linux.LinuxKnowledgeInstaller)
    installer.inputs = install_linux.KnowledgeInstallation(
        instance_resources=WORKBENCH_RESOURCES, source_root=source,
        isolated_root=tmp_path / "knowledge", run_ref="01900000-0000-7000-8000-000000000001",
        source_commit=host_candidate.source_commit, image_references={},
        project_build_manifest=image_candidate.manifest_path, embedding_model_root=tmp_path / "model",
        embedding_gpu_uuid="GPU-00000000-0000-0000-0000-000000000000",
    )
    installer.candidate_wheel = host_candidate
    labels = {
        "com.lyraflock-kb.build-input-manifest-digest": image_candidate.manifest_digest,
        "com.lyraflock-kb.project-runtime-wheel-sha256": _digest(image_candidate.content),
    }
    expected = "installation_project_build_input_mismatch"
    if case == "host_commit_changed":
        installer.candidate_wheel = replace(host_candidate, source_commit="b" * 40)
        expected = "installation_candidate_snapshot_changed"
    elif case == "image_commit_changed":
        installer.inputs = replace(installer.inputs, source_commit="d" * 40)
        installer.candidate_wheel = None
    elif case == "manifest_label_changed":
        labels["com.lyraflock-kb.build-input-manifest-digest"] = "sha256:" + "0" * 64
    elif case == "wheel_label_changed":
        labels["com.lyraflock-kb.project-runtime-wheel-sha256"] = "sha256:" + "0" * 64
    elif case == "manifest_changed":
        manifest = json.loads(image_candidate.manifest_path.read_bytes())
        manifest["candidate_lock_digest"] = "sha256:" + "0" * 64
        body = {key: value for key, value in manifest.items() if key != "record_digest"}
        manifest["record_digest"] = _digest(canonical_json_bytes_v1(body))
        image_candidate.manifest_path.write_bytes(canonical_json_bytes_v1(manifest))
    elif case == "wheel_changed":
        image_candidate.path.write_bytes(b"changed-wheel")
        expected = "candidate_wheel_digest_mismatch"
    context = None if case.startswith("regular_") else image_candidate.context_root
    if case in {"same_context", "regular_lock_matches"}:
        installer._require_project_image_identity({"Config": {"Labels": labels}}, project_build_context=context)
    else:
        with pytest.raises((install_linux.KnowledgeInstallationError, CandidateWheelError), match=expected):
            installer._require_project_image_identity({"Config": {"Labels": labels}}, project_build_context=context)


@pytest.mark.skipif(sys.platform != "linux", reason="任务资产预检使用 Linux 宿主约束")
def test_host_and_image_inputs_must_identify_the_same_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """允许拷贝同次构建的文件，拒绝同提交的异构 wheel 和改动的清单。"""
    from deploy.knowledge_base import binding_probe_artifact, install_tasks, kbctl_launch_artifact

    inputs, assets, _layer = _assets(tmp_path)
    manifest = inputs.project_build_manifest
    selected_wheel = candidate_context(
        tmp_path / "selected-candidate", wheel_content=next(
            (assets.project_build_context / "build-inputs/project-runtime-wheel").glob("*.whl"),
        ).read_bytes(),
    )
    assert selected_wheel.context_root != assets.project_build_context
    inputs = replace(
        inputs,
        source_commit=selected_wheel.source_commit,
        runtime_candidate_identity=install_support.RuntimeCandidateIdentity.from_candidate(selected_wheel),
    )

    installer = object.__new__(install_linux.LinuxKnowledgeInstaller)

    installer.resources = WORKBENCH_RESOURCES
    installer.inputs = inputs
    installer.run_root = tmp_path
    installer.candidate_wheel = selected_wheel
    monkeypatch.setattr(install_tasks, "_require_task_recovery_sources", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(install_tasks, "_preflight_operator_account", lambda *_args: None)
    monkeypatch.setattr(install_tasks, "_preflight_input_tree", lambda _root: None)
    monkeypatch.setattr(install_tasks, "require_trusted_input", lambda _path: None)
    monkeypatch.setattr(install_tasks, "host_python_install_files", lambda *_args: ("3.12.10", []))
    monkeypatch.setattr(install_tasks, "_probe_candidate_python", lambda *_args: None)
    monkeypatch.setattr(install_tasks, "_verified_signatures", lambda *_args: iter(()))

    launcher = kbctl_launch_artifact.KbctlLaunchInstallArtifactV1(
        content=f"#!{HOST_PYTHON312_EXECUTABLE_PATH} -IBSXpycache_prefix=/dev/null\n".encode("ascii") + b"PK\x03\x04",
    )
    probe = binding_probe_artifact.BindingProbeInstallArtifactV1(
        content=f"#!{HOST_PYTHON312_EXECUTABLE_PATH} -IBSXpycache_prefix=/dev/null\n".encode("ascii") + b"PK\x03\x04",
    )
    monkeypatch.setattr(install_tasks, "build_kbctl_launch_install_artifact_v1", lambda *_args, **_kwargs: launcher)
    monkeypatch.setattr(install_tasks, "build_binding_probe_install_artifact_v1", lambda *_args, **_kwargs: probe)
    monkeypatch.setattr(install_tasks, "build_host_python_archive_v1", lambda *_args: b"built standard library")

    expected = install_tasks.KnowledgeTaskRuntimeArtifacts((launcher, probe), b"built standard library")
    assert install_tasks.preflight_task_runtime_assets(installer, assets) == expected
    different_wheel = candidate_context(tmp_path / "other", wheel_content=project_wheel_bytes())
    assert different_wheel.content != selected_wheel.content
    installer.candidate_wheel = different_wheel
    installer.inputs = replace(
        inputs, runtime_candidate_identity=install_support.RuntimeCandidateIdentity.from_candidate(different_wheel),
    )
    with pytest.raises(install_linux.KnowledgeInstallationError, match="task_candidate_snapshot_changed"):
        install_tasks.preflight_task_runtime_assets(installer, assets)
    installer.candidate_wheel = selected_wheel
    installer.inputs = inputs

    image_manifest_copy = assets.image_verification_root / "build-input-manifest.json"
    installer.inputs = replace(installer.inputs, project_build_manifest=image_manifest_copy)
    assert install_tasks.preflight_task_runtime_assets(installer, assets) == expected
    installer.inputs = inputs

    # 验证包内的清单副本不能代替原始清单的校验。
    image_manifest_copy.write_bytes(
        canonical_json_bytes_v1({"source_commit": "different-image-source"}),
    )
    with pytest.raises(install_linux.KnowledgeInstallationError, match="task_build_input_manifest_mismatch"):
        install_tasks.preflight_task_runtime_assets(installer, assets)

    # 即使 source_commit 未变，只要保留副本不是镜像原始清单的精确字节副本也须失败。
    original_manifest = json.loads(manifest.read_text(encoding="utf-8"))
    original_manifest["project_runtime_wheel_sha256"] = "sha256:" + "0" * 64
    body = {key: value for key, value in original_manifest.items() if key != "record_digest"}
    original_manifest["record_digest"] = _digest(canonical_json_bytes_v1(body))
    image_manifest_copy.write_bytes(
        canonical_json_bytes_v1(original_manifest),
    )
    with pytest.raises(install_linux.KnowledgeInstallationError, match="task_build_input_manifest_mismatch"):
        install_tasks.preflight_task_runtime_assets(installer, assets)

    # 两条路径指向相同文件时也不能跳过提交核对。
    aliased_manifest = json.loads(manifest.read_text(encoding="utf-8"))
    aliased_manifest["source_commit"] = "d" * 40
    body = {key: value for key, value in aliased_manifest.items() if key != "record_digest"}
    aliased_manifest["record_digest"] = _digest(canonical_json_bytes_v1(body))
    image_manifest_copy.write_bytes(canonical_json_bytes_v1(aliased_manifest))
    installer.inputs = replace(inputs, project_build_manifest=image_manifest_copy)
    with pytest.raises(install_linux.KnowledgeInstallationError, match="task_build_input_manifest_mismatch"):
        install_tasks.preflight_task_runtime_assets(installer, assets)
    installer.inputs = inputs

    # 镜像记录必须绑定选定提交。
    image_manifest_copy.write_bytes(manifest.read_bytes())
    project_record_path = assets.image_verification_root / "project-service-image.json"
    project_record = json.loads(project_record_path.read_text(encoding="utf-8"))
    project_record["source_commit"] = "d" * 40
    record_body = {key: value for key, value in project_record.items() if key != "record_digest"}
    project_record["record_digest"] = _digest(canonical_json_bytes_v1(record_body))
    project_record_path.write_bytes(canonical_json_bytes_v1(project_record))
    with pytest.raises(install_linux.KnowledgeInstallationError, match="task_build_input_manifest_mismatch"):
        install_tasks.preflight_task_runtime_assets(installer, assets)


def test_shared_oci_file_verifier_rejects_linked_index(tmp_path: Path) -> None:
    """索引链接在读取任何目标字节前拒绝，避免绕过源目录身份。"""

    root = tmp_path / "oci"
    _index_digest, manifest_digest, _layer = _oci_layout(root)
    index = root / "index.json"
    os.link(index, tmp_path / "index-hardlink.json")
    with pytest.raises(OciExportVerificationError, match="image_oci_index_identity_invalid"):
        verify_linux_amd64_oci_export_files_v1(root=root, expected_manifest_digest=manifest_digest)
    if sys.platform == "linux":
        index.unlink()
        index.symlink_to(tmp_path / "index-hardlink.json")
        with pytest.raises(OciExportVerificationError, match="image_oci_index_identity_invalid"):
            verify_linux_amd64_oci_export_files_v1(root=root, expected_manifest_digest=manifest_digest)


@pytest.mark.parametrize(
    "failure",
    [
        "corrupt_oci_layer",
        "missing_oci_layer",
        "invalid_task_model_configuration",
        "missing_python_stdlib",
        "invalid_candidate_source",
    ],
)
def test_invalid_task_asset_precedes_prepare_and_service_start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure: str,
) -> None:
    """OCI、模型或 Python 来源错误须在任何安装副作用之前返回。"""

    if sys.platform != "linux":
        pytest.skip("安装器依赖 Linux 账户和 systemd 宿主模块")
    from deploy.knowledge_base import install_query, install_tasks

    inputs, assets, layer = _assets(tmp_path)
    wheel = read_candidate_wheel(assets.project_build_context)
    if failure == "corrupt_oci_layer":
        layer.write_bytes(b"damaged-layer")
    elif failure == "missing_oci_layer":
        layer.unlink()
    elif failure == "invalid_task_model_configuration":
        query = install_query.KnowledgeQueryAssets(
            task_model_environment=tmp_path / "application.env",
            timezone_wheel=tmp_path / "timezone.whl",
        )
        query.task_model_environment.write_bytes(b"")
        query.timezone_wheel.write_bytes(b"wheel")
        assets = install_tasks.KnowledgeTaskAssets(
            **{name: getattr(assets, name) for name in assets.__dataclass_fields__ if name != "query"},
            query=query,
        )
    elif failure == "invalid_candidate_source":
        candidate = assets.python_runtime_root / "bin/python3.12"
        candidate.parent.mkdir()
        candidate.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        candidate.chmod(0o755)
    monkeypatch.setattr(install_tasks, "require_trusted_input", lambda _path: None)
    monkeypatch.setattr(install_tasks, "_preflight_operator_account", lambda *_args: None)
    monkeypatch.setattr(install_tasks, "_preflight_input_tree", lambda _root: None)
    if failure != "missing_python_stdlib":
        monkeypatch.setattr(install_tasks, "host_python_install_files", lambda _installer, _root: ("3.12.10", []))
    if failure not in {"missing_python_stdlib", "invalid_candidate_source"}:
        monkeypatch.setattr(install_tasks, "_probe_candidate_python", lambda _root, _version: None)
    monkeypatch.setattr(install_query, "require_trusted_input", lambda _path: None)
    monkeypatch.setattr(
        install_tasks, "build_host_task_runtime_artifacts",
        lambda *_args, **_kwargs: pytest.fail("invalid assets reached host artifact construction"),
    )
    calls: list[str] = []

    def reject_model_configuration(environment: dict[str, str], **_kwargs: object) -> tuple[bytes, bytes]:
        """只注入配置投影拒绝；空环境仍由实际文件解析，降权和 Settings 由专用用例验证。"""
        assert environment == {}
        calls.append("model-configuration")
        raise ValueError("invalid model configuration")

    monkeypatch.setattr(install_query, "_query_model_projection", reject_model_configuration)
    installer = SimpleNamespace(
        resources=WORKBENCH_RESOURCES,
        inputs=inputs,
        run_root=tmp_path,
        candidate={},
        candidate_wheel=None,
        preflight=lambda **_kwargs: calls.append("preflight"),
        prepare=lambda **_kwargs: pytest.fail("prepare called before asset preflight"),
        start_services=lambda _model: pytest.fail("service start called before asset preflight"),
    )
    monkeypatch.setattr(install_linux, "read_install_json", lambda *_args: {})
    monkeypatch.setattr(install_linux.KnowledgeInstallation, "from_object", lambda _document: inputs)
    monkeypatch.setattr(install_linux, "LinuxKnowledgeInstaller", lambda _inputs: installer)
    monkeypatch.setattr(install_tasks.KnowledgeTaskAssets, "from_object", lambda _document: assets)

    assert (
        install_linux.main(
            ["--config", str(tmp_path / "installation.json"), "--task-assets", str(tmp_path / "task-assets.json")],
            candidate_wheel=wheel,
        )
        == 1
    )
    assert calls == (
        ["preflight", "model-configuration"] if failure == "invalid_task_model_configuration" else ["preflight"]
    )
    diagnostic = json.loads(capsys.readouterr().err)
    assert diagnostic["status"] == "incomplete"
    expected = {
        "invalid_task_model_configuration": "query_task_model_configuration_invalid",
        "missing_python_stdlib": "task_python_runtime_incomplete",
        "invalid_candidate_source": "task_python_candidate_source_invalid",
    }.get(failure, "task_oci_export_invalid:")
    assert diagnostic["reason"].startswith(expected)


@pytest.mark.parametrize(("store", "fault"), (
    ("postgres", None), ("qdrant", None), ("qdrant", "cleanup"), ("qdrant", "copy"),
    ("qdrant", "start"), ("qdrant", "create"), ("qdrant", "interrupt"),
    ("qdrant", "interrupt_unlink"), ("qdrant", "unlink"),
))
def test_database_description_job_binds_instance_and_retains_secrets_until_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source_trust_wheel: CandidateWheel,
    store: str, fault: str | None,
) -> None:
    """实例维护使用原镜像与网络，仅挂载所需凭据，清理未证实时保留副本及完整容器定位。"""
    import ipaddress

    from deploy.control_plane import local_io
    from deploy.control_plane.contracts import CommandExecutionPolicy, CompletedCommand
    from deploy.control_plane.planning import load_release_runtime_policy
    from deploy.temporary_container import TemporaryContainerCleanupError

    reference = "example.invalid/project@sha256:" + "b" * 64
    inputs = replace(
        knowledge_installation_input(tmp_path / "instance"), image_references={"project-service": reference},
        source_root=REPOSITORY_ROOT,
        project_build_manifest=source_trust_wheel.manifest_path,
        source_commit=source_trust_wheel.source_commit,
    )
    inputs.isolated_root.mkdir()
    (inputs.isolated_root / "task-assets.json").write_text(json.dumps({
        "project_build_context": str(source_trust_wheel.context_root),
        "python_runtime_root": str(tmp_path), "image_verification_root": str(tmp_path),
        "project_oci_root": str(tmp_path), "docling_oci_root": str(tmp_path), "operator_account": None,
        "clamav_signature_files": {name: str(tmp_path / name) for name in CLAMAV_SIGNATURE_MEMBER_NAMES_V1},
    }), encoding="utf-8")
    originals = inputs.run_root / "config/lyraflock-kb/secrets"
    originals.mkdir(parents=True)
    credentials = {"postgres_migrator_credentials": b"private-postgres", "qdrant_management_api_key": b"private-qdrant"}
    for name, content in credentials.items():
        (originals / name).write_bytes(content)
    request = {"store": store, "command": "check", "apply": False, "identity": "", "kind": "", "query": ""}
    observed = {"store": store, "structure_status": "current", "metadata_status": "different"}
    network, address = WORKBENCH_ENDPOINTS.control_container_network_address
    subnet = ipaddress.ip_network(WORKBENCH_RESOURCES.network_plan.data_subnet)
    image = {
        "Os": "linux", "Architecture": "amd64", "RepoDigests": [reference],
        "Config": {"Labels": {
            "com.lyraflock-kb.build-input-manifest-digest": source_trust_wheel.manifest_digest,
            "com.lyraflock-kb.project-runtime-wheel-sha256": _digest(source_trust_wheel.content),
        }},
    }
    network_state = {
        "Internal": True, "Driver": "bridge", "EnableIPv6": False, "Labels": {install_linux._LABEL: inputs.run_ref},
        "IPAM": {"Config": [{"Subnet": str(subnet), "Gateway": str(subnet.network_address + 1)}]},
    }
    container_id = "d" * 64
    actions: list[tuple[str, ...]] = []
    copies: list[Path] = []
    failure = (
        KeyboardInterrupt("description_job_interrupted") if fault in {"interrupt", "interrupt_unlink"}
        else RuntimeError("description_job_failed")
    )
    cleanup_failure = PermissionError("description_secret_cleanup_failed")
    unlink = Path.unlink

    def unlink_secret(path: Path, *, missing_ok: bool = False) -> None:
        if path in copies:
            raise cleanup_failure
        unlink(path, missing_ok=missing_ok)

    def read_secret(path: Path, *, mode: int, maximum_bytes: int) -> bytes:
        assert path.parent == originals and mode == 0o400 and maximum_bytes == 65536
        return path.read_bytes()

    def write_secret(path: Path, raw: bytes, *, uid: int, gid: int, mode: int) -> None:
        assert (uid, gid, mode) == (KNOWLEDGE_MAINTENANCE_UID_V1, KNOWLEDGE_SERVICE_GID_V1, 0o400)
        assert raw == credentials[path.name]
        path.write_bytes(raw)
        if os.name == "posix":
            path.chmod(mode)
        copies.append(path)
        if fault == "copy" and path.name == "qdrant_management_api_key":
            raise failure

    def run(args: Sequence[str], *, check: bool = True,
            execution_policy: CommandExecutionPolicy | None = None) -> CompletedCommand:
        arguments = tuple(args)
        actions.append(arguments)
        if arguments == ("docker", "image", "inspect", reference):
            output = json.dumps([image])
        elif arguments == ("docker", "network", "inspect", network):
            output = json.dumps([network_state])
        elif arguments[:2] == ("docker", "create"):
            assert check and execution_policy == CommandExecutionPolicy(hard_timeout_seconds=360)
            if fault == "create":
                raise failure
            output = container_id + "\n"
        elif arguments == ("docker", "start", "--attach", container_id):
            assert check
            if fault in {"start", "interrupt", "interrupt_unlink"}:
                raise failure
            output = json.dumps(observed)
        elif arguments == ("docker", "container", "rm", "--force", container_id):
            assert not check and all(path.exists() for path in copies)
            output = ""
        elif arguments == (
            "docker", "container", "ls", "--all", "--quiet", "--no-trunc", "--filter", f"id={container_id}",
        ):
            assert not check and all(path.exists() for path in copies)
            output = container_id if fault == "cleanup" else ""
        else:
            pytest.fail(f"unexpected command: {arguments}")
        return CompletedCommand(arguments, 0, output, "")

    def runner(*, control_environment: Mapping[str, str]) -> SimpleNamespace:
        policy = load_release_runtime_policy(inputs.source_root).policy
        assert dict(control_environment) == {
            "PATH": ":".join(path.as_posix() for path in policy.systemd.control_path),
            "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "DOCKER_CONTEXT": "default",
        }
        return SimpleNamespace(run=run, control_environment=control_environment)

    monkeypatch.setenv("DOCKER_HOST", "tcp://other-daemon.invalid:2375")
    monkeypatch.setenv("DOCKER_CONTEXT", "other-instance")
    monkeypatch.setattr(local_io, "SubprocessCommandRunner", runner)
    monkeypatch.setattr(install_linux, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(install_linux, "open_trusted_root_parent_v1", lambda _path: nullcontext())
    monkeypatch.setattr(install_linux, "ensure_directory", lambda path, *, mode: path.mkdir(mode=mode, parents=True))
    monkeypatch.setattr(install_linux, "read_trusted_root_regular_v1", read_secret)
    monkeypatch.setattr(install_linux, "write_install_file", write_secret)
    if fault in {"unlink", "interrupt_unlink"}:
        monkeypatch.setattr(Path, "unlink", unlink_secret)
    if fault == "cleanup":
        with pytest.raises(TemporaryContainerCleanupError) as failed:
            install_linux.run_database_description_job(inputs, request)
        assert failed.value.container_id == container_id
    elif fault is not None:
        expected_failure = cleanup_failure if fault == "unlink" else failure
        with pytest.raises(type(expected_failure)) as failed_execution:
            install_linux.run_database_description_job(inputs, request)
        assert failed_execution.value is expected_failure
        if fault == "interrupt_unlink":
            assert failed_execution.value.__cause__ is cleanup_failure
    else:
        assert install_linux.run_database_description_job(inputs, request) == {
            **observed, "instance_id": inputs.instance_resources.instance_id,
            "installed_source_commit": inputs.source_commit,
        }
    expected_names = {"postgres_migrator_credentials"}
    if store == "qdrant":
        expected_names.add("qdrant_management_api_key")
    assert {path.name for path in copies} == expected_names
    retained = fault in {"create", "cleanup", "unlink", "interrupt_unlink"}
    assert all(path.exists() is retained for path in copies)
    assert copies[0].parent.exists() is retained
    assert {name: (originals / name).read_bytes() for name in credentials} == credentials
    if fault == "copy":
        assert len(actions) == 2
        return
    create = actions[2]
    assert create[:3] == ("docker", "create", "--pull=never")
    for flag, value in (("--network", network), ("--ip", address),
                        ("--user", f"{KNOWLEDGE_MAINTENANCE_UID_V1}:{KNOWLEDGE_SERVICE_GID_V1}"),
                        ("--entrypoint", "/opt/lyraflock-kb/venv/bin/python")):
        assert create[create.index(flag) + 1] == value
    assert {create[index + 1] for index, arg in enumerate(create) if arg == "--mount"} == {
        f"type=bind,src={path},dst={CONTAINER_SECRET_ROOT_PATH / path.name},readonly" for path in copies
    }
    assert create[create.index(reference) + 1:-2] == ("-I", "-B", "-m", "knowledge_base.cli.database_descriptions")
    assert json.loads(create[-2]) == WORKBENCH_ENDPOINTS.to_json_object()
    assert json.loads(create[-1]) == request
    assert all(content.decode() not in " ".join(create) for content in credentials.values())
    assert len(actions) == (3 if fault == "create" else 6)


@pytest.mark.parametrize("catalog", ("current", "mismatch", "unavailable"))
def test_database_verification_requires_current_catalog(
    catalog: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """当前实例校验要求目录完全一致，结构差异和连接失败原样退出。"""
    from deploy.knowledge_base import install_linux
    from knowledge_base.adapters.postgres import connection, descriptions, migrations

    monkeypatch.setattr(sys, "argv", [
        "install-database.py", "current", json.dumps(WORKBENCH_ENDPOINTS.to_json_object()),
    ])
    monkeypatch.setattr(
        connection,
        "open_postgres_transaction_connection",
        lambda *_args, **_kwargs: nullcontext(object()),
    )

    calls: list[str] = []

    def apply_controlled(_connection: object, *, apply: bool, allow_initial: bool) -> SimpleNamespace:
        assert apply is True and allow_initial is False
        calls.append("verify")
        if catalog == "unavailable":
            raise ConnectionError("database_unavailable")
        if catalog == "mismatch":
            raise migrations.PostgresCatalogMismatchError(migrations.CatalogDifference((), (), ("function",)))
        return SimpleNamespace(
            structure=SimpleNamespace(status="no_op"), description_digest="sha256:" + "b" * 64, applied_count=2,
        )

    monkeypatch.setattr(descriptions, "sync_postgres_descriptions", apply_controlled)
    monkeypatch.setattr(migrations, "migration_result_identity_digest", lambda _result: b"a" * 32)
    if catalog != "current":
        error = migrations.PostgresCatalogMismatchError if catalog == "mismatch" else ConnectionError
        with pytest.raises(error):
            exec(install_linux._DATABASE_PROGRAM, {})
        assert capsys.readouterr().out == ""
    else:
        exec(install_linux._DATABASE_PROGRAM, {})
        assert json.loads(capsys.readouterr().out) == {
            "status": "no_op", "catalog_identity_digest": "sha256:" + (b"a" * 32).hex(),
            "description_digest": "sha256:" + "b" * 64, "description_changed_count": 2,
            "workbench_available": True,
        }
    assert calls == ["verify"]


@pytest.mark.parametrize("supplied_snapshot", (False, True))
def test_installation_records_preserve_the_configuration_and_assets_consumed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, supplied_snapshot: bool,
) -> None:
    """真实输入模型校验后，即使原文件被替换，安装记录仍来自实际消费的两份字典。"""
    from deploy.knowledge_base import install_tasks

    wheel = candidate_context(tmp_path / "candidate")
    knowledge_root, python_root = tmp_path / "knowledge", tmp_path / "python"
    configuration = {
        "source_root": str(tmp_path / "source"), "isolated_root": str(knowledge_root),
        "run_ref": "019f0000-0000-7000-8000-000000000001", "source_commit": wheel.source_commit,
        "runtime_candidate_identity": None,
        "instance_resources": WORKBENCH_RESOURCES.to_json_object(),
        "image_references": {
            name: "example.invalid/image@sha256:" + "b" * 64
            for name in (*install_linux._IMAGE_COMPONENTS, "project-service")
        },
        "project_build_manifest": str(wheel.manifest_path),
        "protected_instances_file": str(tmp_path / "protected-instances.json"),
        "embedding_model_root": str(tmp_path / "model"),
        "embedding_gpu_uuid": "GPU-00000000-0000-0000-0000-000000000000",
    }
    task_assets_document = {
        "python_runtime_root": str(python_root), "project_build_context": str(wheel.context_root),
        "image_verification_root": str(tmp_path / "verification"), "project_oci_root": str(tmp_path / "project-oci"),
        "docling_oci_root": str(tmp_path / "docling-oci"), "operator_account": None,
        "clamav_signature_files": {name: str(tmp_path / name) for name in CLAMAV_SIGNATURE_MEMBER_NAMES_V1},
    }
    config, assets_path = tmp_path / "config.json", tmp_path / "assets.json"
    config.write_text(json.dumps(configuration), encoding="utf-8")
    assets_path.write_text(json.dumps(task_assets_document), encoding="utf-8")
    installer = SimpleNamespace(
        protected_instances_digest="f" * 64, preflight=lambda **_k: None,
        require_protected_instances_unchanged=lambda: None, prepare=lambda **_k: None,
        model=lambda: None, networks=lambda: None, initialize_postgres=lambda: None,
        start_services=lambda _model: None, wait_postgres=lambda: None, install_database=lambda: None,
        require_postgres_client_access=lambda: None,
    )
    consumed_assets = []
    records = {}

    def create_installer(inputs: install_linux.KnowledgeInstallation) -> SimpleNamespace:
        assert isinstance(inputs, install_linux.KnowledgeInstallation)
        assert inputs.isolated_root == knowledge_root
        installer.inputs = inputs
        return installer

    def assets_preflight(_installer: object, assets: install_tasks.KnowledgeTaskAssets, **_kwargs: object) -> tuple[()]:
        assert isinstance(assets, install_tasks.KnowledgeTaskAssets)
        assert assets.python_runtime_root == python_root
        consumed_assets.append(assets)
        config.write_text("{}", encoding="utf-8")
        assets_path.write_text("{}", encoding="utf-8")
        return ()

    def install_assets(_installer: object, assets: object, **_kwargs: object) -> None:
        assert assets == consumed_assets[0]

    monkeypatch.setattr(install_linux, "LinuxKnowledgeInstaller", create_installer)
    monkeypatch.setattr(install_tasks, "preflight_task_runtime_assets", assets_preflight)
    monkeypatch.setattr(install_tasks, "install_task_runtime", install_assets)
    monkeypatch.setattr(
        install_linux, "write_install_file", lambda path, raw, **_kwargs: records.update({path.name: json.loads(raw)}),
    )
    assert install_linux.main(
        ["--config", str(config), "--task-assets", str(assets_path), "--defer-finalization"],
        candidate_wheel=wheel, configuration=configuration if supplied_snapshot else None,
        task_assets_document=task_assets_document if supplied_snapshot else None,
    ) == 0
    assert records["service-installation.json"] == {
        **configuration, "storage_capacity_profile": "production", "protected_instances_digest": "f" * 64,
        "runtime_candidate_identity": install_support.RuntimeCandidateIdentity.from_candidate(wheel).as_object(),
    }
    assert records["task-assets.json"] == task_assets_document
    assert configuration["runtime_candidate_identity"] is None and "query" not in task_assets_document
