// agent-board mod for herdr-app:
// - Tab mode (default, via `tab.new`): live board of all coding agents sorted by
//   most recent activity, with state/space filter chips, 2-line last agent reply,
//   1-line last user prompt, relative time, and click-to-focus (auto-wakes 💤 panes).
// - Overlay mode (`props().overlay`, opened via Cmd-K / `mod.open:agent-board`):
//   fuzzy search across title, last agent reply, last 5 user prompts, space/tab,
//   and cwd/branch, ranked by match quality then recency, with matched-field badges
//   and highlighted snippets.

import { View, div, svg } from "gpui-kit";
import { v_flex, h_flex, InputState, Input } from "gpui-base";
import {
  checking,
  closeOverlay,
  exec,
  panes,
  props,
  run,
  setShared,
  settings,
  shared,
  spaces,
  theme,
  window,
} from "herdr";

const SHARED_CACHE_KEY = "hc_hibernate.sessions_cache";
const DEFAULT_REFRESH_MS = 10_000;
const VISIBILITY_POLL_MS = 1000;

const STATE_FILTERS = [
  { id: "all", label: "All" },
  { id: "working", label: "Working" },
  { id: "blocked", label: "Blocked" },
  { id: "done", label: "Done" },
  { id: "idle", label: "Idle" },
  { id: "hibernated", label: "💤 Hibernated" },
];

function cliBin() {
  const custom = props()?.bin;
  return typeof custom === "string" && custom.trim() ? custom.trim() : "hc-hibernate";
}

function refreshMs() {
  const raw = props()?.refresh_seconds;
  const val = typeof raw === "number" ? raw : Number.parseFloat(String(raw ?? ""));
  return Number.isFinite(val) && val >= 2 ? Math.round(val * 1000) : DEFAULT_REFRESH_MS;
}

function relativeAgo(ms) {
  if (!Number.isFinite(ms) || ms <= 0) return "";
  const diffSec = Math.max(0, Math.floor((Date.now() - ms) / 1000));
  if (diffSec < 60) return "just now";
  const mins = Math.floor(diffSec / 60);
  if (mins < 60) return `${mins}m ago`;
  const hrs = Math.floor(mins / 60);
  if (hrs < 24) return `${hrs}h ago`;
  const days = Math.floor(hrs / 24);
  return `${days}d ago`;
}

function stateColor(t, item) {
  if (item.hibernated || item.state === "hibernated") return t.dim;
  if (item.state === "working") return t.working;
  if (item.state === "blocked") return t.blocked;
  if (item.state === "done") return t.done;
  if (item.state === "idle") return t.idle;
  return t.dim;
}

function statusDot(t, item) {
  if (item.hibernated || item.state === "hibernated") {
    return div().w(16).flex_none().text_size(12).child("💤");
  }
  if (item.state === "working") {
    return svg("mods/workspace-chrome/spinner.svg").size(12).flex_none().text_color(t.working).spin(900);
  }
  const c = stateColor(t, item);
  return div()
    .size(8)
    .flex_none()
    .rounded(4)
    .when(item.state === "idle", (el) => el.border_1().border_color(c))
    .when(item.state !== "idle", (el) => el.bg(c));
}

