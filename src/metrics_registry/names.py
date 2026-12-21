"""Metric and label names, validated where they are declared.

A metrics system is a database whose schema is the set of names in use, and
the names are written in dozens of places by dozens of people. Validating them
at declaration is the only point where a bad one can still be fixed cheaply;
by the time it is a column in a dashboard, renaming it means losing history.

The rules here follow the de-facto exposition format, because a name that
cannot be exposed is a metric nobody can read. They are enforced strictly
rather than normalised silently: turning ``http.requests`` into
``http_requests`` without saying so means two modules can declare what they
think are two metrics and get one, with their values summed.
"""

from __future__ import annotations

import re
from typing import Iterable, Mapping

__all__ = [
    "MetricNameError",
    "RESERVED_LABELS",
    "check_label_names",
    "check_metric_name",
    "label_key",
    "normalise_labels",
]


class MetricNameError(ValueError):
    """A metric or label name that cannot be used."""


_METRIC_NAME = re.compile(r"^[a-zA-Z_:][a-zA-Z0-9_:]*$")
_LABEL_NAME = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")

#: Label names the exposition format reserves. ``le`` belongs to histogram
#: buckets and ``quantile`` to summaries; a user label of either name would
#: collide with the one the exposition adds and produce two label sets that
#: look identical but are not.
RESERVED_LABELS = frozenset({"le", "quantile"})

#: Label names beginning with a double underscore are reserved for the
#: collector itself in every system that uses this format.
_RESERVED_PREFIX = "__"


def check_metric_name(name: str) -> str:
    """Validate a metric name, returning it unchanged."""
    if not name:
        raise MetricNameError("a metric needs a name")
    if not _METRIC_NAME.match(name):
        hint = ""
        if re.sub(r"[^a-zA-Z0-9_:]", "_", name) != name:
            suggested = re.sub(r"[^a-zA-Z0-9_:]", "_", name).lstrip("0123456789")
            hint = f"; did you mean {suggested!r}?"
        raise MetricNameError(
            f"{name!r} is not a valid metric name: use letters, digits, "
            f"underscores and colons, not starting with a digit{hint}"
        )
    return name


def check_label_names(names: Iterable[str], *, metric: str = "") -> tuple[str, ...]:
    """Validate label names, returning them in the order given.

    The order is preserved rather than sorted: it is the order the person
    declaring the metric chose, and it is what the exposition output reads
    like. Sorting happens only where identity is computed.
    """
    where = f" on {metric!r}" if metric else ""
    result = []
    seen = set()
    for name in names:
        if not name:
            raise MetricNameError(f"empty label name{where}")
        if not _LABEL_NAME.match(name):
            raise MetricNameError(
                f"{name!r} is not a valid label name{where}: use letters, "
                "digits and underscores, not starting with a digit"
            )
        if name.startswith(_RESERVED_PREFIX):
            raise MetricNameError(
                f"label {name!r}{where} starts with '__', which is reserved "
                "for the collector"
            )
        if name in RESERVED_LABELS:
            raise MetricNameError(
                f"label {name!r}{where} is reserved by the exposition format "
                "(histogram buckets use 'le', summaries use 'quantile')"
            )
        if name in seen:
            raise MetricNameError(f"label {name!r} is declared twice{where}")
        seen.add(name)
        result.append(name)
    return tuple(result)


def normalise_labels(
    declared: tuple[str, ...], values: Mapping[str, object], *, metric: str
) -> dict[str, str]:
    """Check a label set against what the metric declared, and stringify it.

    Every declared label must be present and no others, because a metric
    whose label set varies between calls produces series that cannot be
    compared: summing over a label that is sometimes absent silently drops
    the samples that lack it.
    """
    given = set(values)
    expected = set(declared)
    missing = expected - given
    extra = given - expected
    if missing or extra:
        parts = []
        if missing:
            parts.append(f"missing {', '.join(sorted(missing))}")
        if extra:
            parts.append(f"unexpected {', '.join(sorted(extra))}")
        declared_text = ", ".join(declared) or "none"
        raise MetricNameError(
            f"{metric!r} labels: {'; '.join(parts)} "
            f"(declared labels: {declared_text})"
        )
    result = {}
    for name in declared:
        value = values[name]
        if value is None:
            raise MetricNameError(
                f"{metric!r} label {name!r} is None; an absent dimension is "
                "not an empty one, so use an explicit value such as 'unknown'"
            )
        if isinstance(value, bool):
            # Python prints True/False; every other language prints
            # true/false, and a dashboard joining them finds neither.
            result[name] = "true" if value else "false"
        else:
            result[name] = str(value)
    return result


def label_key(labels: Mapping[str, str]) -> tuple[tuple[str, str], ...]:
    """A hashable identity for a label set, independent of insertion order.

    ``{"method": "GET", "code": "200"}`` and ``{"code": "200", "method":
    "GET"}`` are the same series; keying on insertion order would make them
    two, each with half the data.
    """
    return tuple(sorted(labels.items()))
