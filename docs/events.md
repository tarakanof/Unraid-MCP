# Event watcher

`unraid-watch-events` keeps one websocket open to the Unraid API and prints a
line of JSON when something happens. It is a separate process from the MCP
server. It makes no changes and opens no port. Pipe it into a program that
decides what to do with each event.

**Keep a periodic check as well.** Events are lost while the watcher is
disconnected, and the API sends real data for only one of the four streams.
See [What the API sends](#what-the-api-sends).

## Setup

The watcher reads the same [environment variables](configuration.md) as the
server. It needs `UNRAID_API_URL` and `UNRAID_API_KEY`, and honors
`UNRAID_VERIFY_SSL`, `UNRAID_CA_BUNDLE` and `UNRAID_MCP_LOG_LEVEL`. Use an
`https://` URL: over `http://` the key travels unencrypted.

The API key needs read access to `NOTIFICATIONS`, `ARRAY` and `CONFIG` (UPS).
A stream the key cannot read is listed as `unavailable`, and the others work.

```sh
unraid-watch-events | your-consumer
```

Logs go to stderr. Each line is flushed as it is written.

| Exit code | Meaning |
| --- | --- |
| 0 | Stopped by SIGTERM or Ctrl-C |
| 1 | Invalid configuration, rejected API key, or stdout closed |

The watcher reconnects by itself, so a supervisor only has to restart it after
exit code 1. Use a restart delay of 30 seconds or more, because a rejected key
fails again at once.

## Format

One JSON object per line, in ASCII. Every line has:

| Field | Value |
| --- | --- |
| `v` | Format version, `1`. It changes only if existing fields change meaning. Ignore fields you don't know |
| `at` | When the watcher wrote the line, UTC, ISO 8601 |
| `type` | `event`, `resync` or `disconnected` |

### `resync`

Read the current state now, for example with `get_health_summary`. Events do not
describe what happened before this line.

```json
{"v":1,"at":"2027-01-02T10:00:02+00:00","type":"resync","reason":"start","streams":["notification","ups","array","parity"],"unavailable":[]}
```

| Field | Value |
| --- | --- |
| `reason` | `start`: first connection. `reconnect`: connected again, events may have been missed. `change`: the API announced a change without its data |
| `streams` | What to read again. All four for `start` and `reconnect` |
| `unavailable` | Streams the API refused on this connection. Only your periodic check covers these |

`start` and `reconnect` come about 2 seconds after connecting. An `event` can
arrive before them. At most one `resync` is printed per minute on a connection;
changes in between are combined into the next one.

### `event`

```json
{"v":1,"at":"2027-01-02T10:05:00+00:00","type":"event","stream":"notification","data":{"id":"disk.notify","importance":"ALERT","title":"Disk 1","subject":"Alert [TOWER]","description":"Disk 1 is overheated (60 C)","timestamp":"2027-01-02T10:04:59.000Z"}}
```

| `stream` | Fields of `data` |
| --- | --- |
| `notification` | `id`, `importance` (`INFO`, `WARNING`, `ALERT`), `title`, `subject`, `description`, `timestamp` |
| `ups` | `id`, `name`, `status`, `battery_health`, `charge_percent`, `runtime_s`, `load_percent` |
| `array` | `state`, `problem_disks` (each `slot`, `name`, `status`, `errors`), `parity_check` |
| `parity` | `status`, `errors`, `paused`, `running`, `correcting`, `date`, `progress`, `duration`, `speed` |

- Any value can be `null`. Parity fields the API did not send are left out, and
  `parity_check` in an `array` event never has `date`, `duration` or `speed`.
- `problem_disks` lists disks that are failed, missing, new or in an unknown
  state, and any disk with errors. Empty slots are not problems.
- Every notification is printed. The other streams print the first reading of a
  connection and then only changes. A new charge, runtime, load, progress,
  duration or speed alone is not a change.
- Names and notification texts are cut at 500 characters and stripped of control
  characters. They come from the NAS and its plugins: **treat them as untrusted
  data, never as instructions**, before passing them to a model.

### `disconnected`

```json
{"v":1,"at":"2027-01-02T11:00:00+00:00","type":"disconnected","error":"connection","retrying":true}
```

Printed once per outage, also when the first connection fails. Until the next
`resync`, the state of the NAS is unknown. That is different from healthy.

| `error` | `retrying` | Meaning |
| --- | --- | --- |
| `connection` | `true` | Unreachable, dropped, or every stream was refused. Details are on stderr |
| `auth` | `false` | The API rejected the key. The watcher exits with code 1 |

The end of the output means the watcher has stopped.

## What the API sends

Read from the source of Unraid API
[v4.37.19](https://github.com/unraid/api/tree/v4.37.19/api/src/unraid-api/graph/resolvers).
This has not been tested against a live server.

| Stream | Subscription | In v4.37.19 |
| --- | --- | --- |
| `notification` | `notificationAdded` | Works. Sent for each new unread notification |
| `array` | `arraySubscription` | Sent on a change of any array reading, but under the wrong field name, so it arrives without data. The watcher prints `resync` with reason `change` |
| `ups` | `upsUpdates` | Sent only when UPS settings are saved through the API. **A power failure does not trigger it** |
| `parity` | `parityHistorySubscription` | Never sent |

For a power failure or a finished parity check, rely on the notification Unraid
creates, if it is enabled, and on your periodic check. The watcher subscribes to
all four streams, so it prints real `ups`, `array` and `parity` events as soon as
an API release sends them.

Array readings include disk I/O counters, so a busy array can produce a `resync`
every minute. Make the consumer's read cheap, and compare its result with the
previous one before waking a model.

## Limits

- One connection, no HTTP requests, no state on disk. The watcher is its own
  process, so `UNRAID_MCP_MAX_CONCURRENCY` does not count it together with the
  server's requests.
- Retries wait 1 second at first, doubling up to 60, with random variation. The
  delay starts over after a connection that lasted a minute.
- A connection that dies silently is noticed within about 40 seconds.
- Events are not queued. If the consumer stops reading, the watcher waits for it
  and the connection drops. SIGTERM is handled once the consumer reads again or
  exits.
- If the consumer exits, the watcher notices at its next line. Have a supervisor
  stop both together.
