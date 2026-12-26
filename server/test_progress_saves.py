"""The server keeps every change to the player's progress, also when a save fails.

Real files in a temporary folder. Other programs are separate processes that hold a file open.
"""
import errno
import hashlib
import itertools
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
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

    def backup(self):
        return json.loads((self.root / 'state.backup.json').read_text(encoding='utf-8'))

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

    def test_locked_unsaved_change_is_not_skipped(self):
        server.save_state({'stubs': 1})
        end = self.hold(self.path, 60)
        server.save_state({'stubs': 2})
        end()
        self.restart()
        end = self.hold(self.root / 'state.unsaved.json', 60, LOCKER)
        with self.assertRaises(server.StateUnreadable):
            server.load_state(migrate_team=False)
        end()
        self.assertEqual(server.load_state(migrate_team=False), {'stubs': 2})

    def test_recovery_waits_for_a_locked_backup(self):
        server.save_state({'stubs': 3})
        (self.root / 'state.unsaved.json').write_text('{"base": "0", "state": {"stubs": 2}}')
        self.path.write_bytes(b'')
        self.restart()
        end = self.hold(self.root / 'state.backup.json', 60, LOCKER)
        with self.assertRaises(server.StateUnreadable):
            server.load_state(migrate_team=False)
        end()
        os.utime(self.root / 'state.unsaved.json', (1, 1))
        self.assertEqual(server.load_state(migrate_team=False), {'stubs': 3})

    def test_unsaved_file_that_cannot_be_removed_is_removed_later(self):
        server.save_state({'stubs': 1})
        end = self.hold(self.path, 60)
        server.save_state({'stubs': 2})
        end()
        end = self.hold(self.root / 'state.unsaved.json', 60)
        server.save_state({'stubs': 3})
        self.assertTrue((self.root / 'state.unsaved.json').exists())
        end()
        server.progress_file.flush_all()
        self.assertFalse((self.root / 'state.unsaved.json').exists())

    def test_first_failed_save_is_short(self):
        server.save_state({'stubs': 1})
        self.hold(self.path, 60)
        started = time.monotonic()
        server.save_state({'stubs': 2})
        self.assertLess(time.monotonic() - started, 1)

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

    def test_caller_learns_that_a_change_is_only_in_memory(self):
        self.assertTrue(server.save_state({'stubs': 1}))
        with self.full():
            self.assertFalse(server.save_state({'stubs': 2}))
            with self.assertRaises(OSError):
                server.confirm_saved()
        server.confirm_saved()
        self.assertEqual(self.on_disk(), {'stubs': 2})

    def test_match_result_is_not_confirmed_while_it_is_only_in_memory(self):
        server.save_state({})
        view = {'match_id': 'm', 'outcome': 'win', 'side': 0, 'role': 'host',
                'settlement': {'status': 'agreed'}}
        with self.full():
            for attempt in range(2):
                with self.assertRaises(OSError):
                    server.h2h_record_result(view)
        self.assertFalse(server.h2h_record_result(view))    # kept already, and counted once
        self.assertEqual(self.on_disk()['h2h']['rated'], {'wins': 1})

    def test_log_on_the_full_disk_does_not_stop_a_save(self):
        def log(text):
            raise OSError(errno.ENOSPC, 'No space left on device')
        server.save_state({'stubs': 1})
        server.progress_file.log_to(log)
        self.addCleanup(server.progress_file.log_to, None)
        with self.full():
            server.save_state({'stubs': 2})
            self.assertEqual(server.load_state(migrate_team=False), {'stubs': 2})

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
                # Ended between the file and its backup, the backup is one save older. The next start cannot tell that
                # from other progress and keeps it: one file too many, nothing lost.
                spare = [p for p in self.root.iterdir() if p.name.startswith('state.backup-')]
                self.assertEqual([json.loads(p.read_text(encoding='utf-8')) for p in spare],
                                 [{'saves': 1}] if step in (-1, 2) else [])
                self.assertEqual(sorted(p.name for p in self.root.iterdir() if p not in spare),
                                 ['state.backup.json', 'state.json', 'state.previous.json'])

    def test_kill_at_any_moment(self):
        for delay in (.05, .11, .17, .23):
            with self.subTest(delay=delay):
                child = subprocess.Popen([sys.executable, '-c', ENDLESS, HERE, str(self.root)],
                                         stdout=subprocess.PIPE, text=True)
                child.stdout.readline()
                time.sleep(delay)
                child.kill()
                reported = [int(line) for line in child.stdout.read().split()]
                child.wait()
                self.assertTrue(reported, 'the server ended by itself')
                child.stdout.close()
                self.restart()
                self.assertGreaterEqual(server.load_state(migrate_team=False)['saves'], reported[-1])
                for path in self.root.iterdir():
                    path.unlink()
                self.restart()


