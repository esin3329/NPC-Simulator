"""Pack the Unity runtime package directory as an npm-style tarball, deterministically.

The tarball is built when it is first requested, from whatever directory it is given, so no
build step has to keep a binary in step with the sources.
"""

import gzip
import io
import json
import re
import tarfile
from pathlib import Path


PACKAGE_NAME = "com.npcsim.runtime"
# npm leaves these out of a package. Unity's .meta files must stay: without them Unity ignores
# the assets of an installed package.
_EXCLUDED_NAMES = {".git", "node_modules", ".DS_Store", "Thumbs.db", ".npmrc", "__pycache__"}
# The fixed modification time npm itself uses.
_MTIME = 499162500
_VERSION_RE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.-]+)?")
_MAX_PACKAGE_BYTES = 20 * 1024 * 1024


class RuntimePackageError(Exception):
    """The runtime package is missing or is not what it claims to be."""


def _package_files(directory: Path) -> list[tuple[str, Path]]:
    files = []
    for path in directory.rglob("*"):
        relative = path.relative_to(directory)
        if any(part in _EXCLUDED_NAMES for part in relative.parts) or path.suffix == ".tgz":
            continue
        # A link could pull in files from outside the package.
        if path.is_symlink() or not path.is_file():
            continue
        if not path.resolve().is_relative_to(directory.resolve()):
            continue
        files.append((relative.as_posix(), path))
    return sorted(files)


def build_runtime_tarball(directory: Path) -> tuple[str, str, bytes]:
    """Return (version, file name, bytes) for the package in `directory`."""
    directory = Path(directory)
    try:
        manifest = json.loads((directory / "package.json").read_text(encoding="utf-8-sig"))
        name, version = manifest["name"], manifest["version"]
    except (OSError, UnicodeDecodeError, ValueError, KeyError, TypeError) as exc:
        raise RuntimePackageError("the runtime package is not available") from exc
    if name != PACKAGE_NAME or not isinstance(version, str) or not _VERSION_RE.fullmatch(version):
        raise RuntimePackageError("package.json does not describe the expected runtime package")

    buffer = io.BytesIO()
    total = 0
    # Neither a file name nor a time goes into the gzip header, so the bytes depend only on
    # the package contents.
    with gzip.GzipFile(filename="", mode="wb", fileobj=buffer, mtime=0) as compressed:
        with tarfile.open(fileobj=compressed, mode="w", format=tarfile.USTAR_FORMAT) as archive:
            for relative, path in _package_files(directory):
                content = path.read_bytes()
                total += len(content)
                if total > _MAX_PACKAGE_BYTES:
                    raise RuntimePackageError("the runtime package is unexpectedly large")
                entry = tarfile.TarInfo(f"package/{relative}")
                entry.size = len(content)
                entry.mtime = _MTIME
                entry.mode = 0o644
                try:
                    archive.addfile(entry, io.BytesIO(content))
                except ValueError as exc:  # a path too long for the tar format
                    raise RuntimePackageError(f"cannot pack '{relative}'") from exc
    return version, f"{PACKAGE_NAME}-{version}.tgz", buffer.getvalue()
