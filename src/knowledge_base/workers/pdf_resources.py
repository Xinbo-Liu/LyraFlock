"""识别无需资源的空白页，仅补齐解析视图，不重写 PDF 原件或忽略语法告警。"""

from __future__ import annotations

import math
from collections.abc import Callable
from decimal import Decimal


def prepare_empty_page_resources_v1(
    document: object, *, check_deadline: Callable[[], object], maximum_objects: int,
) -> bool:
    """在 QPDF 展开页树前检查继承；只有空内容或纯坐标状态操作可以缺省资源字典。"""
    import pikepdf

    root = getattr(document, "Root", None)
    if not isinstance(root, pikepdf.Dictionary):
        return False
    pending = [(root.get("/Pages"), None)]
    seen: set[tuple[int, int]] = set()
    while pending:
        check_deadline()
        node, inherited = pending.pop()
        if not isinstance(node, pikepdf.Dictionary):
            return False
        identity = node.objgen
        if identity == (0, 0) or identity in seen or len(seen) >= maximum_objects:
            return False
        seen.add(identity)
        resources = node.get("/Resources", inherited)
        if resources is not None and not isinstance(resources, pikepdf.Dictionary):
            return False
        if node.get("/Type") == pikepdf.Name.Pages:
            children = node.get("/Kids")
            if not isinstance(children, pikepdf.Array):
                return False
            pending.extend((child, resources) for child in children)
        elif node.get("/Type") == pikepdf.Name.Page:
            if resources is None:
                contents = node.get("/Contents")
                streams = list(contents) if isinstance(contents, pikepdf.Array) else (
                    [] if contents is None else [contents]
                )
                depth = 0
                for stream in streams:
                    if not isinstance(stream, pikepdf.Stream):
                        return False
                    for instruction in pikepdf.parse_content_stream(stream):
                        check_deadline()
                        operator = str(getattr(instruction, "operator", ""))
                        operands = getattr(instruction, "operands", ())
                        if operator in {"q", "Q"} and not operands:
                            depth += 1 if operator == "q" else -1
                            if depth < 0:
                                return False
                        elif operator == "cm" and len(operands) == 6:
                            # 只允许有限数值坐标变换；资源名、绘制和未知操作不在空白页语义内。
                            try:
                                if any(type(value) not in {int, float, Decimal} or not math.isfinite(float(value))
                                       for value in operands):
                                    return False
                            except (TypeError, ValueError, OverflowError):
                                return False
                        else:
                            return False
                if depth:
                    return False
                node["/Resources"] = pikepdf.Dictionary()
        else:
            return False
    return True
