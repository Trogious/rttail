# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

Two standalone Python 3 scripts, no package and no build step:

- `server.py` — a TLS server (client certificates required) speaking JSON-RPC 2.0, in front of a PostgreSQL
  database with a `torrent` table and a `downloaded_queue` table.
- `client.py` — lists torrents, shows the queue, and in daemon mode downloads what the server announces.

They are deployed on different machines and updated separately, so **the wire protocol described below must
stay compatible in both directions**. The only third-party dependency is `psycopg2` (server only).

`start_server.sh` / `start_client.sh` are configuration templates with placeholder values; all configuration
is `RTT_*` environment variables, read when the script is imported. Certificates (`*.pem`, `*.key`) are
git-ignored.

## Commands

```sh
./start_server.sh                 # run the server        (python3 ./server.py)
./start_server.sh -q NAME...      # queue NAME, then run RTT_NOTIFY_CMD (normally: start_client.sh -n)
./start_server.sh --purge         # empty the queue
./start_client.sh [LIMIT]         # latest LIMIT (10) rows of `torrent`
./start_client.sh -q [LIMIT]      # latest LIMIT (10) rows of `downloaded_queue`
./start_client.sh -n              # notify_d: have the server announce the queue to the subscribed clients
./start_client.sh -r              # ask the subscribed clients for their free space (appears in the server log)
./start_client.sh -d              # daemon: subscribe, download what is announced, reconnect forever

python3 tests/test_e2e.py                               # all tests, about two minutes
python3 tests/test_e2e.py -v SubscribeTest              # one class
python3 tests/test_e2e.py SubscribeTest.test_notify     # one test
RTT_TEST_PYTHON=/path/to/python3.8 python3 tests/test_e2e.py   # run the two programs with another interpreter
```

The tests need `psycopg2`, the PostgreSQL server programs (`initdb`, `pg_ctl`; `RTT_TEST_PG_BIN` if not found)
and the `openssl` command. They create their own database cluster and certificates in a temporary directory.
More `RTT_TEST_*` settings (e.g. testing an old `client.py` against the current `server.py`) are listed at
the top of `tests/test_e2e.py`. There is no linter configuration.

The code runs on Python 3.8 to 3.15, with OpenSSL and LibreSSL (`ssl.wrap_socket()` is gone since 3.12; the
tests run both programs with `-W error`, so a deprecation warning fails them).

## How the pieces work together

