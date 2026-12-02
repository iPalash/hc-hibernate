// hc-hibernate mod for herdr-app:
// - Click-to-wake: focusing a hibernated pane wakes its stub automatically.
// - Status strip: shows count of hibernated panes (💤) and total MB freed.
// - Commands: hibernate.hibernate_focused, hibernate.wake_focused,
//   hibernate.wake_all, hibernate.scan_apply.

import { View, div } from "gpui-kit";
import { h_flex } from "gpui-base";
import {
  checking,
  exec,
  focused,
  hc,
  nextCommand,
  notify,
  props,
  run,
  terminals,
  theme,
  window,
} from "herdr";

const WAKE_COOLDOWN_MS = 4000;

function formatMb(mb) {
  if (mb >= 1024) return `${(mb / 1024).toFixed(1)} GB`;
  return `${Math.round(mb)} MB`;
}

function cliBin() {
  const custom = props()?.bin;
  return typeof custom === "string" && custom.trim() ? custom.trim() : "hc-hibernate";
}

function isHibernated(term) {
  return Boolean(term && term.labels && term.labels["hib.kind"]);
}

export default class HibernateMod extends View {
  init(_props, cx) {
    this.lastFocused = focused()?.terminal ?? null;
    this.wakingAt = new Map();
    this.busy = false;
    this.lastMessage = "";

    if (!checking()) {
      cx.spawn(async (cx) => {
        for (;;) {
          const cmd = await nextCommand();
          if (cmd === "hibernate_focused") {
            await this.hibernateFocused(cx);
          } else if (cmd === "wake_focused") {
            await this.wakeFocused(cx);
          } else if (cmd === "wake_all") {
            await this.wakeAll(cx);
          } else if (cmd === "scan_apply") {
            await this.scanApply(cx);
          }
        }
      });
    }
  }

  hibernatedTerminals() {
    return terminals().filter(isHibernated);
  }

  maybeWakeOnFocus(cx) {
    if (checking()) return;
    if (window()?.visible === false) return;

    const cur = focused()?.terminal ?? null;
    if (cur === this.lastFocused) return;
    this.lastFocused = cur;
    if (!cur) return;

    const term = terminals().find((t) => t.address === cur);
    if (!isHibernated(term)) return;

    const now = Date.now();
    const prev = this.wakingAt.get(cur) ?? 0;
    if (now - prev < WAKE_COOLDOWN_MS) return;
    this.wakingAt.set(cur, now);

    cx.spawn(async (cx) => {
      await this.wakeAddress(cur, cx, true);
    });
  }

  async runCli(args) {
    try {
      return await exec(cliBin(), args, { timeout: 30000 });
    } catch (err) {
      return { code: 1, stdout: "", stderr: String(err) };
    }
  }

  async wakeAddress(addr, cx, silent) {
    const res = await this.runCli(["wake", addr]);
    if (res.code !== 0) {
      // Fallback: press Enter directly in the stub if hc-hibernate is not on PATH.
      await hc(["keys", addr, "enter"]).catch(() => null);
    }
    if (!silent) {
      const msg = (res.stdout || res.stderr || `Woke ${addr}`).trim();
      this.lastMessage = msg;
      notify({ title: "Wake", body: msg, level: res.code === 0 ? "info" : "warning" });
    }
    cx.notify();
  }

  async hibernateFocused(cx) {
    if (checking() || this.busy) return;
    const addr = focused()?.terminal;
    if (!addr) {
      notify({ title: "Hibernate", body: "No focused terminal pane.", level: "warning" });
      return;
    }
    this.busy = true;
    this.lastMessage = `Hibernating ${addr}...`;
    cx.notify();
    try {
      const res = await this.runCli(["hibernate", addr, "--force"]);
      const msg = (res.stdout || res.stderr || `Hibernate ${addr}`).trim();
      this.lastMessage = msg;
      notify({
        title: res.code === 0 ? "Hibernated" : "Hibernate skipped",
        body: msg,
        level: res.code === 0 ? "success" : "warning",
      });
    } finally {
      this.busy = false;
      cx.notify();
    }
  }