// Score one token against one text field. Returns { score, ranges: [[start, end], ...] } or null.
function matchToken(text, token) {
  if (!text || !token) return null;
  const low = text.toLowerCase();
  const q = token.toLowerCase();

  // 1. Exact contiguous substring match (highest quality).
  const idx = low.indexOf(q);
  if (idx >= 0) {
    const atBoundary = idx === 0 || /[\s/_.:-]/.test(low[idx - 1]);
    const exactStart = idx === 0;
    const score = 100 + (exactStart ? 35 : atBoundary ? 20 : 0) - Math.min(25, Math.floor(idx / 8));
    return { score, ranges: [[idx, idx + q.length]] };
  }

  // 2. Fuzzy subsequence match with bonuses for consecutive runs and word boundaries.
  let qi = 0;
  const positions = [];
  for (let i = 0; i < low.length && qi < q.length; i++) {
    if (low[i] === q[qi]) {
      positions.push(i);
      qi++;
    }
  }
  if (qi < q.length) return null;

  let score = 40;
  let streak = 0;
  for (let k = 0; k < positions.length; k++) {
    const pos = positions[k];
    if (k > 0 && pos === positions[k - 1] + 1) {
      streak++;
      score += 8 + Math.min(12, streak * 2);
    } else {
      streak = 0;
    }
    if (pos === 0 || /[\s/_.:-]/.test(low[pos - 1])) score += 10;
  }
  const span = positions[positions.length - 1] - positions[0] + 1;
  score -= Math.min(30, Math.floor((span - q.length) / 2));

  // Merge adjacent positions into [start, end] highlight spans.
  const ranges = [];
  for (const pos of positions) {
    const prev = ranges[ranges.length - 1];
    if (prev && prev[1] === pos) prev[1] = pos + 1;
    else ranges.push([pos, pos + 1]);
  }
  return { score: Math.max(5, score), ranges };
}

function mergeRanges(ranges) {
  if (!ranges.length) return [];
  const sorted = [...ranges].sort((a, b) => a[0] - b[0]);
  const merged = [[sorted[0][0], sorted[0][1]]];
  for (let i = 1; i < sorted.length; i++) {
    const [s, e] = sorted[i];
    const last = merged[merged.length - 1];
    if (s <= last[1]) last[1] = Math.max(last[1], e);
    else merged.push([s, e]);
  }
  return merged;
}

function sessionFields(item) {
  const fields = [];
  if (item.title) fields.push({ key: "title", label: "title", text: item.title, weight: 1.5 });
  const prompts = Array.isArray(item.last_user_prompts) ? item.last_user_prompts : [];
  for (let i = 0; i < Math.min(5, prompts.length); i++) {
    const txt = prompts[i]?.text;
    if (txt) {
      fields.push({
        key: `prompt_${i}`,
        label: i === 0 ? "last prompt" : `prompt #${i + 1}`,
        text: txt,
        weight: 1.25 - i * 0.05,
      });
    }
  }
  if (item.last_agent_message) {
    fields.push({ key: "reply", label: "last reply", text: item.last_agent_message, weight: 1.1 });
  }
  const where = [item.space, item.tab].filter(Boolean).join(" · ");
  if (where) fields.push({ key: "where", label: "space · tab", text: where, weight: 1.0 });
  if (item.branch) fields.push({ key: "branch", label: "branch", text: item.branch, weight: 0.95 });
  if (item.cwd) fields.push({ key: "cwd", label: "cwd", text: item.cwd, weight: 0.8 });
  return fields;
}

function scoreSession(item, query) {
  const q = query.trim();
  if (!q) {
    return { item, score: 0, matchedField: null, matchedText: "", ranges: [] };
  }
  const tokens = q.split(/\s+/).filter(Boolean);
  const fields = sessionFields(item);
  const fieldHits = new Map();
  let totalScore = 0;

  for (const tok of tokens) {
    let best = null;
    for (const f of fields) {
      const m = matchToken(f.text, tok);
      if (!m) continue;
      const weighted = m.score * f.weight;
      if (!best || weighted > best.weighted) {
        best = { field: f, weighted, ranges: m.ranges };
      }
    }
    if (!best) return null; // Every query token must match at least one field.
    totalScore += best.weighted;
    const prev = fieldHits.get(best.field.key) ?? { field: best.field, score: 0, ranges: [] };
    prev.score += best.weighted;
    prev.ranges.push(...best.ranges);
    fieldHits.set(best.field.key, prev);
  }

  // Extra boost when the full multi-word query appears contiguously in one field.
  if (tokens.length > 1) {
    for (const f of fields) {
      const m = matchToken(f.text, q);
      if (m && m.ranges.length === 1) {
        totalScore += 50 * f.weight;
        const prev = fieldHits.get(f.key) ?? { field: f, score: 0, ranges: [] };
        prev.score += 50 * f.weight;
        prev.ranges.push(...m.ranges);
        fieldHits.set(f.key, prev);
        break;
      }
    }
  }

  let top = null;
  for (const hit of fieldHits.values()) {
    if (!top || hit.score > top.score) top = hit;
  }
  return {
    item,
    score: Math.round(totalScore),
    matchedField: top?.field?.label ?? null,
    matchedText: top?.field?.text ?? "",
    ranges: mergeRanges(top?.ranges ?? []),
  };
}

