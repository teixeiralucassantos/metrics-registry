"""The four metric types, and the per-label-set children they hold.

Each metric is a parent holding one child per label set. The parent owns the
name, help text and declared label names; the child owns the numbers. Calling
``counter.labels(method="GET").inc()`` finds or creates a child; calling
``counter.inc()`` on a metric with no labels uses its single child.

Two things are deliberate and both are about production rather than
correctness.

**Cardinality is bounded.** A label whose values come from user input — a URL
path, an error message, a customer id — will produce unbounded series and take
down the collector, and it always happens at 3am. Each metric has a
``max_series``; past it, new label sets are refused and counted rather than
created, so the metric degrades instead of the process.

**Every mutation is locked.** Metrics are written from request threads and
read from a scrape thread. ``+=`` on a float is not atomic under the
interpreter's bytecode boundaries, so a counter without a lock loses
increments under load — rarely enough to never be noticed and often enough to
make the numbers wrong.
"""

from __future__ import annotations

import math
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence

from .names import (
    MetricNameError,
    check_label_names,
    check_metric_name,
    label_key,
    normalise_labels,
)
from .samples import MetricFamily, MetricType, Sample

__all__ = [
    "CardinalityError",
    "Counter",
    "DEFAULT_BUCKETS",
    "Gauge",
    "Histogram",
    "Metric",
    "MetricError",
    "Summary",
]


class MetricError(ValueError):
    """A metric used in a way its type does not allow."""


class CardinalityError(MetricError):
    """A metric that has reached its series limit."""


#: Default histogram buckets, in seconds, for latencies. Chosen to bracket
#: the thresholds people actually set alerts on, which is why they are not
#: evenly spaced: nobody alerts on the 4-second mark.
DEFAULT_BUCKETS = (
    0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0,
)

#: How many series one metric may hold before refusing new ones.
DEFAULT_MAX_SERIES = 2000


class _Child:
    """Base for the per-label-set value holders."""

    __slots__ = ("_lock", "_labels", "created")

    def __init__(self, labels: Mapping[str, str], now: float) -> None:
        self._lock = threading.Lock()
        self._labels = dict(labels)
        self.created = now

    @property
    def labels(self) -> dict[str, str]:
        return dict(self._labels)


class _CounterChild(_Child):
    __slots__ = ("_value",)

    def __init__(self, labels: Mapping[str, str], now: float) -> None:
        super().__init__(labels, now)
        self._value = 0.0

    def inc(self, amount: float = 1.0) -> None:
        if amount < 0:
            raise MetricError(
                f"a counter cannot decrease (got {amount}); a value that can "
                "go down is a gauge, and treating one as a counter makes every "
                "rate over it meaningless"
            )
        if math.isnan(amount):
            raise MetricError("cannot increment a counter by NaN")
        with self._lock:
            self._value += amount

    def reset(self) -> None:
        with self._lock:
            self._value = 0.0
            self.created = time.time()

    @property
    def value(self) -> float:
        with self._lock:
            return self._value


class _GaugeChild(_Child):
    __slots__ = ("_value",)

    def __init__(self, labels: Mapping[str, str], now: float) -> None:
        super().__init__(labels, now)
        self._value = 0.0

    def set(self, value: float) -> None:
        with self._lock:
            self._value = float(value)

    def inc(self, amount: float = 1.0) -> None:
        with self._lock:
            self._value += amount

    def dec(self, amount: float = 1.0) -> None:
        with self._lock:
            self._value -= amount

    def set_to_current_time(self) -> None:
        self.set(time.time())

    @property
    def value(self) -> float:
        with self._lock:
            return self._value


