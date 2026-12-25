#!/usr/bin/env python3
"""Summarise the perf/ lines of a Precursor serial log.

usage: perf-summary.py LOG [LOG ...]

PDDB work is attributed to a send by its place in the log, so work done for the
receiving side during a send is counted too.
"""
import re
import sys
from collections import defaultdict
from statistics import median

PAIR = re.compile(r"(\w+)=(\d+)/(\d+)")
NUM = re.compile(r"(\w+)=(\d+)(?![\d/])")
PHASES = ("small", "dict", "basis", "pt")
FLASH = ("erase", "prog")


def parse(lines):
    ops, sends, allocs, calib = [], [], [], []
    cur = None
    for line in lines:
        if "perf/pddb: op=" in line:
            body = line.split("perf/pddb: ", 1)[1]
            op = {"op": body.split()[0][3:], "bytes": 0, "ms": 0}
            op.update({k: int(v) for k, v in NUM.findall(body)})
            op.update({k: (int(c), int(ms)) for k, c, ms in PAIR.findall(body)})
            ops.append(op)
            if cur is not None:
                cur["ops"].append(op)
        elif "perf/cold-send: START" in line:
            cur = {"ops": [], "puts": 0}
        elif cur is not None and "PddbBackend::put " in line:
            cur["puts"] += 1
        elif cur is not None and "perf/send: batch_scope_commit" in line:
            cur.update({k: int(v) for k, v in NUM.findall(line.split("perf/send: ", 1)[1])})
        elif cur is not None and "perf/send: manager.send_message returned" in line:
            cur["pipeline_ms"] = int(re.search(r"pipeline_ms=(\d+)", line).group(1))
        elif "perf/cold-send: END" in line and cur is not None:
            cur["total_ms"] = int(re.search(r"handle_send_total_ms=(\d+)", line).group(1))
            sends.append(cur)
            cur = None
        elif "perf/alloc: calibrate" in line:
            calib.append(line.split("perf/alloc: ", 1)[1].strip())
        elif "perf/alloc: at=" in line:
            body = line.split("perf/alloc: ", 1)[1].strip()
            allocs.append((body.split()[0][3:], {k: int(v) for k, v in NUM.findall(body)}))
    return ops, sends, allocs, calib


def pair(op, name):
    return op.get(name, (0, 0))


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    lines = []
    for name in sys.argv[1:]:
        with open(name, errors="replace") as f:
            lines += f.readlines()
    ops, sends, allocs, calib = parse(lines)

    print(f"{len(ops)} PDDB operations logged, {len(sends)} completed sends\n")
    by_op = defaultdict(list)
    for op in ops:
        by_op[op["op"]].append(op)
    print(f"{'operation':<16}{'n':>5}{'median ms':>11}{'total ms':>10}{'flash ms':>10}{'erases':>8}{'progs':>7}{'KiB':>7}")
    for name, group in sorted(by_op.items(), key=lambda kv: -sum(o["ms"] for o in kv[1])):
        flash = sum(pair(o, f)[1] for o in group for f in FLASH)
        print(f"{name:<16}{len(group):>5}{median(o['ms'] for o in group):>11.0f}{sum(o['ms'] for o in group):>10}"
              f"{flash:>10}{sum(pair(o, 'erase')[0] for o in group):>8}{sum(pair(o, 'prog')[0] for o in group):>7}"
              f"{sum(o['bytes'] for o in group) // 1024:>7}")

    for title, names in (("phase of a sync (with encryption)", PHASES),
                         ("FLASH region", ("f_data", "f_pt", "f_fscb")),
                         ("kind of FLASH write", FLASH)):
        print(f"\n{title:<36}{'count':>7}{'total ms':>10}{'ms each':>9}")
        for n in names:
            count, ms = sum(pair(o, n)[0] for o in ops), sum(pair(o, n)[1] for o in ops)
            print(f"  {n:<34}{count:>7}{ms:>10}{ms / count if count else 0:>9.1f}")

    if sends:
        print(f"\n{'send':>4}{'total ms':>10}{'pipeline':>10}{'commit':>8}{'PDDB ms':>9}{'flash ms':>10}{'puts':>6}{'erases':>8}")
        rows = []
        for i, s in enumerate(sends, 1):
            row = (s["total_ms"], s.get("pipeline_ms", 0), s.get("commit_ms", 0), sum(o["ms"] for o in s["ops"]),
                   sum(pair(o, f)[1] for o in s["ops"] for f in FLASH), s["puts"],
                   sum(pair(o, "erase")[0] for o in s["ops"]))
            rows.append(row)
            print("{:>4}{:>10}{:>10}{:>8}{:>9}{:>10}{:>6}{:>8}".format(i, *row))
        print("{:>4}{:>10.0f}{:>10.0f}{:>8.0f}{:>9.0f}{:>10.0f}{:>6.0f}{:>8.0f}".format(
            "med", *(median(c) for c in zip(*rows))))

    if calib or allocs:
        print()
    for line in calib:
        print(line)
    by_label = defaultdict(list)
    for label, values in allocs:
        by_label[label].append(values)
    for label, group in by_label.items():
        print(f"heap, {label} (median of {len(group)}): " + ", ".join(
            f"{k}={median(g.get(k, 0) for g in group):.0f}"
            for k in ("allocs", "frees", "reallocs", "bytes", "live", "peak")))


if __name__ == "__main__":
    main()
