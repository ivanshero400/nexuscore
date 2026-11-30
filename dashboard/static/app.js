"use strict";
const byId = (id) => document.getElementById(id);
const tabs = ["Schema", "Records", "Files", "Workflows", "Services", "Access keys", "API", "Integrations", "Versions", "Activity", "Performance", "Connections"];
const tabID = (name) => name.toLowerCase().replaceAll(" ", "-");
const view = byId("view");
let pageGeneration = 0;
let resourceChoice = null;
function el(tag, text, klass) {
  const element = document.createElement(tag);
  if (text !== undefined) element.textContent = text;
  if (klass) element.className = klass;
  return element;
}
function panel(title) {
  const box = el("section", undefined, "panel");
  box.append(el("h2", title));
  return box;
}
function pretty(value) { return JSON.stringify(value, null, 2); }
function pre(value) { return el("pre", pretty(value)); }
function notice(message, error = false) {
  const box = byId("notice");
  box.textContent = message;
  box.className = error ? "error" : "";
  box.hidden = !message;
}
function button(label, job, klass = "") {
  const b = el("button", label, klass);
  b.type = "button";
  b.addEventListener("click", async () => {
    b.disabled = true;
    try { await job(); }
    catch (err) { notice(err.message, true); }
    finally { b.disabled = false; }
  });
  return b;
}
function control(tag, id, label, value = "") {
  const group = el("div");
  const l = el("label", label);
  l.htmlFor = id;
  const field = el(tag);
  field.id = id;
  field.value = value;
  group.append(l, field);
  return [group, field];
}
function selectOptions(select, names) {
  for (const name of names) {
    const opt = el("option", name);
    opt.value = name;
    select.append(opt);
  }
}
function table(headings, rows) {
  const scroll = el("div", undefined, "scroll");
  const t = el("table");
  const header = t.createTHead().insertRow();
  for (const h of headings) header.append(el("th", h));
  const body = t.createTBody();
  for (const row of rows) {
    const tr = body.insertRow();
    for (const item of row) {
      const cell = tr.insertCell();
      if (item instanceof Node) cell.append(item);
      else cell.textContent = typeof item === "string" ? item : pretty(item) ?? "";
    }
  }
  scroll.append(t);
  return scroll;
}
async function post(path, body) {
  const r = await fetch(path, { method: "POST", credentials: "same-origin",
    headers: {"Content-Type": "application/json", "X-Nexus-Console": "1"}, body: JSON.stringify(body) });
  const value = await r.json();
  if (!r.ok) {
    const err = value.error || value;
    if (err.code === "console_login_required") showLogin();
    throw new Error([r.status, err.code, err.message, err.field].filter(Boolean).join(" · "));
  }
  return value;
}
const api = (action, args = {}) => post("/local/action", {action, args});
function showLogin() { byId("login").hidden = false; byId("app").hidden = true; byId("code").focus(); }
function currentTab() { return tabs.find((name) => "#" + tabID(name) === location.hash) || tabs[0]; }
function setMode(schema) { byId("mode").textContent = [schema.mode, "Revision " + schema.version].filter(Boolean).join(" · "); }
function actionRow(...children) { const row = el("div", undefined, "actions"); row.append(...children); return row; }

