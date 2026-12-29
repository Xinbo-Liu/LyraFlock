"""核对 PDF 最终交叉引用区段与文件尾；正文流中的标记不参与修订判断。"""

from __future__ import annotations

import io
import re
from collections.abc import Mapping
from pathlib import Path
from typing import BinaryIO

_SPACE = b"\x00\t\n\x0c\r "
_FOOTER = re.compile(rb"(?:^|[\r\n])startxref[ \t\r\n]+([0-9]+)[ \t\r\n]+%%EOF[ \t\r\n]*\Z")


def pdf_envelope_valid_v1(pdf: object, path: Path) -> bool:
    """由解析器的修订链和对象偏移核对尾区段；线性化双区段只在完整核验后接纳。"""
    trailer = getattr(pdf, "trailer", None)
    xref_reader = getattr(pdf, "get_xref_table", None)
    object_reader = getattr(pdf, "get_object", None)
    if trailer is None or not callable(xref_reader) or not callable(object_reader):
        return False
    try:
        previous = trailer.get("/Prev")
        linearized = getattr(pdf, "is_linearized", False)
        if linearized:
            checker = getattr(pdf, "check_linearization", None)
            if not callable(checker) or checker(io.StringIO()) is not True:
                return False
        elif previous is not None:
            return False
        table = xref_reader()
        if not isinstance(table, Mapping) or len(table) > 1_000_000:
            return False
        with path.open("rb") as source:
            size = source.seek(0, io.SEEK_END)
            tail_start = max(0, size - 1024)
            source.seek(tail_start)
            match = _FOOTER.search(source.read())
            if match is None:
                return False
            footer_start = tail_start + match.start()
            first_offset = int(match[1])
            # 线性化文件最终 startxref 指向首区段，首 trailer 的 Prev 指向尾区段。
            offset = previous if linearized else first_offset
            if type(offset) is not int or not 0 < offset < footer_start or not 0 < first_offset < size:
                return False
            source.seek(offset)
            tokens = _PdfTokens(source, footer_start)
            first = tokens.next()
            if first == b"xref":
                count = 0
                while True:
                    begin = tokens.next()
                    if begin == b"trailer":
                        break
                    amount = tokens.next()
                    if not begin.isdigit() or not amount.isdigit():
                        return False
                    count += int(amount)
                    if count > 1_000_001:
                        return False
                    for _index in range(int(amount)):
                        position, generation, state = tokens.next(), tokens.next(), tokens.next()
                        if not position.isdigit() or not generation.isdigit() or state not in {b"n", b"f"}:
                            return False
                if tokens.next() != b"<<":
                    return False
                tokens.container(b">>")
            else:
                generation = tokens.next()
                if not first.isdigit() or not generation.isdigit() or tokens.next() != b"obj":
                    return False
                identity = (int(first), int(generation))
                entry = table.get(identity)
                if entry is None or getattr(entry, "offset", None) != offset:
                    return False
                obj = object_reader(identity)
                if str(obj.get("/Type")) != "/XRef" or tokens.next() != b"<<":
                    return False
                length = obj.get("/Length")
                if type(length) is not int or length < 0:
                    return False
                tokens.container(b">>")
                if tokens.next() != b"stream" or not tokens.skip_stream(length):
                    return False
                if tokens.next() != b"endstream" or tokens.next() != b"endobj":
                    return False
            return tokens.next() == b""
    except (KeyError, TypeError, ValueError, RuntimeError, OSError):
        return False


class _PdfTokens:
    """只读取最终 xref/trailer 的词法边界；流内容按已解析 Length 跳过。"""

    def __init__(self, source: BinaryIO, end: int) -> None:
        self.source = source
        self.end = end

    def byte(self) -> bytes:
        return self.source.read(1) if self.source.tell() < self.end else b""

    def next(self) -> bytes:
        """跳过 PDF 空白和注释；字面量字符串内的括号、转义及百分号均为数据。"""
        while True:
            char = self.byte()
            if not char:
                return b""
            if char in _SPACE:
                continue
            if char == b"%":
                while char and char not in {b"\r", b"\n"}:
                    char = self.byte()
                continue
            break
        if char == b"(":
            depth = 1
            while depth:
                char = self.byte()
                if not char:
                    raise ValueError("pdf_string_incomplete")
                if char == b"\\":
                    self.byte()
                elif char == b"(":
                    depth += 1
                elif char == b")":
                    depth -= 1
            return b"string"
        if char in {b"<", b">"}:
            following = self.byte()
            if following == char:
                return char + following
            if char == b"<":
                while following and following != b">":
                    following = self.byte()
                if not following:
                    raise ValueError("pdf_hex_string_incomplete")
                return b"string"
            raise ValueError("pdf_delimiter_invalid")
        if char in {b"[", b"]", b"{", b"}", b")"}:
            return char
        value = bytearray(char)
        while True:
            char = self.byte()
            if not char:
                break
            if char in _SPACE or char in b"()<>[]{}/%":
                self.source.seek(-1, io.SEEK_CUR)
                break
            if len(value) > 1024:
                raise ValueError("pdf_token_limit")
            value.extend(char)
        return bytes(value)

    def container(self, closing: bytes) -> None:
        """匹配 trailer 的嵌套字典/数组；真实对象含义由 pikepdf 核对。"""
        endings = [closing]
        while endings:
            value = self.next()
            if not value or len(endings) > 64:
                raise ValueError("pdf_container_invalid")
            if value in {b"<<", b"["}:
                endings.append(b">>" if value == b"<<" else b"]")
            elif value in {b">>", b"]"} and endings.pop() != value:
                raise ValueError("pdf_container_invalid")

    def skip_stream(self, length: int) -> bool:
        """stream 关键字之后必须换行；不能搜索正文中的 endstream 字面量。"""
        ending = self.byte()
        if ending == b"\r":
            following = self.byte()
            if following != b"\n":
                self.source.seek(-1, io.SEEK_CUR)
        elif ending != b"\n":
            return False
        if self.source.tell() + length > self.end:
            return False
        self.source.seek(length, io.SEEK_CUR)
        return True
