"""声明 README 仓库职责导航 v2 的唯一部分生成区身份。

这里不发现文件、不读取发布身份，也不渲染目录树；职责摘要 provider、生成区域解析器和同步命令共同
消费这一静态合同，避免 marker、正文签名或孤儿声明出现多份字面量。
"""

from __future__ import annotations

from typing import Final

from scripts.common.generated_regions import MarkdownGeneratedRegionSpec

RESPONSIBILITY_REGION_BEGIN_MARKER: Final[str] = (
    "<!-- BEGIN GENERATED: scripts.docs.sync_repository_responsibilities -->"
)
RESPONSIBILITY_REGION_BODY_SIGNATURE: Final[str] = (
    "<!-- GENERATED BODY: repository-responsibilities/v2; DO NOT EDIT -->"
)
RESPONSIBILITY_REGION_END_MARKER: Final[str] = (
    "<!-- END GENERATED: scripts.docs.sync_repository_responsibilities -->"
)
RESPONSIBILITY_REGION_NOTICE: Final[str] = "> 目录与职责取自当前仓库文件，链接指向对应实现或说明。"
RESPONSIBILITY_REGION_SPEC: Final[MarkdownGeneratedRegionSpec] = MarkdownGeneratedRegionSpec(
    begin_marker=RESPONSIBILITY_REGION_BEGIN_MARKER,
    body_signature=RESPONSIBILITY_REGION_BODY_SIGNATURE,
    end_marker=RESPONSIBILITY_REGION_END_MARKER,
    orphan_declarations=(RESPONSIBILITY_REGION_NOTICE,),
)