async function schemaPage(box) {
  const schema = await api("schema");
  if (!box.isConnected) return;
  setMode(schema);
  const resources = schema.spec.resources || [];
  const editor = panel("Definition editor");
  const [inputWrap, input] = control("textarea", "definition", "Complete project definition", pretty(schema.spec));
  const output = el("div");
  let approved = null;
  const apply = button("Apply reviewed changes", async () => {
    if (approved !== input.value) throw new Error("Review the current draft before applying.");
    await api("apply", {base_version: schema.version, spec: JSON.parse(approved)});
    await render("Definition applied.");
  });
  apply.disabled = true;
  input.addEventListener("input", () => { approved = null; apply.disabled = true; output.replaceChildren(); });
  const plan = button("Review changes", async () => {
    const draft = input.value;
    const result = await api("plan", {base_version: schema.version, spec: JSON.parse(draft)});
    if (input.value !== draft) return;
    output.replaceChildren(pre(result));
    approved = draft;
    apply.disabled = false;
  }, "secondary");
  editor.append(inputWrap, actionRow(plan, apply), output);
  const toolbar = el("div", undefined, "toolbar");
  toolbar.append(el("h2", "Resources · " + resources.length));
  editor.hidden = true;
  if (schema.mode === "development") {
    toolbar.append(button("Edit definition", () => { editor.hidden = !editor.hidden; if (!editor.hidden) input.focus(); }));
  }
  box.append(toolbar, editor);
  const grid = el("div", undefined, "grid");
  for (const resource of resources) {
    const card = el("article", undefined, "resource");
    const head = el("div", undefined, "row");
    head.append(el("h2", resource.name), button("View records", () => {
      resourceChoice = resource.name;
      location.hash = "records";
    }, "secondary"));
    const rows = (resource.fields || []).map((f) => [
      f.name, f.type, [f.required && "required", f.private && "private", f.unique && "unique", f.indexed && "indexed", f.name === resource.owner_field && "owner", f.references && "→ " + f.references].filter(Boolean).join(" · ")
    ]);
    card.append(head, table(["Field", "Type", "Constraints"], rows));
    grid.append(card);
  }
  if (!resources.length) grid.append(el("p", "No resources in this revision.", "empty"));
  box.append(grid);
  if (schema.mode === "development") {
    const section = el("details", undefined, "panel");
    section.append(el("summary", "Production freeze"), el("p", "Freeze this project definition. Production schema changes require a signed update package."),
      button("Freeze project", async () => {
        if (!confirm("Freeze this project definition for production?")) return;
        await api("freeze");
        await render("Project frozen.");
      }, "danger"));
    grid.after(section);
  }
}

async function recordsPage(box) {
  const schema = await api("schema");
  if (!box.isConnected) return;
  setMode(schema);
  const names = (schema.spec.resources || []).map((r) => r.name);
  if (!names.length) { box.append(el("p", "Create a resource before adding records.", "empty")); return; }
  const head = panel("Browse records");
  const [sWrap, select] = control("select", "resource", "Resource");
  selectOptions(select, names);
  select.value = names.includes(resourceChoice) ? resourceChoice : names[0];
  const [qWrap, query] = control("input", "query", "Query parameters", "limit=25");
  const filters = el("div", undefined, "columns");
  filters.append(sWrap, qWrap);
  const output = el("div");
  let listGeneration = 0;
  async function read() {
    resourceChoice = select.value;
    const sequence = ++listGeneration;
    const items = await api("records", {resource: select.value, query: Object.fromEntries(new URLSearchParams(query.value))});
    if (sequence !== listGeneration) return;
    const list = Array.isArray(items) ? items : items?.items || [];
    const headings = [...new Set(list.flatMap(Object.keys))];
    output.replaceChildren(list.length ? table(headings, list.map((item) => headings.map((key) => item[key]))) : el("p", "No matching records.", "empty"));
  }
  select.addEventListener("change", () => read().catch((err) => notice(err.message, true)));
  head.append(filters, actionRow(button("Run query", read)), output);
  box.append(head);
  const change = panel("Write a record");
  const [opWrap, op] = control("select", "operation", "Operation");
  selectOptions(op, ["Create", "Update", "Delete"]);
  const [idWrap, id] = control("input", "record-id", "Record ID");
  const [bodyWrap, body] = control("textarea", "record-body", "Fields (JSON object)", "{}");
  idWrap.hidden = true;
  op.onchange = () => { idWrap.hidden = op.value === "Create"; bodyWrap.hidden = op.value === "Delete"; };
  const fields = el("div", undefined, "columns");
  fields.append(opWrap, idWrap);
  change.append(fields, bodyWrap, actionRow(button("Submit", async () => {
    const args = {resource: select.value, method: {Create:"POST", Update:"PATCH", Delete:"DELETE"}[op.value]};
    if (op.value !== "Create") {
      if (!id.value.trim()) throw new Error("Enter a record ID.");
      args.id = id.value.trim();
    }
    if (op.value === "Delete" && !confirm("Delete this record?")) return;
    if (op.value !== "Delete") args.data = JSON.parse(body.value);
    await api("records", args);
    await read();
    notice("Record operation completed.");
  })));
  box.append(change);
  await read();
}

