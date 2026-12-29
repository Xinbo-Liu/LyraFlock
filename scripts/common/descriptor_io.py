"""向调用方持有的文件描述符完整写入字节。"""

import os


def write_all_bytes(
    descriptor: int, content: bytes, *, no_progress_error: str, error_type: type[Exception] = OSError,
) -> None:
    """短写时从同一缓冲区继续，写入停滞时抛出调用方指定的异常。底层 I/O 异常原样传播。"""
    pending = memoryview(content)
    while pending:
        written = os.write(descriptor, pending)
        if written <= 0:
            raise error_type(no_progress_error)
        pending = pending[written:]
