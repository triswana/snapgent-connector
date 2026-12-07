// Quick Node smoke test for core/parser.js (run: node test-parser.js). Not shipped.
const fs = require("fs");
const ZSParse = new Function(fs.readFileSync(__dirname + "/core/parser.js", "utf8") + "; return ZSParse;")();

const ok = (name, cond) => { console.log((cond ? "PASS" : "FAIL") + "  " + name); if (!cond) process.exitCode = 1; };

const paramless = ZSParse.parseToolCalls('{"command":"list_commands"}');
ok("paramless command", paramless.length === 1 && paramless[0].tool === "list_commands");

const braces = ZSParse.parseToolCalls('{"command":"multi_edit","params":{"code":"if x then {y} end"}}');
ok("braces inside string value", braces.length === 1 && braces[0].arguments.code === "if x then {y} end");

const legacy = ZSParse.parseToolCalls('{"tool":"read_file","arguments":{"path":"src/app.js"}}');
ok("legacy tool/arguments schema", legacy.length === 1 && legacy[0].tool === "read_file");

const mcp = ZSParse.parseToolCalls('###MCP_TOOL###\n{"command":"list_dir"}\n###END_MCP_TOOL###');
ok("mcp_tool wrapper", mcp.length === 1 && mcp[0].tool === "list_dir");

ok("open json command detected", ZSParse.hasOpenToolBlock('{"command":"apply_patch","params":{"a":1') === true);

ok("prose has no signature", ZSParse.hasToolSignature("Here is how you could use a command in theory.") === false);
ok("command shape detected", ZSParse.hasCommandShape('{"command":"x"}') === true);
ok("injected feedback detected", ZSParse.isInjectedFeedback("Output of 'list_dir':\nsrc/") === true);
ok("parse-error note is feedback not command", ZSParse.isInjectedFeedback('ERROR: bad JSON, write {"command": "name"}') === true);
ok("tool name mid-stream", ZSParse.toolNameFromText('{"command":"read_fi') === "read_fi");

// ── salvageCutOff: auto-close a command whose trailing closers were cut ──
const cut1 = ZSParse.salvageCutOff('{"command": "apply_patch", "params": {"path": "src/app.js", "edits": [{"old_text": "a", "new_text": "b"}]}');
ok("salvage: one missing root brace", cut1 && cut1.tool === "apply_patch" && cut1.arguments.edits.length === 1);
const cut2 = ZSParse.salvageCutOff('{"command": "list_dir", "params": {"path": "."');
ok("salvage: two missing closers", cut2 && cut2.tool === "list_dir" && cut2.arguments.path === ".");
ok("salvage refuses mid-string cut", ZSParse.salvageCutOff('{"command": "apply_patch", "params": {"edits": [{"old_text": "elseif x ==') === null);
ok("salvage refuses deep deficit", ZSParse.salvageCutOff('{"command": "apply_patch", "params": {"edits": [{"old_text": "a", "new_text": "b"}') === null);
ok("salvage ignores closed command", ZSParse.salvageCutOff('{"command": "list_commands"}') === null);
ok("salvage refuses trailing comma", ZSParse.salvageCutOff('{"command": "apply_patch", "params": {"edits": [{"old_text": "a"},') === null);
const cutEsc = ZSParse.salvageCutOff('{"command": "run_command", "params": {"command": "echo \\"hi\\""}');
ok("salvage handles escaped quotes", cutEsc && cutEsc.tool === "run_command" && cutEsc.arguments.command === 'echo "hi"');
