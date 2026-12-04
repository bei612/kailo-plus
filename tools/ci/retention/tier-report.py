#!/usr/bin/env python3
"""Monthly storage tier report (OPS-03, CI-CD 手册「存储分层」): usage per tier against the caps in policy.json "tiers".

NVMe holds only latency-critical random-IO data, the 4T HDD capacity/sequential data, tmpfs only ephemeral data.
The report lists each declared path with its size and cap, the free space of each tier, the BuildKit cache against its
cap, the shmem (tmpfs) held in the Kailo slice, and flags: a path over its cap, a tier under its free-space floor,
and any directory under the NVMe watch roots that is not declared and exceeds `undeclared_bytes` (an uncapped cache);
`budgets` (OPS-05): measured memory/tmpfs/target peaks of CI parts and image builds against their limits (>= 30 % headroom).
`lanes`: the CI lane health the lane watchdog writes (tools/ci/service/lanes.py); a lane down or a stale file is flagged.
`capacity`: the NVMe capacity budget kailo-ci-capacity.timer writes (tools/ci/service/capacity.py): every raised
condition (reserve breached, budget over-committed, slack low, a store over its cap, a cap enforced above its budget,
watched deployment data over its cap) and a stale status are flagged.
Writes <report_dir>/<YYYY-MM>.json and prints a summary; exit status 1 when anything is flagged. Read-only.
"""
import argparse
import datetime
import json
import os
import subprocess
import sys

UNITS = {"K": 2**10, "M": 2**20, "G": 2**30, "T": 2**40}


def size_of(text):
    if text is None:
        return None
    text = str(text).strip().upper().rstrip("B")
    return int(float(text[:-1]) * UNITS[text[-1]]) if text[-1:] in UNITS else int(text)


def du(path):
    r = subprocess.run(["du", "-sx", "--block-size=1", path], capture_output=True, text=True)
    try:
        return int(r.stdout.split()[0])
    except (IndexError, ValueError):
        return None


def human(n):
    if n is None:
        return "?"
    if n < 0:
        return "-" + human(-n)
    for unit in ("T", "G", "M", "K"):
        if n >= UNITS[unit]:
            return f"{n / UNITS[unit]:.1f}{unit}"
    return str(n)


def build_cache_bytes():
    """Return private/reclaimable BuildKit records, excluding layers shared with images."""
    r = subprocess.run(["docker", "buildx", "du", "--verbose", "--format", "json"], capture_output=True, text=True)
    total = 0
    found = False
    for line in r.stdout.splitlines():
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        private = row.get("Private")
        if isinstance(private, bool) or private is None:
            private = row.get("private")
        if not isinstance(private, (int, float, str)) or isinstance(private, bool):
            continue
        try:
            value = size_of(str(private).replace("B", "") or "0")
        except (KeyError, TypeError, ValueError):
            continue
        total += value
        found = True
    return total if found else None


def shmem(group):
    try:
        with open(os.path.join(group, "memory.stat")) as source:
            return int(dict(line.split() for line in source).get("shmem", 0))
    except (OSError, ValueError):
        return None


