"""站点的精确路径与带尾斜线前缀；ASGI 分派和 Caddy 同源消费。"""

from business_workbench.transport import (
    BUSINESS_WORKBENCH_API_ROOT,
    BUSINESS_WORKBENCH_ASSETS_PATH,
    BUSINESS_WORKBENCH_UI_PATH,
)

WORKBENCH_EXACT_PATHS = (BUSINESS_WORKBENCH_UI_PATH, BUSINESS_WORKBENCH_API_ROOT)
WORKBENCH_PATH_PREFIXES = (BUSINESS_WORKBENCH_ASSETS_PATH + "/", BUSINESS_WORKBENCH_API_ROOT + "/")


def is_workbench_http_path(path: str) -> bool:
    """判断精确 UI 根路径或固定工作台命名空间。

    参数:
        path（str）表示 ASGI 已解析的请求路径。

    返回:
        bool: 根页面、资产与内部 API 子路径可以分派。
    """
    return path in WORKBENCH_EXACT_PATHS or path.startswith(WORKBENCH_PATH_PREFIXES)
