"use strict";

const $ = (sel) => document.querySelector(sel);
const esc = (v) => String(v ?? "-").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const show = (el, visible = true) => $(el).classList.toggle("hidden", !visible);
const LEVEL_ICON = { ok: "✔", info: "ℹ", warn: "⚠", block: "⛔" };

let subscriptions = [];
const selectedSubIds = new Set();
let discovery = null;
let assessments = [];
let strategies = {};
let pollTimer = null;

async function api(path, method = "GET", payload) {
  const resp = await fetch(path, {
    method,
    headers: { "Content-Type": "application/json", "X-Requested-With": "avd-assessor" },
    body: payload ? JSON.stringify(payload) : undefined,
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) throw new Error(data.error || `HTTP ${resp.status}`);
  return data;
}

async function busy(button, msgEl, label, fn) {
  const btn = typeof button === "string" ? $(button) : button;
  const msg = typeof msgEl === "string" ? $(msgEl) : msgEl;
  btn.disabled = true;
  msg.textContent = label;
  msg.classList.remove("error-msg");
  msg.classList.add("muted");
  try {
    await fn();
    msg.textContent = "";
  } catch (e) {
    msg.textContent = e.message;
    msg.classList.replace("muted", "error-msg");
  } finally {
    btn.disabled = false;
  }
}

// ------------------------------------------------------------------ authentication
function renderAuth(s) {
  const msg = $("#auth-msg");
  const signedIn = s.state === "signed_in";
  show("#btn-signout", signedIn || s.state === "pending");
  $("#btn-signin").disabled = s.state === "pending";
  $("#user-badge").textContent = signedIn ? `${s.user.name || ""} (${s.user.upn || s.user.objectId}) · tenant ${s.user.tenantId}` : "Not signed in";
  $("#user-name").textContent = signedIn ? s.user.name || s.user.upn || "Signed in" : s.state === "pending" ? "Signing in…" : "Not signed in";
  $("#user-upn").textContent = signedIn ? s.user.upn || s.user.objectId : "";
  $("#user-upn").title = signedIn ? `${s.user.upn || s.user.objectId} · tenant ${s.user.tenantId}` : "";
  $("#user-avatar").textContent = signedIn ? (s.user.name || s.user.upn || "?").trim().charAt(0).toUpperCase() : "?";
  if (s.state === "pending") {
    msg.innerHTML = s.deviceCode
      ? `<div class="devicecode">Open <a href="${esc(s.deviceCode.verificationUri)}" target="_blank" rel="noopener">${esc(s.deviceCode.verificationUri)}</a> and enter the code <code>${esc(s.deviceCode.userCode)}</code></div>`
      : `<span class="muted">Waiting for sign-in${s.method === "browser" ? " - complete it in the browser window that opened" : ""}…</span>`;
  } else if (s.state === "error") {
    msg.innerHTML = `<span class="error-msg">Sign-in failed: ${esc(s.error)}</span>`;
  } else if (signedIn) {
    msg.innerHTML = `<span class="lvl-ok">Signed in with ${esc(s.method)}.</span>`;
  } else {
    msg.textContent = "";
  }
}

async function pollAuth() {
  clearTimeout(pollTimer);
  const s = await api("/api/auth/status");
  renderAuth(s);
  if (s.state === "pending") pollTimer = setTimeout(pollAuth, 1500);
  else if (s.state === "signed_in" && !subscriptions.length) {
    refreshMigrations();
    await loadSubscriptions();
  }
  return s;
}

async function signIn() {
  resetBelow("subs");
  const method = document.querySelector("input[name=method]:checked").value;
  renderAuth(await api("/api/auth/start", "POST", { method, tenantId: $("#tenant").value }));
  pollAuth();
}

async function signOut() {
  renderAuth(await api("/api/auth/signout", "POST"));
  resetBelow("subs");
}

function resetBelow(step) {
  const order = ["subs", "discovery", "assess", "migrate", "readme"];
  for (const s of order.slice(order.indexOf(step))) show(`#step-${s}`, false);
  if (step === "subs") { subscriptions = []; selectedSubIds.clear(); }
  if (order.indexOf(step) <= 1) discovery = null;
  assessments = [];
  show("#readme-out", false);
  resetMigrateForm();
}

// ------------------------------------------------------------------ subscriptions
async function loadSubscriptions() {
  const data = await api("/api/subscriptions");
  subscriptions = data.subscriptions;
  renderSubscriptions();
  show("#step-subs");
}

function renderSubscriptions() {
  const filter = $("#sub-filter").value.toLowerCase();
  $("#subs").innerHTML = subscriptions
    .filter((s) => !filter || `${s.name} ${s.id}`.toLowerCase().includes(filter))
    .map((s) => `<label><input type="checkbox" value="${esc(s.id)}" ${selectedSubIds.has(s.id) ? "checked" : ""}> ${esc(s.name)} <span class="muted">${esc(s.id)} · ${esc(s.state)}</span></label>`)
    .join("") || '<span class="muted">No subscription visible for this account.</span>';
}

function selectedSubs() {
  return [...selectedSubIds];
}

// ------------------------------------------------------------------ discovery
async function discover() {
  resetBelow("discovery");
  await busy("#btn-discover", "#discover-msg", "Discovering host pools and session hosts…", async () => {
    discovery = await api("/api/discover", "POST", { subscriptionIds: selectedSubs() });
    renderDiscovery();
    show("#step-discovery");
  });
}

function subName(id) {
  return (subscriptions.find((s) => s.id.toLowerCase() === (id || "").toLowerCase()) || {}).name || id;
}

const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;

function countBy(values) {
  const m = new Map();
  values.filter(Boolean).forEach((v) => m.set(v, (m.get(v) || 0) + 1));
  return [...m.entries()].map(([k, n]) => (n > 1 ? `${k} ×${n}` : k)).join(", ");
}

const subnetLabel = (id) => (id ? id.split("/virtualNetworks/").pop().replace("/subnets/", "/") : "");

function poolSummaryHtml(p) {
  const hosts = p.sessionHosts;
  if (!hosts.length) return '<span class="muted">No session hosts</span>';
  const avail = hosts.filter((h) => h.status === "Available").length;
  const sessions = hosts.reduce((n, h) => n + (h.sessions || 0), 0);
  const assigned = hosts.filter((h) => h.assignedUser).length;
  const unhealthy = hosts.filter((h) => h.healthFailures.length).length;
  const parts = [
    plural(hosts.length, "host"),
    `<span class="${avail === hosts.length ? "lvl-ok" : "lvl-warn"}">${avail} available</span>`,
    plural(sessions, "session"),
  ];
  if (p.hostPoolType === "Personal") parts.push(`${assigned} assigned`);
  if (unhealthy) parts.push(`<span class="lvl-warn">⚠ ${unhealthy} unhealthy</span>`);
  const sizes = countBy(hosts.map((h) => h.vm && h.vm.size));
  if (sizes) parts.push(esc(sizes));
  const subnets = countBy(hosts.map((h) => subnetLabel(h.subnetId)));
  if (subnets) parts.push(`subnet ${esc(subnets)}`);
  return parts.join(" · ");
}

function selectedCount(poolId) {
  const boxes = [...document.querySelectorAll(`.vm-select[data-pool="${CSS.escape(poolId)}"]`)];
  return `${boxes.filter((b) => b.checked).length}/${boxes.length} selected`;
}

function renderDiscovery() {
  const errors = discovery.errors.map((e) => `<div class="error-msg">${esc(e.subscriptionId || e.hostPool)}: ${esc(e.error)}</div>`).join("");
  if (!discovery.hostPools.length) {
    $("#discovery").innerHTML = errors + '<p class="muted">No AVD host pool found in the selected subscriptions.</p>';
    return;
  }
  $("#discovery").innerHTML = errors + discovery.hostPools.map((p) => {
    const rows = p.sessionHosts.map((h) => {
      const vm = h.vm;
      const box = vm ? `<input type="checkbox" class="vm-select" data-vm="${esc(h.vmId)}" data-pool="${esc(p.id)}" checked>` : "";
      return `<tr><td>${box}</td><td>${esc(vm ? vm.name : "(VM not found)")}</td><td>${esc(h.name)}</td>
        <td class="status-${esc(h.status)}">${esc(h.status)}${h.healthFailures.length ? ` <span class="lvl-warn" title="${esc(h.healthFailures.join(", "))}">⚠</span>` : ""}</td>
        <td>${esc(vm && vm.location)}</td><td>${esc(vm && vm.size)}</td><td>${esc(subnetLabel(h.subnetId) || null)}</td><td>${esc(h.sessions)}</td><td>${esc(h.assignedUser)}</td></tr>`;
    }).join("");
    return `<div class="pool">
      <input type="checkbox" class="pool-select" data-pool="${esc(p.id)}" title="Select all the VMs of this pool" ${p.sessionHosts.some((h) => h.vm) ? "checked" : "disabled"}>
      <details class="pool-details">
        <summary>
          <div class="pool-head"><strong>${esc(p.name)}</strong>
            <span class="tag">${esc(p.hostPoolType)}</span><span class="tag">${esc(p.joinType)}</span><span class="tag">${esc(p.sessionHostLocation)}</span>
            <span class="muted pool-count" data-pool="${esc(p.id)}"></span></div>
          <div class="pool-summary">${poolSummaryHtml(p)}</div>
        </summary>
        <div class="muted pool-meta">${esc(subName(p.subscriptionId))} / ${esc(p.resourceGroup)} · metadata ${esc(p.metadataLocation)} · start VM on connect: ${p.startVMOnConnect ? "yes" : "no"}</div>
        ${p.sessionHosts.length ? `<table><tr><th></th><th>VM</th><th>Session host</th><th>Status</th><th>Region</th><th>Size</th><th>Subnet</th><th>Sessions</th><th>Assigned user</th></tr>${rows}</table>` : '<p class="muted">No session hosts.</p>'}
      </details>
    </div>`;
  }).join("");
  $("#target-pools").innerHTML = poolPickerHtml("target-pool", [], null);
  $("#target-subnet").innerHTML = subnetOptions("");
  wirePoolPicker($("#target-pools"));
  wireSubnetSelect($("#target-subnet"), $("#target-location"));
  loadLocations().catch(() => {});
  const refreshCounts = () => document.querySelectorAll(".pool-count").forEach((el) => { el.textContent = selectedCount(el.dataset.pool); });
  document.querySelectorAll(".pool-select").forEach((cb) => cb.addEventListener("change", () => {
    document.querySelectorAll(`.vm-select[data-pool="${CSS.escape(cb.dataset.pool)}"]`).forEach((v) => { v.checked = cb.checked; });
    refreshCounts();
  }));
  document.querySelectorAll(".vm-select").forEach((cb) => cb.addEventListener("change", () => {
    const all = [...document.querySelectorAll(`.vm-select[data-pool="${CSS.escape(cb.dataset.pool)}"]`)];
    const head = document.querySelector(`.pool-select[data-pool="${CSS.escape(cb.dataset.pool)}"]`);
    head.checked = all.some((b) => b.checked);
    head.indeterminate = head.checked && !all.every((b) => b.checked);
    refreshCounts();
  }));
  refreshCounts();
}

// Dropdown with one checkbox per host pool (none ticked = all other pools)
function poolPickerHtml(cls, wanted, sourceId) {
  const want = (wanted || []).map((x) => x.toLowerCase());
  const src = (sourceId || "").toLowerCase();
  const items = (discovery ? discovery.hostPools : []).map((p) => `<label class="dropdown-item">
      <input type="checkbox" class="${cls}" value="${esc(p.id)}" data-name="${esc(p.name)}" ${want.includes(p.id.toLowerCase()) ? "checked" : ""}>
      <span>${esc(p.name)} <span class="muted">${esc(p.sessionHostLocation)} · ${esc(p.hostPoolType)}${p.id.toLowerCase() === src ? " · current pool (needs another region)" : ""}</span></span></label>`).join("");
  return `<details class="dropdown"><summary class="dropdown-toggle"></summary><div class="dropdown-menu">${items}</div></details>`;
}

function wirePoolPicker(root) {
  const dd = root.querySelector(".dropdown");
  const update = () => {
    const names = [...dd.querySelectorAll("input:checked")].map((cb) => cb.dataset.name);
    dd.querySelector(".dropdown-toggle").textContent = names.length ? names.join(", ") : "All other host pools";
  };
  dd.addEventListener("change", update);
  update();
}

document.addEventListener("click", (e) => {
  document.querySelectorAll("details.dropdown[open]").forEach((d) => { if (!d.contains(e.target)) d.open = false; });
});

// Target subnets: the subnets already used by the session hosts of the discovered pools; in a region where
// no pool has session hosts, the session-host capable subnets of that region's VNets (fetched on demand)
const regionSubnets = {};
const knownLocations = () => new Set((discovery && discovery.subnets || []).map((s) => s.location));
const targetSub = () => ((discovery && discovery.hostPools[0]) || {}).subscriptionId || selectedSubs()[0];

function regionSubnetGroup(loc, selected) {
  const sel = (selected || "").toLowerCase();
  const list = regionSubnets[loc] || [];
  if (!list.length) return "";
  return `<optgroup class="region-subnets" data-location="${esc(loc)}" label="${esc(loc)} - VNet subnets (no host pool here yet)">${list.map((s) =>
    `<option value="${esc(s.id)}" data-location="${esc(s.location)}" ${s.id.toLowerCase() === sel ? "selected" : ""}>${esc(s.vnet)}/${esc(s.name)} ${esc(s.prefix || "")} (${esc(s.resourceGroup)})</option>`).join("")}</optgroup>`;
}

function subnetOptions(selected) {
  const sel = (selected || "").toLowerCase();
  const groups = new Map();
  (discovery && discovery.subnets || []).forEach((s) => {
    if (!groups.has(s.location)) groups.set(s.location, []);
    groups.get(s.location).push(`<option value="${esc(s.id)}" data-location="${esc(s.location)}" ${s.id.toLowerCase() === sel ? "selected" : ""}>${esc(s.vnet)}/${esc(s.name)} - ${esc(s.hostPools.join(", "))} (${s.hosts} host${s.hosts === 1 ? "" : "s"})</option>`);
  });
  const extra = sel && Object.keys(regionSubnets).find((l) => regionSubnets[l].some((s) => s.id.toLowerCase() === sel));
  return '<option value="">Auto - subnet of the target pool\'s session hosts</option>'
    + [...groups.entries()].map(([loc, opts]) => `<optgroup label="${esc(loc)}">${opts.join("")}</optgroup>`).join("")
    + (extra ? regionSubnetGroup(extra, sel) : "");
}

// A selected subnet fixes the target region; a region without host pool subnets offers its VNet subnets
function wireSubnetSelect(subnetSel, locationSel) {
  const hint = document.createElement("span");
  hint.className = "subnet-hint";
  (subnetSel.closest("label") || subnetSel).after(hint);
  const sync = () => {
    const opt = subnetSel.selectedOptions[0];
    const loc = opt && opt.dataset.location;
    if (loc) locationSel.value = loc;
    locationSel.disabled = Boolean(loc);
    subnetSel.classList.toggle("needs-choice", Boolean(subnetSel.querySelector("optgroup.region-subnets")) && !subnetSel.value);
    hint.hidden = Boolean(subnetSel.value);
  };
  const offerRegion = async () => {
    const loc = locationSel.value;
    subnetSel.querySelectorAll("optgroup.region-subnets").forEach((g) => { if (g.dataset.location !== loc) g.remove(); });
    hint.innerHTML = "";
    if (loc && !knownLocations().has(loc) && targetSub()) {
      try {
        if (!(loc in regionSubnets)) {
          hint.innerHTML = `<span class="muted">Looking for VNets in ${esc(loc)}…</span>`;
          regionSubnets[loc] = (await api(`/api/region-subnets?subscriptionId=${encodeURIComponent(targetSub())}&location=${encodeURIComponent(loc)}`)).subnets;
        }
        if (locationSel.value !== loc) return;
        const list = regionSubnets[loc];
        if (!subnetSel.querySelector("optgroup.region-subnets")) subnetSel.insertAdjacentHTML("beforeend", regionSubnetGroup(loc, ""));
        hint.innerHTML = list.length
          ? `<span class="lvl-warn">No host pool uses a subnet in ${esc(loc)}:</span> choose one of its ${list.length} VNet subnet(s) in <i>Target subnet</i>`
          : `<span class="lvl-warn">No VNet in ${esc(loc)}</span> in this subscription: create one (NAT gateway, DNS, peering) first`;
      } catch (e) {
        hint.innerHTML = `<span class="lvl-warn">Cannot list the VNets of ${esc(loc)}: ${esc(e.message)}</span>`;
      }
    }
    sync();
  };
  subnetSel.addEventListener("change", sync);
  locationSel.addEventListener("change", () => { offerRegion(); });
  offerRegion();
  return sync;
}

// ------------------------------------------------------------------ assessment
let locations = [];

async function loadLocations() {
  const sub = targetSub();
  if (!sub) return;
  locations = (await api(`/api/locations?subscriptionId=${encodeURIComponent(sub)}`)).locations;
  $("#target-location").innerHTML = '<option value="">Host pool region (default)</option>' + locationOptions("");
  $("#target-subnet").dispatchEvent(new Event("change"));
  $("#target-location").dispatchEvent(new Event("change"));
}

function locationOptions(selected) {
  return locations.map((l) => `<option value="${esc(l.name)}" ${l.name === selected ? "selected" : ""}>${esc(l.displayName)} (${esc(l.name)})</option>`).join("");
}

function assessOptions() {
  return { targetHostPoolIds: [...document.querySelectorAll(".target-pool:checked")].map((cb) => cb.value),
    targetLocation: $("#target-location").value, targetSubnetId: $("#target-subnet").value };
}

async function assess() {
  const items = [...document.querySelectorAll(".vm-select:checked")].map((cb) => ({ vmId: cb.dataset.vm, hostPoolId: cb.dataset.pool }));
  resetBelow("assess");
  await busy("#btn-assess", "#assess-msg", `Assessing ${items.length} VM(s) - disks, network, SKUs, quotas…`, async () => {
    const data = await api("/api/assess", "POST", { items, ...assessOptions() });
    strategies = data.strategies;
    assessments = data.results;
    renderAssessments();
    show("#step-assess");
    show("#step-migrate", assessments.some(migratable));
    show("#step-readme", assessments.some(migratable));
  });
}

function table(headers, rows) {
  return `<table><tr>${headers.map((h) => `<th>${esc(h)}</th>`).join("")}</tr>${rows.join("")}</table>`;
}

function renderCandidate(a, c, selectedIdx, idx) {
  const fam = c.quota.family;
  const quota = fam ? `${esc(fam.label || fam.name)}: ${esc(fam.current)}/${esc(fam.limit)} (free ${esc(fam.free)})` : "-";
  const compatible = Object.entries(c.strategies || {}).filter(([, v]) => v.compatible);
  const options = compatible
    .map(([k, v]) => `<option value="${esc(k)}" title="${esc(strategies[k])}" ${k === c.strategy ? "selected" : ""}>${esc(k)}${v.blocking ? " (quota!)" : ""}</option>`)
    .join("");
  const strategyCell = compatible.length
    ? `<select class="strategy" data-vm="${esc(a.vm.id)}" data-pool="${esc(c.hostPool.id)}">${options}</select>`
    : '<span class="lvl-block">None compatible</span>';
  const fam2 = c.quota.family;
  const quotaOk = !fam2 || Number(fam2.free) >= Number(c.quota.neededVcpus);
  const selected = idx === selectedIdx;
  return `<tr class="${selected ? "selected" : ""} ${c.blocking ? "blocking" : ""}">
    <td><input type="radio" name="target-${esc(a.vm.id)}" value="${esc(c.hostPool.id)}" ${selected ? "checked" : ""} ${compatible.length ? "" : "disabled"}></td>
    <td><strong>${esc(c.hostPool.name)}</strong>${c.samePool ? ' <span class="badge">current pool</span>' : ""}<br><span class="muted">${esc(c.targetLocation)}${c.regionOverride ? " (selected region)" : ""}</span></td>
    <td>${strategyCell}</td>
    <td><span class="${c.sku.status === "available" ? "lvl-ok" : "lvl-warn"}" title="${esc(c.sku.detail)}">${c.sku.status === "available" ? "✔" : "⚠"} ${esc(c.sku.size)}</span>${c.suggestedSize && c.suggestedSize !== c.sku.size ? ` <span class="muted">→ ${esc(c.suggestedSize)}</span>` : ""}
      <br><span class="${quotaOk ? "muted" : "lvl-block"}" title="${quota}">quota: ${fam2 ? `${esc(fam2.free)} free / ${esc(c.quota.neededVcpus)} needed` : "-"}</span></td>
    <td class="checks-cell" data-cand="${idx}">${checksSummaryHtml(c, c.strategy)}</td></tr>`;
}

const checkHtml = (k) => `<li class="lvl-${esc(k.level)}">${LEVEL_ICON[k.level] || ""} ${esc(k.message)}</li>`;

// Warnings and blocking checks that apply to one strategy (checks without a scope apply to all)
function strategyIssues(c, strategy) {
  return c.checks.filter((k) => (k.level === "warn" || k.level === "block") && (!k.strategies || !strategy || k.strategies.includes(strategy)));
}

function checksSummaryHtml(c, strategy) {
  const issues = strategyIssues(c, strategy);
  if (!strategy) return `<ul class="checks">${issues.map(checkHtml).join("") || checkHtml({ level: "block", message: "No compatible strategy" })}</ul>`;
  return issues.length ? `<ul class="checks">${issues.map(checkHtml).join("")}</ul>` : `<span class="lvl-ok">✔ No issue for ${esc(strategy)}</span>`;
}


function targetOptionsHtml(a, idx) {
  const sel = a.targetSelection || {};
  return `<div class="row target-opts">
      <span>Target host pools</span><span class="vm-pool-picker">${poolPickerHtml("vm-target-pool", sel.hostPoolIds, a.sourceHostPool.id)}</span>
      <label>Target subnet <select class="vm-subnet">${subnetOptions(sel.subnetId || "")}</select></label>
      <label>Target region <select class="vm-location"><option value="">Host pool region (default)</option>${locationOptions(sel.location || "")}</select></label>
      <button class="secondary btn-vm-retarget" data-idx="${idx}">Re-evaluate targets</button><span class="vm-retarget-msg"></span></div>`;
}

async function retarget(btn) {
  const card = btn.closest(".vm-card");
  const idx = Number(btn.dataset.idx);
  const r = assessments[idx];
  await busy(btn, card.querySelector(".vm-retarget-msg"), "Re-evaluating SKUs, quotas, network and service feasibility…", async () => {
    const data = await api("/api/candidates", "POST", {
      vmId: r.assessment.vm.id, targetLocation: card.querySelector(".vm-location").value, targetSubnetId: card.querySelector(".vm-subnet").value,
      targetHostPoolIds: [...card.querySelectorAll(".vm-target-pool:checked")].map((cb) => cb.value),
    });
    assessments[idx] = { ok: true, assessment: data.assessment };
    renderAssessments();
    show("#step-migrate", assessments.some(migratable));
    show("#step-readme", assessments.some(migratable));
  });
}

const migratable = (r) => r.ok && r.assessment.candidates.some((c) => c.strategy);

// Recommended candidate of an assessment and its status for the recommended strategy
function vmStatus(r) {
  if (!r.ok) return { icon: "✖", cls: "lvl-block", text: "assessment failed" };
  const c = r.assessment.candidates.find((x) => x.strategy);
  if (!c) return { icon: "⛔", cls: "lvl-block", text: "no compatible target" };
  const issues = strategyIssues(c, c.strategy);
  const blocks = issues.filter((k) => k.level === "block").length;
  if (blocks) return { c, icon: "⛔", cls: "lvl-block", text: `${plural(blocks, "blocking issue")}` };
  if (issues.length) return { c, icon: "⚠", cls: "lvl-warn", text: plural(issues.length, "warning") };
  return { c, icon: "✔", cls: "lvl-ok", text: "ready" };
}

function assessSummaryHtml() {
  const rows = assessments.map((r, idx) => {
    if (!r.ok) return `<tr><td colspan="6">${esc(r.vmId)}</td><td class="lvl-block">✖ ${esc(r.error)}</td></tr>`;
    const a = r.assessment;
    const st = vmStatus(r);
    return `<tr data-idx="${idx}"><td><a href="#" class="vm-link" data-idx="${idx}" title="Show all the details">${esc(a.vm.name)}</a></td>
      <td>${esc(a.sourceHostPool.name)}</td><td>${esc(a.vm.location)}</td><td>${esc(a.vm.size)}</td>
      <td>${st.c ? `${esc(st.c.hostPool.name)} <span class="muted">(${esc(st.c.targetLocation)})</span>` : "-"}</td>
      <td>${st.c ? esc(st.c.strategy) : "-"}</td><td class="${st.cls}">${st.icon} ${esc(st.text)}</td></tr>`;
  });
  const counts = {};
  assessments.forEach((r) => {
    const st = vmStatus(r);
    const k = st.cls === "lvl-ok" ? "ready" : st.cls === "lvl-warn" ? "with warnings" : "blocked";
    counts[k] = (counts[k] || 0) + 1;
  });
  return `<div class="assess-summary">
    <div class="row"><strong>${plural(assessments.length, "VM")} assessed</strong>
      ${Object.entries(counts).map(([k, n]) => `<span class="tag">${n} ${esc(k)}</span>`).join("")}</div>
    ${table(["VM", "Source host pool", "Region", "Size", "Recommended target", "Strategy", "Status"], rows)}</div>
    <h3>Details per VM</h3>`;
}

function vmCardHtml(r, idx) {
  if (!r.ok) return `<div class="vm-card error"><h3>${esc(r.vmId)}</h3><div class="error-msg">${esc(r.error)}</div></div>`;
  const a = r.assessment;
  const vm = a.vm;
  const sh = a.sessionHost || {};
  const st = vmStatus(r);
  return `<details class="vm-card" data-vm="${esc(vm.id)}">
    <summary><strong>${esc(vm.name)}</strong> <span class="muted">${esc(a.sourceHostPool.name)} · ${esc(vm.location)} · ${esc(vm.size)}</span>
      → ${st.c ? `${esc(st.c.hostPool.name)} (${esc(st.c.targetLocation)}, ${esc(st.c.strategy)})` : "-"} <span class="${st.cls}">${st.icon} ${esc(st.text)}</span></summary>
    <div class="row">
      <span class="tag">${esc(vm.vcpus)} vCPU · ${esc(vm.memoryGb)} GiB</span><span class="tag">${esc(vm.powerState)}</span>
      <span class="tag">${esc(vm.securityType)} Gen${esc((vm.hyperVGeneration || "").replace("V", ""))}</span><span class="tag">${esc(vm.joinType)}</span>
      <span class="muted">Session host ${esc(sh.status)}, ${esc(sh.sessions)} session(s)</span>
      <a href="#" class="vm-link" data-idx="${idx}">All details…</a>
    </div>
    ${targetOptionsHtml(a, idx)}
    ${a.candidates.length
      ? table(["", "Target host pool", "Strategy", "Size / quota", "Issues (selected strategy)"],
        a.candidates.map((c, i) => renderCandidate(a, c, a.candidates.findIndex((x) => x.strategy), i)))
      : '<p class="muted">No other host pool discovered: select more subscriptions, or select another target region to keep the current pool and move the VM.</p>'}
    ${migratable(r) ? `<div class="row vm-runbook">
        <button class="btn-vm-readme secondary" data-idx="${idx}">Runbook for this VM</button>
        <button class="btn-vm-migrate warn-btn" data-idx="${idx}">Migrate this VM…</button><span class="vm-readme-msg"></span>
      </div>
      <div class="vm-readme-out hidden"><div class="row"><a class="button vm-readme-download" href="#">Download</a><span class="muted vm-readme-path"></span></div>
        <div class="md-preview"></div></div>` : ""}
  </details>`;
}

function renderAssessments() {
  const open = new Set([...document.querySelectorAll("#assessments details.vm-card[open]")].map((d) => d.dataset.vm));
  $("#assessments").innerHTML = assessSummaryHtml() + assessments.map(vmCardHtml).join("");
  document.querySelectorAll("#assessments details.vm-card").forEach((d) => { if (open.has(d.dataset.vm)) d.open = true; });
  document.querySelectorAll("#assessments input[type=radio]").forEach((rb) => rb.addEventListener("change", () => {
    rb.closest("table").querySelectorAll("tr").forEach((tr) => tr.classList.remove("selected"));
    rb.closest("tr").classList.add("selected");
    renderMigrate();
  }));
  document.querySelectorAll("#assessments select.strategy").forEach((sel) => sel.addEventListener("change", () => {
    const r = assessments.find((x) => x.ok && x.assessment.vm.id === sel.dataset.vm);
    const cand = r.assessment.candidates.find((c) => c.hostPool.id === sel.dataset.pool);
    sel.closest("tr").querySelector(".checks-cell").innerHTML = checksSummaryHtml(cand, sel.value);
    renderMigrate();
  }));
  document.querySelectorAll(".vm-link").forEach((l) => l.addEventListener("click", (e) => { e.preventDefault(); openVmDetails(Number(l.dataset.idx)); }));
  document.querySelectorAll(".btn-vm-retarget").forEach((btn) => btn.addEventListener("click", () => retarget(btn)));
  document.querySelectorAll("#assessments .vm-card").forEach((card) => {
    const picker = card.querySelector(".vm-pool-picker");
    if (picker) wirePoolPicker(picker);
    const subnet = card.querySelector(".vm-subnet");
    if (subnet) wireSubnetSelect(subnet, card.querySelector(".vm-location"));
  });
  document.querySelectorAll(".btn-vm-readme").forEach((btn) => btn.addEventListener("click", () => generateVmReadme(btn)));
  document.querySelectorAll(".btn-vm-migrate").forEach((btn) => btn.addEventListener("click", () => migrateOne(Number(btn.dataset.idx))));
  renderMigrate();
  loadLatestJobs().catch(() => {});
}

// ------------------------------------------------------------------ migration block: VMs of one source host pool -> one target host pool
let latestJobs = {};

async function loadLatestJobs() {
  const { jobs } = await api("/api/jobs");
  latestJobs = {};
  for (const j of jobs) latestJobs[j.vmId.toLowerCase()] = j;
  renderMigrate();
}

function migrateVmIds() {
  return [...document.querySelectorAll(".mig-select:checked")].map((cb) => assessments[Number(cb.dataset.idx)].assessment.vm.id);
}

function renderMigrate() {
  const root = $("#migrate");
  const checked = new Set(migrateVmIds());
  const rows = assessments.map((r, idx) => [r, idx]).filter(([r]) => migratable(r)).map(([r, idx]) => {
    const a = r.assessment;
    const sel = selectionFor(r);
    const cand = a.candidates.find((c) => c.hostPool.id === sel.targetHostPoolId);
    const st = vmStatus(r);
    const job = latestJobs[a.vm.id.toLowerCase()];
    return `<tr><td><input type="checkbox" class="mig-select" data-idx="${idx}" data-pool="${esc(a.sourceHostPool.id)}" ${checked.has(a.vm.id) ? "checked" : ""}></td>
      <td><a href="#" class="vm-link" data-idx="${idx}" title="Show all the details">${esc(a.vm.name)}</a></td><td>${esc(a.sourceHostPool.name)}</td>
      <td>${cand ? `${esc(cand.hostPool.name)} <span class="muted">(${esc(sel.targetLocation)})</span>` : "-"}</td><td>${esc(sel.strategy)}</td>
      <td class="${st.cls}">${st.icon} ${esc(st.text)}</td>
      <td>${job ? `<span class="st st-${esc(job.status)}">${esc(JOB_LABEL[job.status] || job.status)}</span> <span class="muted">${esc(job.strategy)}</span>` : '<span class="muted">-</span>'}</td></tr>`;
  });
  root.innerHTML = rows.length
    ? `${table(["", "VM", "Source host pool", "Target (from the assessment)", "Strategy", "Assessment", "Last migration"], rows)}
      <div class="row"><button id="btn-migrate" class="warn-btn" disabled>Migrate selected VMs…</button>
        <span id="migrate-msg" class="muted"></span></div>`
    : '<p class="muted">No assessed VM can be migrated.</p>';
  root.querySelectorAll(".vm-link").forEach((l) => l.addEventListener("click", (e) => { e.preventDefault(); openVmDetails(Number(l.dataset.idx)); }));
  if (rows.length) wireMigrateSelection();
}

function wireMigrateSelection() {
  const boxes = [...document.querySelectorAll(".mig-select")];
  const update = () => {
    const checked = boxes.filter((b) => b.checked);
    const pool = checked.length ? checked[0].dataset.pool : null;
    boxes.forEach((b) => {
      const other = pool !== null && b.dataset.pool !== pool;
      b.disabled = other;
      b.title = other ? "Another source host pool: migrate it in another batch" : "";
    });
    const btn = $("#btn-migrate");
    btn.disabled = !checked.length;
    btn.textContent = checked.length > 1 ? `Migrate ${plural(checked.length, "selected VM")}…` : checked.length ? "Migrate the selected VM…" : "Migrate selected VMs…";
    $("#migrate-msg").textContent = checked.length > 1
      ? "One target host pool, one strategy and one set of parameters for all the selected VMs."
      : "Tick VMs of the same source host pool. Several VMs are migrated together with one set of parameters.";
  };
  boxes.forEach((b) => b.addEventListener("change", update));
  $("#btn-migrate").addEventListener("click", () => openMigration().catch(() => {}));
  update();
}

function resetMigrateForm() {
  const panel = $("#migrate-form");
  clearInterval(panel.jobTimer);
  delete panel.dataset.job;
  panel.innerHTML = "";
  panel.classList.add("hidden");
  return panel;
}

async function openMigration() {
  const vmIds = migrateVmIds();
  if (vmIds.length === 1) return openApply(assessments.findIndex((r) => r.ok && r.assessment.vm.id === vmIds[0]));
  return openGroup({ vmIds });
}

function migrateOne(idx) {
  document.querySelectorAll(".mig-select").forEach((cb) => { cb.checked = Number(cb.dataset.idx) === idx; });
  document.querySelectorAll(".mig-select").forEach((cb) => cb.dispatchEvent(new Event("change")));
  $("#step-migrate").scrollIntoView({ behavior: "smooth" });
  openMigration().catch(() => {});
}

function groupRequest(panel) {
  const val = (sel) => (panel.querySelector(sel) || {}).value || "";
  return {
    vmIds: JSON.parse(panel.dataset.vms), targetHostPoolId: val(".grp-target"), strategy: val(".grp-strategy"),
    targetSubnetId: val(".grp-subnet"), targetLocation: val(".grp-location"),
    variables: Object.fromEntries([...panel.querySelectorAll(".grp-var")].map((i) => [i.dataset.name, i.value])),
  };
}

async function openGroup(req) {
  await busy("#btn-migrate", "#migrate-msg", "Preparing the execution plans and checking the Azure CLI…", async () => {
    const data = await api("/api/execute/group/plan", "POST", req);
    renderGroupForm(resetMigrateForm(), data, req);
  });
}

function renderGroupForm(panel, data, req) {
  const ready = data.items.filter((i) => i.ready);
  const user = $("#user-badge").textContent;
  const opt = (v, label, sel) => `<option value="${esc(v)}" ${v === sel ? "selected" : ""}>${esc(label)}</option>`;
  panel.dataset.vms = JSON.stringify(req.vmIds);
  const params = data.parameters.map((p) => `<tr><td><code>${esc(p.name)}</code></td>
      <td><input class="grp-var" data-name="${esc(p.name)}" value="${esc(p.value)}" size="60" placeholder="${p.varies ? "empty = keep the value of each VM" : ""}"></td>
      <td class="muted">${p.varies ? `<span class="lvl-warn">differs per VM</span> (${p.values.map(esc).join(", ")})<br>` : ""}${esc(p.comment)}</td></tr>`);
  panel.innerHTML = `<h4>Migrate ${plural(req.vmIds.length, "VM")} of ${esc(data.sourceHostPool)}</h4>
    <div class="row">
      <label>Target host pool <select class="grp-target">${data.targets.map((t) => opt(t.id, `${t.name} (${t.location})`, data.targetHostPoolId)).join("")}</select></label>
      <label>Strategy <select class="grp-strategy">${data.strategies.map((k) => opt(k, k, data.strategy)).join("")}</select></label>
      <label>Target subnet <select class="grp-subnet">${subnetOptions(req.targetSubnetId || "")}</select></label>
      <label>Target region <select class="grp-location"><option value="">Host pool / assessed region</option>${locationOptions(req.targetLocation || "")}</select></label>
    </div>
    <div class="muted">Only the target host pools and strategies usable by every selected VM are offered.</div>
    <h4>Migration parameters (shared by all the VMs)</h4>
    ${params.length ? table(["Parameter", "Value", ""], params) : '<p class="muted">No editable parameter for this strategy.</p>'}
    <div class="row"><button class="btn-grp-check secondary">Re-check with these parameters</button></div>
    <h4>VMs</h4>
    ${table(["VM", "New name", "Size", "Steps", "Pre-flight"], data.items.map((i) => `<tr><td>${esc(i.vm)}</td>
      <td>${esc((i.names || {}).NEW_VM_NAME || "(kept)")}</td><td>${esc((i.names || {}).TGT_SIZE || "-")}</td><td>${esc(i.steps ?? "-")}</td>
      <td>${i.ready ? '<span class="lvl-ok">✔ ready</span>' : ""}<ul class="checks">${i.checks.map(checkHtml).join("")}</ul></td></tr>`))}
    ${data.secrets.length ? `<div class="row">${secretInputs(data.secrets)} <span class="muted">used by every migration</span></div>` : ""}
    <div class="row">
      <label><input type="radio" name="grp-mode" value="auto" checked> Run automatically</label>
      <label><input type="radio" name="grp-mode" value="step"> Step by step</label>
      <label>Run at most <input type="number" class="grp-parallel" min="1" max="20" value="3" size="3"> migrations at the same time</label>
    </div>
    <div class="muted">The jobs pause at manual and destructive steps (e.g. commit) until you confirm them. The removal of the old resources is never run by the app.</div>
    <label class="confirm"><input type="checkbox" class="grp-confirm"> I understand that this signs users out of ${ready.length} VM(s) and creates, changes and deletes Azure resources as ${esc(user)}.</label>
    <div class="row"><button class="btn-grp-start warn-btn" ${ready.length === data.items.length && ready.length ? "" : "disabled"}>Start ${plural(ready.length, "migration")}</button>
      <button class="btn-grp-close secondary">Close</button><span class="grp-msg"></span></div>`;
  panel.classList.remove("hidden");
  wireSubnetSelect(panel.querySelector(".grp-subnet"), panel.querySelector(".grp-location"));
  const recheck = (btn) => busy(btn, panel.querySelector(".grp-msg"), "Re-checking…", async () => {
    const r = groupRequest(panel);
    renderGroupForm(panel, await api("/api/execute/group/plan", "POST", r), r);
  });
  panel.querySelectorAll(".grp-target, .grp-strategy, .grp-subnet, .grp-location").forEach((s) => s.addEventListener("change", () => {
    // a new target or strategy has its own default parameters
    if (!s.classList.contains("grp-subnet") && !s.classList.contains("grp-location")) panel.querySelectorAll(".grp-var").forEach((i) => i.remove());
    recheck(panel.querySelector(".btn-grp-check")).catch(() => {});
  }));
  panel.querySelector(".btn-grp-check").addEventListener("click", (e) => recheck(e.target).catch(() => {}));
  panel.querySelector(".btn-grp-close").addEventListener("click", () => panel.classList.add("hidden"));
  const start = panel.querySelector(".btn-grp-start");
  start.addEventListener("click", () => busy(start, panel.querySelector(".grp-msg"), "Starting…", async () => {
    if (!panel.querySelector(".grp-confirm").checked) throw new Error("Tick the confirmation box first");
    await api("/api/execute/group/start", "POST", {
      ...groupRequest(panel), secrets: secretValues(panel), confirm: true,
      mode: panel.querySelector("input[name=grp-mode]:checked").value, maxParallel: Number(panel.querySelector(".grp-parallel").value),
    });
    panel.classList.add("hidden");
    await refreshMigrations();
    loadLatestJobs().catch(() => {});
    $("#step-migrations").scrollIntoView({ behavior: "smooth" });
  }));
}

function openVmDetails(idx) {
  const a = assessments[idx].assessment;
  const vm = a.vm;
  const sh = a.sessionHost || {};
  const dev = a.entraDevice;
  const devText = !dev ? "-" : dev.lookup !== "ok" ? `Lookup unavailable (${esc(dev.error)})`
    : dev.devices.length ? dev.devices.map((d) => `${esc(d.displayName)} (${esc(d.trustType)}, created ${esc(d.createdDateTime)})`).join(", ") : "No Entra device with this name";
  const kv = (rows) => `<table class="kv">${rows.map(([k, v]) => `<tr><th>${esc(k)}</th><td>${v}</td></tr>`).join("")}</table>`;
  const cands = a.candidates.map((c) => {
    const st = Object.entries(c.strategies || {}).map(([k, v]) => `<tr><td><strong>${esc(k)}</strong>${k === c.strategy ? ' <span class="tag">recommended</span>' : ""}</td>
      <td>${v.compatible ? `<span class="lvl-ok">✔ compatible</span>${v.blocking ? ' <span class="lvl-block">quota!</span>' : ""}` : '<span class="lvl-block">✖ not compatible</span>'}</td>
      <td class="muted">${esc(v.reason || strategies[k] || "")}</td></tr>`).join("");
    const alts = c.alternatives.length ? c.alternatives.map((x) => `${esc(x.size)}${x.ok ? "" : " (no quota)"}`).join(", ") : "-";
    const general = c.checks.filter((k) => !k.strategies);
    const scoped = Object.keys(c.strategies || {}).map((k) => [k, c.checks.filter((x) => x.strategies && x.strategies.includes(k))]).filter(([, l]) => l.length);
    return `<section class="detail-cand">
      <h3>${esc(c.hostPool.name)}${c.samePool ? " (current pool)" : ""} <span class="muted">${esc(c.targetLocation)} · ${esc(subName(c.hostPool.subscriptionId))} / ${esc(c.hostPool.resourceGroup)}</span></h3>
      <h4>Strategies</h4>${table(["Strategy", "Compatibility", "Reason / description"], [st])}
      <h4>Target size and quota</h4>${kv([["Size", `${esc(c.sku.size)}: ${esc(c.sku.detail)}`], ["Suggested size", esc(c.suggestedSize || "-")], ["Alternatives", alts],
        ["Quota", c.quota.family ? `${esc(c.quota.family.label || c.quota.family.name)}: ${esc(c.quota.family.current)}/${esc(c.quota.family.limit)} (free ${esc(c.quota.family.free)}), needed ${esc(c.quota.neededVcpus)} vCPU` : "-"]])}
      <h4>General checks</h4><ul class="checks">${general.map(checkHtml).join("") || "<li class='muted'>None</li>"}</ul>
      ${scoped.map(([k, l]) => `<h4>Checks - ${esc(k)}</h4><ul class="checks">${l.map(checkHtml).join("")}</ul>`).join("")}
    </section>`;
  }).join("") || '<p class="muted">No candidate host pool.</p>';
  const dlg = $("#vm-details");
  dlg.querySelector(".dialog-title").textContent = `${vm.name} (${vm.computerName})`;
  dlg.querySelector(".dialog-body").innerHTML = `
    <h4>Virtual machine</h4>${kv([["Source host pool", esc(a.sourceHostPool.name)], ["Region", esc(vm.location)], ["Size", `${esc(vm.size)} · ${esc(vm.vcpus)} vCPU · ${esc(vm.memoryGb)} GiB`],
      ["Power state", esc(vm.powerState)], ["Security", `${esc(vm.securityType)} Gen${esc((vm.hyperVGeneration || "").replace("V", ""))}`], ["Identity / join", `${esc(vm.identity)} / ${esc(vm.joinType)}`],
      ["Session host", `${esc(sh.status)}, ${esc(sh.sessions)} session(s)`], ["Entra device", devText], ["Resource ID", `<span class="id">${esc(vm.id)}</span>`]])}
    <h4>Associated resources (${a.resources.length})</h4>
    ${table(["Type", "Name", "Details", "Resource ID"], a.resources.map((x) => `<tr><td>${esc(x.type)}</td><td>${esc(x.name)}</td><td>${esc(x.details)}</td><td class="id">${esc(x.id)}</td></tr>`))}
    ${a.roleAssignments.length ? `<h4>Role assignments on the VM</h4>${table(["Role", "Principal", "Type"], a.roleAssignments.map((x) => `<tr><td>${esc(x.role)}</td><td class="id">${esc(x.principalId)}</td><td>${esc(x.principalType)}</td></tr>`))}` : ""}
    <h2>Candidate host pools</h2>${cands}`;
  dlg.showModal();
  dlg.querySelector(".dialog-body").scrollTop = 0;
}

// ------------------------------------------------------------------ README
function selectionFor(r) {
  const vmId = r.assessment.vm.id;
  const target = document.querySelector(`input[name="target-${CSS.escape(vmId)}"]:checked`).value;
  const strategy = document.querySelector(`select.strategy[data-vm="${CSS.escape(vmId)}"][data-pool="${CSS.escape(target)}"]`).value;
  const cand = r.assessment.candidates.find((c) => c.hostPool.id === target);
  return { vmId, targetHostPoolId: target, strategy, targetLocation: cand ? cand.targetLocation : "" };
}

async function generateVmReadme(btn) {
  const card = btn.closest(".vm-card");
  const r = assessments[Number(btn.dataset.idx)];
  await busy(btn, card.querySelector(".vm-readme-msg"), "Generating…", async () => {
    const data = await api("/api/readme", "POST", { selections: [selectionFor(r)], mode: "per-vm" });
    const f = data.files[0];
    card.querySelector(".vm-readme-download").href = f.url;
    card.querySelector(".vm-readme-download").textContent = `Download ${f.file}`;
    card.querySelector(".vm-readme-path").textContent = `Saved to ${data.path}/${f.file}`;
    card.querySelector(".md-preview").innerHTML = markdownHtml(f.markdown);
    card.querySelector(".vm-readme-out").classList.remove("hidden");
  });
}

async function generateReadme() {
  const selections = assessments.filter(migratable).map(selectionFor);
  await busy("#btn-readme", "#readme-msg", "Generating…", async () => {
    const data = await api("/api/readme", "POST", { selections, mode: "combined" });
    const f = data.files[0];
    $("#readme-download").href = f.url;
    $("#readme-path").textContent = `Saved to ${data.path}/${f.file}`;
    $("#readme-preview").innerHTML = markdownHtml(f.markdown);
    show("#readme-out");
  });
}

// ------------------------------------------------------------------ apply (execute the runbook)
const STEP_ICON = { pending: "○", waiting: "⏸", running: "⏳", done: "✔", failed: "✖", skipped: "⏭" };
const JOB_LABEL = { queued: "Queued", running: "Running", waiting: "Waiting for you", failed: "Failed", interrupted: "Interrupted - resume needed",
  done: "Completed", cancelled: "Cancelled", error: "Error" };
const JOB_TERMINAL = ["done", "cancelled", "error"];
const KIND_LABEL = { auto: "", manual: "manual check", confirm: "destructive - needs confirmation", optional: "optional", rollback: "rollback" };

// Minimal Markdown (headings, numbered lists, sh blocks, inline code/bold/italic) for the manual procedure; everything is escaped first.
// Minimal GitHub-flavoured Markdown renderer for the generated runbooks (headings, lists, tables, quotes, code); all text is escaped
function mdInline(t) {
  const codes = [];
  let h = esc(t).replace(/`([^`]+)`/g, (_, c) => `\u0000${codes.push(c) - 1}\u0000`);
  h = h.replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, (m, label, url) => {
    const u = url.replace(/&amp;/g, "&");
    return /^(https?:\/\/|#)/i.test(u) ? `<a href="${esc(u)}" target="_blank" rel="noopener">${label}</a>` : m;
  });
  h = h.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>").replace(/(^|[^\w*])\*([^*\s][^*]*)\*/g, "$1<em>$2</em>");
  return h.replace(/\u0000(\d+)\u0000/g, (_, i) => `<code>${codes[i]}</code>`);
}

function markdownHtml(md) {
  const lines = md.replace(/\r/g, "").split("\n");
  const out = [];
  const cells = (l) => l.trim().replace(/^\||\|$/g, "").split(/(?<!\\)\|/).map((c) => c.trim().replace(/\\\|/g, "|"));
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (line.startsWith("```")) {
      const lang = line.slice(3).trim();
      const code = [];
      for (i++; i < lines.length && !lines[i].startsWith("```"); i++) code.push(lines[i]);
      i++;
      out.push(`<pre class="readme-preview"${lang ? ` data-lang="${esc(lang)}"` : ""}><code>${esc(code.join("\n"))}</code></pre>`);
      continue;
    }
    const h = /^(#{1,6})\s+(.*)$/.exec(line);
    if (h) { out.push(`<h${h[1].length}>${mdInline(h[2])}</h${h[1].length}>`); i++; continue; }
    if (/^\s*(---|\*\*\*|___)\s*$/.test(line)) { out.push("<hr>"); i++; continue; }
    if (line.trim().startsWith("|") && i + 1 < lines.length && /^\s*\|?\s*:?-{3,}/.test(lines[i + 1])) {
      const head = cells(line);
      const rows = [];
      for (i += 2; i < lines.length && lines[i].trim().startsWith("|"); i++) rows.push(cells(lines[i]));
      out.push(`<table><tr>${head.map((c) => `<th>${mdInline(c)}</th>`).join("")}</tr>${rows.map((r) => `<tr>${r.map((c) => `<td>${mdInline(c)}</td>`).join("")}</tr>`).join("")}</table>`);
      continue;
    }
    if (line.startsWith(">")) {
      const quote = [];
      for (; i < lines.length && lines[i].startsWith(">"); i++) quote.push(lines[i].replace(/^>\s?/, ""));
      out.push(`<blockquote>${markdownHtml(quote.join("\n"))}</blockquote>`);
      continue;
    }
    const li = /^(\s*)([-*+]|\d+\.)\s+(.*)$/.exec(line);
    if (li) {
      const ordered = /\d/.test(li[2]);
      const items = [];
      for (; i < lines.length; i++) {
        const m = /^(\s*)([-*+]|\d+\.)\s+(.*)$/.exec(lines[i]);
        if (m) items.push(m[3]);
        else if (lines[i].trim() && /^\s{2,}/.test(lines[i]) && items.length) items[items.length - 1] += " " + lines[i].trim();
        else break;
      }
      out.push(`<${ordered ? "ol" : "ul"}>${items.map((t) => `<li>${mdInline(t)}</li>`).join("")}</${ordered ? "ol" : "ul"}>`);
      continue;
    }
    if (!line.trim()) { i++; continue; }
    const para = [];
    for (; i < lines.length && lines[i].trim() && !/^(#{1,6}\s|```|>|\s*([-*+]|\d+\.)\s|\s*\|)/.test(lines[i]); i++) para.push(lines[i]);
    if (!para.length) { para.push(lines[i]); i++; }
    out.push(`<p>${mdInline(para.join(" "))}</p>`);
  }
  return out.join("\n");
}

function procedureHtml(md) {
  const inline = (t) => esc(t).replace(/`([^`]+)`/g, "<code>$1</code>").replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>").replace(/\*([^*]+)\*/g, "<em>$1</em>");
  const out = []; let code = null, list = null;
  const closeList = () => { if (list) { out.push(`<ol>${list.join("")}</ol>`); list = null; } };
  for (const line of md.split("\n")) {
    if (code !== null) {
      if (line === "```") { out.push(`<pre class="readme-preview">${esc(code.join("\n"))}</pre>`); code = null; } else code.push(line);
    } else if (line.startsWith("```")) { closeList(); code = []; }
    else if (line.startsWith("#### ")) { closeList(); out.push(`<h4>${inline(line.slice(5))}</h4>`); }
    else if (/^\d+\. /.test(line)) { (list = list || []).push(`<li>${inline(line.replace(/^\d+\. /, ""))}</li>`); }
    else if (line.trim()) { closeList(); out.push(`<p>${inline(line)}</p>`); }
  }
  closeList();
  if (code !== null) out.push(`<pre class="readme-preview">${esc(code.join("\n"))}</pre>`);
  return out.join("");
}

