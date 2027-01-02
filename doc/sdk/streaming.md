[Documentation](../README.md) > [SDK](README.md) > Streaming

# Streaming

Classes for real-time data streaming from LimaCharlie.

## Spout

`Spout` provides live streaming of events, detections, or audit logs filtered by tag:

```python
from limacharlie.sdk.spout import Spout

spout = Spout(org, "event", tag="vip")
try:
    while True:
        data = spout.get(timeout=5)
        if data is not None:
            process(data)
finally:
    spout.shutdown()
```

### Reuse one Spout, and handle limits

Each Spout holds a temporary output in the organization for as long as it
runs, and organizations have a limit on outputs and live streams. Open one
long-lived Spout per process and reuse it. To collect task responses, give
every task the same investigation ID and filter one Spout on it
(`Spout(org, "event", inv_id=...)`), rather than opening a Spout per command.
Call `shutdown()` when you are done.

If the stream ends, the Spout reconnects on its own. A stream that stayed
up for at least 30 seconds after the server confirmed it reconnects right
away. A failed, empty or short-lived one waits first: the wait starts at
about 1 second and doubles up to 60 seconds, with jitter, and resets once a
stream stays up for 30 seconds. When the server sends a `Retry-After` header
(HTTP 429, or 503 while the stream service restarts), the Spout waits at
least that long.

When the organization is at a limit, the Spout raises `SpoutLimitError` (a
subclass of `ApiError`) instead of retrying in a loop: from the constructor
on HTTP 429, or from `wait_connected()` when the server reports too many
outputs or live streams. `retry_after` carries the server's requested wait
when it sent one. `spout.error` holds the server's error text once a stream
has stopped on an error, and `spout.is_running` is then False.

```python
from limacharlie.errors import SpoutLimitError

try:
    spout = Spout(org, "event", inv_id="my-investigation")
    spout.wait_connected(timeout=10)
except SpoutLimitError as e:
    # Too many streams are open: close some, or wait e.retry_after seconds.
    raise
```

## Firehose

`Firehose` provides high-volume streaming of all data types:

```python
from limacharlie.sdk.firehose import Firehose
```

## See Also

- [CLI: stream](../cli/data-query.md#stream) — CLI equivalents
- [Search & Insight](search-insight.md) — Query historical data
- [Sensors](sensors.md) — Per-sensor event retrieval
