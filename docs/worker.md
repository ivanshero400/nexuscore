# Project functions

Enable the Linux worker by building `go build -o /absolute/path/nexus-worker ./cmd/nexus-worker` and setting `NEXUS_WORKER_BINARY=/absolute/path/nexus-worker` on the API process. The executable path is operator configuration. Without this setting, invocation returns `503 worker_disabled`. Each invocation starts a new interpreter process. With the standard Compose image, set `NEXUS_WORKER_BINARY=/usr/local/bin/nexus-worker` in the private `.env` beside `compose.yaml` and run `docker compose up -d --no-build core` to apply the setting.

## Publish a pricing rule

An operator can define a per-project calculation as an integer expression. For example, a shop can publish a unit price of **125 minor currency units**. Its backend bot supplies a quantity of three and receives a total of 375. The unit price and the positive-quantity requirement live in the project definition. The bot sends one argument. A zero or negative quantity returns HTTP 422 with `function_precondition`.

```json
{
  "resources": [],
  "functions": {
    "quote": {"arity": 1, "expression": "require(arg0 > 0, arg0 * 125)"}
  }
}
```

The [complete example](../examples/price-function/spec.json) targets a fresh development project. On an existing project, merge `functions.quote` into its current complete definition before planning. Schema updates replace the complete definition.

1. With an editor credential, run `nexusctl plan examples/price-function/spec.json`. Review the changes and the returned `base_version`. Apply the reviewed file with `nexusctl apply -base N examples/price-function/spec.json`, substituting that revision for `N`.
2. Issue a **project-scoped** key through `POST /v1/projects/{id}/keys` with `{"role":"function:quote"}`. Put the resulting key in the trusted bot backend's secret store. Configure that process with `NEXUS_URL`, `NEXUS_PROJECT_ID` and `NEXUS_PROJECT_KEY`. Reserve the editor credential for project maintenance.
3. The backend validates the customer's quantity under the shop's rules and calls `POST /v1/projects/{id}/functions/quote` with the bot's bearer credential and JSON body `{"args":["3"]}`. The response is `{"result":"375"}`. The function grant permits this named calculation in this project. The HTTP arguments and result use signed decimal integer strings so JavaScript and other runtimes preserve precision.

A trusted bot handler can use the Python SDK for the same call:

```python
from nexuscore import NexusClient

core = NexusClient.from_env()  # Project credential with role function:quote.

def quote_order(quantity: int) -> int:
    if type(quantity) is not int or not 1 <= quantity <= 10_000:
        raise ValueError("Choose a quantity from 1 to 10000")
    return int(core.function("quote", [str(quantity)])["result"])
```

This handler can be called from a chat bot or an ordinary application backend. Customer identity, quantity limits, currency, rounding, tax and discount rules belong to the project. The example enforces a positive quantity inside the worker and performs exact integer multiplication. The handler additionally caps each request at 10,000 units. A pure function computes a result. To reserve stock, create orders or update balances consistently, use an authorized [transactional workflow](workflows.md). Keep pricing arguments authoritative when a result affects money or stock.

An optional [Telegram adapter](../integrations/telegram/README.md) connects an external bot process to the same function API. Keep the Telegram provider token in that adapter's environment and give it only the project's `function:quote` credential. The kernel requires no Telegram provider token to calculate a quote.

### HTTP and MCP discovery

Fetch `GET /v1/guides/functions` for the declaration, invocation, security rules and diagnostic codes. In an MCP client, call `guide` with `{"topic":"functions"}`. A project editor can read `schema`, then use `plan_schema` and `apply_schema` with a complete definition and its current version. Configure a separate MCP session with the bot's narrow credential if it should invoke the calculation.

```json
{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"run_function","arguments":{"name":"quote","args":["3"]}}}
```

MCP returns a text content item containing the JSON result. Project records, external messages and arguments carry no authority to change the installed formula. Freezing the project pins its functions alongside its schema and policies. A production price change goes through the [signed release procedure](releases.md). The server checks the target project's deployment credential, the signed project and environment, and the installed base revision and digest.

### Expression syntax

Use decimal signed 64-bit integer literals and positional arguments `arg0` through `arg7` within the declared arity. Parentheses group expressions. Unary minus binds first, then `*`, `/` and `%`, then `+` and `-`, then one comparison per group using `==`, `!=`, `<`, `<=`, `>` or `>=`. A comparison returns 1 or 0. Integer division truncates toward zero.

`min(a, b)` and `max(a, b)` select an integer. `choose(test, yes, no)` evaluates one result branch; zero selects `no`. For example, `choose(arg0 >= 10, arg0 * 100, arg0 * 125)` defines a bulk unit price of 100 starting at ten units. The compiler validates both branches. Use `require(test, value)` to return the value when the test holds. A zero test raises `function_precondition` and stops the calculation. Arithmetic overflow, division by zero and remainder by zero return a calculation error. These checks apply to the expression language; raw WebAssembly follows WebAssembly numeric semantics.

Each expression allows up to 1,024 source bytes, 16 levels of depth, 128 syntax nodes and eight arguments. The expression vocabulary provides pure integer computation. Database access and external service calls require separate authorized operations.

The workflow compiler also reports `400 workflow_conflict` when two adjacent updates to the same row contain a contradiction it can prove. Supply the intended business rules and test both allowed and rejected cases with representative project inputs.

### Function diagnostics

