// loadq queue window. Reads `loadq status --json` every few seconds while the window is visible (every 30 s while
// it sits in the tray, for finish alerts), and acts only through loadq's own commands (the Rust side whitelists
// them). Data is set with textContent, never as HTML.
const { invoke } = window.__TAURI__.core;
const PRIO = ["interactive", "normal", "batch"];
const FAST_MS = 4000, SLOW_MS = 30000;
let data = null, busy = false, timer = null, openId = null, menuRow = null, lastClicked = null;
// `visible`: the ids of the rows on screen now, in screen order (not filtered out, not in a collapsed group).
// The selection is kept to these: a batch action never reaches a row the user cannot see.
let visible = [];
const selected = new Set(), collapsed = new Set(), series = [];
let seenFinished = null;  // ids of finished runs already known (null until the first refresh: no alerts for the past)

const $ = (id) => document.getElementById(id);
const mb = (v) => (v == null ? "-" : v >= 1024 ? (v / 1024).toFixed(1) + " GB" : Math.round(v) + " MB");
function dur(s) {
  if (s == null || !isFinite(s)) return "-";
  s = Math.max(0, Math.round(s));
  if (s < 60) return s + " s";
  if (s < 3600) return Math.floor(s / 60) + " min";
  return Math.floor(s / 3600) + " h " + String(Math.floor((s % 3600) / 60)).padStart(2, "0") + " m";
}
function el(tag, text, cls) { const e = document.createElement(tag); if (text != null) e.textContent = text; if (cls) e.className = cls; return e; }
function addRow(tbody, ...cells) { const tr = el("tr"); tr.append(...cells); tbody.append(tr); return tr; }
function td(text, cls, title) { const c = el("td", text ?? "-", cls); c.title = title ?? (text ?? ""); return c; }
function say(text, err) { const m = $("msg"); m.textContent = text || ""; m.className = err ? "err" : ""; }
const tops = () => (data ? data.leases.filter((r) => !r.parent) : []);
const byId = (id) => tops().find((r) => r.id === id);
// Project / session priority (loadq bump --project / --session): `level` is what applies to the run, `eff_prio`
// what it ranks as. An older loadq sends neither: the run's own priority then is its rank.
const effPrio = (r) => (typeof r.eff_prio === "number" ? r.eff_prio : r.prio);
const levelText = (r) => r.level ? `${PRIO[r.level.prio] || r.level.prio} - ${r.level.kind} ${r.level.name}` +
  (r.level.applied === false ? " (not applied: older copy)" : "") : "-";
// Running time: the clock time, and the awake time the 60-minute limit counts when sleep made them differ by 5+ min.
const runText = (r, now) => "running " + dur(now - r.t_start) +
  (r.awake_s != null && now - r.t_start - r.awake_s >= 300 ? " (" + dur(r.awake_s) + " awake)" : "");
const taskText = (r) => (PRIO[r.prio] || String(r.prio)) + (effPrio(r) !== r.prio ? " → ranks " + (PRIO[effPrio(r)] || effPrio(r)) : "");
const sesOf = (r) => r.sid || (/^[0-9a-f-]{36}$/.test(r.grp || "") ? r.grp : "");
const sessionName = (r) => (r.session && (r.session.title || r.session.project)) || (r.grp ? "session " + r.grp.slice(0, 8) : "no session");
// A run queued by an older loadq never read the start-now mark and sat "Starting" for hours (2026-12-14). loadq
// start-now now admits such a run directly; a mark left from before is shown as such (force_ignored) and can be
// given again.
const canStartNow = (r) => r.state === "wait" && !r.force;
const OLD_NOTE = "An earlier Start now was not read by this run's older loadq. Start now again: it is now admitted directly.";

// ---------------------------------------------------------------- sorting (click a column header: up, down, off)
let sortKey = null, sortDir = 1;
const SORTS = {
  state: (r) => (r.state === "run" ? 0 : r.force ? 1 : 2), name: (r) => (r.label || r.id).toLowerCase(),
  session: (r) => sessionName(r).toLowerCase(), prio: (r) => effPrio(r), level: (r) => (r.level ? r.level.prio : null), cpu: (r) => r.cpu, mem: (r) => r.mem,
  real: (r) => (r.live ? r.live.mem_mb : null), cores: (r) => (r.live ? r.live.cores_avg : null),
  time: (r) => Date.now() / 1000 - (r.t_start || r.t_enq || 0), est: (r) => (r.estimate ? r.estimate.run_s : null),
  start: (r) => (r.state === "run" ? null : r.estimate ? r.estimate.start_in_s : null), ticket: (r) => r.ticket || null,
};
function sortRows(rows) {
  if (!sortKey) return rows;
  const f = SORTS[sortKey];
  return rows.map((r, i) => [f(r), i, r]).sort((a, b) => {
    const x = a[0], y = b[0];
    if (x == null || y == null) return (x == null) - (y == null) || a[1] - b[1];  // empty values last, either way
    return (x < y ? -1 : x > y ? 1 : 0) * sortDir || a[1] - b[1];
  }).map((t) => t[2]);
}
for (const th of document.querySelectorAll("#q th[data-sort]")) {
  th.title = "Sort by this column (click again to reverse, a third time for queue order)";
  th.onclick = () => {
    if (Date.now() - resizedAt < 300) return;  // the end of a column drag is not a sort click
    const k = th.dataset.sort;
    if (sortKey !== k) { sortKey = k; sortDir = 1; } else if (sortDir === 1) sortDir = -1; else sortKey = null;
    for (const h of document.querySelectorAll("#q th[data-sort]"))
      h.dataset.dir = h.dataset.sort === sortKey ? (sortDir === 1 ? "up" : "down") : "";
    if (data) render();
  };
}
const isIdle = (r) => r.state === "run" && r.live && r.live.cores_avg != null && r.live.cores_avg < 0.05 && (r.live.cores_now || 0) < 0.05
  && (Date.now() / 1000 - (r.t_start || 0)) > 600;

// ---------------------------------------------------------------- refresh
async function refresh() {
  if (busy) return;
  busy = true;
  try {
    data = JSON.parse(await invoke("status"));
    if (!document.hidden) render();
    if (!document.hidden && !$("tab-prio").hidden) renderPriorities();
    alerts();
    const run = tops().filter((r) => r.state === "run").length, wait = tops().filter((r) => r.state === "wait").length;
    invoke("tray_text", { text: `loadq: ${run} running, ${wait} waiting` }).catch(() => {});
    series.push({ t: Date.now(), ram: data.pressure.avail_mb, run, wait });
    if (series.length > 900) series.shift();
    $("updated").textContent = "updated " + new Date().toLocaleTimeString();
    if (openId && !document.hidden) loadDetail(openId, true);
  } catch (e) {
    say(String(e), true);
  } finally {
    busy = false;
  }
}
function schedule() { clearInterval(timer); timer = setInterval(refresh, document.hidden ? SLOW_MS : FAST_MS); }
document.addEventListener("visibilitychange", () => { schedule(); if (!document.hidden) refresh(); });

