"""单机容器安装方与工作台共同核验的安装回执和 HTTPS 站点身份。"""

from datetime import UTC, datetime
from ipaddress import IPv4Address

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from pydantic import ConfigDict, Field

from agent_contracts.foundation.strict_json import loads_strict_json
from app.composition.workbench.oci_configuration import OciWorkbenchConfiguration
from app.schemas.common import StrictSchema


class InstallationReceipt(StrictSchema):
    """安装完成后公开给工作台的最小投影。物理集群身份由安装方与数据库核对。"""

    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")
    instance_id: str = Field(pattern=r"^[a-z][a-z0-9-]{0,62}$")
    database_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
    storage_generation: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
    commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    system_identifier: str = Field(pattern=r"^[1-9][0-9]{0,19}$")
    certificate_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    port: int = Field(ge=1024, le=65535)


def inspect_installation(
    config: OciWorkbenchConfiguration, *, receipt: bytes, certificate: bytes, commit: str, port: int,
) -> InstallationReceipt:
    """检查安装身份和证书绑定，允许离线诊断与续签读取已经过期的证书。"""
    installed = InstallationReceipt.model_validate(loads_strict_json(receipt.decode("utf-8")))
    if (installed.instance_id != config.storage_instance_id or installed.database_id != config.database_id
            or installed.storage_generation != config.storage_generation or installed.commit != commit
            or int(installed.system_identifier) >= 2**64 or installed.port != port
            or config.public_origin != f"https://127.0.0.1:{port}" or config.knowledge_network is not None):
        raise ValueError("standalone_installation_binding_invalid")
    leaf, = x509.load_pem_x509_certificates(certificate)
    addresses = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    if (leaf.fingerprint(hashes.SHA256()).hex() != installed.certificate_sha256
            or x509.IPAddress(IPv4Address("127.0.0.1")) not in addresses):
        raise ValueError("standalone_installation_certificate_invalid")
    return installed


def validate_installation(
    config: OciWorkbenchConfiguration, *, receipt: bytes, certificate: bytes, commit: str, port: int,
) -> InstallationReceipt:
    """所有联机入口还必须确认站点证书当前有效。"""
    installed = inspect_installation(config, receipt=receipt, certificate=certificate, commit=commit, port=port)
    leaf = x509.load_pem_x509_certificate(certificate)
    if not leaf.not_valid_before_utc <= datetime.now(UTC) < leaf.not_valid_after_utc:
        raise ValueError("standalone_installation_certificate_invalid")
    return installed
