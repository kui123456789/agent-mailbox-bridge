const pending = new Map();
const resumingThreads = new Set();
const expandedThreadIds = new Set();
let nextId = 1;
let refreshSeq = 0;
let initialized = false;
let onlyLocked = false;
let trustedOrigin = null;

const RPC_TIMEOUT_MS = 10000;

function rpc(method, params, timeoutMs = RPC_TIMEOUT_MS) {
  return new Promise((resolve, reject) => {
    const id = nextId++;
    const timer = setTimeout(() => {
      if (pending.has(id)) {
        pending.delete(id);
        reject(new Error(`RPC ${method} timed out`));
      }
    }, timeoutMs);
    pending.set(id, { resolve, reject, timer });
    try {
      // Sandboxed iframe without allow-same-origin runs on opaque origin 'null';
      // once host origin is observed during ui/initialize, pin targetOrigin to it when non-opaque.
      const target = trustedOrigin && trustedOrigin !== "null" ? trustedOrigin : "*";
      window.parent.postMessage({ jsonrpc: "2.0", id, method, params }, target);
    } catch (err) {
      clearTimeout(timer);
      pending.delete(id);
      reject(err);
    }
  });
}

function applyTheme(theme) {
  if (!theme || !theme.tokens) return;
  for (const [key, value] of Object.entries(theme.tokens)) {
    document.documentElement.style.setProperty(`--${key}`, value);
  }
}

window.addEventListener("message", (event) => {
  if (event.source !== window.parent) return;
  if (trustedOrigin !== null && event.origin !== trustedOrigin) return;
  const msg = event.data;
  if (!msg || msg.jsonrpc !== "2.0") return;

  if (trustedOrigin === null && typeof event.origin === "string" && event.origin.length > 0) {
    trustedOrigin = event.origin;
  }

  if (msg.method === "ui/themeChanged") {
    applyTheme(msg.params);
    return;
  }
  if (msg.method === "ui/visibilityChanged") {
    if (msg.params && msg.params.visible && initialized) {
      refresh();
    }
    return;
  }
  const entry = pending.get(msg.id);
  if (!entry) return;
  clearTimeout(entry.timer);
  pending.delete(msg.id);
  if (msg.error) {
    entry.reject(new Error(msg.error.message || "RPC failed"));
  } else {
    entry.resolve(msg.result);
  }
});

const metaEl = document.getElementById("meta");
const bannerEl = document.getElementById("status-banner");
const threadsEl = document.getElementById("threads");
const refreshBtn = document.getElementById("refresh-btn");
const filterLockedBtn = document.getElementById("filter-locked-btn");

function setBanner(text, retryCallback = null) {
  bannerEl.textContent = "";
  if (!text) return;
  const span = document.createElement("span");
  span.textContent = text;
  bannerEl.appendChild(span);
  if (retryCallback) {
    const retry = document.createElement("button");
    retry.type = "button";
    retry.className = "btn btn-link";
    retry.textContent = "重试";
    retry.addEventListener("click", retryCallback);
    bannerEl.appendChild(retry);
  }
}

function parseToolPayload(result) {
  const text = (result && Array.isArray(result.content) ? result.content : [])
    .map((c) => c.text || "")
    .join("\n")
    .trim();
  if (!text) {
    throw new Error("工具返回了空响应");
  }
  return JSON.parse(text);
}

function formatPolicyValue(val, unit = "") {
  if (val === undefined || val === null) return "未知";
  return `${val}${unit}`;
}

async function fetchExpandedMessages(threadIds, seq) {
  const resultMap = new Map();
  for (const tid of threadIds) {
    if (seq !== refreshSeq) return null;
    try {
      const res = await rpc("tools/call", {
        name: "bridge_get_thread_messages",
        arguments: { thread_id: tid, limit: 50 },
      });
      if (seq !== refreshSeq) return null;
      const data = parseToolPayload(res);
      if (!res.isError && Array.isArray(data.messages)) {
        resultMap.set(tid, data.messages);
      } else {
        expandedThreadIds.delete(tid);
      }
    } catch {
      expandedThreadIds.delete(tid);
    }
  }
  return resultMap;
}

