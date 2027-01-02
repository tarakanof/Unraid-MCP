# Storage history

`get_storage_history` shows how the array's used space has changed and estimates
when it will be full. It is off by default. The Unraid API has no capacity
history, so the server keeps its own samples in a local SQLite file.

## Turn it on

Set `UNRAID_MCP_HISTORY_PATH` to an absolute file path. Its directory must already
exist and be writable by the server, because SQLite also creates a temporary
journal beside the file. The server creates the file when it saves the first sample.

The supplied Compose file runs as user 10001 with a read-only filesystem, so
history needs a writable volume:

```sh
mkdir -p /mnt/user/appdata/unraid-mcp/history
chown 10001 /mnt/user/appdata/unraid-mcp/history
```

```yaml
    environment:
      UNRAID_MCP_HISTORY_PATH: "/history/history.db"
    volumes:
      - /mnt/user/appdata/unraid-mcp/history:/history
```

## Sampling

- **When.** A sample is saved when `get_watch_status` runs and returns array
  capacity. Nothing runs in the background, so schedule that tool at least daily.
- **How often.** The first sample of each clock hour is kept and later ones are
  ignored. Polling every five minutes still stores at most 24 samples a day.
- **What is skipped.** Missing, partial or impossible readings, including the zero
  total of a stopped array.
- **How long.** Samples older than 365 days are deleted when a new one is saved.
  That is at most about 8,800 rows per server.
- **What is stored.** The time, the total, used and free bytes, and a SHA-256 hash
  of the API host, port and path. No API key, address, disk or share name is
  written. Someone who guesses the address could confirm it against the hash.

Samples belong to the configured `UNRAID_API_URL`. Changing its host, port or path
starts a new history, and the old samples expire normally. Several server
processes can share one file.

## Result

`days` (1 to 365, default 30) sets the period. The tool reads only the local file
and makes no request to Unraid.

| Field | Meaning |
| --- | --- |
| `sample_count` | Samples in the period |
| `resized_samples_excluded` | Samples left out of growth and forecast because the array had a different size |
| `latest` | Newest sample in the period, with its time and `used_pct`. It can be older than the live value |
| `growth.change` | Used space in the last comparable sample minus the first. Negative when space was freed |
| `growth.span_days` | Time between those two samples |
| `growth.per_day` | Typical daily growth. Absent until there is enough data for a forecast |
| `forecast` | See below |
| `samples` | Up to 30 samples spread evenly over the period, always with the first and last |

Times are UTC. Sizes have `bytes` and `human`. Empty fields are left out of the
text result.

## Forecast

`forecast.status` says whether there is a date. `forecast.reason` explains it in
words. Only `ok` has `days_to_full`, `full_at` and `days_to_full_range`.

| Status | Meaning |
| --- | --- |
| `ok` | Growth is consistent enough to project |
| `full` | The latest sample has no free space |
| `not_growing` | Typical daily growth is zero or negative |
| `unreliable` | Used space typically grows, but too unevenly to project |
| `beyond_horizon` | More than 5 years away at the typical rate |
| `insufficient_data` | No samples, the latest is more than 2 days old, or too few days are covered |

A forecast needs samples on at least 7 different UTC days, with at least 7 days
between the first and last. Use `days` of 8 or more.

**Typical daily growth** uses the last sample of each UTC day. It is the median of
the growth rates between every pair of days at least 12 hours apart (the Theil-Sen
estimator). Gaps and irregular polling are fine. One large copy or cleanup has
little effect.

**Reliability.** If a quarter or more of those rates are zero or negative, the
status is `unreliable`. Otherwise `days_to_full_range` gives the dates from the
faster and slower quartile rates. It describes past variation and is not a
confidence interval. Its `latest` is absent when it is more than 5 years away.

**Resizing.** Adding, removing or replacing a disk changes used space for reasons
other than growth. Only samples whose total is within 0.1% of the latest total are
compared, so a resize usually restarts the 7-day wait. A disk that is briefly
unmounted only drops the samples taken meanwhile.

The forecast covers the array as a whole, as Unraid reports it. One data disk or a
cache pool can fill up much earlier.

## When storage fails

A sample that can't be saved is logged as a warning, and `get_watch_status` still
answers. `get_storage_history` returns an error that asks you to check the
setting. Neither shows the path. If no file exists yet, the result is an empty
history. File access runs off the event loop and callers wait at most 5 seconds.

To clear the history, stop the server and delete the file.
