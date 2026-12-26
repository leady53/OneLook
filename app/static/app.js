"use strict";

const state = {
  dashboard: null,
  selectedProjectId: null,
  showCompleted: false,
  pendingDeleteEventId: null,
  chatHistory: [
    {
      role: "assistant",
      text: "Ready. Ask for latest project updates, search archived chats, review priority follow-ups, or manage calendar events."
    }
  ]
};

const PLATFORM_LABELS = {
  telegram_saved: "Telegram Saved",
  telegram: "Telegram",
  whatsapp: "WhatsApp",
  manual: "Manual"
};

const COMMITMENT_LABELS = {
  i_owe: { text: "I Owe", cls: "badge badge-i-owe" },
  waiting_on: { text: "Waiting On", cls: "badge badge-waiting" },
  note: { text: "Saved Note", cls: "badge badge-saved" }
};

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

function showToast(message) {
  const toast = document.getElementById("toastBanner");
  toast.textContent = message;
  toast.hidden = false;
  clearTimeout(showToast._timer);
  showToast._timer = setTimeout(() => {
    toast.hidden = true;
  }, 3600);
}

async function apiFetch(url, options = {}) {
  const res = await fetch(url, {
    headers: {
      "Content-Type": "application/json",
      "X-OneLook-Request": "1",
      ...(options.headers || {})
    },
    ...options
  });
  if (!res.ok) {
    let msg = `Request failed (${res.status})`;
    try {
      const err = await res.json();
      if (err && err.detail) msg = err.detail;
    } catch (_) {}
    throw new Error(msg);
  }
  return res.json();
}

function formatDateTime(isoStr, isAllDay = false) {
  if (!isoStr) return "";
  const dt = new Date(isoStr);
  if (Number.isNaN(dt.getTime())) return isoStr;
  if (isAllDay) {
    return new Intl.DateTimeFormat(undefined, {
      month: "short",
      day: "numeric"
    }).format(dt) + " (All day)";
  }
  return new Intl.DateTimeFormat(undefined, {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit"
  }).format(dt);
}

function toLocalDatetimeValue(isoStr) {
  const dt = isoStr ? new Date(isoStr) : new Date();
  if (Number.isNaN(dt.getTime())) return "";
  const pad = (n) => String(n).padStart(2, "0");
  return `${dt.getFullYear()}-${pad(dt.getMonth() + 1)}-${pad(dt.getDate())}T${pad(dt.getHours())}:${pad(dt.getMinutes())}`;
}

function makeTierBadge(tier, contactName) {
  if (tier === 1) {
    return el("span", "badge badge-p1", contactName ? `P1 VIP ${contactName}` : "P1 VIP");
  }
  if (tier === 2) {
    return el("span", "badge badge-p2", contactName ? `P2 ${contactName}` : "P2 Priority");
  }
  if (contactName) {
    return el("span", "badge", contactName);
  }
  return null;
}

function renderRadar(data) {
  const status = data.system_status || {};
  const stale = data.stale_projects || [];
  const openFollowups = (data.follow_ups || []).filter((f) => f.status === "open");
  const vipChats = (data.priority_chats || []).filter((c) => c.needs_reply);

  document.getElementById("modeBadge").textContent =
    status.mode === "live" ? "Live Beeper" : "Demo inbox";

  const lastSync = status.last_sync;
  const syncWhen = lastSync ? formatDateTime(lastSync.ran_at) : "Never";
  document.getElementById("statusSubtitle").textContent =
    `${status.host_os || "Local"} host | ${status.ai_engine || "subscription"} | Last sync: ${syncWhen}`;

  document.getElementById("metricFollowups").textContent = String(openFollowups.length);
  document.getElementById("metricVipChats").textContent = String(vipChats.length);
  document.getElementById("metricStale").textContent = String(stale.length);

  const banner = document.querySelector(".radar-banner");
  const summaryEl = document.getElementById("radarSummary");
  if (stale.length > 0) {
    banner.classList.add("has-stale");
    summaryEl.textContent =
      `${stale.length} tracked project(s) passed their update silence threshold. Top action: ${openFollowups[0] ? openFollowups[0].title : "Review updates below"}.`;
  } else {
    banner.classList.remove("has-stale");
    summaryEl.textContent =
      openFollowups[0]
        ? `All projects active. Top priority: ${openFollowups[0].title}.`
        : "All projects active and follow-up queue is clear.";
  }

  const alertsContainer = document.getElementById("staleAlertsContainer");
  alertsContainer.replaceChildren();
  for (const proj of stale) {
    const card = el("div", "stale-card");
    const copy = el("div", "stale-copy");
    copy.appendChild(
      el("div", "stale-headline", `${proj.name} — ${proj.days_silent} days with no update`)
    );
    copy.appendChild(
      el("div", "stale-detail", `Last note: ${proj.latest_summary}`)
    );

    const actions = el("div", "stale-actions");
    const draftBtn = el("button", "btn btn-primary btn-sm", "Draft check-in");
    draftBtn.type = "button";
    draftBtn.addEventListener("click", () => openCheckinModal(proj));

    const logBtn = el("button", "btn btn-secondary btn-sm", "Log update");
    logBtn.type = "button";
    logBtn.addEventListener("click", () => openCheckinModal(proj, true));

    const snoozeBtn = el("button", "btn btn-secondary btn-sm", "Snooze 24h");
    snoozeBtn.type = "button";
    snoozeBtn.addEventListener("click", async () => {
      await apiFetch(`/api/projects/${proj.id}/snooze?hours=24`, { method: "POST" });
      showToast(`Snoozed ${proj.name} reminder for 24 hours`);
      await loadDashboard();
    });

    actions.append(draftBtn, logBtn, snoozeBtn);
    card.append(copy, actions);
    alertsContainer.appendChild(card);
  }
}

