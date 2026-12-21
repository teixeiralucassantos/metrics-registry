"""The four metric types."""

import math
import threading

import pytest

from metrics_registry import (
    CardinalityError,
    Counter,
    Gauge,
    Histogram,
    MetricError,
    MetricNameError,
    Summary,
)


def value_of(metric, **labels):
    samples = {
        tuple(sorted(s.labels.items())): s.value for s in metric.collect()
    }
    return samples[tuple(sorted({k: str(v) for k, v in labels.items()}.items()))]


class TestCounter:
    def test_starts_at_zero_and_is_exposed(self):
        """An absent counter and a zero counter look the same on a graph and
        mean opposite things: no traffic, or no deploy."""
        counter = Counter("c")
        assert counter.value == 0
        assert len(counter.collect()) == 1

    def test_inc_defaults_to_one(self):
        counter = Counter("c")
        counter.inc()
        assert counter.value == 1

    def test_inc_accepts_an_amount(self):
        counter = Counter("c")
        counter.inc(2.5)
        assert counter.value == 2.5

    def test_a_negative_increment_is_refused(self):
        with pytest.raises(MetricError, match="cannot decrease"):
            Counter("c").inc(-1)

    def test_nan_is_refused(self):
        with pytest.raises(MetricError, match="NaN"):
            Counter("c").inc(math.nan)

    def test_zero_is_allowed(self):
        """Useful for declaring a series without changing it."""
        counter = Counter("c")
        counter.inc(0)
        assert counter.value == 0

    def test_the_sample_name_gains_total(self):
        assert Counter("c").collect().samples[0].name == "c_total"

    def test_reset_zeroes_every_series(self):
        counter = Counter("c", labelnames=["a"])
        counter.labels(a="1").inc()
        counter.reset()
        assert value_of(counter, a=1) == 0

    def test_count_exceptions_counts_and_reraises(self):
        counter = Counter("errors")
        with pytest.raises(ValueError):
            with counter.count_exceptions():
                raise ValueError("boom")
        assert counter.value == 1

    def test_count_exceptions_ignores_other_types(self):
        counter = Counter("errors")
        with pytest.raises(ValueError):
            with counter.count_exceptions(KeyError):
                raise ValueError("boom")
        assert counter.value == 0

    def test_count_exceptions_never_swallows(self):
        """A metric that silences an exception causes an outage."""
        counter = Counter("errors")
        with pytest.raises(KeyError):
            with counter.count_exceptions(KeyError):
                raise KeyError("boom")

    def test_a_clean_block_counts_nothing(self):
        counter = Counter("errors")
        with counter.count_exceptions():
            pass
        assert counter.value == 0

    def test_increments_are_not_lost_under_threads(self):
        """``+=`` on a float is not atomic across bytecode boundaries."""
        counter = Counter("c")
        threads = [
            threading.Thread(target=lambda: [counter.inc() for _ in range(2000)])
            for _ in range(8)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert counter.value == 16000


class TestGauge:
    def test_set_inc_and_dec(self):
        gauge = Gauge("g")
        gauge.set(5)
        gauge.inc(2)
        gauge.dec(3)
        assert gauge.value == 4

    def test_a_gauge_may_go_negative(self):
        gauge = Gauge("g")
        gauge.dec()
        assert gauge.value == -1

    def test_set_to_current_time_is_a_recent_timestamp(self):
        import time

        gauge = Gauge("g")
        before = time.time()
        gauge.set_to_current_time()
        assert before <= gauge.value <= time.time()

    def test_track_inprogress_rises_and_falls(self):
        gauge = Gauge("g")
        with gauge.track_inprogress():
            assert gauge.value == 1
        assert gauge.value == 0

    def test_track_inprogress_decrements_even_on_an_exception(self):
        """Otherwise the gauge stays high exactly when something is wrong."""
        gauge = Gauge("g")
        with pytest.raises(ValueError):
            with gauge.track_inprogress():
                raise ValueError
        assert gauge.value == 0

    def test_track_inprogress_works_with_labels(self):
        gauge = Gauge("g", labelnames=["kind"])
        with gauge.track_inprogress(kind="x"):
            assert value_of(gauge, kind="x") == 1
        assert value_of(gauge, kind="x") == 0

    def test_the_sample_name_is_the_metric_name(self):
        assert Gauge("g").collect().samples[0].name == "g"


class TestHistogram:
    def test_buckets_are_cumulative(self):
        histogram = Histogram("h", buckets=[1, 2, 3])
        for value in [0.5, 1.5, 2.5, 10]:
            histogram.observe(value)
        counts = {
            s.labels["le"]: s.value
            for s in histogram.collect()
            if s.name.endswith("_bucket")
        }
        assert counts == {"1.0": 1, "2.0": 2, "3.0": 3, "+Inf": 4}

    def test_the_infinity_bucket_is_added(self):
        """Without it the slowest observations are in _count but no bucket,
        so every quantile estimate silently excludes them."""
        assert math.inf in Histogram("h", buckets=[1]).buckets

    def test_buckets_are_sorted_and_deduplicated(self):
        assert Histogram("h", buckets=[2, 1, 2]).buckets == (1.0, 2.0, math.inf)

    def test_an_already_terminated_list_is_not_doubled(self):
        assert Histogram("h", buckets=[1, math.inf]).buckets == (1.0, math.inf)

    def test_an_empty_bucket_list_is_refused(self):
        with pytest.raises(MetricError, match="at least one bucket"):
            Histogram("h", buckets=[])

    def test_a_nan_bound_is_refused(self):
        with pytest.raises(MetricError, match="NaN"):
            Histogram("h", buckets=[1, math.nan])

    def test_sum_and_count(self):
        histogram = Histogram("h", buckets=[1])
        histogram.observe(0.5)
        histogram.observe(1.5)
        assert histogram.count == 2
        assert histogram.sum == 2.0

    def test_a_bound_is_inclusive(self):
        """``le`` means less-than-or-equal; an exclusive bound would put an
        observation exactly at the alert threshold in the wrong bucket."""
        histogram = Histogram("h", buckets=[1])
        histogram.observe(1.0)
        counts = {
            s.labels["le"]: s.value
            for s in histogram.collect()
            if s.name.endswith("_bucket")
        }
        assert counts["1.0"] == 1

    def test_negative_observations_are_counted(self):
        histogram = Histogram("h", buckets=[0, 1])
        histogram.observe(-5)
        assert histogram.count == 1
        assert histogram.sum == -5

    def test_nan_is_refused(self):
        with pytest.raises(MetricError, match="NaN"):
            Histogram("h").observe(math.nan)

    def test_the_infinity_bound_is_written_as_the_format_requires(self):
        """A consumer reading 'inf' drops the whole series."""
        labels = [
            s.labels["le"] for s in Histogram("h", buckets=[1]).collect()
            if s.name.endswith("_bucket")
        ]
        assert "+Inf" in labels and "inf" not in labels

    def test_time_records_a_duration(self):
        histogram = Histogram("h", buckets=[10])
        with histogram.time():
            pass
        assert histogram.count == 1
        assert 0 <= histogram.sum < 1

    def test_time_works_as_a_decorator(self):
        histogram = Histogram("h", buckets=[10])

        @histogram.time()
        def work():
            return 7

        assert work() == 7
        assert histogram.count == 1

    def test_counts_stay_consistent_under_threads(self):
        histogram = Histogram("h", buckets=[0.5, 1])
        def observe():
            for _ in range(1000):
                histogram.observe(0.25)
        threads = [threading.Thread(target=observe) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert histogram.count == 6000
        buckets = [
            s.value for s in histogram.collect() if s.name.endswith("_bucket")
        ]
        assert buckets == [6000, 6000, 6000]


class TestSummary:
    def test_count_and_sum(self):
        summary = Summary("s")
        for value in [1, 2, 3]:
            summary.observe(value)
        assert summary.count == 3
        assert summary.sum == 6

    def test_quantiles_over_the_window(self):
        summary = Summary("s", quantiles=[0.5])
        for value in range(1, 101):
            summary.observe(value)
        assert summary.quantile(0.5) == pytest.approx(50.5)

    def test_the_window_bounds_what_quantiles_see(self):
        """The limitation is real and is named rather than hidden."""
        summary = Summary("s", window=10)
        for value in range(1000):
            summary.observe(value)
        assert summary.count == 1000
        assert summary.quantile(0.5) == pytest.approx(994.5)

    def test_an_empty_summary_has_no_quantile(self):
        assert Summary("s").quantile(0.5) is None

    def test_no_quantile_samples_are_emitted_when_empty(self):
        """Emitting 0 would read as 'instant', the opposite of 'unknown'."""
        names = [s.labels.get("quantile") for s in Summary("s").collect()]
        assert set(names) == {None}

    def test_a_single_observation_is_every_quantile(self):
        summary = Summary("s")
        summary.observe(7)
        assert summary.quantile(0.5) == 7
        assert summary.quantile(0.99) == 7

    @pytest.mark.parametrize("quantile", [0, 1, -0.1, 1.5])
    def test_quantiles_outside_the_open_interval_are_refused(self, quantile):
        with pytest.raises(MetricError, match="outside"):
            Summary("s", quantiles=[quantile])

    def test_a_negative_window_is_refused(self):
        with pytest.raises(MetricError, match="negative"):
            Summary("s", window=-1)

    def test_a_zero_window_keeps_count_and_sum_only(self):
        summary = Summary("s", window=0)
        summary.observe(5)
        assert summary.count == 1 and summary.sum == 5
        assert summary.quantile(0.5) is None


class TestLabels:
    def test_each_label_set_is_its_own_series(self):
        counter = Counter("c", labelnames=["method"])
        counter.labels(method="GET").inc()
        counter.labels(method="POST").inc(5)
        assert value_of(counter, method="GET") == 1
        assert value_of(counter, method="POST") == 5

    def test_the_same_label_set_returns_the_same_child(self):
        counter = Counter("c", labelnames=["a"])
        assert counter.labels(a="1") is counter.labels(a="1")

    def test_positional_label_values_follow_declaration_order(self):
        counter = Counter("c", labelnames=["method", "code"])
        counter.labels("GET", 200).inc()
        assert value_of(counter, method="GET", code=200) == 1

    def test_mixing_positional_and_named_is_refused(self):
        counter = Counter("c", labelnames=["a", "b"])
        with pytest.raises(MetricError, match="not both"):
            counter.labels("1", b="2")

    def test_the_wrong_number_of_positional_values_is_refused(self):
        counter = Counter("c", labelnames=["a", "b"])
        with pytest.raises(MetricNameError, match="takes 2 label value"):
            counter.labels("1")

    def test_a_labelled_metric_refuses_the_unlabelled_api(self):
        counter = Counter("c", labelnames=["a"])
        with pytest.raises(MetricError, match="use .labels"):
            counter.inc()

    def test_remove_drops_one_series(self):
        counter = Counter("c", labelnames=["a"])
        counter.labels(a="1").inc()
        counter.labels(a="2").inc()
        assert counter.remove(a="1")
        assert counter.series_count == 1

    def test_removing_an_absent_series_reports_false(self):
        assert not Counter("c", labelnames=["a"]).remove(a="1")

    def test_clear_drops_every_series(self):
        counter = Counter("c", labelnames=["a"])
        counter.labels(a="1").inc()
        counter.clear()
        assert counter.series_count == 0

    def test_clear_restores_the_single_series_of_an_unlabelled_metric(self):
        counter = Counter("c")
        counter.inc()
        counter.clear()
        assert counter.value == 0
        assert counter.series_count == 1


class TestCardinality:
    def test_series_are_capped(self):
        """A label fed from user input exhausts any limit; the fix is the
        label, and the metric says so rather than taking down the process."""
        counter = Counter("c", labelnames=["path"], max_series=5)
        for index in range(5):
            counter.labels(path=f"/p{index}").inc()
        with pytest.raises(CardinalityError, match="already has 5 series"):
            counter.labels(path="/p5")

    def test_refusals_are_counted(self):
        counter = Counter("c", labelnames=["a"], max_series=1)
        counter.labels(a="1").inc()
        for value in ["2", "3"]:
            with pytest.raises(CardinalityError):
                counter.labels(a=value)
        assert counter.refused_series == 2

    def test_an_existing_series_still_works_at_the_limit(self):
        counter = Counter("c", labelnames=["a"], max_series=1)
        counter.labels(a="1").inc()
        counter.labels(a="1").inc()
        assert value_of(counter, a="1") == 2

    def test_clear_resets_the_refusal_count(self):
        counter = Counter("c", labelnames=["a"], max_series=1)
        counter.labels(a="1").inc()
        with pytest.raises(CardinalityError):
            counter.labels(a="2")
        counter.clear()
        assert counter.refused_series == 0

    def test_a_zero_limit_is_refused(self):
        with pytest.raises(MetricError, match="at least 1"):
            Counter("c", max_series=0)


class TestFamilies:
    def test_series_count_is_not_the_sample_count(self):
        """One histogram series is many samples and must not read as
        a cardinality problem."""
        histogram = Histogram("h", buckets=[1, 2, 3])
        histogram.observe(1)
        family = histogram.collect()
        assert family.series_count == 1
        assert len(family) == 6

    def test_help_defaults_to_the_name(self):
        assert Counter("c").collect().help == "c"

    def test_bucket_labels_do_not_inflate_the_series_count(self):
        """A real bug: every cardinality figure was wrong by the bucket count."""
        histogram = Histogram("h", labelnames=["method"], buckets=[1, 2, 3])
        histogram.labels(method="GET").observe(1)
        histogram.labels(method="POST").observe(1)
        assert histogram.collect().series_count == 2

    def test_quantile_labels_do_not_inflate_it_either(self):
        summary = Summary("s", quantiles=[0.5, 0.9, 0.99])
        summary.observe(1)
        assert summary.collect().series_count == 1
