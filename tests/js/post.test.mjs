import test from 'node:test';
import assert from 'node:assert/strict';

import { cliCommand, postCommand } from '../../pi/board.ts';

test('postCommand binds the swarm with a named flag and puts the text after --', () => {
  assert.deepEqual(
    postCommand('abc123', '@coordinator [done] tests green', { json: true }),
    ['post', '--json', '--swarm', 'abc123', '--', '@coordinator [done] tests green'],
  );
});

test('postCommand keeps a leading-dash post bound to the swarm (issue #25)', () => {
  const argv = postCommand('abc123', '- item one\n- item two', { json: true, as: 'coordinator' });
  assert.deepEqual(argv, [
    'post', '--json', '--as', 'coordinator', '--swarm', 'abc123', '--', '- item one\n- item two',
  ]);
  const dash = argv.indexOf('- item one\n- item two');
  assert.ok(argv.slice(0, dash).includes('abc123'), 'the swarm id must travel before the text');
  assert.equal(argv[dash - 1], '--');
});

test('postCommand takes the same shape whatever the text starts with', () => {
  const shapes = ['- bullet', '--swarm other', 'plain', '@name hi'].map((text) =>
    postCommand('abc123', text, { json: true }).filter((part) => part !== text).join(' '),
  );
  assert.deepEqual(shapes, new Array(4).fill(shapes[0]));
});

test('postCommand with no bound swarm leaves the id out and still guards the text', () => {
  assert.deepEqual(postCommand('', '- item', { json: true }), ['post', '--json', '--', '- item']);
});

test("cliCommand repeats a flag once per array item", () => {
  assert.deepEqual(
    cliCommand("add", ["abc123"], { name: ["a", "b"], tasks: ["x"], channel: [], json: true }),
    ["add", "abc123", "--name", "a", "--name", "b", "--tasks", "x", "--json"],
  );
});

test("cliCommand hands a list flag its values once, because a repeat would replace them", () => {
  assert.deepEqual(
    cliCommand("read", ["abc123"], { seqs: [3, 4, 5], json: true }),
    ["read", "abc123", "--seqs", "3", "4", "5", "--json"],
  );
});
