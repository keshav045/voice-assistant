/**
 * Nexus Personal Voice Assistant - Web Client
 * Features:
 * - Persistent left sidebar with search history per user
 * - Bottom-left user login & signup profile controls
 * - Live cricket scores, web search, calculator, Python runner, and reasoning
 * - Voice Speech Recognition & Spoken TTS output
 */

let audioOutputEnabled = true;
let currentAuthTab = "login";
let requiresAuth = false;
let authToken = localStorage.getItem("nexus_auth_token") || "";
let currentUser = null;
let currentSessionId = newChatId();
let chatViewVersion = 0;
let mobileSidebarOpen = false;
let currentAudio = null;
let audioRequestVersion = 0;
let isSpeaking = false;

// --- Initialization ---
document.addEventListener("DOMContentLoaded", async () => {
  checkLiveKitStatus();
  initRealtimeStream();
  await checkAuthStatus();
  loadHistory();
  checkGmailStatus();
});

// --- Real-Time SSE Updates & Telemetry ---
let realtimeEventSource = null;

function initRealtimeStream() {
  if (typeof EventSource === "undefined") return;
  if (realtimeEventSource) {
    try { realtimeEventSource.close(); } catch (e) {}
  }

  realtimeEventSource = new EventSource("/api/updates/stream");
  realtimeEventSource.addEventListener("connected", (ev) => {
    try {
      const payload = JSON.parse(ev.data);
      const latLabel = document.getElementById("turn-latency-label");
      if (latLabel && payload.model) {
        latLabel.innerText = `Model: ${payload.model} • Live Stream Connected`;
      }
      if (Array.isArray(payload.recent_updates)) {
        for (const item of payload.recent_updates) {
          handleRealtimeUpdateEvent(item);
        }
      }
    } catch (e) {}
  });

  realtimeEventSource.addEventListener("update", (ev) => {
    try {
      const item = JSON.parse(ev.data);
      handleRealtimeUpdateEvent(item);
    } catch (e) {}
  });
}

const _seenNewsUpdateKeys = new Set();
let _lastAssistantSpokenAt = 0;
let _lastUserBubble = { text: "", at: 0 };
let _chatRequestInFlight = false;
let _activeStatusStage = "";
let _activeStatusDetail = "";

async function fetchJsonWithRetry(url, fetchOptions = {}, retryOptions = {}) {
  const canRetry = ["GET", "HEAD"].includes((fetchOptions.method || "GET").toUpperCase());
  const maxRetries = canRetry ? (retryOptions.maxRetries ?? 2) : 0;
  const retryDelayMs = retryOptions.retryDelayMs || 2500;
  const onRetry = typeof retryOptions.onRetry === "function" ? retryOptions.onRetry : null;

  for (let attempt = 0; attempt <= maxRetries; attempt++) {
    const res = await fetch(url, fetchOptions);
    const contentType = (res.headers.get("content-type") || "").toLowerCase();
    const rawText = await res.text();
    const trimmed = (rawText || "").trim();
    const looksHtml = trimmed.startsWith("<") || contentType.includes("text/html");
    const transientStatus = [502, 503, 504].includes(res.status);

    if ((transientStatus || looksHtml) && attempt < maxRetries) {
      if (onRetry) onRetry(attempt + 1, maxRetries, res.status);
      await new Promise(resolve => setTimeout(resolve, retryDelayMs));
      continue;
    }

    if (looksHtml || !trimmed) {
      throw new Error(
        `Server is waking up or restarting (HTTP ${res.status || "unavailable"}). Please wait a few seconds and try again.`
      );
    }

    let parsed;
    try {
      parsed = JSON.parse(rawText);
    } catch (jsonErr) {
      throw new Error(`Invalid server response (HTTP ${res.status}): ${trimmed.slice(0, 80)}`);
    }

    if (res.status === 401 && requiresAuth && !url.startsWith("/api/auth/")) {
      if (authToken) await checkAuthStatus();
      if (!authToken) openAuthModal("login");
    }
    if (!res.ok) {
      throw new Error(parsed?.detail || parsed?.error || parsed?.message || `Server returned HTTP ${res.status}`);
    }
    return parsed;
  }
}

function stripClientModelMarkup(text) {
  if (!text) return "";
  let s = String(text);
  s = s.replace(/<think>[\s\S]*?(?:<\/think>|$)/gi, " ");
  s = s.replace(/<tool_call>[\s\S]*?(?:<\/tool_call>|$)/gi, " ");
  s = s.replace(/<function=[^>]*>[\s\S]*?(?:<\/function>|$)/gi, " ");
  s = s.replace(/<\/?(?:tool_call|function|parameter|think)[^>]*>/gi, " ");
  s = s.replace(/\btool_call\s+function=[a-zA-Z0-9_]+\b[\s\S]*?(?:\/tool_call|$)/gi, " ");
  return s.replace(/\s+/g, " ").trim();
}

function keepStatusBubbleAtBottom() {
  const container = document.getElementById("chat-messages");
  const statusEl = document.getElementById("realtime-status-bubble");
  if (container && statusEl && statusEl.parentElement === container) {
    container.appendChild(statusEl);
    container.scrollTop = container.scrollHeight;
  }
}

function clearRealtimeStatusBubble() {
  _activeStatusStage = "";
  _activeStatusDetail = "";
  const statusEl = document.getElementById("realtime-status-bubble");
  if (statusEl) statusEl.remove();
}

function upsertRealtimeStatusBubble(stage, detail = "") {
  const container = document.getElementById("chat-messages");
  if (!container) return null;

  const normStage = String(stage || "").toLowerCase().trim();
  const stageOrder = ["thinking", "retrieving", "generating", "speaking"];
  if (!stageOrder.includes(normStage)) {
    if (normStage === "listening" || normStage === "idle" || normStage === "") {
      clearRealtimeStatusBubble();
    }
    return null;
  }

  const defaultDetails = {
    thinking: "Thinking about your request...",
    retrieving: "Retrieving live information...",
    generating: "Generating answer...",
    speaking: "Speaking response...",
  };
  const stageTitles = {
    thinking: "Thinking",
    retrieving: "Retrieving",
    generating: "Generating Answer",
    speaking: "Speaking",
  };
  const stepLabels = [
    ["thinking", "Thinking"],
    ["retrieving", "Retrieving"],
    ["generating", "Generating"],
    ["speaking", "Speaking"],
  ];

  const effDetail = (detail || "").trim() || defaultDetails[normStage] || "Processing...";
  if (_activeStatusStage === normStage && _activeStatusDetail === effDetail && document.getElementById("realtime-status-bubble")) {
    keepStatusBubbleAtBottom();
    return "realtime-status-bubble";
  }
  _activeStatusStage = normStage;
  _activeStatusDetail = effDetail;

  const activeIdx = stageOrder.indexOf(normStage);
  const stepsHtml = stepLabels.map(([key, label], idx) => {
    const isCurrent = idx === activeIdx;
    const isDone = idx < activeIdx;
    const pillCls = isCurrent
      ? "bg-primary text-white shadow-xs font-semibold"
      : isDone
        ? "bg-emerald-100 text-emerald-800 border border-emerald-200 font-medium"
        : "bg-surface-container text-on-surface-variant/70";
    return `<span class="px-2 py-0.5 rounded-full text-[10px] transition-all ${pillCls}">${escapeHtml(label)}</span>`;
  }).join(`<span class="text-on-surface-variant/40 text-[10px] select-none">&rsaquo;</span>`);

  const iconHtml = normStage === "speaking"
    ? `<div class="waveform-active flex items-center gap-0.5 h-4 shrink-0" aria-hidden="true">
         <span class="w-0.5 h-2 rounded-full bg-primary"></span>
         <span class="w-0.5 h-3 rounded-full bg-primary"></span>
         <span class="w-0.5 h-4 rounded-full bg-primary"></span>
         <span class="w-0.5 h-2.5 rounded-full bg-primary"></span>
       </div>`
    : `<span class="relative flex h-2.5 w-2.5 shrink-0">
         <span class="animate-ping absolute inline-flex h-full w-full rounded-full bg-primary opacity-60"></span>
         <span class="relative inline-flex rounded-full h-2.5 w-2.5 bg-primary"></span>
       </span>`;

  let bubble = document.getElementById("realtime-status-bubble");
  if (!bubble) {
    bubble = document.createElement("div");
    bubble.id = "realtime-status-bubble";
    bubble.className = "flex items-start gap-3 max-w-[85%] self-start";
    container.appendChild(bubble);
  }

  bubble.innerHTML = `
    <div class="w-8 h-8 rounded-full bg-primary/15 border border-primary/25 flex items-center justify-center text-primary text-xs font-bold shrink-0 mt-0.5">
      AI
    </div>
    <div class="flex flex-col gap-2 px-4 py-3 rounded-2xl rounded-tl-sm bg-surface-container-low border border-surface-container shadow-xs min-w-[240px]">
      <div class="flex items-center gap-2">
        ${iconHtml}
        <span class="text-xs font-bold text-on-surface">${escapeHtml(stageTitles[normStage] || "Processing")}</span>
      </div>
      <div class="text-xs text-on-surface-variant">${escapeHtml(effDetail)}</div>
      <div class="flex flex-wrap items-center gap-1 pt-0.5">${stepsHtml}</div>
      <div class="h-1 w-full rounded-full nexus-stage-bar"></div>
    </div>
  `;
  container.appendChild(bubble);
  container.scrollTop = container.scrollHeight;
  return "realtime-status-bubble";
}

