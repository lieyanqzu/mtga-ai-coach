"""本地 JSON 存档的原子写入。"""

import json
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile


def write_json_atomic(path: Path, data: object) -> None:
    """在目标目录内写入临时文件后替换存档，写入失败时保留原文件并抛出异常。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(data, ensure_ascii=False)
    stream = NamedTemporaryFile(
        dir=path.parent, prefix=f".{path.name}.", delete=False, mode="w", encoding="utf-8"
    )
    temp_path = Path(stream.name)
    try:
        with stream:
            stream.write(content)
        temp_path.replace(path)
    finally:
        temp_path.unlink(missing_ok=True)


@contextmanager
def storage_lock(path: Path, timeout: float = 2.0) -> Iterator[None]:
    """锁定独立的旁路文件，让多个进程串行读改写。超时抛出 TimeoutError。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    # 数据文件会被原子替换，锁文件需保留以确保所有写者使用同一把锁。
    with path.with_name(path.name + ".lock").open("a+b") as handle:
        if os.name == "nt":
            import msvcrt
        else:
            import fcntl
        deadline = time.monotonic() + timeout
        while True:
            try:
                if os.name == "nt":
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise TimeoutError("等待其他进程写入存档超时") from exc
                time.sleep(0.02)
        try:
            yield
        finally:
            if os.name == "nt":
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle, fcntl.LOCK_UN)
