"""从已核离线 tzdata wheel 读取固定 TZif；公开业务日期不查询宿主时区数据库。"""

import hashlib
import io
import zipfile
from types import MappingProxyType
from zoneinfo import ZoneInfo

from agent_contracts.knowledge.primitives import KnowledgeContractError
from agent_contracts.knowledge.reauthorization import KnowledgeMaterialAuthorizationV1


class LockedKnowledgeDatesV1:
    """缓存已验证制品中的时区对象，不缓存授权、当前访问状态或阶段通过结论。"""

    def __init__(self, wheel: bytes, *, expected_sha256: str, expected_size: int,
                 zoneinfo_root: str, expected_count: int) -> None:
        """核完整 wheel 后一次读取 TZif 清单；参数只由组合根从当前合同投影。

        参数:
            wheel（bytes）表示固定 root 只读挂载中实际取得的离线制品。
            expected_sha256（str）表示候选登记的完整 wheel 摘要。
            expected_size（int）表示同一 wheel 字节数。
            zoneinfo_root（str）表示 wheel 内冻结的 TZif 根，不是宿主目录。
            expected_count（int）表示固定版本的完整时区对象数。
        """
        if (type(wheel) is not bytes or type(expected_size) is not int or len(wheel) != expected_size
                or hashlib.sha256(wheel).hexdigest() != expected_sha256
                or zoneinfo_root != "tzdata/zoneinfo" or type(expected_count) is not int or expected_count <= 0):
            raise KnowledgeContractError("knowledge_timezone_asset_identity_invalid")
        zones: dict[str, ZoneInfo] = {}
        try:
            with zipfile.ZipFile(io.BytesIO(wheel)) as archive:
                if len(archive.namelist()) != len(set(archive.namelist())):
                    raise ValueError("duplicate timezone archive entry")
                for entry in archive.infolist():
                    if entry.is_dir() or not entry.filename.startswith(zoneinfo_root + "/"):
                        continue
                    key = entry.filename[len(zoneinfo_root) + 1:]
                    if any(part in {"", ".", ".."} for part in key.split("/")) or "\\" in key:
                        raise ValueError("invalid timezone key")
                    # wheel 的完整摘要已核；非 TZif 的 Python/说明文件不作为时区搜索来源。
                    value = archive.read(entry)
                    if value.startswith(b"TZif"):
                        zones[key] = ZoneInfo.from_file(io.BytesIO(value), key=key)
        except (OSError, ValueError, KeyError, zipfile.BadZipFile) as error:
            raise KnowledgeContractError("knowledge_timezone_asset_invalid") from error
        if len(zones) != expected_count:
            raise KnowledgeContractError("knowledge_timezone_inventory_mismatch")
        self._zones = MappingProxyType(zones)

    def __call__(self, material: KnowledgeMaterialAuthorizationV1) -> str | None:
        """只按本次重新授权所得可见性、生效时间和固定时区呈现公历日期。

        参数:
            material（KnowledgeMaterialAuthorizationV1）表示本次真实授权后返回的材料元数据。

        返回:
            str | None: 精确“截至 YYYY-MM-DD”；策略隐藏或无业务生效时间时为 null。
        """
        if material.citation_as_of_visibility == "hidden" or material.business_effective_at is None:
            return None
        zone = self._zones.get(material.business_timezone)
        if zone is None:
            raise KnowledgeContractError("knowledge_timezone_name_unavailable")
        try:
            return "截至 " + material.business_effective_at.astimezone(zone).date().isoformat()
        except (ValueError, OverflowError) as error:
            raise KnowledgeContractError("knowledge_timezone_conversion_invalid") from error
