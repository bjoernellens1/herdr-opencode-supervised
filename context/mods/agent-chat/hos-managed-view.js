import {div} from "gpui-kit";
import {h_flex, v_flex, Textarea, TextareaState} from "gpui-base";
import {checking, exec, theme} from "herdr";
import {CLIENT} from "./hos-managed-config.js";
import {ManagedChatState} from "./hos-managed-state.js";

async function callParent(worker, body) {
  // Herdr's exec takes an argv array. It has no stdin option in the pinned app.
  const result = await exec(CLIENT, ["request", "--worker", worker, "--json", JSON.stringify(body)], {timeout: 30_000});
  const response = JSON.parse(result.stdout);
  if (result.code !== 0 || response?.ok !== true) throw new Error("Managed Chat request refused");
  return response.result;
}

function syncDraft(view) {
  const sent = view.hosManaged.lastSent;
  if (!sent || sent.handle === view.hosDisplayedSend) return;
  view.hosDisplayedSend = sent.handle;
  if (view.hosInput.value() === sent.text) view.hosInput.set_value("");
}

function run(view, cx, fn) {
  cx.spawn(async (cx) => {
    const operation = fn();
    cx.notify();
    await operation;
    syncDraft(view);
    cx.notify();
  });
}

export function initHosManaged(view, worker, cx) {
  const state = view.hosManaged = new ManagedChatState(worker, callParent);
  view.hosFocus = cx.focus_handle();
  view.hosInput = TextareaState.new({placeholder: "Message for operator approval", value: "", rows: 1});
  view.hosInput.set_auto_grow(1, 8);
  view.hosInput.set_soft_wrap(true);
  view.hosInput.on("change", (_event, cx) => cx.notify());
  if (checking() || !state.worker) return;
  const refresh = (cx) => run(view, cx, () => state.refresh());
  refresh(cx);
  cx.timer.every(1000, refresh);
}

function button(id, label, enabled, t, action) {
  return div().id(id).h(32).px(12).rounded(8).flex().items_center()
    .bg(enabled ? t.solid : t.raised).text_color(enabled ? t.solid_foreground : t.dim)
    .when(enabled, (el) => el.cursor_pointer().on_click((_event, cx) => action(cx)))
    .child(label);
}

function statusLabel(state) {
  if (!state.worker) return "A registered HOS terminal is required.";
  if (state.reopen) return "This HOS session changed. Reopen this panel.";
  if (state.unavailable) return "Managed Chat is unavailable.";
  if (!state.status) return "Connecting to the registered HOS terminal…";
  if (state.status.state === "uncertain") return "The current action needs operator reconciliation.";
  return {
    idle: "Ready", starting: "Starting…", running: "Working…",
    stopping: "Stopping…", draining: "Finishing…", finished: "Finished",
  }[state.status.state];
}

function actionLabel(action) {
  switch (action.state) {
    case "pending": return "Awaiting operator approval";
    case "approved": return "Approved for delivery";
    case "reserved": return "Delivery in progress";
    case "applied": return "Delivered";
    case "absent": return "The action had no effect";
    case "uncertain": return "Delivery needs operator reconciliation";
  }
}

export function renderHosManaged(view) {
  const t = theme();
  const state = view.hosManaged;
  const text = view.hosInput.value();
  const feed = v_flex().id("hos-managed-feed").flex_1().min_h(0).overflow_y_scroll().gap(12);
  if (state.lastSent) {
    feed.child(div().rounded(10).p(12).bg(t.selected).text_color(t.foreground).child(state.lastSent.text));
  }
  if (state.status?.output) {
    feed.child(div().p(4).text_color(t.foreground).child(state.status.output));
  }
  const composer = v_flex().gap(8).p(12).rounded(12).border_1().border_color(t.border).bg(t.raised)
    .child(Textarea.new(view.hosInput).id("hos-managed-draft").w_full())
    .child(h_flex().gap(8)
      .child(button("hos-managed-send", "Send", state.canPrepare("send", text), t,
        (cx) => run(view, cx, () => state.prepare("send", view.hosInput.value()))))
      .child(button("hos-managed-stop", "Stop", state.canPrepare("stop"), t,
        (cx) => run(view, cx, () => state.prepare("stop")))));
  if (state.action) {
    composer.child(h_flex().gap(8).items_center()
      .child(div().text_size(12).text_color(t.dim).child(actionLabel(state.action)))
      .child(div().text_size(12).text_color(t.dim).child(state.action.handle))
      .when(state.action.state === "pending", (el) => el.child(button(
        "hos-managed-copy", "Copy handle", true, t, (cx) => cx.write_to_clipboard(state.action.handle))))
      .when(state.action.state === "approved", (el) => el.child(button(
        "hos-managed-deliver", "Deliver approved action", state.canExecute(), t,
        (cx) => run(view, cx, () => state.execute())))));
  }
  return v_flex().id("hos-managed-view").track_focus(view.hosFocus).size_full().items_center().p(16).bg(t.background)
    .child(v_flex().w_full().max_w(760).min_h(0).flex_1().gap(12)
      .child(h_flex().gap(8).items_center()
        .child(div().font_semibold().text_color(t.foreground).child("Managed Agent Chat"))
        .when(Boolean(state.worker), (el) => el.child(div().text_size(12).text_color(t.dim).child(state.worker))))
      .child(div().text_size(12).text_color(t.dim).child(statusLabel(state)))
      .when(Boolean(state.notice), (el) => el.child(div().text_size(12).text_color(t.dim).child(state.notice)))
      .child(feed)
      .child(composer));
}
