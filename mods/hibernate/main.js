// hc-hibernate mod for herdr-app:
// - Click-to-wake: focusing a hibernated pane wakes its stub automatically.
// - Auto-hibernate toggle: persisted in shared state (default off), runs
//   `hc-hibernate --idle-minutes <N> scan --apply` every `interval_minutes`
//   via cx.timer with a shared lock so only one copy scans across layouts/windows.
// - Status strip: shows 💤 count + MB freed, auto: on/off toggle, last scan result,
//   focus chips, and Hibernate / Wake all buttons.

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
  setShared,
  shared,
  terminals,
  theme,
  window,
} from "herdr";

const WAKE_COOLDOWN_MS = 4000;
const TICK_MS = 30_000;
const LOCK_TTL_MS = 90_000;

const SHARED_AUTO_KEY = "hc_hibernate.auto";
const SHARED_ARMED_AT_KEY = "hc_hibernate.armed_at";
const SHARED_LAST_SCAN_KEY = "hc_hibernate.last_scan";
const SHARED_SCAN_LOCK_KEY = "hc_hibernate.scan_lock";

function formatMb(mb) {
  if (mb >= 1024) return `${(mb / 1024).toFixed(1)} GB`;
  return `${Math.round(mb)} MB`;
}

function formatClock(ms) {
  if (!Number.isFinite(ms)) return "";
  const d = new Date(ms);
  const hh = String(d.getHours()).padStart(2, "0");
  const mm = String(d.getMinutes()).padStart(2, "0");
  return `${hh}:${mm}`;
}

function positiveProp(name, fallback) {
  const raw = props()?.[name];
  const val = typeof raw === "number" ? raw : Number.parseFloat(String(raw ?? ""));
  return Number.isFinite(val) && val > 0 ? val : fallback;
}

function cliBin() {
  const custom = props()?.bin;
  return typeof custom === "string" && custom.trim() ? custom.trim() : "hc-hibernate";
}

function isHibernated(term) {
  return Boolean(term && term.labels && term.labels["hib.kind"]);
}

function parseScanOutput(stdout) {
  let hibernated = 0;
  let freedMb = 0;
  for (const line of String(stdout ?? "").split("\n")) {
    const m = /hibernated\b.*freed\s+~?([0-9]+(?:\.[0-9]+)?)\s*MB/i.exec(line);
    if (m) {
      hibernated += 1;
      const mb = Number.parseFloat(m[1]);
      if (Number.isFinite(mb)) freedMb += mb;
    }
  }
  return { hibernated, freedMb: Math.round(freedMb * 10) / 10 };
}