function handleRealtimeUpdateEvent(eventObj) {
  if (!eventObj || !eventObj.type) return;
  const data = eventObj.data || {};
  if (eventObj.type === "METRICS_UPDATE") {
    updateLiveKitMetricsUI(data);
  } else if (eventObj.type === "AGENT_STATE") {
    updateRealtimeAgentState(data.state, data.detail || "");
  } else if (eventObj.type === "NEWS_UPDATE") {
    const items = Array.isArray(data.news_items) ? data.news_items : [];
    const dedupKey = `${String(data.topic || "top").toLowerCase().trim()}::${items.length}`;
    const recentlyRendered = (Date.now() - _lastAssistantSpokenAt) < 15000;
    const voiceOrChatActive = Boolean(livekitRoom || _chatRequestInFlight);
    if (items.length > 0 && !_seenNewsUpdateKeys.has(dedupKey) && !recentlyRendered && !voiceOrChatActive) {
      _seenNewsUpdateKeys.add(dedupKey);
      if (data.spoken) {
        appendAssistantBubble(data.spoken, [{ tool: "web_search", args: { query: data.topic || "Live" }, result: data }]);
      }
    }
  } else if (eventObj.type === "ESCALATION_EVENT") {
    appendAssistantBubble(
      data.status === "ticket_logged"
        ? `Escalation ticket logged (${data.priority || "high"}): ${data.summary || ""}`
        : `Escalation active: ${data.reason || "Transferred to specialist."}`,
      [{ tool: "escalation", result: data }]
    );
  }
}

function updateRealtimeAgentState(state, detail = "") {
  const pill = document.getElementById("realtime-agent-pill");
  if (!state) return;
  const labels = {
    listening: ["Listening", "bg-emerald-100 text-emerald-800 border-emerald-200"],
    thinking: ["Thinking...", "bg-amber-100 text-amber-800 border-amber-200"],
    retrieving: ["Retrieving...", "bg-indigo-100 text-indigo-800 border-indigo-200"],
    generating: ["Generating...", "bg-violet-100 text-violet-800 border-violet-200"],
    speaking: ["Speaking...", "bg-primary/15 text-primary border-primary/30"],
    initializing: ["Starting", "bg-surface-container text-on-surface-variant border-surface-container"],
    news_anchor: ["News Anchor", "bg-rose-100 text-rose-800 border-rose-200"],
  };
  const key = String(state).toLowerCase();
  const [text, cls] = labels[key] || [String(state), "bg-surface-container-low text-on-surface-variant border-surface-container"];
  if (pill) {
    pill.innerText = text;
    pill.className = `text-[10px] px-2 py-0.5 rounded-full font-semibold border ${cls}`;
  }
  if (key === "thinking" || key === "retrieving" || key === "generating" || key === "speaking") {
    upsertRealtimeStatusBubble(key, detail);
  } else if (key === "listening" || key === "idle") {
    clearRealtimeStatusBubble();
  }
}

function updateLiveKitMetricsUI(data) {
  const rttEl = document.getElementById("livekit-rtt");
  const latLabel = document.getElementById("turn-latency-label");
  if (rttEl && typeof data.turn_latency_ms === "number" && data.turn_latency_ms > 0) {
    rttEl.innerText = `${data.turn_latency_ms}ms`;
  }
  if (latLabel && typeof data.turn_latency_ms === "number" && data.turn_latency_ms > 0) {
    const sttPart = typeof data.stt_ms === "number" && data.stt_ms > 0 ? `STT ${data.stt_ms}ms • ` : "";
    latLabel.innerText = `Voice Turn: ${data.turn_latency_ms}ms (EOU ${data.eou_ms || 0}ms • ${sttPart}LLM ${data.llm_ttft_ms || 0}ms • TTS ${data.tts_ttfb_ms || 0}ms)`;
  }
}

// --- User Authentication ---
async function checkAuthStatus() {
  const token = authToken || localStorage.getItem("nexus_auth_token") || "";
  try {
    const res = await fetch("/api/auth/me", {
      headers: token ? { "Authorization": `Bearer ${token}` } : {}
    });
    const data = await res.json();
    if (token !== authToken) return;
    if (data.authenticated && data.user) {
      currentUser = data.user;
      if (data.token) {
        authToken = data.token;
        localStorage.setItem("nexus_auth_token", authToken);
      }
      updateAuthUI(currentUser, data.google_connected, data.google_email);
    } else {
      localStorage.removeItem("nexus_auth_token");
      authToken = "";
      currentUser = null;
      updateAuthUI(null);
    }
  } catch (err) {
    console.warn("Could not verify auth:", err);
    updateAuthUI(null);
  }
}

function updateAuthUI(user, googleConnected = false, googleEmail = "") {
  const loggedOutCard = document.getElementById("sidebar-auth-logged-out");
  const loggedInCard = document.getElementById("sidebar-auth-logged-in");
  const displayName = document.getElementById("user-display-name");
  const displayEmail = document.getElementById("user-display-email");
  const avatarInitial = document.getElementById("user-avatar-initial");
  const googleBadge = document.getElementById("user-google-badge");
  const connectGmailBtn = document.getElementById("connect-gmail-btn");

  if (user) {
    if (loggedOutCard) loggedOutCard.classList.add("hidden");
    if (loggedInCard) loggedInCard.classList.remove("hidden");
    const nameStr = user.username || (googleEmail ? googleEmail.split("@")[0] : "User");
    if (displayName) displayName.innerText = nameStr;
    if (displayEmail) displayEmail.innerText = googleEmail || user.email || "Gmail not linked yet";
    if (avatarInitial) avatarInitial.innerText = (nameStr || "U")[0].toUpperCase();
    const isGoogleLinked = Boolean(googleConnected || googleEmail);
    if (googleBadge) {
      googleBadge.classList.toggle("hidden", !isGoogleLinked);
    }
    if (connectGmailBtn) {
      connectGmailBtn.classList.toggle("hidden", isGoogleLinked);
    }
  } else {
    if (loggedOutCard) loggedOutCard.classList.remove("hidden");
    if (loggedInCard) loggedInCard.classList.add("hidden");
  }
}

function openAuthModal(tab = "login") {
  const modal = document.getElementById("auth-modal");
  if (!modal) return;
  modal.classList.remove("hidden");
  switchAuthTab(tab);
  hideAuthError();
  // Focus username input
  setTimeout(() => {
    const uInput = document.getElementById("auth-username");
    if (uInput) uInput.focus();
  }, 100);
}

function closeAuthModal() {
  const modal = document.getElementById("auth-modal");
  if (modal) modal.classList.add("hidden");
  hideAuthError();
}

function switchAuthTab(tab) {
  currentAuthTab = tab;
  const password = document.getElementById("auth-password");
  if (password) {
    password.minLength = tab === "signup" ? (requiresAuth ? 12 : 6) : 1;
    password.placeholder = tab === "signup" ? "At least " + password.minLength + " characters" : "Password";
  }
  const loginTab = document.getElementById("tab-login-btn");
  const signupTab = document.getElementById("tab-signup-btn");
  const title = document.getElementById("auth-modal-title");
  const submitBtn = document.getElementById("auth-submit-btn");
  const emailGroup = document.getElementById("email-field-group");

  hideAuthError();

  if (tab === "signup") {
    if (signupTab) signupTab.className = "flex-1 py-1.5 rounded-lg text-xs font-semibold transition-all bg-surface-container-lowest text-on-surface shadow-xs";
    if (loginTab) loginTab.className = "flex-1 py-1.5 rounded-lg text-xs font-semibold transition-all text-on-surface-variant hover:text-on-surface";
    if (title) title.innerText = "Create Nexus Account";
    if (submitBtn) submitBtn.innerText = "Create Account";
    if (emailGroup) emailGroup.classList.remove("hidden");
  } else {
    if (loginTab) loginTab.className = "flex-1 py-1.5 rounded-lg text-xs font-semibold transition-all bg-surface-container-lowest text-on-surface shadow-xs";
    if (signupTab) signupTab.className = "flex-1 py-1.5 rounded-lg text-xs font-semibold transition-all text-on-surface-variant hover:text-on-surface";
    if (title) title.innerText = "Sign In to Nexus";
    if (submitBtn) submitBtn.innerText = "Sign In";
    if (emailGroup) emailGroup.classList.add("hidden");
  }
}

function showAuthError(msg) {
  const errBox = document.getElementById("auth-error-box");
  if (errBox) {
    errBox.innerText = msg;
    errBox.classList.remove("hidden");
  }
}

function hideAuthError() {
  const errBox = document.getElementById("auth-error-box");
  if (errBox) errBox.classList.add("hidden");
}

