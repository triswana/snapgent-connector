// SPDX-License-Identifier: GPL-3.0-or-later
// background.js - service worker.
// Owns ONE resilient WebSocket to the local bridge (ws://127.0.0.1:PORT).
// Keeping the socket here (not in the content script) avoids https->ws mixed
// content issues and centralises reconnect / timeout logic.

if (typeof importScripts === "function" && typeof ZSGuard === "undefined") {
  try { importScripts("core/guard.js"); } catch (e) { console.warn("guard.js not loaded:", e); }
}

const PORT = 17613;
const URLS = [`ws://127.0.0.1:${PORT}`, `ws://localhost:${PORT}`];
let currentUrlIndex = 0;

const PROVIDER_URLS = ["https://gemini.google.com/*"];

const RECONNECT_MIN = 1000;
const RECONNECT_MAX = 5000;
const HEARTBEAT_MS = 10000;
const STALE_SOCKET_MS = 60000;
const REQUEST_TIMEOUT_DEFAULT = 130000;
const FAST_TIMEOUT = 6000;
const FAST_TYPES = new Set([
  "ping", "list_mcp_servers", "get_servers",
  "list_tools", "get_tools", "capabilities",
]);
const CONNECT_WAIT_MS = 2500;

let ws = null;
let connected = false;
let reconnectDelay = RECONNECT_MIN;
let reconnectTimer = null;
let heartbeatTimer = null;
let lastMessageAt = 0;
let nextId = 1;
const pending = new Map();
let toolsCache = [];
let mcpAlive = false;
let serversCache = [];
let bridgeVersion = null;

function log(...a) {
  console.log("[zs-bg]", ...a);
}

// ── WebSocket lifecycle ─────────────────────────────────────────────────
function connect() {
  if (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) {
    return;
  }
  clearTimeout(reconnectTimer);
  const targetUrl = URLS[currentUrlIndex % URLS.length];
  try {
    ws = new WebSocket(targetUrl);
  } catch (e) {
    log("WebSocket ctor failed for " + targetUrl, e);
    currentUrlIndex++;
    scheduleReconnect();
    return;
  }

  ws.onopen = () => {
    connected = true;
    reconnectDelay = RECONNECT_MIN;
    lastMessageAt = Date.now();
    log("connected to bridge at " + targetUrl);
    startHeartbeat();
    broadcastStatus();
  };

  ws.onmessage = (ev) => {
    lastMessageAt = Date.now();
    let msg;
    try {
      msg = JSON.parse(ev.data);
    } catch {
      return;
    }
    handleBridgeMessage(msg);
  };

  ws.onclose = () => {
    connected = false;
    mcpAlive = false;
    serversCache = [];
    bridgeVersion = null;
    stopHeartbeat();
    failAllPending("bridge connection closed");
    broadcastStatus();
    currentUrlIndex++;
    scheduleReconnect();
  };

  ws.onerror = (e) => {
    log("WebSocket error on " + targetUrl, e);
    try { ws.close(); } catch {}
  };
}

function scheduleReconnect() {
  clearTimeout(reconnectTimer);
  reconnectTimer = setTimeout(connect, reconnectDelay);
  reconnectDelay = Math.min(reconnectDelay * 1.7, RECONNECT_MAX);
}

function startHeartbeat() {
  stopHeartbeat();
  heartbeatTimer = setInterval(async () => {
    if (connected) {
      const decision = ZSGuard.heartbeatDecision({
        now: Date.now(),
        lastMessageAt,
        staleMs: STALE_SOCKET_MS,
      });
      if (decision.shouldProbe) {
        const pong = await send({ type: "ping" }, 4000).catch(() => null);
        const answered = !!(pong && pong.ok);
        const final = ZSGuard.heartbeatDecision({
          now: Date.now(),
          lastMessageAt,
          staleMs: STALE_SOCKET_MS,
          pongAnswered: answered,
        });
        if (connected && final.close) {
          log("socket stale after failed ping, forcing reconnect");
          try { ws.close(); } catch {}
        } else {
          lastMessageAt = Date.now();
        }
        return;
      }
      send({ type: "ping" }).catch(() => {});
    }
  }, HEARTBEAT_MS);
}

function stopHeartbeat() {
  clearInterval(heartbeatTimer);
  heartbeatTimer = null;
}

function waitForConnection(timeout = 8000) {
  return new Promise((resolve) => {
    if (connected && ws && ws.readyState === WebSocket.OPEN) return resolve(true);
    connect();
    const t0 = Date.now();
    const iv = setInterval(() => {
      if (connected && ws && ws.readyState === WebSocket.OPEN) {
        clearInterval(iv);
        resolve(true);
      } else if (Date.now() - t0 > timeout) {
        clearInterval(iv);
        resolve(false);
      }
    }, 100);
  });
}

