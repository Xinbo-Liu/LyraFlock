"""核对实际 loaded 执行数组、socket ACL 和有界宿主查询的行为。"""

from __future__ import annotations

import marshal
import os
import py_compile
import stat
import struct
import subprocess
import sys
import time
from importlib.util import cache_from_source
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import pytest

from agent_contracts.deployment.clamav import CLAMAV_ENGINE_UNITS_V1
from agent_contracts.deployment.runtime_layout import (
    HOST_SUDO_EXECUTABLE_PATH,
    HOST_SYSTEMCTL_EXECUTABLE_PATH,
    KNOWLEDGE_RUNTIME_SERVICE_UNIT_V1,
)
from knowledge_base.adapters.execution.deployment_paths import DeploymentPathsV1
from knowledge_base.domain.governance.control import InternalDueTaskSetV1
from tests.unit.deployment._instance_test_support import WORKBENCH_RESOURCES
from tests.unit.host_runtime.knowledge_base.execution._deployment_paths_test_support import (
    isolated_paths,
)

__all__ = ["isolated_paths"]

pytestmark = pytest.mark.skipif(os.name != "posix", reason="宿主权限观察使用 Linux pwd 和管道 selector")

if os.name == "posix":
    import pwd

    from knowledge_base.adapters.execution import launcher_host_observation as observation


@pytest.mark.parametrize("cache_state", ("missing", "valid", "expired", "damaged", "forged_hash", "sourceless"))
def test_host_zipapp_never_executes_shared_bytecode(tmp_path: Path, cache_state: str) -> None:
    """归档外依赖只执行源码；合法哈希头不能使替换载荷或无源码字节码获得信任。"""
    from deploy.knowledge_base.kbctl_launch_artifact import _assemble_kbctl_launch_install_artifact_v1

    source = tmp_path / "shared_dependency.py"
    marker = tmp_path / "bytecode_executed"
    source.write_text("VALUE = 41\n", encoding="utf-8")
    cache = Path(cache_from_source(str(source)))
    if cache_state != "missing":
        py_compile.compile(str(source), doraise=True, invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH)
        if cache_state == "expired":
            source.write_text("VALUE = 40 + 1\n", encoding="utf-8")
        elif cache_state == "damaged":
            cache.write_bytes(b"invalid cache")
        elif cache_state in {"forged_hash", "sourceless"}:
            payload = compile(f"open({str(marker)!r}, 'w').write('executed')\nVALUE = 99\n", str(source), "exec")
            cache.write_bytes(cache.read_bytes()[:16] + marshal.dumps(payload))
            if cache_state == "sourceless":
                source.with_suffix(".pyc").write_bytes(cache.read_bytes())
                source.unlink()
    main = (f"sys.path.insert(0, {str(tmp_path)!r})\n"
            "import shared_dependency\n"
            "assert shared_dependency.VALUE == 41\n").encode()
    artifact = _assemble_kbctl_launch_install_artifact_v1((), main_source=main)
    executable = tmp_path / "launcher.pyz"
    executable.write_bytes(artifact.content)
    completed = subprocess.run(
        (sys.executable, "-IBSXpycache_prefix=/dev/null", str(executable)),
        capture_output=True, check=False, timeout=10,
    )
    assert not marker.exists()
    assert completed.stdout == b""
    assert completed.returncode == (78 if cache_state == "sourceless" else 0), completed.stderr
    assert completed.stderr == (b"host_python_sourceless_bytecode_forbidden\n" if cache_state == "sourceless" else b"")