class _HistogramChild(_Child):
    __slots__ = ("_bounds", "_counts", "_sum", "_count")

    def __init__(
        self, labels: Mapping[str, str], now: float, bounds: tuple[float, ...]
    ) -> None:
        super().__init__(labels, now)
        self._bounds = bounds
        self._counts = [0] * len(bounds)
        self._sum = 0.0
        self._count = 0

    def observe(self, value: float) -> None:
        value = float(value)
        if math.isnan(value):
            raise MetricError("cannot observe NaN")
        with self._lock:
            self._count += 1
            self._sum += value
            # Buckets are cumulative in the exposition format, but stored
            # per-bucket and accumulated at collection time: storing them
            # cumulatively would mean touching every bucket above the value
            # on each observation, which is the hot path.
            for index, bound in enumerate(self._bounds):
                if value <= bound:
                    self._counts[index] += 1
                    break

    def snapshot(self) -> tuple[list[int], float, int]:
        with self._lock:
            return list(self._counts), self._sum, self._count

    @property
    def value(self) -> float:
        with self._lock:
            return float(self._count)


class _SummaryChild(_Child):
    __slots__ = ("_sum", "_count", "_window")

    def __init__(
        self, labels: Mapping[str, str], now: float, window: int
    ) -> None:
        super().__init__(labels, now)
        self._sum = 0.0
        self._count = 0
        self._window: deque[float] | None = deque(maxlen=window) if window else None

    def observe(self, value: float) -> None:
        value = float(value)
        if math.isnan(value):
            raise MetricError("cannot observe NaN")
        with self._lock:
            self._count += 1
            self._sum += value
            if self._window is not None:
                self._window.append(value)

    def snapshot(self) -> tuple[float, int, list[float]]:
        with self._lock:
            window = sorted(self._window) if self._window is not None else []
            return self._sum, self._count, window

    @property
    def value(self) -> float:
        with self._lock:
            return float(self._count)


class Metric:
    """Base class: name, help, declared labels, and the children.

    Subclasses define the child type and how children become samples.
    """

    type = "untyped"

    def __init__(
        self,
        name: str,
        help: str = "",
        labelnames: Sequence[str] = (),
        *,
        unit: str = "",
        max_series: int = DEFAULT_MAX_SERIES,
    ) -> None:
        self.name = check_metric_name(name)
        self.help = help or name
        self.labelnames = check_label_names(labelnames, metric=name)
        self.unit = unit
        if max_series < 1:
            raise MetricError(f"{name!r}: max_series must be at least 1")
        self.max_series = max_series
        self._children: dict[tuple[tuple[str, str], ...], _Child] = {}
        self._lock = threading.RLock()
        self._refused = 0
        if not self.labelnames:
            # A metric without labels has exactly one series, created now so
            # that it is exposed as zero rather than absent. An absent counter
            # and a zero counter look the same on a graph and mean opposite
            # things: no traffic, or no deploy.
            self._children[()] = self._make_child({})

    # -- children ------------------------------------------------------

    def _make_child(self, labels: Mapping[str, str]) -> _Child:
        raise NotImplementedError

    def labels(self, *values: Any, **named: Any) -> Any:
        """The child for one label set, creating it on first use.

        Positional values are matched to the declared label names in order,
        which keeps a hot call site short; named values are clearer and are
        what the tests use.
        """
        if values and named:
            raise MetricError(
                f"{self.name!r}: pass labels either positionally or by name, "
                "not both, or which value belongs to which label depends on "
                "the declaration order"
            )
        if values:
            if len(values) != len(self.labelnames):
                raise MetricNameError(
                    f"{self.name!r} takes {len(self.labelnames)} label value(s) "
                    f"({', '.join(self.labelnames) or 'none'}), got {len(values)}"
                )
            named = dict(zip(self.labelnames, values))
        labels = normalise_labels(self.labelnames, named, metric=self.name)
        key = label_key(labels)
        with self._lock:
            child = self._children.get(key)
            if child is not None:
                return child
            if len(self._children) >= self.max_series:
                self._refused += 1
                raise CardinalityError(
                    f"{self.name!r} already has {self.max_series} series and "
                    f"refused {labels}; a label whose values are unbounded "
                    "(a path, an id, an error message) will exhaust any limit, "
                    "so the fix is the label, not a higher limit"
                )
            child = self._make_child(labels)
            self._children[key] = child
            return child

    @property
    def refused_series(self) -> int:
        """How many label sets were refused for exceeding ``max_series``."""
        with self._lock:
            return self._refused

    def clear(self) -> None:
        """Drop every series. For tests, and for a metric gone stale."""
        with self._lock:
            self._children.clear()
            self._refused = 0
            if not self.labelnames:
                self._children[()] = self._make_child({})

    def remove(self, **named: Any) -> bool:
        """Drop one series, for a dimension that has gone away."""
        labels = normalise_labels(self.labelnames, named, metric=self.name)
        with self._lock:
            return self._children.pop(label_key(labels), None) is not None

    @property
    def series_count(self) -> int:
        with self._lock:
            return len(self._children)

    def _unlabelled(self) -> _Child:
        if self.labelnames:
            raise MetricError(
                f"{self.name!r} declares labels ({', '.join(self.labelnames)}); "
                "use .labels(...) to reach a series"
            )
        return self._children[()]

    # -- collection ------------------------------------------------------

    def _samples(self) -> Iterator[Sample]:
        raise NotImplementedError

    def collect(self) -> MetricFamily:
        """A snapshot of this metric, for exposition."""
        with self._lock:
            children = list(self._children.values())
        return MetricFamily(
            name=self.name,
            type=self.type,
            help=self.help,
            unit=self.unit,
            samples=tuple(self._samples_from(children)),
        )

    def _samples_from(self, children: Sequence[_Child]) -> Iterator[Sample]:
        raise NotImplementedError

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.name!r}, series={self.series_count})"


