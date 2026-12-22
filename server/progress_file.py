# The player's progress file: one JSON object that is never lost to a failed write.
#
# Copy this file unchanged beside any server that keeps its progress in one JSON file. It uses only
# the standard library and knows nothing about a game. For a progress file named state.json:
#
#   state.json                 the progress
#   state.backup.json          the same progress, written after each good save
#   state.unsaved.json         a change that could not be put into state.json yet
#   state.damaged-<time>.json  a damaged state.json, kept when the backup took its place
#
# A save writes a new file, flushes it to the disk and swaps it in. If that fails (another program
# holds the file, the disk is full), the change stays in memory, read() returns it, and it is tried
# again by the next write(), by flush_all() while the server runs, and by flush_all(last=True) at the end.
#
# All calls must come from one thread, and only one server may use a progress file at a time.
import hashlib
import json
import os
import time

READ_TRIES = 5
READ_PAUSE = 0.05
WRITE_TRIES = 6
WRITE_PAUSE = 0.05

_files = {}
_log = None
_waiting_lines = []


class StateUnreadable(Exception):
    """The progress file exists but could not be read, and no good backup could take its place."""


def log_to(log):
    """Send messages to this function. Earlier messages are kept until there is one."""
    global _log
    _log = log
    while log is not None and _waiting_lines:
        log(_waiting_lines.pop(0))


def _say(text):
    if _log is None:
        _waiting_lines.append(text)
        del _waiting_lines[:-20]
    else:
        _log(text)


def progress(path):
    path = os.path.abspath(path)
    if path not in _files:
        _files[path] = ProgressFile(path)
    return _files[path]


def flush_all(wait=0, last=False):
    """Try again to write what is only in memory. True if nothing is left."""
    return all([item.flush(wait, last) for item in list(_files.values())])


def forget():
    """For tests: act like a newly started server."""
    _files.clear()
    _waiting_lines.clear()


def _parse(data):
    # An editor may add a byte order mark. That is not damage.
    state = json.loads(data.decode('utf-8-sig'))
    if not isinstance(state, dict):
        raise ValueError('it does not hold a progress record')
    return state


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _remove(path):
    try:
        os.unlink(path)
    except OSError:
        pass


def _in_use(error):
    return isinstance(error, PermissionError) or getattr(error, 'winerror', None) in (5, 32, 33)


def _why(error):
    """The reason without the folder: players share these messages, and a folder can hold a name."""
    return getattr(error, 'strerror', None) or str(error)


def _put(path, data, tries=1):
    """Swap a complete file in. The error, or None. The old file stays whole if this fails."""
    error = None
    for attempt in range(tries):
        if attempt:
            time.sleep(WRITE_PAUSE)
        temporary = path + '.part'
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(temporary, 'wb') as file:
                file.write(data)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, path)
            return None
        except OSError as failure:
            error = failure
            _remove(temporary)
            if not _in_use(failure):
                break
    return error