// Render a single-line snippet centered around the first match with accent highlights.
function highlightedSnippet(t, text, ranges, maxLen = 110) {
  if (!text) return null;
  let start = 0;
  let end = text.length;
  if (text.length > maxLen) {
    const first = ranges.length ? ranges[0][0] : 0;
    start = Math.max(0, first - 24);
    end = Math.min(text.length, start + maxLen);
    if (end - start < maxLen) start = Math.max(0, end - maxLen);
  }

  const prefix = start > 0 ? "…" : "";
  const suffix = end < text.length ? "…" : "";
  const segs = [];
  if (prefix) segs.push({ text: prefix, hi: false });

  let cursor = start;
  for (const [rs, re] of ranges) {
    const s = Math.max(start, rs);
    const e = Math.min(end, re);
    if (s >= e) continue;
    if (s > cursor) segs.push({ text: text.slice(cursor, s), hi: false });
    segs.push({ text: text.slice(s, e), hi: true });
    cursor = e;
  }
  if (cursor < end) segs.push({ text: text.slice(cursor, end), hi: false });
  if (suffix) segs.push({ text: suffix, hi: false });

  return h_flex()
    .flex_1()
    .min_w(0)
    .overflow_hidden()
    .items_center()
    .children(
      segs.map((seg) =>
        div()
          .flex_none()
          .whitespace_nowrap()
          .text_size(11.8)
          .when(seg.hi, (el) => el.font_semibold().text_color(t.accent))
          .when(!seg.hi, (el) => el.text_color(t.muted))
          .child(seg.text),
      ),
    );
}

export default class AgentBoard extends View {
  init(_props, cx) {
    this.isOverlay = Boolean(props()?.overlay);
    this.sessions = this.readCachedSessions();
    this.loading = false;
    this.error = "";
    this.lastUpdated = 0;
    this.stateFilter = "all";
    this.spaceFilter = "all";
    this.wasVisible = false;

    // Overlay search state.
    this.query = "";
    this.at = 0;
    this.scroll = 0;
    this.listHeight = 420;
    this.handle = cx.focus_handle();
    if (this.isOverlay) {
      this.input = InputState.new({
        placeholder: "Search title, last reply, last 5 prompts, branch, space…",
      });
      this.input.on("change", (_e, cx) => {
        this.query = this.input.value();
        this.at = 0;
        this.scroll = 0;
        cx.notify();
      });
      this.input.on("submit", (_e, cx) => this.pickSelected(cx));
      this.input.focus();
      if (!checking()) {
        cx.timer.after(150, () => this.input.focus());
      }
    }

    if (!checking()) {
      cx.spawn(async (cx) => {
        await this.refresh(cx);
      });

      if (!this.isOverlay) {
        // Periodic refresh every ~10 s + immediate refresh when this tab becomes visible.
        cx.timer.every(VISIBILITY_POLL_MS, (cx) => {
          const vis = this.tabVisible();
          const becameVisible = vis && !this.wasVisible;
          this.wasVisible = vis;
          if (!vis) return;
          if (becameVisible || Date.now() - this.lastUpdated >= refreshMs()) {
            cx.spawn(async (cx) => {
              await this.refresh(cx);
            });
          }
        });
      }
    }
  }

  readCachedSessions() {
    const cached = shared(SHARED_CACHE_KEY);
    if (cached && typeof cached === "object" && Array.isArray(cached.sessions)) {
      return cached.sessions;
    }
    return [];
  }

  tabVisible() {
    if (window()?.visible === false) return false;
    const myPaneId = props()?.pane;
    if (!myPaneId) return true;
    const myPane = panes().find((p) => p.pane === myPaneId);
    if (!myPane) return true;
    const activeSpace = spaces().find((s) => s.active);
    if (!activeSpace) return false;
    return Boolean(activeSpace.tabs?.some((tb) => tb.id === myPane.tab && tb.active));
  }

