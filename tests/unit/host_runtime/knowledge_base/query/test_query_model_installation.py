"""Linux 模型投影以指定应用身份读取模型凭据，核验安装配置。"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from agent_contracts.deployment.runtime_layout import RUNTIME_GID, RUNTIME_UID

pytestmark = [
    pytest.mark.requires_root,
    pytest.mark.skipif(sys.platform != "linux" or os.geteuid() != 0, reason="需要 Linux root 的数值身份隔离"),
]


@pytest.fixture
def query_environment() -> Iterator[tuple[Path, dict[str, str], tuple[bytes, ...]]]:
    """生成仅属于应用 UID 的合成凭据；不创建系统用户，也不读取宿主正式秘密。"""
    with tempfile.TemporaryDirectory(prefix="lyraflock-query-model-", dir="/run") as directory:
        root = Path(directory)
        root.chmod(0o755)
        environment = {
            "LYRAFLOCK_AI_ENVIRONMENT": "development",
            "LYRAFLOCK_AI_MODEL_GATEWAY_PROVIDER_REF": "ollama_native_http_v2",
            "LYRAFLOCK_AI_MODEL_GATEWAY_PROVIDER_OPTIONS": (
                "endpoint_url=http://127.0.0.1:18001/api/chat;model_id=unit-model;"
                "allowed_hosts=127.0.0.1:18001;allowed_ip_cidrs=127.0.0.1/32;task_thinking=false"
            ),
        }
        raw = base64.urlsafe_b64encode(hashlib.sha256(os.urandom(32)).digest()).rstrip(b"=")
        path = root / "private-secret"
        path.write_bytes(raw)
        path.chmod(0o400)
        os.chown(path, RUNTIME_UID, RUNTIME_GID)
        environment["UNRELATED_SECRET_FILE"] = str(path)
        yield root, environment, (raw,)


@pytest.mark.parametrize("identity_kind", ("container", "native", "planned"))
def test_root_query_projection_excludes_unrelated_secrets(
    query_environment: tuple[Path, dict[str, str], tuple[bytes, ...]],
    identity_kind: str,
) -> None:
    """真实子进程仅交回模型配置，维持父进程身份并过滤无关环境。"""
    import grp
    import pwd

    from agent_contracts.runtime.timezone import PROJECT_DISPLAY_TIMEZONE
    from deploy.application_identity import ApplicationAccountPlan, application_identity
    from deploy.knowledge_base.install_query import _query_model_projection
    from runtime_control.identity import RuntimeAccountError

    root, environment, secrets = query_environment
    application_account = None
    account_plan = None
    gid = RUNTIME_GID
    if identity_kind == "native":
        for account in pwd.getpwall():
            try:
                uid, gid = application_identity(account.pw_name)
            except RuntimeAccountError:
                continue
            application_account = account.pw_name
            break
        else:
            pytest.fail("宿主没有符合应用身份合同的非 root 测试账户")
        for path in root.iterdir():
            os.chown(path, uid, gid)
    elif identity_kind == "planned":
        # 选择真实空闲数值身份；预检以该 UID 读取文件，但不创建任何宿主用户或组。
        occupied = {row.pw_uid for row in pwd.getpwall()} | {row.gr_gid for row in grp.getgrall()}
        uid = gid = next(value for value in range(51000, 52000) if value not in occupied)
        application_account = "lyraflock_preflight_" + str(uid)
        account_plan = ApplicationAccountPlan(application_account, uid, gid)
        account_plan.preflight()
        for path in root.iterdir():
            os.chown(path, uid, gid)
    # 与实际私密目录一致：只能由所属应用主组穿越，其他身份不能借 0755 通过。
    os.chown(root, 0, gid)
    root.chmod(0o710)
    configuration, credential = _query_model_projection(
        environment, application_root=root, application_account=application_account,
        application_account_plan=account_plan,
    )
    if identity_kind == "planned":
        assert application_account is not None
        with pytest.raises(KeyError):
            pwd.getpwnam(application_account)
        with pytest.raises(KeyError):
            grp.getgrgid(gid)
    assert os.geteuid() == 0
    assert credential == b""
    value = json.loads(configuration)
    (model,) = value["models"].values()
    assert model["provider_ref"] == "ollama_native_http_v2"
    assert model["provider_options"]["model_id"] == "unit-model"
    assert set(value) == {"models", "application"}
    assert value["application"] == {
        "display_timezone": PROJECT_DISPLAY_TIMEZONE,
        "agent_runtime": {
            "timeout_seconds": 3600,
            "limits": {
                "model_calls": 96,
                "tool_calls": 192,
                "delegations": 4,
                "delegation_depth": 2,
                "active_children": 2,
                "input_bytes": 262144,
            },
        },
        "model_resource_lock_directory": "",
        "model_gateway_max_concurrency": 1,
    }
    assert all(secret not in configuration for secret in secrets)
    assert "BUSINESS_TO_AI" not in configuration.decode()


@pytest.mark.parametrize("fault", ["root-owned-model-secret", "unknown-setting"])
def test_query_child_rejects_unreadable_model_secret_and_unknown_setting(
    query_environment: tuple[Path, dict[str, str], tuple[bytes, ...]],
    fault: str,
) -> None:
    """实际消费的模型凭据仍校验属主，未知项目键仍由统一配置加载器拒绝。"""
    from deploy.knowledge_base.install_query import _query_model_projection

    root, environment, secrets = query_environment
    name = "UNRELATED_SECRET_FILE"
    if fault == "root-owned-model-secret":
        os.chown(environment[name], 0, 0)
        environment["LYRAFLOCK_AI_MODEL_GATEWAY_CREDENTIAL_FILE"] = environment[name]
    else:
        environment["LYRAFLOCK_AI_UNKNOWN_INSTALLATION_SETTING"] = "must-not-be-filtered"
    with pytest.raises(ValueError, match="^query_task_model_child_failed$") as error:
        _query_model_projection(environment, application_root=root, application_account=None)
    assert error.value.__cause__ is None
    assert all(secret.decode() not in str(error.value) for secret in secrets)


def test_query_installation_accepts_a_workbench_without_formal_credentials(
    query_environment: tuple[Path, dict[str, str], tuple[bytes, ...]],
) -> None:
    """工作台单独启用，按同一个安装入口准备真实模型配置。"""
    from deploy.knowledge_base.install_query import _query_model_projection

    root, environment, _ = query_environment
    environment = {key: value for key, value in environment.items() if not key.endswith("_FILE")}
    configuration, credential = _query_model_projection(environment, application_root=root, application_account=None)
    assert json.loads(configuration)["models"] and credential == b""


@pytest.mark.parametrize("provider", ["ollama_native_http_v2", "vllm_chat_http_v1"])
def test_query_projection_loads_private_candidate_code_before_dropping_identity(
    query_environment: tuple[Path, dict[str, str], tuple[bytes, ...]],
    tmp_path: Path,
    provider: str,
) -> None:
    """真实降权后私有候选目录仍不可穿越，两种模型服务的投影均不依赖延迟导入。"""
    import app
    from deploy.model_projection import PROJECTION_INPUT

    root, environment, secrets = query_environment
    if provider == "vllm_chat_http_v1":
        environment["LYRAFLOCK_AI_MODEL_GATEWAY_PROVIDER_REF"] = provider
        environment["LYRAFLOCK_AI_MODEL_GATEWAY_PROVIDER_OPTIONS"] = (
            "endpoint_url=http://127.0.0.1:18001/v1/chat/completions;model_id=unit-model;"
            "allowed_hosts=127.0.0.1:18001;allowed_ip_cidrs=127.0.0.1/32;"
            "template_profile=standard;tools=true;structured_output=true;context_length=8192"
        )

    private_code = tmp_path / "private-candidate"
    private_code.mkdir(mode=0o700)
    assert app.__file__ is not None
    (private_code / "app").symlink_to(Path(app.__file__).parent, target_is_directory=True)
    cache = private_code / "cache"
    program = (
        "import json,sys;from pathlib import Path;"
        "sys.path[:0]=[sys.argv[1],*json.loads(sys.argv[2])];"
        "from deploy.model_projection import project_task_model;"
        "status=project_task_model();"
        "model=sys.modules['app.composition.model_configuration'];"
        "assert Path(model.__file__).is_relative_to(Path(sys.argv[1]));"
        "sys.exit(status)"
    )
    result = subprocess.run(
        [sys.executable, "-IB", "-X", f"pycache_prefix={cache}", "-c", program,
         str(private_code), json.dumps(sys.path)],
        env={PROJECTION_INPUT: json.dumps({"environment": environment,
                                          "application_root": str(root),
                                          "application_account": None, "application_account_plan": None})},
        capture_output=True, check=False, timeout=15,
    )
    assert result.returncode == 0 and result.stderr == b""
    assert private_code.stat().st_mode & 0o777 == 0o700
    assert not cache.exists()
    output = json.loads(result.stdout)
    assert base64.b64decode(output["credential"]) == b""
    configuration = base64.b64decode(output["configuration"])
    projected = json.loads(configuration)
    (model,) = projected["models"].values()
    assert model["provider_ref"] == provider
    assert model["provider_options"]["model_id"] == "unit-model"
    application = projected["application"]
    assert application["agent_runtime"]["limits"]["model_calls"] == 96
    assert "development_calendar" not in application
    assert "development_calendar_digest" not in application
    assert all(secret not in configuration for secret in secrets)
