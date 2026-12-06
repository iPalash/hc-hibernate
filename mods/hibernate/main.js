// hc-hibernate mod for herdr-app (full-tab view):
// - Click-to-wake while hidden: 1s cx.timer polls focused() + render(), guarded by a
//   shared wake lock so only one copy wakes a pane across tabs/layouts/windows.
// - Auto-hibernate toggle: persisted in shared state (default off), runs
//   `hc-hibernate --idle-minutes <N> scan --apply` every `interval_minutes`,
//   guarded by a shared scan lock so only one copy scans.
// - Full-tab layout: auto toggle + interval/idle settings, last scan result,
//   total MB freed, and one row per 💤 pane with title, space/tab, hibernated-at,
//   MB freed, Focus link, and Wake button.

import { View, div } from "gpui-kit";
import { h_flex, v_flex } from "gpui-base";
import {
  checking,
  exec,
  focused,
  hc,
  nextCommand,
  notify,
  panes,
  props,
  run,
  setShared,
  shared,
  spaces,
  terminals,
  theme,
  window,
} from "herdr";

const TICK_MS = 1000;
const WAKE_COOLDOWN_MS = 5000;
const SCAN_LOCK_TTL_MS = 90_000;

const SHARED_AUTO_KEY = "hc_hibernate.auto";
const SHARED_ARMED_AT_KEY = "hc_hibernate.armed_at";
const SHARED_LAST_SCAN_KEY = "hc_hibernate.last_scan";
const SHARED_SCAN_LOCK_KEY = "hc_hibernate.scan_lock";
const SHARED_WAKE_LOCKS_KEY = "hc_hibernate.wake_locks";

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