function renderFollowups(data) {
  const list = document.getElementById("followupsList");
  list.replaceChildren();

  const items = (data.follow_ups || []).filter(
    (f) => state.showCompleted || f.status === "open"
  );
  if (items.length === 0) {
    list.appendChild(el("li", "sheet-note", "No open follow-ups right now."));
    return;
  }

  items.forEach((item, idx) => {
    const li = el("li", `followup-row${item.status === "done" ? " is-done" : ""}`);

    const label = el("label", "todo-check-label");
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.className = "todo-checkbox";
    cb.checked = item.status === "done";
    cb.setAttribute("aria-label", `Mark "${item.title}" complete`);
    cb.addEventListener("change", async () => {
      await apiFetch(`/api/follow-ups/${item.id}`, {
        method: "PATCH",
        body: JSON.stringify({ status: cb.checked ? "done" : "open" })
      });
      await loadDashboard();
    });
    label.append(cb, el("span", "", ""));

    const content = el("div", "followup-content");
    content.appendChild(el("div", "followup-title", `${idx + 1}. ${item.title}`));
    if (item.context_snippet) {
      content.appendChild(el("p", "followup-snippet", item.context_snippet));
    }
    if (item.resolution_note) {
      content.appendChild(el("p", "followup-snippet", `Note: ${item.resolution_note}`));
    }

    const meta = el("div", "meta-row");
    const cInfo = COMMITMENT_LABELS[item.commitment_type] || COMMITMENT_LABELS.i_owe;
    meta.appendChild(el("span", cInfo.cls, cInfo.text));

    const tierBadge = makeTierBadge(item.contact_tier, item.contact_name);
    if (tierBadge) meta.appendChild(tierBadge);

    const platLabel = PLATFORM_LABELS[item.source_platform] || item.source_platform;
    const platBadge = el(
      "span",
      `badge${item.source_platform === "telegram_saved" ? " badge-saved" : ""}`,
      platLabel
    );
    meta.appendChild(platBadge);

    if (item.project_name) meta.appendChild(el("span", "badge", item.project_name));
    if (item.due_hint) meta.appendChild(el("span", "badge", item.due_hint));
    meta.appendChild(el("span", "badge rank-badge", `Rank ${Math.round(item.priority_score)}`));

    content.appendChild(meta);
    li.append(label, content);
    list.appendChild(li);
  });
}

function renderPriorityChats(data) {
  const list = document.getElementById("priorityChatsList");
  list.replaceChildren();
  const chats = data.priority_chats || [];
  if (chats.length === 0) {
    list.appendChild(el("li", "sheet-note", "No active chats captured yet."));
    return;
  }

  for (const chat of chats) {
    const li = el("li", "chat-row");
    const top = el("div", "chat-row-top");
    const left = el("div", "meta-row");
    left.appendChild(el("span", "chat-name", chat.chat_title));

    const tierBadge = makeTierBadge(chat.contact_tier, null);
    if (tierBadge) left.appendChild(tierBadge);

    const platLabel = PLATFORM_LABELS[chat.platform] || chat.platform;
    left.appendChild(
      el("span", `badge${chat.platform === "telegram_saved" ? " badge-saved" : ""}`, platLabel)
    );

    const right = el("div", "meta-row");
    if (chat.needs_reply) {
      right.appendChild(el("span", "badge badge-p1", "Reply needed"));
    }
    if (chat.unread_count > 0) {
      right.appendChild(el("span", "badge tabular-num", `${chat.unread_count} unread`));
    }

    top.append(left, right);
    li.appendChild(top);
    li.appendChild(el("p", "chat-preview", chat.last_message_preview));
    list.appendChild(li);
  }
}

