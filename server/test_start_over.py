"""The launcher's "Start over in Diamond Dynasty": start-over --json sets the progress aside and deletes nothing."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import olserver as server

GOOD, BAD = '{"profile": {"stubs": 1}}', '{"stu'
WAITING = '{"base": "other", "state": {"profile": {"stubs": 2}}}'


class StartOverTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.path = self.root / 'state.json'
        server.progress_file.forget()
        self.addCleanup(server.progress_file.forget)
        waiting = patch.object(server.time, 'sleep')
        waiting.start()
        self.addCleanup(waiting.stop)

    def put(self, **files):
        for name, text in files.items():
            (self.root / (name.replace('_', '.') + '.json')).write_text(text)

    def contents(self):
        return {p.name: p.read_text() for p in self.root.iterdir() if p.suffix != '.lock'}

    def run_command(self):
        code, answer = server.start_over_command(str(self.path), wait=0)
        self.assertNotIn(self.root.name, json.dumps(answer))
        self.assertEqual(code, 0 if answer['ok'] else 1)
        return answer

    def test_everything_is_kept_and_the_next_start_is_new(self):
        for state in (GOOD, BAD):       # damaged progress must not stand in the way
            with self.subTest(state=state):
                for file in self.root.iterdir():
                    file.unlink()
                self.put(state=state, state_backup=GOOD, state_previous=GOOD, state_unsaved=WAITING)
                before = sorted(self.contents().values())
                answer = self.run_command()
                self.assertTrue(answer['ok'])
                self.assertFalse(answer['nothing_to_reset'])
                self.assertEqual(sorted(answer['kept']), sorted(self.contents()))
                self.assertEqual(sorted(self.contents().values()), before)
                server.progress_file.forget()
                self.assertEqual(server.progress_file.progress(str(self.path)).read(), {})

    def test_stopped_after_any_step_the_next_start_has_the_newest_progress(self):
        # The computer goes off in the middle: nothing is moved back, the files stay as they are at that moment.
        newest, older = '{"profile": {"stubs": 3}}', '{"profile": {"stubs": 1}}'
        waiting = server.progress_file._record(server.progress_file._digest(newest.encode()), b'{"profile": {"stubs": 4}}').decode()
        cases = {'healthy': (dict(state=newest, state_backup=newest, state_previous=older), 3),
                 'damaged': (dict(state=BAD, state_backup=newest, state_previous=older), 3),
                 'waiting': (dict(state=newest, state_backup=newest, state_previous=older, state_unsaved=waiting), 4)}
        real = os.rename
        for name, (files, stubs) in cases.items():
            for step in range(len(files) + 1):
                with self.subTest(case=name, step=step):
                    for file in self.root.iterdir():
                        file.unlink()
                    self.put(**files)
                    calls = []

                    def rename(source, target):
                        if len(calls) == step:
                            raise KeyboardInterrupt
                        calls.append(source)
                        real(source, target)
                    with patch.object(server.progress_file.os, 'rename', rename):
                        if step < len(files):
                            self.assertRaises(KeyboardInterrupt, self.run_command)
                        else:
                            self.assertTrue(self.run_command()['ok'])
                    for text in files.values():     # every file is still there, under one name or the other
                        self.assertIn(text, self.contents().values())
                    server.progress_file.forget()
                    found = server.progress_file.progress(str(self.path)).read()
                    self.assertEqual(found, {'profile': {'stubs': stubs}} if step < len(files) else {})

    def test_an_older_dated_backup_stays_and_brings_nothing_back(self):
        self.put(state=GOOD, state_backup=GOOD)
        dated = self.root / 'state.backup-20261226-101500.json'
        dated.write_text(GOOD)
        answer = self.run_command()
        self.assertTrue(answer['ok'])
        self.assertNotIn(dated.name, answer['kept'])
        self.assertEqual(dated.read_text(), GOOD)
        server.progress_file.forget()
        self.assertEqual(server.progress_file.progress(str(self.path)).read(), {})

    def test_without_progress_there_is_nothing_to_do(self):
        answer = self.run_command()
        self.assertTrue(answer['ok'] and answer['nothing_to_reset'])
        self.assertEqual(answer['kept'], [])

    def test_a_running_server_keeps_its_progress(self):
        self.put(state=GOOD)
        with patch.object(server.progress_file, 'hold', side_effect=server.StateUnreadable('in use')):
            answer = self.run_command()
        self.assertEqual((answer['ok'], answer['error']), (False, 'in use'))
        self.assertEqual(self.contents(), {'state.json': GOOD})

    def test_a_file_in_use_for_a_moment_is_tried_again(self):
        self.put(state=GOOD, state_backup=GOOD)
        real, calls = os.rename, []

        def rename(source, target):
            calls.append(source)
            if len(calls) < 4:
                raise PermissionError(13, 'Permission denied', source)
            real(source, target)
        with patch.object(server.progress_file.os, 'rename', rename):
            self.assertTrue(self.run_command()['ok'])

    def test_a_file_in_use_for_good_changes_nothing(self):
        self.put(state=GOOD, state_backup=GOOD)
        before, real = self.contents(), os.rename

        def rename(source, target):
            if os.path.basename(source) == 'state.json':
                raise PermissionError(13, 'Permission denied', source)
            real(source, target)
        with patch.object(server.progress_file.os, 'rename', rename):
            answer = self.run_command()
        self.assertIn('Nothing was changed', answer['error'])
        self.assertEqual(self.contents(), before)

    def test_a_reset_that_cannot_be_undone_says_so(self):
        self.put(state=GOOD, state_backup=GOOD)
        real, calls = os.rename, []

        def rename(source, target):
            calls.append(source)
            if len(calls) > 1:
                raise PermissionError(13, 'Permission denied', source)
            real(source, target)
        with patch.object(server.progress_file.os, 'rename', rename):
            answer = self.run_command()
        self.assertIn('halfway', answer['error'])
        self.assertEqual(sorted(self.contents().values()), [GOOD, GOOD])


if __name__ == '__main__':
    unittest.main()
