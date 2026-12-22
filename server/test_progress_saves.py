"""The server keeps every change to the player's progress, also when a save fails.

Real files in a temporary folder. Other programs are separate processes that hold a file open.
"""
import errno
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import olserver as server

HERE = os.path.dirname(os.path.abspath(server.__file__))
# Holds a file open the way most programs do on Windows: it cannot be replaced or deleted meanwhile.
HOLDER = ('import sys, time\n'
          'file = open(sys.argv[1], "rb")\n'
          'print("open", flush=True)\n'
          'time.sleep(float(sys.argv[2]))\n')
# Holds a file so that other programs cannot even read it.
LOCKER = ('import ctypes, sys, time\n'
          'create = ctypes.windll.kernel32.CreateFileW\n'
          'create.restype = ctypes.c_void_p\n'
          'handle = create(sys.argv[1], 0xC0000000, 0, None, 3, 0, None)\n'
          'assert handle != ctypes.c_void_p(-1).value\n'
          'print("open", flush=True)\n'
          'time.sleep(float(sys.argv[2]))\n')
# A server process that saves, and ends without warning at one step of a save.
SAVER = '''
import os, sys
sys.path.insert(0, sys.argv[1])
sys.argv, folder, step = sys.argv[:1], sys.argv[2], int(sys.argv[3])
import olserver as server
server.STATE_FILE = os.path.join(folder, 'state.json')
server.save_state({'saves': 1})
real, calls = os.replace, [0]
def replace(source, target):
    calls[0] += 1
    if calls[0] == abs(step) and step > 0:
        os._exit(9)
    real(source, target)
    if calls[0] == abs(step) and step < 0:
        os._exit(9)
os.replace = replace
server.save_state({'saves': 2})
os._exit(8)
'''
ENDLESS = '''
import os, sys
sys.path.insert(0, sys.argv[1])
sys.argv, folder = sys.argv[:1], sys.argv[2]
import olserver as server
server.STATE_FILE = os.path.join(folder, 'state.json')
number = 0
while True:
    number += 1
    server.save_state({'saves': number, 'padding': 'x' * 100000})
    print(number, flush=True)
'''


