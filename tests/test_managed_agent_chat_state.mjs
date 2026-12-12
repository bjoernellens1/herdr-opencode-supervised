import assert from "node:assert/strict";
import test from "node:test";
import {ManagedChatState} from "../context/mods/agent-chat/hos-managed-state.js";

const WORKER = "1".repeat(32) + ":t1";
const INVOCATION = "a".repeat(32);
const HANDLE = "b".repeat(32);
const A = "c".repeat(32);
const B = "d".repeat(32);

function harness(initial = {state: "idle", execution: null}) {
  const calls = [];
  const status = {...initial, output: ""};
  const action = {handle: HANDLE, state: "pending", kind: "send", execution: A};
  const replyScope = {worker: WORKER, invocation: INVOCATION};
  const state = new ManagedChatState(WORKER, async (worker, body) => {
    calls.push({worker, body});
    return {...replyScope, ...(body.op === "status" ? status : action),
            ...(body.op === "execute" ? {state: "applied"} : {})};
  });
  return {state, calls, status, action, replyScope};
}

test("Send preserves exact draft bytes and waits for explicit delivery after approval", async () => {
  const {state, calls, action} = harness();
  await state.refresh();
  const text = "  exact text\n";
  await state.prepare("send", text);
  assert.deepEqual(calls.map(({body}) => body), [
    {op: "status"},
    {op: "prepare", kind: "send", text, invocation: INVOCATION},
  ]);
  assert.equal(state.canExecute(), false);
  await state.execute();
  assert.equal(calls.length, 2);
  action.state = "approved";
  await state.refresh();
  assert.equal(state.canExecute(), true);
  assert.equal(calls.at(-1).body.op, "action");
  await state.execute();
  assert.deepEqual(calls.at(-1).body, {op: "execute", handle: HANDLE, invocation: INVOCATION});
  assert.equal(state.lastSent.text, text);
  assert.equal(state.canExecute(), false);
});

test("Stop uses the originally prepared execution while a different one is visible", async () => {
  const {state, status, action, calls} = harness({state: "running", execution: A});
  action.kind = "stop";
  await state.refresh();
  await state.prepare("stop");
  assert.deepEqual(calls.at(-1).body, {op: "prepare", kind: "stop", execution: A, invocation: INVOCATION});
  status.execution = B;
  action.state = "approved";
  await state.refresh();
  await state.execute();
  assert.deepEqual(calls.at(-1).body, {op: "execute", handle: HANDLE, invocation: INVOCATION});
  assert.equal(state.action.execution, A);
  assert.equal(state.status.execution, B);
});

test("A restarted parent cannot silently rebind an existing panel", async () => {
  const {state, calls, replyScope} = harness();
  await state.refresh();
  await state.prepare("send", "proof");
  replyScope.invocation = "e".repeat(32);
  await state.refresh();
  assert.equal(calls.at(-1).body.invocation, INVOCATION);
  assert.equal(state.reopen, true);
  assert.equal(state.canExecute(), false);
  const count = calls.length;
  await state.refresh();
  assert.equal(calls.length, count);
});

test("A different returned handle disables delivery without replacing the exact action", async () => {
  const {state, action} = harness();
  await state.refresh();
  await state.prepare("send", "proof");
  action.handle = "f".repeat(32);
  action.state = "approved";
  await state.refresh();
  assert.equal(state.unavailable, true);
  assert.equal(state.canExecute(), false);
  assert.equal(state.action.handle, HANDLE);
});

test("An invalid managed route never calls a client", async () => {
  const state = new ManagedChatState("t1", () => assert.fail("unexpected call"));
  await state.refresh();
  await state.prepare("send", "proof");
  assert.equal(state.canExecute(), false);
  await state.execute();
});

test("A single Stop click waits for a background read without changing its execution", async () => {
  for (const observed of [A, B]) {
    const {state, status, action, calls} = harness({state: "running", execution: A});
    action.kind = "stop";
    await state.refresh();
    const call = state.call;
    let finishRead;
    state.call = async (worker, body) => {
      if (body.op === "status") await new Promise((resolve) => { finishRead = resolve; });
      return call(worker, body);
    };
    const refreshing = state.refresh();
    assert.equal(state.canPrepare("stop"), true);
    const clicked = state.prepare("stop");
    assert.equal(calls.some(({body}) => body.op === "prepare"), false);
    status.execution = observed;
    finishRead();
    await Promise.all([refreshing, clicked]);
    if (observed === A) {
      assert.deepEqual(calls.at(-1).body, {op: "prepare", kind: "stop", execution: A, invocation: INVOCATION});
    } else {
      assert.equal(calls.some(({body}) => body.op === "prepare"), false);
      assert.match(state.notice, /terminal changed/);
    }
  }
});
