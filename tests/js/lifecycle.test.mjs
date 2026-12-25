import test from 'node:test';
import assert from 'node:assert/strict';

import {
  IDLE_COOLDOWN_MS,
  IDLE_STABLE_PASSES,
  allQuiet,
  headLine,
  idleWakeDue,
  idleWakeLine,
  liveWorkers,
  notices,
  replyAwaiting,
  userWaitReminder,
} from '../../pi/board.ts';

const ROSTER = {
  coordinator: { role: 'coordinator', state: 'working' },
  parser: { role: 'worker', state: 'waiting' },
  verifier: { role: 'worker', state: 'waiting' },
};

test('allQuiet needs a live crew that is entirely parked', () => {
  assert.equal(allQuiet(ROSTER), true);
  assert.equal(allQuiet({ ...ROSTER, verifier: { role: 'worker', state: 'working' } }), false);
  assert.equal(allQuiet({ coordinator: { role: 'coordinator', state: 'working' } }), false);
  assert.equal(allQuiet({ ...ROSTER, verifier: { role: 'worker', state: 'killed' } }), true);
});

test('allQuiet ignores a worker the park guard already promised a turn to', () => {
  assert.equal(allQuiet({ ...ROSTER, parser: { role: 'worker', state: 'waiting', park_wake: 12 } }), false);
  assert.equal(liveWorkers({ ...ROSTER, board: { role: 'user', state: 'waiting' } }).length, 2);
});

const GATE = {
  head: 14,
  lastHead: 11,
  lastAt: 1_000_000,
  now: 1_000_000 + IDLE_COOLDOWN_MS,
  stable: IDLE_STABLE_PASSES,
  addressed: false,
};

test('idleWakeDue fires once the board moved and nothing addressed the coordinator', () => {
  assert.equal(idleWakeDue(GATE), true);
});

test('idleWakeDue does not repeat itself for a board that has not moved', () => {
  assert.equal(idleWakeDue({ ...GATE, head: GATE.lastHead }), false);
  assert.equal(idleWakeDue({ ...GATE, head: GATE.lastHead - 3 }), false);
});

test('idleWakeDue waits for the quiet to hold and for the cooldown', () => {
  assert.equal(idleWakeDue({ ...GATE, stable: IDLE_STABLE_PASSES - 1 }), false);
  assert.equal(idleWakeDue({ ...GATE, now: GATE.lastAt + IDLE_COOLDOWN_MS - 1 }), false);
});

test('idleWakeDue stands down when a post already called on the coordinator', () => {
  assert.equal(idleWakeDue({ ...GATE, addressed: true }), false);
});

test('idleWakeLine names the head, the roster and the last post', () => {
  const line = idleWakeLine({
    head: 14,
    since: 11,
    posts: [{ seq: 12, agent: 'parser', text: 'landed' }, { seq: 14, agent: 'verifier', text: '@verifier note', channel: 'api' }],
    roster: '● 0 working  ○ 2 waiting',
  });
  assert.match(line, /^\[idle\] board head #14 · ● 0 working  ○ 2 waiting · nothing addressed you since #11/);
  assert.match(line, /#14 \[verifier\] → @verifier #api  @verifier note$/);
});

test('notices follows the mentions rule by default', () => {
  assert.equal(notices('coordinator', { seq: 3, agent: 'parser', text: '@coordinator done' }, ['main']), true);
  assert.equal(notices('coordinator', { seq: 3, agent: 'parser', text: 'quiet note' }, ['main']), false);
});

test('notices takes every post in view when the session parked on mentions_only false', () => {
  assert.equal(notices('coordinator', { seq: 3, agent: 'parser', text: 'quiet note', channel: 'main' }, ['api'], true), true);
  assert.equal(notices('coordinator', { seq: 3, agent: 'parser', text: 'quiet note', channel: 'api' }, [], true), false);
  assert.equal(notices('coordinator', { seq: 3, agent: 'coordinator', text: 'my own post' }, ['main'], true), false);
});

test('notices keeps a cross-channel mention when mentions_only is false (verify-mech #22)', () => {
  const mention = { seq: 9, agent: 'parser', text: '@coordinator done', channel: 'design' };
  assert.equal(notices('coordinator', mention, ['main'], false), true);
  assert.equal(notices('coordinator', mention, ['main'], true), true);
  assert.equal(notices('worker-1', { ...mention, text: '@worker-1 done' }, ['main'], true), true);
  assert.equal(notices('coordinator', { ...mention, text: '@all done' }, ['main'], true), true);
});

test('notices widens with the view only for posts that named nobody', () => {
  const quiet = { seq: 9, agent: 'parser', text: 'quiet note', channel: 'design' };
  assert.equal(notices('coordinator', quiet, ['main'], true), false);
  assert.equal(notices('coordinator', quiet, ['main', 'design'], true), true);
  assert.equal(notices('coordinator', quiet, ['main', 'design'], false), false);
  assert.equal(notices('coordinator', { ...quiet, text: 'fyi @coordinator heads up' }, ['main', 'design'], true), true);
});

test('headLine reports the board position in one line', () => {
  assert.equal(headLine(12, 9), '[board] head #12, read #9 (3 unseen)');
  assert.equal(headLine(12, 12), '[board] head #12, read #12');
});

test('replyAwaiting opens on a user message and closes on visible assistant text', () => {
  assert.equal(replyAwaiting(false, { role: 'user', content: [{ type: 'text', text: 'how far along?' }] }), true);
  assert.equal(replyAwaiting(true, { role: 'assistant', content: [{ type: 'text', text: 'two of three done' }] }), false);
  assert.equal(replyAwaiting(true, { role: 'assistant', content: [{ type: 'toolCall', id: 't', name: 'read_board' }] }), true);
  assert.equal(replyAwaiting(true, { role: 'toolResult', content: [{ type: 'text', text: '{}' }] }), true);
});

test('replyAwaiting ignores the board injections this session makes itself', () => {
  assert.equal(replyAwaiting(false, { role: 'custom', customType: 'openswarm_board', content: [{ type: 'text', text: '#9 [w] done' }] }), false);
  assert.equal(replyAwaiting(true, { role: 'custom', customType: 'openswarm_head', content: [{ type: 'text', text: '[board] head #9, read #8' }] }), true);
});

test('userWaitReminder blocks a park while the user is unanswered', () => {
  assert.match(userWaitReminder(true), /\[wait-skipped\]/);
  assert.equal(userWaitReminder(false), '');
});