async function handleAuthSubmit(event) {
  event.preventDefault();
  const username = document.getElementById("auth-username").value.trim();
  const password = document.getElementById("auth-password").value;
  const email = document.getElementById("auth-email").value.trim();

  const url = currentAuthTab === "signup" ? "/api/auth/signup" : "/api/auth/login";
  const payload = { username, password };
  if (currentAuthTab === "signup" && email) payload.email = email;

  try {
    const res = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    });
    const data = await res.json();

    if (!res.ok || !data.success) {
      showAuthError(data.detail || "Authentication failed. Please check your credentials.");
      return;
    }

    // Success
    authToken = data.token;
    currentUser = data.user;
    localStorage.setItem("nexus_auth_token", authToken);
    updateAuthUI(currentUser);
    closeAuthModal();

    // Reload search history for this newly signed-in user
    startNewChat();

  } catch (err) {
    showAuthError("Network error. Please try again.");
  }
}

async function logoutUser() {
  try {
    if (authToken) {
      await fetch("/api/auth/logout", {
        method: "POST",
        headers: { "Authorization": `Bearer ${authToken}` }
      });
    }
  } catch (e) {
    // Continue
  }
  authToken = "";
  currentUser = null;
  localStorage.removeItem("nexus_auth_token");
  updateAuthUI(null);
  startNewChat();
}

// --- History Management (Left Sidebar: Grouped by Conversation Session) ---
async function loadHistory() {
  const token = authToken;
  try {
    const headers = {};
    if (token) headers["Authorization"] = `Bearer ${token}`;
    const res = await fetch("/api/history", { headers });
    const data = await res.json();
    if (token === authToken && data.success) {
      const sessions = data.sessions || [];
      renderHistory(sessions);
      updateHistoryCountBadge(sessions.length);
    }
  } catch (e) {
    console.warn("Could not load history:", e);
  }
}

function updateHistoryCountBadge(count) {
  const badge = document.getElementById("history-count-badge");
  if (!badge) return;
  badge.innerText = count > 99 ? "99+" : count;
}

function renderHistory(sessions) {
  const container = document.getElementById("history-items-container");
  if (!container) return;

  if (sessions.length === 0) {
    container.innerHTML = `
      <div class="flex flex-col items-center justify-center py-12 text-center text-on-surface-variant">
        <span class="material-symbols-outlined text-[36px] text-surface-container-high mb-2">history_toggle_off</span>
        <p class="text-xs font-semibold">No chat history yet</p>
        <p class="text-[11px] text-on-surface-variant/70 mt-1 max-w-[200px]">
          Ask questions or speak to see your conversations saved here.
        </p>
      </div>
    `;
    return;
  }

  container.innerHTML = sessions.map(session => {
    const timeAgo = formatTimeAgo(session.last_active);
    const isActive = session.session_id === currentSessionId;
    const msgCount = session.turn_count || 1;
    const countLabel = msgCount === 1 ? "1 message" : `${msgCount} messages`;

    const activeClasses = isActive
      ? "bg-primary/10 border-primary shadow-xs ring-1 ring-primary/20"
      : "bg-surface-container-low/70 hover:bg-surface-container-low border-surface-container hover:border-surface-container-high";

    return `
      <div class="group relative flex items-center justify-between p-2.5 rounded-xl border transition-all cursor-pointer ${activeClasses}" data-session-id="${escapeHtml(session.session_id)}">
        <div class="flex items-start gap-2.5 min-w-0 flex-1 pr-1">
          <span class="material-symbols-outlined text-primary text-[18px] shrink-0 mt-0.5">chat_bubble_outline</span>
          <div class="flex flex-col min-w-0 flex-1">
            <span class="text-xs font-semibold text-on-surface truncate group-hover:text-primary transition-colors">
              ${escapeHtml(session.title)}
            </span>
            <div class="flex items-center gap-1.5 text-[10px] text-on-surface-variant/70 mt-0.5">
              <span>${countLabel}</span>
              <span>•</span>
              <span>${timeAgo}</span>
            </div>
          </div>
        </div>

        <button class="opacity-0 group-hover:opacity-100 p-1 text-on-surface-variant hover:text-red-600 rounded-lg hover:bg-red-50 transition-all shrink-0" title="Delete conversation">
          <span class="material-symbols-outlined text-[15px]">delete</span>
        </button>
      </div>
    `;
  }).join("");
  container.querySelectorAll("[data-session-id]").forEach(row => {
    const id = row.dataset.sessionId;
    row.addEventListener("click", () => openChatSession(id));
    row.querySelector("button").addEventListener("click", event => deleteChatSession(id, event));
  });
}

async function openChatSession(sessionId) {
  if (sessionId === currentSessionId && document.getElementById("chat-messages").children.length > 1) {
    // Already in this session
    if (window.innerWidth < 768 && mobileSidebarOpen) {
      toggleMobileSidebar();
    }
    return;
  }

  const version = setChatSession(sessionId);
  const container = document.getElementById("chat-messages");
  if (container) container.innerHTML = "";

  try {
    const headers = {};
    if (authToken) headers["Authorization"] = `Bearer ${authToken}`;
    const data = await fetchJsonWithRetry(`/api/history/${encodeURIComponent(sessionId)}`, { headers });
    if (version !== chatViewVersion) return;

    if (container && data.success && data.turns) {
      container.innerHTML = "";
      if (data.turns.length === 0) {
        container.innerHTML = `
          <div class="flex items-start gap-3 max-w-[85%] self-start">
            <div class="w-8 h-8 rounded-full bg-primary flex items-center justify-center text-white text-xs font-bold shrink-0 mt-0.5 shadow-sm">
              AI
            </div>
            <div class="flex flex-col gap-1">
              <span class="text-[10px] text-on-surface-variant font-medium">Nexus Assistant</span>
              <div class="px-4 py-3 rounded-2xl rounded-tl-sm bg-surface-container-low text-on-surface text-sm leading-relaxed shadow-sm">
                Conversation loaded. Ask a question or use mic to continue!
              </div>
            </div>
          </div>
        `;
      } else {
        data.turns.forEach(turn => {
          appendUserBubble(turn.user_message);
          appendAssistantBubble(turn.spoken_reply, turn.tool_calls);
        });
      }
      container.scrollTop = container.scrollHeight;
    }
  } catch (err) {
    console.warn("Could not load session turns:", err);
  }

  loadHistory();

  if (window.innerWidth < 768 && mobileSidebarOpen) {
    toggleMobileSidebar();
  }
}

async function deleteChatSession(sessionId, event) {
  if (event) event.stopPropagation();
  if (!confirm("Are you sure you want to delete this conversation?")) return;

  try {
    const headers = {};
    if (authToken) headers["Authorization"] = `Bearer ${authToken}`;
    await fetchJsonWithRetry(`/api/history/${encodeURIComponent(sessionId)}`, { method: "DELETE", headers });

    if (sessionId === currentSessionId) {
      startNewChat();
    }
    loadHistory();
  } catch (e) {
    console.warn("Error deleting chat session:", e);
  }
}

async function clearHistory() {
  if (!confirm("Are you sure you want to clear all conversations?")) return;
  try {
    const headers = {};
    if (authToken) headers["Authorization"] = `Bearer ${authToken}`;
    await fetchJsonWithRetry("/api/history", { method: "DELETE", headers });
    startNewChat();
    loadHistory();
  } catch (e) {
    console.warn("Error clearing history:", e);
  }
}

function newChatId() {
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  return "web-" + Array.from(bytes, byte => byte.toString(16).padStart(2, "0")).join("");
}

function setChatSession(sessionId) {
  chatViewVersion++;
  cancelRecording();
  _chatRequestInFlight = false;
  _lastUserBubble = { text: "", at: 0 };
  stopSpeaking();
  if (livekitRoom || isLiveKitConnecting) disconnectLiveKit();
  currentSessionId = sessionId;
  return chatViewVersion;
}

function startNewChat() {
  setChatSession(newChatId());
  const container = document.getElementById("chat-messages");
  if (container) {
    container.innerHTML = `
      <div class="flex items-start gap-3 max-w-[85%] self-start">
        <div class="w-8 h-8 rounded-full bg-primary flex items-center justify-center text-white text-xs font-bold shrink-0 mt-0.5 shadow-sm">
          AI
        </div>
        <div class="flex flex-col gap-1">
          <span class="text-[10px] text-on-surface-variant font-medium">Nexus Assistant</span>
          <div class="px-4 py-3 rounded-2xl rounded-tl-sm bg-surface-container-low text-on-surface text-sm leading-relaxed shadow-sm">
            Started a new chat session! You can type your request or click the mic button below to talk.
          </div>
        </div>
      </div>
    `;
  }
  const input = document.getElementById("chat-input");
  if (input) {
    input.value = "";
    input.focus();
  }
  loadHistory();
  if (window.innerWidth < 768 && mobileSidebarOpen) {
    toggleMobileSidebar();
  }
}

