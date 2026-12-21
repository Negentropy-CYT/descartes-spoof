"""Adapt kernel subtrees, pause requests and results to the worker protocol."""
from array import array
from collections import deque
from contextlib import suppress
import mmap
from multiprocessing.connection import Connection
import os
from pathlib import Path
import select
import socket
import sys

import descartes_search as core
from descartes_search import DEFAULT_BOUND, PRIME_CAP_LIMIT, automatic_prime_cap, require_flint

# Public backend information used by the coordinator at startup.
BACKEND_NAME = Path(core.__file__).name
NATIVE_BACKEND = Path(core.__file__).suffix.lower() in ('.pyd', '.so')

COUNTERS = ("nodes", "hits", "open_factor", "open_branch", "open_candidates")
_prime_file = _prime_map = _primes = None
_parameters = None
DEPTH_STRIDE = 16  # 64 bytes between worker-written 32-bit integers.


def require_continuations(bound, prime_cap, node_cap):
    probe = core.Search(bound, prime_cap, node_cap)
    if not hasattr(probe, 'visit_continuation') or not hasattr(probe, 'pause_requested'):
        raise RuntimeError('native kernel lacks DFS continuation support: rebuild with build.ps1')


def default_workers():
    if not hasattr(os, "sched_getaffinity"):
        return min(16, os.cpu_count() or 1)
    count = len(os.sched_getaffinity(0))
    try:
        quota, period = Path("/sys/fs/cgroup/cpu.max").read_text().split()
        if quota != "max":
            count = min(count, max(1, int(quota) // int(period)))
    except (OSError, ValueError):
        pass
    return max(1, count)


def prime_cache(cap):
    cap = min(cap, core.PRIME_TABLE_CAP)
    directory = Path(__file__).resolve().parent
    if directory.name == "compiled" and directory.parent.name == ".runtime":
        directory = directory.parent.parent
    directory /= ".prime_cache"
    directory.mkdir(exist_ok=True)
    path = directory / f"primes_{cap}.u32"
    if not path.exists():
        temporary = path.with_suffix(f".{os.getpid()}.tmp")
        with temporary.open("wb") as output:
            array("I", core.odd_primes(cap)).tofile(output)
        temporary.replace(path)
    return path


def attach_primes(path):
    global _prime_file, _prime_map, _primes
    _prime_file = open(path, "rb")
    _prime_map = mmap.mmap(_prime_file.fileno(), 0, access=mmap.ACCESS_READ)
    _primes = core.prime_view(memoryview(_prime_map).cast("I"))


class SplitSearch(core.FrontierSearch):
    """Batch the opaque subtrees supplied by the kernel, preserving their order."""

    def __init__(self, bound, prime_cap, node_cap, depth, chunksize, submit):
        super().__init__(bound, prime_cap, node_cap, _primes, depth, self._enqueue)
        self.chunksize = chunksize
        self.submit = submit
        self.batch = []

    def _enqueue(self, node):
        self.batch.append(node)
        if len(self.batch) == self.chunksize:
            self.flush()

    def flush(self):
        if self.batch and not self.stopped:
            batch, self.batch = self.batch, []
            self.submit(batch)


def initialize_worker(path, parameters):
    global _parameters
    attach_primes(path)
    _parameters = parameters


class ResultBuffer:
    """Retain authoritative evidence even if live notification fails."""

    def __init__(self, notify=None):
        self.lines = []
        self.notify = notify
        self.warned = False

    def __call__(self, result):
        line = core.format_result(result)
        self.lines.append(line)
        if self.notify is None or not isinstance(result, core.Hit):
            return
        try:
            self.notify(line)
        except Exception as error:
            if not self.warned:
                self.warned = True
                with suppress(Exception):
                    print(f'LOG_WARNING live HIT notification failed ({type(error).__name__}); final evidence retained',
                          file=sys.stderr, flush=True)

    def getvalue(self):
        return '\n'.join(self.lines) + '\n' if self.lines else ''


def search_batch(tasks, should_yield=None, assist_poll=1024, notify_hit=None, depth_slot=None):
    search = core.Search(*_parameters, _primes)
    if depth_slot is not None:
        search.depth_slot = depth_slot
    if should_yield is not None:
        search.pause_requested = should_yield
        search.poll_interval = assist_poll
    search.on_result = output = ResultBuffer(notify_hit)
    nodes = hits = open_factor = open_branch = open_candidates = 0
    limited = False
    rest = None
    for index, task in enumerate(tasks):
        try:
            search.visit_task(task)
        except core.SearchYield as yielded:
            rest = list(yielded.remaining)
            rest.extend(map(core.as_fragment, tasks[index+1:]))
        nodes += search.nodes
        hits += search.hits
        open_factor += search.open_factor
        open_branch += search.open_branch
        open_candidates += search.open_candidates
        if rest is not None:
            break
        limited |= search.stopped

    counts = nodes, hits, open_factor, open_branch, open_candidates  # COUNTERS order
    if rest is not None:
        return 'YIELD', (counts, limited, output.getvalue(), search.unresolved), rest
    return 'DONE', (counts, limited, output.getvalue(), len(tasks), search.unresolved)


def search_worker(sock, path, parameters, request_token, assist_poll, assist_enabled,
                  notify_hits, depths, worker_id):
    with Connection(sock.detach()) as connection:
        try:
            initialize_worker(path, parameters)
        except Exception as error:
            connection.send(error)
            return
        offset = worker_id * DEPTH_STRIDE
        slot = memoryview(depths).cast("B").cast("i")[offset:offset + 1]
        connection.send(None)

        def should_yield():
            return bool(request_token.value)

        def notify_hit(line):
            # Out-of-band progress message; the coordinator must not treat it as
            # the job result and must keep this connection in `pending`.
            connection.send(('HIT', line))

        poll = should_yield if assist_enabled else None
        notify = notify_hit if notify_hits else None
        while (message := connection.recv()) is not None:
            if not isinstance(message, tuple) or len(message) != 2 or message[0] != 'RUN':
                connection.send(RuntimeError('invalid worker job'))
                return
            try:
                result = search_batch(message[1], poll, assist_poll, notify, slot)
            except Exception as error:
                connection.send(error)
                return
            connection.send(result)


class WorkerPool:
    def __init__(self, context, workers, path, parameters, assist_poll=1024,
                 assist_enabled=True, notify_hits=False):
        self.processes = []
        self.connections = []
        self.idle = deque()
        self.request_tokens = {}
        self.connection_processes = {}
        try:
            self.depths = context.RawArray("i", workers * DEPTH_STRIDE)
            for worker_id in range(workers):
                self.depths[worker_id * DEPTH_STRIDE] = -1
                parent, child = socket.socketpair()
                with parent, child:
                    for sock in (parent, child):
                        if sock.family in (socket.AF_INET, socket.AF_INET6):
                            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    connection = Connection(parent.detach())
                    self.connections.append(connection)
                    token = context.Value('Q', 0)
                    self.request_tokens[connection] = token
                    process = context.Process(
                        target=search_worker,
                        args=(child, path, parameters, token, assist_poll,
                              assist_enabled, notify_hits, self.depths, worker_id)
                    )
                    self.processes.append(process)
                    self.connection_processes[connection] = process
                    process.start()
            waiting = set(self.connections)
            while waiting:
                for connection in select.select(waiting, [], [])[0]:
                    result = connection.recv()
                    if isinstance(result, BaseException):
                        raise result
                    waiting.remove(connection)
                    self.idle.append(connection)
        except BaseException:
            self.close(abort=True)
            raise

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, exc_traceback):
        self.close(abort=exc_type is not None or len(self.idle) != len(self.connections))

    def submit(self, batch, connection=None):
        if connection is None:
            connection = self.idle.popleft()
        connection.send(('RUN', batch))

    def set_request(self, connection, token):
        self.request_tokens[connection].value = token

    def clear_request(self, connection):
        self.set_request(connection, 0)

    def close(self, abort=False):
        error = None
        if not abort and len(self.idle) != len(self.connections):
            error = RuntimeError("Search worker results have not been collected")
            abort = True
        try:
            if not abort:
                for connection in self.connections:
                    connection.send(None)
        except OSError as failure:
            error = failure
            abort = True
        finally:
            try:
                for process in self.processes:
                    if process.pid is not None and abort and process.is_alive():
                        process.terminate()
                for process in self.processes:
                    if process.pid is not None:
                        process.join()
            finally:
                for connection in self.connections:
                    connection.close()
        if error is not None:
            raise RuntimeError("Search worker shutdown failed") from error
        if not abort and any(process.exitcode != 0 for process in self.processes):
            raise RuntimeError("Search worker exited abnormally")
