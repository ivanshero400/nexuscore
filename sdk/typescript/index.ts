// For server-side callers or an explicitly user-scoped credential.
// Browser dashboards should call their own authenticated backend.
export type JSONValue = null | boolean | number | string | JSONValue[] | { [key: string]: JSONValue };
export type Query = Record<string, string | number>;
export interface Field {
  name: string;
  type: string;
  required?: boolean;
  private?: boolean;
  unique?: boolean;
  indexed?: boolean;
  references?: string;
}
export interface Resource { name: string; fields: Field[]; owner_field?: string; realtime?: boolean }
export interface AccountRole { user_id: string; role: string | null; pending_restore_role?: string }
export interface RoleReviewPage { items: { user_id: string; role: string }[]; next_cursor: string | null }
export interface Spec { session_access?: "assigned_role"; resources: Resource[]; workflows?: JSONValue; functions?: JSONValue; policies?: JSONValue }
export interface Schema { version: number; mode: string; spec: Spec; digest?: string }
export interface WriteFence {
  active: boolean;
  generation: number;
  definition_version: number;
  definition_digest: string;
  fence_id: string;
}
export interface WriteFenceContinuity {
  project_id: string;
  generation: number;
  fence_id: string;
  definition_version: number;
  definition_digest: string;
  previous_generation: number;
  previous_fence_id: string;
  previous_definition_version: number;
  previous_definition_digest: string;
  release_sha256: string;
}
export type WriteFenceChange = {
  expected_generation: number;
  definition_version: number;
  definition_digest: string;
} & ({active: true; fence_id?: never} | {active: false; fence_id: string});

export class NexusError extends Error {
  public readonly status: number;
  public readonly details: unknown;
  constructor(status: number, details: unknown) {
    super(`NexusCore request failed (HTTP ${status})`);
    this.status = status;
    this.details = details;
  }
}
function segment(s: string) {
  if (!/^[A-Za-z0-9_-]{1,160}$/.test(s)) throw new Error("Invalid identifier");
  return s;
}
function userUuid(value: string) {
  if (typeof value !== "string" || value.length !== 36 || !/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(value)) {
    throw new Error("Expected a project user UUID");
  }
  return value;
}
function isDefinitionDigest(value: unknown) {
  return typeof value === "string" && value.length === 64 && /^[0-9a-f]+$/.test(value);
}
function isFenceId(value: unknown) {
  return typeof value === "string" && value.length === 32 && /^[0-9a-f]+$/.test(value);
}

export class NexusClient {
  private readonly origin: string;
  private readonly base: string;
  readonly #token: string;

  constructor(origin: string, project: string, token: string) {
    const url = new URL(origin);
    const local = ["localhost", "127.0.0.1", "[::1]"].includes(url.hostname);
    if (url.protocol !== "https:" && !(url.protocol === "http:" && local)) throw new Error("HTTPS required on remote connections");
    if (url.username || url.password || url.search || url.hash || url.pathname !== "/") throw new Error("Expected an origin");
    if (!token || /[^!-~]/.test(token)) throw new Error("Invalid credential");
    this.origin = url.origin;
    this.base = "/v1/projects/" + segment(project);
    this.#token = token;
  }