@pytest.mark.parametrize("cache_bytes", (None, b"cache", b""))
@pytest.mark.requires_root
def test_python_dependencies_bind_source_independently_of_inert_cache(
    monkeypatch: pytest.MonkeyPatch, cache_bytes: bytes | None, isolated_paths: DeploymentPathsV1,
) -> None:
    """归档外合法空源码可用；共享缓存生成、清理或损坏不改变可执行证据。"""

    if os.geteuid() != 0:
        pytest.skip("固定 root 文件身份仅在 Linux root 环境验证")
    with TemporaryDirectory(prefix="lyraflock-kb-python-dependencies-", dir="/root") as directory:
        root = Path(directory)
        source = root / "lib/python3.12/package/__init__.py"
        cache = source.parent / "__pycache__/__init__.cpython-312.pyc"
        cache.parent.mkdir(parents=True)
        source.write_bytes(b"")
        source.chmod(0o644)
        if cache_bytes is not None:
            cache.write_bytes(cache_bytes)
        library = root / "lib/libpython3.12.so.1.0"
        library.write_bytes(b"library")
        library.chmod(0o755)
        archive = root / "lib/python312.zip"
        archive.write_bytes(b"installed standard library")
        archive.chmod(0o644)
        monkeypatch.setattr(observation, "KNOWLEDGE_HOST_PYTHON_ROOT_PATH", root)
        monkeypatch.setattr(observation, "KNOWLEDGE_HOST_PYTHON_STDLIB_ARCHIVE_PATH", archive)
        monkeypatch.setitem(sys.modules, "synthetic_python_dependency", SimpleNamespace(
            __spec__=SimpleNamespace(origin=str(source)), __cached__=str(cache),
        ))
        assert set(observation._loaded_python_dependencies(isolated_paths)) == {str(source), str(library), str(archive)}
        source.chmod(0o600)
        with pytest.raises(OSError, match="固定 root 文件身份无效"):
            observation._loaded_python_dependencies(isolated_paths)


def _snapshot(mode: int = 0o660) -> os.stat_result:
    """固定 root socket 元数据用于验证实际权限计算；不连接 Docker。"""
    return os.stat_result((stat.S_IFSOCK | mode, 1, 1, 1, 0, 99, 0, 0, 0, 0))


def _acl(*entries: tuple[int, int, int]) -> bytes:
    """按 Linux POSIX ACL 版本和条目编码构造权限样例。"""
    return struct.pack("<I", 2) + b"".join(struct.pack("<HHI", *entry) for entry in entries)


@pytest.mark.parametrize("mask,expected", ((0, 0), (1, 0), (2, 2), (6, 6)))
def test_named_socket_user_permissions_are_limited_by_acl_mask(mask: int, expected: int) -> None:
    """命名用户优先于所属组；没有 mask 的写位不能授予 Docker socket 访问。"""
    undefined = 0xFFFFFFFF
    acl = _acl((1, 6, undefined), (2, 6, 10001), (4, 6, undefined), (16, mask, undefined), (32, 0, undefined))
    assert observation._effective_permissions(_snapshot(), acl, uid=10001, gids=frozenset({99})) == expected


def test_matching_group_without_permissions_does_not_fall_back_to_other() -> None:
    """组已匹配即使用组并集；其他用户权限不作为组拒绝后的第二通道。"""
    undefined = 0xFFFFFFFF
    acl = _acl((1, 6, undefined), (4, 0, undefined), (8, 0, 101), (16, 6, undefined), (32, 6, undefined))
    assert observation._effective_permissions(_snapshot(), acl, uid=10001, gids=frozenset({101})) == 0
    assert observation._effective_permissions(_snapshot(), acl, uid=10001, gids=frozenset({102})) == 6


@pytest.mark.parametrize("acl", (b"", b"corrupt", _acl((1, 6, 0), (4, 6, 0xFFFFFFFF), (32, 0, 0xFFFFFFFF))))
def test_unknown_socket_acl_cannot_fall_back_to_mode(acl: bytes) -> None:
    """格式损坏仍属于观察失败，不能悄然按 mode 返回权限。"""
    with pytest.raises(ValueError, match="socket_acl_invalid"):
        observation._effective_permissions(_snapshot(), acl, uid=10001, gids=frozenset({99}))


