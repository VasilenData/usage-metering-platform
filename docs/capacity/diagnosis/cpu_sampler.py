"""Sample CPU use of API workers, PostgreSQL and the load client during one load step.

Usage: python cpu_sampler.py SAMPLE_SECONDS DELAY_SECONDS
Waits for the API workers to start, sleeps DELAY_SECONDS, then reports the percent
of one core each process group used over SAMPLE_SECONDS. Only processes alive at
both samples are counted, so short-lived backends are missed. Linux only.
"""

import json
import os
import sys
import time

TICKS = os.sysconf("SC_CLK_TCK")


def _kind(command):
    if "verify_capacity" in command:
        return "client"
    if "--serve" in command:
        return "worker"
    if command.startswith("postgres"):
        return "postgres"
    return None


def processes():
    found = {}
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as handle:
                command = handle.read().replace(b"\0", b" ").decode()
            with open(f"/proc/{pid}/stat", encoding="utf-8") as handle:
                fields = handle.read().rsplit(")", 1)[1].split()
        except OSError:
            continue
        kind = _kind(command)
        if kind:
            found[pid] = (kind, int(fields[11]) + int(fields[12]))
    return found


def main():
    duration, delay = float(sys.argv[1]), float(sys.argv[2])
    while not any(kind == "worker" for kind, _ in processes().values()):
        time.sleep(0.2)
    time.sleep(delay)
    before, started = processes(), time.monotonic()
    time.sleep(duration)
    after, elapsed = processes(), time.monotonic() - started
    usage = {}
    for pid, (kind, ticks) in after.items():
        if pid in before:
            usage.setdefault(kind, []).append(round((ticks - before[pid][1]) / TICKS / elapsed * 100, 1))
    report = {
        kind: {
            "processes": len(values),
            "busiest_pct_of_one_core": max(values),
            "total_pct_of_one_core": round(sum(values), 1),
        }
        for kind, values in usage.items()
    }
    print(json.dumps(report))


if __name__ == "__main__":
    main()
