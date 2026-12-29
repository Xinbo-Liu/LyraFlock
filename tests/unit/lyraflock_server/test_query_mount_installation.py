"""查询挂载只接受知识安装器列出的必需资源，并核对其真实路径。"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from contextlib import nullcontext
from hashlib import sha256
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

import pytest

from agent_contracts.deployment.runtime_layout import KNOWLEDGE_CONFIG_ROOT_PATH, KNOWLEDGE_QUERY_READER_MOUNTS_PATH
from tests.repository_test_support import REPOSITORY_ROOT
from tests.unit.lyraflock_server.installation_support import installation_for

if TYPE_CHECKING:
    import pwd

    from app.composition.workbench.installation import WorkbenchInstallation

pytestmark = pytest.mark.skipif(os.name != "posix", reason="查询挂载检查需要 POSIX 文件权限与描述符")
_ROOT_REQUIRED = pytest.mark.skipif(os.name != "posix" or os.geteuid() != 0,
                                  reason="需要 Linux root 的实际安装权限")


def _knowledge_host_path(installation: WorkbenchInstallation, logical: PurePosixPath) -> Path:
    """按安装声明区分版本制品和实例共享配置，测试不另行拼接布局。"""
    assert installation.knowledge_run_root is not None and installation.knowledge_resources is not None
    return Path(installation.knowledge_resources.isolated_host_path(logical, installation.knowledge_run_root))


def _publish_query_fixture(
    installation: WorkbenchInstallation, candidate: dict[str, object], *, probe_path: Path,
) -> None:
    """按知识安装器的当前输出形状生成完整的只读查询映射和部署身份。"""
    from agent_contracts.deployment.runtime_layout import (
        KNOWLEDGE_BINDING_RECORD_ROOT_PATH,
        KNOWLEDGE_CANONICAL_ROOT_PATH,
    )
    from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
    from knowledge_base.adapters.execution.deployment_paths import bind_isolated_deployment_paths_v1
    from knowledge_base.adapters.filesystem.query_verification import query_deployment_identity_bytes_v1

    assert installation.knowledge_root is not None and installation.knowledge_run_ref is not None
    fixed = candidate["fixed_policies"]
    assert isinstance(fixed, dict)
    timezone = fixed["import_package_processing"]["tzdb"]["runtime_wheel_path"]
    worker_mounts = fixed["deployment"]["services"]["kb-import-build-worker"]["mounts"]
    tokenizer = next(item for item in worker_mounts if item["mount_code"] == "embedding_tokenizer_model")
    targets = (
        Path(timezone), Path(KNOWLEDGE_BINDING_RECORD_ROOT_PATH),
        Path(KNOWLEDGE_CANONICAL_ROOT_PATH), probe_path,
    )
    with bind_isolated_deployment_paths_v1(
        approved_test_root=installation.knowledge_root, run_ref=installation.knowledge_run_ref,
        instance_resources=installation.knowledge_resources,
    ) as paths:
        mounts = {str(target): str(paths.host_path(target)) for target in targets}
        mounts[tokenizer["container_target"]] = str(paths.host_path(Path(tokenizer["host_source"])))
        directories = {Path(KNOWLEDGE_BINDING_RECORD_ROOT_PATH), Path(KNOWLEDGE_CANONICAL_ROOT_PATH)}
        for target in targets:
            source = paths.host_path(target)
            if target in directories:
                source.mkdir(parents=True)
                source.chmod(0o750)
                continue
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_bytes(b"query-fixture")
            source.chmod(0o750 if target == probe_path else 0o444)
        paths.host_path(Path(tokenizer["host_source"])).mkdir(parents=True)
        probe_digest = "sha256:" + sha256(paths.host_path(probe_path).read_bytes()).hexdigest()
        record = paths.host_path(Path(KNOWLEDGE_BINDING_RECORD_ROOT_PATH) / "query-deployment-identity.json")
        record.write_bytes(query_deployment_identity_bytes_v1(paths, provider_entrypoint_sha256=probe_digest))
        record.chmod(0o440)
        assert installation.knowledge_run_root is not None
        inventory = _knowledge_host_path(installation, KNOWLEDGE_QUERY_READER_MOUNTS_PATH)
        inventory.parent.mkdir(parents=True, exist_ok=True)
        inventory.write_bytes(canonical_json_bytes_v1(mounts))
        inventory.chmod(0o444)


@pytest.mark.requires_root
@_ROOT_REQUIRED
def test_query_mount_requires_existing_source() -> None:
    """缺失资源不能生成挂载；已发布资源使用同一路径声明。"""
    from deploy.workbench_host.install_linux import _query_mount

    with tempfile.TemporaryDirectory(prefix="lyraflock-query-mount-", dir="/run") as directory:
        source = Path(directory) / "model-manifest.json"
        target = str(Path(directory) / "mounted-model-manifest.json")
        with pytest.raises(ValueError, match="source_invalid"):
            _query_mount(target, str(source))
        source.write_bytes(b"model identity")
        source.chmod(0o440)
        assert _query_mount(target, str(source)) == f'"{source}":"{target}"'


@pytest.mark.parametrize("fault", [
    "redirect",
    pytest.param("writable-parent", marks=(pytest.mark.requires_root, _ROOT_REQUIRED)),
    pytest.param("foreign-owner", marks=(pytest.mark.requires_root, _ROOT_REQUIRED)),
    "fifo",
    "non-string",
])
def test_query_mount_rejects_untrusted_source(fault: str, tmp_path: Path) -> None:
    """链接、设备、可替换父目录和错误类型均不得进入必需资源声明。"""
    from deploy.workbench_host.install_linux import _query_mount

    with (
        tempfile.TemporaryDirectory(prefix="lyraflock-query-mount-", dir="/run")
        if fault in {"writable-parent", "foreign-owner"}
        else nullcontext(tmp_path)
    ) as directory:
        root = Path(directory)
        source = root / "model-manifest.json"
        source_path: object = str(source)
        if fault == "redirect":
            source.symlink_to(root / "missing")
        elif fault == "writable-parent":
            source.write_bytes(b"untrusted-parent")
            root.chmod(0o777)
        elif fault == "foreign-owner":
            source.write_bytes(b"untrusted")
            os.chown(source, 10042, 10042)
        elif fault == "fifo":
            os.mkfifo(source, 0o400)
        else:
            source_path = {"source": str(source)}
        with pytest.raises(ValueError, match="workbench_query_mount_"):
            _query_mount(str(root / "target"), source_path)


def _credential_fixture(
    root: Path, monkeypatch: pytest.MonkeyPatch, *, extra: bool = False,
) -> tuple[WorkbenchInstallation, pwd.struct_passwd, dict[str, bytes]]:
    """隔离 root 安装目录和已声明的合成凭据；不读取或修改机器上的工作台配置。"""
    import pwd

    root.chmod(0o755)
    installation = installation_for(
        root, public_origin="https://example.test:8443",
        organization_context_ref="test-org",
        knowledge_run_ref="01900000-0000-7000-8000-000000000001",
    )
    assert installation.knowledge_run_root is not None
    config = installation.knowledge_run_root / "config/lyraflock-kb"
    (config / "secrets").mkdir(parents=True)
    candidate = json.loads((REPOSITORY_ROOT / "docs/knowledge_base/contract/candidate-lock.json").read_bytes())
    fixed = candidate["fixed_policies"]
    entries = fixed["secret_files"]["entries"]
    backend = fixed["deployment"]["services"]["backend"]["file_secret_ids"]
    if extra:
        name = "additional_query_secret"
        backend.append(name)
        entries[name] = {**entries["qdrant_read_only_api_key"], "host_path": f"/etc/lyraflock-kb/secrets/{name}",
                         "container_path": f"/run/secrets/{name}"}
    raw: dict[str, bytes] = {}
    for name in ("postgres_control_service_credentials", *backend):
        specification = entries[name]
        if specification["format_code"] == "postgres_connection_file":
            raw[name] = json.dumps({"host": "kb-postgres", "port": 5432, "dbname": "knowledge_base",
                "user": specification["binding"]["role_id"], "password": "synthetic-private-value-" * 2,
                "sslmode": "disable", "connect_timeout": 5}).encode()
        else:
            raw[name] = b"synthetic-read-only-key"
        path = config / "secrets" / name
        path.write_bytes(raw[name])
        path.chmod(0o400)
    for name, value in (("candidate-lock.json", json.dumps(candidate).encode()),
                        ("SHA256SUMS.txt", b"fixture"), ("application-reader.json", b"{}"),
                        ("storage-capacity.json", b'{"storage_capacity_profile":"development_workbench"}')):
        path = _knowledge_host_path(installation, KNOWLEDGE_CONFIG_ROOT_PATH / name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(value)
        path.chmod(0o444)
    probe_path = installation.knowledge_run_root / "runtime/lyraflock-kb/kb-binding-probe"
    from knowledge_base.adapters.filesystem import query_installation
    monkeypatch.setattr(query_installation, "KNOWLEDGE_BINDING_PROBE_PATH", probe_path)
    _publish_query_fixture(installation, candidate, probe_path=probe_path)
    resources = installation.application_instance_resources
    account = pwd.struct_passwd((
        resources.service("backend")[1], "x", resources.backend_uid, resources.backend_gid, "", "/nonexistent", "",
    ))
    return installation, account, raw


@pytest.mark.parametrize("fault", ["missing-inventory", "changed-source", "changed-record", "missing-source"])
@pytest.mark.requires_root
@_ROOT_REQUIRED
def test_query_preflight_rejects_missing_or_mismatched_publication(
    monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    """查询映射、源文件与实例绑定必须同时成立，不能把一份任意 JSON 当成已安装。"""
    from agent_contracts.deployment.runtime_layout import (
        KNOWLEDGE_BINDING_RECORD_ROOT_PATH,
    )
    from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
    from deploy.workbench_host.install_linux import _query_reader_mounts
    from knowledge_base.adapters.execution.deployment_paths import bind_isolated_deployment_paths_v1

    with tempfile.TemporaryDirectory(prefix="lyraflock-query-preflight-", dir="/run") as directory:
        root = Path(directory)
        installation, _, _ = _credential_fixture(root, monkeypatch)
        assert installation.knowledge_run_root is not None
        inventory = _knowledge_host_path(installation, KNOWLEDGE_QUERY_READER_MOUNTS_PATH)
        assert len(_query_reader_mounts(installation)) == 5
        if fault == "missing-inventory":
            inventory.unlink()
            expected = "workbench_query_runtime_not_installed"
        elif fault == "changed-source":
            configured = json.loads(inventory.read_bytes())
            target = next(iter(configured))
            configured[target] = str(root / "other-model")
            inventory.write_bytes(canonical_json_bytes_v1(configured))
            expected = "workbench_query_runtime_binding_invalid"
        else:
            assert installation.knowledge_root is not None and installation.knowledge_run_ref is not None
            with bind_isolated_deployment_paths_v1(
                approved_test_root=installation.knowledge_root, run_ref=installation.knowledge_run_ref,
                instance_resources=installation.knowledge_resources,
            ) as paths:
                if fault == "changed-record":
                    record = paths.host_path(
                        Path(KNOWLEDGE_BINDING_RECORD_ROOT_PATH) / "query-deployment-identity.json",
                    )
                    record.write_bytes(b"stale-query-binding")
                else:
                    configured = json.loads(inventory.read_bytes())
                    source = next(Path(value) for value in configured.values() if Path(value).is_file())
                    source.unlink()
            expected = "workbench_query_runtime_binding_invalid"
        with pytest.raises(ValueError, match=expected):
            _query_reader_mounts(installation)


@pytest.mark.requires_root
@_ROOT_REQUIRED
def test_missing_query_publication_stops_install_before_any_write(monkeypatch: pytest.MonkeyPatch) -> None:
    """旧 KB run 缺查询发布时，安装器不得创建数据目录或写入受管配置。"""
    from deploy.workbench_host import install_linux

    with tempfile.TemporaryDirectory(prefix="lyraflock-query-preflight-", dir="/run") as directory:
        root = Path(directory)
        installation, _, _ = _credential_fixture(root, monkeypatch)
        assert installation.knowledge_run_root is not None
        _knowledge_host_path(installation, KNOWLEDGE_QUERY_READER_MOUNTS_PATH).unlink()
        assert not installation.data_root.exists()
        with pytest.raises(ValueError, match="workbench_query_runtime_not_installed"):
            install_linux.install(installation)
        assert not installation.data_root.exists()
        assert not (root / "workbench").exists()


@pytest.mark.parametrize("extra", [False, True])
@pytest.mark.requires_root
@_ROOT_REQUIRED
def test_installed_backend_secrets_are_complete_and_owned_by_actual_reader(
    monkeypatch: pytest.MonkeyPatch, extra: bool,
) -> None:
    """原安装入口消费完整声明及其新增成员；真实非 root 身份只能读复制品，重复安装不放宽权限。"""
    from deploy.workbench_host.install_linux import _knowledge_mounts, _quote

    with tempfile.TemporaryDirectory(prefix="lyraflock-query-secrets-", dir="/run") as directory:
        root = Path(directory)
        installation, account, raw = _credential_fixture(root, monkeypatch, extra=extra)
        first = _knowledge_mounts(installation, account)
        assert _knowledge_mounts(installation, account) == first
        assert not (root / "workbench/knowledge-hosts").exists()
        assert all("/etc/hosts" not in mount for mount in first)
        secret_root = installation.installation_path.parent / "knowledge-secrets"
        assert {
            f'{_quote(secret_root / name)}:{_quote("/run/secrets/" + name)}'
            for name in raw
        }.issubset(first)
        for name, original in raw.items():
            target = installation.installation_path.parent / "knowledge-secrets" / name
            info = target.stat()
            assert (info.st_uid, info.st_gid, info.st_mode & 0o777) == (account.pw_uid, account.pw_gid, 0o400)
            assert target.read_bytes() == original
        target = installation.installation_path.parent / "knowledge-secrets/qdrant_read_only_api_key"
        assert installation.knowledge_run_root is not None
        source = installation.knowledge_run_root / "config/lyraflock-kb/secrets/qdrant_read_only_api_key"
        code = (
            "import os,sys\n"
            "with os.fdopen(os.open(sys.argv[1],os.O_RDONLY,dir_fd=int(sys.argv[2])), 'rb') as stream:\n"
            " assert stream.read()==b'synthetic-read-only-key'\n"
            "try: os.open(sys.argv[3],os.O_RDONLY,dir_fd=int(sys.argv[4]))\n"
            "except PermissionError: pass\n"
            "else: raise AssertionError('source secret readable')\n"
        )
        # 宿主候选临时根本身为 0700；目录 FD 模拟容器 bind 后的访问根，仍由内核检查真实目录和文件权限。
        target_fd = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
        source_fd = os.open(source.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            subprocess.run([
                "/usr/bin/python3", "-I", "-c", code,
                target.name, str(target_fd), source.name, str(source_fd),
            ], cwd="/", user=account.pw_uid, group=account.pw_gid, extra_groups=(),
                check=True, capture_output=True, pass_fds=(target_fd, source_fd))
        finally:
            os.close(target_fd)
            os.close(source_fd)



@pytest.mark.requires_root
@_ROOT_REQUIRED
def test_reinstall_preserves_unchanged_secret_inode_and_replaces_changed_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """重复安装保留运行中挂载的 inode；真实凭据变化只替换对应文件。"""
    from deploy.workbench_host.install_linux import _knowledge_credential_mounts

    with tempfile.TemporaryDirectory(prefix="lyraflock-query-secrets-", dir="/run") as directory:
        root = Path(directory)
        installation, account, raw = _credential_fixture(root, monkeypatch)
        assert installation.knowledge_run_root is not None
        source_root = installation.knowledge_run_root / "config/lyraflock-kb"
        secret_root = installation.installation_path.parent / "knowledge-secrets"
        first = _knowledge_credential_mounts(
            source_root, account, installation=installation, candidate_path=installation.knowledge_candidate_path,
        )
        identities = {name: (secret_root / name).stat().st_ino for name in raw}
        selected = "qdrant_read_only_api_key"
        target = secret_root / selected
        descriptor = os.open(target, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            assert _knowledge_credential_mounts(
                source_root, account, installation=installation, candidate_path=installation.knowledge_candidate_path,
            ) == first
            assert {name: (secret_root / name).stat().st_ino for name in raw} == identities
            assert os.fstat(descriptor).st_nlink == 1

            updated = b"synthetic-rotated-read-only-key"
            (source_root / "secrets" / selected).write_bytes(updated)
            assert _knowledge_credential_mounts(
                source_root, account, installation=installation, candidate_path=installation.knowledge_candidate_path,
            ) == first
            assert target.stat().st_ino != identities[selected]
            assert target.read_bytes() == updated
            assert os.fstat(descriptor).st_nlink == 0
            assert os.read(descriptor, len(raw[selected])) == raw[selected]
            for name in raw.keys() - {selected}:
                assert (secret_root / name).stat().st_ino == identities[name]
        finally:
            os.close(descriptor)


@pytest.mark.parametrize("fault", ["group", "mode"])
@pytest.mark.requires_root
@_ROOT_REQUIRED
def test_reinstall_replaces_secret_with_incorrect_metadata(
    monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    """同字节文件若组或权限已变，仍需原子恢复规定身份。"""
    from deploy.workbench_host.install_linux import _knowledge_credential_mounts

    with tempfile.TemporaryDirectory(prefix="lyraflock-query-secrets-", dir="/run") as directory:
        root = Path(directory)
        installation, account, _ = _credential_fixture(root, monkeypatch)
        assert installation.knowledge_run_root is not None
        source_root = installation.knowledge_run_root / "config/lyraflock-kb"
        target = installation.installation_path.parent / "knowledge-secrets/qdrant_read_only_api_key"
        _knowledge_credential_mounts(
            source_root, account, installation=installation, candidate_path=installation.knowledge_candidate_path,
        )
        original = target.stat().st_ino
        if fault == "group":
            assert account.pw_gid != 0
            os.chown(target, account.pw_uid, 0)
        else:
            target.chmod(0o600)
        _knowledge_credential_mounts(
            source_root, account, installation=installation, candidate_path=installation.knowledge_candidate_path,
        )
        restored = target.stat()
        assert restored.st_ino != original
        assert (restored.st_uid, restored.st_gid, restored.st_mode & 0o777) == (
            account.pw_uid, account.pw_gid, 0o400,
        )


@pytest.mark.parametrize("fault", ["missing", "empty", "symlink", "foreign-owner", "wrong-role"])
@pytest.mark.requires_root
@_ROOT_REQUIRED
def test_backend_secret_installation_rejects_incomplete_or_untrusted_inputs(
    monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    """声明中的查询凭据不可缺省，原文件边界和数据库角色校验同样适用于原生安装。"""
    from deploy.workbench_host.install_linux import _knowledge_mounts
    from knowledge_base.adapters.postgres.contract import PostgresCredentialError

    with tempfile.TemporaryDirectory(prefix="lyraflock-query-secrets-", dir="/run") as directory:
        root = Path(directory)
        installation, account, _ = _credential_fixture(root, monkeypatch)
        assert installation.knowledge_run_root is not None
        secrets = installation.knowledge_run_root / "config/lyraflock-kb/secrets"
        target = secrets / "qdrant_read_only_api_key"
        if fault == "missing":
            target.unlink()
        elif fault == "empty":
            target.write_bytes(b"")
        elif fault == "symlink":
            target.unlink()
            target.symlink_to(secrets / "postgres_query_reader_credentials")
        elif fault == "foreign-owner":
            os.chown(target, account.pw_uid, account.pw_gid)
        else:
            target = secrets / "postgres_query_reader_credentials"
            value = json.loads(target.read_bytes())
            value["user"] = "kb_migrator"
            target.write_text(json.dumps(value))
        with pytest.raises((ValueError, OSError, PostgresCredentialError)):
            _knowledge_mounts(installation, account)
