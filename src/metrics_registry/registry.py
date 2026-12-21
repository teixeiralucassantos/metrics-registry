"""The registry: where metrics are declared, and what a scrape reads.

A registry exists so that collection has one entry point and declaration has
one place to be checked. Its most useful behaviour is refusing a duplicate
name, because the alternative is two modules independently declaring
``requests_total`` with different labels and a scrape producing two families
with one name — which most consumers silently merge, giving numbers that are
neither module's.
"""

from __future__ import annotations

import threading
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence

from .metrics import (
    Counter,
    DEFAULT_BUCKETS,
    DEFAULT_MAX_SERIES,
    Gauge,
    Histogram,
    Metric,
    MetricError,
    Summary,
)
from .names import MetricNameError, check_metric_name
from .samples import MetricFamily

__all__ = ["CollectorRegistry", "RegistryError", "REGISTRY"]


class RegistryError(ValueError):
    """A registry that cannot accept a metric."""


class CollectorRegistry:
    """A named collection of metrics, plus any callback collectors."""

    def __init__(self, *, namespace: str = "", subsystem: str = "") -> None:
        if namespace:
            check_metric_name(namespace)
        if subsystem:
            check_metric_name(subsystem)
        self.namespace = namespace
        self.subsystem = subsystem
        self._metrics: dict[str, Metric] = {}
        self._collectors: list[Callable[[], Iterable[MetricFamily]]] = []
        self._lock = threading.RLock()

    # -- naming ---------------------------------------------------------

    def full_name(self, name: str) -> str:
        """Apply the registry's namespace and subsystem to a metric name."""
        parts = [part for part in (self.namespace, self.subsystem, name) if part]
        return "_".join(parts)

    # -- registration -----------------------------------------------------

    def register(self, metric: Metric) -> Metric:
        """Add a prepared metric, refusing a duplicate name."""
        with self._lock:
            existing = self._metrics.get(metric.name)
            if existing is not None:
                if existing is metric:
                    return metric
                raise RegistryError(
                    f"{metric.name!r} is already registered as a "
                    f"{existing.type} with labels "
                    f"({', '.join(existing.labelnames) or 'none'}); two "
                    "families with one name are merged by most consumers into "
                    "numbers that belong to neither declaration"
                )
            self._metrics[metric.name] = metric
            return metric

    def unregister(self, name: str) -> bool:
        with self._lock:
            return self._metrics.pop(name, None) is not None

    def register_collector(
        self, collector: Callable[[], Iterable[MetricFamily]]
    ) -> None:
        """Add a callback that produces families at collection time.

        For values that are read rather than accumulated — a queue length, a
        file's size, anything owned by something else. Called on every scrape,
        so it has to be cheap, and an exception from it is allowed to
        propagate rather than being swallowed into an empty scrape: a scrape
        that silently returns half the metrics is worse than one that fails.
        """
        with self._lock:
            self._collectors.append(collector)

    def clear(self) -> None:
        with self._lock:
            self._metrics.clear()
            self._collectors.clear()

    def reset(self) -> None:
        """Zero every metric without unregistering it. For tests."""
        with self._lock:
            metrics = list(self._metrics.values())
        for metric in metrics:
            metric.clear()

    # -- declaration helpers ------------------------------------------------

    def counter(
        self,
        name: str,
        help: str = "",
        labelnames: Sequence[str] = (),
        **options: Any,
    ) -> Counter:
        return self._declare(Counter, name, help, labelnames, **options)

    def gauge(
        self,
        name: str,
        help: str = "",
        labelnames: Sequence[str] = (),
        **options: Any,
    ) -> Gauge:
        return self._declare(Gauge, name, help, labelnames, **options)

    def histogram(
        self,
        name: str,
        help: str = "",
        labelnames: Sequence[str] = (),
        *,
        buckets: Iterable[float] = DEFAULT_BUCKETS,
        **options: Any,
    ) -> Histogram:
        return self._declare(
            Histogram, name, help, labelnames, buckets=buckets, **options
        )

    def summary(
        self,
        name: str,
        help: str = "",
        labelnames: Sequence[str] = (),
        **options: Any,
    ) -> Summary:
        return self._declare(Summary, name, help, labelnames, **options)

    def _declare(
        self,
        factory: type[Metric],
        name: str,
        help: str,
        labelnames: Sequence[str],
        **options: Any,
    ) -> Any:
        metric = factory(self.full_name(name), help, labelnames, **options)
        self.register(metric)
        return metric

    # -- access -------------------------------------------------------------

    def get(self, name: str) -> Metric | None:
        return self._metrics.get(self.full_name(name))

    def __contains__(self, name: object) -> bool:
        return isinstance(name, str) and self.full_name(name) in self._metrics

    def __len__(self) -> int:
        return len(self._metrics)

    def __iter__(self) -> Iterator[Metric]:
        with self._lock:
            return iter(list(self._metrics.values()))

    def names(self) -> list[str]:
        return sorted(self._metrics)

    # -- collection ---------------------------------------------------------

    def collect(self) -> list[MetricFamily]:
        """Every family, metrics first, then callback collectors.

        Sorted by name so a scrape is byte-comparable between calls when
        nothing changed, which is what makes a diff of two scrapes readable.
        """
        with self._lock:
            metrics = list(self._metrics.values())
            collectors = list(self._collectors)
        families = [metric.collect() for metric in metrics]
        for collector in collectors:
            families.extend(collector())
        families.sort(key=lambda family: family.name)
        return families

    def series_count(self) -> int:
        """Total distinct series, the number that decides scrape cost."""
        return sum(family.series_count for family in self.collect())

    def describe(self) -> str:
        lines = []
        for family in self.collect():
            lines.append(
                f"{family.type:<10} {family.name} "
                f"({family.series_count} series, {len(family)} samples)"
            )
        return "\n".join(lines)


#: A module-level registry, for applications that want one without passing it
#: around. Library code should take a registry rather than use this, or two
#: applications embedding the same library cannot keep their metrics apart.
REGISTRY = CollectorRegistry()
