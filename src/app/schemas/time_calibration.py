"""时间校准的实例配置与执行轮快照。"""

from functools import cache
from importlib.resources import files
from string import Formatter
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import ConfigDict, Field, field_validator

from app.schemas.common import StrictSchema

TIME_CALIBRATION_PLUGIN_ID = "time_calibration"
DEFAULT_TIME_TEMPLATE = (
    "当前时间为 {timestamp}，时区为 {timezone}，日期为 {date}，星期为 {weekday}。"
    "涉及现在或今天时以此为依据；历史、假设及引用中的日期使用其原始语境。"
    "其他时区的当前日期可以通过日期工具查询。"
)
TIME_TEMPLATE_FIELDS = frozenset({"timestamp", "timezone", "date", "weekday"})


@cache
def time_calibration_timezones() -> tuple[str, ...]:
    """从应用安装的 tzdata 读取 IANA 名称及别名，不纳入宿主本地时区入口。"""
    return tuple(sorted(files("tzdata").joinpath("zones").read_text(encoding="utf-8").splitlines()))


class TimeCalibrationConfiguration(StrictSchema):
    """服务器时间的展示时区与使用说明，不解释用户或模型正文。"""

    model_config = ConfigDict(frozen=True)

    kind: Literal["time_calibration"] = "time_calibration"
    enabled: bool = Field(default=True, strict=True)
    timezone: str = Field(default="Asia/Shanghai", min_length=1, max_length=128)
    template: str = Field(default=DEFAULT_TIME_TEMPLATE, min_length=1, max_length=4096)

    @property
    def custom_template(self) -> str | None:
        """已有修订按原文保存模板。内置值由固定时间规则覆盖，只有自定义值需要展开。"""
        return None if self.template == DEFAULT_TIME_TEMPLATE else self.template

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value: str) -> str:
        """只接受应用时区目录中可实际解析的 IANA 名称，保留所选别名。"""
        if value not in time_calibration_timezones():
            raise ValueError("请选择有效的 IANA 时区")
        try:
            ZoneInfo(value)
        except (ValueError, ZoneInfoNotFoundError) as error:
            raise ValueError("请选择有效的 IANA 时区") from error
        return value

    @field_validator("template")
    @classmethod
    def valid_template(cls, value: str) -> str:
        """有限变量仅作字符串替换；拒绝属性访问、转换、格式指令及空白模板。"""
        if not value.strip():
            raise ValueError("时间说明模板不能为空")
        for _, name, specification, conversion in Formatter().parse(value):
            if name is not None and (name not in TIME_TEMPLATE_FIELDS or specification or conversion):
                raise ValueError("时间说明模板只支持 timestamp、timezone、date、weekday 变量")
        return value


class TimeCalibrationSnapshot(StrictSchema):
    """执行轮固定的时间策略；实际时间由每次模型请求独立读取。"""

    model_config = ConfigDict(frozen=True)

    revision: int = Field(default=1, ge=1, le=2**53 - 1, strict=True)
    configuration: TimeCalibrationConfiguration = Field(default_factory=TimeCalibrationConfiguration)
