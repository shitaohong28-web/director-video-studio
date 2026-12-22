"""Director job mutex shared by the script entry point and imported tools."""
import contextlib
import os
import threading
from pathlib import Path


_job_locks = threading.local()
_inproc_guard = threading.Lock()
_inproc_owners: dict[Path, int] = {}


class DirectorError(RuntimeError):
    pass


@contextlib.contextmanager
def lock(job, *, create=True):
    # OS lock is released after a crash. The CLI may already hold it.
    job = Path(job).resolve()
    held = getattr(_job_locks, "held", None)
    if held is None:
        held = _job_locks.held = set()
    tid = threading.get_ident()
    owner = (os.getpid(), tid, job)
    if owner in held:
        yield
        return
    with _inproc_guard:
        if job in _inproc_owners:
            raise DirectorError("此 Job 已有 Director 正在运行")
        _inproc_owners[job] = tid
    try:
        path = job / ".director.lock"
        with path.open("rb" if not create or path.is_file() and path.stat().st_size else "a+b") as f:
            f.seek(0)
            if os.name == "nt":
                import msvcrt
                try:
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                except OSError as e:
                    raise DirectorError("此 Job 已有 Director 正在运行") from e
            else:
                import fcntl
                try:
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as e:
                    raise DirectorError("此 Job 已有 Director 正在运行") from e
            try:
                if not os.fstat(f.fileno()).st_size:
                    if not create:
                        raise DirectorError("SCOPED_REVISION_UNINITIALIZED_SOURCE_LOCK")
                    f.write(b"0")
                    f.flush()
                held.add(owner)
                try:
                    yield
                finally:
                    held.remove(owner)
            finally:
                f.seek(0)
                if os.name == "nt":
                    msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(f, fcntl.LOCK_UN)
    finally:
        with _inproc_guard:
            if _inproc_owners.get(job) == tid:
                _inproc_owners.pop(job, None)
