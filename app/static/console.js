"use strict";
const $ = id => document.getElementById(id);
const labels = {api_requests: "API requests", export_rows: "Export rows"};
let token = "";
let busy = false;
function notice(message, error = false) {
  $("notice").textContent = message;
  $("notice").className = error ? "notice-error" : "muted";
}
function element(tag, value, style) {
  const node = document.createElement(tag);
  node.textContent = value;
  if (style) node.className = style;
  return node;
}
async function api(path, data, key = token) {
  const options = {headers: {Authorization: "Bearer " + key}, cache: "no-store"};
  if (data) {
    options.method = "POST";
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(data);
  }
  const response = await fetch(path, options);
  const body = await response.json();
  return {status: response.status, ok: response.ok, body};
}
function render(snapshot, audit) {
  $("tenant").textContent = snapshot.tenant + " · " + snapshot.plan;
  $("period").textContent = "Usage period: " + snapshot.period + " UTC";
  $("features").replaceChildren();
  Object.entries(snapshot.features).forEach(([key, item]) => {
    const card = element("article", "", "feature-card");
    card.append(element("h3", labels[key] || key));
    card.append(element("p", item.enabled ? item.used.toLocaleString() + " / " + item.limit.toLocaleString() : "Not enabled", "amount"));
    card.append(element("p", item.enabled ? item.remaining.toLocaleString() + " units remaining" : "Requires a different plan", "muted small"));
    if (item.enabled) {
      const bar = document.createElement("progress");
      bar.max = item.limit;
      bar.value = Math.min(item.used, item.limit);
      bar.setAttribute("aria-label", labels[key] + " used");
      card.append(bar);
    }
    $("features").append(card);
  });
  $("audit").replaceChildren();
  for (const event of audit.events) {
    const row = document.createElement("tr");
    const values = [event.event_key, labels[event.feature], event.requested_units, event.reason.replaceAll("_", " "), event.recorded_at.slice(0, 19).replace("T", " ")];
    values.forEach((value, index) => row.append(element("td", value, index === 3 ? (event.allowed ? "allowed" : "denied") : "")));
    $("audit").append(row);
  }
  $("empty-audit").hidden = audit.events.length > 0;
}
async function refresh(key = token) {
  const [usage, audit] = await Promise.all([api("/v1/usage", null, key), api("/v1/audit", null, key)]);
  if (!usage.ok || !audit.ok) throw new Error(usage.status === 401 ? "Invalid tenant API key." : "Unable to load tenant data.");
  render(usage.body, audit.body);
}
async function run(task) {
  if (busy) return;
  busy = true;
  document.querySelectorAll("button").forEach(button => button.disabled = true);
  try { await task(); }
  catch (error) { notice(error.message || "Request failed.", true); }
  finally {
    busy = false;
    document.querySelectorAll("button").forEach(button => button.disabled = false);
  }
}
function newKey() {
  // randomUUID is available on localhost / secure origins.
  $("key").value = crypto.randomUUID();
}
function disconnect() {
  token = "";
  $("token").value = "";
  $("workspace").hidden = true;
  for (const id of ["tenant", "period", "features", "audit", "decision"]) $(id).replaceChildren();
  $("decision-status").textContent = "No request yet.";
  newKey();
}
$("connect").addEventListener("submit", event => {
  event.preventDefault();
  const candidate = $("token").value.trim();
  disconnect();
  run(async () => {
    await refresh(candidate);
    token = candidate;
    $("workspace").hidden = false;
    notice("Connected. The key is retained only in this page's memory.");
  });
});
$("disconnect").addEventListener("click", () => { disconnect(); notice("Disconnected."); });
$("refresh").addEventListener("click", () => run(async () => { await refresh(); notice("Usage refreshed."); }));
$("new-key").addEventListener("click", newKey);
$("event-form").addEventListener("submit", event => {
  event.preventDefault();
  const consume = event.submitter?.value === "consume";
  const body = {feature: $("feature").value, units: Number($("units").value)};
  if (consume) body.event_key = $("key").value;
  run(async () => {
    const result = await api(consume ? "/v1/usage/events" : "/v1/entitlements/check", body);
    $("decision-status").textContent = "HTTP " + result.status + (result.body.replayed ? " · original outcome replayed" : "");
    $("decision").textContent = JSON.stringify(result.body, null, 2);
    if (consume) await refresh();
    notice(consume ? "Usage decision received." : "Check complete; no units reserved.");
  });
});
newKey();
