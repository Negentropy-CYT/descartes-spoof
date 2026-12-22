"""Adapt kernel subtrees, pause requests and results to the worker protocol."""
from array import array
from collections import deque
from contextlib import suppress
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
_primes = None
_parameters = None
DEPTH_STRIDE = 16  # 64 bytes between worker-written 32-bit integers.
SAMPLE_INTERVAL = 1024  # Candidate or child boundaries between node samples.


def require_continuations(bound, prime_cap, node_cap):
    probe = core.Search(bound, prime_cap, node_cap, _primes)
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


def initialize_search(bound, prime_cap, node_cap):
    """Build one read-only prime table per process, reused across batches."""
    global _parameters, _primes
    cap = min(prime_cap, core.PRIME_TABLE_CAP)
    primes = array("I", core.odd_primes(cap))
    _primes = core.prime_view(memoryview(primes).toreadonly())
    _parameters = bound, prime_cap, node_cap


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


class WorkerProgress:
    """One writer per worker. Only the depth and published total are shared."""

    def __init__(self, context):
        self.depth = context.RawArray('i', [-1] * DEPTH_STRIDE)
        self._nodes = context.RawValue('Q', 0)
        self._lock = context.Lock()
        self._completed = 0  # Worker-local offset across both DONE and YIELD.
        self._last = 0       # Coordinator's last successful read.

    def _sync(self, total=None):
        # A missed sample must never block the search or the coordinator.
        with suppress(OSError):
            if self._lock.acquire(False):
                try:
                    if total is None:
                        self._last = self._nodes.value
                    else:
                        self._nodes.value = min(total, (1 << 64) - 1)
                finally:
                    self._lock.release()

    def publish(self, current, *, finished=False):
        self._sync(self._completed + current)
        if finished:
            self._completed += current

    def sample(self):
        self._sync()
        depth = self.depth[0]
        return (depth if depth >= 0 else None), self._last


def search_batch(tasks, should_yield=None, assist_poll=1024, notify_hit=None, progress=None):
    search = core.Search(*_parameters, _primes)
    search.on_result = output = ResultBuffer(notify_hit)
    counts = [0] * len(COUNTERS)
    if progress is not None:
        search.depth_slot = memoryview(progress.depth).cast("B").cast("i")[:1]
        period = assist_poll if should_yield is not None else SAMPLE_INTERVAL
        search.poll_interval = min(period, SAMPLE_INTERVAL)
        tick = 0

        def poll():
            # Count boundaries across tasks. Stop at the next sample or ASSIST poll.
            nonlocal tick
            tick += search.poll_interval
            sample, request = tick % SAMPLE_INTERVAL, tick % period
            if sample == 0:
                progress.publish(counts[0] + search.nodes)
            if SAMPLE_INTERVAL % period:
                search.poll_interval = min(SAMPLE_INTERVAL - sample, period - request)
            return request == 0 and should_yield is not None and should_yield()

        search.pause_requested = poll
    else:
        search.pause_requested = should_yield
        search.poll_interval = assist_poll
    limited = False
    rest = None
    for index, task in enumerate(tasks):
        try:
            search.visit_task(task)
        except core.SearchYield as yielded:
            rest = list(yielded.remaining)
            rest.extend(map(core.as_fragment, tasks[index+1:]))
        for i, name in enumerate(COUNTERS):
            counts[i] += getattr(search, name)
        if rest is not None:
            break
        limited |= search.stopped

    search.pause_requested = None  # Release the callback's reference to search.
    if progress is not None:
        progress.publish(counts[0], finished=True)
    counts = tuple(counts)
    if rest is not None:
        return 'YIELD', (counts, limited, output.getvalue(), search.unresolved), rest
    return 'DONE', (counts, limited, output.getvalue(), len(tasks), search.unresolved)


def search_worker(sock, parameters, request_token, assist_poll, assist_enabled,
                  notify_hits, progress):
    with Connection(sock.detach()) as connection:
        try:
            initialize_search(*parameters)
        except Exception as error:
            connection.send(error)
            return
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
                result = search_batch(message[1], poll, assist_poll, notify, progress)
            except Exception as error:
                connection.send(error)
                return
            connection.send(result)


class WorkerPool:
    def __init__(self, context, workers, parameters, assist_poll=1024,
                 assist_enabled=True, notify_hits=False):
        self.processes = []
        self.connections = []
        self.idle = deque()
        self.request_tokens = {}
        self.connection_processes = {}
        try:
            self.progress = [WorkerProgress(context) for _ in range(workers)]
            for progress in self.progress:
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
                        args=(child, parameters, token, assist_poll,
                              assist_enabled, notify_hits, progress)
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

    def sample(self):
        depths, nodes = zip(*(worker.sample() for worker in self.progress))
        return list(depths), sum(nodes)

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
