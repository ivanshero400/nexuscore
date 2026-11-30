# Telegram command adapter

Run this optional Python process alongside any application using NexusCore. A private Telegram message such as `/command -21` invokes one operator-selected function with `{"args":["-21"]}`. If that function doubles its argument, the adapter replies `-42` in the same private chat. Both the command and the function endpoint are fixed for the lifetime of the process. The bot accepts zero to eight signed 64-bit integers.

## Configure the operator process

1. Publish an isolated integer function in your project and enable its worker. Read its configured arity before exposing the command. [Function setup and a doubling example](../../docs/worker.md)
2. Through your trusted operator backend, use the project editor credential to call `POST /v1/projects/{id}/keys` with `{"role":"function:double"}`, replacing `double` with the chosen function. Give the adapter only this issued function key. The key is opaque and its scope is set by the issuing operation.
3. Choose a Telegram bot with long polling enabled and supply the numeric Telegram user IDs allowed to invoke the operation. Use one adapter per bot. Stop other consumers and resolve any existing webhook before starting polling.
4. Provide the following environment variables through your deployment's secret and configuration facilities, then run `python3 integrations/telegram/adapter.py` from the repository root. Python 3.10+ with the standard library and an up-to-date CA store is sufficient.

| Variable | Value |
| --- | --- |
| `TELEGRAM_BOT_TOKEN` | Secret token for the operator's bot. |
| `TELEGRAM_ALLOWED_USER_IDS` | Comma-separated positive numeric IDs, for example `123456789,246801357`. |
| `NEXUS_URL` | Core origin, for example `http://127.0.0.1:8080` on the same host or a verified HTTPS origin. |
| `NEXUS_PROJECT_ID` | The project's 24-character lowercase hexadecimal ID. |
| `NEXUS_FUNCTION_NAME` | The installed function name, for example `double`. |
| `NEXUS_FUNCTION_KEY` | The dedicated `function:<name>` credential from step 2. |

The polling process checks both the sender ID and the private chat ID. It ignores bot senders, groups, channel posts, edited updates, forwarded messages, arbitrary text and malformed arguments. Its outbound text is a validated integer result. Network calls go directly to `https://api.telegram.org` and the configured core origin. HTTPS uses hostname and certificate verification. Redirects are refused. Plain HTTP is restricted to literal loopback addresses; `localhost` is normalized to IPv4 loopback. Logs contain static operation names, response status and retry delay. Keep both credentials in trusted server-side configuration.

## Delivery behavior

The adapter requests at most eight updates per eight-second long poll. It processes IDs in ascending order, then sends the next offset on its following poll. Polling has a 14-second socket timeout and a 256 KiB response limit. Function and reply requests use six-second socket timeouts and limits of 8 KiB and 16 KiB respectively.

Transient polling and pure-function failures use exponential backoff with jitter up to 60 seconds. A 429 response can extend the wait using a numeric `Retry-After` or Telegram's `parameters.retry_after`; a delay over one day stops the adapter for operator inspection. When the core returns HTTP 503 with structured error code `worker_disabled`, the adapter exits with status 1. Enable the function worker on the core and restart the adapter. The adapter retries `worker_unavailable` and unrecognized core 503 errors with backoff. One temporary failure can delay later commands. A function that rejects its arguments or execution with HTTP 400 or 422 produces no reply. A permanent configuration or polling failure stops the process.

A 429 during reply delivery retries that reply. A connection failure or server error during delivery leaves its outcome uncertain. The adapter advances past that update, so a reply may be lost. Offsets are held in memory and Telegram acknowledges them on the next successful poll. A crash after sending a reply and before acknowledgement can reprocess an update and duplicate its reply. Duplicate function evaluation may produce extra invocation audit entries. Use the adapter for pure computations that tolerate repetition. Telegram limits how long pending updates are retained during outages.

## Test offline

From the repository root run:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s integrations/telegram -p 'test_*.py' -v
```

The suite uses synthetic configuration, mocked HTTP transports and a socket guard. It exercises allowlisting, integer bounds, update ordering, message routing, TLS settings, redirect rejection, response limits, retry timing and uncertain deliveries. It requires no bot account, running core, network access or project credentials.
