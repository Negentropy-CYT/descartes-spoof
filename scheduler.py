"""Stream frontier batches, distribute work and checkpoint complete batches."""
from __future__ import annotations
import argparse
from collections import deque
from bisect import bisect_right
from functools import partial
import json
from math import inf
import multiprocessing as mp
import os
from operator import itemgetter
from pathlib import Path
import select
import time

import workers as base
import checkpoint
from run_log import RunLog
from merge_shards import owner_tag, parse_owned

COUNTERS = base.COUNTERS
ASSIST_SPLIT_COOLDOWN = 2.0  # seconds; avoid immediately re-splitting the same donor

# Only the Python backend materializes the entire prime table.
PYTHON_AUTO_SIEVE_LIMIT = 10_000_000
automatic_prime_cap = base.automatic_prime_cap


def resolve_caps(args):
    """Each node has a distinct square below bound, so bound+1 means unlimited."""
    def integer(value, message):
        try:
            return int(value)
        except ValueError as exc:
            raise ValueError(message) from exc

    raw_prime = str(args.prime_cap).strip().lower()
    raw_node = str(args.node_cap).strip().lower()
    auto_prime = raw_prime == 'auto'
    unlimited = raw_node in ('none', 'auto', 'unlimited')
    prime_cap = (automatic_prime_cap(args.bound) if auto_prime else
                 integer(raw_prime, 'prime-cap must be auto or a positive integer'))
    node_cap = (args.bound + 1 if unlimited else
                integer(raw_node, 'node-cap must be none or a positive integer'))

    if prime_cap < 3:
        raise ValueError('prime-cap must be >= 3')
    if node_cap < 1:
        raise ValueError('node-cap must be positive')
    if not cython_native_backend() and prime_cap > PYTHON_AUTO_SIEVE_LIMIT:
        raise ValueError(
            f'pure-Python backend would materialize a prime table through {prime_cap:,}; '
            f'safe development limit is {PYTHON_AUTO_SIEVE_LIMIT:,}. '
            'Run on Windows with the bundled Cython .pyd for full coverage, '
            'or use --prime-cap N for an explicitly capped test '
            '(which may report INCOMPLETE).'
        )
    if prime_cap >= base.PRIME_CAP_LIMIT:
        raise ValueError(
            f'prime_cap={prime_cap} exceeds the active prime iterator range '
            f'(required prime_cap < {base.PRIME_CAP_LIMIT}); cannot certify COMPLETE'
        )
    args.prime_cap = prime_cap
    args.node_cap = node_cap
    args.prime_cap_mode = 'auto' if auto_prime else 'manual'
    args.node_cap_mode = 'unlimited' if unlimited else 'manual'
    return args


def cython_native_backend():
    return base.NATIVE_BACKEND


_RANGE_START = itemgetter(0)


class CompletedRanges:
    """Completed batch IDs within the owned shards, stored as disjoint intervals."""
    def __init__(self, ranges=()):
        self.ranges = [list(r) for r in ranges]
        if any(len(r) != 2 or not all(isinstance(v, int) for v in r)
               or r[0] < 0 or r[0] > r[1] for r in self.ranges):
            raise ValueError('invalid completed ranges')
        if any(left[1] >= right[0] - 1 for left, right in zip(self.ranges, self.ranges[1:])):
            raise ValueError('noncanonical overlapping completed ranges')

    def _locate(self, number):
        """Only the last interval starting at or before number can contain it."""
        ranges = self.ranges
        at = bisect_right(ranges, number, key=_RANGE_START)
        return at, at > 0 and ranges[at - 1][1] >= number

    def contains(self, number):
        return self._locate(number)[1]

    def add(self, number):
        at, inside = self._locate(number)
        if inside:
            raise ValueError('duplicate batch completion')
        ranges = self.ranges
        left = at > 0 and ranges[at - 1][1] + 1 == number
        right = at < len(ranges) and ranges[at][0] - 1 == number
        if left and right:
            ranges[at - 1][1] = ranges[at][1]
            ranges.pop(at)
        elif left:
            ranges[at - 1][1] = number
        elif right:
            ranges[at][0] = number
        else:
            ranges.insert(at, [number, number])

    def count(self):
        return sum(end - start + 1 for start, end in self.ranges)


def make_identity(args):
    return dict(format=2, bound=str(args.bound), prime_cap=args.prime_cap,
                node_cap=str(args.node_cap), split_depth=args.split_depth,
                chunksize=args.chunksize, shards=args.shards)