  private async send(method: string, path: string, body?: unknown, query?: Query, idempotencyKey?: string, timeout = 15000, callerSignal?: AbortSignal): Promise<Response> {
    const url = new URL(path, this.origin);
    for (const [key, value] of Object.entries(query ?? {})) url.searchParams.set(key, String(value));
    const headers: Record<string, string> = { Authorization: "Bearer " + this.#token, Accept: "application/json" };
    if (body !== undefined) headers["Content-Type"] = body instanceof Uint8Array && !path.endsWith("/import") ? "application/octet-stream" : "application/json";
    if (path === this.base + "/batch" && idempotencyKey !== undefined) {
      if (typeof idempotencyKey !== "string" || !idempotencyKey.length || idempotencyKey.length > 128 || /[^!-~]/.test(idempotencyKey)) {
        throw new Error("A batch idempotency key must contain 1 to 128 visible ASCII characters");
      }
      headers["Idempotency-Key"] = idempotencyKey;
    } else if (idempotencyKey) headers["Idempotency-Key"] = segment(idempotencyKey);
    const deadline = AbortSignal.timeout(timeout);
    const signal = callerSignal ? AbortSignal.any([callerSignal, deadline]) : deadline;
    const response = await fetch(url, { method, headers, body: body instanceof Uint8Array ? Uint8Array.from(body).buffer : body === undefined ? undefined : JSON.stringify(body), redirect: "error", signal });
    if (!response.ok) {
      let details: unknown = {code:"upstream_error"};
      try { details = JSON.parse(new TextDecoder().decode(await this.bytes(response, 16384))); } catch { /* An upstream can send a non-JSON response. */ }
      if (signal.aborted) throw signal.reason;
      throw new NexusError(response.status, details);
    }
    return response;
  }
  private async bytes(response: Response, max: number): Promise<Uint8Array> {
    if (!response.body) return new Uint8Array();
    const reader = response.body.getReader();
    const chunks: Uint8Array[] = [];
    let size = 0;
    try {
      for (;;) {
        const {done, value} = await reader.read();
        if (done) break;
        size += value.length;
        if (size > max) throw new NexusError(502, {code:"response_too_large"});
        chunks.push(value);
      }
    } finally { await reader.cancel(); reader.releaseLock(); }
    const bytes = new Uint8Array(size);
    let offset = 0;
    for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.length; }
    return bytes;
  }
  private async request<T = unknown>(method: string, path: string, body?: unknown, query?: Query, idempotencyKey?: string, signal?: AbortSignal): Promise<T> {
    const response = await this.send(method, path, body, query, idempotencyKey, undefined, signal);
    return this.readJSON<T>(response, 4 * 1024 * 1024);
  }
  private async readJSON<T>(response: Response, limit: number): Promise<T> {
    const raw = await this.bytes(response, limit);
    try { return (raw.length ? JSON.parse(new TextDecoder().decode(raw)) : null) as T; }
    catch { throw new NexusError(502, {code:"invalid_upstream_response"}); }
  }
  capabilities() { return this.request("GET", "/v1/capabilities"); }
  instructions(provider: string) { return this.request("GET", `/v1/integrations/${segment(provider)}/instructions`); }
  schema(resource?: string) { return this.request<Schema>("GET", this.base + "/schema", undefined, resource ? { resource: segment(resource) } : undefined); }
  changeSchema(baseVersion: number, spec: Spec, plan = true) { return this.request("POST", this.base + (plan ? "/schema/plan" : "/schema"), { base_version: baseVersion, spec }); }
  freeze() { return this.request("POST", this.base + "/freeze", {}); }
  private async requestWriteFence(method: "GET" | "PUT", change?: WriteFenceChange) {
    const state = await this.request<WriteFence>(method, this.base + "/write-fence", change);
    if (typeof state?.active !== "boolean" || !Number.isSafeInteger(state.generation) || state.generation < 0 ||
        !Number.isSafeInteger(state.definition_version) || state.definition_version < 0 ||
        (state.definition_digest !== "" && !isDefinitionDigest(state.definition_digest)) ||
        (state.active ? !isFenceId(state.fence_id) : state.fence_id !== "")) {
      throw new NexusError(502, {code: "invalid_upstream_response"});
    }
    return state;
  }
  writeFence() {
    return this.requestWriteFence("GET");
  }
  async writeFenceContinuity(): Promise<WriteFenceContinuity> {
    const response = await this.send("GET", this.base + "/write-fence/continuity");
    const link = await this.readJSON<WriteFenceContinuity>(response, 65536);
    if (!link || typeof link !== "object" || Object.keys(link).length !== 10 ||
        typeof link.project_id !== "string" || "/v1/projects/" + link.project_id !== this.base ||
        ![link.generation, link.previous_generation, link.definition_version, link.previous_definition_version]
          .every(n => Number.isSafeInteger(n) && n > 0) ||
        link.generation !== link.previous_generation + 1 || link.definition_version !== link.previous_definition_version + 1 ||
        !isFenceId(link.fence_id) || !isFenceId(link.previous_fence_id) || link.fence_id === link.previous_fence_id ||
        ![link.release_sha256, link.definition_digest, link.previous_definition_digest].every(isDefinitionDigest) ||
        link.definition_digest === link.previous_definition_digest) {
      throw new NexusError(502, {code: "invalid_upstream_response"});
    }
    return link;
  }
  setWriteFence(change: WriteFenceChange) {
    if (typeof change.active !== "boolean") throw new Error("Expected a boolean fence state");
    if (change.active && "fence_id" in change) throw new Error("Acquire without a fence ID");
    if (!change.active && !isFenceId(change.fence_id)) throw new Error("Release with the acquired fence ID");
    if (!Number.isSafeInteger(change.expected_generation) || change.expected_generation < 0 ||
        change.expected_generation >= Number.MAX_SAFE_INTEGER) {
      throw new Error("Expected a nonnegative generation with a safe successor");
    }
    if (!Number.isSafeInteger(change.definition_version) || change.definition_version < 1) {
      throw new Error("Expected a positive safe definition version");
    }
    if (!isDefinitionDigest(change.definition_digest)) {
      throw new Error("Expected a lowercase SHA-256 definition digest");
    }
    return this.requestWriteFence("PUT", change);
  }
  list<T = unknown>(resource: string, query?: Query) { return this.request<T[]>("GET", this.base + "/data/" + segment(resource), undefined, query); }
  get<T = unknown>(resource: string, id: string, query?: Query) { return this.request<T>("GET", this.base + "/data/" + segment(resource) + "/" + segment(id), undefined, query); }
  create<T = unknown>(resource: string, data: Record<string, JSONValue>, idempotencyKey?: string) { return this.request<T>("POST", this.base + "/data/" + segment(resource), data, undefined, idempotencyKey); }
  update<T = unknown>(resource: string, id: string, data: Record<string, JSONValue>) { return this.request<T>("PATCH", this.base + "/data/" + segment(resource) + "/" + segment(id), data); }
  remove(resource: string, id: string) { return this.request("DELETE", this.base + "/data/" + segment(resource) + "/" + segment(id)); }
  private accountRolePath(userId: string) {
    return this.base + "/users/" + userUuid(userId) + "/role";
  }
  listRoleReviews({limit, after}: {limit?: number; after?: string} = {}) {
    const query: Query = {};
    if (limit !== undefined) {
      if (!Number.isInteger(limit) || limit < 1 || limit > 100) throw new Error("Expected a page limit from 1 to 100");
      query.limit = limit;
    }
    if (after !== undefined) query.after = userUuid(after);
    return this.request<RoleReviewPage>("GET", this.base + "/role-reviews", undefined, query);
  }
  getAccountRole(userId: string) {
    return this.request<AccountRole>("GET", this.accountRolePath(userId));
  }
  setAccountRole(userId: string, role: string) {
    return this.request<AccountRole>("PUT", this.accountRolePath(userId), { role });
  }
  revokeAccountRole(userId: string) {
    return this.request<AccountRole>("DELETE", this.accountRolePath(userId));
  }
  openapi() { return this.request("GET", this.base + "/openapi"); }
  guide(topic = "index") { return this.request("GET", "/v1/guides/" + segment(topic)); }
  metrics() { return this.request("GET", this.base + "/metrics"); }
  identityInstructions(method: string) { return this.request("GET", this.base + "/auth/instructions", undefined, {method:segment(method)}); }
  providers() { return this.request("GET", this.base + "/auth/providers"); }
  async batch(operations: JSONValue[], idempotencyKey?: string) {
    const response = await this.send("POST", this.base + "/batch", {operations}, undefined, idempotencyKey);
    return this.readJSON<unknown>(response, idempotencyKey === undefined ? 4 * 1024 * 1024 : 8 * 1024 * 1024 + 1);
  }
  runFunction(name: string, args: string[], signal?: AbortSignal) {
    return this.request("POST", this.base + "/functions/" + segment(name), {args}, undefined, undefined, signal);
  }
  files() { return this.request("GET", this.base + "/files"); }
  upload(name: string, data: Uint8Array) {
    if (!data.length || data.length > 1048576) throw new Error("Upload 1 byte to 1 MiB");
    return this.request("POST", this.base + "/files", data, {name});
  }
  async download(id: string) { return this.bytes(await this.send("GET", this.base + "/files/" + segment(id)), 1048576); }
  deleteFile(id: string) { return this.request("DELETE", this.base + "/files/" + segment(id)); }
  enqueue(channel: string, payload: Record<string, JSONValue>, key: string, delaySeconds = 0) {
    return this.request("POST", this.base + "/jobs", {channel, payload, delay_seconds:delaySeconds}, undefined, key);
  }
  job(id: string) { return this.request("GET", this.base + "/jobs/" + segment(id)); }
  claim(channel: string) { return this.request("POST", this.base + "/jobs/claim", {channel}); }
  finishJob(id: string, channel: string, lease: string, success: boolean) {
    return this.request("POST", this.base + "/jobs/" + segment(id) + (success ? "/ack" : "/fail"), {channel,lease});
  }
  async catalogSnapshot(resource: string) {
    return this.bytes(await this.send("GET", this.base + "/catalog/" + segment(resource) + "/snapshot"), 8 << 20);
  }
  async exportArchive() { return this.bytes(await this.send("GET", this.base + "/export"), 32 << 20); }
  importArchive(archive: Uint8Array) {
    if (!archive.length || archive.length > 32 << 20) throw new Error("Invalid portable archive size");
    return this.request("POST", this.base + "/import", archive);
  }
  async *events(resource: string, after?: string): AsyncGenerator<string> {
    if (after !== undefined && !/^\d{1,19}$/.test(after)) throw new Error("Invalid event cursor");
    const query: Query = {resource: segment(resource)};
    if (after !== undefined) query.after = after;
    const response = await this.send("GET", this.base + "/events", undefined, query, undefined, 21000);
    if (!response.body || !response.headers.get("Content-Type")?.startsWith("text/event-stream")) throw new NexusError(502,{code:"invalid_event_stream"});
    const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
    let buffer = "", event = "", id = "";
    try {
      for (;;) {
        const {done,value} = await reader.read();
        if (done) return;
        buffer += value;
        let end;
        while ((end = buffer.indexOf("\n")) !== -1) {
          const line = buffer.slice(0,end).trimEnd();
          buffer = buffer.slice(end + 1);
          if (line.startsWith("id:")) id = line.slice(3).trim();
          if (line.startsWith("event:")) event = line.slice(6).trim();
          if (!line) {
            if (event === "changed" && /^\d+$/.test(id)) yield id;
            event = ""; id = "";
          }
        }
        if (buffer.length > 1024) throw new NexusError(502,{code:"invalid_event_frame"});
      }
    } finally { await reader.cancel(); reader.releaseLock(); }
  }
  versions() { return this.request("GET", this.base + "/versions"); }
  operation(name: string, data: Record<string, JSONValue>, idempotencyKey: string) { return this.request("POST", this.base + "/operations/" + segment(name), data, undefined, idempotencyKey); }
  integration(provider: string, operation: string, data: Record<string, JSONValue>, idempotencyKey: string) { return this.request("POST", this.base + "/integrations/" + segment(provider) + "/" + segment(operation), data, undefined, idempotencyKey); }
  audit() { return this.request("GET", this.base + "/audit"); }
}
