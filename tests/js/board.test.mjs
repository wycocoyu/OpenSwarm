import test from 'node:test';
import assert from 'node:assert/strict';

import {
  OPENSWARM_BIN,
  cliCommand,
  parseJson,
  renderPost,
  rosterLine,
  concerns,
  readNew,
} from '../../pi/board.ts';

test('OPENSWARM_BIN follows the env or defaults', () => {
  assert.equal(OPENSWARM_BIN, process.env.OPENSWARM_BIN ?? 'openswarm');
  assert.ok(typeof OPENSWARM_BIN === 'string' && OPENSWARM_BIN.length > 0);
});

test('cliCommand builds argv with positional args then flags', () => {
  assert.deepEqual(
    cliCommand('post', ['@coordinator [done] ok'], { json: true, as: 'w' }),
    ['post', '@coordinator [done] ok', '--json', '--as', 'w'],
  );
  assert.deepEqual(cliCommand('status'), ['status']);
});

test('cliCommand drops false and undefined opts and keeps falsy strings and numbers', () => {
  const argv = cliCommand('read', ['abc123'], {
    json: false,
    status: undefined,
    limit: 0,
    channel: '',
    'any-post': true,
  });
  assert.deepEqual(argv, ['read', 'abc123', '--limit', '0', '--channel', '', '--any-post']);
});

test('cliCommand never shell-quotes, so shell metacharacters stay one argv entry', () => {
  const argv = cliCommand('post', ['a; rm -rf / `x`'], { json: true });
  assert.deepEqual(argv, ['post', 'a; rm -rf / `x`', '--json']);
  assert.ok(!argv.some((part) => /["'\\]/.test(part)));
});

test('parseJson returns the value', () => {
  assert.deepEqual(parseJson('{"seq": 7, "wakes": ["board"]}\n'), { seq: 7, wakes: ['board'] });
});

test('parseJson throws with the last 200 characters in the message', () => {
  const noise = 'traceback junk '.repeat(40);
  const broken = `${noise}{"seq": `;
  assert.throws(() => parseJson(broken), (err) => {
    assert.ok(err instanceof Error);
    assert.match(err.message, /JSON/);
    assert.ok(err.message.includes(broken.slice(-200)));
    assert.ok(err.message.length < broken.length);
    return true;
  });
  assert.throws(() => parseJson(''), Error);
});

test('renderPost shows a main-channel post as one line', () => {
  assert.equal(renderPost({ seq: 12, agent: 'w', text: '@coordinator [done] ok', channel: 'main' }),
    '#12 [w] → @coordinator  @coordinator [done] ok');
});

test('renderPost names a non-main channel and sorts mentions', () => {
  assert.equal(renderPost({ seq: 3, agent: 'board', text: '@reviewer and @author ready', channel: 'conv' }),
    '#3 [board] → @author @reviewer #conv  @reviewer and @author ready');
});

test('renderPost collapses newlines to one space and drops the arrow without mentions', () => {
  const line = renderPost({ seq: 9, agent: 'r', text: 'line one\n\nline two  ' });
  assert.equal(line, '#9 [r]  line one line two');
});

test('rosterLine counts states and skips the coordinator', () => {
  const line = rosterLine({
    members: {
      coordinator: { role: 'coordinator', state: 'working' },
      board: { role: 'worker', state: 'working' },
      mgmt: { role: 'worker', state: 'starting' },
      scribe: { role: 'worker', state: 'waiting' },
      verify: { role: 'worker', state: 'waiting' },
      old: { role: 'worker', state: 'killed' },
    },
  });
  assert.equal(line, '● 1 working  ◐ 1 starting  ○ 2 waiting  × 1 killed');
  assert.equal(rosterLine({ members: { coordinator: { role: 'coordinator', state: 'working' } } }), '(no workers)');
});

test('rosterLine also reads the openswarm status --json payload, where members is a list', () => {
  assert.equal(rosterLine({ members: [
    { name: 'coordinator', role: 'coordinator', state: 'working' },
    { name: 'board', role: 'worker', state: 'waiting' },
    { name: 'ext', role: 'worker', state: 'waiting' },
  ] }), '● 0 working  ◐ 0 starting  ○ 2 waiting  × 0 killed');
});

test('concerns ignores the member own post', () => {
  assert.equal(concerns('board', { agent: 'board', text: '@board ping' }), false);
});

test('concerns wakes on a plain mention but not on another name', () => {
  assert.equal(concerns('board', { agent: 'coordinator', text: '@board check this' }), true);
  assert.equal(concerns('board', { agent: 'coordinator', text: '@mgmt check this' }), false);
  assert.equal(concerns('board', { agent: 'user', text: '@all heads up' }), true);
});

test('concerns treats a name after fyi as informing only', () => {
  assert.equal(concerns('board', { agent: 'mgmt', text: 'landed. fyi @board' }), false);
  assert.equal(concerns('board', { agent: 'mgmt', text: '@coordinator done, fyi @board' }), false);
  assert.equal(concerns('board', { agent: 'mgmt', text: 'fyi @coordinator: @board please review' }), true);
});

test('concerns reaches a numbered member through its group prefix', () => {
  assert.equal(concerns('tester-2', { agent: 'coordinator', text: '@tester your slice' }), true);
  assert.equal(concerns('tester-2', { agent: 'coordinator', text: '@tester-3 your slice' }), false);
});

test('concerns wakes a subscribed @#channel and nothing else', () => {
  assert.equal(concerns('board', { agent: 'mgmt', text: '@#api please look' }, ['api', 'main']), true);
  assert.equal(concerns('board', { agent: 'mgmt', text: '@#web please look' }, ['api']), false);
  assert.equal(concerns('board', { agent: 'mgmt', text: '@#main please look' }, ['main']), false);
  assert.equal(concerns('board', { agent: 'mgmt', text: 'fyi @#api note' }, ['api']), false);
});

test('readNew skips blank and corrupt lines and returns seq > since ascending', () => {
  const board = [
    '{"seq": 1, "agent": "coordinator", "text": "start", "channel": "main"}',
    '',
    'not json at all',
    '{"seq": 5, "agent": "board", "text": "later"}',
    '   ',
    '{"seq": 3, "agent": "mgmt", "text": "middle", "channel": "api"}',
    '',
  ].join('\n');
  assert.deepEqual(readNew(board, 0).map((m) => m.seq), [1, 3, 5]);
  assert.deepEqual(readNew(board, 0)[1], { seq: 3, agent: 'mgmt', text: 'middle', channel: 'api' });
  assert.deepEqual(readNew(board, 3).map((m) => m.seq), [5]);
  assert.deepEqual(readNew('', 0), []);
  assert.deepEqual(readNew('{"seq": "x", "agent": "a", "text": "t"}', 0), []);
});