function renderProjectsAndTimeline(data) {
  const filterBar = document.getElementById("projectFilterBar");
  filterBar.replaceChildren();

  const allPill = el(
    "button",
    `filter-pill${state.selectedProjectId === null ? " is-selected" : ""}`,
    "All projects"
  );
  allPill.type = "button";
  allPill.addEventListener("click", () => {
    state.selectedProjectId = null;
    renderProjectsAndTimeline(state.dashboard);
  });
  filterBar.appendChild(allPill);

  for (const proj of data.projects || []) {
    const pill = el(
      "button",
      `filter-pill${state.selectedProjectId === proj.id ? " is-selected" : ""}`,
      proj.name
    );
    pill.type = "button";
    pill.addEventListener("click", () => {
      state.selectedProjectId = proj.id;
      renderProjectsAndTimeline(state.dashboard);
    });
    filterBar.appendChild(pill);
  }

  const cards = document.getElementById("projectsCards");
  cards.replaceChildren();
  const visibleProjects = (data.projects || []).filter(
    (p) => state.selectedProjectId === null || p.id === state.selectedProjectId
  );
  for (const proj of visibleProjects) {
    const card = el("article", `project-card${proj.is_stale ? " is-stale" : ""}`);
    const head = el("div", "project-card-head");
    head.appendChild(el("span", "project-name", proj.name));
    const ageLabel = proj.days_silent === 0 ? "Updated today" : `${proj.days_silent}d quiet`;
    head.appendChild(
      el("span", `badge tabular-num${proj.is_stale ? " badge-p1" : ""}`, ageLabel)
    );

    const summary = el("p", "project-summary", proj.latest_summary);
    const actions = el("div", "meta-row");
    if (proj.owner_name) actions.appendChild(el("span", "badge", `Lead: ${proj.owner_name}`));

    const btn = el("button", "btn btn-secondary btn-sm", proj.is_stale ? "Prompt / Update" : "Log update");
    btn.type = "button";
    btn.addEventListener("click", () => openCheckinModal(proj, !proj.is_stale));
    actions.appendChild(btn);

    card.append(head, summary, actions);
    cards.appendChild(card);
  }

  const timeline = document.getElementById("timelineList");
  timeline.replaceChildren();
  const events = (data.timeline || []).filter(
    (ev) => state.selectedProjectId === null || ev.project_id === state.selectedProjectId
  );
  if (events.length === 0) {
    timeline.appendChild(el("li", "sheet-note", "No timeline entries yet."));
    return;
  }

  for (const ev of events) {
    const node = el("li", "timeline-node");
    const plat = PLATFORM_LABELS[ev.source_platform] || ev.source_platform;
    node.appendChild(
      el("span", "timeline-time", `${formatDateTime(ev.occurred_at)} | ${ev.project_name} | ${plat}`)
    );
    node.appendChild(el("span", "timeline-text", `${ev.actor_name}: ${ev.summary}`));
    timeline.appendChild(node);
  }
}

function renderCalendar(data) {
  const status = (data.system_status && data.system_status.calendar) || {};
  document.getElementById("calendarSourceNote").textContent =
    status.label || "Local preview calendar";

  const list = document.getElementById("calendarList");
  list.replaceChildren();
  const events = data.calendar_events || [];
  if (events.length === 0) {
    list.appendChild(el("li", "sheet-note", "No upcoming events scheduled."));
    return;
  }

  for (const ev of events) {
    const li = el("li", "calendar-row");
    const top = el("div", "calendar-row-top");

    const info = el("div");
    const timeText = ev.is_all_day
      ? formatDateTime(ev.start_at, true)
      : `${formatDateTime(ev.start_at)} - ${formatDateTime(ev.end_at)}`;
    info.appendChild(el("div", "event-time", timeText));
    info.appendChild(el("div", "event-title", ev.title));

    const actions = el("div", "meta-row");
    const editBtn = el("button", "btn btn-secondary btn-sm", "Edit");
    editBtn.type = "button";
    editBtn.addEventListener("click", () => openEventModal(ev));

    const delBtn = el("button", "btn btn-secondary btn-sm", "Remove");
    delBtn.type = "button";
    delBtn.addEventListener("click", () => openDeleteModal(ev));

    actions.append(editBtn, delBtn);
    top.append(info, actions);
    li.appendChild(top);

    const details = [ev.location, ev.notes].filter(Boolean).join(" | ");
    if (details) li.appendChild(el("p", "event-meta", details));
    list.appendChild(li);
  }
}

