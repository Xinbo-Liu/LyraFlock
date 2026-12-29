"""应用发布版本允许 Python Beta 后缀，工具链继续要求三段精确版本。"""

import re
from typing import Final

EXACT_VERSION_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
)
APPLICATION_VERSION_PATTERN: Final[re.Pattern[str]] = re.compile(
    EXACT_VERSION_PATTERN.pattern + r"(?:b[1-9][0-9]*)?"
)
