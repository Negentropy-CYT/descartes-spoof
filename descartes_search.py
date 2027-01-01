#!/usr/bin/env python3
"""Exact branch search for classical Descartes numbers D < B.

Exact integer arithmetic with certified prime factorization.

Run: python3 descartes_search.py --bound 1000000000000 --prime-cap 10000
Only COMPLETE certifies full coverage. Resource limits produce INCOMPLETE.
"""

from __future__ import annotations

import argparse
import sys
from array import array
from bisect import bisect_left
from collections import namedtuple
from functools import lru_cache
from math import gcd, isqrt
from operator import attrgetter

import cython

if cython.compiled:
    from cython.cimports._primesieve import (
        primesieve_iterator,
        primesieve_init,
        primesieve_free_iterator,
        primesieve_jump_to,
        primesieve_next_prime,
        uint64_t,
    )

try:
    from flint import fmpz
except ImportError:
    fmpz = None


MR64 = (2, 325, 9375, 28178, 450775, 9780504, 1795265022)
FACTOR_TRIAL_CAP = 10000
DEFAULT_BOUND = 10**35
DEFAULT_PRIME_CAP = 400000000
DEFAULT_NODE_CAP = 10**18
# Compiled searches keep only the trial-division table; Python keeps its full table.
PRIME_TABLE_CAP = FACTOR_TRIAL_CAP if cython.compiled else 2**32 - 1
PRIME_CAP_LIMIT = 2**64 - 1 if cython.compiled else 2**32


