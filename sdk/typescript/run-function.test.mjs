import assert from "node:assert/strict";
import { once } from "node:events";
import { createServer } from "node:http";
import test from "node:test";
import { NexusClient } from "./index.ts";

test("runFunction cancels an in-flight HTTP request and preserves the two-argument call", { timeout: 5000 }, async (t) => {
  const started = Promise.withResolvers();
  const disconnected = Promise.withResolvers();
  const server = createServer((request, response) => {
    if (request.url.endsWith("/waiting")) {
      response.once("close", disconnected.resolve);
      started.resolve();
      return;
    }
    response.writeHead(200, { "Content-Type": "application/json" });
    response.end('{"result":"375"}');
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  t.after(() => {
    server.closeAllConnections();
    return new Promise((resolve) => server.close(resolve));
  });

  const client = new NexusClient(`http://127.0.0.1:${server.address().port}`, "project", "test-credential");
  const controller = new AbortController();
  const pending = client.runFunction("waiting", ["3"], controller.signal);
  await started.promise;
  controller.abort();
  await assert.rejects(pending, { name: "AbortError" });
  await disconnected.promise;
  assert.deepEqual(await client.runFunction("quote", ["3"]), { result: "375" });
});

test("a supplied signal preserves the SDK transport deadline", async (t) => {
  const deadline = new AbortController();
  t.mock.method(AbortSignal, "timeout", (ms) => {
    assert.equal(ms, 15000);
    return deadline.signal;
  });
  t.mock.method(globalThis, "fetch", async (_url, {signal}) => {
    deadline.abort(new DOMException("transport deadline", "TimeoutError"));
    signal.throwIfAborted();
    throw new Error("deadline did not propagate");
  });
  const client = new NexusClient("http://127.0.0.1", "project", "test-credential");
  await assert.rejects(client.runFunction("quote", ["3"], new AbortController().signal), {name: "TimeoutError"});
});
