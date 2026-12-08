#!/usr/bin/env python3
"""hc-hibernate: hibernate idle coding-agent terminals in herdr-core (hc) and resume on demand."""

from __future__ import annotations

import argparse
import codecs
import concurrent.futures
import dataclasses
import datetime as dt
import json
import os
import re
import select
import shlex
import signal
import sqlite3
import subprocess
import sys
import termios
import time
import tomllib
from pathlib import Path
from typing import Any

HIB_KEYS = (
    "hib.kind",
    "hib.app",
    "hib.state",
    "hib.session",
    "hib.argv",
    "hib.cwd",
    "hib.title",
    "hib.rss_mb",
    "hib.at",
)

SHELL_NAMES = frozenset({"sh", "bash", "zsh", "fish", "nu", "dash", "ksh", "tcsh", "csh"})

# Child commands that indicate active user work (background shells, builds, servers, VCS/net ops).
BUSY_CHILD_NAMES = frozenset(
    {
        "sh",
        "bash",
        "zsh",
        "fish",
        "nu",
        "make",
        "cmake",
        "ninja",
        "cargo",
        "rustc",
        "go",
        "pytest",
        "jest",
        "vitest",
        "mocha",
        "webpack",
        "vite",
        "esbuild",
        "tsc",
        "next",
        "docker",
        "kubectl",
        "helm",
        "tilt",
        "ssh",
        "scp",
        "rsync",
        "curl",
        "wget",
        "git",
        "gh",
        "terraform",
        "tofu",
        "ansible",
    }
)

# Benign MCP / idle helper processes commonly spawned as children of coding agents.
BENIGN_HELPER_TOKENS = (
    "mcp",
    "caffeinate",
    "cua-driver",
    "uv",
    "uvx",
    "npm exec",
    "npx",
    "node",
    "python",
    "deno",
    "bun",
    "language-server",
    "lsp",
)

CLAUDE_VALUE_FLAGS = frozenset(
    {
        "--add-dir",
        "--agent",
        "--agents",
        "--allowedTools",
        "--allowed-tools",
        "--append-system-prompt",
        "--append-system-prompt-file",
        "--autocompact",
        "--betas",
        "--debug",
        "--disallowedTools",
        "--disallowed-tools",
        "--effort",
        "--fallback-model",
        "--file",
        "--from-pr",
        "--input-format",
        "--json-schema",
        "--max-budget-usd",
        "--max-turns",
        "--mcp-config",
        "--model",
        "-n",
        "--name",
        "--output-format",
        "--permission-mode",
        "--permission-prompt-tool",
        "--permission-prompts",
        "--plugin-dir",
        "--prompt-suggestions",
        "--settings",
        "--setting-sources",
        "--system-prompt",
        "--system-prompt-file",
        "--system-prompt-snapshot",
        "--teleport",
        "--tools",
    }
)

CLAUDE_DROP_VALUE_FLAGS = frozenset({"-r", "--resume", "--session-id", "-p", "--print"})
CLAUDE_DROP_BOOL_FLAGS = frozenset({"-c", "--continue"})

AGY_VALUE_FLAGS = frozenset(
    {
        "--add-dir",
        "--agent",
        "--effort",
        "--input-format",
        "--json-schema",
        "--log-file",
        "--mode",
        "--model",
        "--output-format",
        "--print-timeout",
        "--project",
        "--settings",
    }
)
AGY_DROP_VALUE_FLAGS = frozenset(
    {"-r", "--resume", "--conversation", "-i", "--prompt-interactive", "-p", "--print", "--prompt"}
)
AGY_DROP_BOOL_FLAGS = frozenset({"-c", "--continue"})

CODEX_VALUE_FLAGS = frozenset(
    {
        "-c",
        "--config",
        "-m",
        "--model",
        "-p",
        "--profile",
        "-s",
        "--sandbox",
        "-a",
        "--ask-for-approval",
        "-C",
        "--cd",
        "--add-dir",
        "--enable",
        "--disable",
    }
)

# Placeholder hint phrases shown inside an empty input box by Claude / agy.
EMPTY_PLACEHOLDER_PATTERNS = (
    re.compile(r'^Try\s+"', re.IGNORECASE),
    re.compile(r"\(shift\+tab\s+to\s+cycle\)", re.IGNORECASE),
    re.compile(r"^(Auto|Plan|Accept[- ]edits?|Default|Bypass(?:\s+permissions)?)\s+mode\s*:", re.IGNORECASE),
    re.compile(r"^(Press\s+shift\+tab|Ask anything|Type a message|Send a message|Enter a message|Queue a\b|Message\b)", re.IGNORECASE),
    re.compile(r"(↵\s*send|tab\s+to\s+accept)\s*$", re.IGNORECASE),
)

# Screen cues that indicate Claude Code is sitting on a permission/trust/question dialog.
CLAUDE_BLOCKED_SCREEN_PATTERNS = (
    re.compile(r"Do you want to (proceed|allow|run|edit|create|delete)", re.IGNORECASE),
    re.compile(r"Yes,\s*(allow|I trust|proceed)", re.IGNORECASE),
    re.compile(r"Allow\s+(once|always|for this session)", re.IGNORECASE),
    re.compile(r"Esc to cancel", re.IGNORECASE),
)

DIVIDER_RE = re.compile(r"^[─━═]{16,}$")


@dataclasses.dataclass
class Config:
    idle_minutes: float = 30.0
    transcript_quiet_seconds: float = 30.0
    busy_cpu_percent: float = 5.0
    quit_timeout_seconds: float = 12.0
    never_addresses: list[str] = dataclasses.field(default_factory=list)
    never_names: list[str] = dataclasses.field(default_factory=list)
    never_cwds: list[str] = dataclasses.field(default_factory=list)
    never_labels: dict[str, str] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass
class ProcInfo:
    pid: int
    ppid: int
    rss_kb: int
    cpu_pct: float
    state: str
    comm: str


@dataclasses.dataclass
class EvalResult:
    address: str
    kind: str | None
    app: str | None
    state: str
    hibernated: bool
    needs_rearm: bool
    eligible: bool
    reasons: list[str]
    idle_minutes: float | None
    rss_mb: float
    session_id: str | None
    title: str
    cwd: str
    fg_pid: int | None
    fg_argv: list[str]
    labels: dict[str, str]


def default_config_path() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / "hc-hibernate" / "config.toml"


def load_config(path: Path | None = None, idle_minutes_override: float | None = None) -> Config:
    cfg = Config()
    p = path or default_config_path()
    if p.is_file():
        with p.open("rb") as fh:
            raw = tomllib.load(fh)
        if "idle_minutes" in raw:
            cfg.idle_minutes = float(raw["idle_minutes"])
        if "transcript_quiet_seconds" in raw:
            cfg.transcript_quiet_seconds = float(raw["transcript_quiet_seconds"])
        if "busy_cpu_percent" in raw:
            cfg.busy_cpu_percent = float(raw["busy_cpu_percent"])
        if "quit_timeout_seconds" in raw:
            cfg.quit_timeout_seconds = float(raw["quit_timeout_seconds"])
        cfg.never_addresses = [str(x) for x in raw.get("never_addresses", [])]
        cfg.never_names = [str(x) for x in raw.get("never_names", [])]
        cfg.never_cwds = [os.path.expanduser(str(x)) for x in raw.get("never_cwds", [])]
        if isinstance(raw.get("never_labels"), dict):
            cfg.never_labels = {str(k): str(v) for k, v in raw["never_labels"].items()}
    if idle_minutes_override is not None:
        cfg.idle_minutes = float(idle_minutes_override)
    return cfg


def hc_env(session: str) -> dict[str, str]:
    """Build subprocess env for `hc`, stripping caller identity so `hc send` never adds <hc> tags."""
    env = os.environ.copy()
    for key in ("HC_TERMINAL_ID", "HC_TERMINAL_SOCKET", "HC_SCOPE"):
        env.pop(key, None)
    env["HC_SESSION"] = session
    return env


class HcClient:
    """Thin wrapper around the `hc` CLI targeting one explicit session."""

    def __init__(self, session: str = "default", hc_bin: str = "hc"):
        self.session = session
        self.hc_bin = hc_bin

    def run(self, args: list[str], check: bool = True, timeout: float = 20.0) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [self.hc_bin, *args],
            env=hc_env(self.session),
            text=True,
            capture_output=True,
            check=check,
            timeout=timeout,
        )

    def ls(self, include_all: bool = False) -> list[dict[str, Any]]:
        args = ["ls", "--json"]
        if include_all:
            args.append("--all")
        res = self.run(args)
        data = json.loads(res.stdout or "{}")
        return list(data.get("terminals", []))

    def get(self, address: str) -> dict[str, Any]:
        res = self.run(["get", address, "--json"])
        return json.loads(res.stdout)

    def read(self, address: str, lines: int = 0) -> str:
        res = self.run(["read", "--lines", str(lines), address], check=False)
        return res.stdout if res.returncode == 0 else ""

    def label(self, address: str, kv: dict[str, str]) -> None:
        pairs = [f"{k}={v}" for k, v in kv.items()]
        if not pairs:
            return
        self.run(["label", address, *pairs])

    def clear_hib_labels(self, address: str) -> None:
        self.label(address, {k: "" for k in HIB_KEYS})

    def send(self, address: str, text: str, force: bool = False) -> subprocess.CompletedProcess[str]:
        args = ["send"]
        if force:
            args.append("--force")
        args.extend([address, text])
        return self.run(args, check=False)

    def keys(self, address: str, *key_names: str) -> subprocess.CompletedProcess[str]:
        return self.run(["keys", address, *key_names], check=False)


