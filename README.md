# metrics-registry

Counters, gauges, histograms and summaries with labels, bounded cardinality,
and a text exposition format that parses back to exactly what it rendered.

## Problem

Instrumenting an application is easy until the parts that are not:

- Two modules declare `requests_total` with different labels, the scrape emits
  two families with one name, and the consumer merges them into numbers that
  belong to neither.
- A label is fed from a URL path. By morning the metric holds 400,000 series
  and the process is out of memory.
- A counter is incremented from eight threads and quietly loses increments,
  rarely enough that nobody notices and often enough that the numbers are
  wrong.
- A histogram's last bucket is 10 seconds, nothing adds `+Inf`, and every
  quantile silently excludes the slow requests — the only ones anyone looks at
  a histogram for.
- A metric is never incremented, so it is absent rather than zero, and the
  graph cannot distinguish "no traffic" from "not deployed".
- Someone writes `true` in one place and `True` in another, and the dashboard
  joining them finds neither.

## Install

```bash
pip install -e ".[dev]"
```

Requires Python 3.10+. No runtime dependencies.

## Usage

```python
from metrics_registry import CollectorRegistry, render_text

registry = CollectorRegistry(namespace="shop", subsystem="api")

requests = registry.counter("requests", "Requests handled", ["method", "code"])
inflight = registry.gauge("requests_inflight", "Requests being handled")
latency  = registry.histogram("request_duration_seconds", "Request duration",
                              ["route"], buckets=[0.01, 0.05, 0.1, 0.5, 1])

with inflight.track_inprogress():
    with latency.labels(route="/checkout").time():
        handle(request)
    requests.labels(method="POST", code=200).inc()

print(render_text(registry.collect()))
```

```
# HELP shop_api_requests Requests handled
# TYPE shop_api_requests counter
shop_api_requests_total{method="POST",code="200"} 1288
shop_api_requests_total{method="GET",code="500"} 54
# HELP shop_api_request_duration_seconds Request duration
# TYPE shop_api_request_duration_seconds histogram
shop_api_request_duration_seconds_bucket{route="/checkout",le="0.01"} 139
shop_api_request_duration_seconds_bucket{route="/checkout",le="0.05"} 734
shop_api_request_duration_seconds_bucket{route="/checkout",le="+Inf"} 1333
shop_api_request_duration_seconds_sum{route="/checkout"} 69.65920096590229
shop_api_request_duration_seconds_count{route="/checkout"} 1333
```

Serve it with `CONTENT_TYPE`, and read it back with `parse_text` — the round
trip is byte-exact and is asserted in the tests.

### Values owned by something else

```python
from metrics_registry import MetricFamily, Sample

registry.register_collector(lambda: [MetricFamily(
    name="shop_api_queue_depth", type="gauge", help="Jobs waiting",
    samples=tuple(Sample("shop_api_queue_depth", {"queue": name}, float(n))
                  for name, n in queue_lengths().items()))])
```

### Context managers

```python
with counter.count_exceptions(TimeoutError): ...   # counts, never swallows
with gauge.track_inprogress(): ...                 # decrements in a finally
with histogram.time(): ...                         # monotonic clock

@histogram.time()
def work(): ...
```

## Decisions worth knowing

**Cardinality is bounded per metric.** Past `max_series`, new label sets are
refused and counted rather than created. A label whose values come from user
input will exhaust any limit, so the error says the fix is the label, not a
higher limit — and the metric degrades instead of the process.

**Every mutation holds a lock.** `+=` on a float is not atomic across the
interpreter's bytecode boundaries. The suite runs eight threads doing 2,000
increments and asserts exactly 16,000.

**A metric with no labels exposes zero immediately.** An absent counter and a
zero counter look identical on a graph and mean opposite things.

**Names are rejected, not normalised.** Turning `http.requests` into
`http_requests` silently means two modules can declare what they think are two
metrics and get one with their values summed. The error suggests the
corrected spelling instead.

**`le` and `quantile` cannot be used as labels.** They would collide with the
ones the exposition itself adds, producing two label sets that look identical
and are not.

**Boolean label values become `true`/`false`.** Python prints `True`; nothing
else does.

**A `None` label value is refused.** An absent dimension is not an empty one;
the metric asks for an explicit `"unknown"`.

**A label set must match the declaration exactly.** Summing over a label that
is sometimes absent silently drops the samples that lack it.

**Label identity ignores insertion order.** `{"method": "GET", "code": "200"}`
is one series, not two with half the data each.

**Histogram buckets are sorted, de-duplicated and terminated with `+Inf`.**
Unsorted bounds make the cumulative counts non-monotonic; a missing `+Inf`
loses the tail.

**Buckets are stored per-bucket and accumulated at collection time.** Storing
them cumulatively would mean touching every bucket above the value on each
observation, and that is the hot path.

**`series_count` excludes `le` and `quantile`.** They distinguish samples
within a series, not series from each other. Counting them was a real bug: a
histogram with four buckets reported five series.

**Summary quantiles are over a bounded window, and say so.** Exact all-time
quantiles need unbounded memory, and streaming estimators are approximate in
ways nobody can explain to the person reading the dashboard. "The median of
the last 1024 requests" is at least a claim that can be stated.

**An empty summary emits no quantile samples.** Emitting `0` would read as
"instant", the opposite of "unknown".

**A raising collector callback is not swallowed.** A scrape that silently
returns half the metrics is worse than one that fails.

**Timers use `perf_counter`.** A clock adjustment mid-block would otherwise
record a negative or absurd duration.

**`count_exceptions` never swallows.** A metric that silences an exception
causes an outage.

## Architecture

| Module          | Responsibility                                          |
| --------------- | ------------------------------------------------------- |
| `names.py`      | Validating metric and label names, and label identity.   |
| `samples.py`    | What a collected metric is: samples and families.        |
| `metrics.py`    | The four types and their per-label-set children.         |
| `registry.py`   | Declaration, duplicate refusal, namespaces, collection.  |
| `exposition.py` | Rendering the text format, and parsing it back.          |

```
src/metrics_registry/
    __init__.py  names.py  samples.py  metrics.py  registry.py  exposition.py
tests/
    test_names.py  test_metrics.py  test_registry.py  test_exposition.py
```

## Tests

```bash
pytest
```

172 tests. The exposition round trip is asserted as a property over values
(including `+Inf`, `-Inf`, `NaN` and tiny floats) and over label values
(including quotes, backslashes, newlines, commas, braces and non-ASCII), not
as a handful of examples.

Bugs they caught:

- **`series_count` counted bucket and quantile labels as dimensions**, so
  every cardinality figure was wrong by the number of buckets — the exact
  conflation its own docstring promised to avoid.

## Known limitations

- **In-process only.** No HTTP server, no push gateway, no multiprocess
  aggregation — `render_text` and `CONTENT_TYPE` are what an endpoint needs,
  but serving is the caller's.
- **One exposition format.** No OpenMetrics, no Protobuf, no JSON.
- **No exemplars, no native histograms, no created timestamps in the output.**
- **Summary quantiles are windowed**, as described above, not all-time.
- **No `Info` or `Enum` metric types**, despite the type name being defined.
- **No automatic process or platform collectors** (CPU, memory, GC).
- **Counters are floats.** Above 2^53 increments of 1 stop registering; that
  is 285 million per second for a year, so it is a documented bound rather
  than a practical one.

## License

MIT — see [LICENSE](LICENSE).