function formatHibAt(iso) {
  if (!iso || typeof iso !== "string") return "-";
  const ms = Date.parse(iso);
  if (!Number.isFinite(ms)) return iso;
  const d = new Date(ms);
  const now = new Date();
  const clock = formatClock(ms);
  const sameDay =
    d.getFullYear() === now.getFullYear() &&
    d.getMonth() === now.getMonth() &&
    d.getDate() === now.getDate();
  if (sameDay) return clock;
  const mon = d.toLocaleString("en-US", { month: "short" });
  return `${mon} ${d.getDate()} ${clock}`;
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

function buildLocationMap() {
  const tabMeta = new Map();
  for (const sp of spaces()) {
    for (const tb of sp.tabs ?? []) {
      tabMeta.set(tb.id, { space: sp.name, tab: tb.name });
    }
  }
  const byTerminal = new Map();
  for (const p of panes()) {
    if (!p.terminal) continue;
    const loc = tabMeta.get(p.tab);
    if (loc) byTerminal.set(p.terminal, loc);
  }
  return byTerminal;
}

export default class HibernateMod extends View {
  init(_props, cx) {
    this.instanceId = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    this.lastFocused = focused()?.terminal ?? null;
    this.busy = false;
    this.scanning = false;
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
            await this.runScan(cx, true);
          } else if (cmd === "toggle_auto") {
            this.toggleAuto(cx);
          }
        }
      });

      // Runs while this tab is hidden too; stops cleanly on hot-reload or tab close.
      cx.timer.every(TICK_MS, (cx) => {
        this.maybeWakeOnFocus(cx);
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

  claimWakeLock(addr) {
    const now = Date.now();
    const raw = shared(SHARED_WAKE_LOCKS_KEY);
    const locks = raw && typeof raw === "object" && !Array.isArray(raw) ? { ...raw } : {};

    // Prune expired cooldown entries.
    for (const [k, entry] of Object.entries(locks)) {
      if (!entry || typeof entry !== "object" || now - Number(entry.at ?? 0) >= WAKE_COOLDOWN_MS) {
        delete locks[k];
      }
    }

    const existing = locks[addr];
    if (existing && now - Number(existing.at ?? 0) < WAKE_COOLDOWN_MS) {
      return false;
    }

    locks[addr] = { owner: this.instanceId, at: now };
    setShared(SHARED_WAKE_LOCKS_KEY, locks);

    const confirmed = shared(SHARED_WAKE_LOCKS_KEY);
    return Boolean(confirmed && confirmed[addr]?.owner === this.instanceId);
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
    if (
      lock &&
      typeof lock === "object" &&
      lock.owner !== this.instanceId &&
      now - Number(lock.at ?? 0) < SCAN_LOCK_TTL_MS
    ) {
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

    if (!this.claimWakeLock(cur)) return;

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
    if (!this.claimWakeLock(addr)) return;
    await this.wakeAddress(addr, cx, false);
  }

  async wakeAll(cx) {
    if (checking() || this.busy) return;
    this.busy = true;
    this.lastMessage = "Waking all hibernated panes...";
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
      now - Number(existingLock.at ?? 0) < SCAN_LOCK_TTL_MS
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
    if (!last || !Number.isFinite(Number(last.at))) return "No scans yet";
    const clock = formatClock(Number(last.at));
    if (!last.ok) return `Last scan ${clock} · error`;
    if (Number(last.hibernated) > 0) {
      return `Last scan ${clock} · ${last.hibernated} hibernated (${formatMb(Number(last.freedMb ?? 0))})`;
    }
    return `Last scan ${clock} · 0 hibernated`;
  }

  render(cx) {
    this.maybeWakeOnFocus(cx);

    const t = theme();
    const list = this.hibernatedTerminals();
    const locMap = buildLocationMap();
    const freedMb = list.reduce((sum, term) => {
      const val = Number.parseFloat(term.labels?.["hib.rss_mb"] ?? "0");
      return sum + (Number.isFinite(val) ? val : 0);
    }, 0);
    const curAddr = focused()?.terminal ?? null;
    const autoOn = this.autoEnabled();
    const lastScanText = this.formatLastScanLabel(this.lastScan());

    const btn = (id, label, onClick, { active = false, primary = false } = {}) =>
      div()
        .id(id)
        .px(10)
        .py(5)
        .rounded(6)
        .cursor_pointer()
        .bg(primary ? t.solid : active ? t.selected : t.surface)
        .border_1()
        .border_color(primary ? t.solid : active ? t.accent : t.border)
        .text_size(12)
        .font_medium()
        .text_color(primary ? t.solid_foreground : active ? t.foreground : t.muted)
        .hover((s) => s.bg(primary ? t.solid : t.hover).text_color(primary ? t.solid_foreground : t.foreground))
        .on_click(onClick)
        .child(label);

    const paneRow = (term) => {
      const addr = term.address;
      const labels = term.labels ?? {};
      const title = labels["hib.title"] || term.title || addr;
      const kind = labels["hib.kind"] || "agent";
      const hibAt = formatHibAt(labels["hib.at"]);
      const mb = Number.parseFloat(labels["hib.rss_mb"] ?? "0");
      const mbText = Number.isFinite(mb) && mb > 0 ? formatMb(mb) : "-";
      const loc = locMap.get(addr);
      const where = loc ? `${loc.space} / ${loc.tab}` : addr;

      return h_flex()
        .id(`hib-row-${addr}`)
        .w_full()
        .px(14)
        .py(10)
        .gap(12)
        .items_center()
        .rounded(8)
        .bg(t.surface)
        .border_1()
        .border_color(t.border)
        .hover((s) => s.bg(t.hover))
        .child(
          v_flex()
            .flex_1()
            .min_w(0)
            .gap(3)
            .cursor_pointer()
            .on_click(() => run("pane.focus", { terminal: addr }))
            .child(
              h_flex()
                .gap(8)
                .items_center()
                .child(div().truncate().font_medium().text_size(13).text_color(t.foreground).child(`💤 ${title}`))
                .child(
                  div()
                    .flex_none()
                    .px(6)
                    .py(1)
                    .rounded(4)
                    .bg(t.raised)
                    .text_size(11)
                    .text_color(t.muted)
                    .child(kind),
                ),
            )
            .child(
              h_flex()
                .gap(10)
                .items_center()
                .text_size(11.5)
                .text_color(t.dim)
                .child(div().truncate().child(where))
                .child("·")
                .child(div().flex_none().child(addr))
                .child("·")
                .child(div().flex_none().child(`hibernated ${hibAt}`))
                .child("·")
                .child(div().flex_none().text_color(t.muted).child(`${mbText} freed`)),
            ),
        )
        .child(
          h_flex()
            .flex_none()
            .gap(6)
            .items_center()
            .child(
              btn(`hib-focus-${addr}`, "Focus", (_e, cx) => {
                cx.stop_propagation();
                run("pane.focus", { terminal: addr });
              }),
            )
            .child(
              btn(`hib-wake-${addr}`, "Wake", (_e, cx) => {
                cx.stop_propagation();
                if (!this.claimWakeLock(addr)) return;
                cx.spawn(async (cx) => {
                  await this.wakeAddress(addr, cx, false);
                });
              }),
            ),
        );
    };

    return v_flex()
      .id("hc-hibernate-tab")
      .size_full()
      .min_h(0)
      .overflow_hidden()
      .bg(t.background)
      .text_color(t.foreground)
      .text_size(13)
      // Top header bar
      .child(
        h_flex()
          .w_full()
          .px(18)
          .py(12)
          .gap(12)
          .items_center()
          .bg(t.chrome)
          .border_b(1)
          .border_color(t.border)
          .child(
            v_flex()
              .gap(2)
              .child(div().text_size(15).font_semibold().text_color(t.foreground).child("💤 Hibernate"))
              .child(
                div()
                  .text_size(12)
                  .text_color(list.length > 0 ? t.muted : t.dim)
                  .child(
                    list.length > 0
                      ? `${list.length} ${list.length === 1 ? "pane" : "panes"} hibernated · ${formatMb(freedMb)} freed`
                      : "0 panes hibernated · 0 MB freed",
                  ),
              ),
          )
          .child(div().flex_1())
          .child(
            btn(
              "hib-btn-scan",
              this.scanning ? "Scanning…" : "Scan now",
              (_e, cx) => {
                cx.spawn(async (cx) => {
                  await this.runScan(cx, true);
                });
              },
              { primary: true },
            ),
          )
          .when(Boolean(curAddr), (el) =>
            el.child(
              btn("hib-btn-focus", "Hibernate focused", (_e, cx) => {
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
          ),
      )
      // Auto-hibernate & last scan status strip
      .child(
        h_flex()
          .w_full()
          .px(18)
          .py(10)
          .gap(12)
          .items_center()
          .bg(t.surface)
          .border_b(1)
          .border_color(t.border)
          .text_size(12)
          .child(
            btn("hib-btn-auto", autoOn ? "auto: on" : "auto: off", (_e, cx) => this.toggleAuto(cx), {
              active: autoOn,
            }),
          )
          .child(
            div()
              .flex_none()
              .text_color(t.muted)
              .child(`every ${this.intervalMinutes()}m · idle ≥ ${this.idleMinutes()}m`),
          )
          .child(div().flex_none().text_color(t.dim).child("·"))
          .child(div().flex_none().text_color(t.muted).child(lastScanText))
          .child(
            div()
              .flex_1()
              .truncate()
              .text_right()
              .text_color(t.dim)
              .child(this.scanning ? "Scanning…" : this.busy ? "Working…" : this.lastMessage),
          ),
      )
      // Scrollable list of hibernated panes
      .child(
        div()
          .flex_1()
          .min_h(0)
          .relative()
          .child(
            v_flex()
              .id("hib-list")
              .absolute()
              .inset_0()
              .overflow_y_scroll()
              .p(18)
              .gap(8)
              .when(list.length === 0, (el) =>
                el.child(
                  v_flex()
                    .w_full()
                    .p(24)
                    .gap(6)
                    .rounded(8)
                    .bg(t.surface)
                    .border_1()
                    .border_color(t.border)
                    .child(div().font_medium().text_color(t.foreground).child("No hibernated panes"))
                    .child(
                      div()
                        .text_size(12)
                        .text_color(t.dim)
                        .child(
                          "Click \"Scan now\", turn auto: on, or run hc-hibernate scan --apply. Focusing any hibernated pane wakes it automatically even while this tab is in the background.",
                        ),
                    ),
                ),
              )
              .when(list.length > 0, (el) => el.children(list.map(paneRow))),
          ),
      );
  }
}
