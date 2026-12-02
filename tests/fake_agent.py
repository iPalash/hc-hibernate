#!/usr/bin/env python3
"""Tiny fake coding agent for fast isolated hc-hibernate tests."""

from __future__ import annotations

import argparse
import json
import signal
import sys
import time
from pathlib import Path


def osc7501(state: str, kind: str | None = None) -> None:
    payload = f"state={state}:app=fake-agent"
    if kind:
        payload += f":kind={kind}"
    sys.stdout.write(f"\x1b]7501;{payload}\x1b\\")
    sys.stdout.flush()


def osc_title(title: str) -> None:
    sys.stdout.write(f"\x1b]2;{title}\x07")
    sys.stdout.flush()


def load_history(state_file: Path) -> list[str]:
    if state_file.is_file():
        return json.loads(state_file.read_text(encoding="utf-8"))
    return []


def save_history(state_file: Path, history: list[str]) -> None:
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps(history), encoding="utf-8")


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--session-id", required=True)
    p.add_argument("--state-dir", required=True)
    p.add_argument("--resume", default=None)
    p.add_argument("--message", default=None)
    p.add_argument("--mode", default="idle", choices=["idle", "done", "working", "blocked"])
    p.add_argument("--ignore-exit", action="store_true")
    p.add_argument("--flag-test", default=None)
    args = p.parse_args()

    sid = args.resume or args.session_id
    state_file = Path(args.state_dir) / f"{sid}.json"
    history = load_history(state_file)

    osc_title(f"fake:{sid}")

    def handle_term(_signum, _frame):
        sys.exit(0)

    signal.signal(signal.SIGTERM, handle_term)

    if args.resume:
        sys.stdout.write(f"RESUMED session={sid} flag={args.flag_test} history={history}\n")
        sys.stdout.flush()

    if args.message:
        osc7501("working")
        time.sleep(0.1)
        history.append(args.message)
        save_history(state_file, history)
        sys.stdout.write(f"ECHO:{args.message}\n")
        osc7501("done")
    elif args.mode == "working":
        osc7501("working")
        sys.stdout.write("WORKING...\n")
        sys.stdout.flush()
        while True:
            time.sleep(1)
    elif args.mode == "blocked":
        osc7501("blocked", kind="permission")
        sys.stdout.write("BLOCKED: Allow tool? [y/n]\n")
        sys.stdout.flush()
        while True:
            time.sleep(1)
    else:
        osc7501(args.mode)

    while True:
        sys.stdout.write("PROMPT> ")
        sys.stdout.flush()
        try:
            line = sys.stdin.readline()
        except KeyboardInterrupt:
            break
        if not line:
            break
        text = line.strip()
        if not text:
            continue
        if text == "/exit":
            if args.ignore_exit:
                sys.stdout.write("IGNORING /exit\n")
                sys.stdout.flush()
                continue
            return 0
        osc7501("working")
        time.sleep(0.05)
        history.append(text)
        save_history(state_file, history)
        sys.stdout.write(f"ECHO:{text}\n")
        sys.stdout.flush()
        osc7501("done")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
