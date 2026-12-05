"""Trava de instância única: o SO libera o lock quando o processo morre (mesmo morto à força)."""
import os
import subprocess
import sys
import time

import pytest

from fin.singleton import AlreadyRunning, InstanceLock

HOLD = """
import os, sys, time
from fin.singleton import InstanceLock
lock = InstanceLock(sys.argv[1]); lock.acquire()
print("held", os.getpid(), flush=True)
time.sleep(120)
"""


def _hold(path):
    proc = subprocess.Popen([sys.executable, "-c", HOLD, str(path)], stdout=subprocess.PIPE,
                            text=True, env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)})
    word, pid = proc.stdout.readline().split()
    assert word == "held"
    proc.real_pid = int(pid)  # no venv do Windows o python é um launcher: o PID real é o do filho
    return proc


def _stop(proc):
    proc.kill()
    proc.wait()
    proc.stdout.close()


def test_acquire_writes_pid_and_release_clears_it(tmp_path):
    path = tmp_path / "x.lock"
    lock = InstanceLock(path)
    lock.acquire()
    assert path.read_text().strip() == str(os.getpid())
    lock.release()
    assert path.read_text().strip() == ""
    lock.release()  # idempotente


def test_second_holder_is_refused_with_the_owner_pid(tmp_path):
    path = tmp_path / "x.lock"
    owner = _hold(path)
    try:
        with pytest.raises(AlreadyRunning) as exc:
            InstanceLock(path).acquire()
        assert exc.value.pid == owner.real_pid
    finally:
        _stop(owner)


def test_lock_is_freed_when_the_owner_is_killed(tmp_path):
    path = tmp_path / "x.lock"
    owner = _hold(path)
    _stop(owner)  # sem chance de limpar nada: é o caso do processo órfão que morre
    deadline = time.time() + 5
    while True:
        try:
            lock = InstanceLock(path)
            lock.acquire()
            break
        except AlreadyRunning:
            assert time.time() < deadline
            time.sleep(0.1)
    assert path.read_text().strip() == str(os.getpid())
    lock.release()


def test_context_manager_and_missing_folder(tmp_path):
    with InstanceLock(tmp_path / "novo" / "x.lock"):
        with pytest.raises(AlreadyRunning):
            InstanceLock(tmp_path / "novo" / "x.lock").acquire()
    InstanceLock(tmp_path / "novo" / "x.lock").acquire()  # liberou ao sair