function toggleMobileSidebar() {
  const sidebar = document.getElementById("sidebar");
  const backdrop = document.getElementById("sidebar-backdrop");
  if (!sidebar) return;

  mobileSidebarOpen = !mobileSidebarOpen;
  if (mobileSidebarOpen) {
    sidebar.classList.remove("-translate-x-full");
    if (backdrop) backdrop.classList.remove("hidden");
  } else {
    sidebar.classList.add("-translate-x-full");
    if (backdrop) backdrop.classList.add("hidden");
  }
}

function quickFill(text) {
  const input = document.getElementById("chat-input");
  if (input) {
    input.value = text;
    input.focus();
  }
}

function formatTimeAgo(isoStr) {
  if (!isoStr) return "";
  try {
    const date = new Date(isoStr);
    const now = new Date();
    const diffSec = Math.floor((now - date) / 1000);
    if (diffSec < 60) return "Just now";
    if (diffSec < 3600) return `${Math.floor(diffSec / 60)}m ago`;
    if (diffSec < 86400) return `${Math.floor(diffSec / 3600)}h ago`;
    return date.toLocaleDateString(undefined, { month: "short", day: "numeric" });
  } catch (e) {
    return "";
  }
}

function escapeJs(str) {
  if (!str) return "";
  return String(str).replace(/'/g, "\\'").replace(/"/g, '\\"');
}

// --- Voice controls ---
let localVoice = false;
let recording = null;

function toggleMicrophone() {
  if (!localVoice) return toggleLiveKitConnection();
  if (recording?.recorder?.state === "recording") return recording.recorder.stop();
  if (!recording && !_chatRequestInFlight) recordLocalTurn();
}

function cancelRecording() {
  const turn = recording;
  if (!turn) return;
  recording = null;
  clearTimeout(turn.timer);
  turn.controller.abort();
  if (turn.recorder?.state === "recording") turn.recorder.stop();
  turn.stream?.getTracks().forEach(track => track.stop());
  updateMicUI("idle");
}

async function recordLocalTurn() {
  stopSpeaking();
  const turn = { controller: new AbortController() };
  recording = turn;
  updateMicUI("connecting");
  try {
    const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    if (recording !== turn) {
      stream.getTracks().forEach(track => track.stop());
      return;
    }
    turn.stream = stream;
    const recorder = turn.recorder = new MediaRecorder(stream);
    const chunks = [];
    recorder.ondataavailable = event => chunks.push(event.data);
    await new Promise((resolve, reject) => {
      recorder.onstop = resolve;
      recorder.onerror = () => reject(new Error("Recording failed."));
      recorder.start();
      updateMicUI("connected");
      turn.timer = setTimeout(() => {
        if (recorder.state === "recording") recorder.stop();
      }, 30000);
    });
    if (recording !== turn) return;
    stream.getTracks().forEach(track => track.stop());
    updateMicUI("connecting");
    const form = new FormData();
    form.append("file", new Blob(chunks, { type: recorder.mimeType }), "voice");
    const result = await fetchJsonWithRetry("/api/stt", {
      headers: authToken ? { Authorization: "Bearer " + authToken } : {},
      method: "POST", body: form, signal: turn.controller.signal
    });
    if (recording !== turn) return;
    if (!result.success || !result.text?.trim()) throw new Error(result.error || "No speech detected.");
    cancelRecording();
    submitChatTurn(result.text);
  } catch (error) {
    if (recording !== turn) return;
    cancelRecording();
    document.getElementById("voice-hint").textContent = turn.stream
      ? error.message : "Allow microphone access in a browser that supports recording.";
  }
}

function updateMicUI(state) {
  // state: "idle" | "connecting" | "connected"
  const micBtn = document.getElementById("mic-btn");
  const micIcon = document.getElementById("mic-icon");
  const chatInput = document.getElementById("chat-input");

  if (!micBtn) return;

  if (state === "connected") {
    micBtn.className = "w-10 h-10 rounded-xl bg-emerald-600 hover:bg-emerald-700 text-white flex items-center justify-center transition-all shadow-md animate-pulse shrink-0";
    if (micIcon) {
      micIcon.innerText = "mic";
      micIcon.className = "material-symbols-outlined text-[20px] text-white";
    }
    micBtn.title = "Disconnect LiveKit Voice Stream";
    if (chatInput) chatInput.placeholder = "LiveKit Voice active... Speak now";
  } else if (state === "connecting") {
    micBtn.className = "w-10 h-10 rounded-xl bg-amber-500 text-white flex items-center justify-center transition-all shadow-md animate-spin shrink-0";
    if (micIcon) {
      micIcon.innerText = "sync";
      micIcon.className = "material-symbols-outlined text-[20px] text-white";
    }
    micBtn.title = "Connecting LiveKit...";
    if (chatInput) chatInput.placeholder = "Connecting LiveKit WebRTC...";
  } else {
    micBtn.className = "w-10 h-10 rounded-xl bg-surface-container-low hover:bg-surface-container text-on-surface flex items-center justify-center transition-all shrink-0 border border-surface-container/60";
    if (micIcon) {
      micIcon.innerText = "mic";
      micIcon.className = "material-symbols-outlined text-[20px] text-primary";
    }
    micBtn.title = "Connect LiveKit Voice Stream";
    if (chatInput) chatInput.placeholder = "Ask anything or speak with LiveKit...";
  }
  if (localVoice) {
    const active = state === "connected";
    const busy = state === "connecting";
    const label = active ? "Stop and send" : busy ? "Processing voice…" : "Record voice";
    micBtn.title = label;
    micBtn.setAttribute("aria-label", label);
    micBtn.setAttribute("aria-pressed", String(active));
    document.getElementById("livekit-connect-btn-label").textContent = label;
    document.getElementById("livekit-status-pill").textContent = active ? "Listening" : busy ? "Processing…" : "Ready";
    if (micIcon && active) micIcon.innerText = "stop";
    document.getElementById("voice-hint").textContent = active
      ? "Listening. Click to send or press Escape to cancel. Stops after 30 seconds."
      : busy ? "Press Escape to cancel." : "Click the mic to record, then click again to send.";
    if (chatInput) chatInput.placeholder = active ? "Listening…" : "Ask anything or record a message…";
  }
}

// --- Audio Spoken Output Toggle ---
function toggleAudioOutput() {
  audioOutputEnabled = !audioOutputEnabled;
  if (!audioOutputEnabled) {
    stopSpeaking();
  }
  document.querySelectorAll('audio[id^="audio-"]').forEach((el) => {
    el.muted = !audioOutputEnabled;
  });
  const label = document.getElementById("audio-toggle-label");
  const icon = document.getElementById("audio-toggle-icon");
  if (label) label.innerText = audioOutputEnabled ? "Voice: ON" : "Voice: OFF";
  if (icon) icon.innerText = audioOutputEnabled ? "volume_up" : "volume_off";
}

// --- Chat Input & Execution ---
function handleChatInput(event) {
  if (event.key === "Escape") {
    stopSpeaking();
    return;
  }
  if (event.key === "Enter" && !event.shiftKey) {
    event.preventDefault();
    submitChatTurn();
  }
}

// Global Escape key listener to stop speaking immediately
window.addEventListener("keydown", (e) => {
  if (e.key === "Escape") cancelRecording();
  if (e.key === "Escape" && isSpeaking) {
    stopSpeaking();
  }
});

// --- URL / Application Auto-Launcher (Always Opens in New Tab) ---
let _lastOpenedUrl = "";
let _lastOpenedTime = 0;

function triggerOpenUrl(url, targetName) {
  url = safeWebUrl(url);
  if (!url) return;
  const now = Date.now();
  if (url === _lastOpenedUrl && (now - _lastOpenedTime < 2500)) {
    return;
  }
  _lastOpenedUrl = url;
  _lastOpenedTime = now;
  const label = targetName || "Application";
  try {
    window.open(url, "_blank", "noopener,noreferrer");
  } catch (e) {}
  showOpenTabToast(url, label);
}

function safeWebUrl(value) {
  try {
    const url = new URL(value);
    return ["https:", "http:"].includes(url.protocol) ? url.href : "";
  } catch (e) {
    return "";
  }
}

function showOpenTabToast(url, label) {
  url = safeWebUrl(url);
  if (!url) return;
  const existing = document.getElementById("open-tab-toast");
  if (existing) existing.remove();

  const toast = document.createElement("div");
  toast.id = "open-tab-toast";
  toast.className = "fixed top-5 right-5 z-50 flex items-center gap-3 px-4 py-3 rounded-2xl bg-surface-container-highest text-on-surface border border-primary/40 shadow-2xl animate-bounce";
  toast.innerHTML = `
    <span class="material-symbols-outlined text-primary text-[22px]">open_in_new</span>
    <div class="flex flex-col min-w-0 pr-1">
      <span class="text-xs font-bold text-on-surface">Opening ${escapeHtml(label)}</span>
      <span class="text-[10px] text-on-surface-variant">Opening in a new tab</span>
    </div>
    <a href="${escapeHtml(url)}" target="_blank" rel="noopener noreferrer" class="inline-flex items-center gap-1 px-3 py-1.5 rounded-lg bg-primary hover:bg-primary-container text-white text-xs font-semibold shadow-xs shrink-0">
      <span>Open</span>
      <span class="material-symbols-outlined text-[13px]">north_east</span>
    </a>
    <button onclick="this.parentElement.remove()" class="text-on-surface-variant hover:text-on-surface text-sm ml-1 p-1">X</button>
  `;
  document.body.appendChild(toast);
  setTimeout(() => {
    if (toast.parentElement) toast.remove();
  }, 9000);
}

