"""The registry: declaration, duplicates, namespaces, collection."""

import pytest

from metrics_registry import (
    CollectorRegistry,
    Counter,
    Gauge,
    MetricFamily,
    MetricNameError,
    RegistryError,
    Sample,
)


@pytest.fixture
def registry():
    return CollectorRegistry()


class TestDeclaration:
    def test_each_type_can_be_declared(self, registry):
        registry.counter("c", "help")
        registry.gauge("g", "help")
        registry.histogram("h", "help", buckets=[1])
        registry.summary("s", "help")
        assert registry.names() == ["c", "g", "h", "s"]

    def test_a_declared_metric_is_returned(self, registry):
        counter = registry.counter("c")
        counter.inc()
        assert registry.get("c") is counter

    def test_an_unknown_metric_is_none(self, registry):
        assert registry.get("nope") is None

    def test_membership_and_length(self, registry):
        registry.counter("c")
        assert "c" in registry
        assert "nope" not in registry
        assert len(registry) == 1

    def test_an_invalid_name_is_refused_at_declaration(self, registry):
        with pytest.raises(MetricNameError):
            registry.counter("a-b")


class TestDuplicates:
    def test_the_same_name_twice_is_refused(self, registry):
        """Two families with one name are merged into numbers belonging to
        neither declaration."""
        registry.counter("c", labelnames=["a"])
        with pytest.raises(RegistryError, match="already registered as a counter"):
            registry.counter("c")

    def test_the_error_names_the_existing_labels(self, registry):
        registry.counter("c", labelnames=["method", "code"])
        with pytest.raises(RegistryError, match="labels \\(method, code\\)"):
            registry.gauge("c")

    def test_a_different_type_under_one_name_is_refused(self, registry):
        registry.counter("c")
        with pytest.raises(RegistryError):
            registry.gauge("c")

    def test_registering_the_same_object_twice_is_a_no_op(self, registry):
        counter = Counter("c")
        registry.register(counter)
        assert registry.register(counter) is counter

    def test_unregister_frees_the_name(self, registry):
        registry.counter("c")
        assert registry.unregister("c")
        registry.gauge("c")

    def test_unregistering_an_absent_name_reports_false(self, registry):
        assert not registry.unregister("c")


class TestNamespaces:
    def test_a_namespace_prefixes_every_name(self):
        registry = CollectorRegistry(namespace="app")
        counter = registry.counter("requests")
        assert counter.name == "app_requests"

    def test_a_subsystem_is_appended_to_the_namespace(self):
        registry = CollectorRegistry(namespace="app", subsystem="http")
        assert registry.counter("requests").name == "app_http_requests"

    def test_lookup_uses_the_short_name(self):
        registry = CollectorRegistry(namespace="app")
        counter = registry.counter("requests")
        assert registry.get("requests") is counter
        assert "requests" in registry

    def test_an_invalid_namespace_is_refused(self):
        with pytest.raises(MetricNameError):
            CollectorRegistry(namespace="my-app")

    def test_no_namespace_leaves_names_alone(self, registry):
        assert registry.full_name("c") == "c"


class TestCollection:
    def test_families_are_sorted_by_name(self, registry):
        """So two scrapes of unchanged metrics are byte-comparable."""
        registry.counter("z")
        registry.counter("a")
        assert [family.name for family in registry.collect()] == ["a", "z"]

    def test_collection_is_a_snapshot(self, registry):
        counter = registry.counter("c")
        families = registry.collect()
        counter.inc()
        assert families[0].samples[0].value == 0

    def test_series_count_sums_across_metrics(self, registry):
        counter = registry.counter("c", labelnames=["a"])
        counter.labels(a="1").inc()
        counter.labels(a="2").inc()
        registry.gauge("g")
        assert registry.series_count() == 3

    def test_reset_zeroes_without_unregistering(self, registry):
        counter = registry.counter("c")
        counter.inc()
        registry.reset()
        assert counter.value == 0
        assert "c" in registry

    def test_clear_removes_everything(self, registry):
        registry.counter("c")
        registry.clear()
        assert len(registry) == 0

    def test_describe_lists_type_name_and_counts(self, registry):
        registry.histogram("h", buckets=[1])
        text = registry.describe()
        assert "histogram" in text and "h " in text


class TestCollectors:
    def test_a_callback_contributes_families(self, registry):
        def queue_depth():
            return [
                MetricFamily(
                    name="queue_depth",
                    type="gauge",
                    help="jobs waiting",
                    samples=(Sample("queue_depth", {}, 7.0),),
                )
            ]

        registry.register_collector(queue_depth)
        families = {family.name: family for family in registry.collect()}
        assert families["queue_depth"].samples[0].value == 7

    def test_a_callback_is_called_on_every_collection(self, registry):
        calls = []

        def counter():
            calls.append(1)
            return []

        registry.register_collector(counter)
        registry.collect()
        registry.collect()
        assert len(calls) == 2

    def test_a_raising_callback_is_not_swallowed(self, registry):
        """A scrape that silently returns half the metrics is worse than one
        that fails."""

        def broken():
            raise RuntimeError("the queue is gone")

        registry.register_collector(broken)
        with pytest.raises(RuntimeError, match="the queue is gone"):
            registry.collect()

    def test_clear_removes_collectors_too(self, registry):
        registry.register_collector(lambda: [])
        registry.clear()
        assert registry.collect() == []