async function toggleExpandThread(threadId) {
  expandedThreadIds.add(threadId);
  await refresh(threadId);
}

async function resumeThread(threadId, buttonEl) {
  if (resumingThreads.has(threadId)) return;
  resumingThreads.add(threadId);
  if (buttonEl) {
    buttonEl.disabled = true;
    buttonEl.textContent = "放行中...";
  }
  try {
    const confirmed = await rpc(
      "ui/confirm",
      {
        title: "放行受限协作线程",
        message: `确认已检查线程 ${threadId} 的进展，并重置该线程的自动轮次熔断计数？（全局 Claude 冷却保持不变）`,
        confirmLabel: "放行继续",
        danger: true,
      },
      60000
    );
    if (!confirmed || !confirmed.confirmed) return;

    const res = await rpc("tools/call", {
      name: "bridge_reset_thread_guard",
      arguments: { thread_id: threadId },
    });
    if (res.isError) {
      const payload = parseToolPayload(res);
      setBanner(payload.message || "放行失败，请检查状态。");
      rpc("ui/notify", { message: "放行失败，请检查状态。", tone: "error" }).catch(() => {});
    } else {
      setBanner(`线程 ${threadId} 已人工放行。`);
      rpc("ui/notify", { message: `线程 ${threadId} 已放行。`, tone: "info" }).catch(() => {});
    }
  } catch (err) {
    setBanner(`放行出错: ${err.message}`);
  } finally {
    resumingThreads.delete(threadId);
    await refresh(threadId);
  }
}

function renderMessageBox(m) {
  const box = document.createElement("div");
  box.className = "msg-item";

  const mMeta = document.createElement("div");
  mMeta.className = "msg-meta";
  mMeta.textContent = `${m.from} -> ${m.to} · [${m.type}] · ${m.status} · ${m.created_at}`;

  const mBody = document.createElement("p");
  mBody.className = "msg-body";
  mBody.textContent = m.body;

  box.appendChild(mMeta);
  box.appendChild(mBody);

  if (m.attachment_path) {
    const att = document.createElement("div");
    att.className = "msg-att";
    att.textContent = `附件引用: ${m.attachment_path}`;
    box.appendChild(att);
  } else if (m.attachment_revoked) {
    const att = document.createElement("div");
    att.className = "msg-att";
    att.textContent = "附件引用: [共享目录授权已撤销，路径已隐藏]";
    box.appendChild(att);
  }

  return box;
}

