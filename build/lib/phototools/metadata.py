"""Safe metadata writes and cooperative per-volume writer locks."""

from contextlib import ExitStack, contextmanager
import fcntl
import os
from pathlib import Path
import shutil
import stat
import uuid


@contextmanager
def directory_fd(path):
    path = Path(path).absolute()
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path.anchor, flags)
    try:
        for part in path.parts[1:]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def check_file(info, path):
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise OSError(f"Metadata must be a regular, single-link file: {path}")


def metadata_open(path, mode, **kwargs):
    """Open metadata without following links or truncating an existing inode."""
    if mode not in ("r", "a", "rb"):
        raise ValueError("Use atomic_output to replace metadata")

    def opener(_, flags):
        with directory_fd(path.parent) as parent:
            fd = os.open(path.name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o666, dir_fd=parent)
            try:
                info = os.fstat(fd)
                check_file(info, path)
                current = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
                if not os.path.samestat(info, current):
                    raise OSError(f"Metadata changed while opening: {path}")
                check_file(current, path)
            except BaseException:
                os.close(fd)
                raise
            return fd

    return open(path, mode, opener=opener, **({"encoding": "utf-8"} if mode != "rb" else {}), **kwargs)


@contextmanager
def atomic_output(path, mode="w", **kwargs):
    path.parent.mkdir(parents=True, exist_ok=True)
    with directory_fd(path.parent) as parent:
        def check_destination():
            try:
                info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                return
            check_file(info, path)

        check_destination()
        temp = f".photo-tools-{uuid.uuid4().hex}.tmp"
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o666, dir_fd=parent)
        try:
            with os.fdopen(fd, mode, **({"encoding": "utf-8"} if mode == "w" else {}), **kwargs) as stream:
                yield stream
                stream.flush()
                os.fsync(stream.fileno())
            check_destination()
            os.replace(temp, path.name, src_dir_fd=parent, dst_dir_fd=parent)
        finally:
            try:
                os.unlink(temp, dir_fd=parent)
            except FileNotFoundError:
                pass
        try:
            os.fsync(parent)
        except OSError as error:
            print(f"warning: fsync of {path.parent} failed: {error}")


def copy_metadata(source, dest):
    with metadata_open(source, "rb") as inp, atomic_output(dest, "wb") as out:
        shutil.copyfileobj(inp, out)
        info = os.fstat(inp.fileno())
        os.utime(out.fileno(), ns=(info.st_atime_ns, info.st_mtime_ns))


@contextmanager
def writer_lock(*roots, enabled=True):
    with ExitStack() as stack:
        if enabled:
            for root in sorted({Path(root).absolute() for root in roots}):
                lock = root / "_index" / "orient.lock"
                lock.parent.mkdir(exist_ok=True)
                parent = stack.enter_context(directory_fd(lock.parent))
                flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
                fd = os.open(lock.name, flags, 0o600, dir_fd=parent)
                stack.callback(os.close, fd)
                info = os.fstat(fd)
                check_file(info, lock)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise OSError(f"{lock}: another archive writer is running") from None

                def remove_lock(parent=parent, lock=lock, info=info):
                    try:
                        current = os.stat(lock.name, dir_fd=parent, follow_symlinks=False)
                    except FileNotFoundError:
                        return
                    if os.path.samestat(info, current):
                        os.unlink(lock.name, dir_fd=parent)

                # A departing writer can unlink the inode between open and flock.
                current = os.stat(lock.name, dir_fd=parent, follow_symlinks=False)
                check_file(current, lock)
                if not os.path.samestat(info, current):
                    raise OSError(f"{lock}: archive writer lock changed while opening; retry")
                stack.callback(remove_lock)
                previous = os.read(fd, 64).decode("ascii", errors="replace").strip()
                if previous:
                    print(f"Recovered stale writer lock {lock} (recorded PID {previous!r})")
                os.ftruncate(fd, 0)
                os.lseek(fd, 0, os.SEEK_SET)
                os.write(fd, str(os.getpid()).encode("ascii"))
        yield