// ---------------------------------------------------------------- render
function render() {
  const d = data, now = Date.now() / 1000, cfg = d.config || {}, p = d.pressure || {};
  $("ver").textContent = d.version ? "v" + d.version : "";
  const floor = cfg.mem_floor_mb || 3072;
  $("g-ram").textContent = mb(p.avail_mb) + "  (keeps " + mb(floor) + ")";
  $("b-ram").style.width = p.total_mb ? Math.min(100, (100 * p.avail_mb) / p.total_mb) + "%" : "0";
  $("b-ram").style.background = p.avail_mb < floor ? "var(--bad)" : "var(--acc)";
  if (document.activeElement !== $("floor")) $("floor").value = (floor / 1024).toFixed(1);
  $("g-commit").textContent = p.headroom_mb == null ? "-" : mb(p.headroom_mb);
  const all = tops(), run = all.filter((r) => r.state === "run"), wait = all.filter((r) => r.state === "wait");
  const tokens = run.reduce((a, r) => a + (r.cpu || 0), 0), budget = cfg.cpu_tokens || 0;
  $("g-cpu").textContent = +tokens.toFixed(2) + " / " + budget;
  if (document.activeElement !== $("tok")) { $("tok").value = budget; $("tok").max = d.ncpu || ""; }
  $("b-cpu").style.width = budget ? Math.min(100, (100 * tokens) / budget) + "%" : "0";
  $("g-count").textContent = run.length + " / " + wait.length;
  const mode = $("mode");
  if (d.paused) { mode.hidden = false; mode.textContent = "PAUSED " + d.paused; }
  else if (d.presenting) { mode.hidden = false; mode.textContent = "Presenting mode"; }
  else mode.hidden = true;
  $("pause").hidden = !!d.paused; $("resume").hidden = !d.paused;

  // The runner orders the line by priority lifted by waiting time (aging), then by how much its session already
  // runs, then arrival. Only loadq knows that order: when status gives it (queue_pos) the banner says "Next in
  // line"; without it the window can only sort by priority and arrival, and the banner says so.
  const ranked = wait.length > 0 && wait.every((r) => typeof r.queue_pos === "number");
  const order = run.concat(wait.sort(ranked ? (a, b) => a.queue_pos - b.queue_pos : (a, b) => (effPrio(a) - effPrio(b)) || (a.t_enq - b.t_enq)));
  const head = order.find((r) => r.state === "wait");
  $("banner").hidden = !head;
  $("banner-k").textContent = ranked ? "Next in line:" : "First by priority and arrival:";
  $("banner").title = ranked ? "" : "This loadq does not report the runner's own order, which also weighs waiting time and how much each session already runs.";
  if (head) $("banner-text").textContent = (head.label || head.id) + " - " + (head.why || "reason not known yet");

  const q = $("filter").value.trim().toLowerCase();
  const words = (r) => [r.label, r.id, sessionName(r), r.session && r.session.project, r.cmd, r.ticket, r.cwd,
    r.state === "run" ? (isIdle(r) ? "running idle" : "running") : r.force ? "starting" : "waiting", PRIO[r.prio]];
  const fids = focusIds();
  $("focus").hidden = !focus;
  if (focus) $("focus-text").textContent = "Showing " + focus.kind + " " + focus.name;
  const shown = sortRows(order.filter((r) => (!fids || fids.has(r.id)) &&
    (!q || q.split(/\s+/).every((t) => words(r).some((v) => (v || "").toLowerCase().includes(t))))));
  $("filter-count").textContent = q || fids ? `${shown.length} of ${order.length} shown` : "";
  const tb = $("q").querySelector("tbody");
  tb.replaceChildren();
  const g = $("group").value;
  let sorted = [];
  if (g) {
    const key = (r) => g === "session" ? sessionName(r) : g === "project" ? ((r.session && r.session.project) || "unknown project")
      : g === "state" ? (r.state === "run" ? "Running" : "Waiting") : PRIO[r.prio] || String(r.prio);
    const groups = new Map();
    for (const r of shown) { const k = key(r); if (!groups.has(k)) groups.set(k, []); groups.get(k).push(r); }
    sorted = [...groups.entries()].sort((a, b) => b[1].length - a[1].length);
  }
  // what is on screen; the selection keeps only these (a filter or a collapsed group drops the rows it hides)
  visible = (g ? sorted.flatMap(([k, rs]) => (collapsed.has(k) ? [] : rs)) : shown).map((r) => r.id);
  const vis = new Set(visible);
  for (const id of [...selected]) if (!vis.has(id)) selected.delete(id);
  if (!g) shown.forEach((r) => tb.append(row(r, now)));
  else {
    for (const [k, rs] of sorted) {
      const w = rs.filter((r) => r.state === "wait"), oldest = w.length ? Math.max(...w.map((r) => now - r.t_enq)) : null;
      const fg = w.filter((r) => !r.ticket).length;
      const tr = el("tr", null, "grp");
      const c0 = el("td", null, "ck"), ck = el("input"); ck.type = "checkbox";
      ck.checked = !collapsed.has(k) && rs.every((r) => selected.has(r.id));
      // ticking a collapsed group opens it first: what is selected is always on screen
      ck.onclick = (e) => { e.stopPropagation(); if (ck.checked) collapsed.delete(k); rs.forEach((r) => ck.checked ? selected.add(r.id) : selected.delete(r.id)); render(); };
      c0.append(ck);
      const c1 = el("td"); c1.colSpan = 12;
      c1.append((collapsed.has(k) ? "▸ " : "▾ ") + k + "  ",
        el("span", `${rs.length} entries: ${rs.length - w.length} running, ${w.length} waiting` +
          (fg ? `, ${fg} blocking their session` : "") + ` | booked ${mb(rs.reduce((a, r) => a + (r.mem || 0), 0))}` +
          (oldest != null ? ` | longest wait ${dur(oldest)}` : ""), "muted"));
      tr.append(c0, c1);
      tr.onclick = () => { collapsed.has(k) ? collapsed.delete(k) : collapsed.add(k); render(); };
      tb.append(tr);
      if (!collapsed.has(k)) rs.forEach((r) => tb.append(row(r, now)));
    }
  }
  $("empty").hidden = order.length > 0;
  $("ck-all").checked = shown.length > 0 && shown.every((r) => selected.has(r.id));
  $("ck-all").onclick = () => { const on = $("ck-all").checked; shown.forEach((r) => on ? selected.add(r.id) : selected.delete(r.id)); render(); };
  $("selbar").hidden = selected.size === 0;
  $("selcount").textContent = selected.size + " selected";

  const ob = $("o").querySelector("tbody");
  ob.replaceChildren();
  for (const o of d.others || [])
    addRow(ob, td(o.name), td(o.title || o.project || ""), td((o.cores_now ?? 0).toFixed(2), "n"), td(mb(o.mem_mb), "n"),
      td(String(o.procs ?? "-"), "n"), td(dur(o.age_s), "n"), td(o.cmd || ""));
}