  async refresh(cx) {
    if (checking() || this.loading) return;
    this.loading = true;
    cx.notify();
    try {
      const res = await exec(cliBin(), ["sessions", "--json"], { timeout: 15_000 });
      if (res.code === 0) {
        const parsed = JSON.parse(res.stdout || "{}");
        if (Array.isArray(parsed.sessions)) {
          this.sessions = parsed.sessions;
          this.error = "";
          this.lastUpdated = Date.now();
          setShared(SHARED_CACHE_KEY, { at: this.lastUpdated, sessions: this.sessions });
        }
      } else {
        this.error = (res.stderr || res.stdout || "hc-hibernate sessions failed").trim();
      }
    } catch (err) {
      this.error = String(err);
    } finally {
      this.loading = false;
      cx.notify();
    }
  }

  close() {
    const ov = props()?.overlay;
    if (ov) closeOverlay(ov);
  }

  focusSession(item) {
    if (!item?.address) return;
    if (this.isOverlay) this.close();
    run("pane.focus", { terminal: item.address });
  }

  searchResults() {
    const q = this.query.trim();
    if (!q) {
      return this.sessions.map((item) => ({
        item,
        score: 0,
        matchedField: null,
        matchedText: "",
        ranges: [],
      }));
    }
    const scored = [];
    for (const item of this.sessions) {
      const hit = scoreSession(item, q);
      if (hit) scored.push(hit);
    }
    scored.sort(
      (a, b) =>
        b.score - a.score || (b.item.last_activity_ms ?? 0) - (a.item.last_activity_ms ?? 0),
    );
    return scored;
  }

  pickSelected(_cx) {
    const results = this.searchResults();
    if (!results.length) return;
    const idx = Math.max(0, Math.min(this.at, results.length - 1));
    this.focusSession(results[idx].item);
  }

