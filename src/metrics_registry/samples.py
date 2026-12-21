"""What a collected metric looks like: samples, and a metric's family of them."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterator, Mapping, Sequence

__all__ = ["Sample", "MetricFamily", "MetricType"]

#: Labels the exposition format adds to distinguish samples inside one series,
#: rather than to distinguish one series from another.
_SAMPLE_LABELS = frozenset({"le", "quantile"})


class MetricType:
    """The exposition type names, as a namespace rather than an enum.

    Plain strings because they are written into the output verbatim and
    compared against text read back from it; an enum would be converted at
    every boundary for no benefit.
    """

    COUNTER = "counter"
    GAUGE = "gauge"
    HISTOGRAM = "histogram"
    SUMMARY = "summary"
    INFO = "info"


@dataclass(frozen=True)
class Sample:
    """One number, with the labels that identify it.

    ``name`` is the sample's own name, which is not always the metric's: a
    histogram called ``request_duration`` emits ``request_duration_bucket``,
    ``request_duration_sum`` and ``request_duration_count``.
    """

    name: str
    labels: Mapping[str, str]
    value: float

    def __post_init__(self) -> None:
        object.__setattr__(self, "labels", dict(self.labels))

    def describe(self) -> str:
        if not self.labels:
            return f"{self.name} {self.value:g}"
        inner = ",".join(f'{k}="{v}"' for k, v in self.labels.items())
        return f"{self.name}{{{inner}}} {self.value:g}"


@dataclass(frozen=True)
class MetricFamily:
    """A metric and every sample it currently holds."""

    name: str
    type: str
    help: str
    unit: str = ""
    samples: tuple[Sample, ...] = ()

    def __iter__(self) -> Iterator[Sample]:
        return iter(self.samples)

    def __len__(self) -> int:
        return len(self.samples)

    @property
    def series_count(self) -> int:
        """Distinct label sets, which is what cardinality means in practice.

        Not the sample count: one histogram series with twelve buckets is one
        series and fifteen samples, and conflating the two makes a histogram
        look like a cardinality problem when it is not.

        The labels the exposition itself adds - ``le`` on a bucket and
        ``quantile`` on a summary - are excluded, since they distinguish
        samples within a series rather than series from each other. Counting
        them was a real bug: a histogram with four buckets reported five
        series, so every cardinality figure in a dashboard was wrong by the
        number of buckets.
        """
        return len(
            {
                tuple(
                    sorted(
                        (key, value)
                        for key, value in sample.labels.items()
                        if key not in _SAMPLE_LABELS
                    )
                )
                for sample in self.samples
            }
        )