  async wakeFocused(cx) {
    if (checking()) return;
    const addr = focused()?.terminal;
    if (!addr) return;
    await this.wakeAddress(addr, cx, false);
  }

  async wakeAll(cx) {
    if (checking() || this.busy) return;
    this.busy = true;
    cx.notify();
    try {
      const res = await this.runCli(["wake", "--all"]);
      const msg = (res.stdout || res.stderr || "Woke all hibernated panes").trim();
      this.lastMessage = msg;
      notify({ title: "Wake all", body: msg, level: res.code === 0 ? "info" : "warning" });
    } finally {
      this.busy = false;
      cx.notify();
    }
  }

  async scanApply(cx) {
    if (checking() || this.busy) return;
    this.busy = true;
    this.lastMessage = "Scanning idle agents...";
    cx.notify();
    try {
      const res = await this.runCli(["scan", "--apply"]);
      const msg = (res.stdout || res.stderr || "Scan complete").trim();
      this.lastMessage = msg;
      notify({ title: "Hibernate scan", body: msg, level: res.code === 0 ? "success" : "warning" });
    } finally {
      this.busy = false;
      cx.notify();
    }
  }

  render(cx) {
    this.maybeWakeOnFocus(cx);

    const t = theme();
    const list = this.hibernatedTerminals();
    const freedMb = list.reduce((sum, term) => {
      const val = Number.parseFloat(term.labels?.["hib.rss_mb"] ?? "0");
      return sum + (Number.isFinite(val) ? val : 0);
    }, 0);
    const curAddr = focused()?.terminal ?? null;

    const btn = (id, label, onClick) =>
      div()
        .id(id)
        .px(7)
        .py(2)
        .rounded(4)
        .bg(t.surface)
        .border_1()
        .border_color(t.border)
        .text_size(11)
        .text_color(t.foreground)
        .hover((s) => s.bg(t.hover))
        .on_click(onClick)
        .child(label);

    return h_flex()
      .id("hc-hibernate-bar")
      .size_full()
      .px(12)
      .gap(10)
      .items_center()
      .bg(t.chrome)
      .border_t(1)
      .border_color(t.border)
      .text_size(11.5)
      .text_color(t.muted)
      .child(
        div()
          .flex_none()
          .font_medium()
          .text_color(list.length > 0 ? t.foreground : t.dim)
          .child(
            list.length > 0
              ? `💤 ${list.length} hibernated · ${formatMb(freedMb)} freed`
              : "💤 0 hibernated",
          ),
      )
      .when(list.length > 0, (el) =>
        el.child(
          h_flex()
            .gap(6)
            .items_center()
            .children(
              list.slice(0, 4).map((term) => {
                const title = term.labels?.["hib.title"] || term.address;
                const mb = Number.parseFloat(term.labels?.["hib.rss_mb"] ?? "0");
                const tag = Number.isFinite(mb) && mb > 0 ? `${title} (${Math.round(mb)}M)` : title;
                return div()
                  .id(`hib-chip-${term.address}`)
                  .px(6)
                  .py(1)
                  .rounded(4)
                  .bg(t.surface)
                  .text_size(11)
                  .text_color(t.muted)
                  .hover((s) => s.bg(t.hover).text_color(t.foreground))
                  .on_click(() => run("pane.focus", { terminal: term.address }))
                  .child(`💤 ${tag}`);
              }),
            ),
        ),
      )
      .child(div().flex_1().truncate().text_color(t.dim).child(this.busy ? "Working…" : this.lastMessage))
      .when(Boolean(curAddr), (el) =>
        el.child(
          btn("hib-btn-focus", "Hibernate pane", (_e, cx) => {
            cx.spawn(async (cx) => {
              await this.hibernateFocused(cx);
            });
          }),
        ),
      )
      .when(list.length > 0, (el) =>
        el.child(
          btn("hib-btn-wake-all", "Wake all", (_e, cx) => {
            cx.spawn(async (cx) => {
              await this.wakeAll(cx);
            });
          }),
        ),
      );
  }
}
