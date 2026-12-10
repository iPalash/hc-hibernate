#!/usr/bin/env python3
"""Unit tests and fast isolated-core integration tests for hc-hibernate."""

from __future__ import annotations

import json
import os
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import hc_hibernate as hh  # noqa: E402


def make_term(
    address: str = "t1",
    *,
    state: str = "live",
    app: str | None = "claude-code",
    agent_state: str | None = "idle",
    pid: int = 100,
    fg_pid: int | None = 200,
    fg_argv: list[str] | None = None,
    fg_name: str = "claude",
    cwd: str = "/tmp/project",
    parent: str | None = None,
    labels: dict[str, str] | None = None,
    status_ms: int | None = 1_000_000,
    title: str = "My Session",
    name: str | None = None,
) -> dict:
    t: dict = {
        "address": address,
        "state": state,
        "pid": pid,
        "cwd": cwd,
        "parent": parent,
        "labels": labels or {},
        "status_ms": status_ms,
        "title": title,
        "name": name,
        "keep": True,
        "status": ({"app": app, "state": agent_state} if agent_state else None),
        "foreground": (
            {
                "pid": fg_pid,
                "name": fg_name,
                "argv": fg_argv if fg_argv is not None else ["claude", "--model", "haiku"],
                "cwd": cwd,
            }
            if fg_pid is not None
            else None
        ),
    }
    return t


def make_procs(fg_pid: int = 200, extra: list[hh.ProcInfo] | None = None) -> dict[int, hh.ProcInfo]:
    procs = {
        fg_pid: hh.ProcInfo(pid=fg_pid, ppid=100, rss_kb=200 * 1024, cpu_pct=0.0, state="S+", comm="claude"),
    }
    for p in extra or []:
        procs[p.pid] = p
    return procs


class TestArgvAndResume(unittest.TestCase):
    def test_claude_sanitize_and_resume(self):
        orig = [
            "claude",
            "--model",
            "haiku",
            "--resume",
            "old-id",
            "-c",
            "--dangerously-skip-permissions",
            "initial prompt text",
        ]
        san = hh.sanitize_argv("claude", orig)
        self.assertEqual(san, ["claude", "--model", "haiku", "--dangerously-skip-permissions"])
        self.assertEqual(
            hh.build_resume_argv("claude", "new-id", san),
            ["claude", "--resume", "new-id", "--model", "haiku", "--dangerously-skip-permissions"],
        )
        self.assertEqual(
            hh.build_resume_argv("claude", "new-id", san, message="hello there"),
            ["claude", "--resume", "new-id", "--model", "haiku", "--dangerously-skip-permissions", "--", "hello there"],
        )

    def test_agy_sanitize_and_resume(self):
        orig = [
            "agy",
            "--dangerously-skip-permissions",
            "--conversation=old-conv",
            "-i",
            "first msg",
            "--effort",
            "high",
        ]
        san = hh.sanitize_argv("agy", orig)
        self.assertEqual(san, ["agy", "--dangerously-skip-permissions", "--effort", "high"])
        self.assertEqual(
            hh.build_resume_argv("agy", "abc-123", san),
            ["agy", "--conversation=abc-123", "--dangerously-skip-permissions", "--effort", "high"],
        )
        self.assertEqual(
            hh.build_resume_argv("agy", "abc-123", san, message="follow up"),
            ["agy", "--conversation=abc-123", "--dangerously-skip-permissions", "--effort", "high", "-i", "follow up"],
        )

    def test_codex_sanitize_and_resume(self):
        orig = ["codex", "resume", "old-id", "-m", "gpt-5", "old prompt"]
        san = hh.sanitize_argv("codex", orig)
        self.assertEqual(san, ["codex", "-m", "gpt-5"])
        self.assertEqual(
            hh.build_resume_argv("codex", "uuid-1", san, message="next"),
            ["codex", "resume", "-m", "gpt-5", "uuid-1", "next"],
        )


class TestDraftDetection(unittest.TestCase):
    def test_claude_empty_and_placeholder(self):
        div = "─" * 80
        empty_post_turn = f"⏺ ALPHA\n{div}\n❯\xa0\n{div}\n  status bar\n"
        self.assertFalse(hh.detect_draft("claude", empty_post_turn))

        placeholder = f"Welcome\n{div}\n❯\xa0Try \"refactor <filepath>\"\n{div}\n  status bar\n"
        self.assertFalse(hh.detect_draft("claude", placeholder))

        with_draft = f"⏺ ALPHA\n{div}\n❯\xa0fix the login bug\n{div}\n  status bar\n"
        self.assertTrue(hh.detect_draft("claude", with_draft))

        short_draft = f"⏺ Done\n{div}\n❯\xa0can\n{div}\n  status bar\n"
        self.assertTrue(hh.detect_draft("claude", short_draft))

        suggestion = f"⏺ Done\n{div}\n❯\xa0run the tests  ↵ send\n{div}\n  status bar\n"
        self.assertFalse(hh.detect_draft("claude", suggestion))

        # ASCII markdown horizontal rule / table separator must not fool input box detection.
        ascii_table = (
            "ADDR KIND\n"
            "----------------------------------------\n"
            "t1 claude\n"
            "----------------------------------------\n"
            f"{div}\n❯\xa0\n{div}\n"
        )
        self.assertFalse(hh.detect_draft("claude", ascii_table))

    def test_agy_empty_placeholder_and_draft(self):
        div = "─" * 72
        empty = f"  BETA\n{div}\n>\n{div}\n? for shortcuts\n"
        self.assertFalse(hh.detect_draft("agy", empty))

        placeholder = (
            f"  GAMMA\n{div}\n"
            f"> Auto mode: edits & safe commands auto-approved (shift+tab to cycle)\n"
            f"{div}\n? for shortcuts\n"
        )
        self.assertFalse(hh.detect_draft("agy", placeholder))

        # Narrow pane truncating or wrapping Accept-edits / Plan / Auto mode hints.
        accept_edits = f"  GAMMA\n{div}\n> Accept-edits mode: file edits auto-appr…\n{div}\n"
        self.assertFalse(hh.detect_draft("agy", accept_edits))

        wrapped_auto = f"  GAMMA\n{div}\n> Auto mode: edits & safe commands\nauto-approved (shift+tab to cycle)\n{div}\n"
        self.assertFalse(hh.detect_draft("agy", wrapped_auto))

        plan_mode = f"  GAMMA\n{div}\n> Plan mode: research & plan only (shift+tab to cycle)\n{div}\n"
        self.assertFalse(hh.detect_draft("agy", plan_mode))

        # Assistant output containing horizontal rules above an empty input box.
        with_output_rules = (
            f"{div}\n  some summary text\n{div}\n  more output\n"
            f"{div}\n>\n{div}\nesc to cancel\n"
        )
        self.assertFalse(hh.detect_draft("agy", with_output_rules))

        with_draft = f"  BETA\n{div}\n> partial message\n{div}\n"
        self.assertTrue(hh.detect_draft("agy", with_draft))