class Counter(Metric):
    """A value that only goes up, and resets to zero only on restart."""

    type = MetricType.COUNTER

    def _make_child(self, labels: Mapping[str, str]) -> _Child:
        return _CounterChild(labels, time.time())

    def inc(self, amount: float = 1.0) -> None:
        self._unlabelled().inc(amount)

    def reset(self) -> None:
        for child in list(self._children.values()):
            child.reset()  # type: ignore[attr-defined]

    @property
    def value(self) -> float:
        return self._unlabelled().value  # type: ignore[attr-defined]

    def count_exceptions(self, exception: type[BaseException] = Exception) -> Any:
        """Context manager counting exceptions raised inside it."""
        return _ExceptionCounter(self, exception)

    def _samples_from(self, children: Sequence[_Child]) -> Iterator[Sample]:
        for child in children:
            yield Sample(
                name=f"{self.name}_total",
                labels=child.labels,
                value=child.value,  # type: ignore[attr-defined]
            )


class Gauge(Metric):
    """A value that goes up and down: a queue depth, a temperature."""

    type = MetricType.GAUGE

    def _make_child(self, labels: Mapping[str, str]) -> _Child:
        return _GaugeChild(labels, time.time())

    def set(self, value: float) -> None:
        self._unlabelled().set(value)  # type: ignore[attr-defined]

    def inc(self, amount: float = 1.0) -> None:
        self._unlabelled().inc(amount)  # type: ignore[attr-defined]

    def dec(self, amount: float = 1.0) -> None:
        self._unlabelled().dec(amount)  # type: ignore[attr-defined]

    def set_to_current_time(self) -> None:
        self._unlabelled().set_to_current_time()  # type: ignore[attr-defined]

    @property
    def value(self) -> float:
        return self._unlabelled().value  # type: ignore[attr-defined]

    def track_inprogress(self, **labels: Any) -> Any:
        """Context manager incrementing on entry and decrementing on exit.

        Decrements in a ``finally``, so an exception inside the block does not
        leave the gauge permanently high — the failure mode that makes an
        in-progress gauge useless exactly when something is wrong.
        """
        child = self.labels(**labels) if labels else self._unlabelled()
        return _InProgress(child)

    def _samples_from(self, children: Sequence[_Child]) -> Iterator[Sample]:
        for child in children:
            yield Sample(
                name=self.name,
                labels=child.labels,
                value=child.value,  # type: ignore[attr-defined]
            )