  renderOverlay(t) {
    const results = this.searchResults();
    if (results.length > 0) {
      this.at = Math.max(0, Math.min(this.at, results.length - 1));
    } else {
      this.at = 0;
    }

    const ROW_H = 68;
    const total = results.length * ROW_H;
    const height = Math.min(460, Math.max(ROW_H, this.listHeight ?? 420));
    const fixed = total > height;
    const maxScroll = Math.max(0, total - height);
    this.scroll = Math.max(0, Math.min(this.scroll, maxScroll));

    if (results.length > 0) {
      const selTop = this.at * ROW_H;
      if (selTop < this.scroll) this.scroll = selTop;
      if (selTop + ROW_H > this.scroll + height) this.scroll = selTop + ROW_H - height;
    }

    const row = (hit, idx) => {
      const { item, matchedField, matchedText, ranges } = hit;
      const selected = idx === this.at;
      const where = [item.space, item.tab].filter(Boolean).join(" · ") || item.address;
      const fallbackSub =
        item.last_agent_message || item.last_user_prompts?.[0]?.text || item.branch || item.cwd || "";

      const el = v_flex()
        .id(`ab-res-${item.address}`)
        .h(ROW_H - 4)
        .px(12)
        .py(8)
        .gap(4)
        .rounded(8)
        .cursor_pointer()
        .when(selected, (d) => d.bg(t.selected).border_1().border_color(t.accent))
        .when(!selected, (d) => d.bg(t.surface).border_1().border_color(t.border))
        .hover((s) => s.bg(t.hover))
        .on_click(() => this.focusSession(item))
        .child(
          h_flex()
            .gap(8)
            .items_center()
            .child(statusDot(t, item))
            .child(
              div()
                .flex_1()
                .min_w(0)
                .truncate()
                .font_medium()
                .text_size(13)
                .text_color(t.foreground)
                .child(item.title || item.address),
            )
            .when(Boolean(matchedField), (d) =>
              d.child(
                div()
                  .flex_none()
                  .px(6)
                  .py(1)
                  .rounded(4)
                  .bg(t.raised)
                  .text_size(10.5)
                  .text_color(t.accent)
                  .child(matchedField),
              ),
            )
            .child(div().flex_none().text_size(11).text_color(t.dim).child(where))
            .child(
              div()
                .flex_none()
                .text_size(11)
                .text_color(t.dim)
                .child(relativeAgo(item.last_activity_ms)),
            ),
        )
        .child(
          h_flex()
            .gap(8)
            .items_center()
            .when(Boolean(matchedField && ranges.length), (d) =>
              d.child(highlightedSnippet(t, matchedText, ranges, 105)),
            )
            .when(!matchedField || !ranges.length, (d) =>
              d.child(
                div()
                  .flex_1()
                  .min_w(0)
                  .truncate()
                  .text_size(11.8)
                  .text_color(t.muted)
                  .child(fallbackSub),
              ),
            )
            .when(Boolean(item.branch), (d) =>
              d.child(
                div()
                  .flex_none()
                  .max_w(160)
                  .truncate()
                  .text_size(10.5)
                  .text_color(t.dim)
                  .child(item.branch),
              ),
            ),
        );

      if (!fixed) return el.mb(4);
      const y = idx * ROW_H - this.scroll;
      return el.absolute().left(0).right(0).top(y);
    };

    const visibleRows = results
      .map((hit, idx) => {
        if (fixed) {
          const y = idx * ROW_H;
          if (y + ROW_H <= this.scroll || y >= this.scroll + height) return null;
        }
        return row(hit, idx);
      })
      .filter(Boolean);

    return v_flex()
      .id("agent-board-search")
      .track_focus(this.handle)
      .w_full()
      .min_h(0)
      .p(16)
      .gap(10)
      .bg(t.popover)
      .text_size(13)
      .on_key_down((e, cx) => {
        const k = e.key;
        if (k === "escape") {
          this.close();
          cx.stop_propagation();
          return;
        }
        if (k === "enter") {
          this.pickSelected(cx);
          cx.stop_propagation();
          return;
        }
        if (results.length === 0) return;
        if (k === "down" || (k === "n" && e.modifiers.control)) {
          this.at = (this.at + 1) % results.length;
        } else if (k === "up" || (k === "p" && e.modifiers.control)) {
          this.at = (this.at + results.length - 1) % results.length;
        } else {
          return;
        }
        cx.stop_propagation();
        cx.notify();
      })
      .child(
        h_flex()
          .items_center()
          .gap(8)
          .child(
            div()
              .flex_1()
              .text_size(14.5)
              .font_semibold()
              .text_color(t.foreground)
              .child("Search agent sessions"),
          )
          .child(
            div()
              .text_size(11)
              .text_color(t.dim)
              .child(
                this.loading
                  ? "Refreshing…"
                  : `${results.length} / ${this.sessions.length} sessions`,
              ),
          )
          .child(
            div()
              .id("ab-esc")
              .px(6)
              .py(2)
              .rounded(5)
              .text_size(11)
              .text_color(t.dim)
              .cursor_pointer()
              .hover((s) => s.bg(t.hover).text_color(t.foreground))
              .on_click(() => this.close())
              .child("Esc"),
          ),
      )
      .child(
        h_flex()
          .h(36)
          .flex_none()
          .px(10)
          .gap(8)
          .items_center()
          .rounded(9)
          .border_1()
          .border_color(t.accent)
          .bg(t.background)
          .child(svg("mods/workspace-chrome/search.svg").size(15).text_color(t.dim))
          .child(Input.new(this.input).flex_1().h_full().text_size(12.8).text_color(t.foreground)),
      )
      .when(Boolean(this.error), (el) =>
        el.child(div().text_size(11.5).text_color(t.blocked).child(this.error)),
      )
      .when(results.length === 0, (el) =>
        el.child(
          div()
            .p(20)
            .text_size(12.5)
            .text_color(t.dim)
            .child(this.loading ? "Loading sessions…" : "No matching sessions."),
        ),
      )
      .when(results.length > 0, (el) =>
        el.child(
          v_flex()
            .id("ab-search-list")
            .on_size_change((size, cx) => {
              this.listHeight = size.height / (settings().zoom || 1);
              cx.notify();
            })
            .h(Math.min(460, total))
            .min_h(0)
            .relative()
            .when(fixed, (d) =>
              d.overflow_hidden().on_scroll_wheel((e, cx) => {
                this.scroll = Math.max(0, Math.min(this.scroll - e.delta.y, maxScroll));
                while (this.at < results.length - 1 && this.at * ROW_H < this.scroll) this.at++;
                while (this.at > 0 && (this.at + 1) * ROW_H > this.scroll + height) this.at--;
                cx.notify();
              }),
            )
            .children(visibleRows),
        ),
      )
      .child(
        h_flex()
          .gap(14)
          .text_size(11)
          .text_color(t.dim)
          .child("↑/↓ navigate")
          .child("Enter focus (wakes 💤)")
          .child("Esc close"),
      );
  }

