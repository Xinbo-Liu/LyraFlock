"""提供仅依赖本地工作台的测试配置。"""

from __future__ import annotations

from app.settings.config import Settings


def build_test_settings_payload(**updates: object) -> dict[str, object]:
    """构造允许逐项覆盖的本地设置。

    参数:
        updates（object）提供单个用例需要覆盖的字段。

    返回:
        dict[str, object]: 已设置会话数据库文件位置的参数。
    """
    return {"conversation_postgres_secret_file": ".local_secrets/core-postgres.json", **updates}


def build_test_settings(**updates: object) -> Settings:
    """通过生产校验入口构造测试设置。

    参数:
        updates（object）提供单个用例需要覆盖的字段。

    返回:
        Settings: 已通过生产校验的本地配置。
    """
    return Settings.model_validate(build_test_settings_payload(**updates))


def build_test_runtime_environment(**updates: str) -> dict[str, str]:
    """仅向加载器传入测试主动声明的环境变量。

    参数:
        updates（str）表示用例指定的环境变量值。

    返回:
        dict[str, str]: 独立的环境字典。
    """
    return dict(updates)