class OtherProgressAtTheStart(ProgressCase):
    """The file was missing and an older version made a new team, or an older copy was put back: the backup may hold all
    the progress, and a start must not replace it."""
    def play(self, stubs):
        server.load_state(migrate_team=False)
        server.save_state({'stubs': stubs})
        server.progress_file.flush_all(last=True)
        self.restart()

    def copies(self):
        return {p.name: json.loads(p.read_text(encoding='utf-8')).get('stubs') for p in self.root.glob('state*.json')}

    def test_it_never_costs_the_backup(self):
        for stubs in (0, 5):
            with self.subTest(stubs=stubs):
                for item in self.root.iterdir():
                    item.unlink()
                self.play(1)
                self.play(90001)
                self.path.write_text(json.dumps({'stubs': stubs}), encoding='utf-8')
                for later in (7, 8, 9):
                    self.play(later)
                self.assertEqual(list(self.copies().values()).count(90001), 1, self.copies())

    def test_a_backup_that_cannot_be_kept_is_not_replaced(self):
        self.play(1)
        self.play(90001)
        self.path.write_text(json.dumps({'stubs': 0}), encoding='utf-8')
        real = os.replace

        def refuse(source, target):
            if os.path.basename(target).startswith('state.backup-'):
                raise OSError(28, 'No space left on device')
            real(source, target)
        with patch('os.replace', side_effect=refuse):
            server.load_state(migrate_team=False)
            server.save_state({'stubs': 7})
            self.assertEqual((self.backup(), self.on_disk()), ({'stubs': 90001}, {'stubs': 7}))
        server.progress_file.flush_all(last=True)
        self.assertEqual(self.backup(), {'stubs': 7})
        self.assertIn(90001, self.copies().values())

    def test_a_backup_compared_at_the_start_is_not_read_again(self):
        """A program that keeps it from being read would keep it from being renewed, too."""
        self.play(1)
        server.load_state(migrate_team=False)
        real, backup = open, str(self.root / 'state.backup.json')

        def refuse(name, mode='r', *args, **options):
            if str(name) == backup and 'r' in mode:
                raise PermissionError(13, 'locked')
            return real(name, mode, *args, **options)
        with patch('builtins.open', side_effect=refuse):
            server.save_state({'stubs': 7})
        self.assertEqual(self.backup(), {'stubs': 7})

    def test_an_ordinary_run_leaves_no_spare_files(self):
        for stubs in (1, 2, 3):
            self.play(stubs)
        self.assertEqual(len(self.copies()), 3, self.copies())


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


