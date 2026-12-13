# archive_sync.py
# Incremental rescans: remember which Canvas downloads are already in the
# archive so a rescan fetches only new or changed material.

import hashlib
import json
import os

from safety import contained_path, atomic_json

LEDGER_NAME = ".sync_ledger.json"
LEDGER_VERSION = 1


def file_digest(path):
    h = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(65536), b""):
            h.update(block)
    return h.hexdigest()


class ArchiveIndex:
    """Visible archive files grouped by size; hashes are computed on demand.

    Hidden folders (staging, recovery backups, caches) are never consulted, so
    a file counts as archived only while the user can still see it.
    """

    def __init__(self, root):
        self.root = root
        self._by_size = {}
        self._digests = {}
        if not root or not os.path.isdir(root):
            return
        for directory, dirs, files in os.walk(root):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for name in files:
                if name.startswith("."):
                    continue
                path = os.path.join(directory, name)
                try:
                    if os.path.islink(path) or not os.path.isfile(path):
                        continue
                    size = os.path.getsize(path)
                except OSError:
                    continue
                self._by_size.setdefault(size, []).append(path)

    def _digest(self, path):
        if path not in self._digests:
            try:
                self._digests[path] = file_digest(path)
            except OSError:
                self._digests[path] = None
        return self._digests[path]

    def find(self, size, digest):
        """Return the archived path holding these exact bytes, if any."""
        for path in self._by_size.get(size, ()):
            if self._digest(path) == digest:
                return path
        return None


def load_ledger(output_dir):
    path = contained_path(output_dir, LEDGER_NAME)
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    files = data.get("files") if isinstance(data, dict) else None
    if not isinstance(files, dict):
        return {}
    return {url: entry for url, entry in files.items()
            if isinstance(entry, dict) and isinstance(entry.get("sha256"), str)
            and isinstance(entry.get("size"), int)}


def save_ledger(output_dir, files):
    atomic_json(contained_path(output_dir, LEDGER_NAME),
                {"version": LEDGER_VERSION, "files": files})


def drop_already_archived(temp_dir, archive_root, index=None):
    """Remove staged files whose exact bytes are already in the archive.

    This keeps a rescan from filing a second copy ("notes (1).pdf") of
    material the archive already holds, including re-rendered pages.
    Returns the names that were dropped.
    """
    if not os.path.isdir(temp_dir) or not archive_root:
        return []
    index = index or ArchiveIndex(archive_root)
    dropped = []
    for name in sorted(os.listdir(temp_dir)):
        if name.startswith("."):
            continue
        path = contained_path(temp_dir, name)
        if os.path.islink(path) or not os.path.isfile(path):
            continue
        if index.find(os.path.getsize(path), file_digest(path)):
            os.unlink(path)
            dropped.append(name)
    return dropped