function renderDynamicPromptChips(data) {
  const container = document.getElementById("promptChips");
  if (!container) return;
  container.replaceChildren();

  const projects = data.projects || [];
  const stale = data.stale_projects || [];
  const focusProj = stale[0] || projects[0];
  const chips = [];
  if (focusProj) {
    chips.push({
      label: `${focusProj.name} status`,
      prompt: `What is the latest update on ${focusProj.name}?`
    });
  }
  chips.push({
    label: "Top priorities",
    prompt: "What are my highest priority follow-ups?"
  });
  chips.push({
    label: "Add meeting",
    prompt: focusProj
      ? `Add ${focusProj.name} check-in tomorrow 10am to 11am`
      : "Add Client Sync tomorrow 10am to 11am"
  });

  for (const c of chips) {
    const btn = el("button", "chip-btn", c.label);
    btn.type = "button";
    btn.addEventListener("click", () => sendChatPrompt(c.prompt));
    container.appendChild(btn);
  }
}

function renderChat() {
  const thread = document.getElementById("chatMessages");
  thread.replaceChildren();
  for (const msg of state.chatHistory) {
    const bubble = el(
      "div",
      `chat-bubble ${msg.role === "user" ? "chat-bubble-user" : "chat-bubble-assistant"}`,
      msg.text
    );
    thread.appendChild(bubble);
  }
  thread.scrollTop = thread.scrollHeight;
}

