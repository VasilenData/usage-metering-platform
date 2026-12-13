"""Measure how fast this PostgreSQL server accepts new connections versus reused ones.

Usage: python connection_rate.py POSTGRES_URL OUTPUT.json
Diagnosis aid for docs/CAPACITY.md; not part of the API.
"""

import json
import sys
import threading
import time

import psycopg

SECONDS = 6


def _rate(url, threads, reuse):
    done = [0] * threads
    stop = time.monotonic() + SECONDS

    def work(slot):
        if reuse:
            with psycopg.connect(url) as conn:
                while time.monotonic() < stop:
                    conn.execute("SELECT 1")
                    done[slot] += 1
        else:
            while time.monotonic() < stop:
                with psycopg.connect(url) as conn:
                    conn.execute("SELECT 1")
                done[slot] += 1

    workers = [threading.Thread(target=work, args=(i,)) for i in range(threads)]
    started = time.monotonic()
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    return sum(done) / (time.monotonic() - started)


def main():
    url, output = sys.argv[1], sys.argv[2]
    report = {
        "seconds_per_measurement": SECONDS,
        "new_connection_per_query_per_second": {str(n): round(_rate(url, n, False), 1) for n in (1, 8, 32)},
        "reused_connection_queries_per_second": {"8": round(_rate(url, 8, True), 1)},
    }
    with open(output, "x", encoding="utf-8") as handle:
        json.dump(report, handle, indent=2)
        handle.write("\n")
    print(json.dumps(report))


if __name__ == "__main__":
    main()
