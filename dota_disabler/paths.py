"""Application-root and contained-filesystem path helpers."""

from __future__ import annotations

import ntpath
import os
import shutil
import sys
from pathlib import Path, PurePosixPath

from .errors import GeneratorError
from .resources import is_safe_resource_path


# Win32 file APIs reject paths longer than MAX_PATH (260 characters) unless the
# process is long-path aware *and* the machine enables LongPathsEnabled, which
# is off by default. Dota's cosmetic resource paths are long enough to cross
# that limit below a work directory extracted into a deep folder, so work
# paths use the extended-length prefix, which every Windows version accepts.
WINDOWS_MAX_PATH = 260
_EXTENDED_PREFIX = "\\\\?\\"
_EXTENDED_UNC_PREFIX = "\\\\?\\UNC\\"
_DEVICE_PREFIX = "\\\\.\\"


def source_root() -> Path:
    """Return the source checkout root that formerly contained the entry script."""

    return Path(__file__).resolve().parent.parent


def runtime_asset_root() -> Path:
    """Return PyInstaller's bundle root or the source checkout root."""

    bundled = getattr(sys, "_MEIPASS", None)
    return Path(bundled).resolve() if bundled else source_root()


def application_root() -> Path:
    """Return the directory used for user-visible work files and settings."""

    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return source_root()


def windows_extended_length_text(path: str) -> str:
    """Return an absolute Windows path string with the extended-length prefix."""

    if path.startswith((_EXTENDED_PREFIX, _DEVICE_PREFIX)):
        return path
    absolute = ntpath.abspath(path)
    if absolute.startswith((_EXTENDED_PREFIX, _DEVICE_PREFIX)):
        return absolute
    if absolute.startswith("\\\\"):
        return _EXTENDED_UNC_PREFIX + absolute[2:]
    return _EXTENDED_PREFIX + absolute


def windows_display_text(path: str) -> str:
    """Remove the extended-length prefix from a Windows path string."""

    if path.startswith(_EXTENDED_UNC_PREFIX):
        return "\\\\" + path[len(_EXTENDED_UNC_PREFIX):]
    if path.startswith(_EXTENDED_PREFIX):
        return path[len(_EXTENDED_PREFIX):]
    return path


def extended_length_path(path: Path) -> Path:
    """Return ``path`` in a form whose descendants may exceed Windows MAX_PATH.

    Other platforms have no such limit, so their paths are returned unchanged.
    """

    if os.name != "nt":
        return path
    return Path(windows_extended_length_text(os.fspath(path)))


def display_path(path: Path) -> Path:
    """Return ``path`` without the Windows extended-length prefix for messages."""

    if os.name != "nt":
        return path
    return Path(windows_display_text(os.fspath(path)))


def describe_os_error(exc: OSError) -> str:
    """Describe an OS error without its filename, keeping the Windows error code."""

    reason = exc.strerror or str(exc)
    winerror = getattr(exc, "winerror", None)
    if winerror:
        reason = f"[WinError {winerror}] {reason}"
    return reason


def copy_staged_file(source: Path, destination: Path) -> None:
    """Copy one file into a staging tree, naming both paths if Windows refuses it."""

    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
    except OSError as exc:
        reason = describe_os_error(exc)
        shown_destination = display_path(destination)
        hint = ""
        if os.name == "nt" and len(str(shown_destination)) >= WINDOWS_MAX_PATH:
            hint = (
                f" The destination path is {len(str(shown_destination))} characters long; "
                "move the tool to a shorter folder such as C:\\DCD and build again."
            )
        raise GeneratorError(
            f"Could not copy {display_path(source)} to {shown_destination}: {reason}.{hint}"
        ) from exc


def path_under(root: Path, relative_posix: str) -> Path:
    """Resolve a safe POSIX resource path below ``root`` without traversal."""

    if not is_safe_resource_path(relative_posix):
        raise ValueError(f"Unsafe relative path: {relative_posix!r}")
    root_resolved = root.resolve()
    candidate = root_resolved.joinpath(*PurePosixPath(relative_posix).parts).resolve()
    try:
        candidate.relative_to(root_resolved)
    except ValueError as exc:
        raise ValueError(f"Path escapes output root: {relative_posix!r}") from exc
    return candidate


__all__ = [
    "WINDOWS_MAX_PATH",
    "application_root",
    "copy_staged_file",
    "describe_os_error",
    "display_path",
    "extended_length_path",
    "path_under",
    "runtime_asset_root",
    "source_root",
    "windows_display_text",
    "windows_extended_length_text",
]
