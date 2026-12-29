"""源码中的空构建身份。制品构建写入提交和 launcher 摘要。"""

from typing import Final

SOURCE_COMMIT: Final[str] = ""
EXPECTED_KBCTL_LAUNCH_SHA256: Final[str] = ""

__all__ = ["EXPECTED_KBCTL_LAUNCH_SHA256", "SOURCE_COMMIT"]
