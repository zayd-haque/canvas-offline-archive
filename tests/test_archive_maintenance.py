"""Rescan and reclassify keep an archive's layout and filenames stable."""
import tests
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1] / 'Canvas Module Downloader'
if str(SOURCE) not in sys.path:
    sys.path.insert(0, str(SOURCE))
import downloader
from main import capture_output_folder, existing_archive_output, reclaim_original_name


class ArchiveMaintenanceTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "Bio 101"
        self.root.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def test_library_folder_resolves_to_capture_subfolder(self):
        inner = self.root / "Bio 101 Lectures & Resources"
        inner.mkdir()
        (self.root / "canvas_course.json").write_text("{}")
        (inner / "canvas_course.json").write_text("{}")
        (inner / ".modules_map.json").write_text("{}")
        (self.root / "Bio 101 Work").mkdir()
        self.assertEqual(existing_archive_output(self.root), str(inner.resolve()))

    def test_same_name_nested_capture_is_used(self):
        inner = self.root / "Bio 101"
        inner.mkdir()
        (inner / "canvas_course.json").write_text("{}")
        self.assertEqual(capture_output_folder(str(self.root)), str(inner))

    def test_compact_capture_and_ambiguous_layouts_stay_put(self):
        (self.root / ".modules_map.json").write_text("{}")
        (self.root / "Sub").mkdir()
        (self.root / "Sub" / ".modules_map.json").write_text("{}")
        self.assertEqual(capture_output_folder(str(self.root)), str(self.root))
        os.unlink(self.root / ".modules_map.json")
        (self.root / "Other").mkdir()
        (self.root / "Other" / ".modules_map.json").write_text("{}")
        self.assertEqual(capture_output_folder(str(self.root)), str(self.root))

    def test_refiled_copy_gets_its_original_name_back(self):
        backup = self.root / ".backup" / "notes.pdf"
        backup.parent.mkdir()
        backup.write_bytes(b"notes")
        (self.root / "notes (1).pdf").write_bytes(b"notes")
        (self.root / "notes (2).pdf").write_bytes(b"other notes")
        reclaim_original_name(str(self.root / "notes.pdf"), str(backup))
        self.assertEqual((self.root / "notes.pdf").read_bytes(), b"notes")
        self.assertFalse((self.root / "notes (1).pdf").exists())
        self.assertEqual((self.root / "notes (2).pdf").read_bytes(), b"other notes")

    def test_different_bytes_are_not_renamed(self):
        backup = self.root / ".backup" / "notes.pdf"
        backup.parent.mkdir()
        backup.write_bytes(b"old")
        (self.root / "notes (1).pdf").write_bytes(b"new")
        reclaim_original_name(str(self.root / "notes.pdf"), str(backup))
        self.assertFalse((self.root / "notes.pdf").exists())

    def test_downloads_keep_the_canvas_filename(self):
        class Response:
            status_code = 200
            url = "https://canvas.example/files/1/download"
            def __init__(self, data):
                self.data = data
                self.headers = {"Content-Disposition": 'attachment; filename="Practice Midterm.pdf"'}
            def iter_content(self, chunk_size): yield self.data
            def close(self): pass
        with patch.object(downloader, "_https_response", side_effect=[Response(b"a"), Response(b"b")]):
            first = downloader.download_file(None, "https://canvas.example/files/1", "Midterm", str(self.root))
            second = downloader.download_file(None, "https://canvas.example/files/2", "Midterm", str(self.root))
        self.assertEqual(first, "Practice Midterm.pdf")
        self.assertEqual(second, "Practice Midterm (1).pdf")


if __name__ == "__main__":
    unittest.main()
