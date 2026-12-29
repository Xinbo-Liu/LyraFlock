"""业务工作台 HTTP 模型复用的轻量标量类型；不加载路由、数据库或运行时适配器。"""

from __future__ import annotations

from typing import Annotated

from pydantic import Field

Uuid7 = Annotated[str, Field(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")]
Revision = Annotated[str, Field(pattern=r"^[1-9][0-9]{0,18}$")]
RuleRevision = Annotated[str, Field(pattern=r"^(0|[1-9][0-9]{0,18})$")]
ContentDigest = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
