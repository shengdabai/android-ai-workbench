#!/usr/bin/env python3
"""Run one desk-owned worker and stop its process group when the owner is gone.

Usage: worker_lifetime.py [--grace SECONDS] LIFELINE_FD -- COMMAND [ARG...]

The owner (desk.py) keeps the only write end of a pipe and passes just the read
end here.  Nothing is ever written, so EOF means the owner's copy is closed,
which the kernel guarantees when the owner dies, including by SIGKILL.

This process must be started as its own process-group leader
(start_new_session=True).  The payload stays in that group, so every signal it
sends to its group reaches only itself and the payload's descendants.

* Owner gone: SIGINT the payload, wait up to the grace period, then SIGKILL the
  whole group (including this process) to remove stragglers.
* SIGINT broadcast by the owner (killpg): the payload received it directly;
  wait up to the grace period, then SIGKILL the group.
* SIGTERM, or any stop request that arrives before the payload exists: pass a
  single SIGINT to the payload, then apply the same bound.
* Payload exits: sweep its remaining descendants while the guard still owns
  the group. The guard logs an unexpected payload status before the sweep.
"""

import os
import select
import signal
import subprocess
import sys
import time

GRACE_SECONDS = 10
POLL_SECONDS = 0.2
USAGE = "用法: worker_lifetime.py [--grace SECONDS] LIFELINE_FD -- COMMAND [ARG...]"


def parse(argv):
    args = list(argv)
    grace = GRACE_SECONDS
    if args[:1] == ["--grace"]:
        grace = float(args[1])
        args = args[2:]
    if len(args) < 3 or args[1] != "--" or grace < 0:
        raise ValueError("bad arguments")
    return int(args[0]), grace, args[2:]


def owner_alive(fd, timeout=0.0):
    """Return False once the owner's write end is closed (EOF)."""
    readable, _, _ = select.select([fd], [], [], timeout)
    if not readable:
        return True
    try:
        return bool(os.read(fd, 64))
    except OSError:
        return False


def kill_own_group():
    # Only valid because main() verified this process leads its own group.
    os.killpg(os.getpgrp(), signal.SIGKILL)


def main(argv):
    try:
        fd, grace, command = parse(argv)
        # The payload must never hold the lifeline (close_fds also closes it).
        os.set_inheritable(fd, False)
    except (ValueError, IndexError, OSError):
        print(USAGE, file=sys.stderr)
        return 2
    if os.getpgrp() != os.getpid():
        print("worker_lifetime: 必须作为独立进程组的组长启动。", file=sys.stderr)
        return 2

    spawned = False
    requests = []  # (signum, payload_existed_when_signalled)

    def request_stop(signum, _frame):
        requests.append((signum, spawned))

    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, request_stop)

    if requests:
        return 128 + requests[0][0]
    if not owner_alive(fd):
        return 1

    try:
        child = subprocess.Popen(command)
    except OSError as exc:
        print(f"worker_lifetime: 无法启动工作进程：{exc}", file=sys.stderr)
        return 127
    spawned = True

    owner = True
    deadline = None
    while (status := child.poll()) is None:
        if deadline is None and (requests or not owner):
            deadline = time.monotonic() + grace
            # A group SIGINT that arrived after the payload existed already
            # reached it; avoid a second SIGINT that could cut its cleanup short.
            broadcast = any(signum == signal.SIGINT and existed for signum, existed in requests)
            if not broadcast:
                child.send_signal(signal.SIGINT)
        elif deadline is not None and time.monotonic() >= deadline:
            kill_own_group()
        if owner:
            owner = owner_alive(fd, POLL_SECONDS)
        else:
            time.sleep(POLL_SECONDS)

    if not requests and owner and owner_alive(fd):
        print(f"Android 工作台 {command[-1]} 工作进程已退出（状态 {status}）。", file=sys.stderr, flush=True)
    # The payload can exit before its subprocesses. Sweep now, while our live
    # group leader prevents the group identifier from being reused.
    kill_own_group()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