def fresh_state(identity, owned):
    return {'generation': 0, 'identity': identity, 'owned': owned,
            'ranges': [], 'done_count': 0, 'counters': dict.fromkeys(COUNTERS, 0),
            'output_lines': [], 'open_records': [], 'limited': False}


def verify_state(state, identity, owned):
    if state.get('identity') != identity or state.get('owned') != owned:
        raise ValueError('checkpoint identity/ownership mismatch')
    ranges = CompletedRanges(state['ranges'])
    if ranges.count() != state['done_count'] or state['done_count'] < 0:
        raise ValueError('inconsistent checkpoint completion count')
    if any(type(state['counters'][key]) is not int or state['counters'][key] < 0 for key in COUNTERS):
        raise ValueError('invalid checkpoint counters')
    if not isinstance(state['output_lines'], list) or not isinstance(state['open_records'], list):
        raise ValueError('invalid checkpoint evidence')
    if sum(s.startswith('HIT ') for s in state['output_lines']) != state['counters']['hits']:
        raise ValueError('checkpoint HIT evidence/count mismatch')
    return ranges


def run(args):
    # Fail before --fresh clears checkpoints or a result is removed.
    base.require_flint()
    owned = parse_owned(args.owned, args.shards)
    tag = owner_tag(args.shards, owned)
    log = RunLog(args.output_dir, tag, make_identity(args), owned, args.device_id)
    try:
        return _run_search(args, owned, tag, log)
    except (KeyboardInterrupt, InterruptedError):
        log.emit('INTERRUPTED', 'INTERRUPTED: resume from last durable checkpoint; uncheckpointed work may repeat')
        raise
    except Exception as error:
        log.emit('ERROR', f'ERROR: {error}', error_type=type(error).__name__, error=str(error))
        raise
    finally:
        log.close()


