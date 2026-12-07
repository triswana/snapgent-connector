// SPDX-License-Identifier: GPL-3.0-or-later
const SUPPORTED_HOSTS = ["gemini.google.com"];
const DEFAULT_AI_URL = "https://gemini.google.com/app";

function render(s) {
  const state = document.getElementById("state");
  const tools = document.getElementById("tools");
  const servers = document.getElementById("servers");
  const list = s.servers || [];
  const vs = list.find((x) => x.id === "vscode");
  const up = list.filter((x) => x.alive).length;
  const mcpOk = s.connected && (s.mcpAlive || up > 0 || s.tools > 0);
  const toolCount = (vs && vs.tools) || s.tools || 0;
  const ok = mcpOk && toolCount > 0;
  const dot = document.getElementById("dot");
  dot.className = "dot " + (!s.connected ? "bad" : ok ? "ok" : "warn");
  state.textContent = !s.connected
    ? "Bridge offline"
    : ok
      ? "Connected"
      : mcpOk
        ? "Open VS Code folder"
        : "VS Code MCP offline";
  const ver = document.getElementById("ver");
  const extVer = chrome.runtime.getManifest().version;
  ver.textContent = !s.connected
    ? `ext v${extVer}`
    : s.bridgeVersion
      ? `ext v${extVer} · bridge v${s.bridgeVersion}`
      : `ext v${extVer} · bridge old`;
  tools.textContent = s.connected ? `${toolCount} tools` : "Run start.bat";
  servers.textContent = s.connected
    ? list.map((x) => `${x.alive ? "●" : "○"} ${x.id} (${x.alive ? x.tools + " tools" : "down"})`).join("\n")
    : "";
}

function refresh() {
  chrome.runtime.sendMessage({ type: "status" }, (s) => s && render(s));
}

document.getElementById("reconnect").addEventListener("click", () => {
  chrome.runtime.sendMessage({ type: "reconnect" }, () => setTimeout(refresh, 600));
});
document.getElementById("restart").addEventListener("click", (e) => {
  e.target.textContent = "Restarting…";
  chrome.runtime.sendMessage({ type: "restart_mcp" }, () => {
    e.target.textContent = "⟳ Restart";
    setTimeout(refresh, 600);
  });
});
document.getElementById("resume").addEventListener("click", (e) => {
  const label = e.target.textContent;
  e.target.textContent = "▶ Resuming…";
  chrome.tabs.query({}, (tabs) => {
    const active = tabs.find((t) => t.active && t.url && SUPPORTED_HOSTS.some((h) => t.url.includes(h)));
    const anySupported = active || tabs.find((t) => t.url && SUPPORTED_HOSTS.some((h) => t.url.includes(h)));
    if (!anySupported) { e.target.textContent = label; return; }
    chrome.tabs.sendMessage(anySupported.id, { type: "zs-resume", force: true }, (r) => {
      e.target.textContent = r && r.ok ? "✓ Resumed" : "▶ Resume";
      setTimeout(() => { e.target.textContent = label; }, 1800);
    });
  });
});
document.getElementById("settings").addEventListener("click", () => {
  chrome.tabs.query({}, (tabs) => {
    const active = tabs.find((t) => t.active && t.url && SUPPORTED_HOSTS.some((h) => t.url.includes(h)));
    const anySupported = active || tabs.find((t) => t.url && SUPPORTED_HOSTS.some((h) => t.url.includes(h)));
    if (anySupported) {
      chrome.tabs.sendMessage(anySupported.id, { type: "zs-open-menu" });
      chrome.tabs.update(anySupported.id, { active: true });
    } else {
      chrome.tabs.create({ url: DEFAULT_AI_URL });
    }
  });
});

chrome.runtime.onMessage.addListener((msg) => {
  if (msg && msg.type === "zs-status") render(msg);
});
refresh();
setInterval(refresh, 2000);