def get_focused_terminal(session: str) -> str | None:
    """Best-effort detection of the focused terminal in herdr-app (read-only)."""
    override = os.environ.get("HC_HIBERNATE_FOCUSED")
    if override is not None:
        return override.strip() or None
    if session != "default":
        return None
    try:
        res = subprocess.run(
            ["herdr-app", "status"],
            text=True,
            capture_output=True,
            timeout=3.0,
            check=False,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return None
        out = res.stdout.strip()
        try:
            data = json.loads(out)
        except json.JSONDecodeError:
            m = re.search(r"focus(?:ed)?[^\n]*\b(t[a-z0-9]+)\b", out, re.IGNORECASE)
            return m.group(1) if m else None

        # Resolve `focused_pane` via `herdr-app ls` to get the exact terminal address.
        focused_pane = data.get("focused_pane")
        if isinstance(focused_pane, str) and focused_pane:
            ls_res = subprocess.run(
                ["herdr-app", "ls"],
                text=True,
                capture_output=True,
                timeout=3.0,
                check=False,
            )
            if ls_res.returncode == 0 and ls_res.stdout.strip():
                try:
                    ls_data = json.loads(ls_res.stdout)
                    for sp in ls_data.get("spaces", []):
                        for tb in sp.get("tabs", []):
                            for tm in tb.get("terminals", []):
                                if tm.get("pane") == focused_pane and tm.get("terminal"):
                                    return str(tm["terminal"])
                except json.JSONDecodeError:
                    pass

        for key in ("focused", "focus"):
            obj = data.get(key)
            if isinstance(obj, dict) and obj.get("terminal"):
                return str(obj["terminal"])
            if isinstance(obj, str) and re.fullmatch(r"t[a-z0-9]+", obj):
                return obj
    except (OSError, subprocess.SubprocessError):
        return None
    return None


def read_process_table() -> dict[int, ProcInfo]:
    """Read process tree metadata without exposing full command lines or environment variables."""
    res = subprocess.run(
        ["ps", "-axo", "pid=,ppid=,rss=,pcpu=,state=,comm="],
        text=True,
        capture_output=True,
        timeout=5.0,
        check=False,
    )
    table: dict[int, ProcInfo] = {}
    if res.returncode != 0:
        return table
    for line in res.stdout.splitlines():
        parts = line.strip().split(None, 5)
        if len(parts) < 6:
            continue
        try:
            pid = int(parts[0])
            ppid = int(parts[1])
            rss_kb = int(parts[2])
            cpu_pct = float(parts[3])
        except ValueError:
            continue
        table[pid] = ProcInfo(
            pid=pid,
            ppid=ppid,
            rss_kb=rss_kb,
            cpu_pct=cpu_pct,
            state=parts[4],
            comm=parts[5].strip(),
        )
    return table


def process_lstart(pid: int) -> str | None:
    """Return the OS start timestamp for a PID to guard against PID reuse before signaling."""
    res = subprocess.run(
        ["ps", "-o", "lstart=", "-p", str(pid)],
        text=True,
        capture_output=True,
        timeout=3.0,
        check=False,
    )
    if res.returncode != 0:
        return None
    val = res.stdout.strip()
    return val or None


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def collect_descendants(root_pid: int, table: dict[int, ProcInfo]) -> list[ProcInfo]:
    children_map: dict[int, list[int]] = {}
    for info in table.values():
        children_map.setdefault(info.ppid, []).append(info.pid)
    result: list[ProcInfo] = []
    stack = list(children_map.get(root_pid, []))
    seen: set[int] = {root_pid}
    while stack:
        p = stack.pop()
        if p in seen:
            continue
        seen.add(p)
        if p in table:
            result.append(table[p])
        stack.extend(children_map.get(p, []))
    return result


def tree_rss_mb(root_pid: int | None, table: dict[int, ProcInfo]) -> float:
    if not root_pid or root_pid not in table:
        return 0.0
    total_kb = table[root_pid].rss_kb + sum(c.rss_kb for c in collect_descendants(root_pid, table))
    return round(total_kb / 1024.0, 1)


def find_busy_children(
    root_pid: int | None,
    table: dict[int, ProcInfo],
    busy_cpu_percent: float = 5.0,
) -> list[str]:
    """Identify busy or background-shell children beyond idle MCP/helper servers."""
    if not root_pid or root_pid not in table:
        return []
    busy: list[str] = []
    for child in collect_descendants(root_pid, table):
        base = os.path.basename(child.comm.split()[0]) if child.comm else ""
        low = child.comm.lower()
        if child.cpu_pct >= busy_cpu_percent:
            busy.append(f"{base or child.pid}({child.cpu_pct:.1f}% cpu)")
            continue
        if base in BUSY_CHILD_NAMES:
            # Allow a quiet `sh -c ...` wrapper only if all its own children are benign idle helpers.
            sub = collect_descendants(child.pid, table)
            if base in SHELL_NAMES and sub and all(
                any(tok in s.comm.lower() for tok in BENIGN_HELPER_TOKENS) and s.cpu_pct < busy_cpu_percent
                for s in sub
            ):
                continue
            busy.append(f"child:{base}(pid={child.pid})")
        elif not any(tok in low for tok in BENIGN_HELPER_TOKENS) and child.state.startswith("R"):
            busy.append(f"running:{base or child.pid}")
    return busy


def detect_agent_kind(term: dict[str, Any]) -> tuple[str | None, str | None]:
    """Return (kind, app) for a terminal if it runs a supported coding agent."""
    status = term.get("status") or {}
    app = status.get("app")
    fg = term.get("foreground") or {}
    fg_argv = fg.get("argv") or []
    fg_name = (fg.get("name") or "").lower()
    exe = os.path.basename(fg_argv[0]).lower() if fg_argv else ""

    if app == "claude-code" or exe == "claude":
        return "claude", app or "claude-code"
    if app == "antigravity" or exe == "agy" or fg_name == "agy":
        return "agy", app or "antigravity"
    if app == "codex" or exe == "codex" or fg_name == "codex":
        return "codex", app or "codex"
    if app == "fake-agent":
        return "fake", app
    return None, app


def is_stub_running(term: dict[str, Any]) -> bool:
    fg = term.get("foreground") or {}
    argv = fg.get("argv") or []
    joined = " ".join(argv)
    return ("hc_hibernate.py" in joined or "hc-hibernate" in joined) and " stub" in joined


def is_shell_foreground(term: dict[str, Any]) -> bool:
    fg = term.get("foreground") or {}
    name = os.path.basename(fg.get("name") or "").lstrip("-").lower()
    argv = fg.get("argv") or []
    exe = os.path.basename(argv[0]).lstrip("-").lower() if argv else ""
    return name in SHELL_NAMES or exe in SHELL_NAMES


def read_claude_session_meta(
    fg_pid: int | None,
    table: dict[int, ProcInfo],
    home: Path | None = None,
) -> dict[str, Any] | None:
    """Read Claude Code's ~/.claude/sessions/<pid>.json for the foreground pid or its subtree."""
    if not fg_pid:
        return None
    home_dir = home or Path.home()
    candidate_pids = [fg_pid] + [c.pid for c in collect_descendants(fg_pid, table)]
    for pid in candidate_pids:
        sess_file = home_dir / ".claude" / "sessions" / f"{pid}.json"
        if sess_file.is_file():
            try:
                data = json.loads(sess_file.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("sessionId"):
                    return data
            except (OSError, json.JSONDecodeError):
                pass
    return None


def resolve_session_id(
    kind: str,
    fg_pid: int | None,
    term: dict[str, Any],
    table: dict[int, ProcInfo],
    home: Path | None = None,
) -> tuple[str | None, Path | None]:
    """Return (session_id, optional_transcript_path) for the live agent process."""
    home_dir = home or Path.home()
    if not fg_pid:
        return None, None

    if kind == "claude":
        meta = read_claude_session_meta(fg_pid, table, home=home_dir)
        if meta and meta.get("sessionId"):
            sid = str(meta["sessionId"])
            transcript = _find_claude_transcript(home_dir, sid)
            return sid, transcript
        return None, None

    if kind == "agy":
        sid = _lsof_find_pattern(fg_pid, re.compile(r"/\.gemini/antigravity-cli/presence/([^/]+)\.lock$"))
        if sid:
            transcript = home_dir / ".gemini" / "antigravity-cli" / "brain" / sid / ".system_generated" / "logs" / "transcript.jsonl"
            return sid, transcript if transcript.is_file() else None
        return None, None

    if kind == "codex":
        sid = _lsof_find_pattern(
            fg_pid,
            re.compile(r"/\.codex/sessions/.+?-([0-9a-fA-F-]{36})\.jsonl$"),
        )
        return sid, None

    if kind == "fake":
        fg_argv = (term.get("foreground") or {}).get("argv") or []
        for idx, tok in enumerate(fg_argv):
            if tok == "--session-id" and idx + 1 < len(fg_argv):
                return fg_argv[idx + 1], None
            if tok.startswith("--session-id="):
                return tok.split("=", 1)[1], None
        return None, None

    return None, None


def _find_claude_transcript(home_dir: Path, session_id: str) -> Path | None:
    projects = home_dir / ".claude" / "projects"
    if not projects.is_dir():
        return None
    for match in projects.glob(f"*/{session_id}.jsonl"):
        if match.is_file():
            return match
    return None


def _clean_title(raw: str | None, max_len: int = 100) -> str:
    if not raw:
        return ""
    s = re.sub(r"\s+", " ", raw).strip()
    # Avoid stacked 💤 prefixes if a pane is re-hibernated before the agent resets its OSC title.
    while s.startswith("💤"):
        s = s[1:].strip()
    if len(s) > max_len:
        s = s[: max_len - 1].rstrip() + "…"
    return s


def read_agy_conversation_title(conversation_id: str, home: Path | None = None) -> str | None:
    """Read an agy conversation's real title from ~/.gemini/antigravity-cli/conversation_summaries.db."""
    if not conversation_id:
        return None
    home_dir = home or Path.home()
    db_path = home_dir / ".gemini" / "antigravity-cli" / "conversation_summaries.db"
    if not db_path.is_file():
        return None
    con: sqlite3.Connection | None = None
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0)
        row = con.execute(
            "SELECT title, preview FROM conversation_summaries WHERE conversation_id = ?",
            (conversation_id,),
        ).fetchone()
        if row:
            cand = _clean_title(row[0]) or _clean_title(row[1])
            if cand:
                return cand
        fts_row = con.execute(
            "SELECT title FROM conversations_fts WHERE conversation_id = ? AND chunk_index = -1 AND title != '' LIMIT 1",
            (conversation_id,),
        ).fetchone()
        if fts_row:
            cand = _clean_title(fts_row[0])
            if cand:
                return cand
    except sqlite3.Error:
        return None
    finally:
        if con is not None:
            try:
                con.close()
            except sqlite3.Error:
                pass
    return None


def read_claude_session_title(
    session_id: str,
    transcript_path: Path | None = None,
    home: Path | None = None,
) -> str | None:
    """Read a Claude Code session's title (custom-title > ai-title > summary > agent-name) from its JSONL."""
    if not session_id:
        return None
    home_dir = home or Path.home()
    path = transcript_path or _find_claude_transcript(home_dir, session_id)
    if not path or not path.is_file():
        return None
    custom_title = ""
    ai_title = ""
    summary = ""
    agent_name = ""
    markers = ('"custom-title"', '"ai-title"', '"summary"', '"agent-name"')
    try:
        with path.open(encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                if not any(m in line for m in markers):
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue
                rec_type = obj.get("type")
                if rec_type == "custom-title" and isinstance(obj.get("customTitle"), str):
                    val = _clean_title(obj["customTitle"])
                    if val:
                        custom_title = val
                elif rec_type == "ai-title" and isinstance(obj.get("aiTitle"), str):
                    val = _clean_title(obj["aiTitle"])
                    if val:
                        ai_title = val
                elif rec_type == "summary" and isinstance(obj.get("summary"), str):
                    val = _clean_title(obj["summary"])
                    if val:
                        summary = val
                elif rec_type == "agent-name" and isinstance(obj.get("agentName"), str):
                    val = _clean_title(obj["agentName"])
                    if val:
                        agent_name = val
    except OSError:
        return None
    return custom_title or ai_title or summary or agent_name or None


def resolve_session_title(
    kind: str | None,
    session_id: str | None,
    transcript_path: Path | None,
    fallback_title: str,
    home: Path | None = None,
) -> str:
    """Resolve the session's real title for agy/claude, falling back to the pane title when absent."""
    if kind == "agy" and session_id:
        found = read_agy_conversation_title(session_id, home=home)
        if found:
            return found
    elif kind == "claude" and session_id:
        found = read_claude_session_title(session_id, transcript_path=transcript_path, home=home)
        if found:
            return found
    return _clean_title(fallback_title) or fallback_title


def _lsof_find_pattern(pid: int, pattern: re.Pattern[str]) -> str | None:
    try:
        res = subprocess.run(
            ["lsof", "-Fn", "-p", str(pid)],
            text=True,
            capture_output=True,
            timeout=5.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0:
        return None
    for line in res.stdout.splitlines():
        if not line.startswith("n"):
            continue
        m = pattern.search(line[1:])
        if m:
            return m.group(1)
    return None


def _lsof_find_patterns_batch(pids: list[int], pattern: re.Pattern[str]) -> dict[int, str]:
    """Batch `lsof -Fn -p pid1,pid2,...` into one call for fast multi-pane session resolution."""
    if not pids:
        return {}
    pid_arg = ",".join(str(p) for p in sorted(set(pids)))
    try:
        res = subprocess.run(
            ["lsof", "-Fn", "-p", pid_arg],
            text=True,
            capture_output=True,
            timeout=5.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    out: dict[int, str] = {}
    cur_pid: int | None = None
    for line in res.stdout.splitlines():
        if line.startswith("p"):
            try:
                cur_pid = int(line[1:])
            except ValueError:
                cur_pid = None
        elif line.startswith("n") and cur_pid is not None and cur_pid not in out:
            m = pattern.search(line[1:])
            if m:
                out[cur_pid] = m.group(1)
    return out


# Noise filters for extracting real user-typed prompts from transcripts.
_HC_TAG_PREFIX_RE = re.compile(r"^\s*<hc\s+from=[^>]+>", re.IGNORECASE)
_PASTED_CONTENT_WRAP_RE = re.compile(
    r"^\s*<pasted_content\b[^>]*>(.*?)</pasted_content[^>]*>\s*$",
    re.DOTALL | re.IGNORECASE,
)
_NOISE_TAG_PREFIX_RE = re.compile(
    r"^\s*<(?:local-command-caveat|local-command-stdout|local-command-stderr|"
    r"command-name|command-message|command-args|system-reminder|task-notification|"
    r"user-prompt-submit-hook|hc\b)[^>]*>",
    re.IGNORECASE,
)
_LOCAL_CMD_TAG_ANYWHERE_RE = re.compile(
    r"<(?:local-command-caveat|local-command-stdout|local-command-stderr|command-name)\b[^>]*>",
    re.IGNORECASE,
)
_SLASH_CMD_RE = re.compile(r"^/[a-zA-Z][a-zA-Z0-9:_-]*(?:\s|$)")
_FS_PATH_PREFIX_RE = re.compile(
    r"^/(?:Users|private|tmp|var|etc|opt|usr|home|mnt|srv|Library|Applications|Volumes|bin|sbin|System)/"
)
_NOISE_TEXT_PREFIXES = (
    "[Request interrupted by user",
    "This session is being continued from a previous conversation",
    "Caveat: The messages below were generated by the user while running local commands",
)


_USER_REQUEST_RE = re.compile(r"<USER_REQUEST>(.*?)</USER_REQUEST>", re.DOTALL)
_EXTRA_META_RE = re.compile(
    r"<(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SYSTEM_MESSAGE)>.*?</(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SYSTEM_MESSAGE)>",
    re.DOTALL,
)


def unwrap_user_prompt(text: str) -> str:
    """Strip agy <USER_REQUEST>/<ADDITIONAL_METADATA> framing to recover the real typed prompt."""
    s = text or ""
    m = _USER_REQUEST_RE.search(s)
    if m:
        s = m.group(1)
    else:
        s = _EXTRA_META_RE.sub("", s)
    return s.strip()


def _strip_pasted_wrapper(text: str) -> str:
    """Unwrap one or more outer <pasted_content ...>...</pasted_content...> envelopes."""
    s = (text or "").strip()
    for _ in range(3):
        m = _PASTED_CONTENT_WRAP_RE.match(s)
        if not m:
            break
        s = m.group(1).strip()
    return s


def truncate_middle(text: str, max_chars: int = 240) -> str:
    """Collapse whitespace and truncate long text middle-out, keeping head and tail."""
    cleaned = re.sub(r"\s+", " ", text or "").strip()
    if len(cleaned) <= max_chars or max_chars < 10:
        return cleaned
    sep = " … "
    budget = max_chars - len(sep)
    head_len = (budget * 2) // 3
    tail_len = budget - head_len
    return f"{cleaned[:head_len].rstrip()}{sep}{cleaned[-tail_len:].lstrip()}"


def is_real_user_prompt(text: str) -> bool:
    """Return True if text is a real user-typed prompt rather than system/command/hc-send noise."""
    s = (text or "").strip()
    if not s:
        return False
    # Check both raw and <pasted_content>-unwrapped text for <hc from="..."> agent relays.
    inner = _strip_pasted_wrapper(s)
    if _HC_TAG_PREFIX_RE.match(s) or _HC_TAG_PREFIX_RE.match(inner):
        return False
    if _NOISE_TAG_PREFIX_RE.match(s) or _NOISE_TAG_PREFIX_RE.match(inner):
        return False
    if _LOCAL_CMD_TAG_ANYWHERE_RE.search(s):
        return False
    if any(s.startswith(prefix) or inner.startswith(prefix) for prefix in _NOISE_TEXT_PREFIXES):
        return False
    # Skip slash commands like /exit, /compact, /model haiku (but allow filesystem paths like /tmp/foo).
    if inner.startswith("/") and "\n" not in inner and len(inner) < 120:
        if _SLASH_CMD_RE.match(inner) and not _FS_PATH_PREFIX_RE.match(inner):
            return False
    return True


def _parse_iso_ms(ts: Any) -> int | None:
    if isinstance(ts, (int, float)):
        return int(ts * 1000) if ts < 1e11 else int(ts)
    if not isinstance(ts, str) or not ts.strip():
        return None
    s = ts.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        return int(dt.datetime.fromisoformat(s).timestamp() * 1000)
    except ValueError:
        return None


def _ms_to_iso(ms: int | None) -> str | None:
    if ms is None:
        return None
    return dt.datetime.fromtimestamp(ms / 1000.0, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def read_git_branch(cwd: str) -> str | None:
    """Fast pure-Python git branch lookup via .git/HEAD (handles worktrees, zero subprocesses)."""
    if not cwd:
        return None
    try:
        cur = Path(cwd)
        if not cur.is_dir():
            return None
        for parent in (cur, *cur.parents):
            dot_git = parent / ".git"
            if dot_git.is_dir():
                head_file = dot_git / "HEAD"
            elif dot_git.is_file():
                line = dot_git.read_text(encoding="utf-8", errors="ignore").strip()
                if not line.lower().startswith("gitdir:"):
                    continue
                gitdir = Path(line.split(":", 1)[1].strip())
                if not gitdir.is_absolute():
                    gitdir = (parent / gitdir).resolve()
                head_file = gitdir / "HEAD"
            else:
                continue
            if not head_file.is_file():
                return None
            head = head_file.read_text(encoding="utf-8", errors="ignore").strip()
            if head.startswith("ref:"):
                ref = head.split(":", 1)[1].strip()
                return ref.removeprefix("refs/heads/")
            return head[:8] if head else None
    except OSError:
        return None
    return None


def default_transcript_cache_path() -> Path:
    xdg = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg) if xdg else Path.home() / ".cache"
    return base / "hc-hibernate" / "transcript-cache.json"


def _load_transcript_cache(cache_path: Path) -> dict[str, Any]:
    try:
        if cache_path.is_file():
            data = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except (OSError, json.JSONDecodeError):
        pass
    return {}


def _save_transcript_cache(cache_path: Path, cache: dict[str, Any]) -> None:
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        # Bound cache size so old deleted transcripts do not accumulate forever.
        if len(cache) > 500:
            newest = sorted(cache.items(), key=lambda kv: kv[1].get("mtime_ns", 0), reverse=True)[:400]
            cache = dict(newest)
        tmp = cache_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(cache), encoding="utf-8")
        tmp.replace(cache_path)
    except OSError:
        pass


def parse_claude_transcript(
    path: Path,
    *,
    max_prompts: int = 5,
    prompt_max_chars: int = 240,
    reply_max_chars: int = 320,
) -> dict[str, Any]:
    """Single-pass parse of a Claude Code session JSONL for title, last reply, prompts, and /clear lineage."""
    custom_title = ""
    ai_title = ""
    summary = ""
    agent_name = ""
    last_reply = ""
    last_activity_ms: int | None = None
    prompts: list[dict[str, Any]] = []
    derived_from_ids: list[str] = []
    has_clear = False

    try:
        with path.open(encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue
                rec_type = obj.get("type")
                ts_raw = obj.get("timestamp")
                ts_ms = _parse_iso_ms(ts_raw)
                if ts_ms is not None and (last_activity_ms is None or ts_ms > last_activity_ms):
                    last_activity_ms = ts_ms

                if rec_type == "derived-from":
                    sessions_list = obj.get("sessions")
                    if isinstance(sessions_list, list):
                        for entry in sessions_list:
                            if isinstance(entry, dict) and isinstance(entry.get("id"), str) and entry["id"]:
                                derived_from_ids.append(entry["id"])
                            elif isinstance(entry, str) and entry:
                                derived_from_ids.append(entry)
                elif rec_type == "system" and obj.get("subtype") == "local_command":
                    if str(obj.get("commandRun") or "").strip() == "/clear":
                        has_clear = True
                elif rec_type == "custom-title" and isinstance(obj.get("customTitle"), str):
                    val = _clean_title(obj["customTitle"])
                    if val:
                        custom_title = val
                elif rec_type == "ai-title" and isinstance(obj.get("aiTitle"), str):
                    val = _clean_title(obj["aiTitle"])
                    if val:
                        ai_title = val
                elif rec_type == "summary" and isinstance(obj.get("summary"), str):
                    val = _clean_title(obj["summary"])
                    if val:
                        summary = val
                elif rec_type == "agent-name" and isinstance(obj.get("agentName"), str):
                    val = _clean_title(obj["agentName"])
                    if val:
                        agent_name = val
                elif rec_type == "user":
                    if obj.get("isMeta") or obj.get("isSidechain"):
                        continue
                    msg = obj.get("message") or {}
                    content = msg.get("content")
                    text = ""
                    if isinstance(content, str):
                        text = content
                    elif isinstance(content, list):
                        parts = [
                            b.get("text", "")
                            for b in content
                            if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)
                        ]
                        text = "\n".join(parts)
                    if "<command-name>/clear</command-name>" in text or text.strip() == "/clear":
                        has_clear = True
                    if is_real_user_prompt(text):
                        prompts.append(
                            {
                                "text": truncate_middle(text, prompt_max_chars),
                                "timestamp": _ms_to_iso(ts_ms) or (ts_raw if isinstance(ts_raw, str) else None),
                            }
                        )
                elif rec_type == "assistant":
                    if obj.get("isSidechain"):
                        continue
                    msg = obj.get("message") or {}
                    content = msg.get("content")
                    text = ""
                    if isinstance(content, str):
                        text = content
                    elif isinstance(content, list):
                        parts = [
                            b.get("text", "")
                            for b in content
                            if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)
                        ]
                        text = "\n".join(parts)
                    cleaned = text.strip()
                    if cleaned:
                        last_reply = truncate_middle(cleaned, reply_max_chars)
    except OSError:
        pass

    recent_prompts = list(reversed(prompts[-max_prompts:]))
    return {
        "title": custom_title or ai_title or summary or agent_name or None,
        "last_agent_message": last_reply or None,
        "last_user_prompts": recent_prompts,
        "last_activity_ms": last_activity_ms,
        "derived_from_ids": derived_from_ids,
        "has_clear": has_clear,
    }


def parse_agy_transcript(
    path: Path,
    *,
    max_prompts: int = 5,
    prompt_max_chars: int = 240,
    reply_max_chars: int = 320,
) -> dict[str, Any]:
    """Single-pass parse of an agy brain/<id>/.system_generated/logs/transcript.jsonl."""
    last_reply = ""
    last_activity_ms: int | None = None
    prompts: list[dict[str, Any]] = []

    try:
        with path.open(encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue
                rec_type = obj.get("type")
                ts_raw = obj.get("created_at")
                ts_ms = _parse_iso_ms(ts_raw)
                if ts_ms is not None and (last_activity_ms is None or ts_ms > last_activity_ms):
                    last_activity_ms = ts_ms

                if rec_type == "USER_INPUT" and obj.get("source") == "USER_EXPLICIT":
                    content = obj.get("content")
                    if isinstance(content, str):
                        unwrapped = unwrap_user_prompt(content)
                        if is_real_user_prompt(unwrapped):
                            prompts.append(
                                {
                                    "text": truncate_middle(unwrapped, prompt_max_chars),
                                    "timestamp": _ms_to_iso(ts_ms) or (ts_raw if isinstance(ts_raw, str) else None),
                                }
                            )
                elif rec_type == "PLANNER_RESPONSE":
                    content = obj.get("content")
                    if isinstance(content, str) and content.strip():
                        last_reply = truncate_middle(content.strip(), reply_max_chars)
    except OSError:
        pass

    recent_prompts = list(reversed(prompts[-max_prompts:]))
    return {
        "title": None,
        "last_agent_message": last_reply or None,
        "last_user_prompts": recent_prompts,
        "last_activity_ms": last_activity_ms,
    }


def _find_agy_transcript(home_dir: Path, conversation_id: str) -> Path | None:
    logs_dir = home_dir / ".gemini" / "antigravity-cli" / "brain" / conversation_id / ".system_generated" / "logs"
    for name in ("transcript.jsonl", "transcript_full.jsonl"):
        p = logs_dir / name
        if p.is_file():
            return p
    return None


def _get_cached_transcript_summary(
    kind: str,
    path: Path | None,
    cache: dict[str, Any],
) -> tuple[dict[str, Any], bool]:
    """Return (parsed_summary, cache_dirty) using (mtime_ns, size) caching."""
    empty = {"title": None, "last_agent_message": None, "last_user_prompts": [], "last_activity_ms": None}
    if not path:
        return empty, False
    try:
        st = path.stat()
    except OSError:
        return empty, False
    # Bump cache key version whenever parsing logic changes so stale cached entries refresh automatically.
    key = f"v3:{kind}:{path}"
    hit = cache.get(key)
    if (
        isinstance(hit, dict)
        and hit.get("mtime_ns") == st.st_mtime_ns
        and hit.get("size") == st.st_size
        and "data" in hit
    ):
        return hit["data"], False

    if kind == "claude":
        data = parse_claude_transcript(path)
    elif kind == "agy":
        data = parse_agy_transcript(path)
    else:
        return empty, False

    cache[key] = {"mtime_ns": st.st_mtime_ns, "size": st.st_size, "data": data}
    return data, True


def resolve_claude_before_clear_summary(
    transcript_path: Path,
    current_summary: dict[str, Any],
    claude_transcripts: dict[str, Path],
    active_sids: set[str],
    cache: dict[str, Any],
) -> tuple[dict[str, Any] | None, bool]:
    """Follow Claude's derived-from lineage (or sibling fallback) when a /clear'd transcript has no prompts."""
    if current_summary.get("last_user_prompts") or current_summary.get("last_agent_message"):
        return None, False

    any_dirty = False
    visited: set[str] = {transcript_path.stem}

    # 1. Primary: follow explicit `derived-from` session lineage (up to 5 hops for chained /clear).
    queue = list(reversed(current_summary.get("derived_from_ids") or []))
    hops = 0
    while queue and hops < 5:
        prev_sid = queue.pop(0)
        if not prev_sid or prev_sid in visited:
            continue
        visited.add(prev_sid)
        hops += 1
        prev_path = transcript_path.parent / f"{prev_sid}.jsonl"
        if not prev_path.is_file():
            prev_path = claude_transcripts.get(prev_sid)
        if not prev_path or not prev_path.is_file():
            continue
        prev_sum, dirty = _get_cached_transcript_summary("claude", prev_path, cache)
        if dirty:
            any_dirty = True
        if prev_sum.get("last_user_prompts") or prev_sum.get("last_agent_message") or prev_sum.get("title"):
            return prev_sum, any_dirty
        for deeper in reversed(prev_sum.get("derived_from_ids") or []):
            if deeper not in visited:
                queue.append(deeper)

    # 2. Secondary fallback when /clear occurred without a derived-from record: newest prior sibling in same project.
    if current_summary.get("has_clear"):
        try:
            cur_mtime = transcript_path.stat().st_mtime_ns
            siblings: list[tuple[int, Path]] = []
            for sib in transcript_path.parent.glob("*.jsonl"):
                if sib.stem in visited or sib.stem in active_sids:
                    continue
                try:
                    st = sib.stat()
                except OSError:
                    continue
                if st.st_mtime_ns <= cur_mtime and st.st_size > 0:
                    siblings.append((st.st_mtime_ns, sib))
            siblings.sort(key=lambda x: x[0], reverse=True)
            for _, sib in siblings[:5]:
                prev_sum, dirty = _get_cached_transcript_summary("claude", sib, cache)
                if dirty:
                    any_dirty = True
                if prev_sum.get("last_user_prompts") or prev_sum.get("last_agent_message") or prev_sum.get("title"):
                    return prev_sum, any_dirty
        except OSError:
            pass

    return None, any_dirty


def read_herdr_pane_locations(session: str) -> dict[str, dict[str, str]]:
    """Map terminal address -> {space, tab} via a single read-only `herdr-app ls` call."""
    if session != "default":
        return {}
    try:
        res = subprocess.run(
            ["herdr-app", "ls"],
            text=True,
            capture_output=True,
            timeout=3.0,
            check=False,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return {}
        data = json.loads(res.stdout)
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return {}
    mapping: dict[str, dict[str, str]] = {}
    for sp in data.get("spaces", []):
        sp_name = str(sp.get("name") or "")
        for tb in sp.get("tabs", []):
            tb_name = str(tb.get("name") or "")
            for tm in tb.get("terminals", []):
                addr = tm.get("terminal")
                if addr:
                    mapping[str(addr)] = {"space": sp_name, "tab": tb_name}
    return mapping


def _batch_read_agy_titles(conversation_ids: list[str], home_dir: Path) -> dict[str, str]:
    """Read titles for all agy conversations in one read-only SQLite connection."""
    if not conversation_ids:
        return {}
    db_path = home_dir / ".gemini" / "antigravity-cli" / "conversation_summaries.db"
    if not db_path.is_file():
        return {}
    titles: dict[str, str] = {}
    con: sqlite3.Connection | None = None
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0)
        placeholders = ",".join("?" for _ in conversation_ids)
        for cid, title, preview in con.execute(
            f"SELECT conversation_id, title, preview FROM conversation_summaries WHERE conversation_id IN ({placeholders})",
            conversation_ids,
        ):
            cand = _clean_title(title) or _clean_title(preview)
            if cand:
                titles[str(cid)] = cand
        missing = [c for c in conversation_ids if c not in titles]
        if missing:
            ph2 = ",".join("?" for _ in missing)
            for cid, title in con.execute(
                f"SELECT conversation_id, title FROM conversations_fts "
                f"WHERE conversation_id IN ({ph2}) AND chunk_index = -1 AND title != ''",
                missing,
            ):
                cand = _clean_title(title)
                if cand and str(cid) not in titles:
                    titles[str(cid)] = cand
    except sqlite3.Error:
        return titles
    finally:
        if con is not None:
            try:
                con.close()
            except sqlite3.Error:
                pass
    return titles


def collect_sessions(
    client: HcClient,
    *,
    home: Path | None = None,
    cache_path: Path | None = None,
    now_ms: int | None = None,
) -> list[dict[str, Any]]:
    """Fast read-only collection of all live and hibernated agent sessions with transcript summaries."""
    home_dir = home or Path.home()
    now = now_ms if now_ms is not None else int(time.time() * 1000)
    listed = client.ls(include_all=False)
    addrs = [item["address"] for item in listed]

    # Parallel `hc get` + `herdr-app ls` + `ps` to keep ~40 panes well under 1 s.
    detailed: list[dict[str, Any]] = []
    locations: dict[str, dict[str, str]] = {}
    proc_table: dict[int, ProcInfo] = {}

    def _safe_get(a: str) -> dict[str, Any] | None:
        try:
            return client.get(a)
        except (subprocess.CalledProcessError, OSError):
            return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        loc_fut = pool.submit(read_herdr_pane_locations, client.session)
        ps_fut = pool.submit(read_process_table)
        get_futs = [pool.submit(_safe_get, a) for a in addrs]
        locations = loc_fut.result()
        proc_table = ps_fut.result()
        for fut in get_futs:
            term = fut.result()
            if term is not None:
                detailed.append(term)

    # Identify agent panes (both live and hibernated) and batch lsof for live agy/codex pids.
    agent_terms: list[tuple[dict[str, Any], str, bool]] = []
    agy_pids: list[int] = []
    codex_pids: list[int] = []
    for term in detailed:
        labels = term.get("labels") or {}
        hib_kind = labels.get("hib.kind")
        if hib_kind:
            agent_terms.append((term, str(hib_kind), True))
            continue
        kind, _ = detect_agent_kind(term)
        if kind is None:
            continue
        agent_terms.append((term, kind, False))
        fg_pid = (term.get("foreground") or {}).get("pid")
        if fg_pid:
            if kind == "agy":
                agy_pids.append(int(fg_pid))
            elif kind == "codex":
                codex_pids.append(int(fg_pid))

    agy_sids_by_pid = _lsof_find_patterns_batch(
        agy_pids, re.compile(r"/\.gemini/antigravity-cli/presence/([^/]+)\.lock$")
    )
    codex_sids_by_pid = _lsof_find_patterns_batch(
        codex_pids, re.compile(r"/\.codex/sessions/.+?-([0-9a-fA-F-]{36})\.jsonl$")
    )

    # Pre-index Claude JSONL paths once across ~/.claude/projects/*/*.jsonl.
    claude_transcripts: dict[str, Path] = {}
    projects_dir = home_dir / ".claude" / "projects"
    if projects_dir.is_dir():
        for p in projects_dir.glob("*/*.jsonl"):
            claude_transcripts[p.stem] = p

    # Resolve session IDs for all agent panes and batch-read agy titles from SQLite.
    resolved_rows: list[tuple[dict[str, Any], str, bool, str | None, dict[str, Any] | None]] = []
    agy_cids: list[str] = []
    for term, kind, hibernated in agent_terms:
        labels = term.get("labels") or {}
        fg_pid = (term.get("foreground") or {}).get("pid")
        cmeta: dict[str, Any] | None = None
        sid: str | None = None
        if hibernated:
            sid = labels.get("hib.session") or None
        elif kind == "claude":
            cmeta = read_claude_session_meta(fg_pid, proc_table, home=home_dir)
            sid = str(cmeta["sessionId"]) if cmeta and cmeta.get("sessionId") else None
        elif kind == "agy":
            sid = agy_sids_by_pid.get(int(fg_pid)) if fg_pid else None
        elif kind == "codex":
            sid = codex_sids_by_pid.get(int(fg_pid)) if fg_pid else None
        elif kind == "fake":
            sid, _ = resolve_session_id("fake", fg_pid, term, proc_table, home=home_dir)
        if kind == "agy" and sid:
            agy_cids.append(sid)
        resolved_rows.append((term, kind, hibernated, sid, cmeta))

    agy_titles = _batch_read_agy_titles(agy_cids, home_dir)
    active_claude_sids = {sid for _, k, _, sid, _ in resolved_rows if k == "claude" and sid}

    cpath = cache_path or default_transcript_cache_path()
    cache = _load_transcript_cache(cpath)
    cache_dirty = False
    branch_cache: dict[str, str | None] = {}
    records: list[dict[str, Any]] = []

    for term, kind, hibernated, sid, cmeta in resolved_rows:
        addr = term["address"]
        labels = term.get("labels") or {}
        fg = term.get("foreground") or {}
        status = term.get("status") or {}
        cwd = (labels.get("hib.cwd") if hibernated else None) or fg.get("cwd") or term.get("cwd") or ""

        if cwd not in branch_cache:
            branch_cache[cwd] = read_git_branch(cwd)
        branch = branch_cache[cwd]

        transcript_path: Path | None = None
        if sid:
            if kind == "claude":
                transcript_path = claude_transcripts.get(sid)
            elif kind == "agy":
                transcript_path = _find_agy_transcript(home_dir, sid)

        summary, dirty = _get_cached_transcript_summary(kind, transcript_path, cache)
        if dirty:
            cache_dirty = True

        before_clear = False
        if kind == "claude" and transcript_path is not None:
            prev_summary, fb_dirty = resolve_claude_before_clear_summary(
                transcript_path, summary, claude_transcripts, active_claude_sids, cache
            )
            if fb_dirty:
                cache_dirty = True
            if prev_summary is not None:
                before_clear = True
                summary = {
                    **summary,
                    "title": summary.get("title") or prev_summary.get("title"),
                    "last_agent_message": prev_summary.get("last_agent_message"),
                    "last_user_prompts": prev_summary.get("last_user_prompts") or [],
                    "last_activity_ms": max(
                        summary.get("last_activity_ms") or 0,
                        prev_summary.get("last_activity_ms") or 0,
                    )
                    or None,
                }

        # State and idle time.
        status_ms = term.get("status_ms")
        if hibernated:
            state = "hibernated"
            hib_ms = _parse_iso_ms(labels.get("hib.at"))
            idle_mins = round(max(0.0, (now - hib_ms) / 60000.0), 1) if hib_ms is not None else None
        else:
            state = status.get("state") or ("finished" if term.get("state") != "live" else "unknown")
            if kind == "claude" and state == "unknown" and cmeta:
                if cmeta.get("status") == "idle":
                    state = "idle"
                    updated = cmeta.get("statusUpdatedAt") or cmeta.get("updatedAt")
                    if isinstance(updated, (int, float)):
                        status_ms = updated
                elif cmeta.get("status") in ("working", "busy", "running"):
                    state = "working"
            idle_mins = (
                round(max(0.0, (now - status_ms) / 60000.0), 1)
                if isinstance(status_ms, (int, float))
                else None
            )

        # Title priority: resolved session title -> hib.title -> pane title -> address.
        fallback_title = _clean_title(labels.get("hib.title")) or _clean_title(term.get("title")) or addr
        if kind == "agy" and sid and sid in agy_titles:
            title = agy_titles[sid]
        elif kind == "claude" and summary.get("title"):
            title = summary["title"]
        else:
            title = fallback_title
        if before_clear and "(before /clear)" not in title:
            title = f"{title} (before /clear)"

        # Last agent message: hc status.msg when non-empty and distinct from title, else last assistant text.
        status_msg = (status.get("msg") or "").strip() if not hibernated else ""
        if status_msg and status_msg.lower() != (title or "").strip().lower():
            last_agent_msg = truncate_middle(status_msg, 320)
        else:
            last_agent_msg = summary.get("last_agent_message") or (truncate_middle(status_msg, 320) if status_msg else None)

        # Last activity timestamp (most recent signal among transcript, status_ms, hib.at, created_ms).
        activity_candidates = [
            summary.get("last_activity_ms"),
            int(status_ms) if isinstance(status_ms, (int, float)) else None,
            _parse_iso_ms(labels.get("hib.at")) if hibernated else None,
            int(term["created_ms"]) if isinstance(term.get("created_ms"), (int, float)) else None,
        ]
        valid_ts = [t for t in activity_candidates if isinstance(t, int) and t > 0]
        last_activity_ms = max(valid_ts) if valid_ts else now

        loc = locations.get(addr) or {}
        records.append(
            {
                "address": addr,
                "space": loc.get("space") or None,
                "tab": loc.get("tab") or None,
                "kind": kind,
                "state": state,
                "hibernated": hibernated,
                "before_clear": before_clear,
                "idle_minutes": idle_mins,
                "title": title,
                "last_agent_message": last_agent_msg,
                "last_user_prompts": summary.get("last_user_prompts") or [],
                "cwd": cwd,
                "branch": branch,
                "last_activity_ms": last_activity_ms,
                "last_activity": _ms_to_iso(last_activity_ms),
            }
        )

    if cache_dirty:
        _save_transcript_cache(cpath, cache)

    records.sort(key=lambda r: r.get("last_activity_ms") or 0, reverse=True)
    return records


def detect_draft(kind: str | None, screen_text: str) -> bool:
    """Inspect `hc read` screen output for an unsent draft in the agent's input box."""
    if not screen_text:
        return False
    lines = [ln.rstrip() for ln in screen_text.splitlines()]
    # Match only Unicode box-drawing rules near the bottom of the screen to avoid markdown `---` rules.
    dividers = [i for i, ln in enumerate(lines) if DIVIDER_RE.match(ln.strip())]
    expected_prefixes: tuple[str, ...] = ("❯",) if kind == "claude" else (">",) if kind == "agy" else ("❯", ">")

    # Scan bottom-up for the input box bounded by two Unicode dividers near the bottom of the screen.
    min_box_bottom = max(0, len(lines) - 16)
    for k in range(len(dividers) - 1, 0, -1):
        top, bot = dividers[k - 1], dividers[k]
        if bot < min_box_bottom:
            break
        if not (1 <= (bot - top) <= 15):
            continue
        box_lines = [raw.replace("\xa0", " ").strip() for raw in lines[top + 1 : bot]]
        non_empty = [b for b in box_lines if b]
        if not non_empty:
            return False
        if not non_empty[0].startswith(expected_prefixes):
            continue
        prompt_text_lines: list[str] = []
        for idx, cleaned in enumerate(non_empty):
            if idx == 0 and cleaned.startswith(expected_prefixes):
                after = cleaned[1:].strip()
                if after:
                    prompt_text_lines.append(after)
            else:
                prompt_text_lines.append(cleaned)
        if not prompt_text_lines:
            return False
        joined = " ".join(prompt_text_lines).strip()
        if any(pat.search(joined) for pat in EMPTY_PLACEHOLDER_PATTERNS):
            return False
        return True

    # Fallback for simple prompts (e.g. fake agent or non-boxed TUI): inspect last non-empty prompt line.
    if kind == "fake":
        for ln in reversed(lines):
            s = ln.replace("\xa0", " ").strip()
            if not s:
                continue
            if s.startswith("PROMPT>"):
                return bool(s[len("PROMPT>") :].strip())
            break
    return False


def _screen_looks_blocked(screen_text: str | None) -> bool:
    if not screen_text:
        return False
    tail = "\n".join(screen_text.splitlines()[-20:])
    return any(pat.search(tail) for pat in CLAUDE_BLOCKED_SCREEN_PATTERNS)


def sanitize_argv(kind: str, orig_argv: list[str]) -> list[str]:
    """Preserve reusable CLI flags from the original argv while stripping resume/prompt flags."""
    if not orig_argv:
        return [kind]
    exe = orig_argv[0]
    rest = orig_argv[1:]

    if kind == "claude":
        out = [exe]
        i = 0
        while i < len(rest):
            tok = rest[i]
            if tok == "--":
                break
            if tok in CLAUDE_DROP_BOOL_FLAGS:
                i += 1
                continue
            if tok in CLAUDE_DROP_VALUE_FLAGS:
                i += 2 if (i + 1 < len(rest) and not rest[i + 1].startswith("-")) else 1
                continue
            if any(tok.startswith(f + "=") for f in CLAUDE_DROP_VALUE_FLAGS):
                i += 1
                continue
            if tok in CLAUDE_VALUE_FLAGS:
                out.append(tok)
                if i + 1 < len(rest):
                    out.append(rest[i + 1])
                    i += 2
                else:
                    i += 1
                continue
            if tok.startswith("-"):
                out.append(tok)
                i += 1
                continue
            # Drop positional prompt text.
            i += 1
        return out

    if kind == "agy":
        out = [exe]
        i = 0
        while i < len(rest):
            tok = rest[i]
            if tok == "--":
                break
            if tok in AGY_DROP_BOOL_FLAGS:
                i += 1
                continue
            if tok in AGY_DROP_VALUE_FLAGS:
                i += 2 if (i + 1 < len(rest) and not rest[i + 1].startswith("-")) else 1
                continue
            if any(tok.startswith(f + "=") for f in AGY_DROP_VALUE_FLAGS):
                i += 1
                continue
            if tok in AGY_VALUE_FLAGS:
                out.append(tok)
                if i + 1 < len(rest):
                    out.append(rest[i + 1])
                    i += 2
                else:
                    i += 1
                continue
            if tok.startswith("-"):
                out.append(tok)
                i += 1
                continue
            i += 1
        return out

    if kind == "codex":
        out = [exe]
        i = 0
        while i < len(rest):
            tok = rest[i]
            if tok == "--":
                break
            if tok == "resume":
                # Skip `resume` and optional session id / --last
                i += 1
                if i < len(rest) and (rest[i] == "--last" or not rest[i].startswith("-")):
                    i += 1
                continue
            if tok in CODEX_VALUE_FLAGS:
                out.append(tok)
                if i + 1 < len(rest):
                    out.append(rest[i + 1])
                    i += 2
                else:
                    i += 1
                continue
            if tok.startswith("-"):
                out.append(tok)
                i += 1
                continue
            i += 1
        return out

    if kind == "fake":
        out = [exe]
        i = 0
        while i < len(rest):
            tok = rest[i]
            if tok in ("--resume", "--message"):
                i += 2
                continue
            if tok.startswith(("--resume=", "--message=")):
                i += 1
                continue
            out.append(tok)
            i += 1
        return out

    return [exe]


def build_resume_argv(
    kind: str,
    session_id: str,
    sanitized_argv: list[str],
    message: str | None = None,
) -> list[str]:
    """Construct the exact resume command for the given agent kind."""
    base = list(sanitized_argv) if sanitized_argv else [kind]
    exe = base[0]
    flags = base[1:]

    if kind == "claude":
        cmd = [exe, "--resume", session_id, *flags]
        if message:
            cmd.extend(["--", message])
        return cmd

    if kind == "agy":
        cmd = [exe, f"--conversation={session_id}", *flags]
        if message:
            cmd.extend(["-i", message])
        return cmd

    if kind == "codex":
        cmd = [exe, "resume", *flags, session_id]
        if message:
            cmd.append(message)
        return cmd

    if kind == "fake":
        cmd = [exe, *flags, "--resume", session_id]
        if message:
            cmd.extend(["--message", message])
        return cmd

    raise ValueError(f"Unsupported agent kind: {kind}")


def evaluate_terminal(
    term: dict[str, Any],
    all_terms: list[dict[str, Any]],
    proc_table: dict[int, ProcInfo],
    config: Config,
    *,
    focused_terminal: str | None = None,
    screen_text: str | None = None,
    session_resolver=resolve_session_id,
    claude_meta_reader=read_claude_session_meta,
    title_resolver=resolve_session_title,
    now_ms: int | None = None,
    force: bool = False,
) -> EvalResult:
    """Pure decision engine determining whether a terminal is eligible to hibernate."""
    now = now_ms if now_ms is not None else int(time.time() * 1000)
    address = term["address"]
    labels = dict(term.get("labels") or {})
    fg = term.get("foreground") or {}
    fg_pid = fg.get("pid")
    fg_argv = list(fg.get("argv") or [])
    cwd = fg.get("cwd") or term.get("cwd") or ""
    title = term.get("title") or labels.get("hib.title") or address

    # Already hibernated?
    if labels.get("hib.kind"):
        hib_rss = 0.0
        try:
            hib_rss = float(labels.get("hib.rss_mb", "0"))
        except ValueError:
            hib_rss = 0.0
        rearm = term.get("state") == "live" and is_shell_foreground(term) and not is_stub_running(term)
        return EvalResult(
            address=address,
            kind=labels.get("hib.kind"),
            app=labels.get("hib.app"),
            state="hibernated",
            hibernated=True,
            needs_rearm=rearm,
            eligible=False,
            reasons=["needs re-arm (shell at prompt)"] if rearm else ["already hibernated"],
            idle_minutes=None,
            rss_mb=hib_rss,
            session_id=labels.get("hib.session"),
            title=labels.get("hib.title") or title,
            cwd=labels.get("hib.cwd") or cwd,
            fg_pid=fg_pid,
            fg_argv=fg_argv,
            labels=labels,
        )

    kind, app = detect_agent_kind(term)
    status = term.get("status") or {}
    state = status.get("state") or ("finished" if term.get("state") != "live" else "unknown")
    rss_mb = tree_rss_mb(fg_pid, proc_table)
    status_ms = term.get("status_ms")

    # Fallback for Claude panes whose OSC 7501 status cleared after an hc core restart:
    # verify idle state + statusUpdatedAt directly from ~/.claude/sessions/<pid>.json.
    if kind == "claude" and state == "unknown" and term.get("state") == "live" and fg_pid:
        cmeta = claude_meta_reader(fg_pid, proc_table)
        if cmeta:
            cstatus = cmeta.get("status")
            fg_proc = proc_table.get(fg_pid)
            fg_busy = bool(fg_proc and fg_proc.cpu_pct >= config.busy_cpu_percent)
            if cstatus == "idle" and not fg_busy and not _screen_looks_blocked(screen_text):
                state = "idle"
                updated = cmeta.get("statusUpdatedAt") or cmeta.get("updatedAt")
                if isinstance(updated, (int, float)):
                    status_ms = updated
            elif cstatus in ("working", "busy", "running"):
                state = "working"

    idle_mins = round(max(0.0, (now - status_ms) / 60000.0), 1) if isinstance(status_ms, (int, float)) else None

    if kind is None:
        return EvalResult(
            address=address,
            kind=None,
            app=app,
            state=state,
            hibernated=False,
            needs_rearm=False,
            eligible=False,
            reasons=["not a supported agent"],
            idle_minutes=idle_mins,
            rss_mb=rss_mb,
            session_id=None,
            title=title,
            cwd=cwd,
            fg_pid=fg_pid,
            fg_argv=fg_argv,
            labels=labels,
        )

    reasons: list[str] = []

    if term.get("state") != "live":
        reasons.append("not live")

    if state not in ("idle", "done"):
        reasons.append(f"state={state}")

    if not fg_pid:
        reasons.append("no foreground pid")
    elif term.get("pid") is None or term.get("pid") == fg_pid:
        reasons.append("no parent shell (direct process)")
    elif is_stub_running(term):
        # Labels are gone but hc's foreground poller has not refreshed argv after stub execvp yet.
        reasons.append("foreground argv refreshing after wake")

    # Child terminals check
    live_children = [
        other["address"]
        for other in all_terms
        if other.get("parent") == address and other.get("state") == "live"
    ]
    if live_children:
        reasons.append(f"has child terminals ({','.join(live_children)})")

    # Busy children check
    busy = find_busy_children(fg_pid, proc_table, config.busy_cpu_percent)
    if busy:
        reasons.append(f"busy children ({', '.join(busy[:3])})")

    # Draft in input box check
    if screen_text is not None and detect_draft(kind, screen_text):
        reasons.append("unsent draft in input box")

    # Session ID & transcript freshness
    session_id, transcript_path = session_resolver(kind, fg_pid, term, proc_table)
    if not session_id:
        reasons.append("no session id")
    else:
        title = title_resolver(kind, session_id, transcript_path, title)

    # Policy guards (overridable with --force)
    if not force:
        if _is_on_never_list(address, term.get("name"), cwd, labels, config):
            reasons.append("on never list")

        if focused_terminal and focused_terminal == address:
            reasons.append("focused pane")

        if config.idle_minutes > 0:
            if idle_mins is None:
                reasons.append("idle time unknown")
            elif idle_mins < config.idle_minutes:
                reasons.append(f"idle {idle_mins:.1f}m < {config.idle_minutes:g}m")

            if transcript_path and config.transcript_quiet_seconds > 0:
                try:
                    age_s = (now / 1000.0) - transcript_path.stat().st_mtime
                    if age_s < config.transcript_quiet_seconds:
                        reasons.append(f"transcript active {int(age_s)}s ago")
                except OSError:
                    pass

    return EvalResult(
        address=address,
        kind=kind,
        app=app,
        state=state,
        hibernated=False,
        needs_rearm=False,
        eligible=len(reasons) == 0,
        reasons=reasons,
        idle_minutes=idle_mins,
        rss_mb=rss_mb,
        session_id=session_id,
        title=title,
        cwd=cwd,
        fg_pid=fg_pid,
        fg_argv=fg_argv,
        labels=labels,
    )


def _is_on_never_list(
    address: str,
    name: str | None,
    cwd: str,
    labels: dict[str, str],
    config: Config,
) -> bool:
    if address in config.never_addresses:
        return True
    if name and name in config.never_names:
        return True
    if labels.get("hib.never", "").lower() in ("1", "true", "yes"):
        return True
    for k, v in config.never_labels.items():
        if labels.get(k) == v:
            return True
    if cwd:
        real_cwd = os.path.realpath(cwd)
        for prefix in config.never_cwds:
            real_pre = os.path.realpath(prefix)
            if real_cwd == real_pre or real_cwd.startswith(real_pre + os.sep):
                return True
    return False


def collect_evaluations(
    client: HcClient,
    config: Config,
    *,
    force: bool = False,
    target_address: str | None = None,
) -> list[EvalResult]:
    listed = client.ls(include_all=False)
    detailed: list[dict[str, Any]] = []
    for item in listed:
        addr = item["address"]
        try:
            detailed.append(client.get(addr))
        except subprocess.CalledProcessError:
            continue

    proc_table = read_process_table()
    focused = get_focused_terminal(client.session)
    results: list[EvalResult] = []

    for term in detailed:
        if target_address and term["address"] != target_address:
            continue
        labels = term.get("labels") or {}
        kind, _ = detect_agent_kind(term)
        if not labels.get("hib.kind") and kind is None:
            if target_address:
                results.append(
                    evaluate_terminal(term, detailed, proc_table, config, focused_terminal=focused, force=force)
                )
            continue
        screen = None
        if kind is not None and not labels.get("hib.kind"):
            screen = client.read(term["address"], lines=0)
        results.append(
            evaluate_terminal(
                term,
                detailed,
                proc_table,
                config,
                focused_terminal=focused,
                screen_text=screen,
                force=force,
            )
        )
    return results


def _shell_stub_command(session: str, address: str) -> str:
    script = str(Path(__file__).resolve())
    py = sys.executable or "python3"
    # Leading space keeps stub launches out of interactive shell history (fish/zsh/bash).
    return f" {shlex.quote(py)} {shlex.quote(script)} --session {shlex.quote(session)} stub --terminal {shlex.quote(address)}"


def _send_clean_quit(client: HcClient, address: str, kind: str) -> None:
    if kind in ("claude", "fake"):
        client.send(address, "/exit")
    elif kind in ("agy", "codex"):
        client.keys(address, "ctrl+d")
        time.sleep(0.4)
        client.keys(address, "ctrl+d")


def hibernate_terminal(
    client: HcClient,
    config: Config,
    address: str,
    *,
    force: bool = False,
) -> tuple[bool, str]:
    """Hibernate one terminal with strict re-checks before quitting or signaling."""
    evals = collect_evaluations(client, config, force=force, target_address=address)
    if not evals:
        return False, f"{address}: terminal not found"
    ev = evals[0]
    if not ev.eligible:
        return False, f"{address}: not eligible ({'; '.join(ev.reasons)})"
    assert ev.kind and ev.session_id and ev.fg_pid

    target_pid = ev.fg_pid
    target_lstart = process_lstart(target_pid)
    if not target_lstart:
        return False, f"{address}: foreground pid {target_pid} vanished before hibernate"

    sanitized = sanitize_argv(ev.kind, ev.fg_argv)
    hib_at = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    label_payload = {
        "hib.kind": ev.kind,
        "hib.app": ev.app or ev.kind,
        "hib.state": ev.state,
        "hib.session": ev.session_id,
        "hib.argv": json.dumps(sanitized),
        "hib.cwd": ev.cwd,
        "hib.title": ev.title,
        "hib.rss_mb": f"{ev.rss_mb:.1f}",
        "hib.at": hib_at,
    }

    # Final TOCTOU re-check immediately before mutating anything.
    fresh_evals = collect_evaluations(client, config, force=force, target_address=address)
    if not fresh_evals or not fresh_evals[0].eligible or fresh_evals[0].fg_pid != target_pid:
        why = "; ".join(fresh_evals[0].reasons) if fresh_evals else "vanished"
        return False, f"{address}: state changed during re-check ({why})"

    client.label(address, label_payload)

    # Attempt clean quit first.
    _send_clean_quit(client, address, ev.kind)
    deadline = time.monotonic() + config.quit_timeout_seconds
    exited = False
    while time.monotonic() < deadline:
        if not pid_alive(target_pid):
            exited = True
            break
        try:
            cur = client.get(address)
            cur_fg = (cur.get("foreground") or {}).get("pid")
            if cur_fg != target_pid and not pid_alive(target_pid):
                exited = True
                break
        except subprocess.CalledProcessError:
            break
        time.sleep(0.25)

    # Fallback: SIGTERM strictly to the re-verified foreground PID (never by pattern).
    if not exited:
        try:
            cur = client.get(address)
            cur_fg = (cur.get("foreground") or {}).get("pid")
        except subprocess.CalledProcessError:
            cur_fg = None
        if cur_fg == target_pid and process_lstart(target_pid) == target_lstart:
            try:
                os.kill(target_pid, signal.SIGTERM)
            except ProcessLookupError:
                exited = True
            if not exited:
                fb_deadline = time.monotonic() + 5.0
                while time.monotonic() < fb_deadline:
                    if not pid_alive(target_pid):
                        exited = True
                        break
                    time.sleep(0.25)
        elif not pid_alive(target_pid):
            exited = True

    if not exited:
        client.clear_hib_labels(address)
        return False, f"{address}: pid {target_pid} did not exit cleanly; aborted and cleared labels"

    # Wait briefly for the pane's parent shell to become foreground.
    shell_deadline = time.monotonic() + 5.0
    while time.monotonic() < shell_deadline:
        try:
            cur = client.get(address)
            if cur.get("state") != "live":
                return False, f"{address}: terminal finished unexpectedly after agent exit"
            if is_shell_foreground(cur):
                break
        except subprocess.CalledProcessError:
            break
        time.sleep(0.2)

    # Start the stub in place inside the pane's shell.
    stub_cmd = _shell_stub_command(client.session, address)
    client.send(address, stub_cmd)

    stub_deadline = time.monotonic() + 5.0
    while time.monotonic() < stub_deadline:
        try:
            cur = client.get(address)
            if is_stub_running(cur):
                return True, f"{address}: hibernated {ev.kind} ({ev.session_id[:8]}), freed ~{ev.rss_mb:.1f} MB"
        except subprocess.CalledProcessError:
            pass
        time.sleep(0.2)

    return True, f"{address}: hibernated {ev.kind} ({ev.session_id[:8]}), stub launched (pending confirm)"


def rearm_stub(client: HcClient, address: str) -> tuple[bool, str]:
    """Re-launch the stub in a pane carrying hib.* labels that returned to a shell (e.g. after reboot)."""
    term = client.get(address)
    labels = term.get("labels") or {}
    if not labels.get("hib.kind"):
        return False, f"{address}: not hibernated"
    if is_stub_running(term):
        return True, f"{address}: stub already running"
    if not is_shell_foreground(term):
        return False, f"{address}: foreground is not a shell; cannot re-arm"
    client.send(address, _shell_stub_command(client.session, address))
    return True, f"{address}: re-armed stub for {labels.get('hib.kind')}"


def wake_terminal(client: HcClient, address: str, message: str | None = None) -> tuple[bool, str]:
    """Wake a hibernated pane, either via the running stub or directly from a post-reboot shell."""
    try:
        term = client.get(address)
    except subprocess.CalledProcessError as exc:
        return False, f"{address}: {exc.stderr.strip() or 'not found'}"
    labels = term.get("labels") or {}
    kind = labels.get("hib.kind")
    if not kind:
        return False, f"{address}: not hibernated"

    if is_stub_running(term):
        if message:
            client.send(address, message, force=True)
        else:
            client.keys(address, "enter")
        return True, f"{address}: wake signal sent to {kind} stub"

    # Pane restarted into a shell (e.g. after reboot) while retaining hib.* labels: resume directly.
    if is_shell_foreground(term):
        session_id = labels.get("hib.session", "")
        cwd = labels.get("hib.cwd") or term.get("cwd") or ""
        try:
            orig_argv = json.loads(labels.get("hib.argv", "[]"))
        except json.JSONDecodeError:
            orig_argv = [kind]
        cmd = build_resume_argv(kind, session_id, orig_argv, message=message)
        client.clear_hib_labels(address)
        shell_line = " " + (f"cd {shlex.quote(cwd)} && " if cwd and os.path.isdir(cwd) else "") + shlex.join(cmd)
        client.send(address, shell_line)
        return True, f"{address}: resumed {kind} directly from shell"

    return False, f"{address}: unexpected foreground process; run forget if already resumed"


def forget_terminal(client: HcClient, address: str) -> tuple[bool, str]:
    """Remove hibernate state and stop the stub (if running) without resuming the agent."""
    try:
        term = client.get(address)
    except subprocess.CalledProcessError as exc:
        return False, f"{address}: {exc.stderr.strip() or 'not found'}"
    labels = term.get("labels") or {}
    had_labels = any(k in labels for k in HIB_KEYS)
    stub_up = is_stub_running(term)
    if had_labels:
        client.clear_hib_labels(address)
    if stub_up:
        client.keys(address, "ctrl+c")
    if not had_labels and not stub_up:
        return False, f"{address}: no hibernate metadata"
    return True, f"{address}: forgot hibernate state"


def _emit_osc_7501(state: str, app: str) -> None:
    if state not in ("idle", "done", "working", "blocked", "error"):
        state = "idle"
    clean_app = re.sub(r"[^a-zA-Z0-9._-]", "", app or "")
    payload = f"state={state}:app={clean_app}" if clean_app else f"state={state}"
    sys.stdout.write(f"\x1b]7501;{payload}\x1b\\")
    sys.stdout.flush()


def _emit_osc_title(title: str) -> None:
    safe = title.replace("\x07", "").replace("\x1b", "").replace("\n", " ").strip()
    sys.stdout.write(f"\x1b]2;{safe}\x07")
    sys.stdout.flush()


def _reset_tty_sane() -> None:
    """Exit alt-screen/mouse/focus/bracketed-paste modes left behind by an interrupted TUI."""
    sys.stdout.write(
        "\x1b[?1049l\x1b[?2004l\x1b[?1004l\x1b[?1000l\x1b[?1002l\x1b[?1003l\x1b[?1006l\x1b[?25h\x1b[0m\x1b[2J\x1b[H"
    )
    sys.stdout.flush()
    if sys.stdin.isatty():
        try:
            attrs = termios.tcgetattr(sys.stdin.fileno())
            attrs[0] |= termios.ICRNL
            attrs[3] |= termios.ICANON | termios.ECHO | termios.ISIG
            termios.tcsetattr(sys.stdin.fileno(), termios.TCSANOW, attrs)
        except termios.error:
            pass


class StubInputParser:
    """Non-canonical terminal input state machine with no MAX_CANON line length limit.

    Handles arbitrary-length input, bracketed paste (including embedded newlines),
    backspace, Ctrl+U, Ctrl+C, Ctrl+D (on empty buffer), Enter, and stray CSI/SS3 sequences.
    """

    PASTE_START = "\x1b[200~"
    PASTE_END = "\x1b[201~"

    def __init__(self) -> None:
        self.buf: list[str] = []
        self.in_paste: bool = False
        self.pending: str = ""
        self.submitted: bool = False
        self.aborted: bool = False
        self.eof: bool = False
        self.saw_paste: bool = False
        self._last_was_cr_in_paste: bool = False

    def text(self) -> str:
        return "".join(self.buf)

    def feed(self, chunk: str) -> list[tuple[str, str]]:
        """Feed decoded text and return UI echo events: ('append', s), ('backspace', ''), ('redraw', '')."""
        events: list[tuple[str, str]] = []
        data = self.pending + chunk
        self.pending = ""
        i = 0
        n = len(data)

        while i < n and not (self.submitted or self.aborted or self.eof):
            ch = data[i]

            # Handle escape sequences (bracketed paste markers + stray CSI/SS3 sequences).
            if ch == "\x1b":
                rem = data[i:]
                if self.in_paste:
                    if rem.startswith(self.PASTE_END):
                        self.in_paste = False
                        self._last_was_cr_in_paste = False
                        events.append(("redraw", ""))
                        i += len(self.PASTE_END)
                        continue
                    if self.PASTE_END.startswith(rem):
                        self.pending = rem
                        break
                    # Literal ESC inside paste: ignore control char, keep scanning.
                    i += 1
                    continue

                # Outside paste: check for bracketed paste start first.
                if rem.startswith(self.PASTE_START):
                    self.in_paste = True
                    self.saw_paste = True
                    self._last_was_cr_in_paste = False
                    i += len(self.PASTE_START)
                    continue
                if self.PASTE_START.startswith(rem):
                    self.pending = rem
                    break
                if rem.startswith(self.PASTE_END):
                    i += len(self.PASTE_END)
                    continue
                if self.PASTE_END.startswith(rem):
                    self.pending = rem
                    break

                # Consume complete CSI (\x1b[...<final>) or SS3 (\x1bO<char>) sequences cleanly.
                if len(rem) == 1:
                    self.pending = rem
                    break
                nxt = rem[1]
                if nxt == "[":
                    j = 2
                    while j < len(rem) and not (0x40 <= ord(rem[j]) <= 0x7E):
                        j += 1
                    if j >= len(rem):
                        # Incomplete CSI split across reads; wait unless absurdly long.
                        if len(rem) < 32:
                            self.pending = rem
                            break
                        i += 2
                        continue
                    i += j + 1
                    continue
                if nxt == "O":
                    if len(rem) < 3:
                        self.pending = rem
                        break
                    i += 3
                    continue
                i += 1
                continue

            if self.in_paste:
                if ch == "\x03":
                    self.aborted = True
                    break
                if ch == "\r":
                    self.buf.append("\n")
                    self._last_was_cr_in_paste = True
                    i += 1
                    continue
                if ch == "\n":
                    if not self._last_was_cr_in_paste:
                        self.buf.append("\n")
                    self._last_was_cr_in_paste = False
                    i += 1
                    continue
                self._last_was_cr_in_paste = False
                if ch == "\t" or ord(ch) >= 0x20:
                    self.buf.append(ch)
                i += 1
                continue

            # Outside bracketed paste.
            if ch == "\x03":  # Ctrl+C
                self.aborted = True
                break
            if ch == "\x04":  # Ctrl+D
                if not self.buf:
                    self.eof = True
                    break
                i += 1
                continue
            if ch == "\x15":  # Ctrl+U
                if self.buf or self.saw_paste:
                    self.buf.clear()
                    self.saw_paste = False
                    events.append(("redraw", ""))
                i += 1
                continue
            if ch in ("\x7f", "\x08"):  # Backspace / DEL
                if self.buf:
                    self.buf.pop()
                    events.append(("backspace", ""))
                i += 1
                continue
            if ch in ("\r", "\n"):
                # If a raw (unbracketed) multi-line paste puts \n before more printable bytes in one chunk,
                # preserve it as an embedded newline instead of prematurely submitting.
                rest_after = data[i + 1 :]
                if ch == "\n" and rest_after and any(c not in ("\r", "\n") for c in rest_after):
                    self.buf.append("\n")
                    self.saw_paste = True
                    i += 1
                    continue
                self.submitted = True
                i += 1
                break
            if ch == "\t" or ord(ch) >= 0x20:
                self.buf.append(ch)
                events.append(("append", ch))
            i += 1

        return events

    def flush_pending_esc(self) -> None:
        """Drop a bare standalone ESC after a short idle timeout."""
        if self.pending == "\x1b":
            self.pending = ""


def _render_stub_prompt(parser: StubInputParser, events: list[tuple[str, str]]) -> None:
    text = parser.text()
    compact = parser.saw_paste or "\n" in text or len(text) > 120
    if compact:
        if events:
            lines = text.count("\n") + 1
            suffix = f", {lines} lines" if lines > 1 else ""
            sys.stdout.write(f"\r\x1b[2K  > [{len(text)} chars{suffix} — Enter to send, Ctrl+U to clear]")
            sys.stdout.flush()
        return
    for kind, val in events:
        if kind == "append":
            sys.stdout.write(val)
        elif kind == "backspace":
            sys.stdout.write("\b \b")
        elif kind == "redraw":
            sys.stdout.write(f"\r\x1b[2K  > {text}")
    sys.stdout.flush()


def read_stub_input() -> str:
    """Read wake input in non-canonical mode (no 1024-byte MAX_CANON cap) with bracketed paste."""
    if not sys.stdin.isatty():
        data = sys.stdin.read()
        if not data:
            raise EOFError
        return data.replace("\x1b[200~", "").replace("\x1b[201~", "").strip()

    fd = sys.stdin.fileno()
    orig_attrs = termios.tcgetattr(fd)
    raw_attrs = termios.tcgetattr(fd)
    # Non-canonical, no echo, no CR->NL translation, no XON/XOFF, handle Ctrl+C explicitly.
    raw_attrs[0] &= ~(termios.ICRNL | termios.IXON | termios.INLCR | termios.IGNCR)
    raw_attrs[3] &= ~(termios.ICANON | termios.ECHO | termios.ISIG | termios.IEXTEN)
    raw_attrs[6][termios.VMIN] = 1
    raw_attrs[6][termios.VTIME] = 0

    parser = StubInputParser()
    decoder = codecs.getincrementaldecoder("utf-8")("replace")

    sys.stdout.write("  > ")
    sys.stdout.write("\x1b[?2004h")
    sys.stdout.flush()

    try:
        termios.tcsetattr(fd, termios.TCSADRAIN, raw_attrs)
        while not (parser.submitted or parser.aborted or parser.eof):
            timeout = 0.05 if parser.pending else None
            ready, _, _ = select.select([fd], [], [], timeout)
            if not ready:
                parser.flush_pending_esc()
                continue
            raw_bytes = os.read(fd, 4096)
            if not raw_bytes:
                parser.eof = True
                break
            decoded = decoder.decode(raw_bytes, final=False)
            if decoded:
                events = parser.feed(decoded)
                _render_stub_prompt(parser, events)
    finally:
        sys.stdout.write("\x1b[?2004l")
        sys.stdout.flush()
        try:
            termios.tcsetattr(fd, termios.TCSADRAIN, orig_attrs)
        except termios.error:
            pass

    if parser.aborted:
        raise KeyboardInterrupt
    if parser.eof:
        raise EOFError
    sys.stdout.write("\n")
    sys.stdout.flush()
    return parser.text().strip()


def _format_hib_time(iso_utc: str) -> str:
    if not iso_utc:
        return "just now"
    try:
        ts = dt.datetime.strptime(iso_utc, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
        local_ts = ts.astimezone()
        return local_ts.strftime("%H:%M")
    except ValueError:
        return iso_utc


def cmd_stub(args: argparse.Namespace) -> int:
    """Minimal interactive stub held in a hibernated pane until Enter or a typed message wakes it."""
    client = HcClient(session=args.session)
    labels: dict[str, str] = {}
    try:
        term = client.get(args.terminal)
        labels = dict(term.get("labels") or {})
    except (subprocess.CalledProcessError, OSError):
        pass

    kind = labels.get("hib.kind") or args.kind or "claude"
    app = labels.get("hib.app") or kind
    prev_state = labels.get("hib.state") or "idle"
    session_id = labels.get("hib.session") or args.session_id or ""
    cwd = labels.get("hib.cwd") or os.getcwd()
    title = _clean_title(labels.get("hib.title")) or args.terminal
    rss_mb = labels.get("hib.rss_mb") or "0"
    hib_at = labels.get("hib.at") or ""
    try:
        sanitized_argv = json.loads(labels.get("hib.argv") or "[]")
    except json.JSONDecodeError:
        sanitized_argv = [kind]

    _reset_tty_sane()
    _emit_osc_7501(prev_state, app)
    _emit_osc_title(f"💤 {title}")

    shown_time = _format_hib_time(hib_at)
    sys.stdout.write(
        f"\n  💤 {title}  hibernated {shown_time}, freed {rss_mb} MB. Enter to resume, or type a message.\n"
        f"     [{kind} · {session_id[:12]} · {cwd}]\n\n"
    )
    sys.stdout.flush()

    try:
        message = read_stub_input()
    except (KeyboardInterrupt, EOFError):
        sys.stdout.write("\n")
        sys.stdout.flush()
        return 0

    try:
        client.clear_hib_labels(args.terminal)
    except (subprocess.CalledProcessError, OSError):
        pass

    _emit_osc_title(title)
    if cwd and os.path.isdir(cwd):
        os.chdir(cwd)

    resume_argv = build_resume_argv(kind, session_id, sanitized_argv, message=message or None)
    sys.stdout.write(f"  Waking {kind} ({session_id[:8]})...\n")
    sys.stdout.flush()
    os.execvp(resume_argv[0], resume_argv)
    return 0  # unreachable


def _format_idle(mins: float | None) -> str:
    if mins is None:
        return "-"
    if mins < 60:
        return f"{mins:.0f}m"
    return f"{mins / 60.0:.1f}h"


def print_status_table(results: list[EvalResult], session: str) -> None:
    if not results:
        print(f"No agent terminals found in hc session '{session}'.")
        return
    header = f"{'ADDR':<6} {'KIND':<7} {'STATE':<10} {'IDLE':>6} {'RSS':>8}  {'SESSION':<10}  VERDICT"
    print(header)
    print("-" * len(header) + "-" * 24)
    total_live_rss = 0.0
    eligible_rss = 0.0
    hib_saved_rss = 0.0
    for r in results:
        if r.hibernated:
            hib_saved_rss += r.rss_mb
            verdict = "hibernated (needs re-arm)" if r.needs_rearm else f"hibernated (freed {r.rss_mb:.0f} MB)"
        elif r.eligible:
            total_live_rss += r.rss_mb
            eligible_rss += r.rss_mb
            verdict = "WOULD HIBERNATE"
        else:
            total_live_rss += r.rss_mb
            verdict = "skip: " + "; ".join(r.reasons)
        sid = (r.session_id or "-")[:8]
        rss_col = f"{r.rss_mb:.0f} MB"
        print(
            f"{r.address:<6} {(r.kind or '-'):<7} {r.state:<10} {_format_idle(r.idle_minutes):>6} "
            f"{rss_col:>8}  {sid:<10}  {verdict}"
        )
    print(
        f"\nSummary ({session}): {len(results)} agent panes | live RSS: {total_live_rss:.0f} MB | "
        f"reclaimable: {eligible_rss:.0f} MB | already freed: {hib_saved_rss:.0f} MB"
    )


def eval_to_dict(r: EvalResult) -> dict[str, Any]:
    return {
        "address": r.address,
        "kind": r.kind,
        "app": r.app,
        "state": r.state,
        "hibernated": r.hibernated,
        "needs_rearm": r.needs_rearm,
        "eligible": r.eligible,
        "reasons": r.reasons,
        "idle_minutes": r.idle_minutes,
        "rss_mb": r.rss_mb,
        "session_id": r.session_id,
        "title": r.title,
        "cwd": r.cwd,
        "fg_pid": r.fg_pid,
    }


def cmd_status(args: argparse.Namespace) -> int:
    cfg = load_config(args.config, args.idle_minutes)
    client = HcClient(session=args.session)
    results = collect_evaluations(client, cfg)
    if args.json:
        print(json.dumps({"session": args.session, "terminals": [eval_to_dict(r) for r in results]}, indent=2))
    else:
        print_status_table(results, args.session)
    return 0


def cmd_scan(args: argparse.Namespace) -> int:
    cfg = load_config(args.config, args.idle_minutes)
    client = HcClient(session=args.session)
    results = collect_evaluations(client, cfg)
    if not args.apply:
        print("(dry-run; pass --apply to hibernate eligible terminals)\n")
        print_status_table(results, args.session)
        return 0

    rc = 0
    acted = 0
    for r in results:
        if r.hibernated and r.needs_rearm:
            ok, msg = rearm_stub(client, r.address)
            print(msg)
            acted += 1
            if not ok:
                rc = 1
        elif r.eligible:
            ok, msg = hibernate_terminal(client, cfg, r.address, force=False)
            print(msg)
            acted += 1
            if not ok:
                rc = 1
    if acted == 0:
        print("No eligible terminals to hibernate.")
    return rc


def cmd_hibernate(args: argparse.Namespace) -> int:
    cfg = load_config(args.config, args.idle_minutes)
    client = HcClient(session=args.session)
    ok, msg = hibernate_terminal(client, cfg, args.terminal, force=args.force)
    print(msg)
    return 0 if ok else 1


def cmd_wake(args: argparse.Namespace) -> int:
    client = HcClient(session=args.session)
    if args.all:
        listed = client.ls(include_all=False)
        rc = 0
        count = 0
        for item in listed:
            try:
                term = client.get(item["address"])
            except subprocess.CalledProcessError:
                continue
            if (term.get("labels") or {}).get("hib.kind"):
                ok, msg = wake_terminal(client, item["address"], message=args.message)
                print(msg)
                count += 1
                if not ok:
                    rc = 1
        if count == 0:
            print("No hibernated terminals found.")
        return rc
    if not args.terminal:
        print("error: specify a terminal address (e.g. t7) or --all", file=sys.stderr)
        return 2
    ok, msg = wake_terminal(client, args.terminal, message=args.message)
    print(msg)
    return 0 if ok else 1


MOD_SPECS: dict[str, tuple[tuple[str, ...], str]] = {
    "hibernate": (
        ("mod.json", "main.js", "jsconfig.json"),
        """herdr-app do tab.new '{"name":"Hibernate","mod":"hibernate"}'""",
    ),
    "agent-board": (
        ("mod.json", "main.js", "jsconfig.json", "keys.json"),
        """herdr-app do tab.new '{"name":"Agents","mod":"agent-board"}'""",
    ),
}


def default_herdr_mod_dest(mod_name: str = "hibernate") -> Path:
    app_home = os.environ.get("HERDR_APP_HOME")
    base = Path(app_home) if app_home else Path.home() / ".config" / "herdr-app"
    return base / "mods" / mod_name


def install_mod_files(
    dest: Path | None = None,
    source: Path | None = None,
    mod_name: str = "hibernate",
) -> tuple[Path, list[str]]:
    """Copy a mod into herdr-app's mods dir as plain files so FSEvents hot-reloads edits."""
    files, _ = MOD_SPECS.get(mod_name, (("mod.json", "main.js", "jsconfig.json"), ""))
    src_dir = source or (Path(__file__).resolve().parent / "mods" / mod_name)
    if not src_dir.is_dir():
        raise FileNotFoundError(f"Mod source directory not found: {src_dir}")
    dst_dir = dest or default_herdr_mod_dest(mod_name)
    if dst_dir.is_symlink():
        dst_dir.unlink()
    dst_dir.mkdir(parents=True, exist_ok=True)

    copied: list[str] = []
    for name in files:
        src_file = src_dir / name
        if not src_file.is_file():
            continue
        dst_file = dst_dir / name
        if dst_file.is_symlink():
            dst_file.unlink()
        dst_file.write_bytes(src_file.read_bytes())
        copied.append(name)
    if not copied:
        raise FileNotFoundError(f"No mod files found in {src_dir}")
    return dst_dir, copied


def cmd_install_mod(args: argparse.Namespace) -> int:
    mod_name = getattr(args, "mod", "hibernate") or "hibernate"
    try:
        dst_dir, copied = install_mod_files(dest=args.dest, mod_name=mod_name)
    except OSError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    _, tab_cmd = MOD_SPECS.get(mod_name, ((), f"""herdr-app do tab.new '{{"name":"{mod_name}","mod":"{mod_name}"}}'"""))
    print(f"Installed herdr-app mod '{mod_name}' ({', '.join(copied)}) as plain files to:\n  {dst_dir}\n")
    print("Open it as a tab in herdr-app (works on the shipped `main` layout):")
    print(f"  {tab_cmd}")
    return 0


def cmd_sessions(args: argparse.Namespace) -> int:
    client = HcClient(session=args.session)
    records = collect_sessions(client)
    if args.json:
        print(json.dumps({"session": args.session, "sessions": records}, indent=2))
        return 0
    if not records:
        print(f"No agent sessions found in hc session '{args.session}'.")
        return 0
    for r in records:
        where = " · ".join(x for x in (r.get("space"), r.get("tab")) if x) or r["address"]
        st = "💤" if r["hibernated"] else r["state"]
        print(f"{r['address']:<5} [{st:<10}] {r['title']}  ({where})")
        if r.get("last_agent_message"):
            print(f"      agent: {r['last_agent_message'][:100]}")
        if r.get("last_user_prompts"):
            print(f"      you  : {r['last_user_prompts'][0]['text'][:100]}")
    return 0


def cmd_forget(args: argparse.Namespace) -> int:
    client = HcClient(session=args.session)
    ok, msg = forget_terminal(client, args.terminal)
    print(msg)
    return 0 if ok else 1


def _add_common_flags(parser: argparse.ArgumentParser, *, suppress_defaults: bool = False) -> None:
    d_session = argparse.SUPPRESS if suppress_defaults else "default"
    d_none = argparse.SUPPRESS if suppress_defaults else None
    parser.add_argument("--session", default=d_session, help="hc session name (default: default)")
    parser.add_argument("--config", type=Path, default=d_none, help="Path to config.toml")
    parser.add_argument("--idle-minutes", type=float, default=d_none, help="Override idle threshold in minutes")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="hc-hibernate",
        description="Hibernate idle coding-agent terminals in herdr-core (hc) and resume them on demand.",
    )
    _add_common_flags(p, suppress_defaults=False)

    sub = p.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="Show all agent terminals, idle time, RSS, and verdict (read-only)")
    _add_common_flags(p_status, suppress_defaults=True)
    p_status.add_argument("--json", action="store_true", help="Output JSON")
    p_status.set_defaults(func=cmd_status)

    p_sess = sub.add_parser("sessions", help="List agent sessions with titles, last reply, and last 5 prompts (read-only)")
    _add_common_flags(p_sess, suppress_defaults=True)
    p_sess.add_argument("--json", action="store_true", help="Output JSON")
    p_sess.set_defaults(func=cmd_sessions)

    p_scan = sub.add_parser("scan", help="Hibernate eligible terminals (dry-run unless --apply)")
    _add_common_flags(p_scan, suppress_defaults=True)
    p_scan.add_argument("--apply", action="store_true", help="Actually hibernate eligible terminals")
    p_scan.set_defaults(func=cmd_scan)

    p_hib = sub.add_parser("hibernate", help="Hibernate one terminal")
    _add_common_flags(p_hib, suppress_defaults=True)
    p_hib.add_argument("terminal", help="Terminal address, e.g. t7")
    p_hib.add_argument("--force", action="store_true", help="Bypass idle threshold, focus, and never-list checks")
    p_hib.set_defaults(func=cmd_hibernate)

    p_wake = sub.add_parser("wake", help="Wake one hibernated terminal or --all")
    _add_common_flags(p_wake, suppress_defaults=True)
    p_wake.add_argument("terminal", nargs="?", help="Terminal address, e.g. t7")
    p_wake.add_argument("--all", action="store_true", help="Wake all hibernated terminals")
    p_wake.add_argument("-m", "--message", default=None, help="Optional first prompt to send upon resume")
    p_wake.set_defaults(func=cmd_wake)

    p_forget = sub.add_parser("forget", help="Clear hibernate labels and stop stub without resuming")
    _add_common_flags(p_forget, suppress_defaults=True)
    p_forget.add_argument("terminal", help="Terminal address, e.g. t7")
    p_forget.set_defaults(func=cmd_forget)

    p_stub = sub.add_parser("stub", help="Run the interactive hibernation placeholder inside a pane")
    _add_common_flags(p_stub, suppress_defaults=True)
    p_stub.add_argument("--terminal", required=True, help="Terminal address hosting this stub")
    p_stub.add_argument("--kind", default=None, help="Fallback agent kind if labels are unavailable")
    p_stub.add_argument("--session-id", default=None, help="Fallback session id if labels are unavailable")
    p_stub.set_defaults(func=cmd_stub)

    p_im = sub.add_parser("install-mod", help="Copy a bundled mod into herdr-app as plain files and print tab.new")
    p_im.add_argument("--mod", choices=sorted(MOD_SPECS.keys()), default="hibernate", help="Mod to install (default: hibernate)")
    p_im.add_argument("--dest", type=Path, default=None, help="Destination mod directory")
    p_im.set_defaults(func=cmd_install_mod)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