class Dispatch:
    """Transient state of in-flight work. Only complete batches reach commit()."""

    def __init__(self, pool, log, timeout, commit, report_hit, hit_lines):
        self.pool = pool
        self.log = log
        self.timeout = timeout
        self.commit = commit
        self.report_hit = report_hit
        self.hit_lines = hit_lines
        self.order = {conn: i for i, conn in enumerate(pool.connections)}
        # Connection -> (original batch id, task count, start time, is fragment).
        self.pending = {}
        self.partial = {}
        self.queue = deque()
        self.reservations = {}
        self.cooldown = {}
        self.next_token = 0
        self.next_assist = inf
        self.splits = self.fragments = self.helper_nodes = 0
        self.last_split_log = 0.0

    def submit(self, batch_id, tasks, fragment=False):
        connection = self.pool.idle.popleft()
        self.pending[connection] = (batch_id, len(tasks), time.monotonic(), fragment)
        self.pool.submit(tasks, connection=connection)

    def _revoke(self, donor, delay=False):
        if donor in self.reservations:
            receiver, _ = self.reservations.pop(donor)
            self.pool.clear_request(donor)
            self.pool.idle.append(receiver)
            if delay:
                self.cooldown[donor] = time.monotonic() + self.timeout

    def assist(self):
        # Dispatch actual work before reserving an idle worker for a request.
        self.next_assist = inf
        idle = self.pool.idle
        while self.queue:
            if not idle and self.reservations:
                self._revoke(next(iter(self.reservations)))
            if not idle:
                return
            batch_id, task = self.queue.popleft()
            self.submit(batch_id, [task], fragment=True)

        now = time.monotonic()
        for donor, (_, expires) in tuple(self.reservations.items()):
            if expires <= now:
                self._revoke(donor, delay=True)

        # Oldest eligible job first. Break equal-time ties in pool order.
        if idle:
            eligible = sorted((job[2], self.order[d], d) for d, job in self.pending.items()
                              if d not in self.reservations and self.cooldown.get(d, 0) <= now)
            for _, _, donor in eligible[:len(idle)]:
                self.next_token += 1
                self.reservations[donor] = (idle.popleft(), now + self.timeout)
                self.pool.set_request(donor, self.next_token)

        deadlines = [expires for _, expires in self.reservations.values()]
        if idle:
            # All remaining donors without a reservation are cooling down.
            deadlines.extend(self.cooldown[d] for d in self.pending.keys() - self.reservations.keys())
        self.next_assist = min(deadlines, default=inf)

    def _add_partial(self, batch_id, counts, limited, lines, unresolved, replacements):
        batch = self.partial[batch_id]
        for i, value in enumerate(counts):
            batch['counts'][i] += int(value)
        batch['limited'] |= bool(limited)
        batch['lines'].extend(lines)
        batch['unresolved'].extend(unresolved)
        # Retire exactly one job and include all its replacements, even on a nested split.
        batch['outstanding'] += replacements - 1
        if batch['outstanding'] < 0:
            raise RuntimeError('negative outstanding fragment count')
        if batch['outstanding'] == 0:
            self.commit(batch_id, batch['counts'], batch['limited'],
                        batch['lines'], batch['unresolved'])
            del self.partial[batch_id]
            self.log.emit('ASSIST_END', f'ASSIST_END batch={batch_id}', batch_id=batch_id,
                          batch_nodes=batch['counts'][0], total_assist_splits=self.splits)

    def _record_split(self, connection, batch_id, remaining):
        self.queue.extend((batch_id, task) for task in remaining)
        self.splits += 1
        self.fragments += len(remaining)
        now = time.monotonic()
        self.cooldown[connection] = now + ASSIST_SPLIT_COOLDOWN
        if self.splits == 1 or now - self.last_split_log >= 15.0:
            self.log.emit('ASSIST_SPLIT',
                          f'ASSIST_SPLIT batch={batch_id} splits={self.splits} pieces={len(remaining)}',
                          batch_id=batch_id, splits=self.splits, pieces=len(remaining),
                          batch_nodes_returned=self.partial[batch_id]['counts'][0],
                          queued_fragments=len(self.queue),
                          donor_pid=self.pool.connection_processes[connection].pid)
            self.last_split_log = now

    def receive(self, connection):
        try:
            message = connection.recv()
        except (EOFError, OSError) as error:
            raise RuntimeError('worker disconnected') from error
        if isinstance(message, BaseException):
            raise message
        if not isinstance(message, tuple) or len(message) not in (2, 3):
            raise RuntimeError('invalid worker message')
        tag, payload = message[:2]
        if tag == 'HIT':
            # A live notification never releases the worker or commits a batch.
            if len(message) != 2 or connection not in self.pending:
                raise RuntimeError('unassigned HIT message')
            if (not isinstance(payload, str) or not payload.startswith('HIT ')
                    or '\n' in payload or '\r' in payload):
                raise RuntimeError('invalid HIT message')
            self.report_hit(payload, batch_id=self.pending[connection][0],
                            worker_pid=self.pool.connection_processes[connection].pid)
            return
        if tag not in ('DONE', 'YIELD') or connection not in self.pending:
            raise RuntimeError('unexpected worker message')
        batch_id, expected_size, _, fragment = self.pending.pop(connection)
        self._revoke(connection)
        self.pool.idle.append(connection)
        self.next_assist = 0  # A worker became available. A HIT never reaches here.

        if len(message) != (3 if tag == 'YIELD' else 2):
            raise RuntimeError(f'invalid {tag} message')
        if tag == 'YIELD':
            counts, limited, output, unresolved = payload
            remaining = message[2]
            if not isinstance(remaining, list) or not remaining:
                raise RuntimeError('YIELD has no remaining search')
            if len(counts) != len(COUNTERS) or limited:
                raise RuntimeError('invalid yielded accounting')
            if batch_id not in self.partial:
                self.partial[batch_id] = dict(outstanding=1, counts=[0] * len(COUNTERS),
                                              limited=False, lines=[], unresolved=[])
        else:
            remaining = ()
            counts, limited, output, batch_done, unresolved = payload
            if batch_done != expected_size or len(counts) != len(COUNTERS):
                raise RuntimeError('invalid worker result shape')

        lines = output.splitlines()
        hits = [line for line in lines if line.startswith('HIT ')]
        if len(hits) != counts[1]:
            raise RuntimeError(f'{tag} HIT evidence/count mismatch')
        self.hit_lines.update(hits)
        if fragment:
            self.helper_nodes += int(counts[0])
        if batch_id in self.partial:
            self._add_partial(batch_id, counts, limited, lines, unresolved, len(remaining))
        else:
            self.commit(batch_id, counts, limited, lines, unresolved)
        if remaining:
            self._record_split(connection, batch_id, remaining)