function renderThreads(data, expandedMap, focusThreadId = null) {
  const prevFocusInList =
    document.activeElement && threadsEl.contains(document.activeElement)
      ? document.activeElement.getAttribute("data-thread-id")
      : null;
  const targetFocusTid = focusThreadId || prevFocusInList;

  threadsEl.textContent = "";
  const list = Array.isArray(data.threads) ? data.threads : [];
  const totalCount = data.total_threads ?? list.length;
  const lockedTotal = data.locked_total ?? 0;
  metaEl.textContent =
    `显示 ${list.length}/${totalCount} 个线程（已熔断 ${lockedTotal}）｜ ` +
    `自动上限 ${formatPolicyValue(data.max_auto_turns)} 轮 ｜ ` +
    `Claude 冷却 ${formatPolicyValue(data.claude_cooldown_sec, "s")}`;

  if (list.length === 0) {
    const empty = document.createElement("div");
    empty.className = "empty";
    empty.textContent = onlyLocked
      ? "当前没有已熔断的线程。"
      : "暂无跨 Agent 协作消息。让 Claude、Codex 或反重力调用 bridge_send_message 即可开始。";
    threadsEl.appendChild(empty);
    return;
  }

  for (const t of list) {
    const card = document.createElement("article");
    card.className = "card";

    const head = document.createElement("div");
    head.className = "card-head";

    const title = document.createElement("div");
    title.className = "card-title";
    title.tabIndex = -1;
    title.setAttribute("data-thread-id", t.thread_id);
    title.textContent = `${t.subject} (${t.thread_id})`;

    const actions = document.createElement("div");
    actions.className = "card-actions";

    const badge = document.createElement("span");
    badge.className = t.locked ? "badge badge-locked" : "badge";
    badge.textContent = t.locked
      ? `已熔断 (${t.auto_turns}/${t.max_auto_turns})`
      : `轮次 ${t.auto_turns}/${t.max_auto_turns} · 未读 ${t.unread_count}`;
    actions.appendChild(badge);

    if (t.locked) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "btn btn-warn";
      btn.setAttribute("data-thread-id", t.thread_id);
      const isBusy = resumingThreads.has(t.thread_id);
      btn.disabled = isBusy;
      btn.textContent = isBusy ? "放行中..." : "人工放行";
      btn.addEventListener("click", () => {
        resumeThread(t.thread_id, btn);
      });
      actions.appendChild(btn);
    }

    head.appendChild(title);
    head.appendChild(actions);
    card.appendChild(head);

    const msgList = document.createElement("div");
    msgList.className = "msg-list";
    const expanded = expandedMap ? expandedMap.get(t.thread_id) : null;
    const messagesToRender = expanded || t.recent_messages || [];
    for (const m of messagesToRender) {
      msgList.appendChild(renderMessageBox(m));
    }
    card.appendChild(msgList);

    if (t.messages_truncated && !expanded) {
      const foot = document.createElement("div");
      foot.className = "card-foot";
      const hint = document.createElement("span");
      hint.textContent = `仅显示最近 ${messagesToRender.length} 条（共 ${t.total_messages} 条）`;
      const moreBtn = document.createElement("button");
      moreBtn.type = "button";
      moreBtn.className = "btn btn-link";
      moreBtn.setAttribute("data-thread-id", t.thread_id);
      moreBtn.textContent = "查看完整往返";
      moreBtn.addEventListener("click", () => {
        toggleExpandThread(t.thread_id);
      });
      foot.appendChild(hint);
      foot.appendChild(moreBtn);
      card.appendChild(foot);
    }

    threadsEl.appendChild(card);
  }

  if (targetFocusTid) {
    const escaped = CSS.escape ? CSS.escape(targetFocusTid) : targetFocusTid;
    const focusEl =
      threadsEl.querySelector(`button[data-thread-id="${escaped}"]:not(:disabled)`) ||
      threadsEl.querySelector(`.card-title[data-thread-id="${escaped}"]`);
    if (focusEl) focusEl.focus();
  }
}

async function refresh(focusThreadId = null) {
  const seq = ++refreshSeq;
  try {
    const res = await rpc("tools/call", {
      name: "bridge_list_threads",
      arguments: { limit: 30, only_locked: onlyLocked },
    });
    if (seq !== refreshSeq) return;
    const data = parseToolPayload(res);
    if (res.isError || !Array.isArray(data.threads)) {
      setBanner((data && data.message) || "读取信箱失败：返回格式无效");
      return;
    }
    const visibleIds = new Set(data.threads.map((t) => t.thread_id));
    const toFetch = [...expandedThreadIds].filter((id) => visibleIds.has(id));
    const expandedMap = toFetch.length > 0 ? await fetchExpandedMessages(toFetch, seq) : new Map();
    if (seq !== refreshSeq || expandedMap === null) return;
    renderThreads(data, expandedMap, focusThreadId);
  } catch (err) {
    if (seq !== refreshSeq) return;
    setBanner(`读取信箱失败: ${err.message}`);
  }
}

async function boot() {
  setBanner("");
  metaEl.textContent = "正在连接 Cage 宿主信箱...";
  try {
    const init = await rpc("ui/initialize", { protocolVersion: 1 });
    if (!init || typeof init !== "object") {
      throw new Error("无效的初始化响应");
    }
    initialized = true;
    applyTheme(init.theme);
    await refresh();
  } catch (err) {
    metaEl.textContent = "初始化未完成";
    setBanner(`初始化失败: ${err.message}`, () => {
      boot();
    });
  }
}

refreshBtn.addEventListener("click", () => {
  if (!initialized) {
    boot();
  } else {
    refresh();
  }
});

filterLockedBtn.addEventListener("click", () => {
  onlyLocked = !onlyLocked;
  filterLockedBtn.setAttribute("aria-pressed", String(onlyLocked));
  filterLockedBtn.classList.toggle("active", onlyLocked);
  if (initialized) refresh();
});

boot();
