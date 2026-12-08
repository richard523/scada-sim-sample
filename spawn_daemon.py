#!/usr/bin/env python3
"""
Double-fork daemonizer: run a command detached from this shell's process
group/session so it survives the parent shell exiting.

Usage: spawn_daemon.py LOGFILE PIDFILE CMD [ARGS...]

Classic daemon pattern:
  fork 1 -> parent exits (child re-parented), child calls setsid()
  fork 2 -> child exits; grandchild can never re-acquire a controlling tty
  redirect stdio to LOGFILE, write PIDFILE, exec CMD
"""
import os
import sys


def main():
    if len(sys.argv) < 4:
        sys.exit("usage: spawn_daemon.py LOGFILE PIDFILE CMD [ARGS...]")
    logfile, pidfile, cmd = sys.argv[1], sys.argv[2], sys.argv[3:]

    pid = os.fork()
    if pid > 0:
        sys.exit(0)
    os.setsid()

    pid = os.fork()
    if pid > 0:
        sys.exit(0)

    sys.stdout.flush()
    sys.stderr.flush()
    devnull = os.open(os.devnull, os.O_RDONLY)
    logfd = os.open(logfile, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    os.dup2(devnull, 0)
    os.dup2(logfd, 1)
    os.dup2(logfd, 2)
    os.close(devnull)
    os.close(logfd)

    with open(pidfile, "w") as f:
        f.write(str(os.getpid()))

    os.execvp(cmd[0], cmd)


if __name__ == "__main__":
    main()
