"""单机容器的只读模型候选、脱敏回执与低权限首次登记。安装进程只调用本地编译。"""

from __future__ import annotations

import asyncio
import ipaddress
import os
import secrets
import sys
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, SecretStr

from agent_contracts.deployment.runtime_layout import RUNTIME_GID, RUNTIME_UID
from agent_contracts.foundation.strict_json import canonical_json_bytes, loads_strict_json
from agent_contracts.runtime.credentials import SensitiveCredential
from agent_contracts.runtime.model_configuration import TEXT_CHECK_MAX_SECONDS, TextCheckResult
from app.composition.workbench.oci_configuration import OciWorkbenchConfiguration
from app.infrastructure.model_configuration import read_active_model
from app.infrastructure.model_registration import profile_for_probe, registration_for_installation
from app.settings.deployment import config_environment_name
from host_filesystem.durability import fsync_directory
from host_filesystem.file_identity import read_exact_regular_file_v1
from lyraflock_server.runtime_settings import manage_bound_models
from lyraflock_server.runtime_storage import require_database_binding, runtime_database
from lyraflock_server.standalone_model import ChatService
from model_gateway.providers.text_check import check_text
from safe_upstream import SafeUpstreamJsonClient


class ModelCandidate(BaseModel):
    """单次授权绑定到实例和数据代次。每次显式重试生成新随机数，防止误用旧结果。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)
    instance_id: str
    database_id: str
    storage_generation: str
    nonce: str = Field(pattern=r"^[0-9a-f]{32}$")
    service: ChatService
    credential: SecretStr | None = Field(repr=False)

    def private_bytes(self) -> bytes:
        """仅用于落盘与计算修订，普通序列化不会包含凭据原文。"""
        raw = self.model_dump(exclude={"credential"})
        raw["credential"] = self.credential.get_secret_value() if self.credential is not None else None
        return canonical_json_bytes(raw)

    @property
    def revision(self) -> str:
        """绑定完整的私密配置，避免同名模型更换端点或凭据后沿用已验证状态。"""
        return sha256(self.private_bytes()).hexdigest()

    def compile(self, config: OciWorkbenchConfiguration) -> tuple[str, dict[str, str]]:
        """按同一单机策略校验授权并取得唯一登记引用。此处不解析主机或读取凭据文件。"""
        if (self.instance_id != config.storage_instance_id or self.database_id != config.database_id
                or self.storage_generation != config.storage_generation):
            raise ValueError("standalone_model_instance_mismatch")
        ip = ipaddress.ip_address(self.service.address)
        parts = urlsplit(self.service.endpoint)
        if (parts.scheme != "https" or parts.hostname in {"localhost", "db", "web"}
                or ip.is_loopback or ip.is_reserved or getattr(ip, "ipv4_mapped", None) is not None):
            raise ValueError("standalone_model_target_invalid")
        if self.service.credential != (self.credential is not None):
            raise ValueError("standalone_model_credential_mismatch")
        if self.credential is not None:
            if self.service.provider != "vllm":
                raise ValueError("standalone_model_credential_forbidden")
            SensitiveCredential(self.credential.get_secret_value())
        fields = self.service.settings(config.backup_key_file.with_name("model_credential"))
        env = {config_environment_name(name): value for name, value in fields.items()}
        registration, = registration_for_installation(env)
        return registration[0], env


class ModelReceipt(BaseModel):
    """Web 只在应用卷记录修订和公开结果码。已验证和库内已生效是两个提交点。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    probe: TextCheckResult | None
    active: bool

    @property
    def status(self) -> str:
        """缺少探测终态表示请求可能已发出，只有显式修正才允许再试。"""
        if self.probe is None:
            return "failed (interrupted)"
        if self.probe is not TextCheckResult.VERIFIED:
            return f"failed ({self.probe.value})"
        return "active" if self.active else "pending"


def _read(path: Path) -> bytes:
    """安装与运行身份都只接受工作台独有的普通文件。"""
    return read_exact_regular_file_v1(
        path, owner_uid=RUNTIME_UID, owner_gid=RUNTIME_GID, mode=0o600, maximum_bytes=65536,
    )


def _receipt_path(config: OciWorkbenchConfiguration) -> Path:
    """候选由安装作业持有，工作台只能更新独立应用卷中的回执。"""
    return config.data_root / ".lyfk-model-status.json"


