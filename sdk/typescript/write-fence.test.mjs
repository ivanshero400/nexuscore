import assert from "node:assert/strict";
import test from "node:test";
import { NexusClient, NexusError } from "./index.ts";

const valid = { expected_generation: 0, active: true, definition_version: 2, definition_digest: "e".repeat(64) };

test("write-fence changes require explicit state, safe integers and an exact digest", (t) => {
  const client = new NexusClient("https://core.example", "project", "editor-test");
  const transport = t.mock.method(globalThis, "fetch", () => { throw new Error("Unexpected request"); });
  for (const invalid of [
    {expected_generation: -1}, {expected_generation: 1.1}, {expected_generation: Number.MAX_SAFE_INTEGER},
    {expected_generation: Number.MAX_SAFE_INTEGER + 1},
    {active: undefined}, {active: 0}, {active: "false"}, {definition_version: 0}, {definition_version: NaN},
    {definition_digest: "x".repeat(64)}, {definition_digest: "a".repeat(64) + "\n"}, {definition_digest: null},
    {active: false}, {active: false, fence_id: ""}, {active: false, fence_id: "A".repeat(32)},
    {active: false, fence_id: "a".repeat(32) + "\n"}, {active: true, fence_id: "a".repeat(32)},
  ]) {
    assert.throws(() => client.setWriteFence({...valid, ...invalid}));
  }
  assert.equal(transport.mock.callCount(), 0);
});

test("writeFence refuses a rounded JSON generation", async (t) => {
  const client = new NexusClient("https://core.example", "project", "editor-test");
  t.mock.method(globalThis, "fetch", () =>
    new Response('{"active":false,"generation":9007199254740993,"fence_id":"","definition_version":1,"definition_digest":"' + "a".repeat(64) + '"}'));
  await assert.rejects(client.writeFence(), (err) =>
    err instanceof NexusError && err.status === 502 && err.details.code === "invalid_upstream_response");
});

test("write-fence requests use the configured project and relay conflicts without retrying", async (t) => {
  const client = new NexusClient("https://core.example", "project", "editor-test");
  const state = {active: false, generation: 0, definition_version: 0, definition_digest: "", fence_id: ""};
  const conflict = {error: {code: "fence_conflict"}};
  const calls = [];
  t.mock.method(globalThis, "fetch", (url, options) => {
    assert.equal(url.href, "https://core.example/v1/projects/project/write-fence");
    assert.equal(options.headers.Authorization, "Bearer editor-test");
    calls.push(options.method);
    if (options.method === "GET") {
      assert.equal(options.body, undefined);
      return Response.json(state);
    }
    assert.equal(options.method, "PUT");
    assert.deepEqual(JSON.parse(options.body), valid);
    return Response.json(conflict, {status: 409});
  });
  assert.deepEqual(await client.writeFence(), state);
  await assert.rejects(client.setWriteFence(valid), (err) =>
    err instanceof NexusError && err.status === 409 && err.details.error.code === "fence_conflict");
  assert.deepEqual(calls, ["GET", "PUT"]);
});

test("writeFence requires a server-generated ID on active generations and an empty ID when released", async (t) => {
  const client = new NexusClient("https://core.example", "project", "editor-test");
  let state = {active: true, generation: 1, definition_version: 2, definition_digest: valid.definition_digest};
  t.mock.method(globalThis, "fetch", () => Response.json(state));
  const invalidResponse = (err) => err instanceof NexusError && err.details.code === "invalid_upstream_response";
  await assert.rejects(client.writeFence(), invalidResponse);
  state = {...state, fence_id: "a".repeat(32)};
  assert.deepEqual(await client.writeFence(), state);
  state = {...state, active: false, generation: 2};
  await assert.rejects(client.writeFence(), invalidResponse);
});

test("writeFenceContinuity binds an adjacent signed transition to this project", async (t) => {
  const project = "1".repeat(24);
  const client = new NexusClient("https://core.example", project, "editor-test");
  const link = {project_id: project, generation: 4, previous_generation: 3,
    fence_id: "a".repeat(32), previous_fence_id: "b".repeat(32),
    definition_version: 2, previous_definition_version: 1,
    definition_digest: "3".repeat(64), previous_definition_digest: "2".repeat(64), release_sha256: "1".repeat(64)};
  let response = link;
  t.mock.method(globalThis, "fetch", (url, options) => {
    assert.equal(String(url), "https://core.example/v1/projects/" + project + "/write-fence/continuity");
    assert.equal(options.method, "GET");
    return Response.json(response);
  });
  assert.deepEqual(await client.writeFenceContinuity(), link);
  for (const change of [{project_id: "2".repeat(24)}, {previous_generation: 1},
    {generation: Number.MAX_SAFE_INTEGER + 1}, {previous_fence_id: link.fence_id},
    {previous_definition_digest: link.definition_digest}, {release_sha256: "invalid"}, {extra: "field"}]) {
    response = {...link, ...change};
    await assert.rejects(client.writeFenceContinuity(), error =>
      error instanceof NexusError && error.status === 502 && error.details.code === "invalid_upstream_response");
  }
});
