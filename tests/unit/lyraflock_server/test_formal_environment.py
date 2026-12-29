"""受管 EnvironmentFile 只能包含正式 Settings 可解释的当前输入。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from uuid import uuid4

import pytest

from agent_contracts.foundation.strict_json import dumps_canonical_json
from app.settings.formal_environment import (
    parse_formal_environment_text,
    read_formal_environment_file,
    validate_formal_environment_access,
    validate_formal_secret_references,
)

_REFERENCES = {
    "LYRAFLOCK_AI_MODEL_GATEWAY_CREDENTIAL_FILE": "/etc/lyraflock/secrets/model",
}


def _text(values: dict[str, str]) -> str:
    return "\n".join(f"{name}={value}" for name, value in values.items()) + "\n"


def test_private_file_refs_are_accepted_without_secret_values() -> None:
    """部署文件显式指定凭据路径，由受管文件承担正文保管。"""
    assert parse_formal_environment_text(_text(_REFERENCES)) == _REFERENCES


@pytest.mark.requires_root
@pytest.mark.skipif(sys.platform != "linux" or os.geteuid() != 0, reason="核验真实 root 文件身份及安全父目录")
@pytest.mark.timeout(2)
def test_formal_environment_reader_bounds_content_and_rejects_path_replacement(monkeypatch: pytest.MonkeyPatch) -> None:
    """完整 64 KiB 输入可读，超限及预检后替换的普通文件或 FIFO 均拒绝。"""
    raw = _text(_REFERENCES).encode("ascii")
    with tempfile.TemporaryDirectory(prefix="lyraflock-formal-reader-", dir="/run") as directory:
        path = Path(directory) / "formal.env"
        at_limit = raw + b"#" + b"x" * (65_536 - len(raw) - 1)
        path.write_bytes(at_limit)
        path.chmod(0o600)
        assert read_formal_environment_file(path) == _REFERENCES
        path.write_bytes(at_limit + b"x")
        with pytest.raises(ValueError, match="所有权、权限或大小"):
            read_formal_environment_file(path)

        real_stat = Path.stat
        for kind in ("regular", "fifo"):
            path.write_bytes(raw)

            def replace_after_parent_check(
                parent: Path, *, follow_symlinks: bool = True, replacement: str = kind,
            ) -> os.stat_result:
                info = real_stat(parent, follow_symlinks=follow_symlinks)
                if parent == Path("/"):
                    path.unlink()
                    if replacement == "fifo":
                        os.mkfifo(path, 0o600)
                    else:
                        path.write_bytes(raw)
                        path.chmod(0o600)
                return info

            with monkeypatch.context() as patch:
                patch.setattr(Path, "stat", replace_after_parent_check)
                with pytest.raises(ValueError, match="读取期间发生变化"):
                    read_formal_environment_file(path)


def test_canonical_quoted_model_list_preserve_json_bytes() -> None:
    """工作台和部署可以读取同一组附加模型配置，保留 JSON 内部引号。"""
    targets = dumps_canonical_json([{"ref": "fixture", "origin": "https://models.example:18444"}])
    value = _text({**_REFERENCES, "LYRAFLOCK_AI_MODEL_GATEWAY_ADDITIONAL_MODELS": "'" + targets + "'"})
    assert parse_formal_environment_text(value)["LYRAFLOCK_AI_MODEL_GATEWAY_ADDITIONAL_MODELS"] == targets


@pytest.mark.parametrize("value", [
    "'{}'tail", "'{\"x\":1,\"x\":2}'", "'[1, 2]'", "'\"scalar\"'", "'[NaN]'",
    "'{\"x\":\"$HOME\"}'", "'{\"x\":\"a\\nb\"}'", "[{\"ref\":\"fixture\"}]",
])
def test_quoted_json_rejects_ambiguous_environment_syntax(value: str) -> None:
    """拒绝拼接、重复键、非规范数值与需要另一种环境语法解释的字节。"""
    with pytest.raises(ValueError):
        parse_formal_environment_text(_text({**_REFERENCES, "LYRAFLOCK_AI_MODEL_GATEWAY_ADDITIONAL_MODELS": value}))


@pytest.mark.skipif(sys.platform != "linux" or not Path("/run/systemd/system").is_dir(),
                    reason="需要实际 Linux systemd EnvironmentFile 消费者")
@pytest.mark.requires_root
@pytest.mark.release
def test_systemd_reads_the_same_canonical_json_environment() -> None:
    """由真实临时单元读取文件，证明宿主预检与 systemd 传给 Python 的字节相同。"""
    if os.geteuid() != 0:
        pytest.skip("临时 systemd 单元要求 root 测试宿主")
    targets = dumps_canonical_json([{"ref": "fixture", "origin": "https://models.example:18444"}])
    from app.settings.formal_environment import render_formal_environment

    source = render_formal_environment(
        {**_REFERENCES, "LYRAFLOCK_AI_MODEL_GATEWAY_ADDITIONAL_MODELS": targets}
    ).decode()
    expected = parse_formal_environment_text(source)
    with tempfile.TemporaryDirectory(prefix="lyraflock-formal-env-") as directory:
        path = Path(directory) / "formal.env"
        path.write_text(source, encoding="ascii")
        output = path.with_name("consumer.json")
        consumer = path.with_name("consumer.py")
        consumer.write_text("import json, os, pathlib, sys\n"
            "pathlib.Path(sys.argv[1]).write_text(json.dumps({k: v for k, v in os.environ.items() "
            "if k.startswith('LYRAFLOCK_AI_')}))\n", encoding="ascii")
        unit = Path("/run/systemd/system") / ("lyraflock-formal-env-test-" + uuid4().hex + ".service")
        command = " ".join(json.dumps(str(p).replace("%", "%%").replace("$", "$$"))
                           for p in (sys.executable, "-IB", consumer, output))
        with unit.open("x", encoding="utf-8") as stream:
            stream.write(f"[Service]\nType=oneshot\nTimeoutStartSec=10\nEnvironmentFile={path}\nExecStart={command}\n")
        try:
            subprocess.run(["systemctl", "start", unit.name], check=True, capture_output=True, timeout=15)
            assert json.loads(output.read_text(encoding="ascii")) == expected
        finally:
            subprocess.run(["systemctl", "stop", unit.name], check=False, capture_output=True, timeout=15)
            unit.unlink()


@pytest.mark.parametrize("change", [
    {"LYRAFLOCK_AI_MODEL_GATEWAY_CREDENTIAL": "direct-secret"},
    {"LYRAFLOCK_AI_UNREGISTERED_SETTING": "x"},
    {"LYRAFLOCK_AI_MODEL_GATEWAY_CREDENTIAL_FILE": "relative/model"},
    {"LYRAFLOCK_AI_MODEL_GATEWAY_CREDENTIAL_FILE": "$(cat/private)"},
])
def test_untrusted_or_ambiguous_environment_input_is_rejected(change: dict[str, str]) -> None:
    """拒绝直写密钥、未知字段、相对文件和展开语法。"""
    with pytest.raises(ValueError):
        parse_formal_environment_text(_text({**_REFERENCES, **change}))


def test_model_reference_is_optional_but_duplicates_are_rejected() -> None:
    """无模型也可启动账号管理，重复定义凭据路径会使部署含义不明确。"""
    assert parse_formal_environment_text("") == {}
    with pytest.raises(ValueError):
        parse_formal_environment_text(_text(_REFERENCES) + _text(_REFERENCES))


@pytest.mark.skipif(sys.platform != "linux", reason="核验实际 POSIX 凭据身份与安全父目录")
@pytest.mark.parametrize("case", ("unconfigured", "empty", "token", "missing", "wrong-mode", "oversized"))
def test_provider_credential_reference_is_checked_independently_of_knowledge(case: str) -> None:
    """用当前用户私有目录核验凭据；允许空文件，拒绝缺件、错误权限与超限文件。"""
    from agent_contracts.deployment.configuration import deployment_secret_bindings_by_field

    with tempfile.TemporaryDirectory(prefix="lyraflock-native-provider-", dir=Path.home()) as directory:
        root = Path(directory)
        environment = {}
        binding = deployment_secret_bindings_by_field()["model_gateway_credential_file"]
        path = root / "daily-provider"
        environment[binding.runtime_environment_name] = "" if case == "unconfigured" else str(path)
        if case not in {"unconfigured", "missing"}:
            value = b"x" * 8193 if case == "oversized" else b"synthetic-provider-private" if case == "token" else b""
            path.write_bytes(value)
            path.chmod(0o644 if case == "wrong-mode" else 0o400)
        if case in {"missing", "wrong-mode", "oversized"}:
            with pytest.raises(ValueError, match="正式运行凭据文件"):
                validate_formal_secret_references(environment, service_uid=os.geteuid(), service_gid=os.getegid())
        else:
            validate_formal_secret_references(environment, service_uid=os.geteuid(), service_gid=os.getegid())


@pytest.mark.skipif(sys.platform != "linux", reason="目录的真实 POSIX 遍历权限只在 Linux 核对")
def test_formal_environment_parent_must_be_traversable_by_service() -> None:
    """预检在停服前发现 root 私有目录下的 formal.env 无法由服务身份重新读取。"""
    with tempfile.TemporaryDirectory(prefix="lyraflock-formal-access-", dir="/tmp") as directory:
        root = Path(directory)
        root.chmod(0o755)
        formal = root / "private" / "formal.env"
        formal.parent.mkdir(mode=0o700)
        formal.touch(mode=0o600)
        different_uid = os.geteuid() + 20000
        different_gid = os.getegid() + 20000
        with pytest.raises(ValueError, match="workbench_formal_environment_parent_not_accessible"):
            validate_formal_environment_access(formal, service_uid=different_uid, service_gid=different_gid)
        formal.parent.chmod(0o755)
        validate_formal_environment_access(formal, service_uid=different_uid, service_gid=different_gid)


@pytest.mark.skipif(sys.platform != "linux", reason="systemd EnvironmentFile 使用 Linux 绝对路径")
def test_systemd_environment_file_path_is_unquoted_and_rejects_escaping() -> None:
    """EnvironmentFile 的路径不同于 ExecStart：不得把双引号写成文件名的一部分。"""
    from deploy.workbench_host.install_linux import _systemd_environment_file_path

    assert (
        _systemd_environment_file_path(Path("/etc/lyraflock-workbench/formal.env"))
        == "/etc/lyraflock-workbench/formal.env"
    )
    for value in ("/etc/lyraflock-workbench/formal env", "/etc/lyraflock-workbench/formal%env",
                  "/etc/lyraflock-workbench/../formal.env", "formal.env"):
        with pytest.raises(ValueError, match="workbench_formal_environment_path_invalid"):
            _systemd_environment_file_path(Path(value))
