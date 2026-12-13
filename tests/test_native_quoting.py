import unittest
from unittest import mock

from canvas_app import native


class MacFolderPromptQuoting(unittest.TestCase):
    def test_backslash_quote_cannot_break_out_of_applescript_string(self):
        prompt = 'x\\" & (do shell script "touch /tmp/pwned") & "'
        with mock.patch.object(native.sys, 'platform', 'darwin'), \
                mock.patch.object(native.subprocess, 'run') as run:
            run.return_value = mock.Mock(returncode=0, stdout='/tmp/chosen\n', stderr='')
            native.choose_directory(prompt)
        script = run.call_args[0][0][2]
        body = script[len('POSIX path of (choose folder with prompt "'):-len('")')]
        # Every quote inside the literal is escaped by an odd run of backslashes.
        i = 0
        while i < len(body):
            if body[i] == '\\':
                i += 2
                continue
            self.assertNotEqual(body[i], '"', f'unescaped quote in {script!r}')
            i += 1


if __name__ == '__main__':
    unittest.main()
