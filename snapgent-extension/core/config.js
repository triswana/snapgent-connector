// SPDX-License-Identifier: GPL-3.0-or-later
// core/config.js - system prompt, feedback strings, and VS Code tool categorisation.
// eslint-disable-next-line no-unused-vars
const ZS = (() => {
  "use strict";

  const APP_NAME = "snapgentV3";
  const SYS_MARKER = "⟦ZS-SYS⟧";
  const RESEND_MARKER = "⟦ZS-RE⟧";

  // ── Tool -> visual category (icon + colour theme for chips) ────────────
  // Returns one of: read | edit | tool
  function toolCategory(name) {
    const n = (name || "").includes("/") ? name.split("/").pop() : (name || "");
    if (
      /^(list_commands|list_tools|get_workspace_info|get_project_info|list_dir|list_tree|find_files|search_files|read_file|read_files|read_file_lines|get_file_info|get_file_outline|git_status|git_diff|git_log|git_branches)$/.test(n)
    ) {
      return "read";
    }
    if (
      /^(create_file|write_file|edit_file|create_directory|move_file|copy_file|delete_file|apply_patch|git_add|git_commit)$/.test(n)
    ) {
      return "edit";
    }
    return "tool";
  }

  const FEEDBACK = {
    parseError: (reason) => {
      const notes = {
        malformed:
          "ERROR: a snapgentV3 command was detected in your reply but its JSON could not be parsed. " +
          'Rewrite it as a single valid JSON object in plain text, exactly like {"command": "name", "params": {...}}. ' +
          "You may add a short note around it. Please retry.",
        unclosed:
          "ERROR: your snapgentV3 command was cut off before it finished - the JSON object never closed, " +
          'so it could not run. Rewrite the WHOLE command in one piece as valid JSON, exactly like {"command": "name", "params": {...}}. ' +
          "Please retry.",
        envelope:
          "ERROR: you wrote a command's parameters as a bare JSON object, but without the required " +
          "envelope, so it was not recognised as a command. Wrap them like " +
          '{"command": "name", "params": { ...your parameters... }} - the parameter keys go INSIDE "params". Please retry.',
        toolKey:
          "ERROR: you used the wrong key to name the command, so it was not recognised and did not " +
          'run. The key must be exactly "command" - not "toolName", "tool", "name", "function" or ' +
          '"action" - and every argument goes INSIDE "params", like ' +
          '{"command": "name", "params": { ...your parameters... }}. Please retry.',
      };
      return notes[reason] || notes.malformed;
    },
    multiTool: (names) =>
      "ERROR: You wrote multiple commands in one reply. Write ONE command at a " +
      "time and wait for its result before the next. You tried: " +
      names.join(", ") +
      ". Start over and write only the first command you need.",
    unknownTool: (name, valid) =>
      `ERROR: unknown command "${name}". It does not exist. Valid commands are: ` +
      valid.join(", ") +
      ". Use an exact name and parameter keys from the system prompt.",
    staleExtension:
      "ERROR: the snapgentV3 extension was reloaded or updated while this page was open, so this " +
      "tab is running a version of it that no longer exists and NO command can reach the user's " +
      "machine from here. The bridge and VS Code are NOT the problem - do not tell the user " +
      "to check them, and do not retry the command, because every retry will fail the same way. " +
      "Tell the user in one short sentence to RELOAD THIS PAGE (F5), then stop and wait.",
    bridgeOffline:
      "ERROR: the local snapgentV3 bridge is unreachable, so no command could run. " +
      "This is an environment problem on the user's machine (start.bat is not running, or VS Code has no workspace open), " +
      "NOT your mistake. Tell the user in one short sentence that the bridge or VS Code workspace is offline, " +
      "then stop sending commands until they confirm it is back.",
    truncated:
      "(System note: your previous reply was cut off by a length limit before you " +
      "finished. Continue from exactly where you stopped. Do NOT restart and do " +
      "NOT repeat what you already wrote.)",
  };

  function compactTools(tools) {
    return (tools || [])
      .map((t) => {
        const name = t.name || "?";
        const desc = (t.description || "").split("\n")[0].trim();
        const props = (t.inputSchema && t.inputSchema.properties) || {};
        const args = Object.keys(props).join(", ");
        return `  ${name}(${args}) - ${desc}`;
      })
      .join("\n");
  }

  function buildSystemPrompt(opts = {}) {
    if (typeof opts === "string") opts = { siteName: opts };
    const {
      siteName = "Gemini",
      customPrompt = "",
      providerNotes = "",
    } = opts;

    const prompt = `CONTEXT: snapgentV3 is a Chrome extension that sends your plain-text JSON commands to the user's active VS Code workspace through their local bridge.

The extension reads commands from your normal reply text and runs them on the VS Code MCP server. Your own built-in tools, connectors, or code execution do not access the user's machine. For work on the VS Code workspace, write exactly one command per reply as a fenced JSON block:
\`\`\`json
{"command":"exact_tool_name","params":{"key":"value"}}
\`\`\`

At the start of the session, call \`list_commands\` to get the exact available tools and parameter schemas. Use only names and parameters from that result. Do not assume tools are available. If a needed tool is missing or the VS Code workspace is offline, explain that clearly and do not claim the task is complete.

Rules:
- Execute one command at a time and wait for its result before writing another.
- Put every command in a fenced JSON code block; do not use native function calls.
- Respect the user's requested workspace and file scope. Never perform broad or destructive changes without explicit confirmation.
- On errors, use the returned error to adjust the next command; do not silently claim success.
- When finished, summarize the completed work briefly.
- You are ${siteName}; snapgentV3 carries out the commands in VS Code.`;

    const siteRules = providerNotes.trim()
      ? `\n\n━━━ ADDITIONAL RULES FOR THIS SITE ━━━\n${providerNotes.trim()}`
      : "";

    const extra = customPrompt.trim()
      ? `\n\n━━━ USER'S CUSTOM PROMPT (extra instructions from the user) ━━━\n${customPrompt.trim()}`
      : "";

    return `${SYS_MARKER}\n${prompt}${siteRules}${extra}`;
  }

  function toolsReminder(tools) {
    const toolsString =
      `  list_commands() - list available VS Code commands with full parameter details\n` +
      compactTools(tools);
    return (
      "\n\n────────────────────────────────\n" +
      "(System note from snapgentV3 - this is an automatic REMINDER, not a request and not a new result. " +
      "Do NOT reply to it or run any command because of it; just keep it in mind for your next command.)\n" +
      "Reminder of the VS Code commands (use exact names and parameter keys):\n" +
      toolsString
    );
  }

  return {
    APP_NAME,
    SYS_MARKER,
    RESEND_MARKER,
    FEEDBACK,
    toolCategory,
    buildSystemPrompt,
    compactTools,
    toolsReminder,
  };
})();
