"""单机标准包的实例身份。所有内部路径和职责由一个受管目录派生。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from agent_contracts.deployment.application_data import ApplicationDataLayout
from agent_contracts.release_identity import APPLICATION_VERSION
from app.composition.workbench.runtime_binding import RuntimePostgresSecrets
from app.schemas.workbench import OcrLimits
from knowledge_base.domain.execution.service_endpoints import KnowledgeServiceEndpointsV1
from scripts.operations.edge_security.local_bind import loopback_port

PACKAGE = Path(__file__).resolve().parents[3]  # 安装包将操作模块放在包根 scripts/ 下
DEFAULT_DATA = Path("/var/lib/lyraflock")
WEB_ROLES = ("app_core", "wb_identity", "wb_upload", "wb_ocr")


def absolute(path: Path) -> Path:
    """不解析别名。挂载和 systemd 属性仅使用规范的本机路径。"""
    if (not path.is_absolute() or path == Path("/") or not re.fullmatch(r"/[A-Za-z0-9_./-]+", str(path))
            or path.resolve() != path or path.anchor != "/"):
        raise ValueError("请使用无链接、无空格的绝对路径")
    return path


def private_file(path: Path, data: bytes, *, owner: int = 0, mode: int = 0o600) -> None:
    """单次创建，文件归属在交给服务前固定。"""
    with path.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fchmod(stream.fileno(), mode)
        os.fchown(stream.fileno(), owner, owner)
        os.fsync(stream.fileno())


def fresh_uid() -> int:
    """宿主只运行锁定的数字身份，用户名只在本单位挂载命名空间中可见。"""
    for _ in range(16):
        uid = 1_000_000_000 + secrets.randbelow(900_000_000)
        try:
            require_free_uid(uid)
        except ValueError:
            continue
        return uid
    raise ValueError("未找到隔离的服务身份")


def site_binding(root: Path) -> str:
    """同一备份可另址恢复。不同目录的控制命令不能接管原单元。"""
    return hashlib.sha256(os.fsencode(absolute(root))).hexdigest()[:24]


def require_free_uid(uid: int) -> None:
    """不允许恢复或重启的服务取得后来分配给系统用户或组的身份。"""
    import grp
    import pwd

    try:
        pwd.getpwuid(uid)
    except KeyError:
        try:
            grp.getgrgid(uid)
        except KeyError:
            return
    raise ValueError("服务身份与宿主用户或组冲突")


class Instance(BaseModel):
    """当前版本的新目录身份。数据库与 Web 分权，模型凭据从不进入登记文件。"""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    format: Literal["lyraflock-linux-workbench-v1"]
    version: str
    binding: str = Field(pattern=r"^[a-f0-9]{24}$")
    commit: str = Field(pattern=r"^[a-f0-9]{40}$")
    storage_instance_id: str = Field(pattern=r"^lyfk-[a-f0-9]{20}$")
    storage_generation: str = Field(pattern=r"^generation_[a-f0-9]{24}$")
    web_uid: int = Field(ge=1_000_000_000, lt=1_900_000_000)
    pg_uid: int = Field(ge=1_000_000_000, lt=1_900_000_000)
    port: int = Field(ge=1024, le=65535)
    db_port: int = Field(ge=1024, le=65535)

    @model_validator(mode="after")
    def verify(self) -> Instance:
        if self.version != APPLICATION_VERSION:
            raise ValueError("安装版本不匹配")
        if self.port == self.db_port or self.web_uid == self.pg_uid:
            raise ValueError("服务资源重叠")
        return self

    @classmethod
    def create(cls, port: int, commit: str, root: Path) -> Instance:
        return cls(
            format="lyraflock-linux-workbench-v1", version=APPLICATION_VERSION, commit=commit,
            binding=site_binding(root),
            storage_instance_id="lyfk-" + secrets.token_hex(10),
            storage_generation="generation_" + secrets.token_hex(12),
            web_uid=fresh_uid(), pg_uid=fresh_uid(), port=loopback_port(port), db_port=loopback_port(0),
        )

    @property
    def public_origin(self) -> str:
        return f"https://127.0.0.1:{self.port}"

    @property
    def database_id(self) -> str:
        return "db_" + self.storage_instance_id.removeprefix("lyfk-")

    def unit(self, role: str) -> str:
        return f"lyraflock-{self.storage_instance_id}-{role}"

    def runtime(self, role: str) -> Path:
        return Path("/run") / self.unit(role)

    @property
    def data_root(self) -> Path:
        return self.runtime("web") / "store"

    @property
    def backup_key_file(self) -> Path:
        return ApplicationDataLayout.from_root(self.data_root).backup_key_file

    @property
    def static_root(self) -> Path:
        return self.runtime("web") / "package" / "site"

    @property
    def application_postgres_secrets(self) -> RuntimePostgresSecrets:
        root = self.runtime("web") / "access"
        return RuntimePostgresSecrets.model_validate(
            {"database_id": self.database_id, **{key: root / (key + ".json") for key in WEB_ROLES}}
        )

    @property
    def knowledge_service_endpoints(self) -> KnowledgeServiceEndpointsV1 | None:
        return None

    @property
    def ocr_limits(self) -> OcrLimits:
        return OcrLimits()

    def record(self, root: Path) -> None:
        private_file(root / "instance.json", self.model_dump_json(indent=2).encode(), mode=0o644)


def load_instance(root: Path) -> Instance:
    """只从 root 私有目录读取固定文件，不从环境变量获取其他实例的数据。"""
    path = absolute(root / "instance.json")
    if root.stat().st_uid or root.stat().st_mode & 0o077 or path.stat().st_uid or not path.is_file():
        raise ValueError("实例目录或登记文件权限不安全")
    instance = Instance.model_validate(json.loads(path.read_bytes()))
    if instance.binding != site_binding(root):
        raise ValueError("此实例属于其他目录，如需另址恢复请使用 restore")
    return instance