async function workflowPage(box) {
  const schema = await api("schema");
  if (!box.isConnected) return;
  setMode(schema);
  const functionNames = Object.keys(schema.spec.functions || {});
  if (functionNames.length) {
    const parts = panel("Isolated functions");
    const [nameWrap, name] = control("select","function-name","Function");
    selectOptions(name,functionNames);
    const [argWrap,args] = control("input","function-args","Arguments (JSON array of decimal strings)","[]");
    const result = el("div");
    parts.append(nameWrap,argWrap,actionRow(button("Invoke function",async () => {
      const value = await api("function",{name:name.value,args:JSON.parse(args.value)});
      result.replaceChildren(pre(value));
    })),result);
    box.append(parts);
  }
  const names = Object.keys(schema.spec.workflows || {});
  if (!names.length) {
    box.append(el("p", "No workflow definitions visible to this credential.", "empty"));
    return;
  }
  const section = panel("Run an operation");
  const [wrap, name] = control("select", "workflow", "Workflow");
  selectOptions(name, names);
  const [inputWrap, input] = control("textarea", "arguments", "Input arguments (JSON object)", "{}");
  const [keyWrap, key] = control("input", "idem", "Idempotency key", crypto.randomUUID());
  const signature = el("pre");
  const result = el("div");
  function show() {
    signature.textContent = pretty(schema.spec.workflows[name.value]);
    key.value = crypto.randomUUID();
    result.replaceChildren();
  }
  name.onchange = show;
  show();
  section.append(wrap, signature, inputWrap, keyWrap, actionRow(button("Run workflow", async () => {
    const value = await api("operation", {name:name.value, data:JSON.parse(input.value), idempotency_key:key.value});
    result.replaceChildren(pre(value));
    notice("Operation completed. Reuse its key to retrieve the same result.");
  }), button("New request key", () => { key.value = crypto.randomUUID(); }, "secondary")), result);
  box.append(section);
}
async function connectionsPage(box) {
  const capabilities = await api("capabilities");
  if (!box.isConnected) return;
  const card = panel("Connect an MCP client");
  card.append(el("p", "Launch this command on the machine where NexusCore is installed. Supply a project-scoped credential through the MCP host’s environment settings."),
    pre({command:"python3", args:["/absolute/path/to/nexuscore/mcp/server.py"], env:{NEXUS_URL:"<core origin>", NEXUS_PROJECT_ID:byId("project").textContent, NEXUS_PROJECT_KEY:"<injected project credential>"}}));
  const identities = panel("Identity providers");
  identities.append(pre(await api("providers")));
  const [methodWrap,method] = control("select","identity-method","Sign-in method");
  selectOptions(method,["email","oauth","phone","passkeys"]);
  const steps = el("div");
  identities.append(methodWrap,actionRow(button("Read setup instructions",async () => {
    steps.replaceChildren(pre(await api("identity_instructions",{method:method.value})));
  })),steps);
  const discovered = panel("Service capabilities");
  discovered.append(pre(capabilities));
  box.append(card, identities, discovered);
}
async function filesPage(box) {
  const all = await api("files");
  if (!box.isConnected) return;
  const files = panel("Project attachments");
  const rows = (all || []).map((item) => {
    const link = el("a",item.name);
    link.href = "/local/files/" + encodeURIComponent(item.id);
    link.download = item.name;
    return [link, item.size, item.id, button("Delete", async () => {
      if (!confirm("Delete attachment " + item.name + "?")) return;
      await api("delete_file",{id:item.id});
      await render("Attachment deleted.");
    },"danger")];
  });
  files.append(rows.length ? table(["Name","Bytes","ID",""],rows) : el("p","No files uploaded.","empty"));
  const form = panel("Upload attachment");
  const [wrap,file] = control("input","attachment","File (up to 1 MiB)");
  file.type = "file";
  form.append(wrap,actionRow(button("Upload",async () => {
    const chosen = file.files[0];
    if (!chosen || !chosen.size || chosen.size > 1048576) throw new Error("Choose a file between 1 byte and 1 MiB.");
    const response = await fetch("/local/upload?name=" + encodeURIComponent(chosen.name), {method:"POST",credentials:"same-origin",headers:{"Content-Type":"application/octet-stream","X-Nexus-Console":"1"},body:chosen});
    const data = await response.json();
    if (!response.ok) throw new Error(data.error?.message || data.code || "Upload failed.");
    await render("Attachment uploaded.");
  })));
  box.append(files,form);
}
async function servicesPage(box) {
  const queue = panel("Queue a job");
  const [channelWrap,channel] = control("input","channel","Channel");
  const [payloadWrap,payload] = control("textarea","job-payload","Job payload","{}");
  const [delayWrap,delay] = control("input","job-delay","Delay (seconds)","0");
  delay.type = "number"; delay.min = "0"; delay.max = "604800";
  const [keyWrap,key] = control("input","job-key","Idempotency key",crypto.randomUUID());
  const queued = el("div");
  queue.append(channelWrap,payloadWrap,delayWrap,keyWrap,actionRow(button("Enqueue",async () => {
    const job = await api("enqueue",{channel:channel.value,payload:JSON.parse(payload.value),delay_seconds:Number(delay.value),idempotency_key:key.value});
    queued.replaceChildren(pre(job));
  }),button("New request key",() => {key.value = crypto.randomUUID();},"secondary")),queued);
  const status = panel("Job status");
  const [idWrap,id] = control("input","job-id","Job ID");
  const state = el("div");
  status.append(idWrap,actionRow(button("Get status", async () => {state.replaceChildren(pre(await api("job",{id:id.value})));})),state);
  const realtime = panel("Realtime subscription");
  const [resourceWrap,resource] = control("input","event-resource","Realtime resource name");
  const [cursorWrap,cursor] = control("input","event-cursor","Resume after event ID (optional)");
  const events = el("div");
  realtime.append(resourceWrap,cursorWrap,actionRow(button("Wait for next change",async () => {
    events.textContent = "Listening…";
    const value = await api("watch", {resource:resource.value,...(cursor.value ? {after:Number(cursor.value)}:{})});
    if (value.event_id !== null) cursor.value = String(value.event_id);
    events.textContent = value.event_id === null ? "Stream closed without a change." : "Received event " + value.event_id;
  })),events);
  const transfer = panel("Project transfer");
  transfer.append(el("p","Export records, definitions and attachments to the private NEXUS_ARCHIVE_DIR on the console host. Import requires a fresh development project.","muted"));
  const [archiveWrap,archive] = control("input","archive","Archive ID");
  const out = el("div");
  transfer.append(archiveWrap,actionRow(button("Export archive",async () => {
    const file = await api("export_archive");
    archive.value = file.archive_id;
    out.replaceChildren(pre(file));
  },"secondary"),button("Import archive",async () => {
    if (!confirm("Import this archive into the current project?")) return;
    out.replaceChildren(pre(await api("import_archive",{archive_id:archive.value})));
  })),out);
  box.append(queue,status,realtime,transfer);
}
async function apiPage(box) {
  const guides = panel("Core guides");
  const [wrap,topic] = control("select","guide-topic","Topic");
  const catalog = await api("guide",{topic:"index"});
  selectOptions(topic,catalog.topics);
  const result = el("div");
  guides.append(wrap,actionRow(button("Read guide",async () => {result.replaceChildren(pre(await api("guide",{topic:topic.value})));})),result);
  const contract = panel("OpenAPI document");
  contract.append(pre(await api("openapi")));
  box.append(guides,contract);
}
async function accessPage(box) {
  const keys = await api("keys");
  if (!box.isConnected) return;
  const list = panel("Project credentials");
  box.append(list);
  list.append(table(["ID", "Role", "Created", ""], (keys || []).map((k) => [k.id, k.role, k.created_at, button("Revoke", async () => {
    if (!confirm("Revoke key " + k.id + "?")) return;
    await api("revoke", {id:k.id});
    await render("Key revoked.");
  }, "danger")])));
  const add = panel("Issue an application key");
  const [wrap, select] = control("input", "role", "Access role", "reader");
  const schema = await api("schema");
  const roles = el("datalist");
  roles.id = "application-roles";
  select.setAttribute("list", roles.id);
  selectOptions(roles, ["reader","writer", ...Object.keys(schema.spec.workflows || {}).map((x) => "operation:" + x),
    ...Object.keys(schema.spec.functions || {}).map((x) => "function:" + x),
    ...Object.keys(schema.spec.policies || {}).map((x) => "role:" + x)]);
  wrap.append(roles, el("p", "Choose a project grant, or enter queue:CHANNEL for a dedicated worker.", "muted"));
  add.append(wrap, actionRow(button("Issue key", async () => {
    const result = await api("issue", {role:select.value});
    await render("Credential saved on the console host at " + result.credential_file);
  })));
  box.append(add);
}
async function integrationsPage(box) {
  const card = panel("Provider instructions");
  const [wrap, provider] = control("select", "provider", "Provider");
  selectOptions(provider, ["paypal", "stripe"]);
  const out = el("div");
  async function read() {
    const selected = provider.value;
    const data = await api("instructions", {provider:selected});
    if (provider.value === selected) out.replaceChildren(pre(data));
  }
  provider.onchange = () => read().catch((err) => notice(err.message, true));
  card.append(wrap, out);
  box.append(card);
  await read();
}
async function render(message = "") {
  const gen = ++pageGeneration;
  const selected = currentTab();
  byId("title").textContent = selected;
  byId("mode").textContent = "";
  document.querySelectorAll("nav a").forEach((a) => { if (a.textContent === selected) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current"); });
  notice(message);
  const box = el("div");
  view.replaceChildren(box);
  try {
    if (selected === "Schema") return await schemaPage(box);
    if (selected === "Performance") {
      const data = await api("metrics");
      const latency = panel("Request latency");
      latency.append(table(["Percentile","Milliseconds"],[["P50",data.p50_ms],["P95",data.p95_ms],["P99",data.p99_ms]]),
        el("p",data.latency_sample_size + " recent request samples","muted"));
      const current = panel("Process counters");
      current.append(table(["Metric","Value"],[["Admitted requests",data.requests_since_start],["Handler errors",data.errors_since_start],
        ["Project quota rejections",data.rate_limited_since_start ?? "—"],
        ["Open database connections",data.open_db_connections],["Connections in use",data.in_use_db_connections],
        ["Pool waits",data.pool_wait_count],["Rate limit per minute",data.rate_limit_per_minute],["Last slow route",data.last_slow_route || "—"]]));
      box.append(latency,current);
      return;
    }
    if (selected === "API") return await apiPage(box);
    if (selected === "Files") return await filesPage(box);
    if (selected === "Services") return await servicesPage(box);
    if (selected === "Workflows") return await workflowPage(box);
    if (selected === "Connections") return await connectionsPage(box);
    if (selected === "Records") return await recordsPage(box);
    if (selected === "Access keys") return await accessPage(box);
    if (selected === "Integrations") return await integrationsPage(box);
    const card = panel(selected === "Versions" ? "Schema history" : "Audit log");
    box.append(card);
    if (selected === "Versions") {
      const changes = await api("versions");
      card.append(table(["Revision", "Applied", "Digest"], (changes || []).map((entry) => [entry.version, entry.at, entry.digest])));
    } else {
      const log = await api("audit");
      card.append(table(["Time", "Event"], (log || []).map((entry) => [entry.at, entry.event])));
    }
  } catch (err) { if (gen === pageGeneration) notice(err.message, true); }
}
async function start() {
  const response = await fetch("/local/session", {cache:"no-store"});
  const state = await response.json();
  if (!state.signed_in) return showLogin();
  byId("project").textContent = state.project;
  byId("login").hidden = true;
  byId("app").hidden = false;
  await render();
}
for (const tab of tabs) {
  const anchor = el("a", tab);
  anchor.href = "#" + tabID(tab);
  byId("nav").append(anchor);
}
byId("login-form").onsubmit = async (event) => {
  event.preventDefault();
  try {
    await post("/local/login", {code:byId("code").value});
    byId("code").value = "";
    byId("login-error").textContent = "";
    await start();
  } catch (err) { byId("login-error").textContent = err.message; }
};
byId("logout").onclick = async () => { try { await post("/local/logout", {}); view.replaceChildren(); showLogin(); } catch (err) { notice(err.message,true); } };
byId("refresh").onclick = () => render();
window.addEventListener("hashchange", () => { if (!byId("app").hidden) render(); });
start().catch((err) => { showLogin(); byId("login-error").textContent = err.message; });
