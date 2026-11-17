const $ = (selector) => document.querySelector(selector);

const CLAUDE_MARK = `<svg width="17" height="17" viewBox="0 0 24 24"><g stroke="#fff" stroke-width="2" stroke-linecap="round"><line x1="12" y1="3" x2="12" y2="21"/><line x1="3" y1="12" x2="21" y2="12"/><line x1="5.6" y1="5.6" x2="18.4" y2="18.4"/><line x1="18.4" y1="5.6" x2="5.6" y2="18.4"/></g></svg>`;
const CODEX_MARK = `<svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="#fff" stroke-width="1.6"><circle cx="12" cy="12" r="4"/><ellipse cx="12" cy="12" rx="9" ry="4" transform="rotate(60 12 12)"/><ellipse cx="12" cy="12" rx="9" ry="4" transform="rotate(-60 12 12)"/></svg>`;

let taskId = null;
let evtSource = null;
let currentState = null;
let CONFIG = {};
let reconnectError = false;

function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, (char) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[char]));
}

function fmt(text) {
  return esc(text).replace(/`([^`]+)`/g, "<code>$1</code>");
}

function avatar(author) {
  if (author === "Claude") return `<div class="avatar claude">${CLAUDE_MARK}</div>`;
  if (author === "Codex") return `<div class="avatar codex">${CODEX_MARK}</div>`;
  return `<div class="avatar neutral">${author === "You" ? "Y" : "·"}</div>`;
}

function clock(ts) {
  return new Date((ts || 0) * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

function fmtTok(value) {
  const number = Number(value || 0);
  if (number >= 1_000_000) return `${(number / 1_000_000).toFixed(1)}m`;
  if (number >= 1_000) return `${(number / 1_000).toFixed(number >= 100_000 ? 0 : 1)}k`;
  return String(number);
}

function trimStream() {
  const stream = $("#stream");
  while (stream.children.length > 500) stream.firstElementChild.remove();
}

const renderedMsgIds = new Set();
// Design answers in progress, per task: the design panel is rebuilt on every state
// event (model change, SSE reconnect), so the textarea must not be the only copy.
const designDrafts = new Map();

function renderMessage(message) {
  // Dedup by stable id so a full state snapshot (e.g. after an SSE reconnect) can
  // restore messages missed during the outage without double-rendering ones we have.
  if (message && message.id) {
    if (renderedMsgIds.has(message.id)) return;
    renderedMsgIds.add(message.id);
  }
  const stream = $("#stream");
  if (message.kind === "checkpoint" || message.kind === "status") {
    const element = document.createElement("div");
    element.className = `checkpoint ${message.kind}`;
    element.innerHTML = `<div class="line"></div><span>${fmt(message.text)}</span><div class="line"></div>`;
    stream.appendChild(element);
  } else {
    const element = document.createElement("div");
    const authorClass = String(message.author || "system").toLowerCase();
    element.className = `msg ${authorClass} ${message.kind === "error" ? "error" : ""}`;
    element.innerHTML = `${avatar(message.author)}<div class="body">
      <div class="meta">${esc(message.author)} · ${clock(message.ts)}</div>
      <div class="bubble">${fmt(message.text)}</div></div>`;
    stream.appendChild(element);
  }
  trimStream();
  stream.scrollTop = stream.scrollHeight;
}

function renderActivity(author, kind, text) {
  const stream = $("#stream");
  const element = document.createElement("div");
  element.className = `activity ${String(author).toLowerCase()} ${kind}`;
  const glyph = kind === "tool" ? "›" : kind === "log" ? "·" : "•";
  element.innerHTML = `<span class="tick">${glyph}</span><span class="act-text">${fmt(text)}</span>`;
  stream.appendChild(element);
  trimStream();
  stream.scrollTop = stream.scrollHeight;
}

function modelControlsHtml(name, model, effort) {
  const config = CONFIG[name] || {};
  const suggestions = (config.model_suggestions || []).map((item) => (
    typeof item === "string" ? { label: item, value: item } : item
  ));
  const defaultLabel = config.default_model ? `model: default (${config.default_model})` : "model: default";
  const models = [{ label: defaultLabel, value: "" }, ...suggestions];
  if (model && !suggestions.some((item) => item.value === model)) models.push({ label: model, value: model });
  const modelOptions = models.map((item) => (
    `<option value="${esc(item.value)}" ${item.value === (model || "") ? "selected" : ""}>${esc(item.label)}</option>`
  )).join("");
  // Codex reports efforts per model; offer only what the selected (or default) model supports.
  const perModel = config.model_efforts || {};
  const supported = config.error ? null : Object.keys(perModel).length
    ? (perModel[model || config.default_model] ?? null)
    : (config.efforts?.length ? config.efforts : null);
  const efforts = ["", ...(supported || [])];
  if (supported === null && effort && !efforts.includes(effort)) efforts.push(effort);
  const selectedEffort = efforts.includes(effort) ? effort : "";
  const effortOptions = efforts.map((item) => (
    `<option value="${esc(item)}" ${item === (selectedEffort || "") ? "selected" : ""}>${esc(item || "effort: default")}</option>`
  )).join("");
  const hint = config.error ? `Model list unavailable: ${config.error}` : `Models from ${config.source || "CLI"}`;
  return `<div class="mcontrols" title="${esc(hint)}">
    <select class="model-select" data-agent="${name}">${modelOptions}</select>
    <select class="effort-select" data-agent="${name}">${effortOptions}</select>
  </div>`;
}

function providerLabel(provider, available) {
  if (!available) return "not installed";
  const status = provider?.status || "available";
  if (status === "rate_limited" && provider.retry_at) {
    return `limited · retry ${new Date(provider.retry_at * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}`;
  }
  if (status === "running") return `working · pid ${provider.pid || "…"}`;
  if (status === "available") return "available";
  return status.replaceAll("_", " ");
}

function statsHtml(stats) {
  if (!stats || !stats.turns) return `<div class="mstats">no successful runs yet</div>`;
  const cost = stats.cost == null ? "" : ` · $${Number(stats.cost).toFixed(3)}`;
  return `<div class="model">${esc(stats.model || "default model")}</div>
    <div class="mstats">in ${fmtTok(stats.input_tokens)} · cached ${fmtTok(stats.cached_input_tokens)} · out ${fmtTok(stats.output_tokens)}${cost}</div>`;
}

function renderRoster(state) {
  let html = `<span class="lbl">PROVIDERS <button id="refresh-models" class="mini" type="button" title="Reload model lists from the installed CLIs">↻ models</button></span>`;
  for (const name of ["Claude", "Codex"]) {
    const agent = state.agents[name] || {};
    const provider = agent.provider || {};
    const preferred = state.primary_agent === name ? "builder" : state.reviewer_agent === name ? "reviewer" : "fallback";
    html += `<div class="member" id="member-${name}">
      ${avatar(name)}
      <div class="minfo">
        <div class="who">${name} <span class="role-tag">${preferred}</span></div>
        <div class="stat ${provider.status === "running" ? "on" : ""}">${esc(providerLabel(provider, agent.available))}</div>
        ${agent.available ? modelControlsHtml(name, state.models[name], state.efforts[name]) : ""}
        <div class="stats-slot">${agent.available ? statsHtml(state.stats[name]) : ""}</div>
        ${provider.error ? `<div class="provider-error" title="${esc(provider.error)}">${esc(provider.error).slice(0, 100)}</div>` : ""}
      </div></div>`;
  }
  $("#roster").innerHTML = html;
  document.querySelectorAll(".model-select").forEach((select) => {
    select.addEventListener("change", () => action("model", select.dataset.agent, select.value));
  });
  document.querySelectorAll(".effort-select").forEach((select) => {
    select.addEventListener("change", () => action("effort", select.dataset.agent, select.value));
  });
  $("#refresh-models").addEventListener("click", async (event) => {
    event.currentTarget.disabled = true;
    await loadConfig(true);
    if (currentState) renderRoster(currentState);
  });
}

function renderWorkflow(state) {
  const inGate = Boolean(state.in_design_gate);
  const writerActive = !inGate && ["builder", "fixer"].includes(state.next_role);
  const designSub = state.design_agent
    ? `${esc(state.design_agent)} · ${state.phase === "awaiting_design_approval" ? "awaiting approval" : "read-only"}`
    : "optional gate";
  const designCls = inGate ? "active" : state.design_approved_digest ? "done" : "";
  $("#workflow").innerHTML = `
    <div class="flow-step ${designCls}"><b>◇</b><span>Design<br><small>${designSub}</small></span></div>
    <div class="flow-arrow">→</div>
    <div class="flow-step ${writerActive ? "active" : ""}"><b>1</b><span>Build / fix<br><small>${esc(state.primary_agent)} preferred</small></span></div>
    <div class="flow-arrow">→</div>
    <div class="flow-step ${!inGate && state.next_role === "reviewer" ? "active" : ""}"><b>2</b><span>Review<br><small>${esc(state.reviewer_agent)} preferred</small></span></div>
    <div class="flow-arrow">→</div>
    <div class="flow-step ${state.status === "completed" ? "done" : ""}"><b>✓</b><span>Validated<br><small>or continue loop</small></span></div>`;
}

const NODE_ICON = { done: "✓", active: "▶", pending: "○", blocked: "⚠" };
const RISKS = ["small", "medium", "large"];
const expandedNodes = new Set();

function renderPlan(state) {
  const panel = $("#plan-panel");
  const live = Array.isArray(state.plan_tasks) && state.plan_tasks.length > 0;
  const preview = !live && state.phase === "awaiting_design_approval"
    && Array.isArray(state.proposed_tasks) && state.proposed_tasks.length > 0;
  const nodes = live ? state.plan_tasks : (preview ? state.proposed_tasks : []);
  if (!nodes.length) {
    panel.classList.add("hidden");
    panel.innerHTML = "";
    return;
  }
  panel.classList.remove("hidden");

  const done = nodes.filter((n) => n.status === "done").length;
  const head = live
    ? `Plan · ${done}/${nodes.length} done`
    : `Proposed plan · ${nodes.length} sub-task${nodes.length > 1 ? "s" : ""} — approve to start`;

  const rows = nodes.map((node) => {
    const status = node.status || "pending";
    const isActive = live && node.id === state.active_task_id;
    const open = node.findings && node.findings.length && expandedNodes.has(node.id);
    const deps = (node.deps || []).length ? `<span class="pn-deps">⟵ needs ${esc(node.deps.join(", "))}</span>` : "";
    const openCount = (node.findings || []).filter((f) => f.status === "open").length;
    const findingsBtn = (node.findings && node.findings.length)
      ? `<button class="pn-findbtn" data-node="${esc(node.id)}">${open ? "▾" : "▸"} ${node.findings.length} finding${node.findings.length > 1 ? "s" : ""}${openCount ? ` · ${openCount} open` : ""}</button>`
      : "";
    // risk: an editable select while the node hasn't finished, a static badge once done
    const riskCtl = (status === "done")
      ? `<span class="pn-risk risk-${esc(node.risk)}">${esc(node.risk)}</span>`
      : `<select class="pn-risk risk-${esc(node.risk)}" data-node="${esc(node.id)}">${RISKS.map((r) =>
          `<option value="${r}" ${r === node.risk ? "selected" : ""}>${r}</option>`).join("")}</select>`;
    const activeInfo = isActive
      ? `<span class="pn-now">${state.busy && state.current_role
            ? `${esc(state.current_role)}… ${state.current_agent ? `· ${esc(state.current_agent)}` : ""}`
            : `next: ${esc(state.next_role)}`}</span>`
      : "";
    const skip = (live && (status === "pending" || status === "blocked"))
      ? `<button class="pn-skip" data-node="${esc(node.id)}" title="Skip this sub-task">skip</button>`
      : "";
    // Jump back to a finished/skipped sub-task and redo it (only when idle).
    const redo = (live && !state.busy && (status === "done" || status === "blocked"))
      ? `<button class="pn-redo" data-node="${esc(node.id)}" title="Reopen this sub-task and redo it">↻</button>`
      : "";
    // Active node: let the human accept the current work as-is and jump to the next
    // sub-task, skipping any remaining review/fix (only when nothing is running).
    const advance = (live && isActive && !state.busy)
      ? `<button class="pn-accept" title="Accept this sub-task as-is and move to the next">→ next</button>`
      : "";
    const findings = open
      ? `<div class="pn-findings">${node.findings.map((f) =>
          `<div class="pn-finding f-${esc(f.status || "open")}"><span class="fsev sev-${esc(f.severity)}">${esc(f.severity)}</span>
             <span class="ffile">${esc(f.file)}</span><span class="fnote">${esc(f.note)}</span></div>`).join("")}</div>`
      : "";
    return `<div class="plan-node st-${esc(status)} ${isActive ? "active" : ""}">
        <div class="pn-row1">
          <span class="pn-ico">${NODE_ICON[status] || "○"}</span>
          <span class="pn-id">${esc(node.id)}</span>
          <span class="pn-title">${esc(node.title)}</span>
        </div>
        <div class="pn-row2">
          ${deps}${activeInfo}<span class="pn-spacer"></span>${riskCtl}${findingsBtn}${advance}${redo}${skip}
        </div>
      </div>${findings}`;
  }).join("");

  panel.innerHTML = `<div class="plan-head">${esc(head)}</div>${rows}`;

  panel.querySelectorAll(".pn-findbtn").forEach((btn) => btn.addEventListener("click", () => {
    const id = btn.dataset.node;
    if (expandedNodes.has(id)) expandedNodes.delete(id); else expandedNodes.add(id);
    renderPlan(currentState);
  }));
  panel.querySelectorAll("select.pn-risk").forEach((sel) => sel.addEventListener("change", () => {
    action("set-risk", sel.dataset.node, sel.value);
  }));
  panel.querySelectorAll(".pn-skip").forEach((btn) => btn.addEventListener("click", () => {
    if (confirm(`Skip sub-task ${btn.dataset.node}? It will be marked blocked and the plan moves on.`)) {
      action("skip-task", btn.dataset.node);
    }
  }));
  panel.querySelectorAll(".pn-accept").forEach((btn) => btn.addEventListener("click", () => {
    if (confirm("Accept this sub-task as-is and move to the next one? Any remaining review/fix is skipped.")) {
      action("force-advance");
    }
  }));
  panel.querySelectorAll(".pn-redo").forEach((btn) => btn.addEventListener("click", () => {
    if (confirm(`Reopen sub-task ${btn.dataset.node} and redo it? It becomes the active sub-task.`)) {
      action("reactivate-task", btn.dataset.node);
    }
  }));
}

function renderDesignGate(state) {
  const panel = $("#design-panel");
  if (!state.in_design_gate) {
    panel.classList.add("hidden");
    panel.innerHTML = "";
    return;
  }
  panel.classList.remove("hidden");
  const previous = $("#dg-answer");
  const hadFocus = previous && document.activeElement === previous;
  const caret = previous ? [previous.selectionStart, previous.selectionEnd] : null;
  const author = state.design_agent || state.primary_agent;
  const busy = Boolean(state.busy);
  const hasQuestions = designHasOpenQuestions(state.design_text);

  if (state.phase === "awaiting_design_approval") {
    panel.innerHTML = `
      <div class="dg-head">${avatar(author)}<div><b>Design proposed by ${esc(author)}</b>
        <small>Read-only pass · answer any questions to refine it, then approve to start building.</small></div></div>
      <div class="dg-body">${fmt(state.design_text || "(no design output)")}</div>
      ${hasQuestions ? `<div class="dg-fb">${author} has open questions above — answer them below before approving.</div>` : ""}
      <div class="dg-reply">
        <textarea id="dg-answer" rows="3" placeholder="Answer ${author}'s questions or ask for changes — this continues the design conversation…"></textarea>
      </div>
      <div class="dg-actions">
        <button id="dg-refine">↻ Send answers &amp; keep designing</button>
        <button class="ok" id="dg-approve">✓ Approve &amp; build</button>
      </div>`;
    const answerBox = $("#dg-answer");
    answerBox.value = designDrafts.get(state.id) || "";
    answerBox.addEventListener("input", () => designDrafts.set(state.id, answerBox.value));
    if (hadFocus) {
      answerBox.focus();
      if (caret) answerBox.setSelectionRange(caret[0], caret[1]);
    }
    $("#dg-refine").addEventListener("click", async (event) => {
      const text = $("#dg-answer").value.trim();
      if (!text) { $("#dg-answer").focus(); return; }
      // "ok, go ahead" typed in the answer box means approve, not another design pass.
      if (looksLikeApproval(text) && confirm("That reads like an approval. Approve the design and start building instead of running another design pass?")) {
        if (await action("approve-design")) designDrafts.delete(state.id);
        return;
      }
      const button = event.currentTarget;
      button.disabled = true;
      // Re-enable on failure so a transient error doesn't strand the button; on
      // success a fresh state event re-renders the whole panel anyway.
      try {
        if (await action("refine-design", null, text)) designDrafts.delete(state.id);
      } finally { button.disabled = false; }
    });
    $("#dg-approve").addEventListener("click", async (event) => {
      const answer = $("#dg-answer").value.trim();
      if (answer && !confirm("You typed an answer but didn't send it. Approve the current design anyway and discard that answer?")) return;
      if (hasQuestions && !confirm(`${author} still has open questions in the design. Approve and start building anyway?`)) return;
      const button = event.currentTarget;
      button.disabled = true;
      try {
        if (await action("approve-design")) designDrafts.delete(state.id);
      } finally { button.disabled = false; }
    });
  } else {
    // designing: a pass is running, or the last one was incomplete/rejected
    panel.innerHTML = `
      <div class="dg-head">${avatar(author)}<div><b>Design phase</b>
        <small>${busy ? "A read-only design pass is running…" : "Run a design pass to get a full plan for your approval."}</small></div></div>
      ${state.design_text && !busy ? `<div class="dg-body">${fmt(state.design_text)}</div>` : ""}
      ${state.design_feedback ? `<div class="dg-fb">Guidance for the next pass: ${fmt(state.design_feedback)}</div>` : ""}
      <div class="dg-actions">
        <button id="dg-redesign" ${busy ? "disabled" : ""}>◇ Run design pass</button>
      </div>`;
    $("#dg-redesign")?.addEventListener("click", async (event) => {
      const button = event.currentTarget;
      button.disabled = true;
      try { await action("design"); } finally { button.disabled = false; }
    });
  }
}

function looksLikeApproval(text) {
  const t = String(text || "").trim().toLowerCase().replace(/[\s,，。.!！~]+/g, " ").trim();
  return /^(ok|okay|yes|yep|lgtm|approve[d]?|go|go ahead|ship it|looks good|可以|好|好的|行|没问题|同意|批准|开写|开始|开干|可以 开写|好 开写|可以 开始|好 开始)( .{0,6})?$/.test(t);
}

function designHasOpenQuestions(text) {
  const t = String(text || "");
  if (/##+\s*open questions/i.test(t)) return true;
  // a line that is a numbered/bulleted question, or ends in a question mark
  return /^\s*(?:[-*]|\d+[.)])\s.*\?\s*$/m.test(t);
}

function renderState(state, resetMessages = false) {
  currentState = state;
  $("#task-name").textContent = state.id;
  $("#repo-label").textContent = state.repo_root || state.repo_path;
  $("#round").textContent = `${state.round}/${state.max_rounds} rounds`;
  $("#next-role").textContent = state.in_design_gate
    ? state.phase.replaceAll("_", " ")
    : `next: ${state.next_role}`;
  const status = $("#task-status");
  status.textContent = state.status.replaceAll("_", " ");
  status.className = `pill status-${state.status}`;
  renderWorkflow(state);
  renderPlan(state);
  renderRoster(state);
  renderDesignGate(state);

  if (resetMessages) {
    $("#stream").innerHTML = "";
    renderedMsgIds.clear();
  }
  // Every snapshot carries the full message list; renderMessage dedups by id, so
  // this both does the initial render and restores anything missed while offline.
  (state.messages || []).forEach(renderMessage);

  const busy = Boolean(state.busy);
  const inGate = Boolean(state.in_design_gate);
  // Building is disabled inside the design gate (the server also 409s these).
  // With nothing runnable a bare Run would only pay for an empty review; new work
  // starts from a typed request instead (the server enforces the same rule).
  const noWork = state.auto_block_reason || "";
  document.querySelectorAll('.btnrow button[data-action="run"], .btnrow button[data-action="revert"]').forEach((button) => {
    const isRun = button.dataset.action === "run";
    button.disabled = busy || inGate || (isRun && Boolean(noWork));
    if (isRun) button.title = noWork ? `${noWork} Or send @${button.dataset.agent} <request> to start a follow-up.` : "";
  });
  const designBtn = $("#design-btn");
  if (designBtn) designBtn.disabled = busy;
  $("#cancel-run").classList.toggle("hidden", !busy);
  const auto = $("#auto-toggle");
  auto.textContent = state.auto_mode ? "Ⅱ Pause auto" : "▶ Auto run";
  auto.classList.toggle("active", state.auto_mode);
  const autoBlocked = !state.auto_mode && state.auto_block_reason;
  auto.disabled = (busy && !state.auto_mode) || inGate || Boolean(autoBlocked);
  auto.title = autoBlocked || "";
  const build = $("#allow-build-live");
  if (build) {
    build.checked = Boolean(state.allow_build_commands);
    build.closest(".buildline").classList.toggle("on", build.checked);
  }
}

async function loadConfig(refresh = false) {
  try {
    CONFIG = await (await fetch(refresh ? "/api/config?refresh=1" : "/api/config")).json();
  } catch {
    CONFIG = {};
  }
}

async function loadTaskList() {
  try {
    const tasks = await (await fetch("/api/tasks")).json();
    const list = $("#task-list");
    list.innerHTML = "";
    if (!tasks.length) {
      list.innerHTML = `<div class="empty">No tasks yet</div>`;
      return;
    }
    tasks.forEach((task) => {
      const element = document.createElement("div");
      element.className = `task-item${task.id === taskId ? " active" : ""}`;
      element.innerHTML = `<div class="ti-name">#${esc(task.id)}</div>
        <div class="ti-sub">${esc(task.instruction).slice(0, 80)}</div>
        <div class="ti-meta"><span class="badge status-${esc(task.status)}">${esc(task.status)}</span>${task.round} rounds${task.auto_mode ? " · auto" : ""}</div>`;
      element.addEventListener("click", () => openTask(task.id));
      list.appendChild(element);
    });
  } catch (error) {
    showError(String(error));
  }
}

async function openTask(id) {
  if (evtSource) evtSource.close();
  taskId = id;
  currentState = null;
  if (!Object.keys(CONFIG).length) await loadConfig();
  $("#setup").classList.add("hidden");
  $("#workbench").classList.remove("hidden");
  connect();
  loadTaskList();
}

function newTask() {
  if (evtSource) evtSource.close();
  taskId = null;
  currentState = null;
  $("#workbench").classList.add("hidden");
  $("#setup").classList.remove("hidden");
  $("#setup-error").textContent = "";
  loadTaskList();
}

function connect() {
  if (evtSource) evtSource.close();
  evtSource = new EventSource(`/api/tasks/${encodeURIComponent(taskId)}/events`);
  evtSource.onmessage = (event) => {
    // Any delivered event means the stream is healthy again — clear a stale
    // "connection interrupted" banner left over from a transient disconnect.
    if (reconnectError) { showError(""); reconnectError = false; }
    const payload = JSON.parse(event.data);
    if (payload.type === "state") renderState(payload.state, !currentState);
    else if (payload.type === "message") {
      renderMessage(payload.message);
      loadTaskList();
    } else if (payload.type === "activity") renderActivity(payload.author, payload.kind, payload.text);
    else if (payload.type === "stats" && currentState) {
      currentState.stats = payload.stats;
      renderRoster(currentState);
    } else if (payload.type === "process" && currentState) {
      const agent = currentState.agents?.[payload.agent];
      if (agent && agent.provider) {
        agent.provider.pid = payload.pid;
        renderRoster(currentState);
      }
    }
  };
  evtSource.onerror = () => {
    reconnectError = true;
    showError("Live connection interrupted; the browser will retry automatically.");
  };
}

function showError(message) {
  const element = taskId ? $("#action-error") : $("#setup-error");
  element.textContent = message || "";
  element.classList.toggle("hidden", !message);
}

async function action(type, target = null, text = null, role = null) {
  showError("");
  try {
    const response = await fetch(`/api/tasks/${encodeURIComponent(taskId)}/action`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ type, target, text, role }),
    });
    if (!response.ok) {
      const body = await response.json().catch(() => ({}));
      throw new Error(body.detail || `Request failed (${response.status})`);
    }
    return await response.json();
  } catch (error) {
    showError(error.message || String(error));
    return null;
  }
}

$("#start").addEventListener("click", async () => {
  showError("");
  const payload = {
    repo_path: $("#repo").value.trim(),
    instruction: $("#instruction").value.trim(),
    initial_context: $("#initial-context").value.trim(),
    primary_agent: $("#primary-agent").value,
    reviewer_agent: $("#reviewer-agent").value,
    auto_mode: $("#auto-mode").checked,
    max_rounds: Number($("#max-rounds").value || 12),
    skip_design: $("#skip-design").checked,
    allow_build_commands: $("#allow-build").checked,
  };
  if (!payload.repo_path || !payload.instruction) {
    showError("Repository and goal are required.");
    return;
  }
  if (payload.primary_agent === payload.reviewer_agent) {
    showError("Builder and reviewer must be different.");
    return;
  }
  $("#start").disabled = true;
  try {
    const response = await fetch("/api/tasks", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const body = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(body.detail || `Request failed (${response.status})`);
    await openTask(body.id);
  } catch (error) {
    showError(error.message || String(error));
  } finally {
    $("#start").disabled = false;
  }
});

$("#skip-design").addEventListener("change", (event) => {
  $("#start").textContent = event.target.checked ? "Adopt current state & start" : "Start with a design pass";
});

$("#round").addEventListener("click", async () => {
  if (!currentState) return;
  const value = prompt(`Auto-mode safety limit (currently at round ${currentState.round}):`, String(currentState.max_rounds));
  if (value === null || !value.trim()) return;
  await action("set-max-rounds", null, value.trim());
});

$("#allow-build-live").addEventListener("change", (event) => {
  const on = event.target.checked;
  if (on && !confirm("Allow agents to run build/network commands (npm, cargo, tests) for this task? This effectively allows arbitrary code (install scripts, node, python) and network access. Only enable it on repos you trust.")) {
    event.target.checked = false;
    return;
  }
  action("set-build-commands", null, on ? "true" : "false");
});
$("#new-task").addEventListener("click", newTask);
$("#auto-toggle").addEventListener("click", () => action(currentState?.auto_mode ? "pause" : "auto"));
document.querySelectorAll('.btnrow button[data-action="run"]').forEach((button) => {
  button.addEventListener("click", () => action("run", button.dataset.agent, null, currentState?.next_role || null));
});
document.querySelector('.btnrow button[data-action="revert"]').addEventListener("click", () => action("revert"));
$("#design-btn").addEventListener("click", () => action("design"));
$("#cancel-run").addEventListener("click", () => action("cancel"));

/* ---- @ mention + / command autocomplete ---- */
const MENTIONS = [
  { cmd: "@Claude", cls: "claude", desc: "run one directed turn with Claude" },
  { cmd: "@Codex", cls: "codex", desc: "run one directed turn with Codex" },
];
const COMMANDS = [
  { cmd: "/auto", desc: "start unattended build↔review loop", run: () => action("auto") },
  { cmd: "/pause", desc: "pause the auto loop", run: () => action("pause") },
  { cmd: "/cancel", desc: "stop the running turn", run: () => action("cancel") },
  { cmd: "/revert", desc: "safely revert the last checkpoint", run: () => action("revert") },
  { cmd: "/design", desc: "run a read-only design pass for approval", run: () => action("design") },
  { cmd: "/approve", desc: "approve the pending design & start building", run: () => action("approve-design") },
  { cmd: "/reject", desc: "reject the pending design (add feedback in the box)", run: () => action("reject-design") },
  { cmd: "/claude", cls: "claude", desc: "assign the next turn to Claude", insert: "@Claude " },
  { cmd: "/codex", cls: "codex", desc: "assign the next turn to Codex", insert: "@Codex " },
];

let acItems = [];
let acIndex = 0;
let acType = null;

function updateAc() {
  const value = $("#msg").value;
  const token = value.match(/^([@/][^\s]*)$/)?.[1];
  if (!token) return hideAc();
  const query = token.toLowerCase();
  if (token.startsWith("@")) {
    acType = "mention";
    acItems = MENTIONS.filter((item) => item.cmd.toLowerCase().startsWith(query));
  } else if (token.startsWith("/")) {
    acType = "command";
    acItems = COMMANDS.filter((item) => item.cmd.toLowerCase().startsWith(query));
  } else {
    return hideAc();
  }
  if (!acItems.length) return hideAc();
  acIndex = 0;
  renderAc();
}

function renderAc() {
  const box = $("#ac");
  const label = acType === "mention" ? "Mention" : "Commands";
  let html = `<div class="ac-group">${label}</div>`;
  acItems.forEach((item, index) => {
    const kbd = acType === "command" && item.run ? `<span class="ac-kbd">runs now</span>` : "";
    html += `<div class="ac-item ${index === acIndex ? "active" : ""}" data-index="${index}">
      <span class="ac-cmd ${item.cls || ""}">${item.cmd}</span>
      <span class="ac-desc">${esc(item.desc)}</span>${kbd}</div>`;
  });
  box.innerHTML = html;
  box.classList.remove("hidden");
  box.querySelectorAll(".ac-item").forEach((element) => {
    element.addEventListener("mousedown", (event) => {
      event.preventDefault();
      selectAc(Number(element.dataset.index));
    });
  });
}

function hideAc() {
  $("#ac").classList.add("hidden");
  acItems = [];
}

function selectAc(index) {
  const item = acItems[index];
  if (!item) return;
  const input = $("#msg");
  if (acType === "mention") {
    input.value = item.cmd + " ";
    hideAc();
    input.focus();
  } else if (item.run) {
    item.run();
    input.value = "";
    hideAc();
  } else if (item.insert) {
    input.value = item.insert;
    hideAc();
    input.focus();
  }
}

async function send() {
  const input = $("#msg");
  const text = input.value.trim();
  if (!text) return;
  const result = await action("message", null, text);
  if (!result) return;
  if (input.value.trim() === text) input.value = "";
  hideAc();
}

$("#send").addEventListener("click", send);
$("#msg").addEventListener("input", updateAc);
$("#msg").addEventListener("blur", () => setTimeout(hideAc, 120));
$("#msg").addEventListener("keydown", (event) => {
  const open = !$("#ac").classList.contains("hidden") && acItems.length;
  if (open) {
    if (event.key === "ArrowDown") { event.preventDefault(); acIndex = (acIndex + 1) % acItems.length; renderAc(); return; }
    if (event.key === "ArrowUp") { event.preventDefault(); acIndex = (acIndex - 1 + acItems.length) % acItems.length; renderAc(); return; }
    if (event.key === "Enter" || event.key === "Tab") { event.preventDefault(); selectAc(acIndex); return; }
    if (event.key === "Escape") { hideAc(); return; }
  }
  if (event.key === "Enter") send();
});

loadConfig();
loadTaskList();
