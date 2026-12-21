"""Names, validated where they are declared."""

import pytest

from metrics_registry import (
    MetricNameError,
    RESERVED_LABELS,
    check_label_names,
    check_metric_name,
    label_key,
    normalise_labels,
)


class TestMetricNames:
    @pytest.mark.parametrize(
        "name", ["a", "_a", ":a", "http_requests_total", "a:b_c", "a1"]
    )
    def test_valid(self, name):
        assert check_metric_name(name) == name

    @pytest.mark.parametrize("name", ["", "1a", "a-b", "a b", "a.b", "a!"])
    def test_invalid(self, name):
        with pytest.raises(MetricNameError):
            check_metric_name(name)

    def test_a_dotted_name_gets_a_suggestion(self):
        """The common mistake from systems that use dots."""
        with pytest.raises(MetricNameError, match="did you mean 'http_requests'"):
            check_metric_name("http.requests")

    def test_names_are_not_silently_normalised(self):
        """Two modules declaring 'http.requests' and 'http_requests' must not
        quietly become one metric with both their values summed."""
        with pytest.raises(MetricNameError):
            check_metric_name("http.requests")


class TestLabelNames:
    def test_order_is_preserved(self):
        assert check_label_names(["z", "a"]) == ("z", "a")

    @pytest.mark.parametrize("name", ["", "1a", "a-b", "a:b"])
    def test_invalid(self, name):
        with pytest.raises(MetricNameError):
            check_label_names([name])

    def test_a_colon_is_allowed_in_a_metric_but_not_a_label(self):
        check_metric_name("a:b")
        with pytest.raises(MetricNameError):
            check_label_names(["a:b"])

    @pytest.mark.parametrize("name", sorted(RESERVED_LABELS))
    def test_reserved_labels_are_refused(self, name):
        """They would collide with the one the exposition itself adds."""
        with pytest.raises(MetricNameError, match="reserved by the exposition"):
            check_label_names([name])

    def test_double_underscore_is_refused(self):
        with pytest.raises(MetricNameError, match="reserved for the collector"):
            check_label_names(["__name"])

    def test_a_duplicate_is_refused(self):
        with pytest.raises(MetricNameError, match="declared twice"):
            check_label_names(["a", "b", "a"])

    def test_the_metric_is_named_in_the_error(self):
        with pytest.raises(MetricNameError, match="on 'm'"):
            check_label_names(["le"], metric="m")


class TestNormaliseLabels:
    def test_values_are_stringified_in_declared_order(self):
        result = normalise_labels(("b", "a"), {"a": 1, "b": 2}, metric="m")
        assert list(result.items()) == [("b", "2"), ("a", "1")]

    def test_a_missing_label_is_refused(self):
        with pytest.raises(MetricNameError, match="missing code"):
            normalise_labels(("method", "code"), {"method": "GET"}, metric="m")

    def test_an_extra_label_is_refused(self):
        """A varying label set makes series that cannot be summed."""
        with pytest.raises(MetricNameError, match="unexpected extra"):
            normalise_labels(("a",), {"a": 1, "extra": 2}, metric="m")

    def test_both_problems_are_reported_together(self):
        with pytest.raises(MetricNameError, match="missing b; unexpected c"):
            normalise_labels(("a", "b"), {"a": 1, "c": 2}, metric="m")

    def test_the_declared_labels_are_listed(self):
        with pytest.raises(MetricNameError, match="declared labels: a, b"):
            normalise_labels(("a", "b"), {}, metric="m")

    def test_none_is_refused_with_a_reason(self):
        with pytest.raises(MetricNameError, match="absent dimension is not"):
            normalise_labels(("a",), {"a": None}, metric="m")

    def test_booleans_are_written_the_way_every_other_language_writes_them(self):
        """Python prints True; a dashboard joining it with 'true' finds neither."""
        result = normalise_labels(("ok",), {"ok": True}, metric="m")
        assert result == {"ok": "true"}
        assert normalise_labels(("ok",), {"ok": False}, metric="m") == {"ok": "false"}

    def test_a_metric_with_no_labels_accepts_nothing(self):
        assert normalise_labels((), {}, metric="m") == {}


class TestLabelKey:
    def test_insertion_order_does_not_change_identity(self):
        """Otherwise one series becomes two, each with half the data."""
        first = label_key({"method": "GET", "code": "200"})
        second = label_key({"code": "200", "method": "GET"})
        assert first == second

    def test_different_values_are_different_keys(self):
        assert label_key({"a": "1"}) != label_key({"a": "2"})

    def test_the_key_is_hashable(self):
        assert len({label_key({"a": "1"}), label_key({"a": "1"})}) == 1
