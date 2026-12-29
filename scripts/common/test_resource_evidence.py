"""核对数据库与独占集群测试的分类和执行闭包。"""

from __future__ import annotations

from typing import Any


def _nodes(value: object) -> list[str]:
    """节点列表必须明确、唯一；不把空值或重复项转换为有效执行证据。"""
    if (not isinstance(value, list) or any(not isinstance(node, str) or not node for node in value)
            or len(value) != len(set(value))):
        raise ValueError("测试资源报告节点非法")
    return value


def validate_test_resource_report(value: object, *, complete: bool) -> dict[str, Any]:
    """保留 skip/xfail 的原终态；成功报告必须覆盖本轮全部选中节点，分类不能交叠。"""
    if (not isinstance(value, dict) or set(value) != {
        "schema", "profile", "exit_code", "selected", "requires_postgres", "postgres_resources", "excluded", "outcomes",
    } or value["schema"] != "localTestResources/v3"
            or not isinstance(value["profile"], str)
            or value["profile"] not in {"all", "portable", "ci-root", "ci-user"}
            or type(value["exit_code"]) is not int):
        raise ValueError("测试资源报告身份非法")
    selected, excluded = set(_nodes(value["selected"])), set(_nodes(value["excluded"]))
    required = set(_nodes(value["requires_postgres"]))
    groups = value["postgres_resources"]
    if not isinstance(groups, dict) or set(groups) != {"database", "exclusive_cluster"}:
        raise ValueError("测试资源报告缺少 PostgreSQL 用途分类")
    database, cluster = set(_nodes(groups["database"])), set(_nodes(groups["exclusive_cluster"]))
    if database & cluster or database | cluster != required or selected & excluded:
        raise ValueError("测试资源报告分类交叠或范围不一致")
    outcomes = value["outcomes"]
    if (not isinstance(outcomes, dict) or not set(outcomes) <= selected
            or any(not isinstance(status, str) or status not in {"passed", "failed", "skipped", "xpassed", "xfailed"}
                   for status in outcomes.values())):
        raise ValueError("测试资源报告实际结果非法")
    if complete and (value["exit_code"] != 0 or not selected or set(outcomes) != selected
                     or "failed" in outcomes.values()):
        raise ValueError("测试资源报告未形成实际执行闭包")
    return value