class Promises(ProgressCase):
    """What the game hears and what is kept must match, also around a failed step."""
    def failing(self, *names):
        real = os.replace

        def replace(source, target):
            if os.path.basename(target) in names:
                raise PermissionError(13, 'Permission denied')
            real(source, target)
        return patch.object(server.progress_file.os, 'replace', replace)

    def test_failed_restore_leaves_the_damaged_file_and_the_backup(self):
        server.save_state({'stubs': 7})
        self.path.write_bytes(b'{"stu')
        self.restart()
        with self.failing('state.json'):
            self.assertEqual(server.load_state(migrate_team=False), {'stubs': 7})
        self.assertEqual(self.path.read_bytes(), b'{"stu')
        self.assertEqual(self.backup(), {'stubs': 7})
        self.restart()              # The server was killed here.
        self.assertEqual(server.load_state(migrate_team=False), {'stubs': 7})
        self.assertEqual(self.on_disk(), {'stubs': 7})

    def test_error_after_a_good_save_is_no_failed_save(self):
        server.save_state({'stubs': 1})

        def log(text):
            raise ValueError('I/O operation on closed file.')
        server.progress_file.log_to(log)
        self.addCleanup(server.progress_file.log_to, None)
        with self.failing('state.backup.json'):
            self.assertTrue(server.save_state({'stubs': 2}))
        self.assertEqual(self.on_disk(), {'stubs': 2})
        self.assertTrue(server.progress_file.flush_all())
        self.assertEqual(self.backup(), {'stubs': 2})

    def test_waiting_change_survives_a_kill(self):
        server.save_state({'stubs': 1})
        with self.failing('state.json'):
            self.assertTrue(server.save_state({'stubs': 2}))
        self.restart()
        self.assertEqual(server.load_state(migrate_team=False), {'stubs': 2})

    def test_refused_change_can_be_taken_back(self):
        # For a server that answers "failed" when a change is only in memory.
        server.save_state({'stubs': 100})
        with self.failing('state.json', 'state.unsaved.json'):
            self.assertFalse(server.save_state({'stubs': 0, 'packs': 1}))
            server.progress_file.progress(server.STATE_FILE).take_back({'stubs': 100})
        server.progress_file.flush_all()
        self.assertEqual(self.on_disk(), {'stubs': 100})

    def test_readable_file_is_never_replaced(self):
        server.save_state({'stubs': 1})
        self.restart()
        self.path.write_text('{"stubs": "not a number", "cards": [-1]}')
        server.load_state(migrate_team=False)
        self.assertEqual(self.on_disk(), {'stubs': 'not a number', 'cards': [-1]})

    def test_progress_of_the_last_start_is_the_second_choice(self):
        server.save_state({'stubs': 1})
        self.restart()
        server.load_state(migrate_team=False)
        server.save_state({'stubs': 2})
        self.assertEqual(json.loads((self.root / 'state.previous.json').read_text()), {'stubs': 1})
        self.path.write_bytes(b'')
        (self.root / 'state.backup.json').write_bytes(b'')
        self.restart()
        self.assertEqual(server.load_state(migrate_team=False), {'stubs': 1})
        self.assertEqual(self.on_disk(), {'stubs': 1})

    def test_start_over_keeps_old_progress_out_of_the_way(self):
        server.save_state({'stubs': 1})
        self.restart()
        server.load_state(migrate_team=False)
        server.progress_file.start_over(str(self.path))
        self.assertEqual(server.load_state(migrate_team=False), {})
        self.restart()
        self.assertEqual(server.load_state(migrate_team=False), {})
        self.assertEqual(sorted(p.name.split('-2')[0] for p in self.root.iterdir()),
                         ['state.backup.before-reset', 'state.before-reset', 'state.previous.before-reset'])

    def previous(self):
        return json.loads((self.root / 'state.previous.json').read_text(encoding='utf-8'))

    def test_locked_copy_of_the_last_start_is_not_skipped(self):
        (self.root / 'state.previous.json').write_text('{"stubs": 5}')
        real = open

        def locked(path, *args, **kwargs):
            if str(path).endswith('state.previous.json'):
                raise PermissionError(13, 'Permission denied')
            return real(path, *args, **kwargs)
        with patch('builtins.open', locked), self.assertRaises(server.StateUnreadable):
            server.load_state(migrate_team=False)
        self.restart()
        self.assertEqual(server.load_state(migrate_team=False), {'stubs': 5})

    def test_copy_of_the_last_start_holds_what_was_used(self):
        server.save_state({'stubs': 1})
        with self.failing('state.json'):
            server.save_state({'stubs': 2})
        self.restart()
        self.assertEqual(server.load_state(migrate_team=False), {'stubs': 2})
        self.assertEqual(self.previous(), {'stubs': 2})
        server.save_state({'stubs': 3})
        self.path.write_bytes(b'')
        self.restart()
        self.assertEqual(server.load_state(migrate_team=False), {'stubs': 3})   # from the backup
        self.assertEqual(self.previous(), {'stubs': 3})

    def test_failed_reset_changes_nothing(self):
        server.save_state({'stubs': 1})
        self.restart()
        server.load_state(migrate_team=False)
        with self.failing('state.json'):
            server.save_state({'stubs': 2})
        names = ('state.json', 'state.previous.json', 'state.backup.json', 'state.unsaved.json')
        before = {name: (self.root / name).read_bytes() for name in names}
        real = os.rename
        for stuck in names:
            with self.subTest(stuck=stuck):
                def rename(source, target):
                    if os.path.basename(source) == stuck:
                        raise PermissionError(13, 'Permission denied')
                    real(source, target)
                with patch.object(server.progress_file.os, 'rename', rename), self.assertRaises(OSError):
                    server.progress_file.start_over(str(self.path))
                self.assertEqual({p.name: p.read_bytes() for p in self.root.iterdir()}, before)
        self.restart()
        self.assertEqual(server.load_state(migrate_team=False), {'stubs': 2})

    def test_reset_cut_off_halfway_keeps_the_newest_progress(self):
        server.save_state({'stubs': 1})
        self.restart()
        server.load_state(migrate_team=False)
        with self.failing('state.json'):
            server.save_state({'stubs': 2})
        saved = {p.name: p.read_bytes() for p in self.root.iterdir()}
        real = os.rename
        for steps in range(4):
            with self.subTest(steps=steps):
                for file in self.root.iterdir():
                    file.unlink()
                for name, data in saved.items():
                    (self.root / name).write_bytes(data)
                self.restart()
                done = []

                def rename(source, target):
                    if len(done) == steps:
                        raise SystemExit    # The process ends here.
                    done.append(source)
                    real(source, target)
                with patch.object(server.progress_file.os, 'rename', rename), self.assertRaises(SystemExit):
                    server.progress_file.start_over(str(self.path))
                self.restart()
                self.assertEqual(server.load_state(migrate_team=False), {'stubs': 2})

    def test_reset_cut_off_halfway_never_brings_an_older_backup_back(self):
        real = os.rename
        good = {'state.json': '{"stubs": 2}', 'state.backup.json': '{"stubs": 1}', 'state.previous.json': '{"stubs": 0}'}
        damaged = {'state.json': '{"stu', 'state.backup.json': '{"stubs": 2}', 'state.previous.json': '{"stubs": 1}'}
        for steps, files in itertools.product(range(3), (good, damaged)):
            with self.subTest(steps=steps, files=files):
                for file in self.root.iterdir():
                    file.unlink()
                for name, data in files.items():
                    (self.root / name).write_text(data)
                self.restart()
                done = []

                def rename(source, target):
                    if len(done) == steps:
                        raise SystemExit    # The process ends here.
                    done.append(source)
                    real(source, target)
                with patch.object(server.progress_file.os, 'rename', rename), self.assertRaises(SystemExit):
                    server.progress_file.start_over(str(self.path))
                self.restart()
                self.assertEqual(server.load_state(migrate_team=False), {'stubs': 2})

    def test_repair_waits_until_other_progress_is_copied(self):
        for newer in ('state.unsaved.json', 'state.backup.json'):
            with self.subTest(newer=newer):
                for file in self.root.iterdir():
                    file.unlink()
                (self.root / 'state.unsaved.json').write_text('{"base": "other", "state": {"stubs": 2}}')
                (self.root / 'state.backup.json').write_text('{"stubs": 99}')
                for name in ('state.unsaved.json', 'state.backup.json'):
                    os.utime(self.root / name, (2, 2) if name == newer else (1, 1))
                before = {p.name: p.read_bytes() for p in self.root.iterdir()}
                self.restart()
                real = os.replace

                def replace(source, target):
                    if '-' in os.path.basename(target):
                        raise PermissionError(13, 'Permission denied')
                    real(source, target)
                with patch.object(server.progress_file.os, 'replace', replace):
                    with self.assertRaises(server.StateUnreadable):
                        server.load_state(migrate_team=False)
                self.assertEqual({p.name: p.read_bytes() for p in self.root.iterdir()}, before)
                self.restart()
                self.assertEqual(server.load_state(migrate_team=False), {'stubs': 2 if 'unsaved' in newer else 99})
                self.assertEqual(len(list(self.root.glob('state.*-2*.json'))), 1)

    def test_waiting_change_that_was_moved_away_is_written_again(self):
        server.save_state({'stubs': 1})
        with self.failing('state.json'):
            server.save_state({'stubs': 2})
            (self.root / 'state.unsaved.json').unlink()
            self.assertTrue(server.save_state({'stubs': 2}))
        self.restart()
        self.assertEqual(server.load_state(migrate_team=False), {'stubs': 2})

    def test_failed_repair_leaves_the_copies_as_they_were(self):
        server.save_state({'stubs': 1})
        original = self.path.read_bytes()
        with self.failing('state.json'):
            server.save_state({'stubs': 2})
        (self.root / 'state.backup.json').write_text('{"stubs": 0}')
        os.utime(self.root / 'state.backup.json', (1, 1))
        waiting = (self.root / 'state.unsaved.json').read_bytes()
        self.path.write_bytes(b'{"stu')
        self.restart()
        with self.failing('state.json'):
            self.assertEqual(server.load_state(migrate_team=False), {'stubs': 2})
        self.assertEqual(self.backup(), {'stubs': 0})
        self.assertEqual((self.root / 'state.unsaved.json').read_bytes(), waiting)
        self.restart()
        self.path.write_bytes(original)     # The player puts the good file back.
        self.assertEqual(server.load_state(migrate_team=False), {'stubs': 2})

    def test_change_made_during_a_failed_repair_is_kept(self):
        server.save_state({'stubs': 1})
        self.path.write_bytes(b'{"stu')
        self.restart()
        with self.failing('state.json'):
            server.load_state(migrate_team=False)
            self.assertTrue(server.save_state({'stubs': 2}))
        self.restart()
        self.assertEqual(server.load_state(migrate_team=False), {'stubs': 2})
        self.assertEqual(self.on_disk(), {'stubs': 2})

    def conflict(self):
        """A change waits, and another program writes other progress."""
        server.save_state({'stubs': 1})
        with self.failing('state.json'):
            server.save_state({'stubs': 2})
        self.path.write_text('{"stubs": 99}')

    def test_change_that_cannot_be_put_aside_is_still_on_the_disk(self):
        self.conflict()
        real = os.replace

        def replace(source, target):
            if 'unsaved-' in target:
                raise PermissionError(13, 'Permission denied')
            real(source, target)
        with patch.object(server.progress_file.os, 'replace', replace):
            self.assertFalse(server.save_state({'stubs': 3}))
        self.assertEqual(json.loads((self.root / 'state.unsaved.json').read_text())['state'], {'stubs': 3})
        self.restart()
        self.assertEqual(server.load_state(migrate_team=False), {'stubs': 99})
        self.assertEqual([json.loads(p.read_text())['state'] for p in self.root.glob('state.unsaved-*.json')],
                         [{'stubs': 3}])

    def test_taking_back_never_replaces_the_file_of_another_program(self):
        self.conflict()
        self.assertFalse(server.save_state({'stubs': 3}))
        server.progress_file.progress(server.STATE_FILE).take_back({'stubs': 2})
        self.assertEqual(self.on_disk(), {'stubs': 99})
        self.assertEqual(server.load_state(migrate_team=False), {'stubs': 99})

    def test_taking_back_to_a_waiting_change_keeps_that_change(self):
        server.save_state({'stubs': 1})
        with self.failing('state.json'):
            self.assertTrue(server.save_state({'stubs': 2}))
            with self.failing('state.json', 'state.unsaved.json'):
                self.assertFalse(server.save_state({'stubs': 3}))
                progress = server.progress_file.progress(server.STATE_FILE)
                progress.take_back({'stubs': 2})
                self.assertTrue(progress.kept())
        self.restart()
        self.assertEqual(server.load_state(migrate_team=False), {'stubs': 2})

    def test_repeated_match_result_is_recorded_if_the_first_one_is_gone(self):
        server.save_state({'stubs': 1})
        view = {'match_id': 'm', 'outcome': 'win', 'side': 0, 'role': 'host', 'settlement': {'status': 'agreed'}}
        with self.failing('state.json', 'state.unsaved.json'), self.assertRaises(OSError):
            server.h2h_record_result(view)
        self.path.write_text('{"stubs": 99}')
        server.h2h_record_result(view)
        self.assertEqual(self.on_disk()['stubs'], 99)
        self.assertEqual(self.on_disk()['h2h']['rated'], {'wins': 1})

    def test_every_refusal_starts_the_same_way(self):
        source = Path(server.progress_file.__file__).read_text(encoding='utf-8')
        for text in source.split('raise StateUnreadable(')[1:]:
            self.assertTrue(text.strip().startswith("f'The progress file {"), text[:80])

    def test_no_text_tells_a_player_to_delete_progress(self):
        # Copies set aside earlier have the same beginning and can hold the only old progress.
        for name in ('progress_file.py', 'README.md'):
            text = ' '.join(Path(server.__file__).with_name(name).read_text(encoding='utf-8').split())
            self.assertIn('move every file whose name starts with', text)
            self.assertNotRegex(text, r'(remove|delete) (every|all)\b[^.]*\b(file|starts)')

    def test_no_message_shows_the_folder(self):
        # Players share these texts, and the folder can hold their name.
        refused, lines = [], []
        server.progress_file.log_to(lines.append)
        self.addCleanup(server.progress_file.log_to, None)
        real_open, real_replace = open, os.replace

        def attempt(files, *, locked=(), stuck=()):
            self.restart()
            for file in self.root.iterdir():
                file.unlink()
            for name, data in files.items():
                (self.root / name).write_text(data)

            def opened(path, *args, **kwargs):
                if os.path.basename(str(path)) in locked:
                    raise PermissionError(13, 'Permission denied', str(path))
                return real_open(path, *args, **kwargs)

            def replaced(source, target):
                if any(part in os.path.basename(target) for part in stuck):
                    raise PermissionError(13, 'Permission denied', str(source), None, str(target))
                real_replace(source, target)
            with patch('builtins.open', opened), patch.object(server.progress_file.os, 'replace', replaced):
                with self.assertRaises(server.StateUnreadable) as caught:
                    server.progress_file.hold(str(self.path), 0)
                    server.load_state(migrate_team=False)
            refused.append(caught.exception)
        good, bad = '{"stubs": 1}', '{"stu'
        waiting = '{"base": "other", "state": {"stubs": 2}}'
        attempt({'state.json': good}, locked=['state.lock'])
        attempt({'state.json': good}, locked=['state.json'])
        attempt({'state.json': good, 'state.unsaved.json': waiting}, locked=['state.unsaved.json'])
        attempt({'state.json': bad, 'state.backup.json': good}, locked=['state.backup.json'])
        attempt({'state.json': bad, 'state.backup.json': good}, stuck=['damaged-'])
        attempt({'state.unsaved.json': waiting, 'state.backup.json': good}, stuck=['unsaved-', 'backup-'])
        attempt({'state.backup.json': bad})
        attempt({'state.json': bad})
        self.assertEqual(len({str(error) for error in refused}), 8)
        for error in refused:
            self.assertEqual(error.path, str(self.path))
        for text in [str(error) for error in refused] + lines:
            self.assertNotIn(self.root.name, text)


