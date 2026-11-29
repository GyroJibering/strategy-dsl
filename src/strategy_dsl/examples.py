"""Public synthetic example and independent, plain-Python migration baseline."""
from collections import deque
import hashlib
import math
from pathlib import Path
from .dsl import Graph
from .ir import StrategyError
from .runtime import Event


def moving_average_strategy(window=20, cooldown=2):
    graph = Graph()
    close = graph.input("close")
    mean = close.rolling_mean(window)
    crossed = close.crosses_above(mean)
    return graph.build("moving_average_cross", reset_on_session=True,
                       mean=mean, crossed=crossed, signal=crossed.cooldown(cooldown))


class PythonMovingAverage:
    """Independent baseline, including an opt-in previous-window migration bug."""
    def __init__(self, window=20, cooldown=2, previous_window=False):
        if any(type(v) is not int or not 1 <= v <= 1_000_000 for v in (window, cooldown)) or type(previous_window) is not bool:
            raise StrategyError("Invalid moving-average adapter parameters")
        self.window, self.cooldown = window, cooldown
        self.previous_window = previous_window
        self.states = {}
        self._source_hash = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()

    def step(self, event):
        old = self.states.get(event.symbol)
        if old is None or old["session"] != event.session:
            old = dict(session=event.session, prices=deque(maxlen=self.window),
                       previous=(None, None), remaining=0)
            self.states[event.symbol] = old
        price = event.values["close"]
        history = old["prices"]
        if not self.previous_window:
            history.append(price)
        mean = None
        if len(history) == self.window and all(p is not None for p in history):
            total = 0.0
            for p in history:
                total += p
            mean = total / self.window if math.isfinite(total) else None
        if self.previous_window:
            history.append(price)
        previous_price, previous_mean = old["previous"]
        cross = None
        if all(v is not None for v in (previous_price, previous_mean, price, mean)):
            cross = previous_price <= previous_mean and price > mean
        signal = None if cross is None else cross and old["remaining"] == 0
        old["remaining"] = self.cooldown if signal else max(0, old["remaining"] - 1)
        old["previous"] = price, mean
        return dict(mean=mean, crossed=cross, signal=signal)

    def replay_identity(self):
        return dict(adapter="PythonMovingAverage", version=1, source_sha256=self._source_hash,
                    window=self.window, cooldown=self.cooldown, previous_window=self.previous_window)

    def snapshot(self):
        return dict(identity=self.replay_identity(), states={symbol: dict(
            session=state["session"], prices=list(state["prices"]), previous=list(state["previous"]),
            remaining=state["remaining"]) for symbol, state in self.states.items()})

    def restore(self, snapshot):
        # Validate this independent adapter's own layout; do not reuse DSL state.
        candidate = {}
        try:
            if set(snapshot) != {"identity", "states"} or snapshot["identity"] != self.replay_identity():
                raise StrategyError("Original moving-average snapshot identity mismatch")
            if not isinstance(snapshot["states"], dict):
                raise StrategyError("Invalid original adapter state mapping")
            def number(value):
                if value is None:
                    return None
                if type(value) not in (int, float) or not math.isfinite(value):
                    raise StrategyError("Invalid original adapter historical value")
                return float(value)
            for symbol, state in snapshot["states"].items():
                if (not isinstance(symbol, str) or not symbol or set(state) != {"session", "prices", "previous", "remaining"}
                        or not isinstance(state["session"], str) or not isinstance(state["prices"], list)
                        or not 1 <= len(state["prices"]) <= self.window
                        or not isinstance(state["previous"], (list, tuple)) or len(state["previous"]) != 2
                        or type(state["remaining"]) is not int or not 0 <= state["remaining"] <= self.cooldown):
                    raise StrategyError("Invalid original moving-average state layout")
                candidate[symbol] = dict(session=state["session"], prices=deque(
                    (number(x) for x in state["prices"]), maxlen=self.window),
                    previous=tuple(number(x) for x in state["previous"]), remaining=state["remaining"])
        except (TypeError, KeyError, AttributeError, ValueError, OverflowError) as exc:
            raise StrategyError("Malformed original adapter snapshot: %s" % exc) from exc
        self.states = candidate


def synthetic_events(count=240):
    """Two interleaved symbols; warmup, crossing, missing data and session reset."""
    for i in range(count):
        symbol = "AAA" if i % 2 == 0 else "BBB"
        local = i // 2
        price = 100.0 if local < 20 else 100.0 + ((local - 20) % 17) - 8.0
        if i in (93, 94):
            price = None
        yield Event(symbol, i, i * 1_000_000, i * 1_000_000 + 100,
                    {"close": price}, "session1" if i < 160 else "session2")
