import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { ACTIONS, SWARM_PARAMETERS, READ_BOARD_PARAMETERS } from "../../pi/swarm.ts";
import { postCommand, concerns, notices } from "../../pi/board.ts";
const root = fileURLToPath(new URL("../../", import.meta.url));
const server = readFileSync(root + "src/openswarm/server.py", "utf8");
const piSource = readFileSync(root + "pi/swarm.ts", "utf8");

/** The parameter names of a multi-line python def, read off its signature. */
function signature(head) {
  const start = server.indexOf(head);
  assert.notEqual(start, -1, `${head} not found in server.py`);
  const body = server.slice(start, server.indexOf(") -> str:", start));
  return [...body.matchAll(/[(,]\s*([a-z_][a-z0-9_]*)\s*:/g)].map((m) => m[1]);
}

/** The parameter names of a board def, each of which fits on one line. */
function inline(head) {
  return [...server.matchAll(new RegExp(`${head}\\(([^)]*)\\)`, "g"))]
    .flatMap((m) => m[1].split(","))
    .map((part) => part.trim().split(":")[0].trim())
    .filter((word) => /^[a-z_]+$/.test(word));
}

/** The property keys one registered Pi tool declares, read off its own block. */
function piProperties(name) {
  const start = piSource.indexOf(`name: "${name}"`);
  assert.notEqual(start, -1, `${name} is not registered`);
  const body = piSource.slice(start, piSource.indexOf("required:", start));
  return [...body.matchAll(/^ {8}([a-z_]+): \{ type/gm)].map((m) => m[1]);
}

const mcpActions = [...server.matchAll(/action: Literal\[([^\]]*)\]/g)]
  .flatMap((m) => m[1].split(",").map((word) => word.trim().replace(/^"|"$/g, "")).filter(Boolean));

test("the MCP action list is on the surface, and the only extras are CLI verbs", () => {
  assert.ok(mcpActions.length >= 13, `parsed ${mcpActions.length} actions from server.py`);
  assert.deepEqual(mcpActions.filter((action) => !ACTIONS.includes(action)), []);
  assert.deepEqual(ACTIONS.filter((action) => !mcpActions.includes(action)).sort(), ["new-swarm", "stop"]);
});

test("the swarm tool declares every MCP parameter", () => {
  const mcp = signature("def swarm(action:");
  assert.ok(mcp.length >= 18, `parsed ${mcp.length} parameters from server.py: ${mcp.join(",")}`);
  const declared = Object.keys(SWARM_PARAMETERS.properties);
  assert.deepEqual(mcp.filter((param) => !declared.includes(param)), []);
});

test("read_board declares exactly the MCP board parameters", () => {
  assert.deepEqual(Object.keys(READ_BOARD_PARAMETERS.properties).sort(), [...new Set(inline("def read_board"))].sort());
});

test("post_message and swarm_wait declare every MCP parameter", () => {
  const pairs = [["post_message", inline("def post_message")], ["swarm_wait", inline("async def swarm_wait")]];
  for (const [name, mcp] of pairs) {
    const declared = piProperties(name);
    assert.deepEqual([...new Set(mcp)].filter((param) => !declared.includes(param)), [], `${name} hides a parameter`);
  }
});

const boardSource = readFileSync(root + "pi/board.ts", "utf8");

const WAKE_CASES = [
  { seq: 9, agent: "parser", text: "@coordinator done", channel: "design" },
  { seq: 10, agent: "parser", text: "quiet note", channel: "design" },
  { seq: 11, agent: "parser", text: "@worker-1 look here", channel: "main" },
  { seq: 12, agent: "parser", text: "fyi @coordinator heads up", channel: "api" },
  { seq: 13, agent: "coordinator", text: "@coordinator echoing my own post", channel: "main" },
];

test("anyPost only adds posts to notice and never replaces the mention rule", () => {
  for (const name of ["coordinator", "worker-1"]) {
    for (const channels of [["main"], ["main", "design"], []]) {
      for (const post of WAKE_CASES) {
        if (concerns(name, post, channels)) {
          assert.equal(notices(name, post, channels, true), true, `${name} lost a mention in #${post.channel}`);
        }
      }
    }
  }
  const noticesBody = boardSource.slice(
    boardSource.indexOf("export function notices("),
    boardSource.indexOf("export function headLine"),
  );
  assert.doesNotMatch(noticesBody, /if \(!anyPost\) return concerns/, "anyPost must add to the rule, not replace it");
});

test("a post is always assembled by postCommand, never with the swarm in front of the text", () => {
  assert.equal((piSource.match(/cliCommand\("post"/g) || []).length, 0);
  assert.deepEqual(postCommand("s1", "hello", { json: true }), ["post", "--json", "--swarm", "s1", "--", "hello"]);
});
