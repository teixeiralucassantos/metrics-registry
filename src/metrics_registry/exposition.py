"""Rendering metrics as text, and reading that text back.

The format is the de-facto line-based one: a ``# HELP`` line, a ``# TYPE``
line, then one line per sample. Reading it back matters as much as writing it:
a renderer with no parser is only tested against itself, and the round trip is
what proves a value survives the trip through text — which is where floats,
quoted labels and infinities go wrong.
"""

from __future__ import annotations

import math
import re
from typing import Iterable, Iterator, Mapping, Sequence

from .samples import MetricFamily, Sample

__all__ = ["CONTENT_TYPE", "ExpositionError", "parse_text", "render_text"]

#: What an HTTP endpoint serving :func:`render_text` should send.
CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"


class ExpositionError(ValueError):
    """Text that cannot be parsed as exposition output."""


def _escape_help(text: str) -> str:
    """Escape a help string: backslashes and newlines only, by the format."""
    return text.replace("\\", "\\\\").replace("\n", "\\n")


def _escape_label(value: str) -> str:
    """Escape a label value: backslash, quote and newline.

    Not the quote alone: a value containing a backslash before a quote would
    otherwise escape the escape and end the string early, which is how a
    single log line in a label value corrupts an entire scrape.
    """
    return (
        value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    )


def _format_value(value: float) -> str:
    """Write a float the way the format requires.

    ``+Inf``/``-Inf``/``NaN`` are spelled as the format does, not as Python
    does; a consumer reading ``inf`` rejects the line.
    """
    if math.isnan(value):
        return "NaN"
    if value == math.inf:
        return "+Inf"
    if value == -math.inf:
        return "-Inf"
    if value == int(value) and abs(value) < 1e16:
        return str(int(value))
    return repr(value)


def render_text(families: Iterable[MetricFamily]) -> str:
    """Render families as exposition text, ending with a newline."""
    lines: list[str] = []
    for family in families:
        help_text = _escape_help(family.help)
        if family.unit:
            help_text = f"{help_text} (unit: {family.unit})"
        lines.append(f"# HELP {family.name} {help_text}")
        lines.append(f"# TYPE {family.name} {family.type}")
        for sample in family.samples:
            lines.append(_render_sample(sample))
    return "\n".join(lines) + ("\n" if lines else "")


def _render_sample(sample: Sample) -> str:
    if not sample.labels:
        return f"{sample.name} {_format_value(sample.value)}"
    inner = ",".join(
        f'{key}="{_escape_label(value)}"' for key, value in sample.labels.items()
    )
    return f"{sample.name}{{{inner}}} {_format_value(sample.value)}"


_LINE = re.compile(
    r"^(?P<name>[a-zA-Z_:][a-zA-Z0-9_:]*)"
    r"(?:\{(?P<labels>.*)\})?"
    r"\s+(?P<value>\S+)\s*$"
)
_LABEL = re.compile(
    r'(?P<key>[a-zA-Z_][a-zA-Z0-9_]*)\s*=\s*"(?P<value>(?:[^"\\]|\\.)*)"'
)


def _unescape(value: str) -> str:
    out = []
    index = 0
    while index < len(value):
        char = value[index]
        if char == "\\" and index + 1 < len(value):
            nxt = value[index + 1]
            out.append({"n": "\n", '"': '"', "\\": "\\"}.get(nxt, nxt))
            index += 2
            continue
        out.append(char)
        index += 1
    return "".join(out)


def _parse_value(text: str) -> float:
    if text == "NaN":
        return math.nan
    if text in {"+Inf", "Inf"}:
        return math.inf
    if text == "-Inf":
        return -math.inf
    try:
        return float(text)
    except ValueError:
        raise ExpositionError(f"{text!r} is not a number") from None


def parse_text(text: str) -> list[MetricFamily]:
    """Parse exposition text back into families.

    Samples are grouped by the metric name declared in ``# TYPE``, not by
    their own name, so a histogram's ``_bucket``, ``_sum`` and ``_count``
    samples return to the family they came from.
    """
    helps: dict[str, str] = {}
    types: dict[str, str] = {}
    samples: dict[str, list[Sample]] = {}
    order: list[str] = []

    for number, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#"):
            body = line[1:].strip()
            keyword, _, rest = body.partition(" ")
            if keyword == "HELP":
                name, _, help_text = rest.partition(" ")
                helps[name] = _unescape(help_text)
            elif keyword == "TYPE":
                name, _, type_name = rest.partition(" ")
                types[name] = type_name.strip()
                if name not in order:
                    order.append(name)
                    samples.setdefault(name, [])
            # Any other comment is a comment.
            continue

        match = _LINE.match(line)
        if match is None:
            raise ExpositionError(f"line {number}: cannot parse {raw!r}")
        name = match.group("name")
        labels: dict[str, str] = {}
        raw_labels = match.group("labels")
        if raw_labels:
            consumed = 0
            for label in _LABEL.finditer(raw_labels):
                labels[label.group("key")] = _unescape(label.group("value"))
                consumed += 1
            if consumed == 0:
                raise ExpositionError(
                    f"line {number}: cannot parse labels {raw_labels!r}"
                )
        value = _parse_value(match.group("value"))
        family_name = _family_of(name, order)
        if family_name is None:
            family_name = name
            if family_name not in order:
                order.append(family_name)
                samples.setdefault(family_name, [])
        samples[family_name].append(Sample(name=name, labels=labels, value=value))

    return [
        MetricFamily(
            name=name,
            type=types.get(name, "untyped"),
            help=helps.get(name, name),
            samples=tuple(samples.get(name, ())),
        )
        for name in order
    ]


def _family_of(sample_name: str, known: Sequence[str]) -> str | None:
    """Which declared family a sample name belongs to.

    Longest declared name first, so ``a_b_count`` is attributed to ``a_b``
    rather than to ``a`` when both are declared.
    """
    for candidate in sorted(known, key=len, reverse=True):
        if sample_name == candidate:
            return candidate
        for suffix in ("_total", "_bucket", "_sum", "_count", "_created"):
            if sample_name == candidate + suffix:
                return candidate
    return None