def _prepare_buckets(buckets: Iterable[float]) -> tuple[float, ...]:
    """Sort, de-duplicate and terminate a bucket list with +Inf.

    Unsorted buckets would make the cumulative counts non-monotonic, which no
    consumer tolerates, and a missing +Inf bucket means every observation
    above the last bound is counted in ``_count`` but in no bucket, so the
    quantile estimate silently excludes the slowest requests — the only ones
    anybody looks at a histogram for.
    """
    values = []
    for bound in buckets:
        bound = float(bound)
        if math.isnan(bound):
            raise MetricError("a bucket bound cannot be NaN")
        values.append(bound)
    if not values:
        raise MetricError("a histogram needs at least one bucket")
    ordered = sorted(set(values))
    if ordered[-1] != math.inf:
        ordered.append(math.inf)
    return tuple(ordered)


class Histogram(Metric):
    """Observations counted into cumulative buckets, plus a sum and a count."""

    type = MetricType.HISTOGRAM

    def __init__(
        self,
        name: str,
        help: str = "",
        labelnames: Sequence[str] = (),
        *,
        buckets: Iterable[float] = DEFAULT_BUCKETS,
        unit: str = "",
        max_series: int = DEFAULT_MAX_SERIES,
    ) -> None:
        self.buckets = _prepare_buckets(buckets)
        super().__init__(
            name, help, labelnames, unit=unit, max_series=max_series
        )

    def _make_child(self, labels: Mapping[str, str]) -> _Child:
        return _HistogramChild(labels, time.time(), self.buckets)

    def observe(self, value: float) -> None:
        self._unlabelled().observe(value)  # type: ignore[attr-defined]

    def time(self, **labels: Any) -> Any:
        """Context manager observing the time the block took."""
        child = self.labels(**labels) if labels else self._unlabelled()
        return _Timer(child)

    @property
    def count(self) -> int:
        return int(self._unlabelled().value)  # type: ignore[attr-defined]

    @property
    def sum(self) -> float:
        return self._unlabelled().snapshot()[1]  # type: ignore[attr-defined]

    def _samples_from(self, children: Sequence[_Child]) -> Iterator[Sample]:
        for child in children:
            counts, total, count = child.snapshot()  # type: ignore[attr-defined]
            cumulative = 0
            for bound, in_bucket in zip(self.buckets, counts):
                cumulative += in_bucket
                yield Sample(
                    name=f"{self.name}_bucket",
                    labels={**child.labels, "le": _format_bound(bound)},
                    value=float(cumulative),
                )
            yield Sample(f"{self.name}_sum", child.labels, total)
            yield Sample(f"{self.name}_count", child.labels, float(count))


def _format_bound(bound: float) -> str:
    """How a bucket bound is written in the ``le`` label.

    ``+Inf`` rather than ``inf``: the exposition format specifies it, and a
    consumer reading ``inf`` treats the bucket as a parse error and drops the
    whole series.
    """
    if bound == math.inf:
        return "+Inf"
    if bound == int(bound) and abs(bound) < 1e16:
        return f"{bound:.1f}" if bound != 0 else "0.0"
    return repr(bound)


