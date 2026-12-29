"""工作台安装时共用的访问来源与图像资源限制。"""

from typing import Literal, Self

from pydantic import ConfigDict, Field, model_validator

from agent_contracts.foundation.image import IMAGE_MAX_PIXELS
from agent_contracts.plugins.models import PLUGIN_BINARY_INPUT_MAX_BYTES, PLUGIN_RESULT_MAX_BYTES
from app.schemas.common import StrictSchema


class OcrLimits(StrictSchema):
    """集中声明图片输入、容量与回收策略；输入限制不得超出已支持范围。"""

    model_config = ConfigDict(frozen=True)
    max_images: int = Field(default=20, ge=1, le=20)
    max_image_bytes: int = Field(default=PLUGIN_BINARY_INPUT_MAX_BYTES, ge=1, le=PLUGIN_BINARY_INPUT_MAX_BYTES)
    max_pixels: int = Field(default=IMAGE_MAX_PIXELS, ge=1, le=IMAGE_MAX_PIXELS)
    media_types: tuple[Literal["image/png", "image/jpeg"], ...] = ("image/png", "image/jpeg")
    account_bytes: int = Field(default=5 * 1024**3, ge=1)
    instance_bytes: int = Field(default=20 * 1024**3, ge=1)
    recycle_seconds: int = Field(default=604800, ge=604800, le=604800)
    result_bytes: int = Field(default=PLUGIN_RESULT_MAX_BYTES, ge=PLUGIN_RESULT_MAX_BYTES, le=PLUGIN_RESULT_MAX_BYTES)

    @model_validator(mode="after")
    def coherent_limits(self) -> Self:
        """实例容量至少覆盖单账号上限，支持格式不得为空或重复。"""
        if (not self.media_types or len(set(self.media_types)) != len(self.media_types)
                or self.account_bytes > self.instance_bytes):
            raise ValueError("ocr_limits_invalid")
        return self


def require_https_origin(base_url: str) -> str:
    """安装时只接受浏览器规范的精确 HTTPS Origin；不静默改写配置或扩大请求允许来源。

    URL 解析器统一处理默认端口、IP、IDNA 和编码；序列化须与原配置加根路径逐字相同。
    Origin 自身不带根路径，返回值继续是供安装器使用的 authority，不包含凭据。
    """
    from pydantic import AnyHttpUrl

    try:
        parsed = AnyHttpUrl(base_url)
    except (TypeError, ValueError):
        raise ValueError("工作台 HTTPS Origin 不规范") from None
    if (
        parsed.scheme != "https"
        or not parsed.host
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path != "/"
        or parsed.query is not None
        or parsed.fragment is not None
        or parsed.port is None
        or not 1 <= parsed.port <= 65535
        or str(parsed) != f"{base_url}/"
    ):
        raise ValueError("工作台访问地址必须是规范、无路径、无凭据的 HTTPS Origin")
    return base_url.removeprefix("https://")
