import assert from "node:assert/strict";
import test from "node:test";
import { NexusClient, NexusError } from "./index.ts";

const operations = [{method: "POST", resource: "books", body: {title: "Atlas"}}];

test("batch forwards a supplied key and preserves the unkeyed request", async (t) => {
  const client = new NexusClient("http://127.0.0.1", "project", "writer-example");
  const keys = [];
  t.mock.method(globalThis, "fetch", (url, options) => {
    assert.equal(url.href, "http://127.0.0.1/v1/projects/project/batch");
    assert.equal(options.method, "POST");
    assert.deepEqual(JSON.parse(options.body), {operations});
    keys.push(options.headers["Idempotency-Key"]);
    return Response.json([]);
  });
  await client.batch(operations);
  await client.batch(operations, "orders:7/line=2");
  for (const invalid of ["", "x".repeat(129), "new\nline", "contains space", "é"]) {
    await assert.rejects(client.batch(operations, invalid));
  }
  assert.deepEqual(keys, [undefined, "orders:7/line=2"]);
});

test("batch reads the maximum encoded receipt and rejects larger responses", async (t) => {
  const client = new NexusClient("http://127.0.0.1", "project", "writer-example");
  let receipt = '["' + "x".repeat(8 * 1024 * 1024 - 4) + '"]\n';
  t.mock.method(globalThis, "fetch", () => new Response(receipt));
  const result = await client.batch(operations, "k");
  assert.equal(result[0].length, 8 * 1024 * 1024 - 4);
  receipt += " ";
  await assert.rejects(client.batch(operations, "k"), (err) =>
    err instanceof NexusError && err.details.code === "response_too_large");
});