class TwoWriters(ProgressCase):
    """A server that is still stopping must not write over the next one."""
    def servers(self):
        make = server.progress_file.ProgressFile
        first, second = make(str(self.path)), make(str(self.path))
        first.write({'stubs': 1})
        with patch.object(server.progress_file.os, 'replace', self.held_main(os.replace)):
            self.assertTrue(first.write({'stubs': 2}))      # kept in the unsaved file
        self.assertEqual(self.on_disk(), {'stubs': 1})
        return first, second

    def held_main(self, real):
        def replace(source, target):
            if os.path.basename(target) == 'state.json':
                raise PermissionError(13, 'Permission denied')
            real(source, target)
        return replace

    def test_old_server_does_not_undo_the_new_one(self):
        first, second = self.servers()
        state = second.read()
        self.assertEqual(state, {'stubs': 2})
        second.write({'stubs': 3})
        first.flush(last=True)
        self.assertEqual(self.on_disk(), {'stubs': 3})
        self.assertEqual(self.backup(), {'stubs': 3})
        self.assertEqual([json.loads(p.read_text())['state'] for p in self.root.glob('state.unsaved-*.json')],
                         [{'stubs': 2}])

    def test_same_change_in_the_file_counts_as_saved(self):
        first, second = self.servers()
        second.read()
        self.assertTrue(first.flush())
        self.assertEqual(list(self.root.glob('state.unsaved*')), [])

    def test_edit_during_a_hold_is_not_overwritten(self):
        first, _ = self.servers()
        self.path.write_text('{"stubs": 99}')
        self.assertTrue(first.flush())
        self.assertEqual(self.on_disk(), {'stubs': 99})
        self.assertEqual(first.read(), {'stubs': 99})

    def test_newer_file_is_left_alone_when_the_waiting_change_cannot_be_put_aside(self):
        first, _ = self.servers()
        self.path.write_text('{"stubs": 99}')
        real = os.replace

        def replace(source, target):
            if 'unsaved-' in target:
                raise PermissionError(13, 'Permission denied')
            real(source, target)
        with patch.object(server.progress_file.os, 'replace', replace):
            self.assertFalse(first.flush())
        self.assertEqual(self.on_disk(), {'stubs': 99})
        self.assertTrue(first.flush())
        self.assertEqual(self.on_disk(), {'stubs': 99})

    def test_match_result_is_recorded_again_when_the_file_was_changed(self):
        server.save_state({'stubs': 1})
        with patch.object(server.progress_file.os, 'replace', self.held_main(os.replace)):
            server.save_state({'stubs': 2})
        self.path.write_text('{"stubs": 99}')
        self.assertTrue(server.h2h_record_result({'match_id': 'm', 'outcome': 'win', 'side': 0, 'role': 'host',
                                                  'settlement': {'status': 'agreed'}}))
        self.assertEqual(self.on_disk()['stubs'], 99)
        self.assertEqual(self.on_disk()['h2h']['rated'], {'wins': 1})

    def test_next_request_works_on_the_file_the_player_put_back(self):
        server.save_state({'profile': {'stubs': 500}})
        with patch.object(server.progress_file.os, 'replace', self.held_main(os.replace)):
            server.save_state({'profile': {'stubs': 200}})
        self.path.write_text('{"profile": {"stubs": 9000}}')
        self.assertTrue(server.progress_file.flush_all())
        self.assertNotIn('conquest', self.on_disk())
        server.reply_body('arena_quests.view', 'empty', '{}')   # opens the first campaign and saves it
        self.assertIn('conquest', self.on_disk())
        self.assertEqual(self.on_disk()['profile']['stubs'], 9000)

    def test_damage_during_a_hold_is_repaired(self):
        first, _ = self.servers()
        self.path.write_bytes(b'{"stu')
        self.assertTrue(first.flush())
        self.assertEqual(self.on_disk(), {'stubs': 2})


