"""Best-effort, append-only operational logging. Never a recovery source.

The logging file is not validated or read when a search starts/resumes: even a
truncated/malformed previous record is irrelevant to search correctness.
"""
from __future__ import annotations
from contextlib import suppress
import json
from pathlib import Path
import socket
import sys
from datetime import datetime, timezone
from uuid import uuid4


class RunLog:
    def __init__(self, directory, owner_tag, identity, owned, device_id=''):
        self.session = uuid4().hex
        self.scope = 'FULL' if identity['shards'] == 1 else 'SHARDED'
        try:
            self.device = device_id or socket.gethostname()
        except OSError:
            self.device = device_id or 'unknown-device'
        self.metadata = {
            'scope': self.scope, 'shard_count': identity['shards'],
            'owned_shards': owned, 'device': self.device,
            'owner_tag': owner_tag, 'session_id': self.session,
        }
        self.path = Path(directory) / ((owner_tag or 'run') + '.log')
        self.console = sys.stdout
        self._file = None
        self._warned = False
        self._samples_started = set()
        self._samples_failed = set()
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # Append: never truncate or read existing bytes, including broken log lines.
            self._file = self.path.open('a', encoding='utf-8', buffering=1)
            # Start every process session at a new record boundary even when
            # an interrupted previous write left a truncated final line.
            self._file.write('\n')
            self._file.flush()
        except Exception as err:
            self._file_failed(err)

    def _console(self, message):
        with suppress(Exception):  # Logging failures must not abort the search.
            print(message, file=self.console, flush=True)

    def _file_failed(self, error):
        self.close()
        if not self._warned:
            self._warned = True
            self._console(f'LOG_WARNING file logging unavailable ({type(error).__name__}); computation continues')

    def emit(self, event, message, *, stats=None, depths=None, **fields):
        """A complete single-line event. Logging failures cannot abort computation."""
        self._console(message)
        stamp = datetime.now(timezone.utc).isoformat(timespec='seconds')
        if event in ('START', 'RESUME'):
            self._write_sample('stats', stamp, event=event, session_id=self.session)
        elif stats is not None:
            self._write_sample('stats', stamp, **stats)
            self._write_sample('depth', stamp, session_id=self.session, depths=depths)
        if self._file is None:
            return
        try:
            metadata = {} if event in ('PROGRESS', 'CHECKPOINT') else self.metadata
            record = {'time_utc': stamp, 'event': event, **metadata, **fields}
            self._file.write(json.dumps(record, ensure_ascii=False, separators=(',', ':'), default=str) + '\n')
            self._file.flush()  # No fsync: logs do not carry durable search state.
        except Exception as error:
            self._file_failed(error)

    def _write_sample(self, name, stamp, **fields):
        if name in self._samples_failed:
            return
        try:
            with self.path.with_suffix(f'.{name}.log').open('a', encoding='utf-8') as output:
                if name not in self._samples_started:
                    output.write('\n')  # Separate sessions even after a truncated write.
                    self._samples_started.add(name)
                output.write(json.dumps({'time_utc': stamp, **fields}, separators=(',', ':')) + '\n')
        except OSError as error:
            self._samples_failed.add(name)
            self._console(f'LOG_WARNING {name} logging unavailable ({type(error).__name__})')

    def close(self):
        if self._file is not None:
            with suppress(Exception):
                self._file.close()
            self._file = None
