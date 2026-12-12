// The server owns authorization. This model never sends an approval or a raw terminal action.
const WORKER = /^[a-f0-9]{32}:t[0-9a-z]+$/;
const ID = /^[a-f0-9]{32}$/;
const TURN_STATES = new Set(["idle", "starting", "running", "stopping", "draining", "finished", "uncertain"]);
const ACTION_STATES = new Set(["pending", "approved", "reserved", "applied", "absent", "uncertain"]);
const SETTLED = new Set(["applied", "absent", "uncertain"]);

export class ManagedChatState {
  constructor(worker, call) {
    this.worker = typeof worker === "string" && WORKER.test(worker) ? worker : null;
    this.call = call;
    this.invocation = null;
    this.status = null;
    this.action = null;
    this.lastSent = null;
    this.busy = false;
    this.refreshing = null;
    this.unavailable = false;
    this.reopen = false;
    this.notice = null;
  }

  async request(body) {
    const request = this.invocation ? {...body, invocation: this.invocation} : body;
    const result = await this.call(this.worker, request);
    if (!result || result.worker !== this.worker || typeof result.invocation !== "string" || !ID.test(result.invocation)
        || (this.invocation !== null && result.invocation !== this.invocation)) {
      this.reopen = true;
      throw new Error("Managed Chat registration changed");
    }
    return result;
  }

  async perform(task) {
    if (this.busy || !this.worker || this.reopen) return;
    this.busy = true;
    this.notice = null;
    try {
      await this.refreshing;
      if (this.unavailable || this.reopen || !this.status) return;
      const result = await task();
      this.unavailable = false;
      return result;
    } catch (_error) {
      this.unavailable = true;
      this.status = null;
    } finally {
      this.busy = false;
    }
  }

  refresh() {
    if (this.busy || this.refreshing || !this.worker || this.reopen) return;
    this.refreshing = this.readStatus().finally(() => { this.refreshing = null; });
    return this.refreshing;
  }

  async readStatus() {
    try {
      const result = await this.request({op: "status"});
      if (!TURN_STATES.has(result.state)
          || !(result.execution === null || (typeof result.execution === "string" && ID.test(result.execution)))
          || typeof result.output !== "string") {
        throw new Error("Invalid managed turn status");
      }
      this.invocation = result.invocation;
      this.status = result;
      if (this.action && !SETTLED.has(this.action.state)) {
        const action = await this.request({op: "action", handle: this.action.handle});
        this.setAction(action, this.action);
      }
      this.unavailable = false;
    } catch (_error) {
      this.unavailable = true;
      this.status = null;
    }
  }

  canPrepare(kind, text) {
    return !this.busy && this.preparable(kind, text);
  }

  preparable(kind, text) {
    if (!this.status || this.reopen || this.unavailable
        || (this.action && (!SETTLED.has(this.action.state) || this.action.state === "uncertain"))) return false;
    if (kind === "stop") return this.status.state === "running" && ID.test(this.status.execution);
    return kind === "send" && (this.status.state === "idle" || this.status.state === "finished")
      && typeof text === "string" && Boolean(text.trim()) && text.length <= 24000 && !text.includes("\0");
  }

  async prepare(kind, text) {
    if (!this.canPrepare(kind, text)) return;
    const expected = {kind, text: kind === "send" ? text : null};
    const fields = kind === "send" ? {text} : {execution: this.status.execution};
    return this.perform(async () => {
      if (!this.preparable(kind, text) || (kind === "stop" && fields.execution !== this.status.execution)) {
        this.notice = "The terminal changed before this action could be prepared.";
        return;
      }
      const action = await this.request({op: "prepare", kind, ...fields});
      if (action.state !== "pending" || (kind === "stop" && action.execution !== fields.execution)) {
        throw new Error("Prepared action differs from the requested turn");
      }
      this.setAction(action, expected);
    });
  }

  setAction(result, expected) {
    if (typeof result.handle !== "string" || !ID.test(result.handle) || typeof result.execution !== "string"
        || !ID.test(result.execution) || !ACTION_STATES.has(result.state) || result.kind !== expected.kind
        || (expected.handle && (result.handle !== expected.handle || result.execution !== expected.execution))) {
      throw new Error("Managed action differs from the requested handle");
    }
    this.action = {handle: result.handle, kind: result.kind, execution: result.execution,
                   state: result.state, text: expected.text};
    if (this.action.kind === "send" && this.action.state === "applied") this.lastSent = this.action;
  }

  canExecute() {
    return Boolean(this.status && !this.busy && !this.unavailable && !this.reopen && this.action?.state === "approved");
  }

  async execute() {
    if (!this.canExecute()) return;
    const expected = this.action;
    return this.perform(async () => {
      if (this.action?.handle !== expected.handle || this.action.state !== "approved") {
        this.notice = "The selected action is no longer ready for delivery.";
        return;
      }
      const action = await this.request({op: "execute", handle: expected.handle});
      this.setAction(action, expected);
    });
  }
}