function stepDescHtml(s) {
  if (!s.description) return "";
  return s.description.includes("\n#### ") ? `<div class="manual-procedure">${procedureHtml(s.description)}</div>` : `<div class="muted step-desc">${esc(s.description)}</div>`;
}

function jobStepHtml(s) {
  return `<details class="job-step" data-n="${esc(s.n)}">
        <summary><span class="step-icon"></span> ${s.kind === "rollback" ? "" : `Step ${esc(s.n)} - `}${esc(s.title)}${KIND_LABEL[s.kind] ? ` <span class="tag kind-${esc(s.kind)}">${esc(KIND_LABEL[s.kind])}</span>` : ""} <span class="muted step-time"></span></summary>
        ${stepDescHtml(s)}
        ${s.script ? `<details><summary class="muted">Script</summary><pre class="readme-preview">${esc(s.script)}</pre></details>` : ""}
        <div class="console hidden"><div class="console-head"><span>Output</span><span class="console-state"></span></div><pre class="step-log"></pre></div></details>`;
}

async function openApply(idx) {
  const r = assessments[idx];
  await busy("#btn-migrate", "#migrate-msg", "Preparing the execution plan and checking the Azure CLI…", async () => {
    const selection = selectionFor(r);
    const data = await api("/api/execute/plan", "POST", { selection });
    const panel = resetMigrateForm();
    renderApplyForm(panel, data, selection, r);
    panel.classList.remove("hidden");
  });
}

