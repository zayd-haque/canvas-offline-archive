"""Incremental rescan: unchanged Canvas files are not downloaded or filed twice."""
import tests
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1] / 'Canvas Module Downloader'
if str(SOURCE) not in sys.path:
    sys.path.insert(0, str(SOURCE))
import archive_sync
import downloader


class Response:
    status_code = 200
    def __init__(self, data, name="notes.pdf"):
        self.data = data
        self.headers = {"Content-Disposition": f'attachment; filename="{name}"'}
        self.url = "https://canvas.example/files/1/download"
    def iter_content(self, chunk_size): yield self.data
    def close(self): pass


class IncrementalRescanTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.course = Path(self._tmp.name) / "Bio 101"
        self.output = self.course / "Bio 101 Lectures & Resources"
        self.output.mkdir(parents=True)
        self.items = [{"title": "Notes", "url": "https://canvas.example/files/1"}]
        (self.output / ".modules_map.json").write_text(json.dumps({"downloadable_items": self.items}))

    def tearDown(self):
        self._tmp.cleanup()

    def _file_into_archive(self):
        # Simulate the organizer moving staged files into a category folder.
        temp = self.output / ".temp_downloads"
        target = self.output / "Bio 101 Lecture Slides"
        target.mkdir(exist_ok=True)
        for f in temp.iterdir():
            if not f.name.startswith("."):
                f.rename(target / f.name)

    def test_second_rescan_skips_unchanged_download(self):
        with patch.object(downloader, "_https_response", return_value=Response(b"lecture 1")) as fetch:
            self.assertEqual(downloader.download_all(str(self.output), archive_root=str(self.course)), 1)
            self._file_into_archive()
            self.assertEqual(downloader.download_all(str(self.output), archive_root=str(self.course)), 0)
        self.assertEqual(fetch.call_count, 1)

    def test_deleted_file_is_downloaded_again(self):
        with patch.object(downloader, "_https_response", side_effect=[Response(b"lecture 1"), Response(b"lecture 1")]) as fetch:
            downloader.download_all(str(self.output), archive_root=str(self.course))
            # Never filed into the visible archive, so the next rescan restores it.
            downloader.download_all(str(self.output), archive_root=str(self.course))
        self.assertEqual(fetch.call_count, 2)

    def test_identical_staged_copy_is_dropped_and_new_file_kept(self):
        slides = self.output / "Bio 101 Lecture Slides"
        slides.mkdir()
        (slides / "week1.pdf").write_bytes(b"week one")
        temp = self.output / ".temp_downloads"
        temp.mkdir()
        (temp / "week1-abc.pdf").write_bytes(b"week one")
        (temp / "week2-def.pdf").write_bytes(b"week two")
        (temp / ".gradescope_info.json").write_text("{}")
        dropped = archive_sync.drop_already_archived(str(temp), str(self.course))
        self.assertEqual(dropped, ["week1-abc.pdf"])
        self.assertEqual(sorted(p.name for p in temp.iterdir()), [".gradescope_info.json", "week2-def.pdf"])

    def test_hidden_backups_do_not_count_as_archived(self):
        backup = self.course / ".reclassification-backup"
        backup.mkdir()
        (backup / "old.pdf").write_bytes(b"week one")
        temp = self.output / ".temp_downloads"
        temp.mkdir()
        (temp / "week1.pdf").write_bytes(b"week one")
        self.assertEqual(archive_sync.drop_already_archived(str(temp), str(self.course)), [])

    def test_corrupt_ledger_is_ignored(self):
        (self.output / archive_sync.LEDGER_NAME).write_text("not json")
        self.assertEqual(archive_sync.load_ledger(str(self.output)), {})


if __name__ == "__main__":
    unittest.main()