// ── request/response over the socket ────────────────────────────────────
async function send(obj, timeout = REQUEST_TIMEOUT_DEFAULT) {
  const fast = FAST_TYPES.has(obj && obj.type);
  if (!connected || !ws || ws.readyState !== WebSocket.OPEN) {
    await waitForConnection(fast ? CONNECT_WAIT_MS : 8000);
  }
  return new Promise((resolve) => {
    if (!connected || !ws || ws.readyState !== WebSocket.OPEN) {
      resolve({ ok: false, kind: "disconnected", sent: false, error: "bridge not connected" });
      return;
    }
    const id = nextId++;
    const payload = { ...obj, id };
    const effectiveTimeout = fast ? Math.min(timeout, FAST_TIMEOUT) : timeout;
    const timer = setTimeout(() => {
      if (pending.has(id)) {
        pending.delete(id);
        resolve({ ok: false, kind: "timeout", error: "bridge did not respond in time" });
      }
    }, effectiveTimeout);
    pending.set(id, { resolve, timer, sent: false });
    try {
      ws.send(JSON.stringify(payload));
      const entry = pending.get(id);
      if (entry) entry.sent = true;
    } catch (e) {
      clearTimeout(timer);
      pending.delete(id);
      resolve({ ok: false, kind: "disconnected", sent: false, error: String(e) });
    }
  });
}

function handleBridgeMessage(msg) {
  if (msg.type === "connected") {
    bridgeVersion = typeof msg.bridge_version === "string" ? msg.bridge_version : null;
    mcpAlive = !!msg.mcp_alive;
    if (Array.isArray(msg.tools)) toolsCache = msg.tools;
    if (Array.isArray(msg.servers)) serversCache = msg.servers;
    broadcastStatus();
    return;
  }
  if (msg.type === "pong") {
    resolvePending(msg.id, { ok: true });
    return;
  }
  if (msg.type === "tools") {
    if (Array.isArray(msg.tools)) toolsCache = msg.tools;
    if (Array.isArray(msg.servers)) serversCache = msg.servers;
    mcpAlive = !!msg.mcp_alive;
    resolvePending(msg.id, { ok: true, tools: toolsCache });
    broadcastStatus();
    return;
  }
  if (msg.type === "tool_result") {
    resolvePending(msg.id, msg.ok
      ? { ok: true, text: msg.text, images: msg.images || [] }
      : { ok: false, kind: msg.kind, error: msg.error });
    return;
  }
  if (msg.type === "mcp_status") {
    mcpAlive = !!msg.alive;
    if (Array.isArray(msg.tools)) toolsCache = msg.tools;
    if (Array.isArray(msg.servers)) serversCache = msg.servers;
    resolvePending(msg.id, { ok: !!msg.ok, alive: msg.alive, error: msg.error });
    broadcastStatus();
    return;
  }
  if (msg.type === "error") {
    resolvePending(msg.id, { ok: false, error: msg.error });
    return;
  }
}

function resolvePending(id, value) {
  const p = pending.get(id);
  if (!p) return;
  clearTimeout(p.timer);
  pending.delete(id);
  p.resolve(value);
}

function failAllPending(reason) {
  for (const [, p] of pending) {
    clearTimeout(p.timer);
    p.resolve({ ok: false, kind: "disconnected", sent: !!p.sent, error: reason });
  }
  pending.clear();
}

// ── status push to Gemini tabs + popup ──────────────────────────────────
function statusObj() {
  return {
    type: "zs-status",
    connected,
    mcpAlive,
    bridgeVersion,
    tools: toolsCache.length,
    servers: serversCache,
  };
}

function broadcastStatus() {
  try {
    chrome.runtime.sendMessage(statusObj()).catch(() => {});
  } catch {}
  try {
    if (chrome.tabs && chrome.tabs.query) {
      chrome.tabs.query({ url: PROVIDER_URLS }, (tabs) => {
        if (!tabs || (chrome.runtime && chrome.runtime.lastError)) return;
        for (const t of tabs) {
          try {
            chrome.tabs.sendMessage(t.id, statusObj()).catch(() => {});
          } catch {}
        }
      });
    }
  } catch {}
}

// ── messages from content script / popup.js ─────────────────────────────
chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (msg && msg.type === "status") {
    if (!connected) connect();
    sendResponse(statusObj());
    return false;
  }
  (async () => {
    switch (msg && msg.type) {
      case "ping":
        send({ type: "ping" }, FAST_TIMEOUT).then((r) => {
          sendResponse(r && r.ok
            ? { ok: true }
            : { ok: false, kind: (r && r.kind) || "no_pong", error: (r && r.error) || "bridge did not answer the ping" });
        }).catch((e) => {
          sendResponse({ ok: false, kind: "error", error: String(e) });
        });
        break;
      case "list_tools": {
        const r = await send({ type: "list_tools" }, 10000);
        if (r.ok) sendResponse({ ok: true, tools: r.tools });
        else sendResponse({ ok: toolsCache.length > 0, tools: toolsCache, error: r.error });
        break;
      }
      case "call_tool": {
        const timeout = (msg.timeout || 120000) + 10000;
        const r = await send(
          { type: "call_tool", name: msg.name, arguments: msg.arguments, timeout: msg.timeout, server: msg.server, turn: msg.turn },
          timeout
        );
        sendResponse(r);
        break;
      }
      case "restart_mcp": {
        const r = await send({ type: "restart_mcp" }, 30000);
        sendResponse(r);
        break;
      }
      case "reconnect":
        reconnectDelay = RECONNECT_MIN;
        connect();
        sendResponse({ ok: true });
        break;
      default:
        sendResponse({ ok: false, error: "unknown message" });
    }
  })();
  return true;
});

chrome.runtime.onStartup.addListener(connect);
chrome.runtime.onInstalled.addListener(connect);

connect();