function executionTargetHtml(r, selection) {
  const cands = r.assessment.candidates.filter((c) => Object.values(c.strategies || {}).some((v) => v.compatible));
  const cand = cands.find((c) => c.hostPool.id === selection.targetHostPoolId) || cands[0];
  const strategiesOk = Object.entries(cand.strategies).filter(([, v]) => v.compatible).map(([k]) => k);
  return `<div class="row target-opts">
      <label>Target host pool <select class="exec-pool">${cands.map((c) => `<option value="${esc(c.hostPool.id)}" ${c === cand ? "selected" : ""}>${esc(c.hostPool.name)}</option>`).join("")}</select></label>
      <label>Target region <select class="exec-location"><option value="${esc(cand.poolLocation || cand.targetLocation)}">Host pool region (${esc(cand.poolLocation || cand.targetLocation)})</option>${locationOptions(selection.targetLocation)}</select></label>
      <label>Strategy <select class="exec-strategy">${strategiesOk.map((k) => `<option value="${esc(k)}" ${k === selection.strategy ? "selected" : ""}>${esc(k)}</option>`).join("")}</select></label>
      <span class="exec-msg muted"></span></div>`;
}

function wireExecutionTarget(panel, r) {
  const reload = (changed) => busy(panel.querySelector(".exec-pool"), panel.querySelector(".exec-msg"), "Re-evaluating the target and rebuilding the plan…", async () => {
    const poolId = panel.querySelector(".exec-pool").value;
    let strategy = panel.querySelector(".exec-strategy").value;
    let targetLocation = panel.querySelector(".exec-location").value;
    if (changed === "pool") {
      const c = r.assessment.candidates.find((x) => x.hostPool.id === poolId);
      targetLocation = c.targetLocation;
      if (!c.strategies[strategy] || !c.strategies[strategy].compatible) strategy = "";
    }
    const selection = { vmId: r.assessment.vm.id, targetHostPoolId: poolId, strategy, targetLocation };
    const data = await api("/api/execute/plan", "POST", { selection });
    selection.strategy = data.plan.strategy;
    if (data.candidate) r.assessment.candidates = r.assessment.candidates.map((c) => (c.hostPool.id === data.candidate.hostPool.id ? data.candidate : c));
    renderApplyForm(panel, data, selection, r);
  });
  panel.querySelector(".exec-pool").addEventListener("change", () => reload("pool"));
  panel.querySelector(".exec-location").addEventListener("change", () => reload("location"));
  panel.querySelector(".exec-strategy").addEventListener("change", () => reload("strategy"));
}

