"""One safe way to write an output file.

The data goes to a temporary file in the same folder (created exclusively, mode 0600), is flushed and fsynced, and then moves into place:
without overwrite by a hard link (which fails if the name exists, even as a symlink, dangling or not), with overwrite by os.replace (which
replaces a symlink itself, never the file it points to). A partial file is never left at the final name, and the temporary file is removed on
any error. A final path that is a symlink, is not a regular file, or has more than one hard link is refused, with a plain reason.
Only the final path component is checked: a symlinked parent folder is followed, and Windows junctions and reparse points are not detected."""
from __future__ import annotations

import errno
import os
import stat
import tempfile
from typing import Optional


def is_network_path(path: str) -> bool:
    return os.fspath(path).replace("\\", "/").startswith("//")


def preflight(path: str, overwrite: bool = False) -> Optional[str]:
    """None when path can be written, else the reason it cannot (checked before a slow run, and again at write time)."""
    if is_network_path(path):
        return "is a network path (use a local path)"
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as e:
        return e.strerror or "cannot be checked"
    if stat.S_ISLNK(st.st_mode):
        return "is a symbolic link (not written through, even with --overwrite)"
    if not overwrite:
        return "already exists"
    if not stat.S_ISREG(st.st_mode):
        return "exists and is not a regular file"
    if st.st_nlink > 1:
        return "has more than one hard link, so replacing it would leave the other names pointing at the old data"
    return None


def safe_write(path: str, data: bytes, overwrite: bool = False) -> str:
    why = preflight(path, overwrite)
    if why:
        raise (FileExistsError(errno.EEXIST, f"{path} {why}") if why == "already exists" else OSError(errno.ELOOP if "symbolic" in why else errno.EINVAL, f"{path} {why}"))
    folder = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".tmp-" + os.path.basename(path)[:40] + "-")  # O_EXCL, mode 0600
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if overwrite:
            os.replace(tmp, path)
        else:
            os.link(tmp, path)  # fail safely if the destination exists or the file system cannot hard-link
            os.unlink(tmp)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path


def safe_write_text(path: str, text: str, overwrite: bool = False, bom: bool = False) -> str:
    return safe_write(path, ((b"\xef\xbb\xbf" if bom else b"") + text.encode("utf-8")), overwrite)