class ProgressCase(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        self.path = self.root / 'state.json'
        patcher = patch.object(server, 'STATE_FILE', str(self.path))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.restart()

    def on_disk(self):
        return json.loads(self.path.read_text(encoding='utf-8'))

    def restart(self):
        """Forget everything a running server keeps in memory."""
        if hasattr(server, 'progress_file'):
            server.progress_file.forget()

    def hold(self, path, seconds, program=HOLDER):
        holder = subprocess.Popen([sys.executable, '-c', program, str(path), str(seconds)],
                                  stdout=subprocess.PIPE, text=True)
        self.assertEqual(holder.stdout.readline().strip(), 'open')

        def end():
            holder.kill()
            holder.wait()
            holder.stdout.close()
        self.addCleanup(end)
        return end


@unittest.skipUnless(sys.platform == 'win32', 'an open file can be replaced on other systems')
class HeldByAnotherProgram(ProgressCase):
    def test_short_hold_is_waited_out(self):
        server.save_state({'stubs': 1})
        self.hold(self.path, .12)
        server.save_state({'stubs': 2})
        self.assertEqual(self.on_disk(), {'stubs': 2})

    def test_long_hold_keeps_the_change_and_the_next_save_writes_it(self):
        server.save_state({'stubs': 1})
        end = self.hold(self.path, 60)
        state = server.load_state(migrate_team=False)
        state['stubs'] = 2
        server.save_state(state)
        self.assertEqual(self.on_disk(), {'stubs': 1})
        # The next request must build on the change that is not in the file yet.
        state = server.load_state(migrate_team=False)
        self.assertEqual(state, {'stubs': 2})
        end()
        state['cards'] = ['a']
        server.save_state(state)
        self.assertEqual(self.on_disk(), {'stubs': 2, 'cards': ['a']})

    def test_long_hold_is_written_when_the_file_is_free_again(self):
        server.save_state({'stubs': 1})
        end = self.hold(self.path, 60)
        server.save_state({'stubs': 2})
        self.assertFalse(server.progress_file.flush_all())
        end()
        self.assertTrue(server.progress_file.flush_all())
        self.assertEqual(self.on_disk(), {'stubs': 2})
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ['state.backup.json', 'state.json'])

    def test_hold_that_outlasts_the_server_is_picked_up_at_the_next_start(self):
        server.save_state({'stubs': 1})
        end = self.hold(self.path, 60)
        server.save_state({'stubs': 2})
        self.assertFalse(server.progress_file.flush_all(wait=.3))
        self.restart()
        end()
        self.assertEqual(server.load_state(migrate_team=False), {'stubs': 2})
        self.assertEqual(self.on_disk(), {'stubs': 2})

    def test_locked_file_does_not_stop_a_running_server(self):
        server.save_state({'stubs': 1})
        end = self.hold(self.path, 60, LOCKER)
        with self.assertRaises(OSError):
            self.path.read_bytes()
        server.load_state(migrate_team=False)
        started = time.monotonic()
        for number in range(20):
            self.assertEqual(server.load_state(migrate_team=False), {'stubs': 1})
        self.assertLess(time.monotonic() - started, 1)
        for number in range(3):
            state = server.load_state(migrate_team=False)
            state['stubs'] += 1
            server.save_state(state)
        self.assertEqual(server.load_state(migrate_team=False), {'stubs': 4})
        end()
        self.assertTrue(server.progress_file.flush_all())
        self.assertEqual(self.on_disk(), {'stubs': 4})

    def test_locked_file_still_stops_a_start(self):
        server.save_state({'stubs': 1})
        self.restart()
        self.hold(self.path, 60, LOCKER)
        with self.assertRaises(server.StateUnreadable):
            server.load_state(migrate_team=False)

    def test_failing_saves_do_not_stall_the_server(self):
        server.save_state({'stubs': 1})
        self.hold(self.path, 60)
        server.save_state({'stubs': 2})
        started = time.monotonic()
        for number in range(20):
            server.save_state({'stubs': number})
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(server.load_state(migrate_team=False), {'stubs': 19})

    def test_held_backup_does_not_stop_a_save(self):
        server.save_state({'stubs': 1})
        end = self.hold(self.root / 'state.backup.json', 60)
        server.save_state({'stubs': 2})
        self.assertEqual(self.on_disk(), {'stubs': 2})
        end()
        server.progress_file.flush_all()
        self.assertEqual(json.loads((self.root / 'state.backup.json').read_text()), {'stubs': 2})


class FullDisk(ProgressCase):
    def full(self):
        """Every write to this folder runs out of space part of the way, and the file stays short."""
        real_open = open
        case = self

        class Short:
            def __init__(self, file):
                self.file = file

            def __enter__(self):
                return self

            def __exit__(self, *error):
                self.file.close()

            def write(self, data):
                self.file.write(data[:3])
                raise OSError(errno.ENOSPC, 'No space left on device')

            def __getattr__(self, name):
                return getattr(self.file, name)

        def opener(path, mode='r', *args, **kwargs):
            file = real_open(path, mode, *args, **kwargs)
            return Short(file) if 'w' in mode and str(path).startswith(str(case.root)) else file
        return patch('builtins.open', opener)

    def test_change_survives_a_full_disk(self):
        server.save_state({'stubs': 1})
        with self.full():
            server.save_state({'stubs': 2})
            self.assertEqual(server.load_state(migrate_team=False), {'stubs': 2})
            self.assertEqual(self.on_disk(), {'stubs': 1})
            # The short files are removed, so they do not use the space that is left.
            self.assertEqual(sorted(p.name for p in self.root.iterdir()), ['state.backup.json', 'state.json'])
        self.assertTrue(server.progress_file.flush_all())
        self.assertEqual(self.on_disk(), {'stubs': 2})

    def test_first_save_on_a_full_disk(self):
        with self.full():
            server.save_state({'stubs': 5})
            self.assertEqual(server.load_state(migrate_team=False), {'stubs': 5})
        server.save_state(server.load_state(migrate_team=False))
        self.assertEqual(self.on_disk(), {'stubs': 5})