1. Something (e.g. a torrent client's "finished" hook) runs `server.py -q NAME`: one row is inserted into
   `downloaded_queue`, then `RTT_NOTIFY_CMD` is run.
2. That command is `client.py -n`, which sends `notify_d` to the running server.
3. The server sends **the whole queue** to every subscribed connection (`client.py -d`).
4. Each daemon downloads the entries whose `downloaded_at` is newer than the number in `RTT_LATEST_FILE`
   (its only state), by running `RTT_DOWNLOAD_CMD <entry>` in `RTT_CHDIR`, and stores the newest value.
   A client that subscribes is sent the queue right away, so nothing is missed while it was not connected.

### Wire protocol

- client → server: bare JSON-RPC request objects, nothing around them. A single space is the heartbeat of a
  daemon (every `RTT_SOCKET_TIMEOUT` seconds); the server skips whitespace between requests.
- server → client: `Content-Length: <bytes>\r\n\r\n<json>`. Every message begins a new TLS record, and no record
  holds parts of two messages: clients before the Content-Length reader take whatever one read returns as the
  start of a message.

| method | who | answer |
| --- | --- | --- |
| `list`, `show_queue` (`params.limit`) | any certificate of the CA | `result.torrents` / `result.queue` |
| `subscribe` | write-authorized | `result.subscribed`, then the queue as a `notify_d` message if it is not empty |
| `notify_d` | write-authorized | `result.notified` (count); subscribers get `result.notify_d` (the queue) under the notifier's `id` |
| `request_space_report` | write-authorized | `result.requested` (count); subscribers get a *request* `report_space` (id 1) |
| `space_report` (`params.space`, `params.unit`) | any | none: it is the daemon's reply to `report_space`, sent as a request |

"Write-authorized" means the `emailAddress` of the certificate subject is in `RTT_WRITE_ALLOWED_EMAILS`.
Errors are JSON-RPC error objects: -32700, -32600 (the connection is closed after these two when the input
cannot be a request), -32601, -32602, -32000 database, -32001 not authorized.

Behaviour of versions before the error objects existed, which both sides still have to cope with:
old `client.py -n`/`-r` sends its request and closes without reading; old servers never answer
`notify_d`/`request_space_report` (the client waits `RTT_ACK_TIMEOUT` in total and then takes it as done), send
broadcasts to every connection (the one-shot client skips messages which are not its answer), and stop
serving everybody while one client's request is incomplete, unknown or not allowed.

### server.py

One thread, one `select()` loop, every socket non-blocking — including the TLS handshake and sending.
State per connection is a `Client` object: handshake deadline, received text not yet forming a request,
complete requests not answered yet, messages not yet taken by the client (`out`) with a deadline, what the
TLS layer is waiting for (`want`), `subscribed`, `write_auth`. Each round of the loop answers at most one
request per client, and none for a client that has not taken its previous answer; nothing more is read from a
client while it has requests waiting. **Never add a call that waits for one client, and never do for one
client all it asks for at once**: those were the ways a single connection could stop or exhaust the server.
Database access is the exception: synchronous, a new connection per request. `RTT_DB_NAME`, `RTT_DB_USER` and
`RTT_DB_PASS` are spliced into a libpq connection string unquoted, as they always were (existing
configurations may quote a password for that, or append settings such as `host=`); what is not set there,
libpq takes from its defaults and the `PG*` variables.

Things that are easy to break:

- `get_stamps()` makes `downloaded_at` strictly increasing along the queue (entries of the same second get
  the next free second). Clients skip everything not newer than their stored value, so equal values mean
  entries that are never downloaded. The conversion itself must not change either, or stored values of
  deployed clients no longer match. After N entries of one second the announced values are up to N-1 seconds
  ahead of the clock; that is why `purge()` waits (up to a minute) until the clock is past the last announced
  value before it deletes. Rows deleted in any other way can make clients skip what is queued right afterwards.
- `get_show_queue()` casts to `timestamptz` before taking the epoch, which is right for both a `timestamp` and
  a `timestamptz` column; the schema is not in this repository (the tests create it both ways).
- The TLS context is built for every connection, so renewed certificate files are used without a restart.
- An exception while serving a client drops that client only. If `main()` itself fails (e.g. the port is
  taken) it is started again after 60 seconds.

### client.py

- One-shot modes use a blocking socket with `RTT_SOCKET_TIMEOUT` and exit with 0, 1 (failed) or 2 (usage).
- The daemon `select()`s on the socket and on a wake-up pipe written by signals (so SIGTERM/SIGINT/SIGUSR1
  stop it at once; while it is connecting the signal handler raises `Stopped` instead), sends the heartbeat
  when nothing arrived, and reconnects after `RTT_SOCKET_TIMEOUT`.
- Each announcement with new entries starts one `Downloader` thread; entries of one announcement are
  downloaded in order, separate announcements at the same time. The stored value is written before the
  download starts: a failed download is logged, not repeated. A stopping daemon finishes running downloads.
- `RTT_DOWNLOAD_CMD` is not in this repository. Its contract: it gets the entry as **one shell word**
  (`shlex.quote`), because it hands its argument to a shell (e.g. a remote one). Do not pass the raw name.
- The server certificate must be signed by `RTT_CA_FILE`; with `RTT_SERVER_NAME` set it must also match that
  name (off by default: existing server certificates may not carry the name the client connects to).
- The download command runs with `cwd=RTT_CHDIR`; the process itself never changes directory, so relative
  paths in the configuration stay valid. Earlier versions did change into it, and from then on kept a relative
  `RTT_LATEST_FILE` there: `get_latest_tstamp()` still reads that copy too and takes the newer value.

### Settings not in the launchers

`RTT_HANDSHAKE_TIMEOUT` (5) and `RTT_SEND_TIMEOUT` (10) on the server: how long a connection may take for the
TLS handshake, and how long a client may leave its data unread before it is dropped.