function renderManageLists(data) {
  const contactsList = document.getElementById("manageContactsList");
  contactsList.replaceChildren();
  for (const c of data.contacts || []) {
    const li = el("li", "compact-row");
    const label = el("span", "", `${c.name} (${c.platform})`);

    const rowActions = el("div", "compact-actions");
    const tierSel = document.createElement("select");
    tierSel.className = "text-input tier-select";
    tierSel.setAttribute("aria-label", `Priority tier for ${c.name}`);
    [
      { val: "1", text: "P1 VIP" },
      { val: "2", text: "P2 Important" },
      { val: "3", text: "P3 Normal" }
    ].forEach((optInfo) => {
      const opt = el("option", "", optInfo.text);
      opt.value = optInfo.val;
      if (Number(c.priority_tier) === Number(optInfo.val)) opt.selected = true;
      tierSel.appendChild(opt);
    });
    tierSel.addEventListener("change", async () => {
      const res = await apiFetch(`/api/contacts/${c.id}`, {
        method: "PATCH",
        body: JSON.stringify({ priority_tier: Number(tierSel.value) })
      });
      renderAll(res.dashboard);
      renderManageLists(res.dashboard);
      showToast(`Updated ${c.name} priority and re-ranked queue`);
    });

    const del = el("button", "btn btn-secondary btn-sm", "Remove");
    del.type = "button";
    del.addEventListener("click", async () => {
      const res = await apiFetch(`/api/contacts/${c.id}`, { method: "DELETE" });
      renderAll(res.dashboard);
      renderManageLists(res.dashboard);
    });
    rowActions.append(tierSel, del);
    li.append(label, rowActions);
    contactsList.appendChild(li);
  }

  const projectsList = document.getElementById("manageProjectsList");
  if (projectsList) {
    projectsList.replaceChildren();
    for (const p of data.projects || []) {
      const li = el("li", "compact-row");
      const label = el("span", "", `${p.name} (${p.stale_days_threshold}d)`);
      const rowActions = el("div", "compact-actions");

      const daysInput = document.createElement("input");
      daysInput.type = "number";
      daysInput.min = "1";
      daysInput.max = "60";
      daysInput.value = String(p.stale_days_threshold);
      daysInput.className = "text-input tier-select";
      daysInput.style.width = "62px";
      daysInput.setAttribute("aria-label", `Stale days for ${p.name}`);
      daysInput.addEventListener("change", async () => {
        const res = await apiFetch(`/api/projects/${p.id}`, {
          method: "PATCH",
          body: JSON.stringify({ stale_days_threshold: Number(daysInput.value || 3) })
        });
        renderAll(res.dashboard);
        renderManageLists(res.dashboard);
        showToast(`Updated ${p.name} silence threshold`);
      });

      const del = el("button", "btn btn-secondary btn-sm", "Remove");
      del.type = "button";
      del.addEventListener("click", async () => {
        const res = await apiFetch(`/api/projects/${p.id}`, { method: "DELETE" });
        if (state.selectedProjectId === p.id) state.selectedProjectId = null;
        renderAll(res.dashboard);
        renderManageLists(res.dashboard);
        showToast(`Removed project ${p.name}`);
      });
      rowActions.append(daysInput, del);
      li.append(label, rowActions);
      projectsList.appendChild(li);
    }
  }

  const ownerSel = document.getElementById("projectOwnerInput");
  ownerSel.replaceChildren();
  const noneOpt = el("option", "", "Unassigned");
  noneOpt.value = "";
  ownerSel.appendChild(noneOpt);
  for (const c of data.contacts || []) {
    const opt = el("option", "", `${c.name} (P${c.priority_tier})`);
    opt.value = String(c.id);
    ownerSel.appendChild(opt);
  }

  const settings = data.settings || {};
  document.getElementById("demoModeToggle").checked = Boolean(settings.demo_mode);
  document.getElementById("scheduledSyncToggle").checked = Boolean(settings.scheduled_sync_enabled);
  document.getElementById("ignoreMutedToggle").checked = Boolean(settings.ignore_muted_groups);
  document.getElementById("downloadMediaToggle").checked = Boolean(settings.download_beeper_media);
  document.getElementById("telegramMtprotoToggle").checked = Boolean(settings.telegram_mtproto_enabled);
  document.getElementById("scheduledTimesInput").value = (settings.scheduled_sync_times || []).join(", ");
  document.getElementById("timezoneInput").value = settings.timezone || "Asia/Singapore";
  document.getElementById("beeperUrlInput").value = settings.beeper_base_url || "http://127.0.0.1:23373";
  document.getElementById("telegramChatIdInput").value = settings.telegram_chat_id || "";
  document.getElementById("tailscaleUsersInput").value = (settings.allowed_tailscale_users || []).join(", ");
}

function renderAll(data) {
  state.dashboard = data;
  renderRadar(data);
  renderFollowups(data);
  renderPriorityChats(data);
  renderProjectsAndTimeline(data);
  renderCalendar(data);
  renderDynamicPromptChips(data);
  renderChat();
}

async function loadDashboard() {
  const data = await apiFetch("/api/dashboard");
  renderAll(data);
  return data;
}

function openEventModal(existing = null) {
  const dlg = document.getElementById("eventDialog");
  document.getElementById("eventDialogTitle").textContent = existing ? "Edit calendar event" : "Add calendar event";
  document.getElementById("eventIdInput").value = existing ? String(existing.id) : "";
  document.getElementById("eventTitleInput").value = existing ? existing.title : "";

  const startDefault = existing ? existing.start_at : new Date(Date.now() + 3600 * 1000).toISOString();
  const endDefault = existing ? existing.end_at : new Date(Date.now() + 7200 * 1000).toISOString();
  document.getElementById("eventStartInput").value = toLocalDatetimeValue(startDefault);
  document.getElementById("eventEndInput").value = toLocalDatetimeValue(endDefault);
  document.getElementById("eventLocationInput").value = existing ? (existing.location || "") : "";
  document.getElementById("eventNotesInput").value = existing ? (existing.notes || "") : "";
  dlg.showModal();
}

function openDeleteModal(ev) {
  state.pendingDeleteEventId = ev.id;
  document.getElementById("deleteDialogBody").textContent =
    `Remove "${ev.title}" (${formatDateTime(ev.start_at, ev.is_all_day)}) from your calendar?`;
  document.getElementById("deleteEventDialog").showModal();
}