class OneServer(ProgressCase):
    """Only one server at a time may use a progress file."""
    OWNER = ('import sys, time\n'
             'sys.path.insert(0, sys.argv[1])\n'
             'import progress_file\n'
             'progress_file.hold(sys.argv[2], 0)\n'
             'print("open", flush=True)\n'
             'time.sleep(60)\n')

    def owner(self):
        child = subprocess.Popen([sys.executable, '-c', self.OWNER, HERE, str(self.path)],
                                 stdout=subprocess.PIPE, text=True)

        def end():
            child.kill()
            child.wait()
            child.stdout.close()
        self.addCleanup(end)
        self.assertEqual(child.stdout.readline().strip(), 'open')
        return end

    def test_second_server_is_refused_until_the_first_has_ended(self):
        end = self.owner()
        with self.assertRaises(server.StateUnreadable):
            server.progress_file.hold(str(self.path), .2)
        end()                       # Also a killed server lets go.
        server.progress_file.hold(str(self.path), 5)

    def test_second_server_waits_for_the_first_to_end(self):
        end = self.owner()
        timer = threading.Timer(.5, end)
        timer.start()
        self.addCleanup(timer.join)
        server.progress_file.hold(str(self.path), 10)

    def test_server_lets_go_at_its_end(self):
        server.progress_file.hold(str(self.path), 0)
        server.progress_file.let_go()
        self.owner()

    def test_other_progress_files_are_free(self):
        self.owner()
        server.progress_file.hold(str(self.root / 'other.json'), 0)

    def test_drive_without_locks_does_not_stop_the_server(self):
        module, lines = server.progress_file, []
        module.log_to(lines.append)
        self.addCleanup(module.log_to, None)
        target, name = (module.msvcrt, 'locking') if module.msvcrt else (module.fcntl, 'flock')
        with patch.object(target, name, side_effect=OSError(errno.EINVAL, 'Invalid argument')):
            module.hold(str(self.path), 10)
            module.hold(str(self.path), 10)
        self.assertEqual(len(lines), 1)
        self.assertIn('no file locks', lines[0])

    def test_refusal_by_another_server_shows_no_folder(self):
        self.owner()
        with self.assertRaises(server.StateUnreadable) as caught:
            server.progress_file.hold(str(self.path), 0)
        self.assertNotIn(self.root.name, str(caught.exception))
        self.assertEqual(caught.exception.path, str(self.path))

    def test_server_does_not_start_without_the_lock(self):
        with patch('builtins.open', side_effect=PermissionError(13, 'Permission denied')):
            with self.assertRaises(server.StateUnreadable):
                server.progress_file.hold(str(self.path), 0)
        server.progress_file.hold(str(self.path), 0)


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

    def test_missing_progress_file_is_restored_from_the_backup(self):
        server.save_state({'stubs': 50})
        self.restart()
        self.path.unlink()
        self.assertEqual(server.load_state(migrate_team=False), {'stubs': 50})
        self.assertEqual(self.on_disk(), {'stubs': 50})

    def test_removing_both_files_is_a_new_start(self):
        server.save_state({'stubs': 50})
        self.restart()
        self.path.unlink()
        (self.root / 'state.backup.json').unlink()
        self.assertEqual(server.load_state(migrate_team=False), {})

    def test_start_brings_an_old_backup_up_to_date(self):
        # The server ended between the two files of its last save.
        server.save_state({'stubs': 1})
        self.restart()
        self.path.write_text('{"stubs": 2}')
        server.load_state(migrate_team=False)
        self.assertEqual(self.backup(), {'stubs': 2})
        self.restart()
        self.path.write_bytes(b'')
        self.assertEqual(server.load_state(migrate_team=False), {'stubs': 2})

    def test_leftover_unsaved_change_never_replaces_a_newer_backup(self):
        server.save_state({'stubs': 1})
        base = hashlib.sha256(self.path.read_bytes()).hexdigest()
        self.unsaved(base, {'stubs': 2})
        time.sleep(.05)
        (self.root / 'state.backup.json').write_text('{"stubs": 3}')
        self.path.write_bytes(b'')
        self.restart()
        self.assertEqual(server.load_state(migrate_team=False), {'stubs': 3})
        self.assertEqual([json.loads(p.read_text())['state'] for p in self.root.glob('state.unsaved-*.json')],
                         [{'stubs': 2}])

    def test_unsaved_change_is_used_when_the_file_is_damaged_and_the_backup_is_older(self):
        server.save_state({'stubs': 1})
        self.unsaved(hashlib.sha256(self.path.read_bytes()).hexdigest(), {'stubs': 2})
        self.path.write_bytes(b'')
        self.restart()
        self.assertEqual(server.load_state(migrate_team=False), {'stubs': 2})
        self.assertEqual(self.on_disk(), {'stubs': 2})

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

    def test_refused_start_is_logged_without_the_folder(self):
        self.path.write_bytes(b'')
        self.path.unlink()
        self.path.mkdir()           # It exists, and cannot be read.
        lines = []
        with self.assertRaises(server.StateUnreadable) as refused:
            server.load_state(migrate_team=False)
        with self.assertRaises(SystemExit) as end:
            server.refuse_start(lines.append, refused.exception)
        self.assertNotIn(self.root.name, str(end.exception.code))
        self.assertIn('state.json', lines[0])
        self.assertNotIn(self.root.name, lines[0])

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