export default class HibernateMod extends View {
  init(_props, cx) {
    this.instanceId = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    this.lastFocused = focused()?.terminal ?? null;
    this.wakingAt = new Map();
    this.busy = false;
    this.scanning = false;
    this.lastMessage = "";

    if (!checking()) {
      // Command palette / keybinding listener (stops automatically on reload/unload).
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
            await this.runScan(cx, true);
          } else if (cmd === "toggle_auto") {
            this.toggleAuto(cx);
          }
        }
      });

      // Gentle repeating timer owned by this build's cx; stops cleanly on hot-reload.
      cx.timer.every(TICK_MS, (cx) => {
        this.maybeAutoScan(cx);
      });
    }
  }

  autoEnabled() {
    return shared(SHARED_AUTO_KEY) === true;
  }

  intervalMinutes() {
    return positiveProp("interval_minutes", 15);
  }

  idleMinutes() {
    return positiveProp("idle_minutes", 30);
  }

  lastScan() {
    const val = shared(SHARED_LAST_SCAN_KEY);
    return val && typeof val === "object" ? val : null;
  }

  toggleAuto(cx) {
    if (checking()) return;
    const next = !this.autoEnabled();
    setShared(SHARED_AUTO_KEY, next);
    if (next) {
      setShared(SHARED_ARMED_AT_KEY, Date.now());
    }
    notify({
      title: "Auto-hibernate",
      body: next
        ? `On: scanning every ${this.intervalMinutes()}m (idle >= ${this.idleMinutes()}m).`
        : "Off.",
      level: "info",
    });
    cx.notify();
  }

  maybeAutoScan(cx) {
    if (checking() || !this.autoEnabled() || this.scanning || this.busy) return;
    const now = Date.now();
    const intervalMs = this.intervalMinutes() * 60_000;

    const last = this.lastScan();
    const armedAt = Number(shared(SHARED_ARMED_AT_KEY) ?? 0);
    const baseline = Math.max(Number(last?.at ?? 0), Number.isFinite(armedAt) ? armedAt : 0);
    if (baseline > 0 && now - baseline < intervalMs) return;

    const lock = shared(SHARED_SCAN_LOCK_KEY);
    if (lock && typeof lock === "object" && lock.owner !== this.instanceId && now - Number(lock.at ?? 0) < LOCK_TTL_MS) {
      return;
    }

    cx.spawn(async (cx) => {
      await this.runScan(cx, false);
    });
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
      return await exec(cliBin(), args, { timeout: 60_000 });
    } catch (err) {
      return { code: 1, stdout: "", stderr: String(err) };
    }
  }

  async wakeAddress(addr, cx, silent) {
    const res = await this.runCli(["wake", addr]);
    if (res.code !== 0) {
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

  async runScan(cx, interactive) {
    if (checking() || this.scanning) return;
    const now = Date.now();
    const existingLock = shared(SHARED_SCAN_LOCK_KEY);
    if (
      existingLock &&
      typeof existingLock === "object" &&
      existingLock.owner !== this.instanceId &&
      now - Number(existingLock.at ?? 0) < LOCK_TTL_MS
    ) {
      return;
    }

    setShared(SHARED_SCAN_LOCK_KEY, { owner: this.instanceId, at: now });
    const confirmed = shared(SHARED_SCAN_LOCK_KEY);
    if (!confirmed || confirmed.owner !== this.instanceId) {
      return;
    }

    this.scanning = true;
    if (interactive) {
      this.busy = true;
      this.lastMessage = "Scanning idle agents...";
    }
    cx.notify();
    try {
      const res = await this.runCli(["--idle-minutes", String(this.idleMinutes()), "scan", "--apply"]);
      const parsed = parseScanOutput(res.stdout);
      const record = {
        at: Date.now(),
        hibernated: parsed.hibernated,
        freedMb: parsed.freedMb,
        ok: res.code === 0,
      };
      setShared(SHARED_LAST_SCAN_KEY, record);

      const summary =
        res.code !== 0
          ? (res.stderr || res.stdout || "Scan failed").trim()
          : parsed.hibernated > 0
            ? `Hibernated ${parsed.hibernated} (${formatMb(parsed.freedMb)})`
            : "No eligible panes";
      this.lastMessage = summary;

      if (interactive || parsed.hibernated > 0 || res.code !== 0) {
        notify({
          title: interactive ? "Hibernate scan" : "Auto-hibernate",
          body: summary,
          level: res.code === 0 ? (parsed.hibernated > 0 ? "success" : "info") : "warning",
        });
      }
    } finally {
      const curLock = shared(SHARED_SCAN_LOCK_KEY);
      if (curLock && curLock.owner === this.instanceId) {
        setShared(SHARED_SCAN_LOCK_KEY, null);
      }
      this.scanning = false;
      this.busy = false;
      cx.notify();
    }
  }

  formatLastScanLabel(last) {
    if (!last || !Number.isFinite(Number(last.at))) return "";
    const clock = formatClock(Number(last.at));
    if (!last.ok) return `scan ${clock}: err`;
    if (Number(last.hibernated) > 0) {
      return `scan ${clock}: ${last.hibernated} hib (${formatMb(Number(last.freedMb ?? 0))})`;
    }
    return `scan ${clock}: 0 hib`;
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
    const autoOn = this.autoEnabled();
    const lastScanText = this.formatLastScanLabel(this.lastScan());

    const btn = (id, label, onClick, active = false) =>
      div()
        .id(id)
        .px(7)
        .py(2)
        .rounded(4)
        .bg(active ? t.selected : t.surface)
        .border_1()
        .border_color(active ? t.accent : t.border)
        .text_size(11)
        .text_color(active ? t.foreground : t.muted)
        .hover((s) => s.bg(t.hover).text_color(t.foreground))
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
      .child(
        btn(
          "hib-btn-auto",
          autoOn ? "auto: on" : "auto: off",
          (_e, cx) => this.toggleAuto(cx),
          autoOn,
        ),
      )
      .when(Boolean(lastScanText), (el) =>
        el.child(div().flex_none().text_size(11).text_color(t.dim).child(lastScanText)),
      )
      .when(list.length > 0, (el) =>
        el.child(
          h_flex()
            .gap(6)
            .items_center()
            .children(
              list.slice(0, 3).map((term) => {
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
      .child(
        div()
          .flex_1()
          .truncate()
          .text_color(t.dim)
          .child(this.scanning ? "Scanning…" : this.busy ? "Working…" : this.lastMessage),
      )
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
