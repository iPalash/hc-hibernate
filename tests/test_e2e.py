#!/usr/bin/env python3
"""Real-agent end-to-end tests for hc-hibernate inside an isolated hc core.

Never touches the user's `default` core. Always uses `HC_SESSION=hibe2e-real-<hex>`
and tears down the isolated core and temp dirs on exit.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import hc_hibernate as hh  # noqa: E402

CLI = str(ROOT / "hc_hibernate.py")


def run_cli(session: str, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    assert session != "default", "E2E harness must NEVER target default session!"
    res = subprocess.run(
        [sys.executable, CLI, "--session", session, *args],
        env=hh.hc_env(session),
        text=True,
        capture_output=True,
        timeout=60.0,
        check=False,
    )
    if check and res.returncode != 0:
        raise AssertionError(
            f"CLI failed ({res.returncode}): hc-hibernate --session {session} {' '.join(args)}\n"
            f"stdout:\n{res.stdout}\nstderr:\n{res.stderr}"
        )
    return res


def wait_for(desc: str, predicate, timeout: float = 60.0, interval: float = 0.5):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = predicate()
        if last:
            return last
        time.sleep(interval)
    raise AssertionError(f"Timed out after {timeout}s waiting for {desc} (last={last})")


def spawn_shell(client: hh.HcClient, cwd: Path, parent: str | None = None) -> str:
    args = ["run", "--bg", "--keep", "--cwd", str(cwd), "--json"]
    if parent:
        args.extend(["--parent", parent])
    res = client.run(args)
    addr = json.loads(res.stdout)["address"]
    wait_for(
        f"shell prompt on {addr}",
        lambda: client.get(addr) if hh.is_shell_foreground(client.get(addr)) else None,
        timeout=10.0,
        interval=0.2,
    )
    time.sleep(0.8)
    return addr


def start_claude(client: hh.HcClient, addr: str) -> dict:
    client.send(addr, "claude --model haiku")

    def ready():
        t = client.get(addr)
        st = (t.get("status") or {}).get("state")
        if st == "blocked":
            client.keys(addr, "enter")
            return None
        screen = client.read(addr)
        low = screen.lower()
        if "trust" in low or "yes, proceed" in low or "quick safety check" in low:
            client.keys(addr, "enter")
            time.sleep(1.5)
            return None
        if st in ("idle", "done"):
            return t
        return None

    try:
        return wait_for(f"claude ready on {addr}", ready, timeout=45.0, interval=1.0)
    except AssertionError:
        print(f"DEBUG {addr} get={client.get(addr)}", file=sys.stderr)
        print(f"DEBUG {addr} screen:\n{client.read(addr)}", file=sys.stderr)
        raise


def start_agy(client: hh.HcClient, addr: str, accept_trust: bool = True) -> dict:
    client.send(addr, "agy --dangerously-skip-permissions")

    def ready():
        t = client.get(addr)
        s = t.get("status") or {}
        st = s.get("state")
        kind = s.get("kind")
        if st == "blocked" and kind == "permission":
            if accept_trust:
                client.keys(addr, "enter")
                time.sleep(1.0)
                return None
            return t
        if accept_trust and st in ("idle", "done"):
            return t
        return None

    return wait_for(f"agy ready on {addr}", ready, timeout=45.0, interval=1.0)


def wait_turn_complete(client: hh.HcClient, addr: str, prev_turn: int, timeout: float = 60.0) -> dict:
    def done():
        t = client.get(addr)
        st = (t.get("status") or {}).get("state")
        turn = t.get("turn", 0)
        if st in ("idle", "done") and turn > prev_turn:
            return t
        return None

    return wait_for(f"{addr} turn > {prev_turn}", done, timeout=timeout, interval=1.0)


def wait_mcp_settle(client: hh.HcClient, addr: str, timeout: float = 25.0) -> None:
    def settled():
        t = client.get(addr)
        fg_pid = (t.get("foreground") or {}).get("pid")
        if not fg_pid:
            return False
        procs = hh.read_process_table()
        return len(hh.find_busy_children(fg_pid, procs, 5.0)) == 0

    wait_for(f"MCP children settle on {addr}", settled, timeout=timeout, interval=1.0)


def run_e2e() -> int:
    session = f"hib-e-{secrets.token_hex(3)}"
    assert session != "default" and session.startswith("hib-e-")
    client = hh.HcClient(session=session)
    workdir = Path(tempfile.mkdtemp(prefix="hibe2e-real-", dir="/tmp"))
    untrusted_dir = Path(tempfile.mkdtemp(prefix="hibe2e-untrusted-", dir="/tmp"))

    print(f"=== hc-hibernate Real-Agent E2E ===")
    print(f"Isolated hc session : {session}")
    print(f"Workdir             : {workdir}")

    try:
        # ------------------------------------------------------------------
        # 1. Start real Claude + real agy, run one tiny turn each, wait idle
        # ------------------------------------------------------------------
        print("\n[1/5] Starting real claude (--model haiku) and agy, running 1 short turn each...")
        t_claude = spawn_shell(client, workdir)
        t_agy = spawn_shell(client, workdir)

        c_init = start_claude(client, t_claude)
        a_init = start_agy(client, t_agy, accept_trust=True)

        client.send(t_claude, "Reply with just the single word: COBALT")
        c_done = wait_turn_complete(client, t_claude, c_init.get("turn", 0), timeout=60.0)

        client.send(t_agy, "Reply with just the single word: QUARTZ")
        a_done = wait_turn_complete(client, t_agy, a_init.get("turn", 0), timeout=60.0)

        # Let post-turn MCP / CPU settle briefly.
        wait_mcp_settle(client, t_claude)
        wait_mcp_settle(client, t_agy)

        procs = hh.read_process_table()
        c_pid1 = c_done["foreground"]["pid"]
        a_pid1 = a_done["foreground"]["pid"]
        c_sid1, _ = hh.resolve_session_id("claude", c_pid1, c_done, procs)
        a_sid1, _ = hh.resolve_session_id("agy", a_pid1, a_done, procs)
        c_rss1 = hh.tree_rss_mb(c_pid1, procs)
        a_rss1 = hh.tree_rss_mb(a_pid1, procs)

        assert c_sid1, f"Failed to resolve Claude session id for pid {c_pid1}"
        assert a_sid1, f"Failed to resolve agy conversation id for pid {a_pid1}"
        print(f"  claude ({t_claude}): pid={c_pid1} session={c_sid1} rss={c_rss1:.1f} MB state={c_done['status']['state']}")
        print(f"  agy    ({t_agy}): pid={a_pid1} session={a_sid1} rss={a_rss1:.1f} MB state={a_done['status']['state']}")

        st_out = run_cli(session, "--idle-minutes", "0", "status")
        print("\n  `hc-hibernate --idle-minutes 0 status` before hibernate:")
        for line in st_out.stdout.splitlines():
            print(f"    {line}")

        # ------------------------------------------------------------------
        # 2. Hibernate both (threshold 0) -> PID gone, stub up, labels, RSS dropped
        # ------------------------------------------------------------------
        print("\n[2/5] Hibernating claude and agy (threshold 0)...")
        h_c = run_cli(session, "--idle-minutes", "0", "hibernate", t_claude)
        print(f"  {h_c.stdout.strip()}")
        h_a = run_cli(session, "--idle-minutes", "0", "hibernate", t_agy)
        print(f"  {h_a.stdout.strip()}")

        assert not hh.pid_alive(c_pid1), f"Claude pid {c_pid1} still alive!"
        assert not hh.pid_alive(a_pid1), f"agy pid {a_pid1} still alive!"

        # Wait briefly for stub OSC 7501 reports to land.
        time.sleep(0.8)
        c_hib = client.get(t_claude)
        a_hib = client.get(t_agy)
        assert hh.is_stub_running(c_hib), f"Stub not running on {t_claude}: {c_hib.get('foreground')}"
        assert hh.is_stub_running(a_hib), f"Stub not running on {t_agy}: {a_hib.get('foreground')}"
        assert c_hib["labels"].get("hib.session") == c_sid1
        assert a_hib["labels"].get("hib.session") == a_sid1
        assert (c_hib.get("status") or {}).get("app") == "claude-code", f"OSC 7501 app lost on {t_claude}: {c_hib.get('status')}"
        assert (a_hib.get("status") or {}).get("app") == "antigravity", f"OSC 7501 app lost on {t_agy}: {a_hib.get('status')}"
        assert (c_hib.get("title") or "").startswith("💤 "), f"OSC title missing 💤 on {t_claude}: {c_hib.get('title')!r}"
        assert (a_hib.get("title") or "").startswith("💤 "), f"OSC title missing 💤 on {t_agy}: {a_hib.get('title')!r}"

        procs_hib = hh.read_process_table()
        c_stub_rss = hh.tree_rss_mb(c_hib["foreground"]["pid"], procs_hib)
        a_stub_rss = hh.tree_rss_mb(a_hib["foreground"]["pid"], procs_hib)
        assert c_stub_rss < c_rss1 * 0.25, f"Expected Claude RSS drop: {c_rss1} -> {c_stub_rss}"
        assert a_stub_rss < a_rss1 * 0.25, f"Expected agy RSS drop: {a_rss1} -> {a_stub_rss}"

        print(f"  claude ({t_claude}): RSS {c_rss1:.1f} MB -> {c_stub_rss:.1f} MB | OSC7501={c_hib['status']} | title={c_hib['title']!r}")
        print(f"  agy    ({t_agy}): RSS {a_rss1:.1f} MB -> {a_stub_rss:.1f} MB | OSC7501={a_hib['status']} | title={a_hib['title']!r}")
        print(f"  claude stub screen: {client.read(t_claude).strip().splitlines()[0]}")
        print(f"  agy    stub screen: {client.read(t_agy).strip().splitlines()[0]}")

        # ------------------------------------------------------------------
        # 3. Wake with Enter -> same session ID resumed & earlier turn in history
        # ------------------------------------------------------------------
        print("\n[3/5] Waking both with Enter (`hc-hibernate wake`)...")
        w_c = run_cli(session, "wake", t_claude)
        print(f"  {w_c.stdout.strip()}")
        w_a = run_cli(session, "wake", t_agy)
        print(f"  {w_a.stdout.strip()}")

        c_resumed = wait_for(
            "claude resumed idle",
            lambda: (
                t
                if (t := client.get(t_claude))
                and not hh.is_stub_running(t)
                and (t.get("status") or {}).get("app") == "claude-code"
                and (t.get("status") or {}).get("state") in ("idle", "done")
                else None
            ),
            timeout=45.0,
            interval=1.0,
        )
        a_resumed = wait_for(
            "agy resumed idle",
            lambda: (
                t
                if (t := client.get(t_agy))
                and not hh.is_stub_running(t)
                and (t.get("status") or {}).get("app") == "antigravity"
                and (t.get("status") or {}).get("state") in ("idle", "done")
                else None
            ),
            timeout=45.0,
            interval=1.0,
        )
        time.sleep(2.0)

        procs2 = hh.read_process_table()
        c_pid2 = c_resumed["foreground"]["pid"]
        a_pid2 = a_resumed["foreground"]["pid"]
        c_sid2, _ = hh.resolve_session_id("claude", c_pid2, c_resumed, procs2)
        a_sid2, _ = hh.resolve_session_id("agy", a_pid2, a_resumed, procs2)
        assert c_sid2 == c_sid1, f"Claude session mismatch: {c_sid1} != {c_sid2}"
        assert a_sid2 == a_sid1, f"agy presence lock mismatch: {a_sid1} != {a_sid2}"
        assert "hib.kind" not in c_resumed["labels"]
        assert "hib.kind" not in a_resumed["labels"]

        c_hist = client.read(t_claude, lines=60)
        a_hist = client.read(t_agy, lines=60)
        assert "COBALT" in c_hist, f"Earlier turn COBALT missing from Claude screen:\n{c_hist[-600:]}"
        assert "QUARTZ" in a_hist, f"Earlier turn QUARTZ missing from agy screen:\n{a_hist[-600:]}"
        print(f"  claude ({t_claude}): resumed pid={c_pid2} session={c_sid2} (MATCH) | COBALT found in history")
        print(f"  agy    ({t_agy}): resumed pid={a_pid2} session={a_sid2} (MATCH) | QUARTZ found in history")

        # ------------------------------------------------------------------
        # 4. Hibernate again, then wake by typed message -> arrives as next prompt
        # ------------------------------------------------------------------
        print("\n[4/5] Re-hibernating both, then waking via typed message (`hc send`)...")
        wait_mcp_settle(client, t_claude)
        wait_mcp_settle(client, t_agy)
        run_cli(session, "--idle-minutes", "0", "hibernate", t_claude)
        run_cli(session, "--idle-minutes", "0", "hibernate", t_agy)
        time.sleep(0.6)

        c_turn_before = client.get(t_claude).get("turn", 0)
        a_turn_before = client.get(t_agy).get("turn", 0)

        client.send(t_claude, "Reply with just the single word: AMBER", force=True)
        client.send(t_agy, "Reply with just the single word: TOPAZ", force=True)

        c_msg_done = wait_for(
            "claude wake-by-message turn done",
            lambda: (
                t
                if (t := client.get(t_claude))
                and not hh.is_stub_running(t)
                and (t.get("status") or {}).get("state") in ("idle", "done")
                and t.get("turn", 0) > c_turn_before
                and "AMBER" in client.read(t_claude, lines=40)
                else None
            ),
            timeout=75.0,
            interval=1.5,
        )
        a_msg_done = wait_for(
            "agy wake-by-message turn done",
            lambda: (
                t
                if (t := client.get(t_agy))
                and not hh.is_stub_running(t)
                and (t.get("status") or {}).get("state") in ("idle", "done")
                and t.get("turn", 0) > a_turn_before
                and "TOPAZ" in client.read(t_agy, lines=40)
                else None
            ),
            timeout=75.0,
            interval=1.5,
        )
        time.sleep(2.0)

        procs3 = hh.read_process_table()
        c_sid3, _ = hh.resolve_session_id("claude", c_msg_done["foreground"]["pid"], c_msg_done, procs3)
        a_sid3, _ = hh.resolve_session_id("agy", a_msg_done["foreground"]["pid"], a_msg_done, procs3)
        assert c_sid3 == c_sid1, f"Claude session mismatch after message wake: {c_sid1} != {c_sid3}"
        assert a_sid3 == a_sid1, f"agy session mismatch after message wake: {a_sid1} != {a_sid3}"
        print(f"  claude ({t_claude}): woke via typed message, session={c_sid3} (MATCH), AMBER replied")
        print(f"  agy    ({t_agy}): woke via typed message, session={a_sid3} (MATCH), TOPAZ replied")

        # ------------------------------------------------------------------
        # 5. Guards: draft-in-input, child-terminal, working, blocked
        # ------------------------------------------------------------------
        print("\n[5/5] Verifying safety guards on real agents...")

        # 5a. Draft in input box (both Claude and agy)
        client.keys(t_claude, "d", "r", "a", "f", "t")
        client.keys(t_agy, "d", "r", "a", "f", "t")
        time.sleep(0.5)
        g_dc = run_cli(session, "--idle-minutes", "0", "hibernate", t_claude, check=False)
        g_da = run_cli(session, "--idle-minutes", "0", "hibernate", t_agy, check=False)
        assert g_dc.returncode != 0 and "unsent draft" in g_dc.stdout, f"Claude draft guard failed: {g_dc.stdout}"
        assert g_da.returncode != 0 and "unsent draft" in g_da.stdout, f"agy draft guard failed: {g_da.stdout}"
        print(f"  draft guard (claude): PASS -> {g_dc.stdout.strip()}")
        print(f"  draft guard (agy)   : PASS -> {g_da.stdout.strip()}")
        client.keys(t_claude, "ctrl+u")
        client.keys(t_agy, "ctrl+u")
        time.sleep(0.4)

        # 5b. Child terminal guard
        t_child = spawn_shell(client, workdir, parent=t_claude)
        g_ch = run_cli(session, "--idle-minutes", "0", "hibernate", t_claude, check=False)
        assert g_ch.returncode != 0 and "has child terminals" in g_ch.stdout, f"Child guard failed: {g_ch.stdout}"
        print(f"  child terminal guard: PASS -> {g_ch.stdout.strip()}")
        client.run(["kill", t_child], check=False)
        client.run(["rm", t_child], check=False)

        # 5c. Blocked guard (real agy trust prompt in fresh untrusted dir)
        t_blk = spawn_shell(client, untrusted_dir)
        start_agy(client, t_blk, accept_trust=False)
        g_blk = run_cli(session, "--idle-minutes", "0", "hibernate", t_blk, check=False)
        assert g_blk.returncode != 0 and "state=blocked" in g_blk.stdout, f"Blocked guard failed: {g_blk.stdout}"
        print(f"  blocked guard (agy) : PASS -> {g_blk.stdout.strip()}")

        # 5d. Working guard (send a short multi-step turn to Claude and check while working)
        client.send(t_claude, "Count slowly from 1 to 20, one number per line, then say DONE.")
        wait_for(
            "claude enters working",
            lambda: (client.get(t_claude).get("status") or {}).get("state") == "working",
            timeout=15.0,
            interval=0.2,
        )
        g_wrk = run_cli(session, "--idle-minutes", "0", "hibernate", t_claude, check=False)
        assert g_wrk.returncode != 0 and "state=working" in g_wrk.stdout, f"Working guard failed: {g_wrk.stdout}"
        print(f"  working guard       : PASS -> {g_wrk.stdout.strip()}")

        print("\n=== ALL REAL-AGENT E2E CHECKS PASSED ===")
        return 0
    finally:
        client.run(["server", "stop"], check=False, timeout=15.0)
        state_dir = Path.home() / ".local" / "state" / "herdr-core" / session
        shutil.rmtree(state_dir, ignore_errors=True)
        shutil.rmtree(workdir, ignore_errors=True)
        shutil.rmtree(untrusted_dir, ignore_errors=True)
        print(f"\nCleaned up isolated core '{session}' and temp directories.")


if __name__ == "__main__":
    raise SystemExit(run_e2e())