function renderApplyForm(panel, data, selection, r) {
  const p = data.plan;
  const user = $("#user-badge").textContent;
  const vars = p.variables.map((v) => `<tr><td><code>${esc(v.name)}</code></td>
      <td>${v.editable ? `<input class="apply-var" data-name="${esc(v.name)}" value="${esc(v.value)}" size="60">` : `<span class="id">${esc(v.value)}</span>`}</td>
      <td class="muted">${esc(v.comment)}</td></tr>`).join("");
  const secrets = p.secrets.map((s) => `<label>${esc(s.label)} <input type="password" class="apply-secret" data-name="${esc(s.name)}" autocomplete="new-password"></label>`).join("");
  const steps = p.steps.map((s) => `<li>${esc(s.title)}${KIND_LABEL[s.kind] ? ` <span class="tag kind-${esc(s.kind)}">${esc(KIND_LABEL[s.kind])}</span>` : ""}</li>`).join("");
  panel.innerHTML = `<h4>Apply migration: ${esc(p.vm)} → ${esc(p.targetHostPool)} in ${esc(p.targetLocation || selection.targetLocation)} (${esc(p.strategy)})</h4>
    ${r ? executionTargetHtml(r, selection) : ""}
    <ul class="checks">${data.checks.map((k) => `<li class="lvl-${esc(k.level)}">${LEVEL_ICON[k.level] || ""} ${esc(k.message)}</li>`).join("")}</ul>
    <details ${p.variables.some((v) => v.editable && /<[a-z]/i.test(v.value)) ? "open" : ""}><summary>Parameters</summary>${table(["Variable", "Value", ""], [vars])}</details>
    ${secrets ? `<div class="row">${secrets}</div>` : ""}
    <details><summary>${p.steps.length} steps</summary><ol>${steps}</ol></details>
    <div class="row">
      <label><input type="radio" name="mode-${esc(p.vmId)}" value="auto" checked> Run automatically (pauses at manual and destructive steps)</label>
      <label><input type="radio" name="mode-${esc(p.vmId)}" value="step"> Step by step (confirm each step)</label>
      <label>Start at <select class="apply-start-step">${p.steps.map((s) => `<option value="${s.n}">step ${s.n} - ${esc(s.title)}</option>`).join("")}</select></label>
    </div>
    <div class="muted">Start at a later step only to resume a migration whose earlier steps already ran (for example after a failure and an app restart).</div>
    <label class="confirm"><input type="checkbox" class="apply-confirm"> I understand that this signs users out of ${esc(p.vm)} and creates, changes and deletes Azure resources as ${esc(user)}.</label>
    <div class="row"><button class="btn-apply-start warn-btn" ${data.ready ? "" : "disabled"}>Start migration</button>
      <button class="btn-apply-close secondary">Close</button><span class="apply-msg"></span></div>`;
  panel.querySelector(".btn-apply-close").addEventListener("click", () => panel.classList.add("hidden"));
  if (r) wireExecutionTarget(panel, r);
  const start = panel.querySelector(".btn-apply-start");
  start.addEventListener("click", () => busy(start, panel.querySelector(".apply-msg"), "Starting…", async () => {
    if (!panel.querySelector(".apply-confirm").checked) throw new Error("Tick the confirmation box first");
    const variables = Object.fromEntries([...panel.querySelectorAll(".apply-var")].map((i) => [i.dataset.name, i.value]));
    const secretValues = Object.fromEntries([...panel.querySelectorAll(".apply-secret")].map((i) => [i.dataset.name, i.value]));
    const mode = panel.querySelector(`input[name="mode-${CSS.escape(p.vmId)}"]:checked`).value;
    const startStep = Number(panel.querySelector(".apply-start-step").value);
    if (startStep > 1 && !confirm(`Steps 1 to ${startStep - 1} will NOT run. Only continue if they already completed.`)) return;
    const job = await api("/api/execute/start", "POST", { selection, variables, secrets: secretValues, mode, confirm: true, startStep });
    showJob(panel, job);
    refreshMigrations();
    loadLatestJobs().catch(() => {});
  }));
}