def budgets(spec, flags):
    """Measured peaks against the limits they ran under (OPS-05): every limit keeps >= headroom (30 %) above the largest
    peak of the window. CI parts (kailo-macro check.sh, CHECK_PEAKS_LOG): check container anon+shmem per part kind
    (gen has its own limit), temporary PostgreSQL tmpfs and memory, target slot size; image builds (up.sh,
    KAILO_BUILD_PEAKS_LOG): the builder's anon+shmem per image."""
    if not spec:
        return None
    since = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=spec.get("window_days", 30))
    margin = 1 + float(spec.get("headroom", 0.3))

    def rows(path):
        out = []
        for line in open(path) if path and os.path.exists(path) else []:
            try:
                row = json.loads(line)
                at = datetime.datetime.fromisoformat(row["at"].replace("Z", "+00:00"))
            except (ValueError, KeyError):
                continue
            if at >= since:
                out.append(row)
        return out

    items = {}

    def take(name, peak, limit, source):
        if not peak:
            return
        item = items.setdefault(name, {"peak": 0, "limit": limit, "source": source, "samples": 0})
        item["samples"] += 1
        if peak > item["peak"]:
            item.update(peak=peak, source=source)
        item["limit"] = limit or item["limit"]  # the latest limit counts
    for row in rows(spec.get("ci_peaks")):
        limits, kind = row.get("limits") or {}, row.get("part", "").split(":")[0]
        src = f"{row.get('step')}/{row.get('part')} job {str(row.get('job'))[:8]}"
        take(f"check container ({'gen' if kind == 'gen' else 'checks'})", row.get("mem_anon_peak"),
             limits.get("check_memory"), src)
        take("PostgreSQL tmpfs", row.get("pg_shmem_peak"), limits.get("pg_tmpfs"), src)
        take("PostgreSQL memory", row.get("pg_mem_peak"), limits.get("pg_memory"), src)
        # A job's target grows past the between-jobs cap (slot_cap: what retention trims back to) while it runs (a verify
        # to ~90G); its peak is held against the slot's in-run limit (budgets.target_slot_limit, the ci-fs quota).
        take("target slot", row.get("target_bytes"), size_of(spec.get("target_slot_limit")) or limits.get("slot_cap"), src)
    for row in rows(spec.get("build_peaks")):
        take(f"builder: {row.get('service')}", row.get("builder_anon_peak") or row.get("builder_mem_peak"),
             row.get("builder_limit"), row.get("image", ""))
    for name, item in sorted(items.items()):
        item["required"] = int(item["peak"] * margin)
        if item["limit"] and item["limit"] < item["required"]:
            flags.append(f"budget: {name} limit {human(item['limit'])} < {margin:.1f} x peak {human(item['peak'])} "
                         f"({item['source']}); raise to >= {human(item['required'])}")
    return items


LANE_HEALTH = "/var/lib/kailo-ci/queue/lanes/health.json"


def lanes(path, flags, stale_after=300):
    """Lane health (lanes.py watchdog, every minute): flag lanes down and a file the watchdog stopped refreshing."""
    try:
        with open(path) as source:
            health = json.load(source)
    except (OSError, ValueError):
        flags.append(f"lanes: no lane health at {path} (kailo-ci-lane-watchdog.timer not installed?)")
        return None
    age = datetime.datetime.now(datetime.timezone.utc).timestamp() - float(health.get("at") or 0)
    if age > stale_after:
        flags.append(f"lanes: health {int(age)} s old (kailo-ci-lane-watchdog.timer stopped?)")
    for row in health.get("lanes") or []:
        if row.get("state") == "down":
            flags.append(f"lanes: {row['unit']} down: " + "; ".join(row.get("problems") or []))
    return {"at": health.get("at"), "down": health.get("down"), "rearms": health.get("rearms"),
            "states": {row["unit"]: row["state"] for row in health.get("lanes") or []}}


CAPACITY_STATUS = "/var/lib/kailo-ci/queue/capacity/status.json"


