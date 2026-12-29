"""匹配目录文件名称；任务理解、授权及正文读取由调用方负责。"""

from pathlib import PurePosixPath

from agent_contracts.knowledge.documents import DocumentSourceChoice
from agent_contracts.knowledge.documents import normalized_document_name as _normalized_document_name


def document_filename_matches(name: str, filename: str) -> bool:
    """判断给定名称是否实际命中文件原名，而不是仅命中包含多个文件的来源标签。"""
    target, candidate = _normalized_document_name(name), _normalized_document_name(filename)
    return bool(target) and (
        target == candidate or target == PurePosixPath(candidate).stem or candidate.startswith(target)
    )


def match_document_names(
    name: str,
    candidates: tuple[DocumentSourceChoice, ...],
) -> tuple[DocumentSourceChoice, ...]:
    """完整名称、无扩展名和前缀依次匹配；同一层的多结果交给用户消歧。"""
    target = _normalized_document_name(name)
    if not target:
        return ()
    for kind in ("exact", "stem", "prefix"):
        matches = []
        for item in candidates:
            names = (item.source_label, *item.original_filenames) + (
                () if item.original_filename is None else (item.original_filename,)
            )
            normalized = tuple(_normalized_document_name(value) for value in names)
            if kind == "exact":
                selected = target in normalized
            elif kind == "stem":
                selected = target in tuple(PurePosixPath(value).stem for value in normalized)
            else:
                selected = any(value.startswith(target) for value in normalized)
            if selected:
                matches.append(item)
        if matches:
            return tuple(matches)
    return ()