function showJob(panel, job) {
  panel.classList.remove("hidden");
  panel.dataset.job = job.id;
  panel.innerHTML = `<h4>Migration of ${esc(job.vm)} → ${esc(job.targetHostPool)} (${esc(job.strategy)})</h4>
    <div class="job-banner"></div><div class="progress"><div class="progress-bar"></div></div>
    <div class="job-actions row"></div>
    <div class="job-steps">${job.steps.map(jobStepHtml).join("")}</div>
    <div class="job-rollback hidden"><h4>Rollback</h4><div class="muted">${esc(job.rollback)}</div></div>`;
  updateJob(panel, job);
  clearInterval(panel.jobTimer);
  if (!JOB_TERMINAL.includes(job.status)) {
    panel.jobTimer = setInterval(async () => {
      try {
        const j = await api(`/api/jobs/${encodeURIComponent(job.id)}`);
        if (panel.dataset.job !== job.id || !panel.isConnected) return clearInterval(panel.jobTimer);
        updateJob(panel, j);
        if (JOB_TERMINAL.includes(j.status)) clearInterval(panel.jobTimer);
      } catch (e) {
        panel.querySelector(".job-banner").textContent = `Lost contact with the app: ${e.message}`;
      }
    }, 2000);
  }
}

function duration(s) {
  if (!s.started) return "";
  const secs = Math.round(((s.ended ? new Date(s.ended) : new Date()) - new Date(s.started)) / 1000);
  return secs >= 60 ? `${Math.floor(secs / 60)}m${String(secs % 60).padStart(2, "0")}s` : `${secs}s`;
}