def automatic_prime_cap(bound):
    """Bound recursive primes by the integer fifth root of bound - 1.

    With at least three remaining slots, possible(x) requires x**6 < bound.
    With two slots, d = 2*A*M - sigma(A)*(M+1) is a positive multiple of
    four and possible(x) implies d < 4*A*M/x. Thus x < A*M, and the square
    budget gives x**5 < A*M*x**4 < bound. Final primes are solved separately.
    """
    magnitude = bound - 1
    lower = 0
    upper = 1 << ((magnitude.bit_length() + 4) // 5)
    while upper - lower > 1:
        middle = (lower + upper) // 2
        if middle**5 <= magnitude:
            lower = middle
        else:
            upper = middle
    return max(3, lower)


# Result data crosses the search boundary without any logging or IPC policy.
Hit = namedtuple("Hit", "square m factors")
UnknownPrime = namedtuple("UnknownPrime", "subject p e square m")


def require_flint():
    if fmpz is None:
        raise RuntimeError("search requires python-flint (cannot import flint.fmpz)")


def primality(n):
    """Return 'prime', 'composite', or 'unknown', with proven prime results."""
    if n < 2:
        return "composite"
    for p in (2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37):
        if n % p == 0:
            return "prime" if n == p else "composite"
    if n >= 1 << 64 and fmpz is not None:
        return "prime" if fmpz(n).is_prime() else "composite"
    d, s = n - 1, 0
    while not d & 1:
        d >>= 1
        s += 1
    for a in MR64 if n < 1 << 64 else (2, 3, 5, 7, 11, 13, 17):
        a %= n
        if a == 0:
            continue
        x = pow(a, d, n)
        if x == 1 or x == n - 1:
            continue
        for _ in range(s - 1):
            x = x * x % n
            if x == n - 1:
                break
        else:
            return "composite"
    return "prime" if n < 1 << 64 else "unknown"


def odd_primes(cap):
    sieve = bytearray(b"\x01") * (cap + 1)
    for p in range(3, isqrt(cap) + 1, 2):
        if sieve[p]:
            sieve[p * p :: 2 * p] = b"\x00" * (((cap - p * p) // (2 * p)) + 1)
    return [p for p in range(3, cap + 1, 2) if sieve[p]]


def prime_view(primes: cython.const_uint[::1]):
    """Use a read-only native view in Cython and the buffer directly in Python."""
    return primes


@cython.ccall
def trial64(rem: cython.ulonglong, primes: cython.const_uint[::1], stop: cython.uint):
    """Return distinct prime factors and the remainder by exact 64-bit division."""
    index: cython.Py_ssize_t
    p: cython.uint
    square: cython.ulonglong
    found = []
    for index in range(len(primes)):
        p = primes[index]
        if p > stop:
            break
        # Widen before multiplying; this also works without Cython in Python.
        square = p
        square *= p
        if square > rem:
            if rem > 1:
                found.append(rem)
            rem = 1
            break
        if rem % p == 0:
            while rem % p == 0:
                rem //= p
            found.append(p)
    return found, rem


def brent_factor(n):
    """Find an exact proper divisor, or return None after bounded attempts."""
    if n % 2 == 0:
        return 2
    for constant in (1, 3, 5):
        y, length, divisor = 2, 1, 1
        while divisor == 1 and length <= 1 << 18:
            x = y
            for _ in range(length):
                y = (y * y + constant) % n
            offset = 0
            while offset < length and divisor == 1:
                saved = y
                product = 1
                count = min(128, length - offset)
                for _ in range(count):
                    y = (y * y + constant) % n
                    product = product * abs(x - y) % n
                divisor = gcd(product, n)
                offset += count
            length *= 2
        if divisor == n:
            for _ in range(128):
                saved = (saved * saved + constant) % n
                divisor = gcd(abs(x - saved), n)
                if divisor > 1:
                    break
        if 1 < divisor < n:
            return divisor
    return None


@lru_cache(maxsize=8192)
def factor_large(n):
    """Return proven prime factors and an unresolved remainder."""
    if n == 1:
        return (), 1
    if fmpz is not None and n < 1 << 64:
        # Use the existing native backend for machine-sized inputs. Verify
        # both prime certificates and exact division before accepting factors.
        found, remaining = [], n
        for prime, exponent in fmpz(n).factor():
            p, e = int(prime), int(exponent)
            if p < 2 or e < 1 or not prime.is_prime():
                return (), n
            power = p**e
            if remaining % power:
                return (), n
            remaining //= power
            found.extend([p] * e)
        return tuple(found), remaining
    if primality(n) == "prime":
        return (n,), 1
    root = isqrt(n)
    divisor = root if root * root == n else brent_factor(n)
    if divisor is None:
        if fmpz is not None:
            factors = fmpz(n).factor()
            if all(p.is_prime() for p, _ in factors):
                return tuple(int(p) for p, e in factors for _ in range(e)), 1
        return (), n
    left, left_rem = factor_large(divisor)
    right, right_rem = factor_large(n // divisor)
    return left + right, left_rem * right_rem


@cython.ccall
def square_obligations(a, c, known_primes):
    """Precompute certified q-powers outside the fixed core A.

    known_primes contains distinct certified primes, possibly an incomplete
    factorization of c. Unknown factors are deliberately ignored.
    """
    obligations = []
    for q in known_primes:
        if a % q == 0:
            continue
        if c % (q * q):
            obligations.append((q, q, q))
            continue
        residual, exponent = c, 0
        while residual % q == 0:
            residual //= q
            exponent += 1
        if exponent:
            obligations.append((q, q**exponent, q**((exponent + 1) // 2)))
    return obligations


def remaining_square_limit(bound, a, minimum_m, forced, obligations):
    """Bound R=u^2 using the known prime powers that must divide u*m.

    A full q-power is used only when q is already forced into m; otherwise
    its exponent is rounded up after division by two. All arithmetic is exact.
    """
    return _square_limit((bound - 1) // a, minimum_m, forced, obligations)


@cython.cfunc
def _square_limit(node_budget, minimum_m, forced, obligations):
    required = 1
    for q, full_power, root_power in obligations:
        required *= full_power if full_power == root_power or forced % q == 0 else root_power
    root_limit = node_budget // required
    return min(node_budget // minimum_m, root_limit * root_limit)


_BOUND_PRIMES = odd_primes(999) + [1000]  # 1000 is a bound, never a candidate.
_NEXT_BOUND = tuple(_BOUND_PRIMES[bisect_left(_BOUND_PRIMES, p)] for p in range(1001))


@cython.cfunc
def possible(p, limit, numerator, denominator) -> cython.bint:
    """Use at least two factors. Repeat p beyond the table or its 320-bit budget."""
    ordered: cython.bint = p < 1000 and limit < (1 << 320)
    q = _NEXT_BOUND[p] if ordered else p
    top, bottom = q, q - 1  # finish_prime handles one prime. Test from the second.
    while True:
        if ordered and q < 1000:
            q = _NEXT_BOUND[q + 1]
        top *= q
        if top * top > limit:
            return False
        bottom *= q - 1
        if numerator * top > denominator * bottom:
            return True


@cython.cfunc
@cython.inline
def _largest_repeat(sigma, primes, last):
    """Largest q > last with q^2 dividing sigma. Factors are sorted."""
    for q in reversed(primes):
        if q <= last:
            break
        if sigma % (q * q) == 0:
            return q
    return 0


@cython.cfunc
def _tail_product(a, c, required, budget, limit, first, sigma_primes):
    """Every valid p >= first divides this product. Extra divisors are harmless."""
    # For p outside sigma(A), only p^2*q^2 with q || sigma(A) fits.
    # Fix q^2 temporarily and apply the last-prime test to p.
    product = required
    first_sq = first * first
    for q in reversed(sigma_primes):
        if q <= first:
            break
        if first_sq * q > budget or first_sq * q * q > limit:
            continue
        sigma_q = q * q + q + 1
        child_c = c * sigma_q
        gap = 2 * a * q * q - child_c
        if gap > 0:
            product *= sigma_q
            candidate = (child_c // gap + 1) | 1
            if first <= candidate < q:
                product *= candidate
    return product


@cython.cfunc
@cython.inline
def _can_extend(a, c, remaining_selected, p, power, sigma_power,
                allowance, next_min_sq, square_factors) -> cython.bint:
    """Check the child LCM and, for p^2 outside sigma(A), the final square."""
    overlap = gcd(a, sigma_power)
    if overlap > 1 and remaining_selected % overlap:
        return False
    cost, available = power * sigma_power, allowance * overlap
    if cost > available:
        return False
    if square_factors is None or cost * next_min_sq <= available:
        return True

    # Unless a repeated q > p exists, only one q^2 can fit and q must
    # divide the child sigma. A repeat divides c since sigma(p^2) < (p+2)^2.
    child_c = c * sigma_power
    if cost * (p + 2) > available:
        return _largest_repeat(child_c, square_factors, p) != 0

    child_a = a * power
    gap = 2 * child_a - child_c
    if gap <= 0:
        return False
    room = available // cost
    for q in reversed(square_factors):
        if q <= p:
            break
        if child_c % (q * q) == 0:
            return True
        if q <= room:
            reduced_delta = gap * q - child_c - child_c // q
            if 0 < reduced_delta <= child_a and child_a % reduced_delta == 0:
                return True

    # For q not dividing c, write sigma_power = q*r. The strict bound
    # r < gap/c < r + 1 determines r without factoring sigma_power.
    cofactor = gap // c
    return 0 < cofactor < p and sigma_power % cofactor == 0


def as_fragment(task):
    """Wrap a raw six-field subtree once. Already suspended tasks pass through."""
    return ('T', task) if len(task) == 6 else task


class SearchYield(Exception):
    """Cooperative return of disjoint, as-yet-unsearched DFS fragments."""

    def __init__(self, remaining):
        self.remaining = remaining
        super().__init__('search yielded remaining work')


@cython.ccall
def recursive_prime_limit(budget, obligations, first_child, stop):
    """Bound the smaller of two new primes given all factors of sigma(A).

    The budget bounds D / lcm(A, sigma(A)). If neither prime divides sigma(A), both
    squares must fit in that budget, giving the initial fourth-root bound.
    """
    upper = isqrt(isqrt(budget))
    min_larger_cost = budget + 1
    for r, full_power, _ in reversed(obligations):
        if r <= upper or r < first_child:
            break
        # The part of r^2 missing from the LCM is r^2 / gcd(r^2, sigma(A)).
        cost = r if full_power == r else 1
        if cost * min_larger_cost <= budget:
            candidate = r
        else:
            # Pair r with a smaller prime outside sigma(A). Other divisors
            # are considered later in this descending scan.
            candidate = min(r, isqrt(budget // cost))
        upper = max(upper, candidate)
        min_larger_cost = min(min_larger_cost, cost)
    return min(stop, upper)


def _alias(name):
    """Expose an old attribute name without duplicating the underlying state."""
    return property(attrgetter(name), lambda obj, value: setattr(obj, name, value))


@cython.cclass
class Search:
    """Exact DFS over odd squares.

    visit(a, c, ...) always receives A and c = sigma(A). The optional pause
    predicate is sampled only at resumable boundaries. A result callback
    receives a Hit or UnknownPrime. Neither hook controls the arithmetic.
    """
    bound = cython.declare(object, visibility="public")
    cap = cython.declare(object, visibility="public")
    node_cap = cython.declare(object, visibility="public")
    primes = cython.declare(object, visibility="public")
    nodes = cython.declare(object, visibility="public")
    open_factor = cython.declare(object, visibility="public")
    unresolved = cython.declare(object, visibility="public")
    open_branch = cython.declare(object, visibility="public")
    open_candidates = cython.declare(object, visibility="public")
    hits = cython.declare(object, visibility="public")
    stopped = cython.declare(cython.bint, visibility="public")
    on_result = cython.declare(object, visibility="public")
    # A caller can supply a one-element writable integer view for depth reporting.
    depth_slot = cython.declare(cython.int[::1], visibility="public")
    # The caller decides when to pause. Count boundaries across tasks.
    pause_requested = cython.declare(object, visibility="public")
    poll_tick = cython.declare(cython.uint, visibility="public")
    poll_interval = cython.declare(cython.uint, visibility="public")
    assist_check = _alias("pause_requested")
    assist_tick = _alias("poll_tick")
    assist_poll = _alias("poll_interval")

    def __init__(self, bound, prime_cap, node_cap, primes=None):
        require_flint()
        self.bound = bound
        self.cap = prime_cap
        self.node_cap = node_cap
        if primes is None:
            table_cap = min(prime_cap, PRIME_TABLE_CAP)
            primes = prime_view(array("I", odd_primes(table_cap)))
        self.primes = primes
        self.depth_slot = array("i", [-1])
        self._reset_task()
        self.unresolved = []
        self.on_result = print_result
        self.pause_requested = None
        self.poll_tick = 0
        self.poll_interval = 1024

    @cython.cfunc
    @cython.inline
    def _reset_task(self):
        # Poll phase and unresolved evidence persist across tasks.
        self.nodes = self.hits = 0
        self.open_factor = self.open_branch = self.open_candidates = 0
        self.stopped = False

    @cython.ccall
    def completion(self, a, p, e, pp, delta, certified, factors):
        q = a * pp
        if delta <= 0 or q % delta:
            return
        m = 2 * (q // delta) - 1
        if m <= 1 or m % 4 != 1 or gcd(q, m) != 1 or q * m >= self.bound:
            return
        if not certified:
            state = primality(p)
            if state == "composite":
                return
            if state == "unknown":
                self.open_candidates += 1
                self.on_result(UnknownPrime("p", p, e, q, m))
                return
        state = primality(m)
        if state == "prime":
            return
        if state == "unknown":
            self.open_candidates += 1
            self.on_result(UnknownPrime("m", p, e, q, m))
            return
        self.hits += 1
        self.on_result(Hit(q, m, factors + ((p, 2 * e),)))

    @cython.ccall
    def finish_prime(self, a, c, p, limit, factors, sigma_factor):
        """Enumerate terminal powers; sigma factors have certified primality."""
        p2 = p * p
        pp, offset = p2, c * (p + 1)
        delta = (2 * a - c) * pp - offset
        e = 1
        while pp <= limit and delta > 0 and (sigma_factor or delta <= a):
            self.completion(a, p, e, pp, delta, sigma_factor, factors)
            delta = p2 * delta - offset
            pp *= p2
            e += 1

    @cython.cfunc
    def _sigma_primes(self, c, sigma_factors, new_sigma, max_p,
                      primes: cython.const_uint[::1]):
        """Return distinct proven prime divisors and the unclassified remainder."""
        prime_index: cython.Py_ssize_t
        # Reuse complete parent factors of sigma(A), factoring only the new
        # prime-power component. Fall back to the whole sigma when unresolved.
        rem = c if sigma_factors is None else new_sigma
        sigma_primes = [] if sigma_factors is None else list(sigma_factors)
        tested_through = min(self.cap, max_p, FACTOR_TRIAL_CAP)
        if rem < 1 << 64:
            found, rem = trial64(rem, primes, tested_through)
            sigma_primes.extend(found)
        else:
            # Larger values retain Python's arbitrary-precision arithmetic.
            for prime_index in range(len(primes)):
                p = primes[prime_index]
                if p > tested_through:
                    break
                if p * p > rem:
                    if rem > 1:
                        sigma_primes.append(rem)
                    rem = 1
                    break
                if rem % p == 0:
                    while rem % p == 0:
                        rem //= p
                    sigma_primes.append(p)
        if rem > 1 and max_p > tested_through:
            if isqrt(rem) <= tested_through:
                sigma_primes.append(rem)
                rem = 1
            else:
                found, rem = factor_large(rem)
                sigma_primes.extend(found)
                if rem > 1:
                    self.open_factor += 1
                    self.unresolved.append(rem)
        return tuple(sorted(set(sigma_primes))), rem

    @cython.ccall
    def visit(self, a, c, last, factors, sigma_factors=None, new_sigma=1):
        primes: cython.const_uint[::1]
        prime_index: cython.Py_ssize_t

        if self.nodes >= self.node_cap:
            self.stopped = True
            return
        depth: cython.int = len(cython.cast(tuple, factors))
        self.depth_slot[0] = depth
        self.nodes += 1
        deficit = 2 * a - c
        if deficit <= 0:  # sigma(q)/q increases under every extension
            return

        # With final core q=a*r, c=sigma(a) divides a*r*m. The selected
        # prime exponents in a are fixed and gcd(a,r*m)=1. Thus all copies
        # of selected primes in c must fit in a, and c/gcd(a,c) divides r*m.
        selected = gcd(a, c)
        required = c // selected
        lcm_prefix = a * required
        if lcm_prefix >= self.bound or (selected != 1 and gcd(required, selected) != 1):
            return
        if sigma_factors is not None and factors and factors[-1][1] == 2:
            lower = last + 2
            scaled = lcm_prefix * lower
            if (scaled >= self.bound
                    or (scaled * lower >= self.bound and deficit * lower >= 3 * a)):
                # Without r^2 | c, each new prime r costs at least r beyond lcm(A,c).
                # Below lower^2 only one r^2 can follow, with r dividing c exactly
                # once and deficit*r < 3*a. Since r^2 > last^2+last+1, any r with
                # r^2 | c must divide the parent sigma.
                if not _largest_repeat(c, sigma_factors, last):
                    return

        # gcd(m+1,A) must fit the selected-prime exponent budget left by c.
        remaining_selected = a // selected

        primes = self.primes
        k = c // deficit
        # A new prime p <= k makes sigma(A*p^2) > 2*A*p^2.
        # Higher powers and later factors only increase abundancy.
        first_child = max(last, k) + 1
        minimum_m = max(9, 4 * ((k + 3) // 4) + 1)
        # gcd(m,A)=1 and m is composite. Its prime factors are all at
        # least the first odd prime not dividing A, so m >= that prime^2.
        r = 3
        for prime_index in range(len(primes)):
            r = primes[prime_index]
            if a % r:
                minimum_m = max(minimum_m, r * r)
                break

        # This quotient is constant as the lower bound on m increases.
        node_budget = (self.bound - 1) // a
        limit = node_budget // minimum_m
        max_p = isqrt(limit)
        if max_p < first_child:
            return

        sigma_primes, rem = self._sigma_primes(c, sigma_factors, new_sigma, max_p, primes)
        # Proven factors stay reusable even when larger than the prime table.
        next_sigma = sigma_primes if rem == 1 else None
        obligations = square_obligations(a, c, sigma_primes)

        # A known prime q < first_child absent from A cannot enter Q later.
        # sigma(A) divides sigma(Q), so the full q-power of sigma(A) divides m.
        forced = 1
        for q, full, _ in obligations:
            if q >= first_child:
                break
            forced *= full

        # Consume inherited factors from the largest down as the bound tightens.
        pending = len(obligations)
        while True:
            # If the forced part is prime, a composite m needs another prime
            # factor. Every such factor is at least r by gcd(m,A)=1.
            if forced in sigma_primes:
                minimum_m = max(minimum_m, forced * r)
            if forced > 1:
                # F*k == 1 (mod 4) exactly when k == F (mod 4).
                multiple = (minimum_m + forced - 1) // forced
                multiple += (forced - multiple) % 4
                minimum_m = forced * multiple

            step = 4 * forced
            while (gcd(minimum_m, a) != 1
                   or remaining_selected % gcd(minimum_m + 1, a)):
                minimum_m += step

            # Recompute after each newly forced factor. This only decreases
            # the remaining-core budget and can force further factors into m.
            limit = _square_limit(node_budget, minimum_m, forced, obligations)
            max_p = isqrt(limit)
            if max_p < 3 or max_p < first_child:
                return
            if not pending or obligations[pending - 1][0] <= max_p:
                break
            while pending and obligations[pending - 1][0] > max_p:
                pending -= 1
                forced *= obligations[pending][1]

        # For p not dividing c = sigma(A), delta is coprime to p and must divide A.
        # Once positive, f(p) = deficit*p² - c*(p+1) grows by more
        # than c >= A. Only k+1 or k+2 can give 0 < f(p) <= A.
        p = (k + 1) | 1  # The odd member of the pair.
        if p > last and p >= 3 and p <= max_p and c % p:
            self.finish_prime(a, c, p, limit, factors, False)

        numerator, denominator = c * (minimum_m + 1), 2 * minimum_m * a
        # No exceptional final prime and no possible recursive extension.
        completion_cap = min(max_p, (denominator - 1) // (minimum_m * deficit - c))
        if completion_cap <= last and not possible(last + 2, limit, numerator, denominator):
            return

        for p in sigma_primes:
            if last < p <= completion_cap:
                self.finish_prime(a, c, p, limit, factors, True)

        # With r remaining primes >=p, I(final)<(C/A)*(p/(p-1))^r;
        # I(final)>=2*M/(M+1). This exact integer test is necessary.
        if possible(max(self.cap + 1, last + 2), limit, numerator, denominator):
            self.open_branch += 1
        budget = node_budget // required
        stop_p = min(self.cap, isqrt(max_p))
        if next_sigma is not None:
            stop_p = recursive_prime_limit(budget, obligations, first_child, stop_p)
        if stop_p < first_child:
            return
        self.scan_children(
            a, c, last, factors, sigma_factors, new_sigma,
            limit, numerator, denominator, selected, remaining_selected,
            next_sigma, first_child, 1, stop_p
        )

    @cython.ccall
    def scan_children(self, a, c, last, factors, sigma_factors, new_sigma,
                      limit, numerator, denominator,
                      selected, remaining_selected, next_sigma,
                      start_p, start_e, stop_p):
        """Resume *only* descendant enumeration; node-local effects are done.

        A continuation stores the prepared loop values, so visit()'s node
        counter, factor work, open records, completion(), and open_branch are
        never repeated on resumed fragments.
        """
        primes: cython.const_uint[::1] = self.primes
        prime_index: cython.Py_ssize_t = bisect_left(self.primes, start_p)
        prime_count: cython.Py_ssize_t = len(primes)
        supplier: primesieve_iterator
        next_prime: uint64_t
        supplier_ready: cython.bint = False
        depth: cython.int = len(cython.cast(tuple, factors))
        group_left: cython.int = 0
        last_group: cython.bint = False
        lo: cython.int
        hi: cython.int
        probe: cython.int
        probe_prime: object
        self.depth_slot[0] = depth
        if start_p > stop_p:
            return
        required = c // selected
        budget = (self.bound - 1) // (a * required)
        # Unknown factors disable both the tail filter and the extra q cost.
        last_repeat = stop_p + 1 if next_sigma is None else _largest_repeat(c, next_sigma, last)
        tail_cutoff = max(isqrt(isqrt(budget)), last_repeat)
        tail_product = None
        try:
            while group_left or not last_group:
                if prime_index < prime_count:
                    p = primes[prime_index]
                    prime_index += 1
                else:
                    if not cython.compiled:
                        break
                    if not supplier_ready:
                        start = max(3, start_p, PRIME_TABLE_CAP + 1)
                        if start > stop_p or not possible(start, limit, numerator, denominator):
                            break
                        primesieve_init(cython.address(supplier))
                        supplier_ready = True
                        primesieve_jump_to(cython.address(supplier), start, stop_p)
                    next_prime = primesieve_next_prime(cython.address(supplier))
                    if supplier.is_error:
                        raise RuntimeError('primesieve generation failed')
                    p = next_prime
                if p > stop_p:
                    break
                if cython.compiled:
                    if not group_left:
                        # Look ahead only within the current prime table or iterator buffer.
                        if supplier_ready:
                            hi = min(8, supplier.size - supplier.i)
                        else:
                            hi = min(8, prime_count - prime_index + 1)
                        lo = 0
                        probe = hi - 1
                        # Passing primes form a prefix. Try the last one before bisecting.
                        while lo < hi:
                            if supplier_ready:
                                probe_prime = supplier.primes[supplier.i + probe]
                            else:
                                probe_prime = primes[prime_index - 1 + probe]
                            if probe_prime <= stop_p and possible(probe_prime, limit, numerator, denominator):
                                lo = probe + 1
                            else:
                                hi = probe
                                last_group = True
                            probe = (lo + hi) // 2
                        group_left = lo
                        if not group_left:
                            break
                    group_left -= 1
                elif not possible(p, limit, numerator, denominator):
                    break
                # A prime-range yield works even when almost no child can
                # recurse (the heavy path is candidate scanning itself).
                if self._should_pause():
                    remainder = self._split_remaining(
                        (a, c, last, factors, sigma_factors, new_sigma),
                        limit, numerator, denominator, selected,
                        remaining_selected, next_sigma, p,
                        start_e if p == start_p else 1, stop_p)
                    if len(remainder) >= 2:
                        raise SearchYield(remainder)
                if p > tail_cutoff:
                    if tail_product is None:
                        # Use the parent bound even on a resumed subrange.
                        first = max(tail_cutoff, last, c // (2 * a - c)) + 1
                        tail_product = _tail_product(a, c, required, budget, limit,
                                                     first, next_sigma)
                    if tail_product % p:
                        continue

                p_sq, next_min = p * p, p + 2
                next_min_sq = next_min * next_min
                power_limit = limit // next_min_sq
                in_sigma = required % p == 0
                if not in_sigma:
                    # A later prime costs at least p+2 unless its square divides c.
                    next_cost = next_min if p >= last_repeat else 1
                    power_limit = min(power_limit, budget // next_cost)
                # Resuming at exponent 2e uses the same bound as a fresh scan.
                e = start_e if p == start_p else 1
                power = p_sq if e == 1 else pow(p_sq, e)
                if power > power_limit:
                    continue
                p_plus_one = p + 1
                sigma_power = p_sq + p_plus_one if e == 1 else (power * p - 1) // (p - 1)
                while True:
                    allowance = budget * gcd(required, power) if in_sigma else budget
                    square_factors = next_sigma if e == 1 and not in_sigma else None
                    if _can_extend(a, c, remaining_selected, p, power, sigma_power,
                                   allowance, next_min_sq, square_factors):
                        if self._should_pause():
                            rest = self._split_remaining(
                                (a, c, last, factors, sigma_factors, new_sigma),
                                limit, numerator, denominator, selected,
                                remaining_selected, next_sigma, p, e + 1, stop_p)
                            if rest:
                                child = (a * power, c * sigma_power, p,
                                         factors + ((p, 2 * e),), next_sigma, sigma_power)
                                raise SearchYield([('T', child)] + rest)
                        try:
                            self.visit(a * power, c * sigma_power, p,
                                       factors + ((p, 2 * e),), next_sigma, sigma_power)
                        except SearchYield as y:
                            self.depth_slot[0] = depth
                            y.remaining.extend(self._split_remaining(
                                (a, c, last, factors, sigma_factors, new_sigma),
                                limit, numerator, denominator, selected,
                                remaining_selected, next_sigma, p, e + 1, stop_p))
                            raise
                        self.depth_slot[0] = depth
                    if self.stopped:
                        return
                    power *= p_sq
                    if power > power_limit:
                        break
                    sigma_power = p_sq * sigma_power + p_plus_one
                    e += 1
        finally:
            if cython.compiled and supplier_ready:
                primesieve_free_iterator(cython.address(supplier))

    @cython.cfunc
    @cython.inline
    def _should_pause(self) -> cython.bint:
        if self.pause_requested is None:
            return False
        self.poll_tick += 1
        if self.poll_tick < self.poll_interval:
            return False
        self.poll_tick = 0
        return bool(self.pause_requested())

    @cython.ccall
    def _split_remaining(self, node, limit, numerator, denominator,
                         selected, remaining_selected, next_sigma,
                         start_p, start_e, stop_p):
        """Create disjoint continuations, with no parent-node recounting.

        The current prime's remaining exponents are one fragment. All later
        prime candidates are divided into two integer ranges, even when no
        recursion occurs, so an expensive scan is resumable on its own.
        """
        result = []
        prefix = ('C', node, limit, numerator, denominator,
                  selected, remaining_selected, next_sigma)
        later = start_p
        if start_e != 1:
            p_next_sq = (start_p + 2) ** 2
            if pow(start_p, 2 * start_e) * p_next_sq <= limit:
                result.append(prefix + (start_p, start_e, start_p))
            later = start_p + 1
        if later <= stop_p:
            middle = (later + stop_p) // 2
            result.append(prefix + (later, 1, middle))
            if middle < stop_p:
                result.append(prefix + (middle + 1, 1, stop_p))
        return result

    def start(self):
        self.visit(1, 1, 1, ())

    def visit_task(self, task):
        """Run one subtree or continuation with its own node budget and counters."""
        self._reset_task()
        if len(task) == 11 and task[0] == 'C':
            self.visit_continuation(task)
        elif len(task) == 2 and task[0] == 'T':
            self.visit(*task[1])
        else:
            self.visit(*task)

    @cython.ccall
    def visit_continuation(self, task):
        if len(task) != 11 or task[0] != 'C':
            raise ValueError('invalid search continuation')
        (_, node, limit, numerator, denominator, selected,
         remaining_selected, next_sigma, start_p, start_e, stop_p) = task
        a, c, last, factors, sigma_factors, new_sigma = node
        self.scan_children(a, c, last, factors, sigma_factors, new_sigma,
                           limit, numerator, denominator, selected,
                           remaining_selected, next_sigma,
                           start_p, start_e, stop_p)


class FrontierSearch(Search):
    """Visit the prefix and emit each deferred subtree in normal DFS order."""

    def __init__(self, bound, prime_cap, node_cap, primes, depth, emit_node):
        super().__init__(bound, prime_cap, node_cap, primes)
        self.depth = depth
        self.emit_node = emit_node

    def visit(self, a, c, last, factors, sigma_factors=None, new_sigma=1):
        if self.stopped or self.nodes >= self.node_cap:
            self.stopped = True
            return
        # Count abundant prefixes here even when they reach the cut depth.
        if len(factors) >= self.depth and 2 * a > c:
            self.emit_node((a, c, last, factors, sigma_factors, new_sigma))
            return
        super().visit(a, c, last, factors, sigma_factors, new_sigma)


# Standalone CLI and the shared text representation of a search result.
def format_result(result):
    q, m = result.square, result.m
    if isinstance(result, Hit):
        return f"HIT D={q * m} q={q} m={m} factors={result.factors}"
    return (f"UNRESOLVED primality({result.subject}) p={result.p} "
            f"e={result.e} q={q} m={m}")


def print_result(result):
    print(format_result(result), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bound", type=int, default=DEFAULT_BOUND, help="search D < bound")
    parser.add_argument("--prime-cap", type=int, default=DEFAULT_PRIME_CAP)
    parser.add_argument("--node-cap", type=int, default=DEFAULT_NODE_CAP)
    args = parser.parse_args()
    if args.bound < 2 or not 3 <= args.prime_cap < PRIME_CAP_LIMIT or args.node_cap < 1:
        parser.error("invalid search limit")
    search = Search(args.bound, args.prime_cap, args.node_cap)
    search.start()
    incomplete = search.stopped or search.open_factor or search.open_branch or search.open_candidates
    status = "INCOMPLETE" if incomplete else "COMPLETE"
    print(
        f"{status} D<{args.bound} nodes={search.nodes} hits={search.hits} "
        f"open_factor={search.open_factor} open_branch={search.open_branch} "
        f"open_candidates={search.open_candidates} "
        f"node_cap_reached={search.stopped}"
    )
    return 0 if status == "COMPLETE" else 2


if __name__ == "__main__":
    sys.exit(main())