class SearchProgress:
    """Commit whole batches. Live samples and unfinished fragments stay outside state."""

    def __init__(self, state, ranges, log):
        self.state, self.ranges, self.log = state, ranges, log
        self.initial_nodes = self.saved_nodes = state['counters']['nodes']
        self.dirty = not state['generation']  # Allow one initial empty checkpoint.
        self.last_saved = self.last_report = self.began = time.monotonic()

    def commit(self, batch_id, counts, limited, lines, unresolved):
        state = self.state
        self.ranges.add(batch_id)
        for name, value in zip(COUNTERS, counts):
            state['counters'][name] += int(value)
        state['done_count'] += 1
        self.dirty = True
        state['output_lines'].extend(lines)
        state['open_records'].extend(str(value) for value in unresolved)
        state['limited'] |= bool(limited)
        for line in lines:
            if line.startswith(('OPEN_', 'UNRESOLVED ')):
                self.log.emit('UNRESOLVED', line, batch_id=batch_id, line=line)

    def save(self, directory, prefix):
        state = self.state
        state['ranges'] = [r.copy() for r in self.ranges.ranges]
        state['generation'] += 1
        checkpoint.save(directory, state, prefix)
        self.dirty = False
        self.saved_nodes = state['counters']['nodes']
        self.last_saved = time.monotonic()
        self.log.emit('CHECKPOINT', f'CHECKPOINT generation={state["generation"]} batches_done={state["done_count"]}',
                      generation=state['generation'], batches_done=state['done_count'],
                      counters=state['counters'])

    def report(self, now, dispatch, frontier, generated):
        self.last_report = now
        depths, worker_nodes = dispatch.pool.sample()
        observed = [d for d in depths if d is not None]
        committed = self.state['counters']['nodes']
        partial = sum(batch['counts'][0] for batch in dispatch.partial.values())
        # Stale worker totals cannot reduce the number already known to the coordinator.
        in_flight = max(0, self.initial_nodes + worker_nodes - committed - partial)
        parts = dict(checkpointed=self.saved_nodes, completed_unsaved=committed - self.saved_nodes,
                     frontier=frontier, returned_fragments=partial, in_flight=in_flight)
        nodes, hits = sum(parts.values()), len(dispatch.hit_lines)
        done = self.state['done_count']
        # Count each original batch once, even if all its fragments are queued.
        pending = dispatch.partial.keys() | {job[0] for job in dispatch.pending.values()}
        created = done + len(pending)
        elapsed = round(now - self.began, 3)
        self.log.write_depths(depths)
        self.log.emit('PROGRESS',
                      f'PROGRESS nodes={nodes} hits={hits} batches_done={done} '
                      f'batches_created={created} elapsed_seconds={elapsed}',
                      depth=[min(observed), max(observed)] if observed else None,
                      nodes=nodes, node_breakdown=parts, hits=hits, batches_done=done,
                      batches_created=created, global_batches_created=generated,
                      pending_batches=len(pending), active_fragments=len(dispatch.pending),
                      queued_fragments=len(dispatch.queue), idle_workers=len(depths) - len(dispatch.pending),
                      assisted_batches=len(dispatch.partial), assist_splits=dispatch.splits,
                      assist_fragments=dispatch.fragments, assist_nodes=dispatch.helper_nodes,
                      elapsed_seconds=elapsed)


