// Pure search, ranking, and work-ref display helpers for agent-board.

const NUMERIC_REF_RE = /^(?:#|pull\/)?(\d{1,6})$/i;
const REPO_PR_REF_RE = /^([a-z0-9._-]+(?:\/[a-z0-9._-]+)?)#(\d{1,6})$/i;
const GH_URL_REF_RE = /github\.com\/([a-z0-9._-]+\/[a-z0-9._-]+)\/pull\/(\d{1,6})/i;
const ISSUE_ID_REF_RE = /^([a-z]{2,6})-(\d{1,6})$/i;

function isWordBoundaryChar(ch) {
  return !ch || /[\s/_.:,#()[\]{}"'`-]/.test(ch);
}

function isDigitChar(ch) {
  return Boolean(ch && ch >= "0" && ch <= "9");
}

function findWholeNumber(text, digits) {
  let pos = 0;
  while (pos < text.length) {
    const idx = text.indexOf(digits, pos);
    if (idx < 0) return -1;
    const before = idx > 0 ? text[idx - 1] : "";
    const after = idx + digits.length < text.length ? text[idx + digits.length] : "";
    if (!isDigitChar(before) && !isDigitChar(after)) {
      return idx;
    }
    pos = idx + 1;
  }
  return -1;
}

function findExactBoundary(text, needle) {
  const low = text.toLowerCase();
  const q = needle.toLowerCase();
  let pos = 0;
  while (pos < low.length) {
    const idx = low.indexOf(q, pos);
    if (idx < 0) return -1;
    const before = idx > 0 ? low[idx - 1] : "";
    const after = idx + q.length < low.length ? low[idx + q.length] : "";
    const beforeOk = !before || !/[a-z0-9]/i.test(before);
    const afterOk = !after || !/[a-z0-9]/i.test(after);
    if (beforeOk && afterOk) return idx;
    pos = idx + 1;
  }
  return -1;
}

// Parse structured ref tokens so numeric/PR/FM queries never fall back to fuzzy subsequence.
export function parseQueryToken(token) {
  const raw = (token || "").trim();
  if (!raw) return null;

  const urlMatch = raw.match(GH_URL_REF_RE);
  if (urlMatch) {
    return { kind: "repo_pr", raw, repo: urlMatch[1].toLowerCase(), number: urlMatch[2] };
  }
  const repoPr = raw.match(REPO_PR_REF_RE);
  if (repoPr) {
    return { kind: "repo_pr", raw, repo: repoPr[1].toLowerCase(), number: repoPr[2] };
  }
  const numRef = raw.match(NUMERIC_REF_RE);
  if (numRef) {
    return { kind: "number", raw, number: numRef[1] };
  }
  const issueRef = raw.match(ISSUE_ID_REF_RE);
  if (issueRef) {
    return { kind: "issue", raw, id: `${issueRef[1].toUpperCase()}-${issueRef[2]}` };
  }
  return { kind: "text", raw };
}

// Score one token against one text/ref field. Returns { score, ranges: [[start, end], ...] } or null.
export function matchToken(fieldOrText, token) {
  const field =
    typeof fieldOrText === "string" ? { text: fieldOrText, kind: "text" } : fieldOrText || {};
  const text = field.text || "";
  if (!text || !token) return null;

  const parsed = parseQueryToken(token);
  if (!parsed) return null;

  // 1. Numeric / PR-number tokens: exact PR number or whole-number boundary only (never fuzzy).
  if (parsed.kind === "number") {
    if (field.kind === "pr") {
      if (field.prNumber !== parsed.number) return null;
      const hashNeedle = `#${parsed.number}`;
      const idx = text.indexOf(hashNeedle);
      const ranges = idx >= 0 ? [[idx, idx + hashNeedle.length]] : [[0, text.length]];
      return { score: 140, ranges };
    }
    const idx = findWholeNumber(text, parsed.number);
    if (idx < 0) return null;
    const before = idx > 0 ? text[idx - 1] : "";
    const hasHash = before === "#";
    const start = hasHash ? idx - 1 : idx;
    const score = hasHash ? 115 : isWordBoundaryChar(before) ? 100 : 85;
    return { score, ranges: [[start, idx + parsed.number.length]] };
  }

  // 2. `repo#N`, `owner/repo#N`, or PR URL tokens: exact match only (never fuzzy).
  if (parsed.kind === "repo_pr") {
    if (field.kind === "pr") {
      if (field.prNumber !== parsed.number) return null;
      const repoOk =
        field.prRepo === parsed.repo ||
        field.prShortRepo === parsed.repo ||
        field.prRepo.endsWith(`/${parsed.repo}`);
      if (!repoOk) return null;
      const shortNeedle = `${field.prShortRepo}#${parsed.number}`;
      const idx = text.toLowerCase().indexOf(shortNeedle);
      const ranges = idx >= 0 ? [[idx, idx + shortNeedle.length]] : [[0, text.length]];
      return { score: 155, ranges };
    }
    const low = text.toLowerCase();
    const idx = low.indexOf(parsed.raw.toLowerCase());
    if (idx >= 0) {
      return { score: 120, ranges: [[idx, idx + parsed.raw.length]] };
    }
    const alt = `${parsed.repo}#${parsed.number}`;
    const altIdx = low.indexOf(alt);
    if (altIdx >= 0) {
      return { score: 120, ranges: [[altIdx, altIdx + alt.length]] };
    }
    return null;
  }

  // 3. FM / Linear issue IDs (e.g. fm-42): exact boundary match only (never fuzzy).
  if (parsed.kind === "issue") {
    if (field.kind === "fm") {
      if (text.toUpperCase() !== parsed.id) return null;
      return { score: 150, ranges: [[0, text.length]] };
    }
    const idx = findExactBoundary(text, parsed.id);
    if (idx < 0) return null;
    return { score: 120, ranges: [[idx, idx + parsed.id.length]] };
  }

  // 4. General text tokens: exact contiguous substring, then fuzzy subsequence.
  const low = text.toLowerCase();
  const q = parsed.raw.toLowerCase();

  const idx = low.indexOf(q);
  if (idx >= 0) {
    const atBoundary = idx === 0 || isWordBoundaryChar(low[idx - 1]);
    const exactStart = idx === 0;
    const score = 100 + (exactStart ? 35 : atBoundary ? 20 : 0) - Math.min(25, Math.floor(idx / 8));
    return { score, ranges: [[idx, idx + q.length]] };
  }

  // Also check PR full owner/repo or URL aliases on PR fields for text queries.
  if (field.kind === "pr" && field.searchAliases) {
    for (const alias of field.searchAliases) {
      if (alias.includes(q)) {
        return { score: 105, ranges: [[0, text.length]] };
      }
    }
  }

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
    if (pos === 0 || isWordBoundaryChar(low[pos - 1])) score += 10;
  }
  const span = positions[positions.length - 1] - positions[0] + 1;
  score -= Math.min(30, Math.floor((span - q.length) / 2));

  const ranges = [];
  for (const pos of positions) {
    const prev = ranges[ranges.length - 1];
    if (prev && prev[1] === pos) prev[1] = pos + 1;
    else ranges.push([pos, pos + 1]);
  }
  return { score: Math.max(5, score), ranges };
}

export function mergeRanges(ranges) {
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

export function formatPrRef(pr) {
  if (!pr || pr.number == null) return "";
  const repo = pr.short_repo || pr.repo || "";
  return repo ? `PR ${repo}#${pr.number}` : `PR #${pr.number}`;
}

// Return top 1-2 active work refs for display on cards and search rows.
export function topWorkRefs(item, limit = 2) {
  const refs = item?.refs || {};
  const workPrs = (Array.isArray(refs.prs) ? refs.prs : []).filter(
    (p) => p && (p.role === "created" || p.role === "pushed"),
  );
  const branches = (Array.isArray(refs.branches) ? refs.branches : []).filter(
    (b) => b && b.name,
  );

  const out = [];
  if (workPrs.length && branches.length && limit >= 2) {
    out.push(formatPrRef(workPrs[0]));
    out.push(branches[0].name);
    return out;
  }
  for (const p of workPrs) {
    if (out.length >= limit) break;
    out.push(formatPrRef(p));
  }
  for (const b of branches) {
    if (out.length >= limit) break;
    out.push(b.name);
  }
  return out;
}

export function sessionFields(item) {
  const fields = [];
  const refs = item?.refs || {};

  // 1. Work refs weighted above title (created/pushed PRs, branches, FM IDs).
  const prs = Array.isArray(refs.prs) ? refs.prs : [];
  for (let i = 0; i < prs.length; i++) {
    const pr = prs[i];
    if (!pr || pr.number == null) continue;
    const role = pr.role || "mentioned";
    const isCreated = role === "created";
    const isPushed = role === "pushed";
    const weight = isCreated ? 2.4 : isPushed ? 2.0 : 0.35;
    const shortRepo = pr.short_repo || pr.repo || "";
    const fullRepo = pr.repo || shortRepo;
    const numStr = String(pr.number);
    fields.push({
      key: `pr_${i}`,
      kind: "pr",
      label: isCreated || isPushed ? "PR" : "PR (mentioned)",
      text: `PR ${shortRepo}#${numStr} (${role})`,
      weight,
      prNumber: numStr,
      prRepo: fullRepo.toLowerCase(),
      prShortRepo: shortRepo.toLowerCase(),
      prRole: role,
      searchAliases: [
        `${fullRepo.toLowerCase()}#${numStr}`,
        `${shortRepo.toLowerCase()}#${numStr}`,
        `pull/${numStr}`,
        (pr.url || "").toLowerCase(),
      ].filter(Boolean),
    });
  }

  const branches = Array.isArray(refs.branches) ? refs.branches : [];
  for (let i = 0; i < branches.length; i++) {
    const b = branches[i];
    if (!b?.name) continue;
    const text = b.worktree ? `${b.name} (${b.worktree})` : b.name;
    fields.push({
      key: `ref_branch_${i}`,
      kind: "branch",
      label: "branch",
      text,
      weight: 1.75 - Math.min(0.15, i * 0.02),
    });
  }

  const fms = Array.isArray(refs.fm) ? refs.fm : [];
  for (let i = 0; i < fms.length; i++) {
    const f = fms[i];
    const fid = typeof f === "string" ? f : f?.id;
    if (!fid) continue;
    fields.push({
      key: `ref_fm_${i}`,
      kind: "fm",
      label: "FM",
      text: fid,
      weight: 1.8 - Math.min(0.15, i * 0.02),
    });
  }

  // 2. Title, prompts, reply, workspace metadata.
  if (item.title) fields.push({ key: "title", kind: "text", label: "title", text: item.title, weight: 1.5 });
  const prompts = Array.isArray(item.last_user_prompts) ? item.last_user_prompts : [];
  for (let i = 0; i < Math.min(5, prompts.length); i++) {
    const txt = prompts[i]?.text;
    if (txt) {
      fields.push({
        key: `prompt_${i}`,
        kind: "text",
        label: i === 0 ? "last prompt" : `prompt #${i + 1}`,
        text: txt,
        weight: 1.25 - i * 0.05,
      });
    }
  }
  if (item.last_agent_message) {
    fields.push({ key: "reply", kind: "text", label: "last reply", text: item.last_agent_message, weight: 1.1 });
  }
  const where = [item.space, item.tab].filter(Boolean).join(" · ");
  if (where) fields.push({ key: "where", kind: "text", label: "space · tab", text: where, weight: 1.0 });
  if (item.branch) fields.push({ key: "branch", kind: "branch", label: "branch", text: item.branch, weight: 0.95 });
  if (item.cwd) fields.push({ key: "cwd", kind: "text", label: "cwd", text: item.cwd, weight: 0.8 });
  return fields;
}

export function scoreSession(item, query) {
  const q = (query || "").trim();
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
      const m = matchToken(f, tok);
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

  // Extra boost when a multi-word text query appears contiguously in one field.
  if (tokens.length > 1) {
    for (const f of fields) {
      const m = matchToken(f, q);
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

export function rankSessions(sessions, query) {
  const q = (query || "").trim();
  const list = Array.isArray(sessions) ? sessions : [];
  if (!q) {
    return list.map((item) => ({
      item,
      score: 0,
      matchedField: null,
      matchedText: "",
      ranges: [],
    }));
  }
  const scored = [];
  for (const item of list) {
    const hit = scoreSession(item, q);
    if (hit) scored.push(hit);
  }
  scored.sort(
    (a, b) =>
      b.score - a.score || (b.item.last_activity_ms ?? 0) - (a.item.last_activity_ms ?? 0),
  );
  return scored;
}