function updateJob(panel, job) {
  const finished = job.steps.filter((s) => ["done", "skipped"].includes(s.status)).length;
  panel.querySelector(".progress-bar").style.width = `${Math.round((100 * finished) / job.steps.length)}%`;
  const banner = panel.querySelector(".job-banner");
  const label = JOB_LABEL[job.status] || job.status;
  banner.className = `job-banner job-${job.status}`;
  banner.textContent = `${label} - ${finished}/${job.steps.length} steps${job.message ? ` - ${job.message}` : ""}`;
  for (const s of job.steps) {
    let el = panel.querySelector(`.job-step[data-n="${CSS.escape(String(s.n))}"]`);
    if (!el) {
      panel.querySelector(".job-steps").insertAdjacentHTML("beforeend", jobStepHtml(s));
      el = panel.querySelector(`.job-step[data-n="${CSS.escape(String(s.n))}"]`);
    }
    if (el.dataset.status !== s.status) {
      el.dataset.status = s.status;
      el.className = `job-step step-${s.status}`;
      if (["running", "waiting", "failed"].includes(s.status)) el.open = true;
      else if (s.status === "done" && s.kind !== "manual") el.open = false;
    }
    el.querySelector(".step-icon").textContent = STEP_ICON[s.status] || "";
    el.querySelector(".step-time").textContent = [s.status, duration(s), s.rc ? `exit ${s.rc}` : ""].filter(Boolean).join(" · ");
    const cons = el.querySelector(".console");
    const log = el.querySelector(".step-log");
    cons.classList.toggle("hidden", !s.started);
    cons.querySelector(".console-state").textContent = s.status === "running"
      ? `running ${duration(s)}${s.log ? "" : " - no output yet"}` : s.rc !== null && s.rc !== undefined ? `exit code ${s.rc}` : "";
    if (log.dataset.raw !== s.log) {
      const atBottom = log.scrollTop + log.clientHeight >= log.scrollHeight - 20;
      log.dataset.raw = s.log;
      log.innerHTML = s.log
        ? s.log.split("\n").map((l) => /^\++ /.test(l) ? `<span class="cmd">${esc(l.replace(/^(\++) /, (m, p) => "$".padStart(p.length, " ") + " "))}</span>` : esc(l)).join("\n")
        : '<span class="muted">Waiting for output…</span>';
      if (atBottom || s.status === "running") log.scrollTop = log.scrollHeight;
    }
  }
  const step = job.steps[job.current] || {};
  const buttons = [];
  if (job.status === "waiting") {
    const run = { manual: "Mark as done", confirm: `Run step ${step.n} (destructive)`, optional: "Run this optional step" }[step.kind] || `Run step ${step.n}`;
    buttons.push(["continue", run, step.kind === "confirm" ? "warn-btn" : ""], ["skip", "Skip", "secondary"]);
  } else if (job.status === "failed" && step.kind === "rollback") {
    buttons.push(["retry", "Retry the rollback", ""]);
  } else if (job.status === "failed") {
    buttons.push(["retry", `Retry step ${step.n}`, ""], ["skip", "Skip and continue", "secondary"]);
  }
  if (job.status === "interrupted") buttons.push(["resume", `Resume at step ${step.n}`, ""]);
  if (job.rollbackAvailable) buttons.push(["rollback", "Roll back", "warn-btn"]);
  if (!JOB_TERMINAL.includes(job.status)) buttons.push(["cancel", "Abort migration", "secondary"]);
  const key = buttons.map((b) => b[0]).join() + job.status + job.current + (job.secretsNeeded || []).map((x) => x.name).join();
  const bar = panel.querySelector(".job-actions");
  if (bar.dataset.key !== key) {
    bar.dataset.key = key;
    bar.innerHTML = secretInputs(job.status === "interrupted" ? job.secretsNeeded : [])
      + buttons.map(([a, text, cls]) => `<button data-action="${a}" class="${cls}">${esc(text)}</button>`).join("") + '<span class="job-msg"></span>';
    bar.querySelectorAll("button").forEach((b) => b.addEventListener("click", () => {
      if (b.dataset.action === "cancel" && !confirm("Abort the migration? The running command is stopped; completed steps are not rolled back.")) return;
      if (b.dataset.action === "continue" && step.kind === "confirm" && !confirm(`Run "${step.title}"? This deletes resources and cannot be undone.`)) return;
      if (b.dataset.action === "rollback" && !confirm(`Roll back? The new VM is removed from ${job.targetHostPool} and deallocated, the source VM is started and put back in its host pool. The remaining steps are not run.`)) return;
      busy(b, bar.querySelector(".job-msg"), "…", async () => {
        const j = b.dataset.action === "resume"
          ? await api(`/api/jobs/${encodeURIComponent(job.id)}/resume`, "POST", { secrets: secretValues(bar) })
          : await api(`/api/jobs/${encodeURIComponent(job.id)}/action`, "POST", { action: b.dataset.action });
        if (b.dataset.action === "resume") showJob(panel, j); else updateJob(panel, j);
        refreshMigrations();
      });
    }));
  }
  panel.querySelector(".job-rollback").classList.toggle("hidden", !(["failed", "cancelled"].includes(job.status) && job.rollback));
}