async function submitChatTurn(textOverride) {
  if (requiresAuth && !authToken) return openAuthModal("login");
  if (_chatRequestInFlight) return;
  const version = chatViewVersion;
  const sessionId = currentSessionId;
  stopSpeaking();
  const inputEl = document.getElementById("chat-input");
  const userText = (textOverride || (inputEl ? inputEl.value : "")).trim();
  if (!userText) return;

  cancelRecording();
  if (inputEl && !textOverride) inputEl.value = "";

  appendUserBubble(userText);

  // Capture synchronous window handle only for explicit app-opening commands (never for informational/email turns)
  let pendingWindow = null;
  const cleanLower = userText.toLowerCase().trim();
  const isOpenIntent = /(?:^|\b)(?:open|launch|start|play|goto|visit)\b.*\b(?:youtube|whatsapp|linkedin|gmail|spotify|github|google|website|browser)\b/i.test(cleanLower) &&
                       !/\b(?:send\s+an?\s+email|send\s+mail)\b/i.test(cleanLower);

  if (isOpenIntent) {
    try {
      pendingWindow = window.open("about:blank", "_blank");
      if (pendingWindow) pendingWindow.opener = null;
    } catch (e) {
      pendingWindow = null;
    }
  }

  _chatRequestInFlight = true;
  const initialStage = /\b(score|news|weather|search|lookup|find|medicine|email|inbox|calendar|task|price)\b/i.test(cleanLower)
    ? ["retrieving", "Retrieving live information..."]
    : ["thinking", "Thinking about your request..."];
  const thinkingId = appendThinkingBubble(initialStage[0], initialStage[1]);
  const retrieveTimer = setTimeout(() => {
    if (version === chatViewVersion && _chatRequestInFlight) {
      upsertRealtimeStatusBubble("retrieving", "Searching tools & context...");
    }
  }, 600);
  const generateTimer = setTimeout(() => {
    if (version === chatViewVersion && _chatRequestInFlight) {
      upsertRealtimeStatusBubble("generating", "Generating answer...");
    }
  }, 1600);

  try {
    const headers = { "Content-Type": "application/json" };
    if (authToken) headers["Authorization"] = `Bearer ${authToken}`;

    const data = await fetchJsonWithRetry(
      "/api/chat",
      {
        method: "POST",
        headers: headers,
        body: JSON.stringify({ message: userText, session_id: sessionId })
      }
    );
    if (version !== chatViewVersion) return;
    _chatRequestInFlight = false;
    removeMessage(thinkingId);

    // Check if tools yielded a URL to open
    let targetUrlToOpen = null;
    let targetNameToOpen = "App";
    if (data.tool_calls_executed && data.tool_calls_executed.length > 0) {
      for (const tc of data.tool_calls_executed) {
        if ((tc.tool === "open_app" || tc.tool === "send_whatsapp_message") && tc.result && tc.result.url) {
          targetUrlToOpen = safeWebUrl(tc.result.url);
          targetNameToOpen = tc.result.target || (tc.tool === "open_app" ? "Application" : "WhatsApp");
          break;
        }
      }
    }

    if (targetUrlToOpen) {
      if (pendingWindow && !pendingWindow.closed) {
        pendingWindow.location.href = targetUrlToOpen;
        pendingWindow = null;
      } else {
        triggerOpenUrl(targetUrlToOpen, targetNameToOpen);
      }
    } else if (pendingWindow && !pendingWindow.closed) {
      pendingWindow.close();
      pendingWindow = null;
    }

    appendAssistantBubble(data.spoken_reply || data.reply, data.tool_calls_executed, data.requires_confirmation || Boolean(data.needs_confirmation));

    const latLabel = document.getElementById("turn-latency-label");
    if (latLabel && data.latency_ms) {
      const modelName = data.model || "Nemotron 3 Ultra • LangGraph";
      latLabel.innerText = `Turn: ${data.latency_ms}ms • Model: ${modelName}`;
    }

    if (audioOutputEnabled && data.spoken_reply) {
      playSpokenAudio(data.spoken_reply);
    }

    // Refresh history in left sidebar
    loadHistory();

  } catch (err) {
    if (version !== chatViewVersion) return;
    _chatRequestInFlight = false;
    console.error("Chat turn error:", err);
    removeMessage(thinkingId);
    appendAssistantBubble("I encountered an error processing your request. Please try again.");
  } finally {
    clearTimeout(retrieveTimer);
    clearTimeout(generateTimer);
    if (pendingWindow && !pendingWindow.closed) {
      pendingWindow.close();
    }
  }
}

// --- Spoken Audio Controls & Playback ---
function setSpeakingState(speaking) {
  isSpeaking = speaking;
  const stopPill = document.getElementById("stop-speaking-pill");
  if (stopPill) {
    if (speaking) {
      stopPill.classList.remove("hidden");
    } else {
      stopPill.classList.add("hidden");
    }
  }
  if (!livekitRoom && !_chatRequestInFlight) {
    if (speaking) {
      updateRealtimeAgentState("speaking", "Speaking response...");
    } else {
      clearRealtimeStatusBubble();
      const pill = document.getElementById("realtime-agent-pill");
      if (pill) {
        pill.innerText = "Ready";
        pill.className = "text-[10px] px-2 py-0.5 rounded-full font-semibold bg-emerald-100 text-emerald-800 border border-emerald-200";
      }
    }
  }
}

function stopSpeaking() {
  audioRequestVersion++;
  if (localVoice && window.speechSynthesis) window.speechSynthesis.cancel();
  if (currentAudio) {
    try {
      currentAudio.pause();
      currentAudio.currentTime = 0;
    } catch (e) {}
    currentAudio = null;
  }
  setSpeakingState(false);
}

async function playSpokenAudio(text) {
  if (!text || !audioOutputEnabled) return;

  stopSpeaking();
  const version = audioRequestVersion;

  // Try server TTS (OpenAI TTS endpoint)
  try {
    const res = await fetch("/api/tts", {
      method: "POST",
      headers: { "Content-Type": "application/json", ...(authToken ? { Authorization: "Bearer " + authToken } : {}) },
      body: JSON.stringify({ text: text, voice: "alloy" })
    });
    const data = await res.json();
    if (version !== audioRequestVersion || !audioOutputEnabled) return;
    if (data.provider === "browser" && window.speechSynthesis) {
      const utterance = new SpeechSynthesisUtterance(text);
      utterance.onend = utterance.onerror = () => {
        if (version === audioRequestVersion) setSpeakingState(false);
      };
      setSpeakingState(true);
      window.speechSynthesis.speak(utterance);
    } else if (data.success && data.audio_base64) {
      const audioFmt = data.format || "mp3";
      const audio = new Audio(`data:audio/${audioFmt};base64,` + data.audio_base64);
      currentAudio = audio;

      audio.onplay = () => {
        setSpeakingState(true);
      };

      audio.onended = () => {
        if (currentAudio === audio) {
          currentAudio = null;
          setSpeakingState(false);
        }
      };

      audio.onerror = () => {
        if (currentAudio === audio) {
          currentAudio = null;
          setSpeakingState(false);
        }
      };

      audio.onpause = () => {
        if (currentAudio === audio && audio.ended) {
          setSpeakingState(false);
        }
      };

      setSpeakingState(true);
      await audio.play();
    }
  } catch (e) {
    console.warn("TTS playback error:", e);
    if (version === audioRequestVersion) setSpeakingState(false);
  }
}

// --- DOM Chat Bubbles ---
function appendUserBubble(text) {
  const container = document.getElementById("chat-messages");
  if (!container) return;

  const bubble = document.createElement("div");
  bubble.className = "flex items-start gap-3 max-w-[85%] self-end flex-row-reverse";
  bubble.innerHTML = `
    <div class="w-8 h-8 rounded-full bg-surface-container flex items-center justify-center text-on-surface text-xs font-bold shrink-0 mt-0.5 border border-surface-container-high">
      You
    </div>
    <div class="flex flex-col gap-1 items-end">
      <span class="text-[10px] text-on-surface-variant font-medium">You</span>
      <div class="px-4 py-2.5 rounded-2xl rounded-tr-sm bg-primary text-white text-sm leading-relaxed shadow-sm">
        ${escapeHtml(text)}
      </div>
    </div>
  `;
  container.appendChild(bubble);
  keepStatusBubbleAtBottom();
  container.scrollTop = container.scrollHeight;
}