class ProgressFile:
    def __init__(self, path):
        self.path = path
        stem, self.suffix = os.path.splitext(path)
        self.stem = stem
        self.backup = stem + '.backup' + self.suffix
        self.unsaved = stem + '.unsaved' + self.suffix
        self.waiting = None         # the newest progress, while it is not in the file
        self.waiting_kept = False   # ... but is in the unsaved file
        self.backup_due = None      # progress that is in the file but not in the backup
        self.known = None           # the newest progress this server read or wrote
        self.locked = False         # the last read failed, although this server knows the progress
        self.disk = None            # what the file holds: a digest, or '' without a file
        self.started = False
        self.end_told = False

    # ------------------------------------------------------------ reading
    def read(self, tries=READ_TRIES, pause=READ_PAUSE):
        """The newest progress; {} for a first run. Raises StateUnreadable."""
        if self.waiting is not None:
            return _parse(self.waiting)
        if self.locked:
            tries = 1               # The game must not wait for every read of a locked file.
        failure = damaged = None
        for attempt in range(tries):
            if attempt:
                time.sleep(pause)
            damaged = None
            try:
                with open(self.path, 'rb') as file:
                    data = file.read()
            except FileNotFoundError:
                if self.known is not None:
                    return _parse(self.known)   # it disappeared while the server runs; the next save writes it
                data, state = None, {}
                break
            except OSError as error:
                failure = error
                continue
            try:
                state = _parse(data)
                break
            except (ValueError, RecursionError) as error:
                failure, damaged = error, data
        else:
            if damaged is None and self.known is not None:
                self.locked = True
                return _parse(self.known)       # locked for now, but this server knows what is in it
            if damaged is None:
                raise StateUnreadable(
                    f'The progress file {self.path} exists but cannot be read ({failure}). It was left '
                    'untouched. Close other programs that may be using it, then start again.')
            return self._recover(damaged, failure)
        self.disk = '' if data is None else _digest(data)
        self.known, self.locked = data, False
        if not self.started:
            state = self._start(data, state)
        return state

    def _start(self, data, state):
        """The first good read: pick up what an earlier run could not finish."""
        self.started = True
        for path in (self.path, self.backup, self.unsaved):
            _remove(path + '.part')
        found = self._read_unsaved()
        if found is not None:
            base, newer = found
            if base == self.disk:
                _say('progress: the last change of the previous run was not in the progress file; it is now used')
                self.write(newer)
                return newer
            # The file changed after that failed save, so the file is the newer one.
            self._set_aside(self.unsaved)
        if data is None:
            # Without a progress file this is a new start. Keep an older backup out of the way of the new one.
            self._set_aside(self.backup)
        return state

    def _read_unsaved(self):
        try:
            with open(self.unsaved, 'rb') as file:
                record = _parse(file.read())
            if isinstance(record.get('base'), str) and isinstance(record.get('state'), dict):
                return record['base'], record['state']
        except FileNotFoundError:
            return None
        except (OSError, ValueError, RecursionError):
            pass
        self._set_aside(self.unsaved)
        return None

    def _dated(self, path):
        stem, suffix = os.path.splitext(path)
        name = f'{stem}-{time.strftime("%Y%m%d-%H%M%S", time.gmtime())}'
        number, target = 1, name + suffix
        while os.path.exists(target):
            number += 1
            target = f'{name}-{number}{suffix}'
        return target

    def _set_aside(self, path):
        if not os.path.exists(path):
            return
        target = self._dated(path)
        try:
            os.rename(path, target)
            _say(f'progress: kept an older file as {os.path.basename(target)}')
        except OSError as error:
            _say(f'progress: {os.path.basename(path)} could not be moved out of the way ({_why(error)})')

    def _recover(self, damaged, failure):
        """The file holds no progress. Use the newest good copy, and keep the damaged file too."""
        found = self._read_unsaved()
        if found is not None:
            state = found[1]
        elif self.known is not None:
            state = _parse(self.known)
        else:
            try:
                with open(self.backup, 'rb') as file:
                    state = _parse(file.read())
            except (OSError, ValueError, RecursionError):
                raise StateUnreadable(
                    f'The progress file {self.path} is damaged ({failure}) and there is no good backup. '
                    'It was left untouched. Restore a copy of your own, then start again.') from None
        kept = self._dated(self.stem + '.damaged' + self.suffix)
        error = _put(kept, damaged)
        if error is not None:
            raise StateUnreadable(
                f'The progress file {self.path} is damaged ({failure}). A good backup exists, but the damaged '
                f'file could not be copied first ({error}). Free some disk space, then start again.')
        _say(f'progress: the progress file was damaged ({_why(failure)}). A good copy took its place; '
             f'the damaged file was kept as {os.path.basename(kept)}')
        self.started = True
        self.disk = _digest(damaged)
        self.write(state)
        return state

    # ------------------------------------------------------------ writing
    def write(self, state):
        """Save the whole progress. True if it is in the file; if not, it is kept and tried again."""
        data = json.dumps(state, indent=1).encode('utf-8')
        # While saves fail, each one gets a single try, so that the game does not wait for all of them.
        tries = WRITE_TRIES if self.waiting is None else 1
        failing = self.waiting is not None
        self.known, self.waiting, self.waiting_kept = data, data, False
        return self._store(tries, failing)

    def _store(self, tries, failing):
        data = self.waiting
        error = _put(self.path, data, tries)
        if error is None:
            self.waiting, self.waiting_kept = None, False
            self.disk, self.started = _digest(data), True
            _remove(self.unsaved)
            if failing:
                _say('progress: saved again; no change was lost')
            self._back_up(data)
            return True
        if not self.waiting_kept:
            self.waiting_kept = self._keep_unsaved(data)
        if not failing:
            _say(f'progress: a change could not be saved ({_why(error)}). It is kept and will be tried again. '
                 f'Close other programs that use {os.path.basename(self.path)}, and check for free disk space')
        return False

    def _keep_unsaved(self, data):
        if self.disk is None:
            return False            # never read, so nobody could tell later which file is newer
        record = b'{"base": "' + self.disk.encode('ascii') + b'", "state": ' + data + b'}'
        return _put(self.unsaved, record) is None

    def _back_up(self, data):
        failed_before = self.backup_due is not None
        error = _put(self.backup, data)
        self.backup_due = data if error is not None else None
        if error is not None and not failed_before:
            _say(f'progress: saved, but the backup could not be written ({_why(error)}); it will be tried again')

    def flush(self, wait=0, last=False):
        end = time.monotonic() + (0 if self.end_told else wait)
        while self.waiting is not None:
            if self._store(1, True):
                break
            if time.monotonic() >= end:
                break
            time.sleep(WRITE_PAUSE)
        if self.waiting is None and self.backup_due is not None:
            self._back_up(self.backup_due)
        if last and self.waiting is not None and not self.end_told:
            self.end_told = True
            if self.waiting_kept:
                _say(f'progress: the last change is in {os.path.basename(self.unsaved)}. The next start will use it')
            else:
                _say('progress: THE LAST CHANGE WAS LOST. It could not be written to the disk before the server ended')
        return self.waiting is None
