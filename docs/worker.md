# Isolated WebAssembly functions

Enable the Linux worker by building `go build -o /absolute/path/nexus-worker ./cmd/nexus-worker` and setting `NEXUS_WORKER_BINARY=/absolute/path/nexus-worker` on the API process. The executable path is operator configuration. Without this setting, invocation returns `503 worker_disabled`. Each invocation uses a new interpreter process. There is no listener or worker registration service.

## Publish and call a function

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
| Project module catalog | Eight named functions, 128 KiB per decoded module and 256 KiB total |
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