function _formatToolBadgeLabel(tc) {
  if (tc.tool === "send_whatsapp_message") {
    const cName = tc.result?.contact || (tc.args && tc.args.contact_name) || "Contact";
    return `WhatsApp: ${cName}`;
  }
  if (tc.tool === "open_app") {
    const tgt = tc.result?.target || (tc.args && tc.args.name) || "App";
    return `Launched: ${tgt}`;
  }
  if (tc.tool === "get_live_news") return `Live News: ${tc.args?.topic || tc.result?.topic || "Top"}`;
  if (tc.tool === "web_search" || tc.tool === "search_web") {
    const qStr = `${tc.args?.query || tc.result?.query || ""}`.toLowerCase();
    const isCricket = /\b(cricket|ipl|scorecard|cricinfo|ind\s+vs|vs\s+nz)\b/.test(qStr) || String(tc.result?.spoken || "").includes("Live Cricket Score");
    return isCricket ? "Live Cricket & Web Search" : "Web Search";
  }
  if (tc.tool === "escalation") return "Specialist Escalation";
  if (tc.tool === "calculator") return "Math Calculator";
  if (tc.tool === "medical_search") return `Medical: ${tc.result?.medicine_name || tc.args?.medicine_name || "Clinical Info"}`;
  if (tc.tool === "send_email") return `Email Sent: ${tc.result?.to || tc.args?.to || "Recipient"}`;
  if (tc.tool === "run_python_code") return "Python Code Runner";
  if (tc.tool === "get_current_time") return "Current Time";
  return tc.tool;
}

function appendAssistantBubble(text, toolCalls, requiresConfirmation = false) {
  const cleanText = stripClientModelMarkup(text);
  clearRealtimeStatusBubble();
  _lastAssistantSpokenAt = Date.now();
  const container = document.getElementById("chat-messages");
  if (!container) return;

  const bubble = document.createElement("div");
  bubble.className = "flex items-start gap-3 max-w-[85%] self-start";

  let toolBadgeHtml = "";
  if (toolCalls && toolCalls.length > 0) {
    const uniqueLabels = [];
    const seenBadge = new Set();
    for (const tc of toolCalls) {
      const label = _formatToolBadgeLabel(tc);
      if (label && !seenBadge.has(label)) {
        seenBadge.add(label);
        uniqueLabels.push(label);
      }
    }
    if (uniqueLabels.length > 0) {
      toolBadgeHtml = `
        <div class="flex items-center gap-1.5 px-2.5 py-1 rounded-lg bg-surface-container text-[11px] text-on-surface-variant font-medium mt-1 w-fit border border-surface-container-high">
          <span class="material-symbols-outlined text-[14px] text-primary">bolt</span>
          <span>Called: ${escapeHtml(uniqueLabels.join(", "))}</span>
        </div>
      `;
    }
  }

  let richCardHtml = "";
  const seenSearchCards = new Set();
  if (toolCalls && toolCalls.length > 0) {
    for (const tc of toolCalls) {
      if ((tc.tool === "get_live_news" || tc.tool === "web_search" || tc.tool === "search_web") && tc.result) {
        const newsList = tc.result.news_items || tc.result.results || [];
        if (newsList.length > 0) {
          const topicKey = `${tc.tool}:${String(tc.args?.query || tc.result.query || tc.result.topic || "live").toLowerCase().trim()}`;
          if (seenSearchCards.has(topicKey)) continue;
          seenSearchCards.add(topicKey);
          const cardTitle = tc.tool === "get_live_news"
            ? `Real-Time Updates (${tc.result.topic || tc.args?.query || "Live"})`
            : `Search Results (${tc.args?.query || tc.result.query || "Web"})`;
          const rows = newsList.slice(0, 4).map(item => {
            const titleTxt = item.title || "";
            const snipTxt = item.snippet && item.snippet !== titleTxt && !item.snippet.startsWith(titleTxt.slice(0, 35)) ? item.snippet : "";
            return `
            <a href="${escapeHtml(safeWebUrl(item.source) || '#')}" target="_blank" rel="noopener noreferrer" class="block p-2 rounded-lg bg-surface-container-low/70 hover:bg-surface-container transition-colors border border-surface-container">
              <div class="text-xs font-semibold text-on-surface leading-snug">${escapeHtml(titleTxt)}</div>
              ${snipTxt ? `<div class="text-[11px] text-on-surface-variant leading-snug mt-0.5 line-clamp-2">${escapeHtml(snipTxt)}</div>` : ""}
              <div class="flex items-center justify-between gap-2 mt-1 text-[10px] text-on-surface-variant">
                <span>${escapeHtml(item.publisher || "Source")}</span>
                <span>${escapeHtml(item.relative_time || tc.result.fetched_at || "Live")}</span>
              </div>
            </a>
          `;
          }).join("");
          richCardHtml += `
            <div class="mt-2 p-3 rounded-xl bg-surface-container-lowest border border-surface-container-high shadow-xs flex flex-col gap-2 max-w-md">
              <div class="flex items-center justify-between border-b border-surface-container pb-1.5">
                <span class="font-bold text-xs text-primary flex items-center gap-1">
                  <span class="material-symbols-outlined text-[15px]">${tc.tool === "get_live_news" ? "newspaper" : "travel_explore"}</span>
                  ${escapeHtml(cardTitle)}
                </span>
                <span class="text-[10px] text-on-surface-variant">${escapeHtml(tc.result.fetched_at || "Live")}</span>
              </div>
              <div class="flex flex-col gap-1.5">${rows}</div>
            </div>
          `;
        }
      }
      if (tc.tool === "medical_search" && tc.result && tc.result.success && (tc.result.medicine || tc.result.medicine_name || tc.result.generic_name)) {
        const m = tc.result;
        const medTitle = m.medicine || m.medicine_name || m.generic_name;
        const medDosage = m.dosage_guidelines || m.dosage || "";
        richCardHtml += `
          <div class="mt-2 p-3.5 rounded-xl bg-surface-container-lowest border border-surface-container-high shadow-xs flex flex-col gap-2 max-w-md">
            <div class="flex items-center justify-between border-b border-surface-container pb-2">
              <span class="font-bold text-sm text-primary">${escapeHtml(medTitle)}</span>
              <span class="text-[10px] px-2 py-0.5 rounded-full bg-primary/10 text-primary font-semibold">${escapeHtml(m.drug_class || "Medication")}</span>
            </div>
            ${m.generic_name && m.generic_name !== medTitle ? `<div class="text-xs text-on-surface"><strong class="text-on-surface-variant">Generic:</strong> ${escapeHtml(m.generic_name)}</div>` : ''}
            ${m.uses ? `<div class="text-xs text-on-surface"><strong class="text-on-surface-variant">Uses:</strong> ${escapeHtml(m.uses)}</div>` : ''}
            ${medDosage ? `<div class="text-xs text-on-surface"><strong class="text-on-surface-variant">Dosage:</strong> ${escapeHtml(medDosage)}</div>` : ''}
            ${m.side_effects ? `<div class="text-xs text-on-surface"><strong class="text-on-surface-variant">Side Effects:</strong> ${escapeHtml(m.side_effects)}</div>` : ''}
            ${m.precautions ? `<div class="text-xs text-on-surface"><strong class="text-on-surface-variant">Precautions:</strong> ${escapeHtml(m.precautions)}</div>` : ''}
            <div class="text-[10px] text-on-surface-variant/70 italic mt-1">${escapeHtml(m.disclaimer || "Please consult a licensed physician or doctor.")}</div>
          </div>
        `;
      }
      if (tc.tool === "send_email" && tc.result && tc.result.success) {
        const em = tc.result;
        richCardHtml += `
          <div class="mt-2 p-3.5 rounded-xl bg-surface-container-lowest border border-surface-container-high shadow-xs flex flex-col gap-1.5 max-w-md">
            <div class="flex items-center justify-between border-b border-surface-container pb-2">
              <span class="font-bold text-xs text-emerald-700 flex items-center gap-1">
                <span class="material-symbols-outlined text-[16px]">check_circle</span>
                Email Dispatched
              </span>
              <span class="text-[10px] text-on-surface-variant font-mono">${escapeHtml(em.provider || "Gmail API")}</span>
            </div>
            <div class="text-xs text-on-surface"><strong>To:</strong> ${escapeHtml(em.to || "")}</div>
            <div class="text-xs text-on-surface"><strong>Subject:</strong> ${escapeHtml(em.subject || "")}</div>
            ${em.body ? `<div class="mt-1 p-2 rounded bg-surface-container-low text-[11px] font-mono text-on-surface whitespace-pre-wrap max-h-32 overflow-y-auto">${escapeHtml(em.body)}</div>` : ''}
          </div>
        `;
      }
    }
  }

  let actionLinkHtml = "";
  if (toolCalls && toolCalls.length > 0) {
    for (const tc of toolCalls) {
      if ((tc.tool === "open_app" || tc.tool === "send_whatsapp_message") && tc.result && tc.result.url) {
        const label = tc.tool === "open_app" ? `Open ${(tc.result.target || "App")}` : "Open WhatsApp Chat";
        actionLinkHtml += `
          <a href="${escapeHtml(safeWebUrl(tc.result.url) || '#')}" target="_blank" rel="noopener noreferrer" class="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-primary text-white text-xs font-semibold hover:bg-primary-container transition-all shadow-xs mt-1 w-fit">
            <span>${escapeHtml(label)}</span>
            <span class="material-symbols-outlined text-[14px]">open_in_new</span>
          </a>
        `;
      }
    }
  }

  let confirmationHtml = "";
  if (requiresConfirmation) {
    confirmationHtml = `
      <div class="mt-2.5 p-3 rounded-xl bg-amber-500/10 border border-amber-500/30 text-on-surface flex flex-col gap-2 shadow-xs max-w-md">
        <div class="flex items-center gap-1.5 text-xs font-bold text-amber-700">
          <span class="material-symbols-outlined text-[15px]">verified_user</span>
          <span>Confirmation Required</span>
        </div>
        <p class="text-[11px] text-on-surface-variant leading-normal">This action creates, modifies, or sends real data. Do you want to proceed?</p>
        <div class="flex items-center gap-2 mt-1">
          <button onclick="handleConfirmationDecision(this, true)" class="px-3 py-1.5 rounded-lg bg-emerald-600 hover:bg-emerald-700 text-white text-xs font-semibold shadow-xs transition-colors flex items-center gap-1">
            <span class="material-symbols-outlined text-[14px]">check</span>
            <span>Yes, Proceed</span>
          </button>
          <button onclick="handleConfirmationDecision(this, false)" class="px-3 py-1.5 rounded-lg bg-surface-container hover:bg-surface-container-high text-on-surface text-xs font-medium border border-surface-container transition-colors flex items-center gap-1">
            <span class="material-symbols-outlined text-[14px]">close</span>
            <span>No, Cancel</span>
          </button>
        </div>
      </div>
    `;
  }

  const fallbackSpoken = (!cleanText && Array.isArray(toolCalls))
    ? stripClientModelMarkup((toolCalls.find(tc => tc && tc.result && tc.result.spoken)?.result?.spoken) || "")
    : "";
  const displayText = cleanText || fallbackSpoken;
  if (!displayText && !toolBadgeHtml && !richCardHtml && !actionLinkHtml && !confirmationHtml) {
    return;
  }

  bubble.innerHTML = `
    <div class="w-8 h-8 rounded-full bg-primary flex items-center justify-center text-white text-xs font-bold shrink-0 mt-0.5 shadow-sm">
      AI
    </div>
    <div class="flex flex-col gap-1">
      <span class="text-[10px] text-on-surface-variant font-medium">Nexus Assistant</span>
      ${displayText ? `<div class="px-4 py-3 rounded-2xl rounded-tl-sm bg-surface-container-low text-on-surface text-sm leading-relaxed shadow-sm">${escapeHtml(displayText)}</div>` : ""}
      ${toolBadgeHtml}
      ${richCardHtml}
      ${actionLinkHtml}
      ${confirmationHtml}
    </div>
  `;
  container.appendChild(bubble);
  container.scrollTop = container.scrollHeight;
}