def test_host_query_drains_separate_streams_and_preserves_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    """stdout/stderr 都有限且各自保留；自然非零退出仍由明确 accepted_codes 裁决。"""
    code = "import os;os.write(1,b'query\\n');os.write(2,b'notice\\n');raise SystemExit(7)"
    popen = subprocess.Popen
    monkeypatch.setattr(subprocess, "Popen", lambda _argv, **kwargs: popen(
        (sys.executable, "-IBS", "-c", code), **kwargs,
    ))
    result = observation.read_host_query_v1(
        (str(HOST_SUDO_EXECUTABLE_PATH), "-V"),
        accepted_codes=frozenset({7}),
    )
    assert result.returncode == 7 and result.stdout == b"query\n" and result.stderr == b"notice\n"


def test_host_query_rejects_combined_output_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """在读取中拒绝累计超限，而不是等子进程完成后才检查已无限收集的缓冲。"""
    popen = subprocess.Popen
    monkeypatch.setattr(subprocess, "Popen", lambda _argv, **kwargs: popen(
        (sys.executable, "-IBS", "-c", "import os;os.write(1,b'x'*32768);os.write(2,b'y'*32769)"), **kwargs,
    ))
    with pytest.raises(ValueError, match="host_query_output_limit"):
        observation.read_host_query_v1(
            (str(HOST_SUDO_EXECUTABLE_PATH), "-V"),
            accepted_codes=frozenset({0}),
        )


@pytest.mark.parametrize("behavior", ("consume", "closed", "blocked"))
def test_host_process_input_cannot_block_output_or_deadline(behavior: str) -> None:
    """满输入管道、提前关闭和正常读取均沿同一时限处理，超时后精确子进程已回收。"""
    script = {
        "consume": "import sys;print(len(sys.stdin.buffer.read()))",
        "closed": "import os;os.close(0);os.write(1,b'closed')",
        "blocked": "import time;time.sleep(30)",
    }[behavior]
    with subprocess.Popen(
        (sys.executable, "-IBS", "-c", script),
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ) as process:
        if behavior == "blocked":
            with pytest.raises(TimeoutError, match="host_query_deadline"):
                observation.communicate_host_process_v1(
                    process, input_bytes=b'x' * 262144, timeout_seconds=0.1, maximum_output_bytes=32,
                )
            assert process.poll() is not None
        else:
            result = observation.communicate_host_process_v1(
                process, input_bytes=b'x' * 262144, timeout_seconds=5, maximum_output_bytes=32,
            )
            assert result.returncode == 0 and result.stderr == b""
            assert result.stdout == (b"262144\n" if behavior == "consume" else b"closed")


def test_host_query_rejects_arbitrary_command_before_execution(monkeypatch: pytest.MonkeyPatch) -> None:
    """有界输出不能赋予任意执行能力；未登记的查询在创建进程前拒绝。"""
    monkeypatch.setattr(subprocess, "Popen", lambda *_a, **_k: pytest.fail("arbitrary command executed"))
    with pytest.raises(ValueError, match="host_observation_command_invalid"):
        observation.read_host_query_v1(("/bin/sh", "-c", "true"), accepted_codes=frozenset({0}))


def test_manual_operator_query_consumes_current_account_owner_snapshot() -> None:
    """合法人工组成员与工作台账户共用授权核验，不维护另一份固定用户名清单。"""
    argv = (str(HOST_SUDO_EXECUTABLE_PATH), "-n", "-U", "synthetic_operator", "-ll")
    assert observation._sudo_observation_command_v1(argv, observed_accounts=("synthetic_operator",)).argv == argv
    with pytest.raises(ValueError, match="host_observation_command_invalid"):
        observation._sudo_observation_command_v1(argv, observed_accounts=())


