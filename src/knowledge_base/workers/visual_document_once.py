"""由会话解析宿主启动。按材料类型预载解析器，再关闭文件访问、网络与创建进程的能力。"""

import codecs
import json
import struct
import sys
from collections.abc import Callable
from dataclasses import asdict
from functools import partial
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from agent_contracts.foundation.document_media import (  # noqa: E402
    DOCUMENT_HEADER_MAX,
    DOCUMENT_INPUT_MAX_BYTES,
    DOCUMENT_OUTPUT_MAX,
    DocumentPage,
)
from host_filesystem.compute_isolation import restrict_process  # noqa: E402


def main() -> int:
    """预载本次所需的解析器，隔离后从标准输入读取原件并输出有界的材料头和图像。"""
    kind, page, image, offset, render = sys.argv[1:]
    read: Callable[[bytes], tuple[DocumentPage, bytes]]
    if kind in {"png", "jpeg"}:
        from knowledge_base.workers.attachment_image import recognition_image

        read = partial(recognition_image, kind=kind)
    elif kind == "pdf":
        from knowledge_base.workers.pdf_document import read_pdf_page

        read = partial(read_pdf_page, page=int(page), offset=int(offset), force_render=render == "1")
    elif kind in {"docx", "xlsx"}:
        from knowledge_base.domain.import_processing.imports import ImportMediaTypeV1
        from knowledge_base.workers.office_document import read_office_part

        read = partial(read_office_part, kind=ImportMediaTypeV1(kind), page=int(page), image=int(image),
                       offset=int(offset))
    else:
        return 1
    for encoding in ("cp437", "utf-16-le", "utf-16-be", "utf-8", "ascii"):
        codecs.lookup(encoding)
    restrict_process(memory_bytes=768 * 1024**2, cpu_seconds=12)
    content = sys.stdin.buffer.read(DOCUMENT_INPUT_MAX_BYTES + 1)
    if len(content) > DOCUMENT_INPUT_MAX_BYTES:
        return 1
    result, pixels = read(content)
    metadata = json.dumps(asdict(result), ensure_ascii=False).encode("utf-8")
    if len(metadata) > DOCUMENT_HEADER_MAX or len(pixels) + len(metadata) + 4 > DOCUMENT_OUTPUT_MAX:
        return 1
    sys.stdout.buffer.write(struct.pack(">I", len(metadata)))
    sys.stdout.buffer.write(metadata)
    sys.stdout.buffer.write(pixels)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
