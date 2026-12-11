"""Access named text files through an operator-owned, private development directory."""
from contextlib import contextmanager
from hashlib import sha256
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import stat

from packages.protocol.contracts.tool_limits import WORKSPACE_FILE_BYTES as FILE_LIMIT

_DIRECTORY = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_COMPONENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}\Z")
_EXTENSIONS = {
    ".py", ".md", ".txt", ".json", ".toml", ".yaml", ".yml", ".csv",
    ".gd", ".tscn", ".tres", ".gdshader", ".gdshaderinc", ".godot", ".rs", ".js",
}
_RESERVED = {"credentials", "credential", "secrets", "secret", "tokens", "token",
             "passwords", "password", "id_rsa", "id_ed25519", "api_key", "api_keys"}


def relative_file(value: object, *, python: bool = False) -> str:
    if not isinstance(value, str) or len(value) > 240:
        raise ValueError("Expected a relative workspace filename")
    parts = value.split("/")
    if len(parts) > 8 or any(not _COMPONENT.fullmatch(part) for part in parts):
        raise ValueError("Use a relative path in the authorized workspace")
    if any(set(part.lower().replace("-", "_").split(".")) & _RESERVED for part in parts):
        raise ValueError("Credential filenames are outside the workspace grant")
    if PurePosixPath(value).suffix.lower() not in ({".py"} if python else _EXTENSIONS):
        raise ValueError("File type is outside the workspace grant")
    return value


class WorkspaceConflict(ValueError):
    """The file has changed since its approval preview."""


class Workspace:
    def __init__(self, root: Path):
        self.root = root.absolute()
        if self.root in (Path.home(), *Path.home().parents) or ".." in self.root.parts:
            raise ValueError("Choose a dedicated development directory")

    @contextmanager
    def _parent(self, path: str):
        parts = relative_file(path).split("/")
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory = os.open(self.root, _DIRECTORY)
        try:
            root_info = os.fstat(directory)
            if root_info.st_uid != os.getuid() or root_info.st_mode & 0o077:
                raise PermissionError("The authorized workspace must be private and owned by the operator")
            for part in parts[:-1]:
                child = os.open(part, _DIRECTORY, dir_fd=directory)
                os.close(directory)
                directory = child
                info = os.fstat(directory)
                if info.st_uid != os.getuid() or info.st_dev != root_info.st_dev:
                    raise PermissionError("Unsafe nested workspace directory")
            yield directory, parts[-1]
        finally:
            os.close(directory)

    @staticmethod
    def _read_at(directory: int, name: str) -> bytes:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as file:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid()
                    or info.st_dev != os.fstat(directory).st_dev):
                raise PermissionError("Expected a single-link regular workspace file")
            data = file.read(FILE_LIMIT + 1)
            if len(data) > FILE_LIMIT:
                raise ValueError(f"Workspace file exceeds the {FILE_LIMIT // 1024} KiB limit")
            if b"\x00" in data:
                raise ValueError("Expected a text file")
            data.decode("utf-8")
            return data

    def read(self, path: str) -> str:
        with self._parent(path) as (directory, name):
            return self._read_at(directory, name).decode()

    def revision(self, path: str) -> str:
        with self._parent(path) as (directory, name):
            return self._revision_at(directory, name)

    def _revision_at(self, directory: int, name: str) -> str:
        try:
            return sha256(self._read_at(directory, name)).hexdigest()
        except FileNotFoundError:
            return "new"

    def _snapshot_at(self, directory: int, data: bytes, digest: str) -> None:
        """Preserve a private, immutable-by-gateway copy before replacing a file."""
        if sha256(data).hexdigest() != digest:
            raise WorkspaceConflict("File changed before the recovery snapshot")
        try:
            os.mkdir(".angela-recovery", mode=0o700, dir_fd=directory)
        except FileExistsError:
            pass
        recovery = os.open(".angela-recovery", _DIRECTORY, dir_fd=directory)
        try:
            info = os.fstat(recovery)
            if (info.st_uid != os.getuid() or info.st_mode & 0o077
                    or info.st_dev != os.fstat(directory).st_dev):
                raise PermissionError("Recovery directory must be private")
            try:
                existing = self._read_at(recovery, digest)
            except FileNotFoundError:
                existing = None
            if existing is not None:
                if existing != data:
                    raise WorkspaceConflict("Existing recovery snapshot does not match its digest")
                return
            tmp = ".angela-" + secrets.token_hex(16)
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=recovery)
            try:
                with os.fdopen(fd, "wb") as file:
                    file.write(data)
                    file.flush()
                    os.fsync(file.fileno())
                os.link(tmp, digest, src_dir_fd=recovery, dst_dir_fd=recovery, follow_symlinks=False)
                os.unlink(tmp, dir_fd=recovery)
                os.fsync(recovery)
                os.fsync(directory)
            finally:
                try:
                    os.unlink(tmp, dir_fd=recovery)
                except FileNotFoundError:
                    pass
        finally:
            os.close(recovery)

    def write(self, path: str, content: str, revision: str) -> None:
        import fcntl
        data = content.encode("utf-8")
        if len(data) > FILE_LIMIT or b"\x00" in data:
            raise ValueError(f"Expected at most {FILE_LIMIT // 1024} KiB of UTF-8 text without NUL")
        with self._parent(path) as (directory, name):
            # All Angela sessions serialize replacement and revision checks on this directory.
            fcntl.flock(directory, fcntl.LOCK_EX)
            if self._revision_at(directory, name) != revision:
                raise WorkspaceConflict("File changed since the approval preview; request a new review")
            if revision != "new":
                previous = self._read_at(directory, name)
                self._snapshot_at(directory, previous, revision)
            tmp = ".angela-" + secrets.token_hex(16)
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
            try:
                with os.fdopen(fd, "wb") as file:
                    file.write(data)
                    file.flush()
                    os.fsync(file.fileno())
                if revision == "new":
                    os.link(tmp, name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
                else:
                    mode = os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode
                    os.chmod(tmp, stat.S_IMODE(mode) & 0o755, dir_fd=directory)
                    os.replace(tmp, name, src_dir_fd=directory, dst_dir_fd=directory)
                os.fsync(directory)
            finally:
                try:
                    os.unlink(tmp, dir_fd=directory)
                except FileNotFoundError:
                    pass
