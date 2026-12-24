"""Where obs keeps its private state."""

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import stat

__all__ = ["state_dir", "config_file", "private", "state_directory", "exclusive_lock", "write_private"]


def state_dir(args) -> Path:
    if args.state_dir is not None:
        return args.state_dir
    base = os.environ.get("XDG_STATE_HOME")
    if base and not Path(base).is_absolute():
        raise ValueError("XDG_STATE_HOME must be absolute")
    return (Path(base) if base else Path.home() / ".local/state") / "obs"


def config_file(env) -> Path:
    """`$XDG_CONFIG_HOME/ops/obs.toml`, else `$HOME/.config/ops/obs.toml`; an environment
    with neither variable raises ValueError."""
    if env.get("XDG_CONFIG_HOME"):
        home = Path(env["XDG_CONFIG_HOME"])
    elif env.get("HOME"):
        home = Path(env["HOME"]) / ".config"
    else:
        raise ValueError("neither XDG_CONFIG_HOME nor HOME is set: no ops/obs.toml to read")
    return home / "ops" / "obs.toml"


def private(info, mode):
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != mode:
        raise PermissionError("obs state must be owned by this user with private permissions")


def state_directory(path: Path) -> int:
    """Open each component without following symlinks, creating missing directories."""
    path = path.absolute()
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path.anchor, flags)
    try:
        for part in path.parts[1:]:
            try:
                os.mkdir(part, 0o700, dir_fd=fd)
            except FileExistsError:
                pass
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        private(os.fstat(fd), 0o700)
        return fd
    except BaseException:
        os.close(fd)
        raise


@contextmanager
def exclusive_lock(state_dir: Path, name: str, busy_type, message: str):
    """Hold a non-blocking exclusive lock on `<state_dir>/<name>` without following symlinks."""
    directory = state_directory(Path(state_dir))
    try:
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=directory)
    finally:
        os.close(directory)
    try:
        private(os.fstat(fd), 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise busy_type(message) from error
        yield
    finally:
        os.close(fd)


def write_private(state_dir: Path, name: str, payload: dict) -> None:
    """Replace `name` atomically; a reader sees the old file or the whole new one."""
    directory = state_directory(state_dir)
    try:
        data = json.dumps(payload, separators=(",", ":"), allow_nan=False).encode("utf-8")
        temp = f".{name}.{os.getpid()}.tmp"
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600,
                     dir_fd=directory)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.rename(temp, name, src_dir_fd=directory, dst_dir_fd=directory)
        except BaseException:
            os.unlink(temp, dir_fd=directory)
            raise
    finally:
        os.close(directory)