function row(r, now) {
  const tr = el("tr");
  tr.dataset.id = r.id;
  tr.className = (selected.has(r.id) ? "sel" : "") + (openId === r.id ? " open" : "");
  const L = r.live || {}, isRun = r.state === "run", e = r.estimate || {};
  const c0 = el("td", null, "ck"), ck = el("input"); ck.type = "checkbox"; ck.checked = selected.has(r.id);
  ck.onclick = (ev) => { ev.stopPropagation(); ck.checked ? selected.add(r.id) : selected.delete(r.id); lastClicked = r.id; render(); };
  c0.append(ck);
  const est = e.run_s != null ? "~" + dur(e.run_s) + (e.basis === "declared" ? " (said)" : "") : "unknown";
  tr.append(c0,
    td(isRun ? (isIdle(r) ? "Running, idle" : "Running") : r.force ? "Starting" : "Waiting", isRun ? (isIdle(r) ? "st-run idle" : "st-run") : "st-wait",
      (r.why || (isRun ? "running" : "")) + (r.force_ignored ? "\n" + OLD_NOTE : "")),
    td(r.label || r.id, null, (r.label || r.id) + (r.cmd ? "\n" + r.cmd : "")),
    td(sessionName(r)),
    td(levelText(r), r.level ? "lvl" : null, r.level && r.level.applied === false ? "Queued by an older loadq copy, which keeps " +
      "its own order: this setting applies to runs queued by this version" : r.level ? `Every run in this ${r.level.kind} ranks one step ` +
      (r.level.prio < 1 ? "higher" : r.level.prio > 1 ? "lower" : "as its own") +
      (r.level.until ? " until " + new Date(r.level.until * 1000).toLocaleString() : "") : "No project or session priority"),
    td(taskText(r)),
    td(String(r.cpu ?? "-"), "n"),
    td(mb(r.mem), "n"),
    td(isRun ? mb(L.mem_mb) : "-", "n"),
    td(isRun && L.cores_now != null ? L.cores_now.toFixed(2) + " / " + (L.cores_avg ?? 0).toFixed(2) : "-", "n"),
    td(isRun ? runText(r, now) : "waiting " + dur(now - r.t_enq), "n", isRun && r.awake_s != null ? "The time limit counts awake time only: " +
      dur(r.awake_s) + " awake of " + dur(now - r.t_start) + " since it started" : null),
    td(est, "n", e.basis === "history" ? "median of this command's recent runs" : e.basis === "declared" ? "the asking session's own estimate (--expect-min)" : "no runs of this command yet"),
    td(isRun ? "-" : e.start_in_s != null ? "~" + dur(e.start_in_s) : "unknown", "n", "a guide: memory and lane rules are not modelled"),
    td(r.ticket || "(foreground)", null, r.ticket ? "background ticket" : "a Claude session's shell call is blocked until this starts and ends"),
  );
  [...tr.children].forEach((c, i) => c.classList.add("c-" + COLS[i]));
  tr.addEventListener("click", (ev) => {
    if (ev.shiftKey && lastClicked) {  // range select, in the order shown
      const ids = [...$("q").querySelectorAll("tbody tr[data-id]")].map((t) => t.dataset.id);
      const a = ids.indexOf(lastClicked), b = ids.indexOf(r.id);
      if (a >= 0 && b >= 0) ids.slice(Math.min(a, b), Math.max(a, b) + 1).forEach((i) => selected.add(i));
      render(); return;
    }
    if (ev.ctrlKey) { selected.has(r.id) ? selected.delete(r.id) : selected.add(r.id); lastClicked = r.id; render(); return; }
    lastClicked = r.id;
    openDetail(r.id);
  });
  tr.addEventListener("contextmenu", (ev) => { ev.preventDefault(); openMenu(ev.clientX, ev.clientY, r); });
  return tr;
}

// ---------------------------------------------------------------- actions
const menu = $("menu");
function openMenu(x, y, r) {
  menuRow = r;
  const many = selected.has(r.id) && selected.size > 1;
  const waiting = r.state === "wait";
  menu.querySelector('[data-a="bump"]').disabled = !many && (!waiting || r.prio <= 0);
  menu.querySelector('[data-a="top"]').disabled = !many && (!waiting || r.prio <= 0);
  menu.querySelector('[data-a="batch"]').disabled = !many && (!waiting || r.prio >= 2);
  menu.querySelector('[data-a="proj-up"]').disabled = !many && !(r.cwd && !(r.level && r.level.kind === "project" && r.level.prio === 0));
  menu.querySelector('[data-a="ses-up"]').disabled = !many && !sesOf(r);
  menu.querySelector('[data-a="lvl-clear"]').disabled = !many && !r.level;
  menu.querySelector('[data-a="start-now"]').disabled = !many && !canStartNow(r);
  menu.querySelector('[data-a="start-now"]').title = !many && r.force_ignored ? OLD_NOTE : "";
  menu.querySelector('[data-a="cancel"]').disabled = !many && !r.ticket;
  menu.querySelector('[data-a="cancel"]').title = r.ticket ? "" : "Started in a session's foreground: stop it in that session";
  for (const b of menu.querySelectorAll("button[data-a]"))
    if (b.dataset.a !== "detail") b.textContent = b.textContent.replace(/ \(\d+ selected\)$/, "") + (many ? ` (${selected.size} selected)` : "");
  menu.hidden = false;
  menu.style.left = Math.min(x, innerWidth - menu.offsetWidth - 8) + "px";
  menu.style.top = Math.min(y, innerHeight - menu.offsetHeight - 8) + "px";
}
document.addEventListener("click", (e) => {
  if (!menu.contains(e.target)) menu.hidden = true;
  if (!$("pmenu").contains(e.target)) $("pmenu").hidden = true;
  if (!$("colmenu").contains(e.target)) $("colmenu").hidden = true;
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") { menu.hidden = true; $("pmenu").hidden = true; $("colmenu").hidden = true; if (openId && !document.querySelector("dialog[open]")) closeDetail(); }
  if (e.key === "f" && e.ctrlKey) { e.preventDefault(); $("filter").focus(); $("filter").select(); }
  if (e.key === "a" && e.ctrlKey && document.activeElement.tagName !== "INPUT") { e.preventDefault(); visible.forEach((id) => selected.add(id)); render(); }
});