def capacity(path, flags, stale_after=1800):
    """The NVMe capacity budget (capacity.py run, every 5 minutes): its raised conditions, and a status the timer
    stopped refreshing."""
    try:
        with open(path) as source:
            status = json.load(source)
    except (OSError, ValueError):
        flags.append(f"capacity: no budget status at {path} (kailo-ci-capacity.timer not installed?)")
        return None
    age = datetime.datetime.now(datetime.timezone.utc).timestamp() - float(status.get("at") or 0)
    if age > stale_after:
        flags.append(f"capacity: status {int(age)} s old (kailo-ci-capacity.timer stopped?)")
    for problem in status.get("problems") or []:
        flags.append(f"capacity: {problem['condition']}: {problem['detail']}")
    b = status.get("budget") or {}
    return {"at": status.get("at"), "enforce": status.get("enforce"),
            **{k: b.get(k) for k in ("total", "free", "live_reserve", "ci_headroom", "job_allowance", "floor", "slack",
                                     "ci_used", "ci_caps", "other_used")},
            "stores": {n: {k: r.get(k) for k in ("used", "effective_cap", "headroom")}
                       for n, r in (b.get("stores") or {}).items()},
            "watch": {n: {k: r.get(k) for k in ("used", "cap")} for n, r in (status.get("watch") or {}).items()}}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--policy", default=os.path.join(os.path.dirname(os.path.realpath(__file__)), "policy.json"))
    args = parser.parse_args()
    tiers = json.load(open(args.policy))["tiers"]
    flags, report = [], {"at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"), "tiers": {}}
    for name, tier in tiers["disks"].items():
        st = os.statvfs(tier["mount"])
        total, free = st.f_blocks * st.f_frsize, st.f_bavail * st.f_frsize
        entry = {"mount": tier["mount"], "total": total, "free": free, "paths": []}
        if free * 100 < total * tier.get("min_free_pct", 0):
            flags.append(f"{name}: free {human(free)} under {tier['min_free_pct']}% of {human(total)}")
        if tier.get("min_free") and free < size_of(tier["min_free"]):
            flags.append(f"{name}: free {human(free)} under {tier['min_free']}")
        declared = set()
        for item in tier.get("paths", []):
            declared.add(os.path.realpath(item["path"]))
            used = du(item["path"]) if os.path.exists(item["path"]) else None
            cap = size_of(item.get("cap"))
            entry["paths"].append({"path": item["path"], "bytes": used, "cap": cap, "role": item.get("role", "")})
            if cap is not None and used is not None and used > cap:
                flags.append(f"{name}: {item['path']} {human(used)} over cap {human(cap)}")
        for root in tier.get("watch_roots", []):
            for child in sorted(os.listdir(root)) if os.path.isdir(root) else []:
                path = os.path.join(root, child)
                real = os.path.realpath(path)
                if real in declared or any(real.startswith(d + os.sep) or d.startswith(real + os.sep) for d in declared):
                    continue
                if os.path.ismount(path) or not os.path.isdir(path):
                    continue
                used = du(path)
                if used is not None and used > size_of(tiers.get("undeclared_bytes", "5G")):
                    flags.append(f"{name}: undeclared {path} {human(used)} (uncapped)")
                    entry["paths"].append({"path": path, "bytes": used, "cap": None, "role": "undeclared"})
        report["tiers"][name] = entry
    cache, cache_cap = build_cache_bytes(), size_of(tiers.get("build_cache_cap"))
    report["build_cache"] = {"bytes": cache, "cap": cache_cap}
    if cache is not None and cache_cap is not None and cache > cache_cap:
        flags.append(f"BuildKit cache {human(cache)} over cap {human(cache_cap)}")
    report["tmpfs_shmem"] = {g: shmem(g) for g in tiers.get("tmpfs_groups", [])}
    report["budgets"] = budgets(tiers.get("budgets"), flags)
    report["lanes"] = lanes(tiers.get("lane_health", LANE_HEALTH), flags)
    report["capacity"] = capacity(tiers.get("capacity_status", CAPACITY_STATUS), flags)
    report["flags"] = flags
    os.makedirs(tiers["report_dir"], exist_ok=True)
    out = os.path.join(tiers["report_dir"], f"{report['at'][:7]}.json")
    with open(out + ".tmp", "w") as sink:
        json.dump(report, sink, indent=1)
    os.replace(out + ".tmp", out)
    for name, entry in report["tiers"].items():
        print(f"{name} ({entry['mount']}): free {human(entry['free'])} of {human(entry['total'])}")
        for p in entry["paths"]:
            print(f"  {human(p['bytes']):>7} / {human(p['cap']) if p['cap'] else '-':>7}  {p['path']}  {p['role']}")
    print(f"BuildKit cache {human(cache)} / {human(cache_cap)}; tmpfs (shmem) " +
          ", ".join(f"{g}: {human(v)}" for g, v in report["tmpfs_shmem"].items()))
    for name, item in sorted((report["budgets"] or {}).items()):
        print(f"budget {name}: peak {human(item['peak'])} ({item['samples']} runs), limit {human(item['limit'])}, "
              f"needed {human(item['required'])}")
    if report["lanes"]:
        print("lanes: " + ", ".join(f"{u} {st}" for u, st in sorted(report["lanes"]["states"].items())) +
              f"; re-armed {report['lanes']['rearms'] or {}}")
    c = report["capacity"]
    if c and c.get("total"):
        print(f"capacity: free {human(c['free'])}, floor {human(c['floor'])} (reserve {human(c['live_reserve'])} + CI "
              f"headroom {human(c['ci_headroom'])} + allowance {human(c['job_allowance'])}), slack {human(c['slack'])}; "
              f"CI {human(c['ci_used'])} of caps {human(c['ci_caps'])}, other {human(c['other_used'])}"
              + ("" if c.get("enforce") else " [report only]"))
    print("flags: " + ("; ".join(flags) if flags else "none") + f"\nreport: {out}")
    return 1 if flags else 0


if __name__ == "__main__":
    sys.exit(main())