class EndedDuringASave(ProgressCase):
    def saver(self, step):
        return subprocess.run([sys.executable, '-c', SAVER, HERE, str(self.root), str(step)],
                              capture_output=True, text=True, timeout=60)

    def test_each_step_leaves_whole_progress(self):
        # Steps of the second save: 1 swaps the progress file in, 2 swaps the backup in.
        for step, expected in ((1, 1), (-1, 2), (2, 2), (-2, 2)):
            with self.subTest(step=step):
                for item in self.root.iterdir():
                    item.unlink()
                ended = self.saver(step)
                self.assertEqual(ended.returncode, 9, ended.stderr)
                self.restart()
                self.assertEqual(server.load_state(migrate_team=False), {'saves': expected})
                server.save_state({'saves': 3})
                self.assertEqual(sorted(p.name for p in self.root.iterdir()),
                                 ['state.backup.json', 'state.json'])

    def test_kill_at_any_moment(self):
        for delay in (.05, .11, .17, .23):
            with self.subTest(delay=delay):
                child = subprocess.Popen([sys.executable, '-c', ENDLESS, HERE, str(self.root)],
                                         stdout=subprocess.PIPE, text=True)
                child.stdout.readline()
                time.sleep(delay)
                child.kill()
                reported = [int(line) for line in child.stdout.read().split()] or [1]
                child.wait()
                child.stdout.close()
                self.restart()
                self.assertGreaterEqual(server.load_state(migrate_team=False)['saves'], reported[-1])
                self.path.unlink()
                self.restart()


class Damaged(ProgressCase):
    TEXTS = (b'', b'\0' * 64, b'{"stubs": 5', b'[1, 2]', b'\xff\xfe\x00')

    def test_backup_replaces_a_damaged_file(self):
        for text in self.TEXTS:
            with self.subTest(text=text[:12]):
                for item in self.root.iterdir():
                    item.unlink()
                self.restart()
                server.save_state({'stubs': 1})
                server.save_state({'stubs': 2})
                self.restart()
                self.path.write_bytes(text)
                self.assertEqual(server.load_state(migrate_team=False), {'stubs': 2})
                self.assertEqual(self.on_disk(), {'stubs': 2})
                kept = list(self.root.glob('state.damaged-*.json'))
                self.assertEqual([p.read_bytes() for p in kept], [text])

    def test_damaged_file_and_damaged_backup_are_left_alone(self):
        server.save_state({'stubs': 1})
        self.restart()
        backup = self.root / 'state.backup.json'
        self.path.write_bytes(b'{"stubs"')
        backup.write_bytes(b'\0\0')
        with self.assertRaises(server.StateUnreadable):
            server.load_state(migrate_team=False)
        self.assertEqual((self.path.read_bytes(), backup.read_bytes()), (b'{"stubs"', b'\0\0'))

    def test_damaged_file_stays_when_its_copy_cannot_be_kept(self):
        server.save_state({'stubs': 1})
        self.restart()
        self.path.write_bytes(b'{"stubs"')
        with FullDisk.full(self):
            with self.assertRaises(server.StateUnreadable):
                server.load_state(migrate_team=False)
        self.assertEqual(self.path.read_bytes(), b'{"stubs"')

    def test_byte_order_mark_from_an_editor_is_not_damage(self):
        self.path.write_bytes(b'\xef\xbb\xbf{"stubs": 7}')
        self.assertEqual(server.load_state(migrate_team=False), {'stubs': 7})