// Resolves once: Yes is true; No, Escape or any other close is false (Escape closes a <dialog> by itself).
function confirmBox(text, yes = "Yes") {
  return new Promise((res) => {
    const dlg = $("confirm");
    let done = false;
    const finish = (v) => { if (done) return; done = true; dlg.onclose = null; if (dlg.open) dlg.close(); res(v); };
    $("confirm-text").textContent = text;
    $("c-yes").textContent = yes;
    $("c-yes").onclick = () => finish(true);
    $("c-no").onclick = () => finish(false);
    // a close event queued by the previous box can arrive after this one opened: only a closed box answers No
    dlg.onclose = () => { if (!dlg.open) finish(false); };
    dlg.showModal();
  });
}

// The queue as it is now (a confirm can sit open while rows start or leave); keeps `data` current.
async function fresh() {
  try { data = JSON.parse(await invoke("status")); } catch (e) { /* keep the last copy; each action reports its own error */ }
}

async function act(verb, args) {
  try { return { ok: true, text: await invoke("act", { verb, ...args }) }; }
  catch (e) { return { ok: false, text: String(e) }; }
}

// one action on one or many entries; skips the entries it does not apply to and says how many
async function apply(kind, rows) {
  const name = (r) => "“" + (r.label || r.id) + "”";
  const fitsKind = (r) => kind === "cancel" ? !!r.ticket : r.state === "wait" &&
    (kind === "batch" ? r.prio < 2 : kind === "start-now" ? canStartNow(r) : r.prio > 0);
  let fits = rows.filter(fitsKind);
  let skipped = rows.length - fits.length;
  if (!fits.length) { say("Nothing to do: " + (kind === "cancel" ? "foreground runs are stopped in their own session" : "none of these is waiting with room to move"), true); return; }
  if (kind === "start-now") {
    const p = data.pressure, floor = (data.config || {}).mem_floor_mb || 3072, need = fits.reduce((a, r) => a + (r.mem || 0), 0), left = (p.avail_mb || 0) - need;
    const warn = left < floor ? ` That is below the ${mb(floor)} the queue keeps free: the laptop may slow down.` : "";
    if (!await confirmBox(`Start ${fits.length === 1 ? name(fits[0]) : fits.length + " entries"} now, ahead of the queue? Booked ${mb(need)}; about ${mb(left)} of RAM would stay free.${warn}`, "Start now")) return;
  }
  if (kind === "cancel") {
    const running = fits.filter((r) => r.state === "run").length;
    if (!await confirmBox(`Cancel ${fits.length === 1 ? name(fits[0]) : fits.length + " entries"}?` + (running ? ` ${running} running: each whole process tree is stopped.` : " They leave the queue."), "Cancel " + (fits.length === 1 ? "it" : "them"))) return;
  }
  if (kind === "start-now" || kind === "cancel") {
    // the answer was given to the queue as it was when the box opened: read it again, act only on what still fits,
    // and ask again before stopping a run that started meanwhile
    await fresh();
    const before = new Map(fits.map((r) => [r.id, r]));
    const cur = fits.map((r) => byId(r.id)).filter(Boolean);
    const gone = fits.length - cur.length;
    fits = cur.filter(fitsKind);
    skipped += gone + (cur.length - fits.length);
    const started = kind === "cancel" ? fits.filter((r) => r.state === "run" && before.get(r.id).state !== "run") : [];
    if (started.length && !await confirmBox(`${started.length === 1 ? name(started[0]) + " has" : started.length + " of them have"} started while this box was open. Cancel ${started.length === 1 ? "it" : "them"} too? Each whole process tree is stopped.`, "Cancel running too")) {
      fits = fits.filter((r) => !started.includes(r));
      skipped += started.length;
    }
    if (!fits.length) { say("Nothing left to do: the queue changed while the box was open", true); await refresh(); return; }
  }
  say(`working on ${fits.length}...`);
  let ok = 0; const errs = [];
  for (const r of fits) {
    const id = r.ticket || r.id;
    const res = kind === "top" ? await act("bump", { id, prio: "interactive" }) : kind === "batch" ? await act("bump", { id, prio: "batch" })
      : await act(kind, { id: kind === "cancel" ? r.ticket : id });
    res.ok ? ok++ : errs.push((r.label || r.id) + ": " + res.text);
  }
  say(`${ok} of ${fits.length} done` + (skipped ? `, ${skipped} skipped (not applicable)` : "") + (errs.length ? "\n" + errs.slice(0, 3).join("\n") : ""), errs.length > 0);
  await refresh();
}

// A whole project or session: one loadq call per distinct project folder / session among the rows (loadq finds
// the project from the entry, so the window never sends a folder path).
async function applyLevel(kind, rows) {
  const keyOf = (r) => kind === "lvl-clear" ? (r.level ? r.level.kind + ":" + r.level.name : "")
    : kind === "proj-up" ? (r.cwd || "") : sesOf(r);
  const seen = new Set(), todo = [];
  for (const r of rows) { const k = keyOf(r); if (k && !seen.has(k)) { seen.add(k); todo.push(r); } }
  if (!todo.length) { say("Nothing to do: none of these has " + (kind === "lvl-clear" ? "a project or session priority" : kind === "proj-up" ? "a recorded folder" : "a session"), true); return; }
  say(`working on ${todo.length}...`);
  const out = [], errs = [];
  for (const r of todo) {
    const args = kind === "lvl-clear" ? { id: r.ticket || r.id, scope: r.level.kind, clear: true }
      : { id: r.ticket || r.id, scope: kind === "proj-up" ? "project" : "session", prio: "interactive" };
    const res = await act("level", args);
    (res.ok ? out : errs).push(res.text);
  }
  say(out.concat(errs).join("\n"), errs.length > 0);
  await refresh();
}