// ------------------------------------------------------------------ batch: apply all migrations, tracking, resume
function secretInputs(secrets) {
  return (secrets || []).map((x) => `<label>${esc(x.label)} <input type="password" class="apply-secret" data-name="${esc(x.name)}" autocomplete="new-password"></label>`).join("");
}
const secretValues = (el) => Object.fromEntries([...el.querySelectorAll(".apply-secret")].map((i) => [i.dataset.name, i.value]));

let migrationsTimer = null;
const openDetails = new Set();

const jobPct = (j) => (j.total ? Math.round((100 * j.done) / j.total) : 0);

function jobRow(j) {
  return `<tr data-job="${esc(j.id)}"><td>${esc(j.vm)}</td><td>${esc(j.targetHostPool)}</td><td>${esc(j.strategy)}</td>
    <td class="c-status"></td><td class="c-step"></td>
    <td><span class="mini-progress"><div class="c-bar"></div></span> <span class="c-pct"></span></td>
    <td class="muted c-msg"></td>
    <td><button class="secondary btn-job-details" data-job="${esc(j.id)}">${openDetails.has(j.id) ? "Hide" : "Details"}</button></td></tr>
    <tr class="job-detail-row ${openDetails.has(j.id) ? "" : "hidden"}" data-detail="${esc(j.id)}"><td colspan="8"><div class="vm-apply"></div></td></tr>`;
}

function updateJobRow(tr, j) {
  const st = tr.querySelector(".c-status");
  st.className = `c-status st st-${j.status}`;
  st.textContent = JOB_LABEL[j.status] || j.status;
  tr.querySelector(".c-step").textContent = j.status === "queued" ? "" : `${j.step}/${j.total} ${j.stepTitle || ""}`;
  tr.querySelector(".c-bar").style.width = `${jobPct(j)}%`;
  tr.querySelector(".c-pct").textContent = `${jobPct(j)}%`;
  tr.querySelector(".c-msg").textContent = j.message || "";
}

const BATCH_LABEL = { running: "Running", interrupted: "Interrupted - resume needed", done: "Finished", cancelled: "Aborted" };

function batchActions(b) {
  const waiting = b.jobs.filter((j) => j.status === "waiting");
  const resumable = b.status === "interrupted" || b.jobs.some((j) => j.status === "interrupted");
  const actions = [];
  if (resumable) actions.push(`${secretInputs(b.secretsNeeded)}<button data-batch-action="resume">Resume the batch</button>`);
  if (waiting.length) actions.push(`<button data-batch-action="continue-waiting" class="${waiting.some((j) => j.stepKind === "confirm") ? "warn-btn" : ""}">Continue all waiting (${waiting.length})</button>`);
  if (b.jobs.some((j) => !JOB_TERMINAL.includes(j.status)) && b.status !== "cancelled") actions.push('<button data-batch-action="cancel" class="secondary">Abort all</button>');
  return actions.join("");
}

function renderBatch(b) {
  return `<div class="batch" data-batch="${esc(b.id)}">
    <div class="row"><strong>Batch ${esc(b.id)}</strong><span class="muted">started ${esc(b.created)} by ${esc((b.user || {}).upn)} · at most ${esc(b.maxParallel)} at a time</span>
      <span class="b-status"></span><span class="b-counts"></span></div>
    <div class="progress"><div class="progress-bar"></div></div>
    <div class="row"><span class="batch-actions"></span><span class="batch-act-msg"></span></div>
    ${table(["VM", "Target", "Strategy", "Status", "Step", "Progress", "", ""], b.jobs.map(jobRow))}
  </div>`;
}

function updateBatch(box, b) {
  const done = b.jobs.reduce((n, j) => n + j.done, 0);
  const total = b.jobs.reduce((n, j) => n + j.total, 0) || 1;
  const st = box.querySelector(".b-status");
  st.className = `b-status st st-${b.status}`;
  st.textContent = BATCH_LABEL[b.status] || b.status;
  box.querySelector(".b-counts").innerHTML = Object.entries(b.counts).map(([k, v]) => `<span class="tag">${esc(JOB_LABEL[k] || k)}: ${v}</span>`).join("");
  box.querySelector(".progress-bar").style.width = `${Math.round((100 * done) / total)}%`;
  const bar = box.querySelector(".batch-actions");
  const html = batchActions(b);
  if (bar.dataset.html !== html) {
    bar.dataset.html = html;
    bar.innerHTML = html;
    bar.querySelectorAll("[data-batch-action]").forEach((btn) => btn.addEventListener("click", () => batchAction(box, btn)));
  }
}

function batchAction(box, btn) {
  const action = btn.dataset.batchAction;
  if (action === "cancel" && !confirm("Abort every migration of this batch? Running commands are stopped; completed steps are not rolled back.")) return;
  if (action === "continue-waiting" && btn.classList.contains("warn-btn") && !confirm("Some migrations wait at a destructive step (commit). Continue all of them?")) return;
  busy(btn, box.querySelector(".batch-act-msg"), "…", async () => {
    await api(`/api/batches/${encodeURIComponent(box.dataset.batch)}/action`, "POST", { action, secrets: secretValues(box) });
    await refreshMigrations();
  });
}