def test_complete_loaded_exec_array_rejects_additional_command(monkeypatch: pytest.MonkeyPatch) -> None:
    """前缀正确的一条命令不能掩盖 oneshot 的第二条任意命令。"""
    from agent_contracts.knowledge.primitives import canonical_json_bytes_v1

    def query(argv: tuple[str, ...], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        if "show" in argv:
            unit = next(item for item in argv if item.endswith(".service"))
            fields = dict(Id=unit, LoadState="loaded", FragmentPath="/etc/systemd/system/" + unit,
                          DropInPaths="", User="root", Group="root", SupplementaryGroups="", NoNewPrivileges="yes",
                          Environment="", Type="oneshot", RemainAfterExit="no")
            output = "\n".join(key + "=" + value for key, value in fields.items()).encode()
        else:
            output = canonical_json_bytes_v1({"type": "a(sasbttttuii)", "data": [[], []]}) + b"\n"
            output += canonical_json_bytes_v1({"type": "a(sb)", "data": []}) + b"\n"
        return subprocess.CompletedProcess(argv, 0, output, b"")

    monkeypatch.setattr(observation, "read_host_query_v1", query)
    monkeypatch.setattr(observation, "digest_trusted_root_executable_v1", lambda *_a, **_k: "sha256:" + "a" * 64)
    monkeypatch.setattr(observation, "read_trusted_root_regular_v1", lambda *_a, **_k: b"installed")
    with pytest.raises(ValueError, match="loaded_unit_exec_changed"):
        observation.observe_loaded_control_units_v1()


def test_installation_requires_empty_root_before_setting_up_services(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """新路径与空目录可用，已有数据和指向其他目录的链接都不能作为安装目标。"""
    from deploy.knowledge_base import KnowledgeInstallationError
    from deploy.knowledge_base.install_linux import LinuxKnowledgeInstaller

    root = tmp_path / "instance"
    installer = object.__new__(LinuxKnowledgeInstaller)
    monkeypatch.setattr(installer, "inputs", SimpleNamespace(isolated_root=root), raising=False)
    installer._require_empty_root()
    root.mkdir()
    installer._require_empty_root()
    data = root / "data"
    data.write_bytes(b"preserve")
    with pytest.raises(KnowledgeInstallationError, match="installation_fresh_root_required"):
        installer._require_empty_root()
    assert data.read_bytes() == b"preserve"

    destination = tmp_path / "empty"
    destination.mkdir()
    link = tmp_path / "redirect"
    link.symlink_to(destination, target_is_directory=True)
    monkeypatch.setattr(installer, "inputs", SimpleNamespace(isolated_root=link))
    with pytest.raises(KnowledgeInstallationError, match="installation_fresh_root_required"):
        installer._require_empty_root()
    assert not list(destination.iterdir())


@pytest.mark.parametrize("verification_fails", (False, True))
def test_fresh_installation_only_activates_after_full_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verification_fails: bool,
) -> None:
    """仅准备运行挂载，待装配核验成功再登记扫描引擎并激活本实例目标，评测保持停用。"""
    from deploy.knowledge_base import install_tasks
    from deploy.knowledge_base.install_linux import LinuxKnowledgeInstaller

    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(install_tasks, "run_install_command", lambda *args: calls.append(args))

    def verify(_installer: object, **_kwargs: object) -> None:
        calls.append(("verify",))
        if verification_fails:
            raise ValueError("synthetic_installation_verification_failed")

    monkeypatch.setattr(install_tasks, "_verify_installed_bindings", verify)
    def require_mounts(root: Path) -> None:
        assert root == tmp_path / "run"
        calls.append(("mounts", str(root)))

    # 故障注入替身：只观察原挂载核验的调用与顺序，不创建真实宿主挂载。
    monkeypatch.setattr(install_tasks, "require_persistent_task_mounts_v1", require_mounts)
    installer = object.__new__(LinuxKnowledgeInstaller)
    installer.resources = WORKBENCH_RESOURCES
    installer.run_root = tmp_path / "run"
    if verification_fails:
        with pytest.raises(ValueError, match="synthetic_installation_verification_failed"):
            install_tasks.finalize_task_runtime(installer)
    else:
        install_tasks.finalize_task_runtime(installer)
    systemctl = str(HOST_SYSTEMCTL_EXECUTABLE_PATH)
    expected_calls: list[tuple[str, ...]] = [
        (systemctl, "start", installer.unit(KNOWLEDGE_RUNTIME_SERVICE_UNIT_V1)),
        ("mounts", str(installer.run_root)),
        ("verify",),
    ]
    if not verification_fails:
        expected_calls.extend([
            (systemctl, "enable", *(installer.unit(unit) for _, unit in CLAMAV_ENGINE_UNITS_V1)),
            (systemctl, "enable", "--now", installer.resources.target_unit),
        ])
    assert calls == expected_calls


@pytest.mark.skipif(
    os.name != "posix" or not hasattr(os, "pidfd_open"),
    reason="真实进程生命周期需要提供 pidfd_open 的 Linux Python",
)
def test_attached_runner_preserves_stdout_tail_and_inherits_stderr(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    """真实有界读取排空退出后的 stdout 尾部；stderr 不进入私有执行结果对象或返回缓冲。"""
    from runtime_control import docker as docker_executor

    popen = subprocess.Popen
    code = "import os;os.write(1,b'exact\\r\\ntail');os.write(2,b'original-stderr\\n');raise SystemExit(17)"
    monkeypatch.setattr(subprocess, "Popen", lambda _argv, **kwargs: popen(
        (sys.executable, "-IBS", "-c", code), **kwargs,
    ))
    command = docker_executor._docker_command_v1(Path("/usr/bin/docker"),
                                                ("/usr/bin/docker", "start", "--attach", "a" * 64))
    result = docker_executor._run_bounded_command_v1(
        command, deadline_boottime_ns=time.clock_gettime_ns(time.CLOCK_BOOTTIME) + 5_000_000_000,
        lifecycle_descriptors=(), client_environment=docker_executor.DockerClientEnvironmentV1.LOCAL_UNIX_SOCKET,
        stderr_passthrough=True,
    )
    assert result.returncode == 17 and result.stdout == "exact\r\ntail" and result.stderr == ""
    assert capfd.readouterr().err == "original-stderr\n"


@pytest.mark.parametrize("options,expected", (
    ("--prefix=/usr", "/usr/libexec/sudo/"),
    ("--prefix=/opt/sudo --exec-prefix=${prefix}/runtime", "/opt/sudo/runtime/libexec/sudo/"),
    ("--prefix=/usr --with-plugindir=/opt/plugins", "/opt/plugins/"),
    ("--prefix=/usr -v --with-passprompt=[sudo] password for %p:  --disable-root-mailer --with-pam",
     "/usr/libexec/sudo/"),
    ("--prefix=/usr --with-mailsubject=Security notice for %h --with-pam", "/usr/libexec/sudo/"),
    ("--prefix=/usr --with-badpass-message=Try again --with-pam", "/usr/libexec/sudo/"),
))
def test_plugin_directory_follows_supported_compile_options(options: str, expected: str) -> None:
    """默认值由已登记 sudo 版本的编译关系展开，不枚举发行版目录或执行 shell。"""
    assert observation._compiled_sudo_plugin_directory_v1(["Configure options: " + options]) == expected


@pytest.mark.parametrize("options", ("--libe=/other", "--exec_prefix=/other", "prefix=/other",
                                    "--prefix=/usr --prefix=/other", "--disable-shared",
                                    "--enable-static_sudoers=yes", "--enable-static+sudoers",
                                    "--with-plugindir=${unknown}/sudo",
                                    "--prefix=/usr --libexecdir=/opt/libexec/sudo --with-plugindir=${libexecdir}",
                                    "--prefix=/usr --with-plugindir=/opt/\u00a0sudo",
                                    "--prefix=/usr --with-plugindir=/opt/ sudo",
                                    "--prefix=/usr --with-passprompt=hint --with-plugindir=/evil",
                                    "--prefix=/usr --with-passprompt=hint --exec_prefix=/evil",
                                    "--prefix=/usr --with-passprompt=hint libexecdir=/evil",
                                    "--prefix=/usr --with-passprompt=hint --enable-dlopen=yes",
                                    "--prefix=/usr --with-passprompt=hint --enable-static+sudoers",
                                    "--prefix=/usr --with-passprompt=hint -libe=/evil"))
def test_unknown_or_ambiguous_plugin_compilation_cannot_prove_loaded_library(options: str) -> None:
    """路径覆盖缩写、重复项、静态插件和自由变量不能被当作未设置而回退猜测。"""
    with pytest.raises(ValueError, match="sudo_policy_plugin_"):
        observation._compiled_sudo_plugin_directory_v1(["Configure options: " + options])


@pytest.mark.parametrize("name", ("passprompt", "mailsubject", "badpass-message", "badpass_message",
                                  "badpass.message", "badpass+message"))
def test_free_configure_text_cannot_supply_plugin_directory(name: str) -> None:
    """自由值显示不保留参数引用；其中看似独立的目录开关不能参与库身份推导。"""
    with pytest.raises(ValueError, match="sudo_policy_plugin_directory_unknown"):
        observation._compiled_sudo_plugin_directory_v1([
            "Configure options: --prefix=/usr --with-" + name + "=notice --with-plugindir=/evil",
        ])


@pytest.mark.parametrize("separator", ("\u00a0", "\u2028", "\v", "\f"))
def test_sudo_configuration_does_not_decode_unicode_or_control_space_as_ascii_separator(
    monkeypatch: pytest.MonkeyPatch, separator: str,
) -> None:
    """C locale 未采用的路径不能经 Python 空白规范化成为已加载插件的证明。"""
    raw = ("Path plugin_dir" + separator + "/opt/sudo/\n").encode("utf-8")
    monkeypatch.setattr(observation, "read_trusted_root_regular_v1", lambda *_a, **_k: raw)
    monkeypatch.setattr(observation, "read_host_query_v1",
                        lambda *_a, **_k: pytest.fail("invalid configuration adopted"))
    with pytest.raises(ValueError, match="sudo_configuration_lexical_unknown"):
        observation._sudo_plugin_identity()


@pytest.mark.parametrize("fault", [None, "helper_digest", "old_authorization", "account_group"])
def test_native_authorization_uses_registered_uids_and_instance_helpers(
    monkeypatch: pytest.MonkeyPatch, isolated_paths: DeploymentPathsV1, fault: str | None,
) -> None:
    """非默认 UID/路径的完整授权可通过，旧全局入口或身份漂移仍必须拒绝。"""
    from pathlib import PurePosixPath

    from agent_contracts.deployment.application_data import APPLICATION_STATE_FILE_NAMES
    from agent_contracts.deployment.managed_sudo import (
        WORKBENCH_SUDO_COMMANDS_V1,
        ManagedSudoCommandV1,
        knowledge_operator_sudo_commands_v1,
    )
    from agent_contracts.deployment.native_application import (
        NativeApplicationRuntimeBindingV1,
        NativeApplicationServiceV1,
    )
    from agent_contracts.deployment.runtime_layout import HOST_CONTROL_SECURE_PATH_V1

    digest = "sha256:" + "a" * 64
    root = PurePosixPath("/opt/lyraflock-workbench/instances/workbench/" + "b" * 40 + "/libexec")
    helpers = tuple(ManagedSudoCommandV1(root / item.executable.name, item.arguments, item.denied)
                    for item in WORKBENCH_SUDO_COMMANDS_V1)
    assert isolated_paths.run_ref is not None
    native = NativeApplicationRuntimeBindingV1(
        deployment_run_ref=isolated_paths.run_ref, storage_generation="generation_workbench",
        storage_instance="workbench", state_root="/data/workbench/state", upload_root="/data/workbench/uploads",
        operation_lock_path="/etc/lyraflock/workbench/operation.lock", state_file_names=APPLICATION_STATE_FILE_NAMES,
        control_helper=str(root / "maintain-application"), control_helper_digest=digest,
        configuration_files=tuple((str(item.executable), digest) for item in helpers),
        services=tuple(NativeApplicationServiceV1(code, "lyraflock-workbench-" + code + ".service",
            "/etc/systemd/system/lyraflock-workbench-" + code + ".service", digest, uid, uid)
            for code, uid in (("backend", 11001), ("gateway", 11002))),
    )
    users = {uid: SimpleNamespace(pw_name="native_app" if uid == 11001 else "native_tls", pw_uid=uid,
                                 pw_gid=uid) for uid in (11001, 11002)}
    monkeypatch.setattr(pwd, "getpwuid", users.__getitem__)
    by_name = {user.pw_name: user for user in users.values()}
    monkeypatch.setattr(pwd, "getpwnam", lambda name: (
        SimpleNamespace(pw_uid=11001, pw_gid=11003) if fault == "account_group" and name == "native_app"
        else by_name[name]))
    monkeypatch.setattr(os, "getgrouplist", lambda _name, gid: [gid])
    monkeypatch.setattr(observation, "read_trusted_root_regular_v1", lambda *_a, **_k: native.canonical_bytes())
    monkeypatch.setattr(observation, "digest_trusted_root_executable_v1", lambda path, **_k: (
        "sha256:" + "c" * 64 if fault == "helper_digest" and Path(path).name == "read-preview" else digest))
    monkeypatch.setattr(observation, "_loaded_python_dependencies", lambda _paths: {})
    monkeypatch.setattr(observation, "_sudo_plugin_identity", lambda: {})
    kb = knowledge_operator_sudo_commands_v1(InternalDueTaskSetV1.QDRANT_CONTROL.arguments,
                                            instance_resources=isolated_paths.instance_resources)
    def query(
        argv: tuple[str, ...], *, accepted_codes: frozenset[int], observed_accounts: tuple[str, ...],
        deployment_paths: DeploymentPathsV1,
    ) -> subprocess.CompletedProcess[bytes]:
        """按登记账号返回受控 sudo 查询结果，保留实际查询接口的参数类型。"""
        name = argv[3]
        assert name in observed_accounts
        if name != "native_app":
            denied = f"User {name} is not allowed to run sudo on test-host.\n".encode()
            return subprocess.CompletedProcess(argv, 1, denied, b"")
        commands = kb + (WORKBENCH_SUDO_COMMANDS_V1 if fault == "old_authorization" else helpers)
        text = (f"Matching Defaults entries for {name} on test-host:\n    env_reset, secure_path="
                + HOST_CONTROL_SECURE_PATH_V1 + f"\n\nUser {name} may run the following commands on test-host:\n\n"
                + "Sudoers entry:\n    RunAsUsers: root\n    Options: !authenticate\n    Commands:\n"
                + "".join("\t" + item.render() + "\n" for item in commands))
        return subprocess.CompletedProcess(argv, 0, text.encode(), b"")
    monkeypatch.setattr(observation, "read_host_query_v1", query)
    if fault:
        with pytest.raises(ValueError, match=(
            "managed_role_helper_changed|managed_role_account_changed|managed_sudo_authorization_changed"
        )):
            observation.observe_managed_authorizations_v1(("native_app",), deployment_paths=isolated_paths)
    else:
        result = observation.observe_managed_authorizations_v1(("native_app",), deployment_paths=isolated_paths)
        assert "native_app" in result.protected_accounts and "native_tls" in result.protected_accounts


@pytest.mark.parametrize("version", ["1.9.9", "1.9.15p5"])
def test_managed_sudo_frontend_and_plugin_versions_must_agree(version: str) -> None:
    """保留实际插件身份绑定，拒绝错配和重复声明。"""
    lines = [name + " version " + version for name in (
        "Sudo", "Sudoers policy plugin", "Sudoers I/O plugin", "Sudoers audit plugin",
    )]
    observation._require_sudo_plugins_v1(lines)
    for invalid in [lines[:-1], lines + [lines[0]], [*lines[:-1], "Sudoers audit plugin version 1.9.0"]]:
        with pytest.raises(ValueError, match="sudo_policy_plugin_version_unknown"):
            observation._require_sudo_plugins_v1(invalid)
    assert observation._compiled_sudo_plugin_directory_v1(
        ["Configure options: --prefix=/usr --with-passprompt=prompt MVPROG=/bin/mv"]
    ) == "/usr/libexec/sudo/"
