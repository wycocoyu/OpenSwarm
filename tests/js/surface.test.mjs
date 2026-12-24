import test from 'node:test';
import assert from 'node:assert/strict';

import { oneSurface } from '../../pi/swarm.ts';

/** The shape ToolLoadout hands a prepareLoadout hook, with only the members it reads. */
const loadout = (...names) => ({
  declared: names.map((name) => ({ name })),
  callable: names.map((name) => ({ name })),
  registered: names.map((name) => ({ name })),
});

test('oneSurface hides the MCP copy of the board tools', () => {
  const changes = oneSurface(loadout('swarm', 'mcp__openswarm__swarm', 'mcp__openswarm__read_board', 'bash'));
  assert.deepEqual(changes?.hiddenDeclarations, ['mcp__openswarm__swarm', 'mcp__openswarm__read_board']);
});

test('oneSurface leaves a session with one board surface alone', () => {
  assert.equal(oneSurface(loadout('swarm', 'post_message', 'bash', 'mcp__radius__search')), undefined);
});

test('oneSurface matches the server name, not a server whose name merely starts with it', () => {
  assert.equal(oneSurface(loadout('mcp__openswarmy__swarm')), undefined);
});