class Leftovers(ProgressCase):
    def unsaved(self, base, state):
        (self.root / 'state.unsaved.json').write_text(json.dumps({'base': base, 'state': state}))

    def test_unsaved_progress_never_replaces_a_newer_file(self):
        # For example an older server version played on after the failed save, or a backup was restored.
        self.path.write_text('{"stubs": 9}')
        self.unsaved('0' * 64, {'stubs': 2})
        self.assertEqual(server.load_state(migrate_team=False), {'stubs': 9})
        self.assertEqual(self.on_disk(), {'stubs': 9})
        self.assertEqual(len(list(self.root.glob('state.unsaved-*.json'))), 1)
        self.assertFalse((self.root / 'state.unsaved.json').exists())

    def test_damaged_unsaved_file_is_ignored(self):
        self.path.write_text('{"stubs": 9}')
        (self.root / 'state.unsaved.json').write_bytes(b'\0' * 9)
        self.assertEqual(server.load_state(migrate_team=False), {'stubs': 9})

    def test_removed_progress_file_is_a_new_start_and_keeps_the_old_backup(self):
        server.save_state({'stubs': 50})
        self.restart()
        self.path.unlink()
        self.assertEqual(server.load_state(migrate_team=False), {})
        server.save_state({'stubs': 1})
        server.save_state({'stubs': 2})
        old = list(self.root.glob('state.backup-*.json'))
        self.assertEqual([json.loads(p.read_text()) for p in old], [{'stubs': 50}])

    def test_file_that_disappears_while_the_server_runs_is_written_again(self):
        # For example a virus scanner moved it away.
        server.save_state({'stubs': 50})
        self.path.unlink()
        state = server.load_state(migrate_team=False)
        self.assertEqual(state, {'stubs': 50})
        state['stubs'] += 1
        server.save_state(state)
        self.assertEqual(self.on_disk(), {'stubs': 51})

    def test_edit_between_saves_is_used(self):
        server.save_state({'stubs': 1})
        self.path.write_text('{"stubs": 777}')
        self.assertEqual(server.load_state(migrate_team=False), {'stubs': 777})


class Messages(ProgressCase):
    def test_failure_and_recovery_are_logged_once(self):
        lines = []
        server.progress_file.log_to(lines.append)
        self.addCleanup(server.progress_file.log_to, None)
        server.save_state({'stubs': 1})
        with FullDisk.full(self):
            for number in range(5):
                server.save_state({'stubs': number})
        self.assertEqual(len(lines), 1, lines)
        self.assertIn('could not be saved', lines[0])
        self.assertNotIn(str(self.root), lines[0])
        server.progress_file.flush_all()
        self.assertEqual(len(lines), 2, lines)
        self.assertIn('saved again', lines[1])

    def test_failure_at_the_end_is_logged(self):
        lines = []
        server.save_state({'stubs': 1})
        with FullDisk.full(self):
            server.save_state({'stubs': 2})
            server.progress_file.log_to(lines.append)
            self.addCleanup(server.progress_file.log_to, None)
            lines.clear()
            self.assertFalse(server.progress_file.flush_all(wait=.1, last=True))
        self.assertTrue(any('LOST' in line for line in lines), lines)

    def test_state_that_cannot_be_written_as_json_changes_nothing(self):
        server.save_state({'stubs': 1})
        with self.assertRaises(TypeError):
            server.save_state({'stubs': object()})
        self.assertEqual(server.load_state(migrate_team=False), {'stubs': 1})


class CodeReload(ProgressCase):
    def test_reloaded_reply_code_sees_an_unsaved_change(self):
        server.save_state({'stubs': 1})
        reload = dict(server._reload)
        self.addCleanup(server._reload.update, reload)
        with FullDisk.full(self):
            server.save_state({'stubs': 2})
        server._reload['mtime'] = -1
        live = server.live_module()
        self.assertIsNotNone(live, server._reload['note'])
        live.STATE_FILE = str(self.path)
        self.assertEqual(live.load_state(migrate_team=False), {'stubs': 2})
        self.assertIs(live.StateUnreadable, server.StateUnreadable)


if __name__ == '__main__':
    unittest.main()