class TestSessionTitles(unittest.TestCase):
    def test_agy_title_from_sqlite_db(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            db = home / ".gemini" / "antigravity-cli" / "conversation_summaries.db"
            db.parent.mkdir(parents=True)
            con = sqlite3.connect(db)
            con.execute(
                "CREATE TABLE conversation_summaries "
                "(conversation_id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '', preview TEXT NOT NULL DEFAULT '')"
            )
            con.execute(
                "CREATE TABLE conversations_fts (conversation_id TEXT, chunk_index INTEGER, title TEXT)"
            )
            con.execute(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?)",
                ("conv-1", "Execute HC Hibernate Brief", "fallback preview"),
            )
            con.execute(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?)",
                ("conv-2", "", "Preview Only Title"),
            )
            con.execute(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?)",
                ("conv-3", "", ""),
            )
            con.execute(
                "INSERT INTO conversations_fts VALUES (?, ?, ?)",
                ("conv-3", -1, "FTS Fallback Title"),
            )
            con.commit()
            con.close()

            self.assertEqual(hh.read_agy_conversation_title("conv-1", home=home), "Execute HC Hibernate Brief")
            self.assertEqual(hh.read_agy_conversation_title("conv-2", home=home), "Preview Only Title")
            self.assertEqual(hh.read_agy_conversation_title("conv-3", home=home), "FTS Fallback Title")
            self.assertIsNone(hh.read_agy_conversation_title("conv-missing", home=home))
            self.assertEqual(
                hh.resolve_session_title("agy", "conv-1", None, "agy --dangerously-sk ~/w/mono", home=home),
                "Execute HC Hibernate Brief",
            )
            self.assertEqual(
                hh.resolve_session_title("agy", "conv-missing", None, "agy --dangerously-sk ~/w/mono", home=home),
                "agy --dangerously-sk ~/w/mono",
            )

    def test_claude_title_priority_and_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            proj = home / ".claude" / "projects" / "-tmp-proj"
            proj.mkdir(parents=True)

            # custom-title wins over ai-title/summary/agent-name, and latest custom-title wins.
            p1 = proj / "sess-1.jsonl"
            p1.write_text(
                "\n".join(
                    [
                        json.dumps({"type": "summary", "summary": "Old summary"}),
                        json.dumps({"type": "ai-title", "aiTitle": "Auto AI Title"}),
                        json.dumps({"type": "agent-name", "agentName": "agent-1"}),
                        json.dumps({"type": "custom-title", "customTitle": "First Rename"}),
                        json.dumps({"type": "custom-title", "customTitle": "Final Rename"}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            self.assertEqual(hh.read_claude_session_title("sess-1", home=home), "Final Rename")

            # ai-title wins over summary when no custom-title.
            p2 = proj / "sess-2.jsonl"
            p2.write_text(
                "\n".join(
                    [
                        json.dumps({"type": "summary", "summary": "Summary title"}),
                        json.dumps({"type": "ai-title", "aiTitle": "Dev.fast for team reviews"}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            self.assertEqual(hh.read_claude_session_title("sess-2", home=home), "Dev.fast for team reviews")

            # summary works when alone.
            p3 = proj / "sess-3.jsonl"
            p3.write_text(json.dumps({"type": "summary", "summary": "Compacted summary"}) + "\n", encoding="utf-8")
            self.assertEqual(hh.read_claude_session_title("sess-3", home=home), "Compacted summary")

            # No title records -> falls back to pane title (stripping any existing 💤 prefix).
            p4 = proj / "sess-4.jsonl"
            p4.write_text(json.dumps({"type": "user", "message": "hi"}) + "\n", encoding="utf-8")
            self.assertIsNone(hh.read_claude_session_title("sess-4", home=home))
            self.assertEqual(
                hh.resolve_session_title("claude", "sess-4", p4, "💤 Pane Fallback", home=home),
                "Pane Fallback",
            )


class TestStubInputParser(unittest.TestCase):
    def test_empty_enter_submits_empty_string(self):
        p = hh.StubInputParser()
        p.feed("\r")
        self.assertTrue(p.submitted)
        self.assertEqual(p.text(), "")

    def test_4000_char_bracketed_paste_and_enter(self):
        payload = ("long-message-chunk-" * 220)[:4000]
        p = hh.StubInputParser()
        stream = f"\x1b[200~{payload}\x1b[201~\r"
        # Feed in small chunks to exercise split escape sequences and multi-read assembly.
        for i in range(0, len(stream), 7):
            p.feed(stream[i : i + 7])
        self.assertTrue(p.submitted)
        self.assertEqual(len(p.text()), 4000)
        self.assertEqual(p.text(), payload)

    def test_multiline_bracketed_paste_preserved_as_one_prompt(self):
        p = hh.StubInputParser()
        p.feed("\x1b[200~line one\r\nline two\rline three\nline four\x1b[201~")
        self.assertFalse(p.submitted)
        p.feed("\r")
        self.assertTrue(p.submitted)
        self.assertEqual(p.text(), "line one\nline two\nline three\nline four")

    def test_backspace_ctrl_u_ctrl_c_and_csi_ignored(self):
        p = hh.StubInputParser()
        p.feed("hellx\x7fo\x1b[A\x1b[I world")
        self.assertEqual(p.text(), "hello world")
        p.feed("\x15fresh\r")
        self.assertTrue(p.submitted)
        self.assertEqual(p.text(), "fresh")

        p2 = hh.StubInputParser()
        p2.feed("partial\x03")
        self.assertTrue(p2.aborted)


class TestInstallMod(unittest.TestCase):
    def test_install_mod_copies_plain_files_and_replaces_symlinks(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dummy_target = root / "old-dir"
            dummy_target.mkdir()
            dest = root / "herdr-app" / "mods" / "hibernate"
            dest.parent.mkdir(parents=True)
            dest.symlink_to(dummy_target)

            dst_dir, copied = hh.install_mod_files(dest=dest)
            self.assertEqual(dst_dir, dest)
            self.assertFalse(dest.is_symlink())
            self.assertTrue(dest.is_dir())
            self.assertEqual(set(copied), {"mod.json", "main.js", "jsconfig.json"})
            for name in copied:
                f = dest / name
                self.assertTrue(f.is_file())
                self.assertFalse(f.is_symlink())

            # CLI prints tab.new command and exits 0 without executing tab.new.
            res = subprocess.run(
                [sys.executable, str(ROOT / "hc_hibernate.py"), "install-mod", "--dest", str(dest)],
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("herdr-app do tab.new", res.stdout)
            self.assertIn('"mod":"hibernate"', res.stdout)

            # Installing agent-board copies keys.json as well as plain files.
            dest_ab = root / "herdr-app" / "mods" / "agent-board"
            dst_ab, copied_ab = hh.install_mod_files(dest=dest_ab, mod_name="agent-board")
            self.assertEqual(dst_ab, dest_ab)
            self.assertEqual(set(copied_ab), {"mod.json", "main.js", "search.js", "jsconfig.json", "keys.json"})
            for name in copied_ab:
                self.assertTrue((dest_ab / name).is_file())
                self.assertFalse((dest_ab / name).is_symlink())


class TestSessionsParsing(unittest.TestCase):
    def test_truncate_middle(self):
        self.assertEqual(hh.truncate_middle("short   text\nhere", 40), "short text here")
        long_text = "START_HEAD " + ("middle " * 40) + "END_TAIL"
        out = hh.truncate_middle(long_text, 60)
        self.assertLessEqual(len(out), 60)
        self.assertTrue(out.startswith("START_HEAD"))
        self.assertTrue(out.endswith("END_TAIL"))
        self.assertIn(" … ", out)

    def test_prompt_filtering_and_unwrap(self):
        # Noise that must be skipped
        for noisy in [
            "",
            "   ",
            "/exit",
            "/compact",
            "/model haiku",
            "/clear",
            '<hc from="t7">automated relay</hc>',
            '<pasted_content id="a1b2"><hc from="t12">long agent relay message</hc></pasted_content id="a1b2">',
            '<pasted_content><hc from="t3 review">nested relay</hc></pasted_content>',
            "<local-command-caveat>local command output</local-command-caveat>",
            "prefix <local-command-caveat>embedded caveat</local-command-caveat>",
            "<command-name>/clear</command-name><command-message>clear</command-message>",
            "<system-reminder>do not show</system-reminder>",
            "[Request interrupted by user for tool use]",
            "This session is being continued from a previous conversation.",
        ]:
            self.assertFalse(hh.is_real_user_prompt(noisy), f"expected noise: {noisy!r}")

        # Real prompts that must be kept (including prose talking about <hc from=...>)
        for real in [
            "Fix the cache invalidation bug in worker.py",
            "/tmp/example/report.txt summarize the errors",
            "Run the test suite and check latency",
            'Messages from another agent arrive wrapped in <hc from="t99"> tags, please filter them.',
        ]:
            self.assertTrue(hh.is_real_user_prompt(real), f"expected real: {real!r}")

        wrapped = (
            "<USER_REQUEST>\nRefactor the retry helper\n</USER_REQUEST>\n"
            "<ADDITIONAL_METADATA>\nThe current local time is: 2026-01-01T00:00:00Z.\n</ADDITIONAL_METADATA>"
        )
        self.assertEqual(hh.unwrap_user_prompt(wrapped), "Refactor the retry helper")

        wrapped_hc = '<USER_REQUEST>\n<hc from="t2">ping</hc>\n</USER_REQUEST>'
        self.assertFalse(hh.is_real_user_prompt(hh.unwrap_user_prompt(wrapped_hc)))

        wrapped_pasted_hc = (
            '<USER_REQUEST>\n<pasted_content id="9f01"><hc from="t4">handoff</hc></pasted_content id="9f01">\n</USER_REQUEST>'
        )
        self.assertFalse(hh.is_real_user_prompt(hh.unwrap_user_prompt(wrapped_pasted_hc)))

    def test_claude_post_clear_fallback_derived_from_and_sibling(self):
        with tempfile.TemporaryDirectory() as td:
            proj = Path(td) / "-tmp-demo"
            proj.mkdir(parents=True)

            # Previous session with real title, reply, and prompts.
            prev_path = proj / "sess-prev.jsonl"
            prev_records = [
                {"type": "ai-title", "aiTitle": "Payment Webhook Retry"},
                {"type": "user", "timestamp": "2026-01-03T09:00:00Z", "message": {"content": "Inspect webhook retries"}},
                {
                    "type": "assistant",
                    "timestamp": "2026-01-03T09:05:00Z",
                    "message": {"content": [{"type": "text", "text": "Added exponential backoff."}]},
                },
            ]
            prev_path.write_text("\n".join(json.dumps(r) for r in prev_records) + "\n", encoding="utf-8")

            # Current session right after /clear, linked via derived-from.
            cur_path = proj / "sess-cur.jsonl"
            cur_records = [
                {"type": "derived-from", "sessionId": "sess-cur", "sessions": [{"id": "sess-prev", "type": "clear", "via": "clear"}]},
                {
                    "type": "user",
                    "isMeta": True,
                    "timestamp": "2026-01-03T10:00:00Z",
                    "message": {"content": "<local-command-caveat>Caveat</local-command-caveat>"},
                },
                {
                    "type": "user",
                    "timestamp": "2026-01-03T10:00:01Z",
                    "message": {"content": "<command-name>/clear</command-name><command-message>clear</command-message>"},
                },
                {"type": "system", "subtype": "local_command", "commandRun": "/clear", "timestamp": "2026-01-03T10:00:02Z"},
            ]
            cur_path.write_text("\n".join(json.dumps(r) for r in cur_records) + "\n", encoding="utf-8")

            cache: dict = {}
            cur_sum, _ = hh._get_cached_transcript_summary("claude", cur_path, cache)
            self.assertEqual(cur_sum["last_user_prompts"], [])
            self.assertTrue(cur_sum["has_clear"])
            self.assertEqual(cur_sum["derived_from_ids"], ["sess-prev"])

            fb, _ = hh.resolve_claude_before_clear_summary(
                cur_path, cur_sum, {"sess-prev": prev_path, "sess-cur": cur_path}, {"sess-cur"}, cache
            )
            self.assertIsNotNone(fb)
            assert fb is not None
            self.assertEqual(fb["title"], "Payment Webhook Retry")
            self.assertEqual(fb["last_agent_message"], "Added exponential backoff.")
            self.assertEqual([p["text"] for p in fb["last_user_prompts"]], ["Inspect webhook retries"])

            # Secondary fallback without derived-from picks prior sibling in same project dir.
            cur_no_link = proj / "sess-nolink.jsonl"
            cur_no_link.write_text(
                json.dumps({"type": "user", "timestamp": "2026-01-03T11:00:00Z", "message": {"content": "<command-name>/clear</command-name>"}})
                + "\n",
                encoding="utf-8",
            )
            nl_sum, _ = hh._get_cached_transcript_summary("claude", cur_no_link, cache)
            fb2, _ = hh.resolve_claude_before_clear_summary(
                cur_no_link, nl_sum, {"sess-prev": prev_path, "sess-nolink": cur_no_link}, {"sess-nolink", "sess-cur"}, cache
            )
            self.assertIsNotNone(fb2)
            assert fb2 is not None
            self.assertEqual(fb2["title"], "Payment Webhook Retry")

    def test_parse_claude_transcript_fixture(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "synthetic-claude.jsonl"
            records = [
                {"type": "ai-title", "aiTitle": "Auto Title"},
                {"type": "custom-title", "customTitle": "Auth Refactor"},
                {"type": "user", "isMeta": True, "timestamp": "2026-01-01T10:00:00Z", "message": {"content": "meta prompt"}},
                {"type": "user", "isSidechain": True, "timestamp": "2026-01-01T10:00:01Z", "message": {"content": "sidechain"}},
                {
                    "type": "user",
                    "timestamp": "2026-01-01T10:00:02Z",
                    "message": {"content": [{"type": "tool_result", "content": "ok"}]},
                },
                {"type": "user", "timestamp": "2026-01-01T10:00:03Z", "message": {"content": "/compact"}},
                {"type": "user", "timestamp": "2026-01-01T10:00:04Z", "message": {"content": '<hc from="t1">hello</hc>'}},
                {"type": "user", "timestamp": "2026-01-01T10:01:00Z", "message": {"content": "Prompt one"}},
                {"type": "user", "timestamp": "2026-01-01T10:02:00Z", "message": {"content": "Prompt two"}},
                {"type": "user", "timestamp": "2026-01-01T10:03:00Z", "message": {"content": "Prompt three"}},
                {"type": "user", "timestamp": "2026-01-01T10:04:00Z", "message": {"content": "Prompt four"}},
                {
                    "type": "user",
                    "timestamp": "2026-01-01T10:05:00Z",
                    "message": {"content": [{"type": "text", "text": "Prompt five"}]},
                },
                {"type": "user", "timestamp": "2026-01-01T10:06:00Z", "message": {"content": "Prompt six"}},
                {
                    "type": "assistant",
                    "timestamp": "2026-01-01T10:06:10Z",
                    "message": {"content": [{"type": "thinking", "thinking": "internal"}]},
                },
                {
                    "type": "assistant",
                    "timestamp": "2026-01-01T10:06:20Z",
                    "message": {"content": [{"type": "text", "text": "All auth tests pass now."}]},
                },
                {
                    "type": "assistant",
                    "timestamp": "2026-01-01T10:06:25Z",
                    "message": {"content": [{"type": "tool_use", "name": "Bash"}]},
                },
                {"type": "user", "timestamp": "2026-01-01T10:07:00Z", "message": {"content": "/exit"}},
            ]
            p.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

            parsed = hh.parse_claude_transcript(p)
            self.assertEqual(parsed["title"], "Auth Refactor")
            self.assertEqual(parsed["last_agent_message"], "All auth tests pass now.")
            self.assertEqual(
                [x["text"] for x in parsed["last_user_prompts"]],
                ["Prompt six", "Prompt five", "Prompt four", "Prompt three", "Prompt two"],
            )
            self.assertEqual(parsed["last_user_prompts"][0]["timestamp"], "2026-01-01T10:06:00Z")
            self.assertIsNotNone(parsed["last_activity_ms"])

    def test_parse_agy_transcript_fixture_and_mtime_cache(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "transcript.jsonl"
            records = [
                {"type": "SYSTEM_MESSAGE", "source": "SYSTEM", "created_at": "2026-01-02T08:00:00Z", "content": "sys"},
                {
                    "type": "USER_INPUT",
                    "source": "USER_EXPLICIT",
                    "created_at": "2026-01-02T08:01:00Z",
                    "content": "<USER_REQUEST>\nFirst task\n</USER_REQUEST><ADDITIONAL_METADATA>t</ADDITIONAL_METADATA>",
                },
                {
                    "type": "USER_INPUT",
                    "source": "USER_EXPLICIT",
                    "created_at": "2026-01-02T08:02:00Z",
                    "content": "<USER_REQUEST>\n/clear\n</USER_REQUEST>",
                },
                {
                    "type": "PLANNER_RESPONSE",
                    "source": "MODEL",
                    "created_at": "2026-01-02T08:02:30Z",
                    "tool_calls": [{"name": "read_file", "args": {}}],
                },
                {
                    "type": "GENERIC",
                    "source": "MODEL",
                    "created_at": "2026-01-02T08:02:35Z",
                    "content": "tool output blob",
                },
                {
                    "type": "USER_INPUT",
                    "source": "USER_EXPLICIT",
                    "created_at": "2026-01-02T08:03:00Z",
                    "content": "<USER_REQUEST>\nSecond task\n</USER_REQUEST>",
                },
                {
                    "type": "PLANNER_RESPONSE",
                    "source": "MODEL",
                    "created_at": "2026-01-02T08:04:00Z",
                    "content": "Finished the migration cleanly.",
                },
            ]
            p.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

            cache: dict = {}
            data1, dirty1 = hh._get_cached_transcript_summary("agy", p, cache)
            self.assertTrue(dirty1)
            self.assertEqual(data1["last_agent_message"], "Finished the migration cleanly.")
            self.assertEqual([x["text"] for x in data1["last_user_prompts"]], ["Second task", "First task"])

            # Second read with unchanged mtime/size hits cache.
            data2, dirty2 = hh._get_cached_transcript_summary("agy", p, cache)
            self.assertFalse(dirty2)
            self.assertEqual(data2, data1)

            # Appending a new turn invalidates cache.
            with p.open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {
                            "type": "PLANNER_RESPONSE",
                            "source": "MODEL",
                            "created_at": "2026-01-02T08:05:00Z",
                            "content": "Updated reply.",
                        }
                    )
                    + "\n"
                )
            data3, dirty3 = hh._get_cached_transcript_summary("agy", p, cache)
            self.assertTrue(dirty3)
            self.assertEqual(data3["last_agent_message"], "Updated reply.")

    def test_read_git_branch_and_worktree(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            (repo / ".git").mkdir(parents=True)
            (repo / ".git" / "HEAD").write_text("ref: refs/heads/feat/sample-branch\n", encoding="utf-8")
            sub = repo / "src" / "pkg"
            sub.mkdir(parents=True)
            self.assertEqual(hh.read_git_branch(str(sub)), "feat/sample-branch")

            # Linked worktree (.git file pointing to gitdir)
            wt_gitdir = Path(td) / "gitdir-wt"
            wt_gitdir.mkdir()
            (wt_gitdir / "HEAD").write_text("ref: refs/heads/fix/worktree-test\n", encoding="utf-8")
            wt = Path(td) / "wt"
            wt.mkdir()
            (wt / ".git").write_text(f"gitdir: {wt_gitdir}\n", encoding="utf-8")
            self.assertEqual(hh.read_git_branch(str(wt)), "fix/worktree-test")


class TestWorkRefsAndSearch(unittest.TestCase):
    def test_claude_ref_roles_table_noise_and_branches(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "claude-refs.jsonl"
            table_rows = "\n".join(
                f"#{100 + i}\tSample PR {i}\thttps://github.com/acme/widgets/pull/{100 + i}"
                for i in range(8)
            )
            records = [
                {
                    "type": "user",
                    "timestamp": "2026-01-10T09:00:00Z",
                    "message": {"role": "user", "content": "Review acme/widgets#12 and ship fix"},
                },
                {"type": "ai-title", "aiTitle": "Initial widgets review"},
                # Worktree + branch creation + commit + push + PR create
                {
                    "type": "assistant",
                    "timestamp": "2026-01-10T10:00:00Z",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "tu-1",
                                "name": "Bash",
                                "input": {
                                    "command": (
                                        "git -C /work/widgets worktree add /tmp/wt-login -b fm-77/fix-login origin/main"
                                        " && git -C /tmp/wt-login commit -m 'FM-77: fix token check'"
                                        " && git -C /tmp/wt-login push -u origin fm-77/fix-login"
                                    )
                                },
                            },
                            {
                                "type": "tool_use",
                                "id": "tu-2",
                                "name": "Bash",
                                "input": {
                                    "command": "gh pr create -R acme/widgets --title 'FM-77: fix login' --body 'Fixes ENG-12'"
                                },
                            },
                            {
                                "type": "tool_use",
                                "id": "tu-3",
                                "name": "Bash",
                                "input": {
                                    "command": (
                                        "gh pr checks 55 -R acme/gizmos 2>&1"
                                        " && gh issue comment -R acme/tracker 77 --body 'linked'"
                                    )
                                },
                            },
                            {
                                "type": "tool_use",
                                "id": "tu-4",
                                "name": "Bash",
                                "input": {"command": "gh pr list -R acme/widgets --limit 20"},
                            },
                            {
                                "type": "tool_use",
                                "id": "tu-5",
                                "name": "Bash",
                                "input": {"command": "git push origin $br && gh pr checks --watch 2>&1"},
                            },
                        ],
                    },
                },
                {
                    "type": "user",
                    "timestamp": "2026-01-10T10:01:00Z",
                    "message": {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "tu-1",
                                "content": " * [new branch] fm-77/fix-login -> fm-77/fix-login\n",
                            },
                            {
                                "type": "tool_result",
                                "tool_use_id": "tu-2",
                                "content": (
                                    "Creating pull request for fm-77/fix-login into main in acme/widgets\n"
                                    "https://github.com/acme/widgets/pull/42\n"
                                ),
                            },
                            {
                                "type": "tool_result",
                                "tool_use_id": "tu-3",
                                "content": "All checks passing on https://github.com/acme/gizmos/pull/55\n",
                            },
                            {
                                "type": "tool_result",
                                "tool_use_id": "tu-4",
                                "content": table_rows,
                            },
                            {
                                "type": "tool_result",
                                "tool_use_id": "tu-5",
                                "content": "ok\n",
                            },
                        ],
                    },
                },
                # Duplicate ai-title later must not overwrite earlier title_ts_ms
                {"type": "ai-title", "aiTitle": "Initial widgets review"},
            ]
            p.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

            parsed = hh.parse_claude_transcript(p)
            refs = parsed["refs"]
            prs_by_num = {(pr["repo"], pr["number"]): pr for pr in refs["prs"]}

            self.assertEqual(prs_by_num[("acme/widgets", 42)]["role"], "created")
            self.assertEqual(prs_by_num[("acme/gizmos", 55)]["role"], "pushed")
            # Mentioned PR #12 stays mentioned; table rows must NEVER become created/pushed.
            for pr in refs["prs"]:
                if 100 <= pr["number"] < 108:
                    self.assertEqual(pr["role"], "mentioned")
            # Compound command must not leak `-R acme/tracker` onto a PR or parse `2>&1` as PR #2.
            self.assertFalse(any(pr["repo"] == "acme/tracker" for pr in refs["prs"]))
            self.assertFalse(any(pr["number"] == 2 for pr in refs["prs"]))
            # Capped mentioned list (<= 5).
            mentioned = [pr for pr in refs["prs"] if pr["role"] == "mentioned"]
            self.assertLessEqual(len(mentioned), 5)

            # Branches + worktrees (no `$br` or `origin/main`).
            br_names = [b["name"] for b in refs["branches"]]
            self.assertIn("fm-77/fix-login", br_names)
            self.assertNotIn("$br", br_names)
            self.assertNotIn("origin/main", br_names)
            wt_by_br = {b["name"]: b["worktree"] for b in refs["branches"]}
            self.assertEqual(wt_by_br["fm-77/fix-login"], "/tmp/wt-login")

            # FM & Linear IDs extracted.
            fm_ids = [f["id"] for f in refs["fm"]]
            self.assertIn("FM-77", fm_ids)
            self.assertIn("ENG-12", fm_ids)

            # Title timestamp stays at 09:00 while work refs are at 10:01 -> newer than title.
            self.assertIsNotNone(parsed["title_ts_ms"])
            self.assertGreater(refs["newest_work_ref_ms"], parsed["title_ts_ms"])

    def test_agy_ref_extraction_and_incremental_offset_cache(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "transcript.jsonl"
            initial_lines = [
                {
                    "type": "USER_INPUT",
                    "source": "USER_EXPLICIT",
                    "created_at": "2026-01-10T08:00:00Z",
                    "content": "Create a PR for widgets",
                },
                {
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-01-10T08:05:00Z",
                    "content": "Creating branch and opening PR.",
                    "tool_calls": [
                        {
                            "name": "run_command",
                            "args": {
                                "CommandLine": json.dumps(
                                    "git -C /work/widgets checkout -b fm-88/cache-fix && git -C /work/widgets push -u origin fm-88/cache-fix"
                                )
                            },
                        },
                        {
                            "name": "run_command",
                            "args": {
                                "CommandLine": json.dumps(
                                    "gh pr create -R acme/widgets --title 'FM-88: cache fix'"
                                )
                            },
                        },
                    ],
                },
                {
                    "type": "GENERIC",
                    "created_at": "2026-01-10T08:05:05Z",
                    "content": " * [new branch] fm-88/cache-fix -> fm-88/cache-fix\n",
                },
                {
                    "type": "GENERIC",
                    "created_at": "2026-01-10T08:05:10Z",
                    "content": "Tool is running as a background task with task id: demo/task-7\n",
                },
                {
                    "type": "SYSTEM_MESSAGE",
                    "created_at": "2026-01-10T08:05:20Z",
                    "content": (
                        "Background task demo/task-7 finished:\n"
                        "https://github.com/acme/widgets/pull/88\n"
                    ),
                },
            ]
            p.write_text("\n".join(json.dumps(r) for r in initial_lines) + "\n", encoding="utf-8")

            cache: dict = {}
            s1, dirty1 = hh._get_cached_transcript_summary("agy", p, cache)
            self.assertTrue(dirty1)
            self.assertEqual(s1["refs"]["prs"][0]["number"], 88)
            self.assertEqual(s1["refs"]["prs"][0]["role"], "created")
            self.assertEqual(s1["refs"]["branches"][0]["name"], "fm-88/cache-fix")
            self.assertEqual(s1["refs"]["fm"][0]["id"], "FM-88")

            # Warm cache hit (unchanged mtime/size).
            s2, dirty2 = hh._get_cached_transcript_summary("agy", p, cache)
            self.assertFalse(dirty2)
            self.assertEqual(s2, s1)

            # Append a new command + output; incremental seek must preserve PR #88 AND add PR #99.
            extra_lines = [
                {
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-01-10T09:00:00Z",
                    "content": "Commenting on follow-up PR.",
                    "tool_calls": [
                        {
                            "name": "run_command",
                            "args": {
                                "CommandLine": json.dumps(
                                    "gh pr comment 99 -R acme/gizmos --body 'Verified'"
                                )
                            },
                        }
                    ],
                },
                {
                    "type": "GENERIC",
                    "created_at": "2026-01-10T09:00:05Z",
                    "content": "https://github.com/acme/gizmos/pull/99#issuecomment-1\n",
                },
            ]
            with p.open("a", encoding="utf-8") as fh:
                for rec in extra_lines:
                    fh.write(json.dumps(rec) + "\n")

            s3, dirty3 = hh._get_cached_transcript_summary("agy", p, cache)
            self.assertTrue(dirty3)
            roles = {(pr["short_repo"], pr["number"]): pr["role"] for pr in s3["refs"]["prs"]}
            self.assertEqual(roles[("widgets", 88)], "created")
            self.assertEqual(roles[("gizmos", 99)], "pushed")
            # Most recent work PR (#99 at 09:00) sorts ahead of older #88 (08:05).
            self.assertEqual(s3["refs"]["prs"][0]["number"], 99)

    def test_agent_board_js_search_ranking_and_numeric_queries(self):
        if not shutil.which("node"):
            self.skipTest("node not installed")
        search_js = (Path(__file__).resolve().parent.parent / "mods" / "agent-board" / "search.js").as_uri()
        sessions = [
            {
                "address": "t1",
                "title": "Old auth discussion",
                "last_activity_ms": 1000,
                "refs_newer_than_title": True,
                "refs": {
                    "prs": [
                        {
                            "repo": "acme/widgets",
                            "short_repo": "widgets",
                            "number": 42,
                            "url": "https://github.com/acme/widgets/pull/42",
                            "role": "created",
                            "ts_ms": 5000,
                        }
                    ],
                    "branches": [{"name": "fm-77/fix-login", "worktree": "/tmp/wt-42", "role": "pushed", "ts_ms": 5000}],
                    "fm": [{"id": "FM-77", "ts_ms": 5000}],
                },
            },
            {
                "address": "t2",
                "title": "Reviewing branch",
                "last_activity_ms": 2000,
                "refs": {
                    "prs": [
                        {
                            "repo": "acme/widgets",
                            "short_repo": "widgets",
                            "number": 42,
                            "url": "https://github.com/acme/widgets/pull/42",
                            "role": "pushed",
                            "ts_ms": 4000,
                        }
                    ],
                    "branches": [],
                    "fm": [],
                },
            },
            {
                "address": "t3",
                "title": "Printed PR table",
                "last_activity_ms": 9000,
                "refs": {
                    "prs": [
                        {
                            "repo": "acme/widgets",
                            "short_repo": "widgets",
                            "number": 42,
                            "url": "https://github.com/acme/widgets/pull/42",
                            "role": "mentioned",
                            "ts_ms": 9000,
                        }
                    ],
                    "branches": [],
                    "fm": [],
                },
            },
            {
                "address": "t4",
                "title": "Step 4 done, phase 2 next (port 1420)",
                "last_activity_ms": 9500,
                "last_agent_message": "Checked 4 items and 2 warnings in 1420ms",
                "refs": {"prs": [], "branches": [], "fm": []},
            },
        ]
        script = f"""
import {{ rankSessions, topWorkRefs }} from {json.dumps(search_js)};
const sessions = {json.dumps(sessions)};
const out = {{
  q42: rankSessions(sessions, "42").map(r => ({{ addr: r.item.address, badge: r.matchedField, score: r.score }})),
  qHash42: rankSessions(sessions, "#42").map(r => r.item.address),
  qPull42: rankSessions(sessions, "pull/42").map(r => r.item.address),
  qRepo42: rankSessions(sessions, "widgets#42").map(r => ({{ addr: r.item.address, badge: r.matchedField }})),
  qFull42: rankSessions(sessions, "acme/widgets#42").map(r => r.item.address),
  qFm77: rankSessions(sessions, "fm-77").map(r => ({{ addr: r.item.address, badge: r.matchedField }})),
  topRefsT1: topWorkRefs(sessions[0], 2),
}};
console.log(JSON.stringify(out));
"""
        raw = subprocess.check_output(["node", "--input-type=module", "-e", script], text=True)
        res = json.loads(raw)

        # Numeric query "42": created (t1) > pushed (t2) > mentioned (t3); t4 ("4...2" / "1420") MUST NOT match!
        self.assertEqual([r["addr"] for r in res["q42"]], ["t1", "t2", "t3"])
        self.assertEqual(res["q42"][0]["badge"], "PR")
        self.assertEqual(res["q42"][1]["badge"], "PR")
        self.assertEqual(res["q42"][2]["badge"], "PR (mentioned)")
        self.assertGreater(res["q42"][0]["score"], res["q42"][1]["score"])
        self.assertGreater(res["q42"][1]["score"], res["q42"][2]["score"])

        self.assertEqual(res["qHash42"], ["t1", "t2", "t3"])
        self.assertEqual(res["qPull42"], ["t1", "t2", "t3"])
        self.assertEqual(res["qFull42"], ["t1", "t2", "t3"])
        self.assertEqual([r["addr"] for r in res["qRepo42"]], ["t1", "t2", "t3"])
        self.assertEqual(res["qRepo42"][0]["badge"], "PR")

        self.assertEqual([r["addr"] for r in res["qFm77"]], ["t1"])
        self.assertEqual(res["qFm77"][0]["badge"], "FM")
        self.assertEqual(res["topRefsT1"], ["PR widgets#42", "fm-77/fix-login"])


class TestProcessTreeAndGuards(unittest.TestCase):
    def test_idle_mcp_children_allowed_and_rss_summed(self):
        procs = make_procs(
            200,
            [
                hh.ProcInfo(201, 200, 30 * 1024, 0.0, "S+", "mcp-grafana"),
                hh.ProcInfo(202, 200, 150 * 1024, 0.0, "S+", "npm exec @suthio/redash-mcp"),
                hh.ProcInfo(203, 200, 2 * 1024, 0.0, "S+", "caffeinate"),
            ],
        )
        self.assertEqual(hh.tree_rss_mb(200, procs), 382.0)
        self.assertEqual(hh.find_busy_children(200, procs, 5.0), [])

    def test_busy_cpu_and_shell_children_rejected(self):
        procs = make_procs(
            200,
            [
                hh.ProcInfo(201, 200, 50 * 1024, 24.5, "R+", "node"),
            ],
        )
        self.assertTrue(hh.find_busy_children(200, procs, 5.0))

        procs_shell = make_procs(
            200,
            [
                hh.ProcInfo(201, 200, 5 * 1024, 0.0, "S+", "bash"),
                hh.ProcInfo(202, 201, 20 * 1024, 0.0, "S+", "pytest"),
            ],
        )
        self.assertTrue(hh.find_busy_children(200, procs_shell, 5.0))

    def test_sh_wrapper_around_idle_mcp_allowed(self):
        procs = make_procs(
            200,
            [
                hh.ProcInfo(201, 200, 2 * 1024, 0.0, "S+", "sh"),
                hh.ProcInfo(202, 201, 40 * 1024, 0.0, "S+", "node"),
            ],
        )
        self.assertEqual(hh.find_busy_children(200, procs, 5.0), [])


class TestEvaluateTerminal(unittest.TestCase):
    def setUp(self):
        self.cfg = hh.Config(idle_minutes=30.0, transcript_quiet_seconds=30.0)
        self.now_ms = 1_000_000 + 45 * 60 * 1000  # 45 minutes idle
        self.resolver = lambda *_a, **_kw: ("sess-1234", None)

    def test_eligible_idle_and_done(self):
        for st in ("idle", "done"):
            t = make_term(agent_state=st)
            res = hh.evaluate_terminal(
                t, [t], make_procs(), self.cfg, session_resolver=self.resolver, now_ms=self.now_ms
            )
            self.assertTrue(res.eligible, f"{st} should be eligible: {res.reasons}")
            self.assertEqual(res.idle_minutes, 45.0)
            self.assertEqual(res.rss_mb, 200.0)

    def test_working_and_blocked_refused_even_with_force(self):
        for st in ("working", "blocked"):
            t = make_term(agent_state=st)
            res = hh.evaluate_terminal(
                t, [t], make_procs(), self.cfg, session_resolver=self.resolver, now_ms=self.now_ms, force=True
            )
            self.assertFalse(res.eligible)
            self.assertIn(f"state={st}", res.reasons)

    def test_idle_below_threshold_and_force_override(self):
        t = make_term(status_ms=self.now_ms - 5 * 60 * 1000)
        res = hh.evaluate_terminal(
            t, [t], make_procs(), self.cfg, session_resolver=self.resolver, now_ms=self.now_ms
        )
        self.assertFalse(res.eligible)
        self.assertTrue(any("idle 5.0m < 30m" in r for r in res.reasons))

        forced = hh.evaluate_terminal(
            t, [t], make_procs(), self.cfg, session_resolver=self.resolver, now_ms=self.now_ms, force=True
        )
        self.assertTrue(forced.eligible)

    def test_focused_and_never_list_guards(self):
        t = make_term(address="t7", name="boss", cwd="/work/critical/sub")
        res = hh.evaluate_terminal(
            t,
            [t],
            make_procs(),
            self.cfg,
            focused_terminal="t7",
            session_resolver=self.resolver,
            now_ms=self.now_ms,
        )
        self.assertFalse(res.eligible)
        self.assertIn("focused pane", res.reasons)

        cfg2 = hh.Config(idle_minutes=0, never_cwds=["/work/critical"])
        res2 = hh.evaluate_terminal(
            t, [t], make_procs(), cfg2, session_resolver=self.resolver, now_ms=self.now_ms
        )
        self.assertFalse(res2.eligible)
        self.assertIn("on never list", res2.reasons)

        t_lbl = make_term(labels={"hib.never": "true"})
        res3 = hh.evaluate_terminal(
            t_lbl, [t_lbl], make_procs(), hh.Config(idle_minutes=0), session_resolver=self.resolver, now_ms=self.now_ms
        )
        self.assertFalse(res3.eligible)
        self.assertIn("on never list", res3.reasons)

    def test_child_terminal_guard(self):
        parent = make_term(address="t1")
        child = make_term(address="t2", parent="t1", fg_pid=300)
        res = hh.evaluate_terminal(
            parent,
            [parent, child],
            make_procs(),
            self.cfg,
            session_resolver=self.resolver,
            now_ms=self.now_ms,
        )
        self.assertFalse(res.eligible)
        self.assertTrue(any("has child terminals" in r for r in res.reasons))

    def test_direct_process_without_parent_shell_refused(self):
        t = make_term(pid=200, fg_pid=200)
        res = hh.evaluate_terminal(
            t, [t], make_procs(200), self.cfg, session_resolver=self.resolver, now_ms=self.now_ms, force=True
        )
        self.assertFalse(res.eligible)
        self.assertIn("no parent shell (direct process)", res.reasons)

    def test_transcript_quiet_guard(self):
        with tempfile.TemporaryDirectory() as td:
            tr = Path(td) / "sess.jsonl"
            tr.write_text("{}\n", encoding="utf-8")
            now_ms = int(time.time() * 1000) + 5_000  # modified 5s ago
            t = make_term(status_ms=now_ms - 40 * 60 * 1000)
            res = hh.evaluate_terminal(
                t,
                [t],
                make_procs(),
                self.cfg,
                session_resolver=lambda *_a, **_kw: ("sess-1", tr),
                now_ms=now_ms,
            )
            self.assertFalse(res.eligible)
            self.assertTrue(any("transcript active" in r for r in res.reasons))

    def test_stale_stub_argv_after_wake_refused(self):
        t = make_term(
            agent_state="idle",
            fg_argv=["python3", "/path/hc_hibernate.py", "--session", "x", "stub", "--terminal", "t1"],
        )
        res = hh.evaluate_terminal(
            t, [t], make_procs(), self.cfg, session_resolver=self.resolver, now_ms=self.now_ms, force=True
        )
        self.assertFalse(res.eligible)
        self.assertIn("foreground argv refreshing after wake", res.reasons)

    def test_unknown_claude_recovered_via_session_json(self):
        t = make_term(agent_state=None, app=None, status_ms=1000)
        idle_meta = {"sessionId": "s-old", "status": "idle", "statusUpdatedAt": self.now_ms - 60 * 60 * 1000}
        res = hh.evaluate_terminal(
            t,
            [t],
            make_procs(),
            self.cfg,
            screen_text="────────────────────────\n❯\xa0\n────────────────────────\n",
            session_resolver=lambda *_a, **_kw: ("s-old", None),
            claude_meta_reader=lambda *_a, **_kw: idle_meta,
            now_ms=self.now_ms,
        )
        self.assertTrue(res.eligible, res.reasons)
        self.assertEqual(res.state, "idle")
        self.assertEqual(res.idle_minutes, 60.0)

        # Must stay blocked if screen shows a permission dialog.
        res_blk = hh.evaluate_terminal(
            t,
            [t],
            make_procs(),
            self.cfg,
            screen_text="Do you want to proceed?\n  Yes, allow once\n",
            session_resolver=lambda *_a, **_kw: ("s-old", None),
            claude_meta_reader=lambda *_a, **_kw: idle_meta,
            now_ms=self.now_ms,
        )
        self.assertFalse(res_blk.eligible)
        self.assertIn("state=unknown", res_blk.reasons)

    def test_hc_env_strips_caller_identity(self):
        old = {k: os.environ.get(k) for k in ("HC_TERMINAL_ID", "HC_TERMINAL_SOCKET", "HC_SCOPE")}
        try:
            os.environ["HC_TERMINAL_ID"] = "t99"
            os.environ["HC_TERMINAL_SOCKET"] = "/tmp/sock"
            os.environ["HC_SCOPE"] = "abc"
            env = hh.hc_env("hibe2e-test")
            self.assertNotIn("HC_TERMINAL_ID", env)
            self.assertNotIn("HC_TERMINAL_SOCKET", env)
            self.assertNotIn("HC_SCOPE", env)
            self.assertEqual(env["HC_SESSION"], "hibe2e-test")
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


class TestIsolatedFakeAgentLifecycle(unittest.TestCase):
    """Fast isolated-core integration test using fake_agent.py (never touches `default`)."""

    def setUp(self):
        self.session = f"hib-u-{secrets.token_hex(3)}"
        assert self.session != "default", "Test harness must NEVER target default session!"
        self.client = hh.HcClient(session=self.session)
        self.tmpdir = tempfile.TemporaryDirectory(prefix="hibe2e-unit-")
        self.workdir = Path(self.tmpdir.name)
        self.fake_script = str(ROOT / "tests" / "fake_agent.py")

    def tearDown(self):
        try:
            self.client.run(["server", "stop"], check=False, timeout=10.0)
        finally:
            state_dir = Path.home() / ".local" / "state" / "herdr-core" / self.session
            shutil.rmtree(state_dir, ignore_errors=True)
            self.tmpdir.cleanup()

    def _spawn_shell(self, parent: str | None = None) -> str:
        args = ["run", "--bg", "--keep", "--cwd", str(self.workdir), "--json"]
        if parent:
            args.extend(["--parent", parent])
        res = self.client.run(args)
        addr = json.loads(res.stdout)["address"]
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            t = self.client.get(addr)
            if hh.is_shell_foreground(t):
                return addr
            time.sleep(0.1)
        raise AssertionError(f"shell did not appear on {addr}")

    def _wait_status(self, addr: str, states: tuple[str, ...], timeout: float = 10.0) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            t = self.client.get(addr)
            st = (t.get("status") or {}).get("state")
            if st in states:
                return t
            time.sleep(0.2)
        raise AssertionError(f"{addr} did not reach {states}; last={self.client.get(addr)}")

    def _wait_agent_ready(self, addr: str, states: tuple[str, ...], timeout: float = 10.0) -> dict:
        """Wait until OSC 7501 status AND hc's foreground poller both reflect the running fake agent."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            t = self.client.get(addr)
            st = (t.get("status") or {}).get("state")
            fg = t.get("foreground") or {}
            fg_pid = fg.get("pid")
            if st in states and fg_pid and fg_pid != t.get("pid") and not hh.is_stub_running(t):
                return t
            time.sleep(0.15)
        raise AssertionError(f"{addr} agent did not settle to {states}; last={self.client.get(addr)}")

    def test_full_hibernate_wake_message_forget_and_guards(self):
        cfg = hh.Config(idle_minutes=0.0, quit_timeout_seconds=3.0)

        # 1. Start fake agent in a shell pane, do one turn so state becomes `done`.
        t1 = self._spawn_shell()
        cmd = (
            f"{sys.executable} {self.fake_script} "
            f"--session-id fake-001 --state-dir {self.workdir} --flag-test keepme"
        )
        self.client.send(t1, cmd)
        self._wait_agent_ready(t1, ("idle",))
        self.client.send(t1, "first turn hello")
        term = self._wait_agent_ready(t1, ("done",))
        orig_pid = term["foreground"]["pid"]

        # 2. Hibernate t1 -> PID exits, stub runs, hib.* labels set, OSC 7501 preserves `done`.
        ok, msg = hh.hibernate_terminal(self.client, cfg, t1)
        self.assertTrue(ok, msg)
        self.assertFalse(hh.pid_alive(orig_pid))
        t1_hib = self.client.get(t1)
        self.assertEqual(t1_hib["labels"]["hib.kind"], "fake")
        self.assertEqual(t1_hib["labels"]["hib.session"], "fake-001")
        self.assertEqual(t1_hib["labels"]["hib.state"], "done")
        self.assertTrue(hh.is_stub_running(t1_hib))
        # Verify OSC 7501 kept `done` and `fake-agent` in hc!
        self._wait_status(t1, ("done",))
        t1_hib = self.client.get(t1)
        self.assertEqual(t1_hib["status"]["app"], "fake-agent")
        self.assertEqual(t1_hib["status"]["state"], "done")
        self.assertEqual(t1_hib["title"], "💤 fake:fake-001")
        self.assertIn("hibernated", self.client.read(t1))

        # 3. Wake with Enter -> same session resumed, earlier history present, labels cleared.
        ok, msg = hh.wake_terminal(self.client, t1)
        self.assertTrue(ok, msg)
        t1_woke = self._wait_agent_ready(t1, ("idle",))
        self.assertNotIn("hib.kind", t1_woke["labels"])
        screen = self.client.read(t1)
        self.assertIn("RESUMED session=fake-001 flag=keepme", screen)
        self.assertIn("first turn hello", screen)

        # 4. Hibernate again, then wake by typed message -> message arrives as next prompt!
        ok, msg = hh.hibernate_terminal(self.client, cfg, t1)
        self.assertTrue(ok, msg)
        self.client.send(t1, "second turn wake msg", force=True)
        self._wait_agent_ready(t1, ("done",))
        screen2 = self.client.read(t1)
        self.assertIn("ECHO:second turn wake msg", screen2)
        self.assertIn("first turn hello", screen2)

        # 4b. Hibernate again, then send a 4000-char message via `hc send` (exceeds macOS MAX_CANON=1024).
        ok, msg = hh.hibernate_terminal(self.client, cfg, t1)
        self.assertTrue(ok, msg)
        long_msg = ("LONG4K-" + "abcdefghij0123456789-" * 200)[:4000]
        self.assertEqual(len(long_msg), 4000)
        self.client.send(t1, long_msg, force=True)
        self._wait_agent_ready(t1, ("done",))
        hist = json.loads((self.workdir / "fake-001.json").read_text(encoding="utf-8"))
        self.assertEqual(hist[-1], long_msg)

        # 4c. Hibernate again, then send a multi-line message via `hc send` (delivered as one prompt).
        ok, msg = hh.hibernate_terminal(self.client, cfg, t1)
        self.assertTrue(ok, msg)
        multiline_msg = "first line of prompt\nsecond line with details\nthird line end"
        self.client.send(t1, multiline_msg, force=True)
        self._wait_agent_ready(t1, ("done",))
        hist2 = json.loads((self.workdir / "fake-001.json").read_text(encoding="utf-8"))
        self.assertEqual(hist2[-1], multiline_msg)

        # 5. Hibernate again, then `forget` -> labels gone, back at shell!
        ok, msg = hh.hibernate_terminal(self.client, cfg, t1)
        self.assertTrue(ok, msg)
        ok, msg = hh.forget_terminal(self.client, t1)
        self.assertTrue(ok, msg)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not hh.is_shell_foreground(self.client.get(t1)):
            time.sleep(0.1)
        t1_fg = self.client.get(t1)
        self.assertNotIn("hib.kind", t1_fg["labels"])
        self.assertTrue(hh.is_shell_foreground(t1_fg))

        # 6. SIGTERM fallback when agent ignores /exit.
        t_stubborn = self._spawn_shell()
        self.client.send(
            t_stubborn,
            f"{sys.executable} {self.fake_script} --session-id fake-fb --state-dir {self.workdir} --ignore-exit",
        )
        t_st = self._wait_agent_ready(t_stubborn, ("idle",))
        fb_pid = t_st["foreground"]["pid"]
        ok, msg = hh.hibernate_terminal(self.client, hh.Config(idle_minutes=0.0, quit_timeout_seconds=1.5), t_stubborn)
        self.assertTrue(ok, msg)
        self.assertFalse(hh.pid_alive(fb_pid))
        self.assertTrue(hh.is_stub_running(self.client.get(t_stubborn)))

        # 7. Guards in isolated core: working, blocked, draft, child terminal.
        t_work = self._spawn_shell()
        self.client.send(
            t_work,
            f"{sys.executable} {self.fake_script} --session-id w1 --state-dir {self.workdir} --mode working",
        )
        self._wait_agent_ready(t_work, ("working",))
        ok, msg = hh.hibernate_terminal(self.client, cfg, t_work)
        self.assertFalse(ok)
        self.assertIn("state=working", msg)

        t_blk = self._spawn_shell()
        self.client.send(
            t_blk,
            f"{sys.executable} {self.fake_script} --session-id b1 --state-dir {self.workdir} --mode blocked",
        )
        self._wait_agent_ready(t_blk, ("blocked",))
        ok, msg = hh.hibernate_terminal(self.client, cfg, t_blk)
        self.assertFalse(ok)
        self.assertIn("state=blocked", msg)

        t_draft = self._spawn_shell()
        self.client.send(
            t_draft,
            f"{sys.executable} {self.fake_script} --session-id d1 --state-dir {self.workdir}",
        )
        self._wait_agent_ready(t_draft, ("idle",))
        self.client.keys(t_draft, "h", "e", "l", "l", "o")
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and "PROMPT> hello" not in self.client.read(t_draft):
            time.sleep(0.1)
        ok, msg = hh.hibernate_terminal(self.client, cfg, t_draft)
        self.assertFalse(ok)
        self.assertIn("unsent draft", msg)

        t_parent = self._spawn_shell()
        self.client.send(
            t_parent,
            f"{sys.executable} {self.fake_script} --session-id p1 --state-dir {self.workdir}",
        )
        self._wait_agent_ready(t_parent, ("idle",))
        _child = self._spawn_shell(parent=t_parent)
        ok, msg = hh.hibernate_terminal(self.client, cfg, t_parent)
        self.assertFalse(ok)
        self.assertIn("has child terminals", msg)


if __name__ == "__main__":
    unittest.main(verbosity=2)
