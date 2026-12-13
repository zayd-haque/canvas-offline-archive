import socket
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "Canvas Module Downloader"))
import sleep_helper  # noqa: E402


class NetworkCheckTargetsCapturedHost(unittest.TestCase):
    def test_probes_the_captured_canvas_host_not_a_fixed_school(self):
        with mock.patch.object(sleep_helper.socket, "create_connection") as connect:
            connect.return_value.__enter__.return_value = mock.Mock()
            self.assertTrue(sleep_helper.check_internet_connection("https://canvas.example.edu/courses/1/assignments/2"))
        connect.assert_called_once_with(("canvas.example.edu", 443), timeout=3.0)

    def test_explicit_port_is_used(self):
        with mock.patch.object(sleep_helper.socket, "create_connection") as connect:
            sleep_helper.check_internet_connection("https://127.0.0.1:8443/courses/1")
        self.assertEqual(connect.call_args[0][0], ("127.0.0.1", 8443))

    def test_unreachable_host_gives_up_instead_of_waiting_forever(self):
        with mock.patch.object(sleep_helper.socket, "create_connection", side_effect=OSError), \
                mock.patch.object(sleep_helper.time, "sleep"):
            with self.assertRaises(ConnectionError):
                sleep_helper.wait_for_network_resume("https://canvas.example.edu/x", poll_interval=0, max_wait=0)

    def test_reachable_host_does_not_pause(self):
        with mock.patch.object(sleep_helper, "check_internet_connection", return_value=True) as check:
            sleep_helper.wait_for_network_resume("https://canvas.example.edu/x")
        check.assert_called_once()


if __name__ == "__main__":
    unittest.main()