def _run_search(args, owned, owner_tag, log):
    owned_set = set(owned)
    owns_frontier = 0 in owned_set
    identity = make_identity(args)
    checkpoint_dir = args.output_dir
    checkpoint_prefix = owner_tag + '_' if owner_tag else ''
    result_path = args.output_dir / ((owner_tag or 'result') + '.json')
    if args.fresh:
        checkpoint.clear(checkpoint_dir, checkpoint_prefix)
    state = checkpoint.load(checkpoint_dir, identity, checkpoint_prefix)
    if args.resume and state is None:
        raise ValueError('no valid matching checkpoint for --resume')
    if not args.resume and state is not None:
        raise ValueError('existing checkpoint: use --resume or --fresh')
    if state is None:
        state = fresh_state(identity, owned)
    ranges = verify_state(state, identity, owned)
    hit_lines = {line for line in state['output_lines'] if line.startswith('HIT ')}

    def report_hit(line, **fields):
        hit_lines.add(line)
        log.emit('HIT_FOUND', line, line=line, hits=len(hit_lines),
                 provisional=True, **fields)

    result_path.unlink(missing_ok=True)  # stale COMPLETE is never reused
    progress = SearchProgress(state, ranges, log)
    assist_enabled = args.assist and args.node_cap_mode == 'unlimited'
    event = 'RESUME' if args.resume else 'START'
    log.emit(event,
             f"{event} scope={log.scope} device={log.device} owned={owned}/{args.shards} "
             f"workers={args.workers} depth={args.split_depth} checkpoint={args.checkpoint_seconds}s "
             f"prime_cap={args.prime_cap} ({args.prime_cap_mode}) "
             f"node_cap={'none' if args.node_cap_mode == 'unlimited' else args.node_cap}",
             identity=identity, generation=state['generation'], resume=args.resume,
             workers=args.workers, split_depth=args.split_depth, chunksize=args.chunksize,
             checkpoint_seconds=args.checkpoint_seconds, progress_seconds=args.progress_seconds,
             checkpoint_done=state['done_count'], checkpoint_counters=state['counters'],
             prime_cap=args.prime_cap, prime_cap_mode=args.prime_cap_mode,
             node_cap_mode=args.node_cap_mode, node_cap_effective=str(args.node_cap),
             assist_enabled=assist_enabled, assist_poll=args.assist_poll, assist_mode='dfs-continuation')
    parameters = (args.bound, args.prime_cap, args.node_cap)
    base.initialize_search(*parameters)
    if assist_enabled:
        base.require_continuations(*parameters)
    generated = assigned = 0

    def periodic():
        now = time.monotonic()
        if progress.dirty and now >= progress.last_saved + args.checkpoint_seconds:
            progress.save(checkpoint_dir, checkpoint_prefix)
        if now >= progress.last_report + args.progress_seconds:
            progress.report(now, dispatch, root.nodes if owns_frontier else 0, generated)

    def collect(assist=False):
        deadline = min(dispatch.next_assist if assist else inf,
                       progress.last_saved + args.checkpoint_seconds if progress.dirty else inf,
                       progress.last_report + args.progress_seconds)
        timeout = max(0.0, min(1.0, deadline - time.monotonic()))
        ready, _, _ = select.select(pool.connections, [], [], timeout)
        for connection in ready:
            dispatch.receive(connection)
        if assist and time.monotonic() >= dispatch.next_assist:
            dispatch.assist()
        periodic()

    def check_frontier():
        # An unresolved factor can change the task order on every shard.
        if root.open_factor:
            raise RuntimeError('incomplete frontier factorization: cannot assign reliable batch IDs')

    def submit(batch):
        nonlocal generated, assigned
        check_frontier()
        seq = generated
        generated += 1
        if seq % args.shards in owned_set:
            if not ranges.contains(assigned):
                while not pool.idle:
                    collect()
                dispatch.submit(assigned, batch)
            assigned += 1  # Preserve local IDs even when replaying completed batches.
        periodic()

    context = mp.get_context(args.start_method)
    with base.WorkerPool(context, args.workers, parameters,
                         assist_poll=args.assist_poll, assist_enabled=assist_enabled, notify_hits=True) as pool:
        dispatch = Dispatch(pool, log, args.assist_timeout, progress.commit, report_hit, hit_lines)
        root = base.SplitSearch(*parameters, args.split_depth, args.chunksize, submit)
        notify = partial(report_hit, origin='frontier') if owns_frontier else None
        root.on_result = base.ResultBuffer(notify)
        root.start()
        check_frontier()  # The last prefix may produce no batch.
        root.flush()
        root_finished = not root.stopped
        if root_finished and assist_enabled:
            dispatch.assist()
        while dispatch.pending or dispatch.queue:
            collect(root_finished and assist_enabled)

    if dispatch.partial or dispatch.reservations or dispatch.pending or dispatch.queue:
        raise RuntimeError('incomplete continuation task accounting at finish')
    if root_finished and ranges.count() != assigned:
        raise RuntimeError('missing completed search batches')
    if ranges.ranges and ranges.ranges[-1][1] >= assigned:
        raise RuntimeError('checkpoint references batches outside generated frontier')
    all_counts = {name: state['counters'][name] + (getattr(root, name) if owns_frontier else 0)
                  for name in COUNTERS}
    all_lines = state['output_lines'] + (root.on_result.lines if owns_frontier else [])
    if sum(line.startswith('HIT ') for line in all_lines) != all_counts['hits']:
        raise RuntimeError('root HIT evidence/count mismatch')
    limited = bool(state['limited'] or not root_finished or all_counts['nodes'] > args.node_cap)
    complete = (not limited and assigned == state['done_count']
                and not any(all_counts[k] for k in COUNTERS[2:]))
    status = 'COMPLETE' if complete else 'INCOMPLETE'
    # A durable generation is the only trusted resume point.
    if progress.dirty:
        progress.save(checkpoint_dir, checkpoint_prefix)
    report = {'status': status, 'identity': identity, 'owned': owned,
              'batches_total': generated, 'local_batches': assigned,
              'counters': all_counts, 'output_lines': all_lines,
              'open_records': state['open_records'] + ([str(x) for x in root.unresolved] if owns_frontier else []),
              'limited': limited,
              'elapsed_seconds': round(time.monotonic() - progress.began, 3),
              'backend': base.BACKEND_NAME,
              'assist': {'splits': dispatch.splits, 'fragments': dispatch.fragments,
                         'helper_nodes': dispatch.helper_nodes}}
    args.output_dir.mkdir(parents=True, exist_ok=True)
    temporary = result_path.with_suffix('.json.tmp')
    temporary.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    os.replace(temporary, result_path)
    log.emit('FINISH', f"{status} nodes={all_counts['nodes']} hits={all_counts['hits']} "
             f"open_factor={all_counts['open_factor']} open_branch={all_counts['open_branch']} "
             f"open_candidates={all_counts['open_candidates']} completed_batches={assigned} "
             f'all_batches={generated} elapsed={report["elapsed_seconds"]}s',
             status=status, counters=all_counts, completed_batches=assigned,
             all_batches=generated, elapsed_seconds=report['elapsed_seconds'],
             assist_splits=dispatch.splits, assist_fragments=dispatch.fragments,
             assist_nodes=dispatch.helper_nodes,
             result_file=str(result_path))
    return 0 if status == 'COMPLETE' else 2


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bound', type=int, default=base.DEFAULT_BOUND)
    parser.add_argument('--prime-cap', default='auto', help='auto (default) or integer; manual cap may leave open branches')
    parser.add_argument('--node-cap', default='none', help='none (default) or positive integer for test limits')
    parser.add_argument('--workers', type=int, default=base.default_workers())
    parser.add_argument('--split-depth', type=int, default=4)
    parser.add_argument('--chunksize', type=int, default=16)
    parser.add_argument('--no-assist', action='store_true',
                        help='disable dynamic load balancing through DFS continuation splitting')
    parser.add_argument('--assist-poll', type=int, default=1024,
                        help='candidate or child boundaries between yield polls (default 1024)')
    parser.add_argument('--assist-timeout', type=float, default=30.0,
                        help='seconds before reassigning an unanswered work-splitting request')
    parser.add_argument('--start-method', choices=mp.get_all_start_methods(), default='spawn' if os.name == 'nt' else 'forkserver')
    parser.add_argument('--shards', type=int, default=1)
    parser.add_argument('--owned', default='', help='e.g. 0:1, 0-1 or 0,2; empty means all')
    parser.add_argument('--checkpoint-seconds', type=int, default=900)
    parser.add_argument('--output-dir', type=Path, help='directory for logs, results and checkpoints')
    parser.add_argument('--device-id', default='', help='optional device label (default: hostname)')
    parser.add_argument('--progress-seconds', type=float, default=30.0, help='console/file progress interval')
    exclusive = parser.add_mutually_exclusive_group()
    exclusive.add_argument('--resume', action='store_true')
    exclusive.add_argument('--fresh', action='store_true')
    args = parser.parse_args()
    args.assist = not args.no_assist
    if args.bound < 2:
        parser.error('bound must be at least 2')
    if min(args.workers, args.split_depth, args.chunksize, args.shards, args.checkpoint_seconds) < 1:
        parser.error('workers, split-depth, chunksize, shards and checkpoint-seconds must be positive')
    if args.progress_seconds <= 0 or not 1 <= args.assist_poll <= 0xffffffff or args.assist_timeout <= 0:
        parser.error('invalid progress/assist parameters')
    if args.output_dir is None:
        digits = str(args.bound)
        label = '1e' + str(len(digits) - 1) if digits[0] == '1' and set(digits[1:]) == {'0'} else digits
        args.output_dir = Path('log') / label
    try:
        resolve_caps(args)
    except ValueError as error:
        parser.error(str(error))
    if os.name == 'nt' and args.workers > 512:
        parser.error('Windows supports at most 512 workers')
    try:
        return run(args)
    except (KeyboardInterrupt, InterruptedError):
        print('INTERRUPTED: no partially committed state saved; resume from last checkpoint', flush=True)
        return 130
    except (OSError, ValueError, RuntimeError) as error:
        print(f'ERROR: {error}', flush=True)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