async function handleConfirmationDecision(btnEl, approved) {
  if (_chatRequestInFlight) return;
  _chatRequestInFlight = true;
  const version = chatViewVersion;
  const sessionId = currentSessionId;
  const box = btnEl ? btnEl.closest(".p-3") : null;
  const original = box?.innerHTML;
  if (box) {
    box.innerHTML = `<span class="text-xs text-on-surface-variant font-medium flex items-center gap-1.5"><span class="w-1.5 h-1.5 rounded-full bg-primary animate-ping"></span>Resuming: ${approved ? "Approved" : "Cancelled"}...</span>`;
  }
  const thinkingId = appendThinkingBubble();
  try {
    const data = await fetchJsonWithRetry("/api/chat/confirm", {
      method: "POST",
      headers: { "Content-Type": "application/json", ...(authToken ? { "Authorization": `Bearer ${authToken}` } : {}) },
      body: JSON.stringify({ session_id: sessionId, approved: approved })
    });
    if (version !== chatViewVersion) return;
    removeMessage(thinkingId);
    if (box) box.remove();
    appendAssistantBubble(data.spoken_reply || data.reply, data.tool_calls_executed || [], data.requires_confirmation || Boolean(data.needs_confirmation));
    if (audioOutputEnabled && (data.spoken_reply || data.reply)) {
      playSpokenAudio(data.spoken_reply || data.reply);
    }
    loadHistory();
  } catch (err) {
    if (version !== chatViewVersion) return;
    if (box) box.innerHTML = original;
    removeMessage(thinkingId);
    appendAssistantBubble("Error processing confirmation: " + err.message, []);
  } finally {
    if (version === chatViewVersion) _chatRequestInFlight = false;
  }
}

function appendThinkingBubble(stage = "thinking", detail = "Thinking about your request...") {
  return upsertRealtimeStatusBubble(stage, detail);
}

function removeMessage(id) {
  if (!id) return;
  if (id === "realtime-status-bubble") {
    clearRealtimeStatusBubble();
    return;
  }
  const el = document.getElementById(id);
  if (el) el.remove();
}

function escapeHtml(str) {
  if (!str) return "";
  return String(str).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}

// --- Google OAuth (Connect Gmail) Client Handlers ---
async function checkGmailStatus() {
  const googleBadge = document.getElementById("user-google-badge");
  const displayEmail = document.getElementById("user-display-email");

  try {
    const res = await fetch("/api/auth/google/status", {
      headers: authToken ? { "Authorization": `Bearer ${authToken}` } : {},
    });
    const data = await res.json();

    if (data.connected && data.email) {
      if (googleBadge) googleBadge.classList.remove("hidden");
      if (displayEmail && (!displayEmail.innerText || displayEmail.innerText === "user@gmail.com")) {
        displayEmail.innerText = data.email;
      }
      if (!currentUser) {
        checkAuthStatus();
      }
    } else {
      if (googleBadge) googleBadge.classList.add("hidden");
    }
  } catch (err) {
    console.warn("Could not check Gmail status:", err);
  }
}

async function connectGmailAccount() {
  try {
    const res = await fetch("/api/auth/google/url", {
      headers: authToken ? { "Authorization": `Bearer ${authToken}` } : {},
    });
    const data = await res.json();
    if (!data.configured) {
      alert("Google OAuth 2.0 Credentials Setup:\n\nTo let every logged-in user send and read emails from their own Gmail account:\n1. Open Google Cloud Console (console.cloud.google.com) and enable the Gmail API.\n2. Under APIs & Services > Credentials, create an OAuth 2.0 Client ID (Web Application).\n3. Add Authorized Redirect URI: http://localhost:8000/api/auth/google/callback\n4. Replace the placeholder GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET values in .env and restart the server.");
      return;
    }
    // Open Google OAuth consent popup
    const width = 500;
    const height = 650;
    const left = window.screen.width / 2 - width / 2;
    const top = window.screen.height / 2 - height / 2;
    window.open(
      data.url,
      "google_oauth_popup",
      `width=${width},height=${height},top=${top},left=${left},status=no,resizable=yes`
    );
  } catch (err) {
    alert("Could not start Google connection: " + err.message);
  }
}

async function disconnectGmailAccount() {
  if (!confirm("Are you sure you want to disconnect your Gmail account?")) return;
  try {
    const res = await fetch("/api/auth/google/disconnect", {
      method: "POST",
      headers: authToken ? { "Authorization": `Bearer ${authToken}` } : {},
    });
    await res.json();
    checkGmailStatus();
    checkAuthStatus();
  } catch (err) {
    alert("Could not disconnect Gmail: " + err.message);
  }
}

// Window listener for OAuth popup completion (strict same-origin verification)
window.addEventListener("message", (event) => {
  if (event.origin !== window.location.origin) return;
  if (event.data && (event.data.type === "GOOGLE_AUTH_SUCCESS" || event.data.type === "GMAIL_CONNECTED")) {
    const previousUser = currentUser?.id;
    if (event.data.token) {
      authToken = event.data.token;
      localStorage.setItem("nexus_auth_token", authToken);
    }
    if (event.data.user) {
      currentUser = event.data.user;
    }
    closeAuthModal();
    checkAuthStatus();
    checkGmailStatus();
    if (currentUser?.id !== previousUser) startNewChat();
    else loadHistory();
  }
});

// ============================================================================
// LiveKit WebRTC Voice Engine (Dedicated Real-Time Audio)
// ============================================================================
let livekitRoom = null;
let isLiveKitConnecting = false;

async function checkLiveKitStatus() {
  try {
    const data = await fetchJsonWithRetry("/api/livekit/status", {}, { maxRetries: 1, retryDelayMs: 2000 });
    requiresAuth = Boolean(data.requires_auth);
    if (data.local_voice) {
      localVoice = true;
      document.getElementById("voice-engine").textContent = "Local Whisper";
      updateMicUI("idle");
      return;
    }
    const pill = document.getElementById("livekit-status-pill");
    if (pill) {
      if (data.configured) {
        pill.innerText = "LiveKit Ready";
        pill.className = "text-[9px] px-2 py-0.5 rounded-full font-semibold bg-emerald-50 text-emerald-700 border border-emerald-200";
      } else {
        pill.innerText = "Setup Required";
        pill.className = "text-[9px] px-2 py-0.5 rounded-full font-semibold bg-amber-50 text-amber-700 border border-amber-200";
      }
    }
  } catch (e) {
    console.warn("Could not check LiveKit status:", e);
  }
}