async function openCheckinModal(proj, focusUpdate = false) {
  const dlg = document.getElementById("checkinDialog");
  document.getElementById("checkinDialogTitle").textContent = `${proj.name} check-in`;
  document.getElementById("checkinProjectMeta").textContent =
    `Silence: ${proj.days_silent}d (threshold ${proj.stale_days_threshold}d) | Last note: ${proj.latest_summary}`;
  document.getElementById("manualUpdateProjectId").value = String(proj.id);
  document.getElementById("checkinSuggestedChatId").value = "";
  document.getElementById("manualUpdateSummary").value = "";
  document.getElementById("checkinDraftText").value = "Generating draft...";
  dlg.showModal();

  if (focusUpdate) {
    document.getElementById("manualUpdateSummary").focus();
  }

  try {
    const res = await apiFetch(`/api/projects/${proj.id}/draft-checkin`, { method: "POST" });
    document.getElementById("checkinDraftText").value = res.draft;
    if (res.suggested_chat_id) {
      document.getElementById("checkinSuggestedChatId").value = res.suggested_chat_id;
    }
  } catch (err) {
    document.getElementById("checkinDraftText").value = err.message;
  }
}

async function sendChatPrompt(text) {
  const trimmed = text.trim();
  if (!trimmed) return;
  state.chatHistory.push({ role: "user", text: trimmed });
  renderChat();

  const btn = document.getElementById("chatSendBtn");
  btn.disabled = true;
  try {
    const res = await apiFetch("/api/chat", {
      method: "POST",
      body: JSON.stringify({ message: trimmed, history: state.chatHistory.slice(-8) })
    });
    state.chatHistory.push({ role: "assistant", text: res.reply });
    renderChat();
    if (res.mutated) {
      await loadDashboard();
    }
  } catch (err) {
    state.chatHistory.push({ role: "assistant", text: `Error: ${err.message}` });
    renderChat();
  } finally {
    btn.disabled = false;
  }
}

function wireLightDismissFallback() {
  if ("closedBy" in HTMLDialogElement.prototype) return;
  for (const dlg of document.querySelectorAll('dialog[closedby="any"]')) {
    dlg.addEventListener("click", (event) => {
      if (event.target !== dlg) return;
      const rect = dlg.getBoundingClientRect();
      const isInside =
        rect.top <= event.clientY &&
        event.clientY <= rect.top + rect.height &&
        rect.left <= event.clientX &&
        event.clientX <= rect.left + rect.width;
      if (!isInside) dlg.close();
    });
  }
}

function copyTextSafely(text, fallbackInput) {
  if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
    return navigator.clipboard.writeText(text).then(
      () => true,
      () => {
        if (fallbackInput) {
          fallbackInput.select();
          return document.execCommand("copy");
        }
        return false;
      }
    );
  }
  if (fallbackInput) {
    fallbackInput.select();
    return Promise.resolve(document.execCommand("copy"));
  }
  return Promise.resolve(false);
}

