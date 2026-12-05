"""Instância única de um processo (bot, sync) por trava de arquivo.

O lock é de um byte bem depois do fim do arquivo, de modo que outro processo ainda consegue ler o
PID gravado no começo (no Windows o lock é obrigatório, não só aconselhável). O sistema operacional
solta a trava quando o processo morre, inclusive morto à força, então não existe trava velha: uma
instância órfã que continua viva segue segurando a trava, e é isso que impede uma segunda.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

_LOCK_OFFSET = 1 << 20

if sys.platform == "win32":
    import msvcrt

    def _lock(fd: int) -> None:
        os.lseek(fd, _LOCK_OFFSET, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)

    def _unlock(fd: int) -> None:
        os.lseek(fd, _LOCK_OFFSET, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def _lock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


class AlreadyRunning(Exception):
    """Outra instância segura a trava. `pid` é o que ela gravou (ou None)."""

    def __init__(self, pid: int | None):
        self.pid = pid
        super().__init__(f"já há uma instância em execução (PID {pid})" if pid
                         else "já há uma instância em execução")


def read_pid(path: Path) -> int | None:
    try:
        return int(Path(path).read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return None


class InstanceLock:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        self._fd: int | None = None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            _lock(fd)
        except OSError:
            os.close(fd)
            raise AlreadyRunning(read_pid(self.path)) from None
        data = f"{os.getpid()}\n".encode("ascii")
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, data)
        os.ftruncate(fd, len(data))
        self._fd = fd

    def release(self) -> None:
        if self._fd is None:
            return
        fd, self._fd = self._fd, None
        try:
            os.ftruncate(fd, 0)
            _unlock(fd)
        finally:
            os.close(fd)

    def __enter__(self) -> "InstanceLock":
        self.acquire()
        return self

    def __exit__(self, *exc) -> None:
        self.release()
