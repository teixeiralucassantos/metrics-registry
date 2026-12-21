"""Rendering and parsing the text format, and the round trip between them."""

import math

import pytest

from metrics_registry import (
    CollectorRegistry,
    CONTENT_TYPE,
    ExpositionError,
    MetricFamily,
    Sample,
    parse_text,
    render_text,
)


def family(name="m", type="gauge", help="help", samples=()):
    return MetricFamily(name=name, type=type, help=help, samples=tuple(samples))


class TestRendering:
    def test_help_and_type_precede_the_samples(self):
        text = render_text([family(samples=[Sample("m", {}, 1)])])
        assert text.splitlines() == ["# HELP m help", "# TYPE m gauge", "m 1"]

    def test_output_ends_with_a_newline(self):
        assert render_text([family(samples=[Sample("m", {}, 1)])]).endswith("\n")

    def test_empty_input_renders_to_an_empty_string(self):
        assert render_text([]) == ""

    def test_labels_are_rendered_in_order(self):
        text = render_text(
            [family(samples=[Sample("m", {"b": "2", "a": "1"}, 1)])]
        )
        assert 'm{b="2",a="1"} 1' in text

    def test_an_integral_value_has_no_decimal_point(self):
        text = render_text([family(samples=[Sample("m", {}, 3.0)])])
        assert text.strip().endswith("m 3")

    def test_a_fractional_value_keeps_its_precision(self):
        text = render_text([family(samples=[Sample("m", {}, 0.1)])])
        assert "m 0.1" in text

    @pytest.mark.parametrize(
        "value,written",
        [(math.inf, "+Inf"), (-math.inf, "-Inf"), (math.nan, "NaN")],
    )
    def test_special_values_use_the_format_spelling(self, value, written):
        """A consumer reading Python's 'inf' rejects the line."""
        text = render_text([family(samples=[Sample("m", {}, value)])])
        assert f"m {written}" in text

    def test_a_unit_is_noted_in_the_help(self):
        text = render_text([MetricFamily("m", "gauge", "size", unit="bytes")])
        assert "(unit: bytes)" in text

    def test_the_content_type_names_the_version(self):
        assert "version=0.0.4" in CONTENT_TYPE


class TestEscaping:
    def test_a_quote_in_a_label_is_escaped(self):
        text = render_text([family(samples=[Sample("m", {"a": 'x"y'}, 1)])])
        assert 'a="x\\"y"' in text

    def test_a_backslash_is_escaped_before_a_quote(self):
        """Otherwise the escape escapes the escape and the string ends early,
        which is how one log line in a label corrupts a whole scrape."""
        text = render_text([family(samples=[Sample("m", {"a": '\\"'}, 1)])])
        # Two delimiters plus the one escaped quote from the value.
        assert text.count('"') == 3
        assert '\\\\\\"' in text
        assert parse_text(text)[0].samples[0].labels["a"] == '\\"'

    def test_a_newline_in_a_label_is_escaped(self):
        text = render_text([family(samples=[Sample("m", {"a": "x\ny"}, 1)])])
        assert "\\n" in text
        assert len(text.splitlines()) == 3

    def test_a_newline_in_help_is_escaped(self):
        text = render_text([family(help="line\nline", samples=[])])
        assert len(text.splitlines()) == 2


class TestParsing:
    def test_a_simple_sample(self):
        families = parse_text("# TYPE m gauge\nm 1\n")
        assert families[0].samples[0] == Sample("m", {}, 1.0)

    def test_labels_are_parsed(self):
        families = parse_text('# TYPE m gauge\nm{a="1",b="2"} 3\n')
        assert families[0].samples[0].labels == {"a": "1", "b": "2"}

    def test_help_is_captured_and_unescaped(self):
        families = parse_text("# HELP m one\\ntwo\n# TYPE m gauge\nm 1\n")
        assert families[0].help == "one\ntwo"

    def test_blank_lines_and_other_comments_are_ignored(self):
        families = parse_text("\n# a note\n# TYPE m gauge\nm 1\n\n")
        assert len(families) == 1

    @pytest.mark.parametrize(
        "text,value",
        [("m +Inf", math.inf), ("m -Inf", -math.inf), ("m 1e3", 1000.0)],
    )
    def test_special_values_parse(self, text, value):
        assert parse_text(f"# TYPE m gauge\n{text}\n")[0].samples[0].value == value

    def test_nan_parses_to_nan(self):
        value = parse_text("# TYPE m gauge\nm NaN\n")[0].samples[0].value
        assert math.isnan(value)

    def test_a_malformed_line_names_its_number(self):
        with pytest.raises(ExpositionError, match="line 2"):
            parse_text("# TYPE m gauge\nthis is not a sample line\n")

    def test_a_non_numeric_value_is_refused(self):
        with pytest.raises(ExpositionError, match="not a number"):
            parse_text("# TYPE m gauge\nm abc\n")

    def test_a_sample_with_no_type_declaration_still_parses(self):
        assert parse_text("m 1\n")[0].name == "m"

    def test_histogram_samples_return_to_their_family(self):
        """Grouped by the declared name, not by the sample's own."""
        text = (
            "# TYPE h histogram\n"
            'h_bucket{le="1.0"} 1\n'
            'h_bucket{le="+Inf"} 2\n'
            "h_sum 3\n"
            "h_count 2\n"
        )
        families = parse_text(text)
        assert len(families) == 1
        assert len(families[0].samples) == 4

    def test_the_longest_declared_name_wins(self):
        """``a_b_count`` belongs to ``a_b``, not to ``a``."""
        text = "# TYPE a counter\n# TYPE a_b counter\na_total 1\na_b_total 2\n"
        families = {f.name: f for f in parse_text(text)}
        assert families["a_b"].samples[0].name == "a_b_total"
        assert families["a"].samples[0].name == "a_total"


class TestRoundTrip:
    def test_a_full_registry_survives_text(self):
        registry = CollectorRegistry(namespace="app")
        counter = registry.counter("requests", "Requests", ["method", "code"])
        counter.labels(method="GET", code=200).inc(3)
        counter.labels(method="POST", code=500).inc()
        histogram = registry.histogram("latency", "Latency", buckets=[0.1, 1])
        histogram.observe(0.05)
        histogram.observe(5)
        gauge = registry.gauge("queue", "Queue depth", ["kind"])
        gauge.labels(kind="email").set(-2.5)
        summary = registry.summary("size", "Size", quantiles=[0.5])
        for value in range(10):
            summary.observe(value)

        text = render_text(registry.collect())
        assert render_text(parse_text(text)) == text

    @pytest.mark.parametrize(
        "value", [0, 1, -1, 0.1, 1e-9, 1234567.25, math.inf, -math.inf]
    )
    def test_values_survive_text(self, value):
        text = render_text([family(samples=[Sample("m", {}, value)])])
        assert parse_text(text)[0].samples[0].value == value

    @pytest.mark.parametrize(
        "label", ['x"y', "a\\b", "line\nline", "", "a,b", "{}", "é"]
    )
    def test_label_values_survive_text(self, label):
        text = render_text([family(samples=[Sample("m", {"a": label}, 1)])])
        assert parse_text(text)[0].samples[0].labels["a"] == label

    def test_help_survives_text(self):
        text = render_text([family(help='a "quoted" \\ thing', samples=[])])
        assert parse_text(text)[0].help == 'a "quoted" \\ thing'
