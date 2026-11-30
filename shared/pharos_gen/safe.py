"""Reads and writes files of a repository that is not trusted: never through a link, never over something that exists."""
import os
import stat
from pathlib import Path

GENERATED_NAMES = ("requirements.txt", "Dockerfile", "Makefile", ".dockerignore")
MAX_READ_BYTES = 1_000_000


class UnsafeSource(ValueError):
    """A repository holds a link or a special file where the generator needs an ordinary file."""


def present(path: Path) -> bool:
    """Return whether anything, even a broken link, sits at the path."""
    return os.path.lexists(path)


def read_if_present(source: Path, path: Path) -> str | None:
    """Return the text of an ordinary file below source, or None when it is missing or is a folder.

    A link anywhere in the path, a hard link, a pipe or a device raises UnsafeSource, and nothing is opened before its type is known.
    """
    relative = path.relative_to(source)
    current = source
    for part in relative.parts[:-1]:
        current = current / part
        info = _lstat(current)
        if info is None or not stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode):
            return None
        if stat.S_ISLNK(info.st_mode):
            raise UnsafeSource(f"The repository has a link in place of a folder ({current.relative_to(source)}). Remove the link and deploy again.")
    info = _lstat(path)
    if info is None or stat.S_ISDIR(info.st_mode):
        return None
    if stat.S_ISLNK(info.st_mode):
        raise UnsafeSource(f"The repository has a link in place of a file ({relative}). Remove the link and deploy again.")
    if not stat.S_ISREG(info.st_mode):
        raise UnsafeSource(f"The repository has a special file in place of a file ({relative}), which cannot be read.")
    if info.st_nlink > 1:
        raise UnsafeSource(f"The repository has a hard link in place of a file ({relative}). Replace it with a copy and deploy again.")
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise UnsafeSource(f"Could not read {relative}: it is not an ordinary file.") from None
    with os.fdopen(descriptor, "rb") as handle:
        opened = os.fstat(handle.fileno())
        if not stat.S_ISREG(opened.st_mode) or opened.st_nlink > 1:
            raise UnsafeSource(f"The repository has a special file in place of a file ({relative}), which cannot be read.")
        return handle.read(MAX_READ_BYTES).decode(errors="replace")


def _lstat(path: Path) -> os.stat_result | None:
    """Return the status of a path without following a link, or None when it does not exist."""
    try:
        return path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None


def write_new_file(folder: Path, name: str, data: bytes) -> None:
    """Create one plain-named file as a brand new regular file: never through a link, never over something that exists."""
    if not name or name in (".", "..") or name != Path(name).name:
        raise ValueError(f"Cannot write a file called {name!r}: only plain file names are allowed.")
    try:
        descriptor = os.open(folder / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    except OSError:
        raise ValueError(f"Could not add {name}: the repository already has something with that name that is not an ordinary file.") from None
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(data)


def write_missing_files(folder: Path, files: dict[str, str]) -> list[str]:
    """Write the generated files that are not there yet and return their names; any name other than the three generated ones is refused first."""
    for name in files:
        if name not in GENERATED_NAMES:
            raise ValueError(f"The generator does not write a file called {name}.")
    for name, text in files.items():
        write_new_file(folder, name, text.encode())
    return list(files)
