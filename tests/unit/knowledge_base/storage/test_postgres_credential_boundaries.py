"""验证 PostgreSQL 凭据文件的稳定读取、严格 JSON、Unicode 和非秘密诊断边界。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from knowledge_base.adapters.execution.deployment_paths import DeploymentPathsV1
from knowledge_base.adapters.postgres import credentials as postgres
from knowledge_base.adapters.postgres.contract import PostgresCredentialError, PostgresCredentialProfileV1

_DEFAULT_TEST_PASSWORD = "fixture-nonsecret-" * 3
_POSIX_ONLY = pytest.mark.skipif(os.name != "posix", reason="固定凭据文件安全读取需要 POSIX")


@_POSIX_ONLY
def test_secret_reader_rejects_real_fifo_without_waiting_for_writer(tmp_path: Path) -> None:
    """凭据文件入口必须立即拒绝真实 FIFO；子进程超时限制阻塞用例的执行时间。"""

    path = tmp_path / "writer-credential"
    os.mkfifo(path, mode=0o400)
    completed = subprocess.run(
        [
            sys.executable,
            "-S",
            "-c",
            "import sys\n"
            "assert sys.flags.no_site\n"
            "from pathlib import Path\n"
            "from knowledge_base.adapters.postgres import credentials as client\n"
            "try:\n"
            "    client._read_stable_secret(Path(sys.argv[1]))\n"
            "except client.PostgresCredentialError:\n"
            "    sys.exit(0)\n"
            "sys.exit(1)\n",
            str(path),
        ],
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr


@_POSIX_ONLY
def test_stable_regular_secret_uses_nonblocking_open_and_preserves_decoded_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """正常文件仍按同一描述符完整读取，打开时防阻塞且返回前关闭所有自有句柄。"""

    path = tmp_path / "writer-credential"
    payload = b"test-nonsecret-" * 400
    path.write_bytes(payload)
    path.chmod(0o400)
    native_open = os.open
    opened: list[tuple[int, int]] = []

    def observe_open(target: Path, flags: int) -> int:
        """记录生产入口的真实内核打开动作，不替代 fstat 或文件内容。"""

        descriptor = native_open(target, flags)
        opened.append((descriptor, flags))
        return descriptor

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", observe_open)
        assert postgres._read_stable_secret(path) == payload.decode("utf-8")
    assert len(opened) == 1
    descriptor, flags = opened[0]
    assert flags & os.O_NONBLOCK
    assert flags & os.O_NOFOLLOW
    assert flags & os.O_CLOEXEC
    with pytest.raises(OSError):
        os.fstat(descriptor)


@_POSIX_ONLY
@pytest.mark.parametrize("kind", ("symlink", "hardlink", "directory", "empty", "oversized", "writable"))
def test_secret_reader_keeps_existing_filesystem_rejections(tmp_path: Path, kind: str) -> None:
    """非阻塞打开不得放宽链接、类型、容量或权限约束。"""

    source = tmp_path / "source"
    source.write_bytes(b"test-nonsecret")
    source.chmod(0o400)
    path = tmp_path / "writer-credential"
    if kind == "symlink":
        path.symlink_to(source)
    elif kind == "hardlink":
        os.link(source, path)
    elif kind == "directory":
        path.mkdir(mode=0o400)
    else:
        payload = b"" if kind == "empty" else b"x" * (postgres._MAX_SECRET_BYTES + 1)
        if kind == "writable":
            payload = b"test-nonsecret"
        path.write_bytes(payload)
        path.chmod(0o600 if kind == "writable" else 0o400)
    with pytest.raises(PostgresCredentialError):
        postgres._read_stable_secret(path)


@_POSIX_ONLY
@pytest.mark.parametrize("mutation", ("permissions", "hardlink", "growth", "mtime"))
def test_secret_reader_rejects_final_name_metadata_drift(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mutation: str,
) -> None:
    """最终名字检查取得真实变更后的元数据时，不得仅因 inode 相同就返回旧凭据。"""

    path = tmp_path / "writer-credential"
    payload = b"test-nonsecret"
    path.write_bytes(payload)
    path.chmod(0o400)
    name_checks = 0
    opened: list[int] = []
    closed: list[int] = []

    def read_named_snapshot(target: Path, *, follow_symlinks: bool) -> os.stat_result:
        """在最后一次名字观察前实施真实文件变更，其他系统操作保持原样。"""

        nonlocal name_checks
        assert target == path and follow_symlinks is False
        name_checks += 1
        if name_checks == 2:
            if mutation == "permissions":
                path.chmod(0o600)
            elif mutation == "hardlink":
                os.link(path, tmp_path / "second-name")
            elif mutation == "growth":
                path.chmod(0o600)
                path.write_bytes(payload + b"-changed")
                path.chmod(0o400)
            else:
                snapshot = path.stat()
                os.utime(path, ns=(snapshot.st_atime_ns, snapshot.st_mtime_ns + 1_000_000))
        return os.stat(target, follow_symlinks=follow_symlinks)

    def open_file(target: Path, flags: int) -> int:
        """记录唯一真实打开的句柄，用于核对失败路径的所有权回收。"""

        descriptor = os.open(target, flags)
        opened.append(descriptor)
        return descriptor

    def close_file(descriptor: int) -> None:
        """关闭真实句柄且只记录本模块取得的所有权。"""

        closed.append(descriptor)
        os.close(descriptor)

    boundary = SimpleNamespace(**{**vars(os), "stat": read_named_snapshot, "open": open_file, "close": close_file})
    monkeypatch.setattr(postgres, "os", boundary)
    try:
        with pytest.raises(PostgresCredentialError, match="读取期间变化|被替换"):
            postgres._read_stable_secret(path)
    finally:
        assert name_checks == 2
        assert len(opened) == 1 and closed == opened


def test_host_control_binding_converts_protocol_secret_path_before_host_projection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """宿主凭据读取在 DeploymentPaths 边界只提交 pathlib.Path，不把 PurePosixPath 泄露给文件适配器。"""

    paths = DeploymentPathsV1()
    observed: list[Path] = []

    def read(path: Path, **_options: object) -> bytes:
        assert isinstance(path, Path)
        observed.append(path)
        return json.dumps(_credential_document()).encode("utf-8")

    monkeypatch.setattr(
        postgres,
        "os",
        SimpleNamespace(name="posix", geteuid=lambda: 0),
    )
    monkeypatch.setattr(postgres, "read_trusted_root_regular_v1", read)
    binding = postgres.PostgresHostControlBindingV1(paths)
    identity, credentials, hostaddr = binding.connection_identity(
        PostgresCredentialProfileV1.CONTROL_SERVICE,
        paths.service_endpoints,
    )

    assert identity.path == Path("/etc/lyraflock-kb/secrets/postgres_control_service_credentials")
    assert observed == [identity.path]
    assert credentials.user == "kb_control_service"
    assert hostaddr == paths.service_endpoints.postgres_hostaddr


def _credential_document(*, password: str = _DEFAULT_TEST_PASSWORD) -> dict[str, object]:
    """构造固定控制服务的七字段测试值，不生成或读取真实凭据。"""

    return {
        "connect_timeout": 5,
        "dbname": "knowledge_base",
        "host": "kb-postgres",
        "password": password,
        "port": 5432,
        "sslmode": "disable",
        "user": "kb_control_service",
    }


@pytest.mark.parametrize(
    "shape",
    (
        "integer_limit", "nesting_limit", "surrogate_high", "surrogate_low",
        "duplicate", "root_array", "missing_field", "extra_field", "boolean_port",
        "float_timeout", "nonfinite_port", "short_password", "long_password", "control_password", "bom",
    ),
)
def test_connection_document_rejects_invalid_input_with_credential_error(
    monkeypatch: pytest.MonkeyPatch,
    shape: str,
) -> None:
    """解释器限额和 Unicode 异常只返回凭据错误，同时保留既有字段与密码约束。"""

    document = _credential_document()
    if shape == "integer_limit":
        digits = max(640, sys.get_int_max_str_digits()) + 1
        payload = '{"port":' + "9" * digits + "}"
    elif shape == "nesting_limit":
        depth = postgres._MAX_SECRET_BYTES // 2 - 16
        payload = '{"port":' + "[" * depth + "0" + "]" * depth + "}"
    elif shape == "duplicate":
        payload = '{"port":5432,"port":5432}'
    elif shape == "root_array":
        payload = "[]"
    elif shape == "bom":
        payload = "\ufeff" + json.dumps(document)
    else:
        if shape in {"surrogate_high", "surrogate_low"}:
            document["password"] = "x" * 32 + ("\ud800" if shape == "surrogate_high" else "\udfff")
        elif shape == "missing_field":
            del document["port"]
        elif shape == "extra_field":
            document["extra"] = None
        elif shape == "boolean_port":
            document["port"] = True
        elif shape == "float_timeout":
            document["connect_timeout"] = 5.0
        elif shape == "nonfinite_port":
            document["port"] = float("nan")
        elif shape == "short_password":
            document["password"] = "x" * 31
        elif shape == "long_password":
            document["password"] = "x" * 1025
        elif shape == "control_password":
            document["password"] = "x" * 32 + "\x00"
        payload = json.dumps(document, ensure_ascii=True)
    monkeypatch.setattr(postgres, "_read_stable_secret", lambda _path: payload)

    with pytest.raises(PostgresCredentialError) as caught:
        postgres._load_connection_file(Path("/fixture/credential"), expected_user="kb_control_service")
    assert caught.value.__cause__ is None
    assert "fixture-nonsecret" not in str(caught.value)
    if shape == "duplicate":
        assert "重复字段" in str(caught.value)


@pytest.mark.parametrize("shape", ("ascii_minimum", "ascii_maximum", "unicode", "spaces"))
def test_valid_connection_document_preserves_text_and_hides_password_representation(
    monkeypatch: pytest.MonkeyPatch,
    shape: str,
) -> None:
    """合法密码按 UTF-8 字节预算接受并原样保存，但内部数据对象 repr 不包含密码。"""

    passwords = {
        "ascii_minimum": "x" * 32,
        "ascii_maximum": "x" * 1024,
        "unicode": "中文\U0001f680" * 8,
        "spaces": " fixture-nonsecret value with spaces ",
    }
    password = passwords[shape]
    payload = json.dumps(_credential_document(password=password), ensure_ascii=True, indent=2)
    monkeypatch.setattr(postgres, "_read_stable_secret", lambda _path: payload)

    credentials = postgres._load_connection_file(Path("/fixture/credential"), expected_user="kb_control_service")
    assert credentials.password == password
    assert credentials.user == "kb_control_service"
    assert credentials.host == "kb-postgres"
    assert credentials.connect_timeout == 5
    assert password not in repr(credentials)


def test_installer_credential_validation_uses_fixed_profile_without_returning_secret() -> None:
    """安装器仅获得验证成功，错误 profile、无效字节和角色不符均拒绝。"""
    payload = json.dumps(_credential_document()).encode()
    postgres.validate_postgres_credential_bytes_v1(
        payload,
        profile=PostgresCredentialProfileV1.CONTROL_SERVICE,
    )
    for invalid in (b"", b"\xff", b" " * (postgres._MAX_SECRET_BYTES + 1)):
        with pytest.raises(PostgresCredentialError):
            postgres.validate_postgres_credential_bytes_v1(
                invalid,
                profile=PostgresCredentialProfileV1.CONTROL_SERVICE,
            )
    with pytest.raises(PostgresCredentialError):
        postgres.validate_postgres_credential_bytes_v1(payload, profile=PostgresCredentialProfileV1.QUERY_READER)
    with pytest.raises(PostgresCredentialError):
        # 负向类型测试：字符串不能替代固定 profile 枚举，验证运行边界严格拒绝。
        postgres.validate_postgres_credential_bytes_v1(payload, profile="control_service")  # type: ignore[arg-type]