menu.addEventListener("click", async (e) => {
  const a = e.target.dataset && e.target.dataset.a;
  if (!a || e.target.disabled || !menuRow) return;
  menu.hidden = true;
  if (a === "detail") return openDetail(menuRow.id);
  if (a === "proj-up" || a === "ses-up" || a === "lvl-clear")
    return applyLevel(a, selected.has(menuRow.id) && selected.size > 1 ? selectedShown() : [menuRow]);
  const rows = selected.has(menuRow.id) && selected.size > 1 ? selectedShown() : [menuRow];
  apply(a, rows);
});
// the selected rows that are on screen (render() already prunes the rest; this holds between renders too)
const selectedShown = () => visible.filter((id) => selected.has(id)).map(byId).filter(Boolean);
for (const b of document.querySelectorAll("#selbar [data-batch]"))
  b.onclick = () => { const k = b.dataset.batch; if (k === "clear") { selected.clear(); render(); } else apply(k, selectedShown()); };

$("pause").onclick = async () => { const r = await act("pause", { hours: 1 }); say(r.text, !r.ok); refresh(); };
$("resume").onclick = async () => { const r = await act("resume", {}); say(r.text, !r.ok); refresh(); };
$("floor-set").onclick = async () => {
  const gb = parseFloat($("floor").value);
  if (!(gb >= 0.5)) { say("Keep at least 0.5 GB free", true); return; }
  if (!await confirmBox(`Keep ${gb} GB of memory free from now on? Lower means more work runs at once but the laptop can slow down; higher means a smoother laptop and longer waits.`, "Save")) return;
  const r = await act("set-floor", { gb }); say(r.text, !r.ok); $("floor").blur(); refresh();
};
$("group").onchange = () => { localStorage.setItem("group", $("group").value); render(); };
$("group").value = localStorage.getItem("group") || "";
$("filter").oninput = () => render();
$("alerts").value = localStorage.getItem("alerts") || "fail";
$("alerts").onchange = () => localStorage.setItem("alerts", $("alerts").value);
if (window.__TAURI__.event) window.__TAURI__.event.listen("tray-action", (ev) => (ev.payload === "pause" ? $("pause") : $("resume")).onclick());

// ---------------------------------------------------------------- detail panel
// detailGen changes when another row is opened or the pane closes: a reply for the earlier row is dropped, on
// success and on error alike. detailSeq drops a reply older than one already shown for the same row.
let detailGen = 0, detailSeq = 0, detailShownSeq = 0;
function clearDetail(title) {
  $("d-title").textContent = title;
  for (const k of ["d-actions", "d-facts"]) $(k).replaceChildren();
  for (const k of ["d-tree", "d-past"]) $(k).querySelector("tbody").replaceChildren();
  $("d-log").textContent = "";
}
function openDetail(id) {
  if (openId !== id) { detailGen++; const r = byId(id); clearDetail((r ? r.label || r.id : id) + "  -  loading..."); }
  openId = id; $("detail").hidden = false; render(); loadDetail(id, false);
}
function closeDetail() { detailGen++; openId = null; $("detail").hidden = true; render(); }
$("d-close").onclick = closeDetail;
async function loadDetail(id, quiet) {
  const gen = detailGen, seq = ++detailSeq;
  const stale = () => gen !== detailGen || openId !== id || seq < detailShownSeq;
  let d;
  try { d = JSON.parse(await invoke("detail", { id })); }
  catch (e) {
    if (stale()) return;
    if (!quiet) say(String(e), true);
    if (!byId(id)) { detailShownSeq = seq; clearDetail("This entry has left the queue"); }
    return;
  }
  if (stale()) return;
  detailShownSeq = seq;
  const r = d.entry, now = Date.now() / 1000;
  $("d-title").textContent = (r.label || r.id) + "  -  " + (r.state === "run" ? "running" : "waiting");
  const acts = $("d-actions"); acts.replaceChildren();
  const btn = (t, k, cls) => { const b = el("button", t, cls); b.onclick = () => apply(k, [byId(id) || r]); acts.append(b); };
  if (r.state === "wait") { if (r.prio > 0) btn("Raise", "bump"); if (r.prio < 2) btn("Lower to batch", "batch"); if (canStartNow(byId(id) || r)) btn("Start now", "start-now"); }
  if (r.ticket) btn("Cancel", "cancel", "danger-o");
  const facts = $("d-facts"); facts.replaceChildren();
  const fact = (k, v) => { if (v != null && v !== "") facts.append(el("dt", k), el("dd", String(v))); };
  fact("Why", r.why || (r.state === "run" ? "running" : null));
  fact("Session", sessionName(r));
  fact("Command", r.cmd || (r.ticket ? null : "(a foreground run: the command is in that session's shell call)"));
  fact("Folder", r.cwd);
  fact(r.state === "run" ? "Running for" : "Waiting for", dur(now - (r.state === "run" ? r.t_start : r.t_enq)));
  fact("Run time", r.estimate_run_s != null ? "usually ~" + dur(r.estimate_run_s) + " (past runs)" : r.expect_s ? "~" + dur(r.expect_s) + " (the session's own estimate)" : "not known yet");
  fact("Time limit", r.ttl_s ? dur(r.ttl_s) : null);
  fact("Booked", `${r.cpu} CPU token(s), ${mb(r.mem)}`);
  fact("Ticket", r.ticket || "(foreground: blocks its session's shell call)");
  if (isIdle(byId(id) || r)) fact("Note", "Almost no CPU for over 10 minutes: it may be waiting for input, a network call or a lock. Check the output below before cancelling.");
  const tt = $("d-tree").querySelector("tbody"); tt.replaceChildren();
  for (const m of d.tree || []) addRow(tt, td(m.name || m.error), td(mb(m.mem_mb), "n"), td(m.cpu_s != null ? String(m.cpu_s) : "-", "n"), td(m.cmd || ""));
  if (!(d.tree || []).length) addRow(tt, Object.assign(td(r.state === "run" ? "not readable" : "not started yet", "muted"), { colSpan: 4 }));
  const pt = $("d-past").querySelector("tbody"); pt.replaceChildren();
  for (const h of d.history || []) addRow(pt, td(new Date(h.t_end * 1000).toLocaleString()), td(dur(h.wait_s), "n"), td(dur(h.run_s), "n"), td(mb(h.peak_mb), "n"), td(h.rc === 0 ? "ok" : "exit " + h.rc));
  if (!(d.history || []).length) addRow(pt, Object.assign(td("no earlier runs of this command", "muted"), { colSpan: 5 }));
  const log = $("d-log"), atEnd = log.scrollTop + log.clientHeight >= log.scrollHeight - 4;
  log.textContent = d.log_tail ?? "(no log: a foreground run prints into its session)";
  if (atEnd || !quiet) log.scrollTop = log.scrollHeight;
}

