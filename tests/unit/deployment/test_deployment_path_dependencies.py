"""部署宿主依赖投影只展示合同声明的路径，不读取文件或暴露配置正文。"""

from pathlib import Path

from deploy.path_dependencies import deployment_path_dependencies


def test_dependencies_include_file_inputs_without_reading_them(tmp_path: Path) -> None:
    """文件类安装记录、保护清单和插件配置同样是长期依赖，未知字段不进入结果。"""
    values = {
        "DEPLOYMENT_ROOT": str(tmp_path / "deployment"),
        "DEPLOY_KNOWLEDGE_INSTALLATION": str(tmp_path / "knowledge.json"),
        "DEPLOY_PROTECTED_INSTANCES_FILE": str(tmp_path / "protected.json"),
        "PLUGIN_CONFIGURATION_HOST_FILE": str(tmp_path / "plugins.json"),
        "OFFLINE_ASSET_ROOT": str(tmp_path / "resources"),
        "LYRAFLOCK_AI_AI_TOKEN_CUSTODY_KEY": "private-content-canary",
        "UNKNOWN_PATH": str(tmp_path / "unregistered"),
    }
    result = deployment_path_dependencies(values)
    rows = {row["name"]: row for row in result["paths"]}
    assert set(rows) == set(values) - {"LYRAFLOCK_AI_AI_TOKEN_CUSTODY_KEY", "UNKNOWN_PATH"}
    assert rows["DEPLOY_KNOWLEDGE_INSTALLATION"]["purpose"] == "知识库安装、查询绑定及维护入口"
    assert "private-content-canary" not in str(result)
    assert result["verification"] == "references_only"
    assert not list(tmp_path.iterdir())


def test_invalid_dependency_is_reported_by_field_without_value() -> None:
    """非法或不透明路径只报告字段，不把 URL、凭据或控制字符透传到清单。"""
    result = deployment_path_dependencies({
        "DEPLOY_SECRET_ROOT": "scheme://private-canary",
        "OFFLINE_ASSET_ROOT": "relative-canary",
    })
    assert result["paths"] == []
    assert result["invalid_fields"] == ["DEPLOY_SECRET_ROOT", "OFFLINE_ASSET_ROOT"]
    assert "canary" not in str(result)
