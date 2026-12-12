"""Recurring prompts in one managed OpenCode conversation."""

from __future__ import annotations

import argparse
import math
import os
import re
import sys
import threading
import time
import uuid


class PromptLoop:
    def __init__(self, submit, busy):
        self._submit = submit
        self._busy = busy
        self._lock = threading.RLock()
        self._timer = None
        self._next = 0.0
        self._interval = 0.0
        self._message = ""
        self._last = ""

    def _schedule(self):
        self._next = time.monotonic() + self._interval
        self._timer = threading.Timer(self._interval, self._tick)
        self._timer.daemon = True
        self._timer.start()

    def _tick(self):
        with self._lock:
            if self._timer is not threading.current_thread():
                return  # A pause or replacement won while this timer was waiting.
            try:
                if self._busy():
                    self._last = "skipped while busy"
                else:
                    self._last = self._submit(self._message, str(uuid.uuid4()))["status"]
            except (KeyError, OSError, ValueError):
                self._last = "could not check or deliver"
            self._schedule()

    def stop(self):
        with self._lock:
            if self._timer:
                self._timer.cancel()
                self._timer = None

    def command(self, action, interval=None, message=None):
        with self._lock:
            if action == "start":
                if (
                    not isinstance(interval, (int, float))
                    or isinstance(interval, bool)
                    or not math.isfinite(interval)
                    or not 1 <= interval <= 604800
                    or not isinstance(message, str)
                    or not message.strip()
                ):
                    raise ValueError("Use an interval of 1s–7d and a nonempty prompt.")
                self.stop()
                self._interval = interval
                self._message = message
                self._last = ""
                self._schedule()
            elif action == "stop":
                self.stop()
            elif action != "status":
                raise ValueError("Unknown loop action.")
            return {
                "active": self._timer is not None,
                "interval_seconds": self._interval,
                "next_in_seconds": max(0, math.ceil(self._next - time.monotonic()))
                if self._timer
                else None,
                "last_tick": self._last,
            }


def interval_seconds(value):
    match = re.fullmatch(r"([1-9][0-9]{0,5})([smhd])", value)
    if not match:
        raise argparse.ArgumentTypeError("Use an interval like 30s, 5m, or 2h.")
    return int(match[1]) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[match[2]]


def main(argv):
    from .harnesses.messaging_opencode import loop_command, supports_loop
    from .messaging.cli import reachable
    from .messaging.store import receivers, resolve

    parser = argparse.ArgumentParser(
        prog="ses loop", description="Repeat a prompt in a managed OpenCode session."
    )
    actions = parser.add_subparsers(dest="action", required=True)
    start = actions.add_parser("start", help="schedule a recurring prompt")
    start.add_argument("interval", type=interval_seconds)
    start.add_argument("--message", required=True)
    status = actions.add_parser("status", help="show the next prompt and last tick")
    stop = actions.add_parser("stop", help="stop the recurring prompt")
    for command in (start, status, stop):
        command.add_argument("--session", help="target OpenCode session or project handle")
    args = parser.parse_args(argv)
    target = args.session or os.environ.get("OPENCODE_SESSION_ID")
    if not target:
        parser.error("Select an OpenCode session with --session.")
    try:
        exact = [
            row for row in receivers() if supports_loop(row) and row.get("session_id") == target
        ]
        receiver = resolve(target, exact or [row for row in reachable() if supports_loop(row)])
        state = loop_command(
            receiver, args.action, getattr(args, "interval", None), getattr(args, "message", None)
        )
        if "reason" in state:
            raise ValueError(state["reason"])
        if state["active"]:
            print(
                f"Loop runs every {state['interval_seconds']}s. Next prompt in {state['next_in_seconds']}s."
            )
            if state["last_tick"]:
                print(f"Last tick was {state['last_tick']}.")
        else:
            print("No loop is running in this session.")
        return 0
    except (OSError, ValueError) as error:
        print(f"ses loop: {error}", file=sys.stderr)
        return 2