// ---------------------------------------------------------------- analyze
$("analyze").onclick = async () => {
  say("analyzing...");
  let found;
  try { found = JSON.parse(await invoke("analyze")); } catch (e) { say(String(e), true); return; }
  say("");
  const list = $("a-list"); list.replaceChildren();
  if (!found.length) list.append(el("p", "Nothing to improve right now."));
  const rank = { high: 0, med: 1, info: 2 };
  for (const f of found.sort((a, b) => rank[a.severity] - rank[b.severity])) {
    const box = el("div", null, "finding " + f.severity);
    box.append(el("div", f.text));
    const row = el("div", null, "row");
    if (f.ids.length) {
      const s = el("button", `Select these ${f.ids.length}`);
      s.onclick = () => { selected.clear(); f.ids.forEach((i) => selected.add(i)); $("analysis").close(); render(); };
      row.append(s);
    }
    if (f.fix === "floor") { const b = el("button", f.fix_label); b.onclick = () => { $("analysis").close(); $("floor").focus(); }; row.append(b); }
    else if (f.fix) {
      const b = el("button", f.fix_label, f.fix === "cancel" ? "danger-o" : "");
      b.onclick = async () => { $("analysis").close(); await apply(f.fix, f.ids.map(byId).filter(Boolean)); };
      row.append(b);
    }
    if (row.childElementCount) box.append(row);
    list.append(box);
  }
  $("analysis").showModal();
};
$("a-close").onclick = () => $("analysis").close();

// ---------------------------------------------------------------- finish alerts
function alerts() {
  const rec = data.recent || [];
  if (seenFinished === null) { seenFinished = new Set(rec.map((h) => h.id)); return; }
  const mode = $("alerts").value;
  for (const h of rec) {
    if (seenFinished.has(h.id)) continue;
    seenFinished.add(h.id);
    const failed = h.rc !== 0;
    if (mode === "off" || (mode === "fail" && !failed)) continue;
    invoke("notify", { title: (failed ? "Failed: " : "Finished: ") + (h.label || h.id),
      body: (failed ? `exit ${h.rc}` + (h.stop ? ` (${h.stop})` : "") : "ok") + ` after ${dur(h.run_s)}; waited ${dur(h.wait_s)}` }).catch(() => {});
  }
}

// ---------------------------------------------------------------- history tab
for (const b of document.querySelectorAll(".tabs [data-tab]"))
  b.onclick = () => {
    for (const x of document.querySelectorAll(".tabs [data-tab]")) x.classList.toggle("on", x === b);
    for (const t of ["queue", "prio", "history"]) $("tab-" + t).hidden = b.dataset.tab !== t;
    if (b.dataset.tab === "history") loadHistory();
    if (b.dataset.tab === "prio" && data) renderPriorities();
  };

// ---------------------------------------------------------------- priorities tab
// Every project and session with work in the queue or a priority set (status --json `priorities`), each with its
// setting and buttons that set or remove it directly, not through one of its runs (2026-12-17).
const LEVEL_WORD = { 0: "higher (interactive)", 1: "own priority (normal)", 2: "lower (batch)" };
function renderPriorities() {
  const pr = (data && data.priorities) || { projects: [], sessions: [] };
  for (const [tid, kind, list] of [["p-proj", "project", pr.projects], ["p-ses", "session", pr.sessions]]) {
    const tb = $(tid).querySelector("tbody");
    tb.textContent = "";
    for (const it of list) {
      const target = kind === "project" ? it.folder || it.key : it.key;
      const lv = it.level;
      const set = lv ? LEVEL_WORD[lv.prio] + (lv.until ? " until " + new Date(lv.until * 1000).toLocaleString() : "") : "-";
      const btns = el("td");
      for (const [label, prio] of [["Higher", "interactive"], ["Normal", "normal"], ["Lower", "batch"]]) {
        const b = el("button", label);
        b.dataset.prio = prio;
        b.disabled = !!(lv && PRIO[lv.prio] === prio);
        b.onclick = () => setLevel(kind, target, it.name, prio, false);
        btns.append(b);
      }
      const rm = el("button", "Remove");
      rm.dataset.prio = "clear";
      rm.disabled = !lv;
      rm.onclick = () => setLevel(kind, target, it.name, null, true);
      btns.append(rm);
      const runs = (it.ids || []).map(byId).filter(Boolean), now = Date.now() / 1000;
      const waits = runs.filter((r) => r.state === "wait").map((r) => now - r.t_enq);
      const tr = addRow(tb, td(it.name), kind === "project" ? td(it.folder || "(folder not in the queue now)", "muted", target)
        : td(it.project || "-", "muted", "session " + it.key), td(String(it.waiting), "n"), td(String(it.running), "n"),
        td(waits.length ? dur(Math.max(...waits)) : "-", "n"), td(set, lv ? "lvl" : null), btns);
      tr.dataset.key = it.key;
      tr.addEventListener("contextmenu", (ev) => { ev.preventDefault(); openPMenu(ev.clientX, ev.clientY, kind, it); });
      tr.addEventListener("dblclick", () => showRuns(kind, it));
    }
    if (!list.length) addRow(tb, Object.assign(td(kind === "project" ? "no project has work in the queue or a priority set" :
      "no session has work in the queue or a priority set", "muted"), { colSpan: 7 }));
  }
}
async function setLevel(kind, target, name, prio, clear, hours) {
  const res = await act("level-of", clear ? { scope: kind, target, clear: true } : Object.assign({ scope: kind, target, prio }, hours ? { hours } : {}));
  say(res.text, !res.ok);
  refresh();
}
// ---------------------------------------------------------------- a project's or session's right-click menu
// Every action goes through the runs the project or session has now (status --json priorities ids) and the same
// paths as the Queue tab's menu (apply: confirm boxes, skipped counts), or through its priority (setLevel).
let pTarget = null;
const runsOf = (it) => (it.ids || []).map(byId).filter(Boolean);
function openPMenu(x, y, kind, it) {
  pTarget = { kind, it, target: kind === "project" ? it.folder || it.key : it.key };
  const runs = runsOf(it), waiting = runs.filter((r) => r.state === "wait"), lv = it.level, pm = $("pmenu");
  const n = (k) => pm.querySelector(`[data-p="${k}"]`);
  const label = (k, text) => { n(k).textContent = text; };
  label("start-all", `Start all ${waiting.length} waiting run${waiting.length === 1 ? "" : "s"} now (skip the queue)`);
  label("front", `Move all ${waiting.length} waiting to the front`);
  label("back", `Move all ${waiting.length} waiting to the back (batch)`);
  label("cancel", `Cancel all ${waiting.filter((r) => r.ticket).length} of its waiting background runs`);
  label("copy", kind === "project" ? "Copy its folder" : "Copy its session id");
  n("start-all").disabled = !waiting.some(canStartNow);
  n("front").disabled = !waiting.some((r) => r.prio > 0);
  n("back").disabled = !waiting.some((r) => r.prio < 2);
  n("cancel").disabled = !waiting.some((r) => r.ticket);
  n("show").disabled = !runs.length;
  n("copy").disabled = kind === "project" && !it.folder;
  for (const [k, p] of [["interactive", 0], ["normal", 1], ["batch", 2]]) n(k).disabled = !!(lv && lv.prio === p && !lv.until);
  n("clear").disabled = !lv;
  pm.hidden = false;
  pm.style.left = Math.min(x, innerWidth - pm.offsetWidth - 8) + "px";
  pm.style.top = Math.min(y, innerHeight - pm.offsetHeight - 8) + "px";
}
$("pmenu").addEventListener("click", async (e) => {
  const k = e.target.dataset && e.target.dataset.p;
  if (!k || e.target.disabled || !pTarget) return;
  $("pmenu").hidden = true;
  const { kind, it, target } = pTarget, waiting = runsOf(it).filter((r) => r.state === "wait");
  if (k === "start-all") return apply("start-now", waiting);
  if (k === "front") return apply("top", waiting);
  if (k === "back") return apply("batch", waiting);
  if (k === "cancel") return apply("cancel", waiting);
  if (k === "show") return showRuns(kind, it);
  if (k === "copy") {
    try { await navigator.clipboard.writeText(target); say("Copied: " + target); } catch (err) { say("Could not copy: " + err, true); }
    return;
  }
  if (k === "clear") return setLevel(kind, target, it.name, null, true);
  if (k === "interactive-2h") return setLevel(kind, target, it.name, "interactive", false, 2);
  return setLevel(kind, target, it.name, k, false);
});
// "Show its runs": the Queue tab lists only this project's or session's runs, looked up again at every refresh so
// runs queued there later show too; the chip's x shows every run again.
let focus = null;
function focusIds() {
  if (!focus || !data) return null;
  const pr = data.priorities || {}, list = focus.kind === "project" ? pr.projects : pr.sessions;
  const it = (list || []).find((x) => x.key === focus.key);
  return new Set(it ? it.ids || [] : []);
}
function showRuns(kind, it) {
  focus = { kind, key: it.key, name: it.name };
  document.querySelector('.tabs [data-tab="queue"]').click();
  render();
}
$("focus-clear").onclick = () => { focus = null; render(); };