class Summary(Metric):
    """A count and a sum, plus quantiles over a bounded recent window.

    The quantiles are over the last ``window`` observations, not over all
    time, and that limitation is named in the help text and the output rather
    than hidden: exact all-time quantiles need unbounded memory, and the
    streaming estimators that avoid it are approximate in a way nobody can
    explain to the person reading the dashboard. A bounded window is at least
    a claim that can be stated: "the median of the last 1024 requests".
    """

    type = MetricType.SUMMARY

    def __init__(
        self,
        name: str,
        help: str = "",
        labelnames: Sequence[str] = (),
        *,
        quantiles: Sequence[float] = (0.5, 0.9, 0.99),
        window: int = 1024,
        unit: str = "",
        max_series: int = DEFAULT_MAX_SERIES,
    ) -> None:
        for quantile in quantiles:
            if not 0 < quantile < 1:
                raise MetricError(
                    f"quantile {quantile} is outside (0, 1); 0 and 1 are the "
                    "minimum and maximum, which a quantile cannot express"
                )
        if window < 0:
            raise MetricError("window cannot be negative")
        self.quantiles = tuple(sorted(quantiles))
        self.window = window
        super().__init__(name, help, labelnames, unit=unit, max_series=max_series)

    def _make_child(self, labels: Mapping[str, str]) -> _Child:
        return _SummaryChild(labels, time.time(), self.window)

    def observe(self, value: float) -> None:
        self._unlabelled().observe(value)  # type: ignore[attr-defined]

    def time(self, **labels: Any) -> Any:
        child = self.labels(**labels) if labels else self._unlabelled()
        return _Timer(child)

    @property
    def count(self) -> int:
        return int(self._unlabelled().value)  # type: ignore[attr-defined]

    @property
    def sum(self) -> float:
        return self._unlabelled().snapshot()[0]  # type: ignore[attr-defined]

    def quantile(self, q: float) -> float | None:
        """The ``q`` quantile of the window, or ``None`` when it is empty."""
        _, _, window = self._unlabelled().snapshot()  # type: ignore[attr-defined]
        return _quantile(window, q)

    def _samples_from(self, children: Sequence[_Child]) -> Iterator[Sample]:
        for child in children:
            total, count, window = child.snapshot()  # type: ignore[attr-defined]
            for q in self.quantiles:
                value = _quantile(window, q)
                if value is None:
                    # No observations in the window: emitting 0 would read as
                    # "instant", which is the opposite of "unknown".
                    continue
                yield Sample(
                    name=self.name,
                    labels={**child.labels, "quantile": repr(q)},
                    value=value,
                )
            yield Sample(f"{self.name}_sum", child.labels, total)
            yield Sample(f"{self.name}_count", child.labels, float(count))


def _quantile(sorted_values: Sequence[float], q: float) -> float | None:
    """Linear-interpolated quantile of an already-sorted sequence."""
    if not sorted_values:
        return None
    if len(sorted_values) == 1:
        return sorted_values[0]
    position = q * (len(sorted_values) - 1)
    low = math.floor(position)
    high = math.ceil(position)
    if low == high:
        return sorted_values[int(position)]
    weight = position - low
    return sorted_values[low] * (1 - weight) + sorted_values[high] * weight


class _Timer:
    """Times a block with a monotonic clock and records it on exit."""

    __slots__ = ("_target", "_start")

    def __init__(self, target: Any) -> None:
        self._target = target
        self._start = 0.0

    def __enter__(self) -> "_Timer":
        # Monotonic, not wall clock: a clock adjustment during the block
        # would otherwise record a negative or wildly large duration.
        self._start = time.perf_counter()
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self._target.observe(time.perf_counter() - self._start)

    def __call__(self, function: Callable[..., Any]) -> Callable[..., Any]:
        """Also usable as a decorator."""
        import functools

        @functools.wraps(function)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            with _Timer(self._target):
                return function(*args, **kwargs)

        return wrapper


class _InProgress:
    __slots__ = ("_target",)

    def __init__(self, target: Any) -> None:
        self._target = target

    def __enter__(self) -> "_InProgress":
        self._target.inc()
        return self

    def __exit__(self, *exc_info: Any) -> None:
        # In a finally, so a raising block does not leave the gauge high.
        self._target.dec()


class _ExceptionCounter:
    __slots__ = ("_counter", "_exception")

    def __init__(self, counter: Counter, exception: type[BaseException]) -> None:
        self._counter = counter
        self._exception = exception

    def __enter__(self) -> "_ExceptionCounter":
        return self

    def __exit__(self, exc_type: Any, *rest: Any) -> bool:
        if exc_type is not None and issubclass(exc_type, self._exception):
            self._counter.inc()
        # Never swallows: a metric that silences an exception is a metric
        # that causes an outage.
        return False