  renderBoard(t, cx) {
    const all = this.sessions;
    const spaceNames = [...new Set(all.map((s) => s.space).filter(Boolean))].sort();

    const stateCount = (id) => {
      if (id === "all") return all.length;
      if (id === "hibernated") return all.filter((s) => s.hibernated || s.state === "hibernated").length;
      return all.filter((s) => !s.hibernated && s.state === id).length;
    };

    const filtered = all.filter((item) => {
      if (this.stateFilter === "hibernated") {
        if (!item.hibernated && item.state !== "hibernated") return false;
      } else if (this.stateFilter !== "all") {
        if (item.hibernated || item.state !== this.stateFilter) return false;
      }
      if (this.spaceFilter !== "all" && item.space !== this.spaceFilter) return false;
      return true;
    });

    const chip = (id, label, active, onClick) =>
      div()
        .id(id)
        .px(9)
        .py(4)
        .rounded(6)
        .cursor_pointer()
        .bg(active ? t.selected : t.surface)
        .border_1()
        .border_color(active ? t.accent : t.border)
        .text_size(11.5)
        .text_color(active ? t.foreground : t.muted)
        .hover((s) => s.bg(t.hover).text_color(t.foreground))
        .on_click(onClick)
        .child(label);

    const card = (item) => {
      const where = [item.space, item.tab].filter(Boolean).join(" · ") || item.address;
      const lastPrompt = item.last_user_prompts?.[0]?.text || "";
      const agentReply = item.last_agent_message || "";

      return v_flex()
        .id(`ab-card-${item.address}`)
        .w_full()
        .px(14)
        .py(11)
        .gap(5)
        .rounded(8)
        .cursor_pointer()
        .bg(t.surface)
        .border_1()
        .border_color(t.border)
        .hover((s) => s.bg(t.hover))
        .on_click(() => this.focusSession(item))
        // Row 1: status dot, title, kind, relative time
        .child(
          h_flex()
            .gap(8)
            .items_center()
            .child(statusDot(t, item))
            .child(
              div()
                .flex_1()
                .min_w(0)
                .truncate()
                .font_semibold()
                .text_size(13.5)
                .text_color(t.foreground)
                .child(item.title || item.address),
            )
            .child(
              div()
                .flex_none()
                .px(6)
                .py(1)
                .rounded(4)
                .bg(t.raised)
                .text_size(10.5)
                .text_color(t.muted)
                .child(item.kind || "agent"),
            )
            .child(
              div()
                .flex_none()
                .text_size(11.5)
                .text_color(t.dim)
                .child(relativeAgo(item.last_activity_ms)),
            ),
        )
        // Row 2: space · tab · branch · address
        .child(
          h_flex()
            .gap(8)
            .items_center()
            .text_size(11.5)
            .text_color(t.dim)
            .child(div().flex_none().text_color(t.muted).child(where))
            .when(Boolean(item.branch), (el) =>
              el.child("·").child(div().truncate().child(item.branch)),
            )
            .child("·")
            .child(div().flex_none().child(item.address)),
        )
        // Row 3: last agent message (up to 2 wrapped lines)
        .when(Boolean(agentReply), (el) =>
          el.child(
            div()
              .w_full()
              .whitespace_normal()
              .max_h(34)
              .overflow_hidden()
              .text_size(12)
              .text_color(t.foreground)
              .child(agentReply),
          ),
        )
        // Row 4: last user prompt (1 line)
        .when(Boolean(lastPrompt), (el) =>
          el.child(
            h_flex()
              .w_full()
              .gap(6)
              .items_center()
              .text_size(11.5)
              .text_color(t.dim)
              .child(div().flex_none().child("❯"))
              .child(div().flex_1().min_w(0).truncate().child(lastPrompt)),
          ),
        );
    };

    return v_flex()
      .id("agent-board-tab")
      .size_full()
      .min_h(0)
      .overflow_hidden()
      .bg(t.background)
      .text_color(t.foreground)
      .text_size(13)
      // Header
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
              .child(div().text_size(15).font_semibold().text_color(t.foreground).child("Agents"))
              .child(
                div()
                  .text_size(12)
                  .text_color(t.dim)
                  .child(
                    this.loading && !all.length
                      ? "Loading sessions…"
                      : `${filtered.length} shown · ${all.length} total`,
                  ),
              ),
          )
          .child(div().flex_1())
          .child(
            chip("ab-btn-search", "⌘K Search", false, () =>
              run("mod.open", { name: "agent-board" }),
            ),
          )
          .child(
            chip("ab-btn-refresh", this.loading ? "Refreshing…" : "Refresh", false, () => {
              cx.spawn(async (cx) => {
                await this.refresh(cx);
              });
            }),
          ),
      )
      // Filter bar (state chips + space chips)
      .child(
        v_flex()
          .w_full()
          .px(18)
          .py(10)
          .gap(8)
          .bg(t.surface)
          .border_b(1)
          .border_color(t.border)
          .child(
            h_flex()
              .gap(6)
              .flex_wrap()
              .items_center()
              .children(
                STATE_FILTERS.map((sf) =>
                  chip(
                    `ab-sf-${sf.id}`,
                    `${sf.label} (${stateCount(sf.id)})`,
                    this.stateFilter === sf.id,
                    (_e, cx) => {
                      this.stateFilter = sf.id;
                      cx.notify();
                    },
                  ),
                ),
              ),
          )
          .when(spaceNames.length > 1, (el) =>
            el.child(
              h_flex()
                .gap(6)
                .flex_wrap()
                .items_center()
                .child(
                  chip("ab-sp-all", "All spaces", this.spaceFilter === "all", (_e, cx) => {
                    this.spaceFilter = "all";
                    cx.notify();
                  }),
                )
                .children(
                  spaceNames.map((sp) =>
                    chip(`ab-sp-${sp}`, sp, this.spaceFilter === sp, (_e, cx) => {
                      this.spaceFilter = sp;
                      cx.notify();
                    }),
                  ),
                ),
            ),
          ),
      )
      .when(Boolean(this.error), (el) =>
        el.child(
          div()
            .px(18)
            .py(8)
            .text_size(12)
            .text_color(t.blocked)
            .child(this.error),
        ),
      )
      // Scrollable cards list
      .child(
        div()
          .flex_1()
          .min_h(0)
          .relative()
          .child(
            v_flex()
              .id("ab-cards")
              .absolute()
              .inset_0()
              .overflow_y_scroll()
              .p(18)
              .gap(10)
              .when(filtered.length === 0, (el) =>
                el.child(
                  div()
                    .p(20)
                    .rounded(8)
                    .bg(t.surface)
                    .border_1()
                    .border_color(t.border)
                    .text_size(12.5)
                    .text_color(t.dim)
                    .child(
                      this.loading
                        ? "Loading agent sessions…"
                        : "No agent sessions match the current filters.",
                    ),
                ),
              )
              .when(filtered.length > 0, (el) => el.children(filtered.map(card))),
          ),
      );
  }

  render(cx) {
    const t = theme();
    if (this.isOverlay) return this.renderOverlay(t);
    return this.renderBoard(t, cx);
  }
}