// ---------------------------------------------------------------- CPU token limit
$("tok-set").onclick = async () => {
  const n = Number($("tok").value), max = (data && data.ncpu) || 0;
  if (!(Number.isInteger(n) && n >= 1 && (!max || n <= max))) { say(`CPU tokens are a whole number from 1 to ${max || "the logical processors"}`, true); return; }
  const spare = max ? max - n : null;
  if (!await confirmBox(`Let queued runs use ${n} CPU tokens? A token is about one processor's worth of work; this laptop has ${max} logical processors` +
    (spare === 0 ? ", so none would be left for Windows, the sessions and your own programs: the laptop may feel slow when runs are busy." :
      `, so ${spare} stay free for Windows, the sessions and your own programs. Higher means more runs at once; lower means a smoother laptop.`), "Save")) return;
  const r = await act("set-tokens", { gb: n }); say(r.text, !r.ok); $("tok").blur(); refresh();
};

// ---------------------------------------------------------------- text size
let fontPx = Number(localStorage.getItem("fs")) || 13;
function setFont(px) {
  fontPx = Math.max(10, Math.min(22, px));
  document.documentElement.style.setProperty("--fs", fontPx + "px");
  localStorage.setItem("fs", String(fontPx));
}
setFont(fontPx);
$("fs-up").onclick = () => setFont(fontPx + 1);
$("fs-down").onclick = () => setFont(fontPx - 1);
document.addEventListener("keydown", (e) => {
  if (!e.ctrlKey) return;
  if (e.key === "=" || e.key === "+") { e.preventDefault(); setFont(fontPx + 1); }
  else if (e.key === "-") { e.preventDefault(); setFont(fontPx - 1); }
  else if (e.key === "0") { e.preventDefault(); setFont(13); }
});

// ---------------------------------------------------------------- queue columns: fit, resize, hide
// The table fits the window by default (fixed layout, each column a share of the width). Dragging a heading's
// right edge sets that column's width in pixels; right-clicking the headings hides or shows columns. Both are
// saved in this window's storage. "Reset columns" goes back to fitting the window.
const COLS = ["ck", "state", "name", "session", "level", "prio", "cpu", "mem", "real", "cores", "time", "est", "start", "ticket"];
const COL_NAMES = { state: "State", name: "Name", session: "Session", level: "Project / session priority", prio: "Task priority",
  cpu: "CPU", mem: "Booked", real: "Real RAM", cores: "CPU now / avg", time: "Time", est: "Run time (est.)", start: "Starts in", ticket: "Ticket" };
const COL_SHARE = { state: 7, name: 15, session: 13, level: 12, prio: 10, cpu: 4, mem: 5.5, real: 5.5, cores: 6.5, time: 8, est: 5.5,
  start: 4.5, ticket: 3.5 };
// Saved window state is read with a guard: a damaged value falls back and is removed, never stops the window
// from loading (review 2026-12-17).
function loadJson(key, fallback, ok) {
  try {
    const v = JSON.parse(localStorage.getItem(key) || "null");
    if (v !== null && ok(v)) return v;
  } catch (e) { /* damaged: fall back */ }
  localStorage.removeItem(key);
  return fallback;
}
let colW = loadJson("colW", {}, v => typeof v === "object" && !Array.isArray(v)),
  colHidden = new Set(loadJson("colHidden", [], v => Array.isArray(v)));
