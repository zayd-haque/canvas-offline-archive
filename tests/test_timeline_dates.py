import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "Canvas Module Downloader"))
from canvas_blueprint import CourseBlueprint, parse_datetime_to_iso  # noqa: E402
from canvas_app.formatting import calculate_grade_summary  # noqa: E402


class CanvasDisplayDates(unittest.TestCase):
    def test_student_view_dates_parse(self):
        self.assertTrue(parse_datetime_to_iso("Due Oct 3 at 11:59pm").endswith("-10-03T23:59:00"))
        self.assertTrue(parse_datetime_to_iso("Oct 17 at 5pm").endswith("-10-17T17:00:00"))
        self.assertEqual(parse_datetime_to_iso("Dec 1, 2025 at 9am"), "2025-12-01T09:00:00")
        self.assertIsNone(parse_datetime_to_iso("Not specified"))

    def test_timeline_sorts_by_real_due_date(self):
        bp = CourseBlueprint(course_name="X", course_url="", output_dir="/nonexistent")
        for title, due in [("HW 2", "Due Oct 10 at 11:59pm"), ("Midterm", "Oct 24 at 10am"), ("HW 1", "Due Oct 3 at 11:59pm")]:
            bp.add_assignment({"title": title, "due": due, "due_date": due, "body": "prompt text"})
        bp.compile_timeline()
        self.assertEqual([e["title"] for e in bp.timeline], ["HW 1", "HW 2", "Midterm"])
        self.assertEqual(bp.timeline[0]["details"], "prompt text")


class GradeSummary(unittest.TestCase):
    def test_ungraded_work_is_not_counted_as_zero(self):
        summary = calculate_grade_summary([
            {"group": "HW", "points": "10", "score": 9},
            {"group": "HW", "points": "10"},
            {"group": "Exams", "points": 100, "score": 87},
        ])
        self.assertEqual(summary["formatted_total"], "96.00 / 110.00")


if __name__ == "__main__":
    unittest.main()
