  managedClick(kind, cx) {
    if (this.managedBusy) return;
    const data = this.managedFixture;
    const ids = kind === "send" ? data.send : data.stop;
    const index = this.managedClicks[kind] || 0;
    const action = ids[index];
    const text = kind === "send" ? (this.input.value() || "").trim() : "";
    if (!action || (kind === "send" && !text)) return;
    this.managedBusy = true;
    cx.spawn(async (cx) => {
      try {
        const result = await exec("/usr/bin/python3", [data.client, data.socket, this.terminal, action, text]);
        if (result.code !== 0) throw new Error("Managed fixture action refused");
        const state = JSON.parse(result.stdout);
        if (state.terminal !== this.terminal || state.action !== action || state.state !== "applied") {
          throw new Error("Managed fixture receipt did not match the explicit action");
        }
        this.managedClicks[kind] = index + 1;
        this.status = state.running ? "working" : "idle";
        if (kind === "send") {
          this.input.set_value("");
          this.managedRows.push({type: "user", text});
        }
        this.managedRows.push({type: "notice", text: state.notice});
        this.setBlocks(assignKeys(this.managedRows, []));
      } catch (error) {
        this.flashNotice(String(error), cx);
      } finally {
        this.managedBusy = false;
        cx.notify();
      }
    });
  }