let resizedAt = 0;
const heads = [...document.querySelectorAll("#q thead th")];
heads.forEach((th, i) => th.classList.add("c-" + COLS[i]));
function applyCols() {
  const custom = Object.keys(colW).length > 0;
  heads.forEach((th, i) => {
    const k = COLS[i];
    th.style.width = k === "ck" ? "28px" : custom && colW[k] ? colW[k] + "px" : custom ? "" : COL_SHARE[k] + "%";
  });
  $("q").style.width = custom ? "max-content" : "100%";
  let st = $("colstyle");
  if (!st) { st = document.createElement("style"); st.id = "colstyle"; document.head.append(st); }
  st.textContent = [...colHidden].map((k) => `#q .c-${k} { display: none; }`).join("\n");
}
for (const th of heads.slice(1)) {
  const g = el("span", null, "grip");
  th.append(g);
  g.addEventListener("click", (e) => e.stopPropagation());
  g.addEventListener("mousedown", (e) => {
    e.preventDefault(); e.stopPropagation();
    if (!Object.keys(colW).length)  // the first drag fixes every column at its width now, so only this one moves
      heads.forEach((h, i) => { if (i) colW[COLS[i]] = Math.round(h.getBoundingClientRect().width); });
    const k = COLS[heads.indexOf(th)], x0 = e.clientX, w0 = colW[k] || th.getBoundingClientRect().width;
    g.classList.add("on");
    const move = (ev) => { colW[k] = Math.max(36, Math.round(w0 + ev.clientX - x0)); applyCols(); };
    const up = () => {
      document.removeEventListener("mousemove", move); document.removeEventListener("mouseup", up);
      g.classList.remove("on"); resizedAt = Date.now(); localStorage.setItem("colW", JSON.stringify(colW));
    };
    document.addEventListener("mousemove", move); document.addEventListener("mouseup", up);
  });
}
$("q").querySelector("thead").addEventListener("contextmenu", (e) => {
  e.preventDefault();
  const cm = $("colmenu");
  cm.replaceChildren();
  for (const k of COLS.slice(1)) {
    const lab = el("label"), cb = el("input");
    cb.type = "checkbox"; cb.checked = !colHidden.has(k); cb.dataset.col = k;
    cb.onchange = () => { cb.checked ? colHidden.delete(k) : colHidden.add(k); localStorage.setItem("colHidden", JSON.stringify([...colHidden])); applyCols(); };
    lab.append(cb, COL_NAMES[k]);
    cm.append(lab);
  }
  cm.append(el("hr"));
  const rs = el("button", "Reset columns (fit the window, show all)");
  rs.dataset.reset = "1";
  rs.onclick = () => { colW = {}; colHidden = new Set(); localStorage.removeItem("colW"); localStorage.removeItem("colHidden"); applyCols(); cm.hidden = true; };
  cm.append(rs);
  cm.hidden = false;
  cm.style.left = Math.min(e.clientX, innerWidth - cm.offsetWidth - 8) + "px";
  cm.style.top = Math.min(e.clientY, innerHeight - cm.offsetHeight - 8) + "px";
});
applyCols();

function css(v) { return getComputedStyle(document.documentElement).getPropertyValue(v).trim(); }
function chart(cv, xs, sets, opts = {}) {
  const ctx = cv.getContext("2d"), W = cv.width, H = cv.height, pad = 30;
  ctx.clearRect(0, 0, W, H); ctx.font = "11px Segoe UI"; ctx.fillStyle = css("--muted");
  if (!xs.length) { ctx.fillText("no data yet", pad, H / 2); return; }
  sets.forEach((s, si) => {
    const max = Math.max(1, ...s.v.filter((v) => v != null));
    ctx.strokeStyle = ctx.fillStyle = s.color;
    const X = (i) => pad + (i * (W - 2 * pad)) / Math.max(1, xs.length - 1), Y = (v) => H - 18 - (v / max) * (H - 36);
    if (s.bars) { const bw = Math.max(2, (W - 2 * pad) / xs.length - 2); s.v.forEach((v, i) => v && ctx.fillRect(X(i) - bw / 2, Y(v), bw, H - 18 - Y(v))); }
    else { ctx.beginPath(); let st = false; s.v.forEach((v, i) => { if (v == null) return; st ? ctx.lineTo(X(i), Y(v)) : ctx.moveTo(X(i), Y(v)); st = true; }); ctx.lineWidth = 2; ctx.stroke(); }
    ctx.fillText(`${s.name} (max ${s.fmt ? s.fmt(max) : Math.round(max)})`, pad + si * 230, 12);
  });
  ctx.fillStyle = css("--muted");
  if (opts.labels) [0, Math.floor(xs.length / 2), xs.length - 1].forEach((i) => ctx.fillText(opts.labels(xs[i]), pad + (i * (W - 2 * pad)) / Math.max(1, xs.length - 1) - 14, H - 4));
}
async function loadHistory() {
  chart($("live-chart"), series.map((s) => s.t), [
    { name: "RAM free", v: series.map((s) => s.ram), color: css("--acc"), fmt: mb },
    { name: "waiting", v: series.map((s) => s.wait), color: css("--wait") },
    { name: "running", v: series.map((s) => s.run), color: css("--run") }],
    { labels: (t) => new Date(t).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) });
  let rows;
  try { rows = JSON.parse(await invoke("history", { n: 2000 })); } catch (e) { say(String(e), true); return; }
  const now = Date.now() / 1000, hours = [...Array(24).keys()].map((i) => Math.floor(now / 3600) - 23 + i);
  const per = hours.map((h) => rows.filter((r) => Math.floor(r.t_end / 3600) === h));
  const med = (xs) => { if (!xs.length) return null; const s = [...xs].sort((a, b) => a - b); return s[Math.floor(s.length / 2)]; };
  chart($("hist-chart"), hours, [
    { name: "runs finished", v: per.map((x) => x.length), color: css("--run"), bars: true },
    { name: "median wait", v: per.map((x) => med(x.map((r) => r.wait_s))), color: css("--wait"), fmt: dur }],
    { labels: (h) => new Date(h * 3600 * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) });
  const tb = $("h").querySelector("tbody"); tb.replaceChildren();
  for (const r of rows.slice(0, 80))
    addRow(tb, td(new Date(r.t_end * 1000).toLocaleString()), td(r.label), td(dur(r.wait_s), "n"), td(dur(r.run_s), "n"),
      td(mb(r.peak_mb), "n"), td(r.cpu_s != null ? (r.cpu_s / Math.max(1, r.run_s)).toFixed(2) + " cores" : "-", "n"),
      td(r.rc === 0 ? "ok" : "exit " + r.rc + (r.stop ? " (" + r.stop + ")" : ""), r.rc === 0 ? "" : "idle"));
}

invoke("where_loadq").then((w) => { $("src").textContent = w; });
refresh();
schedule();