function initEvents() {
  document.body.dataset.activeTab = "briefing";
  wireLightDismissFallback();

  if ("serviceWorker" in navigator) {
    navigator.serviceWorker.register("/sw.js").catch(() => {});
  }

  document.querySelectorAll(".mobile-tab").forEach((tab) => {
    tab.addEventListener("click", () => {
      document.querySelectorAll(".mobile-tab").forEach((t) => t.classList.remove("is-active"));
      tab.classList.add("is-active");
      document.body.dataset.activeTab = tab.dataset.tab;
    });
  });

  document.getElementById("consolidateBtn").addEventListener("click", async () => {
    const btn = document.getElementById("consolidateBtn");
    btn.disabled = true;
    btn.textContent = "Consolidating...";
    try {
      const res = await apiFetch("/api/consolidate", { method: "POST" });
      renderAll(res.dashboard);
      showToast(res.result.detail || "Consolidation complete");
    } catch (err) {
      showToast(err.message);
    } finally {
      btn.disabled = false;
      btn.textContent = "Run consolidation";
    }
  });

  document.getElementById("toggleDoneBtn").addEventListener("click", () => {
    state.showCompleted = !state.showCompleted;
    document.getElementById("toggleDoneBtn").textContent =
      state.showCompleted ? "Hide completed" : "Show completed";
    renderFollowups(state.dashboard);
  });

  document.getElementById("quickFollowupForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const input = document.getElementById("quickFollowupInput");
    const ctype = document.getElementById("quickFollowupType").value;
    const title = input.value.trim();
    if (!title) return;
    await apiFetch("/api/follow-ups", {
      method: "POST",
      body: JSON.stringify({ title, source_platform: "manual", urgency: 2, commitment_type: ctype })
    });
    input.value = "";
    await loadDashboard();
    showToast("Added follow-up");
  });

  document.getElementById("refreshCalendarBtn").addEventListener("click", async () => {
    try {
      await apiFetch("/api/calendar?refresh=true");
      await loadDashboard();
      showToast("Calendar refreshed");
    } catch (err) {
      showToast(err.message);
    }
  });

  document.getElementById("addEventBtn").addEventListener("click", () => openEventModal(null));
  document.getElementById("eventCloseBtn").addEventListener("click", () => document.getElementById("eventDialog").close());
  document.getElementById("eventCancelBtn").addEventListener("click", () => document.getElementById("eventDialog").close());

  document.getElementById("eventForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const id = document.getElementById("eventIdInput").value;
    const startVal = document.getElementById("eventStartInput").value;
    const endVal = document.getElementById("eventEndInput").value;
    const payload = {
      title: document.getElementById("eventTitleInput").value.trim(),
      start_at: new Date(startVal).toISOString(),
      end_at: new Date(endVal).toISOString(),
      location: document.getElementById("eventLocationInput").value.trim(),
      notes: document.getElementById("eventNotesInput").value.trim()
    };
    let savedRes;
    if (id) {
      savedRes = await apiFetch(`/api/calendar/${id}`, { method: "PUT", body: JSON.stringify(payload) });
    } else {
      savedRes = await apiFetch("/api/calendar", { method: "POST", body: JSON.stringify(payload) });
    }
    const conflicts = (savedRes && savedRes.event && savedRes.event.conflicts) || [];
    if (conflicts.length > 0) {
      showToast(`Saved event (overlaps with ${conflicts.map((c) => c.title).join(", ")})`);
    } else {
      showToast(id ? "Updated calendar event" : "Added calendar event");
    }
    document.getElementById("eventDialog").close();
    await loadDashboard();
  });

  const deleteDlg = document.getElementById("deleteEventDialog");
  deleteDlg.addEventListener("close", async () => {
    const choice = deleteDlg.returnValue;
    deleteDlg.returnValue = "";
    if (choice === "delete" && state.pendingDeleteEventId !== null) {
      await apiFetch(`/api/calendar/${state.pendingDeleteEventId}`, { method: "DELETE" });
      showToast("Removed calendar event");
      await loadDashboard();
    }
    state.pendingDeleteEventId = null;
  });

  document.getElementById("manageBtn").addEventListener("click", () => {
    renderManageLists(state.dashboard);
    document.getElementById("manageDialog").showModal();
  });
  document.getElementById("manageCloseBtn").addEventListener("click", () => document.getElementById("manageDialog").close());

  document.getElementById("contactForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    await apiFetch("/api/contacts", {
      method: "POST",
      body: JSON.stringify({
        name: document.getElementById("contactNameInput").value.trim(),
        platform: document.getElementById("contactPlatformInput").value,
        priority_tier: Number(document.getElementById("contactTierInput").value),
        role_note: document.getElementById("contactRoleInput").value.trim()
      })
    });
    e.target.reset();
    const updated = await loadDashboard();
    renderManageLists(updated);
    showToast("Saved VIP contact");
  });

  document.getElementById("projectForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const rawKw = document.getElementById("projectKeywordsInput").value;
    const rawLinked = document.getElementById("projectLinkedChatsInput").value;
    const ownerVal = document.getElementById("projectOwnerInput").value;
    await apiFetch("/api/projects", {
      method: "POST",
      body: JSON.stringify({
        name: document.getElementById("projectNameInput").value.trim(),
        keywords: rawKw.split(",").map((s) => s.trim()).filter(Boolean),
        linked_chats: rawLinked.split(",").map((s) => s.trim()).filter(Boolean),
        owner_contact_id: ownerVal ? Number(ownerVal) : null,
        stale_days_threshold: Number(document.getElementById("projectStaleDaysInput").value || 3)
      })
    });
    e.target.reset();
    const updated = await loadDashboard();
    renderManageLists(updated);
    showToast("Project added");
  });

  document.getElementById("demoModeToggle").addEventListener("change", async (e) => {
    await apiFetch("/api/settings", {
      method: "PUT",
      body: JSON.stringify({ demo_mode: e.target.checked })
    });
    const updated = await loadDashboard();
    renderManageLists(updated);
    showToast(e.target.checked ? "Switched to Demo Inbox" : "Switched to Live Beeper mode");
  });

  document.getElementById("saveSettingsBtn").addEventListener("click", async () => {
    const times = document.getElementById("scheduledTimesInput").value
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean);
    const tsUsers = document.getElementById("tailscaleUsersInput").value
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean);
    await apiFetch("/api/settings", {
      method: "PUT",
      body: JSON.stringify({
        demo_mode: document.getElementById("demoModeToggle").checked,
        scheduled_sync_enabled: document.getElementById("scheduledSyncToggle").checked,
        ignore_muted_groups: document.getElementById("ignoreMutedToggle").checked,
        download_beeper_media: document.getElementById("downloadMediaToggle").checked,
        telegram_mtproto_enabled: document.getElementById("telegramMtprotoToggle").checked,
        scheduled_sync_times: times,
        timezone: document.getElementById("timezoneInput").value.trim() || "Asia/Singapore",
        beeper_base_url: document.getElementById("beeperUrlInput").value.trim() || "http://127.0.0.1:23373",
        telegram_chat_id: document.getElementById("telegramChatIdInput").value.trim(),
        allowed_tailscale_users: tsUsers
      })
    });
    const updated = await loadDashboard();
    renderManageLists(updated);
    showToast("Saved runtime and connector settings");
  });

  document.getElementById("checkConnectorsBtn").addEventListener("click", async () => {
    const diag = await apiFetch("/api/doctor");
    document.getElementById("doctorOutput").textContent =
      `Beeper: ${diag.beeper.detail} | MTProto: ${diag.telegram_mtproto.label} | Calendar: ${diag.calendar.label} | AI: ${diag.ai_engine} | SQLite: ${diag.sqlite.journal_mode} (FTS5=${diag.sqlite.fts5_enabled}, ${diag.sqlite.archived_messages} msgs) | 24/7 scheduler: ${diag.scheduler_active}`;
  });

  document.getElementById("resetLiveBtn").addEventListener("click", async () => {
    if (!window.confirm("Clear all demo contacts, projects, follow-ups, and chats and switch cleanly to Live Beeper mode?")) {
      return;
    }
    const res = await apiFetch("/api/reset-live", { method: "POST" });
    state.selectedProjectId = null;
    renderAll(res.dashboard);
    renderManageLists(res.dashboard);
    showToast(res.detail || "Cleared demo data and switched to Live mode");
  });

  document.getElementById("checkinCloseBtn").addEventListener("click", () => document.getElementById("checkinDialog").close());
  document.getElementById("checkinDoneBtn").addEventListener("click", () => document.getElementById("checkinDialog").close());

  document.getElementById("openBeeperDraftBtn").addEventListener("click", async () => {
    const pid = document.getElementById("manualUpdateProjectId").value;
    const txt = document.getElementById("checkinDraftText").value.trim();
    const chatId = document.getElementById("checkinSuggestedChatId").value.trim();
    if (!pid || !txt) return;
    try {
      const res = await apiFetch(`/api/projects/${pid}/focus-draft`, {
        method: "POST",
        body: JSON.stringify({ chat_id: chatId || null, draft_text: txt })
      });
      showToast(res.detail || (res.ok ? "Opened draft in Beeper composer" : "Could not open draft in Beeper"));
    } catch (err) {
      showToast(err.message);
    }
  });

  document.getElementById("copyDraftBtn").addEventListener("click", async () => {
    const area = document.getElementById("checkinDraftText");
    const ok = await copyTextSafely(area.value, area);
    showToast(ok ? "Copied check-in draft to clipboard" : "Select and copy the draft text manually");
  });

  document.getElementById("manualUpdateForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const pid = document.getElementById("manualUpdateProjectId").value;
    const summary = document.getElementById("manualUpdateSummary").value.trim();
    if (!pid || !summary) return;
    await apiFetch(`/api/projects/${pid}/update`, {
      method: "POST",
      body: JSON.stringify({ summary, actor_name: "Manual update", source_platform: "manual" })
    });
    document.getElementById("checkinDialog").close();
    await loadDashboard();
    showToast("Project timeline updated");
  });

  document.getElementById("chatForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const input = document.getElementById("chatInput");
    const msg = input.value;
    input.value = "";
    await sendChatPrompt(msg);
  });
}

document.addEventListener("DOMContentLoaded", async () => {
  initEvents();
  try {
    await loadDashboard();
  } catch (err) {
    showToast(`Failed to load workspace: ${err.message}`);
  }
});
