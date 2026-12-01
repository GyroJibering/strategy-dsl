"""Per-symbol state for the reference interpreter.

Rolling sums are exact. Every finite double is an integer multiple of 2**-1074,
so a window sum is a Python int in those units (squares use 2**-2148). Adding
or evicting a value is exact and O(1); a result is rounded once, half-to-even,
when it is read. Results therefore do not depend on summation order: an
incremental update, a recomputation and a snapshot restore agree bit for bit.

The C++ runtime implements the same definition with fixed-width limbs. This
module uses CPython's correctly rounded int/int division instead, so the two
backends are independent implementations checked against each other.
"""
from collections import deque
import math

SCALE = 1074
SQUARE_SCALE = 2 * SCALE
MISSING = object()  # "nothing leaves the window", distinct from an invalid value


def units(x):
    """x as an exact integer count of 2**-1074."""
    p, q = x.as_integer_ratio()
    return p << (SCALE + 1 - q.bit_length())


def square_units(x):
    """x*x as an exact integer count of 2**-2148."""
    p, q = x.as_integer_ratio()
    return (p * p) << (SQUARE_SCALE + 2 - 2 * q.bit_length())


def ratio(numerator, denominator, scale):
    """numerator / denominator * 2**-scale, rounded once; None if not representable."""
    try:
        return numerator / (denominator << scale)
    except OverflowError:
        return None


def order_key(x):
    """Total order for min/max: -0.0 ranks below +0.0, so results never depend on arrival order."""
    return x, math.copysign(1.0, x)


class Ring:
    """The most recent `capacity` values of one node, oldest first. None marks invalid."""
    __slots__ = ("buffer", "capacity", "start", "size")

    def __init__(self, capacity, values=()):
        self.buffer, self.capacity, self.start, self.size = [], capacity, 0, 0
        for value in values:
            self.push(value)

    def push(self, value):
        if self.size < self.capacity:
            self.buffer.append(value)
            self.size += 1
        else:
            self.buffer[self.start] = value
            self.start = (self.start + 1) % self.capacity

    def back(self, k):
        """Value k events ago; back(0) is the current event."""
        return self.buffer[(self.start + self.size - 1 - k) % self.capacity]

    def items(self):
        return [self.buffer[(self.start + i) % self.capacity] for i in range(self.size)]


class Window:
    """Statistics of the last `length` values of one node, shared by all its rolling consumers."""
    __slots__ = ("length", "count", "total", "squares", "low", "high", "index", "track_sum", "track_squares")

    def __init__(self, length, features):
        self.length = length
        self.track_sum = bool(features & {"sum", "squares"})
        self.track_squares = "squares" in features
        self.low = deque() if "low" in features else None
        self.high = deque() if "high" in features else None
        self.count = self.total = self.squares = self.index = 0

    def leaving(self, ring):
        """Value that leaves this window when the next event arrives; read before ring.push."""
        return ring.back(self.length - 1) if ring.size >= self.length else MISSING

    def update(self, old, x):
        if old is not MISSING and old is not None:
            self.count -= 1
            if self.track_sum:
                self.total -= units(old)
            if self.track_squares:
                self.squares -= square_units(old)
        self._add(x)

    def rebuild(self, values):
        for x in values[-self.length:]:
            self._add(x)

    def _add(self, x):
        if x is not None:
            self.count += 1
            if self.track_sum:
                self.total += units(x)
            if self.track_squares:
                self.squares += square_units(x)
        if self.low is None and self.high is None:
            return
        self.index += 1
        expired = self.index - self.length
        for queue, keep_back in ((self.low, lambda back, key: back < key),
                                 (self.high, lambda back, key: back > key)):
            if queue is None:
                continue
            while queue and queue[0][0] <= expired:
                queue.popleft()
            if x is not None:
                key = order_key(x)
                while queue and not keep_back(order_key(queue[-1][1]), key):
                    queue.pop()
                queue.append((self.index, x))

    def sum(self):
        return ratio(self.total, 1, SCALE)

    def mean(self):
        return ratio(self.total, self.count, SCALE)

    def variance(self, ddof):
        # n*sum(x^2) - (sum x)^2 is exact and never negative: no cancellation error.
        n = self.count
        return ratio(n * self.squares - self.total * self.total, n * (n - ddof), SQUARE_SCALE)

    def minimum(self):
        return self.low[0][1]

    def maximum(self):
        return self.high[0][1]


def ewm_step(state, x, alpha, adjust, min_valid):
    """state = [count, mean, weight]; same float operations, in the same order, as C++ Ewm::step.

    An update that overflows is reported as invalid and leaves the state unchanged.
    """
    count, mean, weight = state
    if x is not None:
        if count == 0:
            new_mean, new_weight = x, 1.0
        else:
            w, new_weight = alpha, weight
            if adjust:
                new_weight = (1.0 - alpha) * weight + 1.0
                w = 1.0 / new_weight
            new_mean = (1.0 - w) * mean + w * x
        if not (math.isfinite(new_mean) and math.isfinite(new_weight)):
            return None
        state[:] = [count + 1, new_mean, new_weight]
    return state[1] if state[0] >= min_valid else None
