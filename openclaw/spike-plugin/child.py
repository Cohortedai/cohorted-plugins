"""Throwaway spike child for the OpenClaw round 2 checks. Not for release.

Standard library only. Python 3.9 syntax.
  python3 -B child.py once <seconds>   S23: print S23-LINE after the delay, then wait for stdin EOF.
  python3 -B child.py tick <log>       S17: print a tick every 2 s; log its exit to <log>.
Any other argument form exits 2 with no output.
"""

import os
import signal
import sys
import threading

ONCE_MIN = 1
ONCE_MAX = 300


def append_log(path, text):
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(text + "\n")


def run_once(seconds):
    import time

    time.sleep(seconds)
    sys.stdout.write("S23-LINE\n")
    sys.stdout.flush()
    try:
        sys.stdin.read()  # returns at EOF, when the parent closes stdin
    except Exception:
        pass
    return 0


def run_tick(log_path):
    stop_event = threading.Event()

    def watch_stdin():
        try:
            sys.stdin.read()
        except Exception:
            pass
        stop_event.set()

    def on_sigterm(_signum, _frame):
        append_log(log_path, "child-exit sigterm " + str(os.getpid()))
        os._exit(0)

    signal.signal(signal.SIGTERM, on_sigterm)
    threading.Thread(target=watch_stdin, daemon=True).start()
    tick = 0
    while not stop_event.is_set():
        tick += 1
        try:
            sys.stdout.write("tick " + str(tick) + "\n")
            sys.stdout.flush()
        except (BrokenPipeError, OSError):
            break
        stop_event.wait(2)
    append_log(log_path, "child-exit eof " + str(os.getpid()))
    return 0


def main(argv):
    if len(argv) != 3:
        return 2
    mode, arg = argv[1], argv[2]
    if mode == "once":
        if not (arg.isdigit() and arg.isascii()):
            return 2
        seconds = int(arg)
        if seconds < ONCE_MIN or seconds > ONCE_MAX:
            return 2
        return run_once(seconds)
    if mode == "tick":
        return run_tick(arg)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
