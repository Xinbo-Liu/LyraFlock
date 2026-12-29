"""工作台账户身份的固定角色与输入校验；不定义知识正文权限。"""

from __future__ import annotations

from knowledge_base.domain.governance.management_access_context import ManagementRoleV1 as AccountRole


def workbench_username_valid_v1(value: object) -> bool:
    """名称须为 1 至 64 个可打印字符且无首尾空白；非字符串返回 False。"""
    return (
        isinstance(value, str)
        and 1 <= len(value) <= 64
        and value == value.strip()
        and value.isprintable()
    )


__all__ = ("AccountRole", "workbench_username_valid_v1")