| HTTP | Code | Action |
| --- | --- | --- |
| 400 | `invalid_function` | Check the function name, arity and declaration. |
| 400 | `function_conflict` | Choose a single representation for this function. |
| 400 | `function_invalid_expression` | Check the grammar and numeric literal range. |
| 400 | `function_limit` | Reduce expression size, depth or node count. |
| 400 | `function_capability_denied` | Check names, operators, built-ins and argument indexes against the declared arity. |
| 400 | `invalid_arguments` | Supply the declared number of signed decimal i64 strings. |
| 403 | `forbidden` | Check the project and grant for this exact function. |
| 422 | `function_precondition` | Correct an input that fails a declared business predicate, such as quantity > 0. |
| 422 | `function_arithmetic` | Check arithmetic range and input values. |
| 422 | `function_failed` / `function_timeout` | Inspect the module and its resource requirements in development. |
| 429 | `worker_busy` | Retry with bounded backoff. |
| 503 | `worker_disabled` | Configure the isolated worker on the API host. |
| 503 | `worker_unavailable` | Retry the pure calculation with backoff. On repeated failures, check that the installed executable can start and that its Linux isolation limits can be applied. |

A valid invocation can fail if the host stops its worker process. Schema and data access can remain healthy throughout the interruption. After restoring the worker at its configured path, repeat the same call using the original project credential. Each admitted attempt can create a separate invocation audit event. The API process can start a replacement worker on the next call.

## Publish a WebAssembly module

Add this fragment to the project definition in development. The example exports `run(i64) -> i64` and doubles its argument.

```json
{
  "resources": [],
  "functions": {
    "double": {
      "arity": 1,
      "sha256": "78f8927fa9b304bc2c57e8d6eb10d5a6e310dc69e7953d0013ea5fbf90a87bb0",
      "module": "AGFzbQEAAAABBgFgAX4BfgMCAQAHBwEDcnVuAAAKCQEHACAAQgJ+Cw=="
    }
  }
}
```

Send this definition through the same schema plan and apply calls used for tables. The plan checks bounded module framing, digest, size, permitted sections and declared argument count. The worker completes Wasm validation and checks the exported function signature before execution.

Issue a key through the editor endpoint `POST /v1/projects/{id}/keys` with `{"role":"function:double"}`. That key can invoke this named function. The project editor can invoke all project functions. The HTTP input and result use decimal strings to preserve all signed 64-bit values in JavaScript.

```sh
curl --fail-with-body "$NEXUS_URL/v1/projects/$NEXUS_PROJECT_ID/functions/double" \
  -H "Authorization: Bearer $FUNCTION_KEY" -H 'Content-Type: application/json' \
  -d '{"args":["21"]}'
```

The response is `{"result":"42"}`. Requests supply only arguments. The server loads the module bytes from the authorized project's versioned definition. After freezing, a signed release is required to replace those bytes. Existing function credentials keep their scope when the owner updates the function under the same name.

## Execution limits

| Boundary | Enforced setting |
|---|---|
| Project function catalog | Eight named functions; WebAssembly form allows 128 KiB per decoded module and 256 KiB total |
| ABI | Export `run` with 0–8 signed i64 parameters and one i64 result |
| Host capabilities | Zero imports; no WASI, guest filesystem, network, environment or database handles |
| Host process | Fresh Linux process, scrubbed environment, no new privileges, seccomp allowlist on every thread before decoding guest code |
| CPU and time | One Go scheduler CPU, 1 second HTTP wall deadline including startup, 2 seconds process CPU limit |
| Memory | 16 MiB guest linear memory, 1.5 GiB interpreter virtual address limit; an external cgroup can bound physical memory further |
| Concurrency | One active function per project and two per API process; excess calls receive HTTP 429 |
| I/O | HTTP argument body up to 4 KiB, one result; interpreter output is bounded to 256 bytes |

Choose pure computations such as fare calculations. Put transactional stock or booking updates in named workflows. Unsupported imports, tables, native start sections and trapped computations are rejected. Before deploying a new module, run an integration call with real inputs in development. The function definition contains executable business logic and is visible to project editors and deployers. Store secrets in operator-managed configuration.

## Offline CLI and standalone container

Use `nexus-worker -module ./function.wasm -sha256 APPROVED_DIGEST`. Supply the JSON input on stdin. The CLI accepts modules up to 512 KiB and allows a `-timeout` up to 2 seconds. Obtain the expected digest from the approved definition or verified release.

From the repository root, build the standalone worker image. A BuildKit secret called `build_ca` can supply a trusted corporate CA bundle to the dependency-download step.

```sh
docker build -f cmd/nexus-worker/Dockerfile -t nexus-worker:local .
printf '%s\n' '{"args":["21"]}' | docker run --rm -i \
  --network=none --read-only --cap-drop=ALL --security-opt=no-new-privileges \
  --memory=128m --pids-limit=16 --cpus=1 \
  --mount "type=bind,src=$PWD/double.wasm,dst=/fn.wasm,readonly" \
  nexus-worker:local -module /fn.wasm \
  -sha256 78f8927fa9b304bc2c57e8d6eb10d5a6e310dc69e7953d0013ea5fbf90a87bb0
```

The file in this example contains the decoded bytes from the development definition above. The image uses an unprivileged account and a scratch filesystem. The CLI and HTTP launcher enforce the child process limits on Linux amd64 and arm64.

Run `go test ./cmd/nexus-worker` for the standalone boundary tests. Set `NEXUS_TEST_DSN` to a disposable PostgreSQL control database and run `go test ./internal/server -run TestFunction -v` for real HTTP acceptance, including a signed production update. The latter creates a test project and archives it on completion.