def read_model(
    config: OciWorkbenchConfiguration, path: Path,
) -> tuple[ModelCandidate | None, ModelReceipt | None]:
    """待验证候选可以替换，已生效回执缺少匹配的候选时禁止重新绑定。"""
    candidate = None
    if path.exists() or path.is_symlink():
        candidate = ModelCandidate.model_validate(loads_strict_json(_read(path).decode()))
    marker = _receipt_path(config)
    if not marker.exists() and not marker.is_symlink():
        return candidate, None
    raw = _read(marker)
    loads_strict_json(raw.decode())
    receipt = ModelReceipt.model_validate_json(raw)
    if candidate is None or receipt.revision != candidate.revision:
        if receipt.active or candidate is None:
            raise ValueError("standalone_model_revision_mismatch")
        return candidate, None
    if receipt.active and receipt.probe is not TextCheckResult.VERIFIED:
        raise ValueError("standalone_model_receipt_invalid")
    return candidate, receipt


def _record(config: OciWorkbenchConfiguration, receipt: ModelReceipt) -> None:
    """先同步私有回执再原子替换，崩溃后可依据数据库选择恢复未确认的提交。"""
    path = _receipt_path(config)
    temporary = path.with_name(f".model.{secrets.token_hex(12)}.partial")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(receipt.model_dump_json().encode())
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        fsync_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


async def _active(config: OciWorkbenchConfiguration) -> str | None:
    """从已绑定的核心库读取生效依据，文件回执不能代替数据库选择。"""
    async with runtime_database(config, "app_core") as db:
        require_database_binding(db, config, "app_core", read_only=False)
        async with db.transaction(read_only=True) as tx:
            return await read_active_model(tx)


async def _activate(
    config: OciWorkbenchConfiguration, candidate: ModelCandidate, receipt: ModelReceipt | None,
) -> dict[str, str]:
    """仅新修订发送一次合成请求。登记响应丢失时重读库，已生效模型重启不请求外部服务。"""
    ref, env = candidate.compile(config)
    current = await _active(config)
    if current is not None:
        if current != ref or receipt is None or receipt.probe is not TextCheckResult.VERIFIED:
            raise ValueError("standalone_model_binding_mismatch")
    elif receipt is not None and receipt.active:
        raise ValueError("standalone_model_selection_missing")
    if receipt is None:
        profile = profile_for_probe(env, ref)
        async with SafeUpstreamJsonClient() as client:
            # 崩溃窗口内无法确定远端是否已接受请求，先持久化本次尝试再出站。
            _record(config, ModelReceipt(revision=candidate.revision, probe=None, active=False))
            checked = await check_text(profile, client, timeout=min(profile.timeout_seconds, TEXT_CHECK_MAX_SECONDS))
        receipt = ModelReceipt(revision=candidate.revision, probe=checked, active=False)
        _record(config, receipt)
    if receipt.probe is not TextCheckResult.VERIFIED:
        print(f"模型验证未完成（{receipt.status}）。仍可登录。请保持数据库运行，停止 Web 后执行 "
              "docker compose run --rm --no-deps setup model --replace-pending。", file=sys.stderr)
        return {}
    if current is None:
        os.environ.update(env)
        try:
            await manage_bound_models(config, "prepare")
        finally:
            for key in env:
                os.environ.pop(key, None)
        if await _active(config) != ref:
            raise ValueError("standalone_model_registration_failed")
    if not receipt.active:
        _record(config, receipt.model_copy(update={"active": True}))
    return env


@contextmanager
def project_model(config: OciWorkbenchConfiguration, path: Path) -> Iterator[None]:
    """运行身份只在私有内存盘投影已授权凭据。无配置时不探测网络，不允许环境另行指定服务。"""
    if any(name.startswith("LYRAFLOCK_AI_MODEL_GATEWAY_") for name in os.environ):
        raise ValueError("standalone_model_environment_forbidden")
    candidate, receipt = read_model(config, path)
    if candidate is None:
        yield
        return
    with ExitStack() as cleanup:
        if candidate.credential is not None and (receipt is None or receipt.probe is TextCheckResult.VERIFIED):
            target = config.backup_key_file.with_name("model_credential")
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            cleanup.callback(target.unlink, missing_ok=True)
            with os.fdopen(fd, "wb") as stream:
                stream.write(candidate.credential.get_secret_value().encode())
        env = asyncio.run(_activate(config, candidate, receipt))
        if not env:
            cleanup.close()
        for key, value in env.items():
            os.environ[key] = value
            cleanup.callback(os.environ.pop, key, None)
        yield