async function refreshMigrations() {
  clearTimeout(migrationsTimer);
  let data;
  try {
    data = await api("/api/batches");
  } catch (e) {
    migrationsTimer = setTimeout(refreshMigrations, 5000);
    return;
  }
  const single = data.jobs.filter((j) => !j.batchId && !JOB_TERMINAL.includes(j.status));
  const recent = data.batches.slice(0, 5);
  show("#step-migrations", recent.length > 0 || single.length > 0);
  const root = $("#migrations");
  // Rebuild only when the set of batches/jobs changes, so open details and typed secrets are kept.
  const layout = JSON.stringify([recent.map((b) => [b.id, b.jobs.map((j) => j.id)]), single.map((j) => j.id)]);
  if (root.dataset.layout !== layout) {
    root.dataset.layout = layout;
    root.innerHTML = recent.map(renderBatch).join("")
      + (single.length ? `<h4>Individual migrations in progress</h4>${table(["VM", "Target", "Strategy", "Status", "Step", "Progress", "", ""], single.map(jobRow))}` : "");
    wireMigrations(root);
  }
  for (const b of recent) updateBatch(root.querySelector(`.batch[data-batch="${CSS.escape(b.id)}"]`), b);
  for (const j of [...recent.flatMap((b) => b.jobs), ...single]) updateJobRow(root.querySelector(`tr[data-job="${CSS.escape(j.id)}"]`), j);
  const active = data.jobs.some((j) => !JOB_TERMINAL.includes(j.status) && j.status !== "interrupted");
  migrationsTimer = setTimeout(refreshMigrations, active ? 3000 : 15000);
}

function wireMigrations(root) {
  root.querySelectorAll(".btn-job-details").forEach((btn) => btn.addEventListener("click", async () => {
    const id = btn.dataset.job;
    const row = root.querySelector(`tr[data-detail="${CSS.escape(id)}"]`);
    if (openDetails.has(id)) {
      openDetails.delete(id);
      row.classList.add("hidden");
      btn.textContent = "Details";
      return;
    }
    openDetails.add(id);
    row.classList.remove("hidden");
    btn.textContent = "Hide";
    await loadDetail(row, id);
  }));
  for (const id of openDetails) {
    const row = root.querySelector(`tr[data-detail="${CSS.escape(id)}"]`);
    if (row) loadDetail(row, id).catch(() => {});
  }
}

async function loadDetail(row, id) {
  const panel = row.querySelector(".vm-apply");
  if (panel.dataset.job === id) return;
  showJob(panel, await api(`/api/jobs/${encodeURIComponent(id)}`));
}

// ------------------------------------------------------------------ wiring
$("#btn-signin").addEventListener("click", () => signIn().catch((e) => { $("#auth-msg").innerHTML = `<span class="error-msg">${esc(e.message)}</span>`; }));
$("#btn-signout").addEventListener("click", signOut);
$("#sub-filter").addEventListener("input", renderSubscriptions);
$("#subs").addEventListener("change", (e) => { if (e.target.checked) selectedSubIds.add(e.target.value); else selectedSubIds.delete(e.target.value); });
$("#btn-subs-all").addEventListener("click", () => document.querySelectorAll("#subs input").forEach((i) => { i.checked = true; selectedSubIds.add(i.value); }));
$("#btn-subs-none").addEventListener("click", () => { selectedSubIds.clear(); renderSubscriptions(); });
$("#btn-discover").addEventListener("click", discover);
$("#btn-assess").addEventListener("click", assess);
$("#btn-readme").addEventListener("click", generateReadme);
pollAuth().catch(() => {});

// Git version and build date of the running app, at the top of the page
(async () => {
  const v = await api("/api/version");
  const when = (iso) => (iso ? iso.replace("T", " ").replace(/([+-]\d\d:\d\d|Z)$/, "") : "unknown");
  const el = $("#app-version");
  el.innerHTML = `<span class="ver-tag">${esc(v.version)}</span> · build ${esc(when(v.buildDate))}${v.dirty ? ' · <span class="lvl-warn">local changes</span>' : ""}`;
  el.title = [`Version: ${v.version}`, v.commit && `Commit: ${v.commit}${v.branch ? ` (${v.branch})` : ""}`, v.commitDate && `Commit date: ${v.commitDate}`,
    `Build date: ${v.buildDate || "unknown"}${v.dirty ? " (latest modified file, uncommitted changes)" : ""}`, `Started: ${v.startedAt}`,
    `Source: ${v.source}`].filter(Boolean).join("\n");
})().catch(() => {});

// ------------------------------------------------------------------ header tabs
(() => {
  const tabs = [...document.querySelectorAll(".tabs a")];
  const section = (t) => $(`#step-${t.dataset.step}`);
  const sync = () => tabs.forEach((t) => t.classList.toggle("disabled", section(t).classList.contains("hidden")));
  const mo = new MutationObserver(sync);
  tabs.forEach((t) => mo.observe(section(t), { attributes: true, attributeFilter: ["class"] }));
  sync();
  const activate = (t) => tabs.forEach((x) => x.classList.toggle("active", x === t));
  tabs.forEach((t) => t.addEventListener("click", (e) => {
    e.preventDefault();
    if (t.classList.contains("disabled")) return;
    activate(t);
    section(t).scrollIntoView({ behavior: "smooth", block: "start" });
  }));
  const seen = new Map();
  const io = new IntersectionObserver((entries) => {
    entries.forEach((e) => seen.set(e.target.id, e.isIntersecting ? e.boundingClientRect.top : null));
    const visible = tabs.filter((t) => seen.get(section(t).id) != null);
    if (visible.length) activate(visible[0]);
  }, { rootMargin: "-90px 0px -55% 0px" });
  tabs.forEach((t) => io.observe(section(t)));
  activate(tabs[0]);
})();

$("#vm-details .dialog-close").addEventListener("click", () => $("#vm-details").close());
$("#vm-details").addEventListener("click", (e) => { if (e.target.id === "vm-details") e.target.close(); });

// ------------------------------------------------------------------ console: background commands and their output
(() => {
  const box = $("#console");
  const body = box.querySelector(".console-body");
  const badge = box.querySelector(".console-badge");
  const last = box.querySelector(".console-last");
  const search = box.querySelector(".console-search");
  const follow = box.querySelector(".console-follow input");
  const MAX_LINES = 4000;
  let seq = 0;
  let unread = 0;
  const cat = (src) => (["arm", "graph", "auth"].includes(src) ? "api" : src === "app" ? "app" : "run");
  const setHeight = (h) => {
    h = Math.max(120, Math.min(h, window.innerHeight - 120));
    document.documentElement.style.setProperty("--console-h", `${box.classList.contains("collapsed") ? 36 : h}px`);
    box.style.height = box.classList.contains("collapsed") ? "" : `${h}px`;
    localStorage.setItem("console-h", h);
  };
  const height = () => Number(localStorage.getItem("console-h")) || 260;
  const setCollapsed = (c) => {
    box.classList.toggle("collapsed", c);
    localStorage.setItem("console-collapsed", c ? "1" : "");
    if (!c) { unread = 0; badge.classList.add("hidden"); body.scrollTop = body.scrollHeight; }
    setHeight(height());
  };
  const matches = (el) => !search.value || el.textContent.toLowerCase().includes(search.value.toLowerCase());

  function append(entries) {
    const atBottom = body.scrollHeight - body.scrollTop - body.clientHeight < 30;
    const frag = document.createDocumentFragment();
    for (const e of entries) {
      const el = document.createElement("div");
      el.className = `cl k-${e.kind}`;
      el.dataset.cat = cat(e.source);
      el.innerHTML = `<span class="t">${esc(e.time)}</span><span class="s" title="${esc(e.source)}">${esc(e.source)}</span><span class="x">${esc(e.text)}</span>`;
      if (!matches(el)) el.classList.add("nomatch");
      frag.appendChild(el);
    }
    body.appendChild(frag);
    while (body.childElementCount > MAX_LINES) body.firstElementChild.remove();
    const e = entries[entries.length - 1];
    last.textContent = `${e.time} ${e.source}  ${e.text}`;
    if (box.classList.contains("collapsed")) {
      unread += entries.length;
      badge.textContent = unread > 999 ? "999+" : unread;
      badge.classList.remove("hidden");
    } else if (follow.checked && atBottom) {
      body.scrollTop = body.scrollHeight;
    }
  }

  async function poll() {
    try {
      const r = await fetch(`/api/console?since=${seq}`, { headers: { "X-Requested-With": "avd-assessor" } });
      if (r.ok) {
        const data = await r.json();
        if (data.last < seq) seq = 0; // the app restarted: its feed starts again
        if (data.truncated) append([{ time: "", source: "console", kind: "info", text: "… older lines skipped" }]);
        if (data.entries.length) {
          seq = data.entries[data.entries.length - 1].seq;
          append(data.entries);
        }
      }
    } catch (e) { /* app not reachable: try again */ }
    setTimeout(poll, document.hidden ? 5000 : 1000);
  }

  box.querySelector(".console-toggle").addEventListener("click", () => setCollapsed(!box.classList.contains("collapsed")));
  box.querySelector(".console-filter").addEventListener("change", (e) => { box.dataset.filter = e.target.value; });
  search.addEventListener("input", () => body.querySelectorAll(".cl").forEach((el) => el.classList.toggle("nomatch", !matches(el))));
  follow.addEventListener("change", () => { if (follow.checked) body.scrollTop = body.scrollHeight; });
  box.querySelector(".console-clear").addEventListener("click", () => { body.innerHTML = ""; last.textContent = ""; });
  box.querySelector(".console-copy").addEventListener("click", async (e) => {
    const text = [...body.querySelectorAll(".cl")].filter((el) => el.offsetParent !== null)
      .map((el) => [...el.children].map((c) => c.textContent).join("  ")).join("\n");
    try { await navigator.clipboard.writeText(text); e.target.textContent = "Copied"; } catch (err) { e.target.textContent = "Copy failed"; }
    setTimeout(() => { e.target.textContent = "Copy"; }, 1500);
  });
  box.querySelector(".console-resize").addEventListener("pointerdown", (e) => {
    e.preventDefault();
    const move = (ev) => setHeight(window.innerHeight - ev.clientY);
    const up = () => { window.removeEventListener("pointermove", move); window.removeEventListener("pointerup", up); };
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", up);
  });
  setCollapsed(localStorage.getItem("console-collapsed") === "1");
  poll();
})();
