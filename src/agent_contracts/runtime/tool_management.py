"""工具维护输出身份及实例快照位置；不读取运行环境或参与业务授权。"""

from typing import Final

TOOL_CATALOG_SCHEMA: Final[str] = "lyraflockToolCatalog/v2"
TOOL_CATALOG_RELATIVE_PATH: Final[str] = "contracts/tools/model_catalog.json"
TOOL_DESCRIPTION_SCHEMA: Final[str] = "lyraflockToolDescription/v2"
TOOL_VALIDATION_SCHEMA: Final[str] = "lyraflockToolValidation/v1"
TOOL_STATUS_SCHEMA: Final[str] = "lyraflockToolStatus/v1"
TOOL_DIFF_SCHEMA: Final[str] = "lyraflockToolDiff/v1"
TOOL_INSTANCE_SCHEMA: Final[str] = "lyraflockToolInstance/v1"
TOOL_SNAPSHOT_RELATIVE_PATH: Final[str] = ".local_state/tool-instance.json"