async function toggleLiveKitConnection() {
  if (livekitRoom) {
    await disconnectLiveKit();
  } else {
    await connectLiveKit();
  }
}

async function connectLiveKit() {
  if (requiresAuth && !authToken) return openAuthModal("login");
  if (isLiveKitConnecting) return;
  if (typeof LivekitClient === "undefined") {
    alert("LiveKit client library is loading. Please check your internet connection and try again.");
    return;
  }

  const version = chatViewVersion;
  const sessionId = currentSessionId;
  const btn = document.getElementById("livekit-connect-btn");
  const btnLabel = document.getElementById("livekit-connect-btn-label");
  const pill = document.getElementById("livekit-status-pill");
  const latency = document.getElementById("livekit-latency-indicator");

  try {
    isLiveKitConnecting = true;
    updateMicUI("connecting");
    if (btn) btn.className = "w-full flex items-center justify-center gap-2 py-2 px-3 rounded-xl bg-amber-500 hover:bg-amber-600 text-white text-xs font-semibold transition-all shadow-sm";
    if (btnLabel) btnLabel.innerText = "Connecting WebRTC...";
    if (pill) {
      pill.innerText = "Connecting...";
      pill.className = "text-[9px] px-2 py-0.5 rounded-full font-semibold bg-amber-100 text-amber-800 border border-amber-200";
    }

    // 1. Fetch room token for a fresh WebRTC room linked to the active chat session
    const data = await fetchJsonWithRetry(
      `/api/livekit/token?session_id=${encodeURIComponent(sessionId)}`,
      {
        headers: authToken ? { "Authorization": `Bearer ${authToken}` } : {},
      },
      {
        maxRetries: 2,
        retryDelayMs: 2500,
        onRetry: () => {
          if (version !== chatViewVersion) return;
          if (btnLabel) btnLabel.innerText = "Waking server...";
          if (pill) pill.innerText = "Waking...";
        },
      }
    );
    if (version !== chatViewVersion) return;

    if (!data.success) {
      alert("LiveKit WebRTC Configuration Required:\n\n" + (data.message || "Please configure LIVEKIT_URL, LIVEKIT_API_KEY, and LIVEKIT_API_SECRET in your .env file.\n\nThen start the LiveKit Agent worker with:\npython run_livekit.py dev"));
      resetLiveKitUI();
      return;
    }

    // 2. Initialize LiveKit Room
    const room = new LivekitClient.Room({
      adaptiveStream: true,
      dynacast: true,
      audioCaptureDefaults: {
        autoGainControl: true,
        echoCancellation: true,
        noiseSuppression: true,
      },
    });
    livekitRoom = room;

    // Handle remote assistant audio tracks
    room.on(LivekitClient.RoomEvent.TrackSubscribed, (track, publication, participant) => {
      if (room !== livekitRoom) return;
      if (track.kind === LivekitClient.Track.Kind.Audio) {
        const existingAudio = document.getElementById(`audio-${participant.identity}`);
        if (existingAudio) existingAudio.remove();
        const audioElement = track.attach();
        audioElement.id = `audio-${participant.identity}`;
        audioElement.autoplay = true;
        audioElement.playsInline = true;
        audioElement.muted = !audioOutputEnabled;
        audioElement.volume = 1.0;
        document.body.appendChild(audioElement);
        audioElement.play().catch(e => {
          console.warn("LiveKit audio playback blocked, retrying startAudio:", e);
          if (livekitRoom && typeof livekitRoom.startAudio === "function") {
            livekitRoom.startAudio().catch(() => {});
          }
        });
      }
    });

    room.on(LivekitClient.RoomEvent.AudioPlaybackStatusChanged, () => {
      if (room === livekitRoom && !room.canPlaybackAudio) {
        room.startAudio().catch(() => {});
      }
    });

    // Listen for data packets from worker (e.g. real-time chat sync, auto-launch app, or open URL)
    room.on(LivekitClient.RoomEvent.DataReceived, (payload, participant) => {
      if (room !== livekitRoom) return;
      try {
        const text = new TextDecoder().decode(payload);
        const dataPacket = JSON.parse(text);
        if (dataPacket.type === "CHAT_MESSAGE") {
          if (dataPacket.role === "user" && dataPacket.text) {
            const normU = String(dataPacket.text).trim();
            if (!(normU === _lastUserBubble.text && (Date.now() - _lastUserBubble.at) < 2000)) {
              _lastUserBubble = { text: normU, at: Date.now() };
              appendUserBubble(normU);
            }
          } else if (dataPacket.role === "assistant" && dataPacket.text) {
            appendAssistantBubble(dataPacket.text, dataPacket.tool_calls || []);
            loadHistory();
          }
        } else if (dataPacket.type === "OPEN_URL" && dataPacket.url) {
          triggerOpenUrl(dataPacket.url, dataPacket.target || "App");
        } else if (dataPacket.type === "EMAIL_SENT") {
          const fromDesc = dataPacket.sender ? ` from ${dataPacket.sender}` : "";
          showOpenTabToast("https://mail.google.com", `Gmail after sending to ${dataPacket.to}${fromDesc}`);
        } else if (dataPacket.type === "METRICS_UPDATE") {
          updateLiveKitMetricsUI(dataPacket);
        } else if (dataPacket.type === "AGENT_STATE") {
          updateRealtimeAgentState(dataPacket.state, dataPacket.detail || "");
        } else if (dataPacket.type === "ESCALATION_EVENT") {
          handleRealtimeUpdateEvent({ type: "ESCALATION_EVENT", data: dataPacket });
        }
      } catch (e) {
        console.warn("Could not process LiveKit data packet:", e);
      }
    });

    // Handle disconnect event
    room.on(LivekitClient.RoomEvent.Disconnected, () => {
      if (room === livekitRoom) resetLiveKitUI();
    });

    // 3. Connect to room, unlock browser audio playback, & publish local microphone
    await room.connect(data.url, data.token);
    if (room !== livekitRoom) {
      await room.disconnect();
      return;
    }
    if (typeof room.startAudio === "function") {
      try {
        await room.startAudio();
      } catch (audioErr) {
        console.warn("Could not unlock LiveKit audio playback immediately:", audioErr);
      }
    }
    if (room !== livekitRoom) return;
    try {
      await room.localParticipant.setMicrophoneEnabled(true, {
        echoCancellation: true,
        noiseSuppression: true,
        autoGainControl: true,
      });
    } catch (micErr) {
      if (room !== livekitRoom) return;
      console.warn("Microphone access error:", micErr);
      alert("Microphone Access Required:\nPlease allow microphone access in your browser address bar to speak with LiveKit.");
    }
    if (room !== livekitRoom) return;

    // Update UI to Connected State
    if (btn) {
      btn.className = "w-full flex items-center justify-center gap-2 py-2 px-3 rounded-xl bg-red-600 hover:bg-red-700 text-white text-xs font-semibold transition-all shadow-sm";
    }
    if (btnLabel) btnLabel.innerText = "Disconnect LiveKit Voice";
    if (pill) {
      pill.innerText = "Connected";
      pill.className = "text-[9px] px-2 py-0.5 rounded-full font-semibold bg-emerald-100 text-emerald-800 border border-emerald-300";
    }
    if (latency) latency.classList.remove("hidden");
    updateMicUI("connected");
  } catch (err) {
    if (version !== chatViewVersion) return;
    console.error("LiveKit connection error:", err);
    alert("Could not connect to LiveKit WebRTC room: " + err.message);
    await disconnectLiveKit();
  } finally {
    if (version === chatViewVersion) isLiveKitConnecting = false;
  }
}

async function disconnectLiveKit() {
  const room = livekitRoom;
  resetLiveKitUI();
  if (room) {
    try {
      await room.disconnect();
    } catch (e) {}
  }
}

function resetLiveKitUI() {
  livekitRoom = null;
  isLiveKitConnecting = false;
  document.querySelectorAll('audio[id^="audio-"]').forEach(audio => audio.remove());
  const btn = document.getElementById("livekit-connect-btn");
  const btnLabel = document.getElementById("livekit-connect-btn-label");
  const pill = document.getElementById("livekit-status-pill");
  const latency = document.getElementById("livekit-latency-indicator");

  if (btn) {
    btn.className = "w-full flex items-center justify-center gap-2 py-2 px-3 rounded-xl bg-primary hover:bg-primary-container text-white text-xs font-semibold transition-all shadow-sm group";
  }
  if (btnLabel) btnLabel.innerText = "Connect LiveKit Voice";
  if (pill) {
    pill.innerText = "LiveKit Ready";
    pill.className = "text-[9px] px-2 py-0.5 rounded-full font-semibold bg-primary/10 text-primary border border-primary/20";
  }
  if (latency) latency.classList.add("hidden");
  clearRealtimeStatusBubble();
  updateMicUI("idle");
}
