#!/usr/bin/env python3
"""NVMe capacity budget of the CI node (CI-CD 手册「NVMe 容量预算」, incidents 2026-11-28: the NVMe filled twice).

The system NVMe (475G) holds the live deployment (Postgres, Kafka, ClickHouse, ... in the Kailo dockerd), other
projects, and the CI's hot data. The CI's NVMe stores each have a cap; a store can grow to its cap at any moment
(a loop file fills up, BuildKit grows before its GC runs, a target slot rebuilds). The budget keeps one invariant:

    free >= live_reserve + sum over the CI stores of max(0, enforced cap - used) + job_allowance

i.e. even if every CI store grew to its cap right now, the deployment still has `live_reserve` free. The envguard NVMe
admission floor is the right-hand side (envguard.disk_floors), not a flat percentage of the disk. CI growth inside the
stores lowers `free` and the headroom by the same amount, so a job admitted under the floor can never push the disk
below the reserve; only non-CI growth (the deployment's volumes, images, other projects) can, and that is what the
reserve absorbs and the alerts below report. Deleting CI cache contents therefore does not satisfy the floor (it frees
as much as it adds to the headroom); lowering caps, removing superseded images or non-CI data does.

Configuration (config.json `capacity`; absent: envguard keeps the legacy floor max(min_job_free_bytes, total x
admission.min_free_percent), the timer still reports):
  enforce        true: envguard admits by the budget floor; false: report only (rollout before the ci-fs migration)
  disk           mount of the NVMe ("/")
  live_reserve   free space the CI never uses (40G)
  job_allowance  CI writes outside the measured stores (check images in the daemon, BuildKit overshoot before its GC)
  warn_slack     slack (free - floor) below which the timer warns
  stores         {name: {path | paths, kind: loop | dir, cap, role}}: loop = a loop-mounted image file, its size is the
                 hard cap and its allocated blocks the use (instant); dir = du of the paths (as root, by the timer)
  builders       {store name: buildx builder}: the timer reads the builder's GC cap (docker_config: the client
                 configuration with the builder instance); above the store cap it counts
  watch          {name: {path, cap}}: deployment data reported (and flagged above cap), not budgeted against the CI
  status, alerts, metrics_dir, measure_every, max_age: see below

Commands:
  capacity.py run [--config C]       (root, kailo-ci-capacity.timer) measure, write the status file, the Prometheus
                                     textfile and the alert events; exit 3 while the reserve is breached or the budget is
                                     over-committed (a finding; a crash is 1)
  capacity.py status [--config C]    print the stored status (readers: kailo-ci status, tier-report)
  capacity.py render --ci DIR        print the timer units (install.sh writes them)
Standard library only.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time

GIB = 1 << 30
UNITS = {"k": 1 << 10, "m": 1 << 20, "g": 1 << 30, "t": 1 << 40}
FINDING = 3
UNIT = "kailo-ci-capacity"
EVERY = 300                       # seconds between timer runs
ALERT_KEEP = 500
DEFAULTS = {
    "enforce": False,
    "disk": "/",
    "live_reserve": "40G",
    "job_allowance": "10G",
    "warn_slack": "10G",
    "measure_every": 900,         # du of the dir stores at most this often (the loop store is measured every run)
    "max_age": 3600,              # envguard trusts a dir store's measurement this long; older counts as empty (full cap)
    "status": "/var/lib/kailo-ci/queue/capacity/status.json",
    "alerts": "/var/lib/kailo-ci/queue/capacity/alerts.jsonl",
    "metrics_dir": "/volumes/kailo/deploy/kailo/status/metrics",
    "docker_config": "/var/lib/kailo-ci/docker-config",   # buildx instances of the CI (kailo-builder)
}


def size(value, default=None):
    """'24g' / '1.5G' / '40GiB' / 25769803776 -> bytes (binary units, as the rest of the CI configuration)."""
    if value is None or value == "":
        return default
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip().lower().replace("ib", "").rstrip("b")
    if text and text[-1] in UNITS:
        return int(float(text[:-1]) * UNITS[text[-1]])
    return int(float(text))


def human(n):
    if n is None:
        return "?"
    return f"{'-' if n < 0 else ''}{abs(n) / GIB:.1f}G"


def spec_of(cfg):
    """The capacity section with defaults, or None when the configuration has none."""
    section = cfg.get("capacity")
    if not section:
        return None
    return {**DEFAULTS, **section}


def store_paths(store):
    return list(store.get("paths") or ([store["path"]] if store.get("path") else []))


# -- measurements ----------------------------------------------------------------------------------------------------
def loop_usage(path):
    """(allocated bytes, apparent size) of a loop image file: the size is the most it can ever hold on the host disk."""
    st = os.stat(path)
    return st.st_blocks * 512, st.st_size


def du(paths):
    """Allocated bytes of the paths (one file system each, -x), None when one cannot be read."""
    total = 0
    for path in paths:
        if not os.path.exists(path):
            continue
        r = subprocess.run(["du", "-sx", "--block-size=1", path], capture_output=True, text=True)
        try:
            total += int(r.stdout.split()[0])
        except (IndexError, ValueError):
            return None
        if r.returncode != 0:  # some directory was unreadable: the figure is a lower bound, not a measurement
            return None
    return total


BYTES = {"b": 1, "kb": 10**3, "mb": 10**6, "gb": 10**9, "tb": 10**12,
         "kib": 1 << 10, "mib": 1 << 20, "gib": 1 << 30, "tib": 1 << 40}


def gc_cap(builder, run=subprocess.run, docker_config=None):
    """The largest maxUsedSpace of a buildx builder's GC rules (buildx inspect), None when unknown. BuildKit compares
    every rule with the size of all its records, so the largest is what the cache can reach before GC deletes.
    `docker_config`: the client configuration holding the builder instance (the CI's, not root's)."""
    env = dict(os.environ, **({"DOCKER_CONFIG": docker_config} if docker_config else {}))
    try:
        r = run(["docker", "buildx", "inspect", builder], capture_output=True, text=True, timeout=60, env=env)
    except (OSError, subprocess.SubprocessError):
        return None
    caps = []
    for m in re.finditer(r"Max Used Space:\s*([0-9.]+)\s*([KMGT]i?B|B)", r.stdout or ""):
        caps.append(int(float(m.group(1)) * BYTES[m.group(2).lower()]))
    return max(caps) if caps else None


def measure(spec, previous=None, now=None, du=du, gc_cap=gc_cap):
    """{store: {used, enforced_cap, measured_at, error}} for every store; dir stores re-measured when older than
    measure_every (else carried over from `previous`)."""
    now = now or time.time()
    previous = previous or {}
    out = {}
    for name, store in (spec.get("stores") or {}).items():
        kind = store.get("kind", "dir")
        old = previous.get(name) or {}
        item = {"kind": kind}
        if kind == "loop":
            try:
                item["used"], item["enforced_cap"] = loop_usage(store_paths(store)[0])
                item["measured_at"] = now
            except (OSError, IndexError) as error:
                item["error"] = str(error)
        elif old.get("used") is not None and now - float(old.get("measured_at") or 0) < float(spec["measure_every"]):
            item.update({k: old.get(k) for k in ("used", "measured_at", "enforced_cap")})
        else:
            used = du(store_paths(store))
            if used is None:
                item["error"] = "du failed (unreadable path; run as root)"
            else:
                item.update(used=used, measured_at=now)
        builder = (spec.get("builders") or {}).get(name)
        if builder and kind != "loop":
            cap = gc_cap(builder, docker_config=spec.get("docker_config"))
            if cap is not None:
                item["enforced_cap"] = cap
        out[name] = item
    return out


# -- the budget ------------------------------------------------------------------------------------------------------
def evaluate(spec, total, free, measured, now=None):
    """The budget for a disk of `total` bytes with `free` available, given the stores' measurements. Pure."""
    now = now or time.time()
    reserve, allowance = size(spec["live_reserve"], 0), size(spec.get("job_allowance"), 0)
    rows, headroom, ci_used, problems = {}, 0, 0, []
    for name, store in (spec.get("stores") or {}).items():
        cap = size(store.get("cap"))
        m = measured.get(name) or {}
        enforced = m.get("enforced_cap")
        if store.get("kind") == "loop":
            # The image file's size is the hard cap whatever the configuration says.
            effective = enforced if enforced is not None else cap
        else:
            effective = max(cap or 0, enforced or 0)
        fresh = m.get("used") is not None and (store.get("kind") == "loop" or
                                               now - float(m.get("measured_at") or 0) <= float(spec["max_age"]))
        # Unknown use counts as empty: the store may grow by its whole cap (conservative).
        used = m.get("used") if fresh else 0
        room = max(0, (effective or 0) - used)
        headroom += room
        ci_used += used
        row = dict(cap=cap, enforced_cap=enforced, effective_cap=effective, used=used, headroom=room, fresh=fresh,
                   role=store.get("role", ""))
        if not fresh:
            row["note"] = m.get("error") or "no recent measurement: counted as empty"
        if enforced is not None and cap is not None and enforced > cap:
            problems.append(("budget-mismatch:" + name,
                             f"{name} is enforced at {human(enforced)}, above its budget {human(cap)} "
                             + ("(loop image larger than budgeted: migrate ci-fs)" if store.get("kind") == "loop"
                                else "(the builder's GC cap is above the store cap: rebuild it with buildkitd.toml)")))
        if fresh and effective and used > effective:
            problems.append(("store-over-cap:" + name, f"{name} uses {human(used)}, over its cap {human(effective)}"))
        rows[name] = row
    floor = reserve + headroom + allowance
    caps = sum((r["effective_cap"] or 0) for r in rows.values())
    other = total - free - ci_used  # everything on the disk that is not a CI store: deployment, OS, other projects
    budget = dict(total=total, free=free, live_reserve=reserve, job_allowance=allowance, ci_headroom=headroom,
                  ci_used=ci_used, ci_caps=caps, other_used=other, floor=floor, slack=free - floor,
                  admission_ok=free >= floor, stores=rows)
    if free < reserve:
        problems.insert(0, ("reserve", f"NVMe free {human(free)} is below the live reserve {human(reserve)}"))
    if free < floor:
        problems.append(("overcommit", f"NVMe free {human(free)} < floor {human(floor)} (reserve {human(reserve)} + "
                         f"CI headroom {human(headroom)} + allowance {human(allowance)}): CI admission blocked; "
                         f"non-CI use {human(other)} leaves no room for the CI caps {human(caps)}"))
    elif free - floor < size(spec.get("warn_slack"), 0):
        problems.append(("slack-low", f"NVMe slack {human(free - floor)} under {human(size(spec['warn_slack']))}: "
                         f"non-CI growth of that much blocks CI admission"))
    budget["problems"] = [dict(condition=c, detail=d) for c, d in problems]
    return budget


def floor_text(budget):
    parts = ", ".join(f"{n} {human(r['headroom'])}" for n, r in budget["stores"].items() if r["headroom"])
    return (f"live reserve {human(budget['live_reserve'])} + CI headroom {human(budget['ci_headroom'])}"
            + (f" ({parts})" if parts else "") + f" + allowance {human(budget['job_allowance'])}")


def read_status(spec):
    try:
        with open(spec["status"], encoding="utf-8") as source:
            return json.load(source)
    except (OSError, ValueError):
        return {}


def current(cfg, now=None):
    """The budget right now, for envguard: the loop store and the disk measured live, the dir stores from the timer's
    status file (stale or missing: counted as empty). None without a capacity section."""
    spec = spec_of(cfg)
    if not spec:
        return None
    usage = shutil.disk_usage(spec["disk"])
    stored = read_status(spec).get("measured") or {}
    measured = {}
    for name, store in (spec.get("stores") or {}).items():
        if store.get("kind") == "loop":
            measured[name] = measure({**spec, "stores": {name: store}, "builders": {}}, now=now)[name]
        else:  # the timer's du figure and GC reading (envguard runs as the CI user and must not walk root's trees)
            measured[name] = dict(stored.get(name) or {}, kind=store.get("kind", "dir"))
    return evaluate(spec, usage.total, usage.free, measured, now=now)


# -- watch (deployment data) ------------------------------------------------------------------------------------------
def watch(spec, previous=None, now=None, du=du):
    now = now or time.time()
    previous = previous or {}
    out, problems = {}, []
    for name, item in (spec.get("watch") or {}).items():
        old = previous.get(name) or {}
        if old.get("used") is not None and now - float(old.get("measured_at") or 0) < float(spec["measure_every"]):
            used, at = old["used"], old["measured_at"]
        else:
            used, at = du(store_paths(item)), now
        cap = size(item.get("cap"))
        out[name] = dict(used=used, measured_at=at, cap=cap, role=item.get("role", ""))
        if cap and used is not None and used > cap:
            problems.append(dict(condition="watch-over-cap:" + name,
                                 detail=f"{name} uses {human(used)}, over its cap {human(cap)}"))
    return out, problems


# -- outputs ---------------------------------------------------------------------------------------------------------
def prometheus(status):
    b = status["budget"]
    lines = []

    def gauge(name, help_text, values):
        lines.extend([f"# HELP {name} {help_text}", f"# TYPE {name} gauge"])
        for labels, value in values:
            lines.append(f"{name}{labels} {int(value)}")
    gauge("kailo_ci_capacity_disk_total_bytes", "Size of the NVMe the CI shares with the deployment.", [("", b["total"])])
    gauge("kailo_ci_capacity_disk_free_bytes", "Free space of the NVMe.", [("", b["free"])])
    gauge("kailo_ci_capacity_live_reserve_bytes", "Free space the CI never uses (deployment growth).",
          [("", b["live_reserve"])])
    gauge("kailo_ci_capacity_floor_bytes", "envguard NVMe admission floor: reserve + CI headroom + allowance.",
          [("", b["floor"])])
    gauge("kailo_ci_capacity_slack_bytes", "Free space above the admission floor (negative: CI admission blocked).",
          [("", b["slack"])])
    gauge("kailo_ci_capacity_admission_ok", "1 when the NVMe budget admits CI jobs.", [("", 1 if b["admission_ok"] else 0)])
    gauge("kailo_ci_capacity_other_used_bytes", "NVMe use outside the CI stores (deployment, OS, other projects).",
          [("", b["other_used"])])
    rows = sorted(b["stores"].items())
    gauge("kailo_ci_capacity_store_used_bytes", "Measured use of a CI NVMe store.",
          [(f'{{store="{n}"}}', r["used"]) for n, r in rows])
    gauge("kailo_ci_capacity_store_cap_bytes", "Effective cap of a CI NVMe store (the larger of budget and enforcement).",
          [(f'{{store="{n}"}}', r["effective_cap"] or 0) for n, r in rows])
    gauge("kailo_ci_capacity_watch_used_bytes", "Measured use of watched deployment data.",
          [(f'{{name="{n}"}}', r["used"]) for n, r in sorted((status.get("watch") or {}).items())
           if r.get("used") is not None])
    active = {p["condition"] for p in status["problems"]}
    known = sorted(active | set(status.get("conditions_seen") or []))
    gauge("kailo_ci_capacity_condition", "1 while a capacity condition is raised (reserve, overcommit, ...).",
          [(f'{{condition="{c}"}}', 1 if c in active else 0) for c in known])
    gauge("kailo_ci_capacity_timestamp_seconds", "When kailo-ci-capacity last wrote this file.", [("", status["at"])])
    return "\n".join(lines) + "\n"


def atomic_write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as sink:
        sink.write(text)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def append_alerts(path, events):
    if not events:
        return
    try:
        with open(path, encoding="utf-8") as source:
            lines = source.readlines()[-(ALERT_KEEP - len(events)):]
    except OSError:
        lines = []
    lines += [json.dumps(e, ensure_ascii=False) + "\n" for e in events]
    atomic_write(path, "".join(lines))


def transitions(before, after, now):
    """Alert events for conditions raised or cleared since the previous run."""
    old = {p["condition"]: p["detail"] for p in before}
    new = {p["condition"]: p["detail"] for p in after}
    stamp = dict(at=now, at_iso=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)))
    return ([dict(stamp, event="raised", condition=c, detail=d) for c, d in new.items() if c not in old]
            + [dict(stamp, event="cleared", condition=c, detail=old[c]) for c in old if c not in new])


def run(cfg, now=None, say=print, cleanup=None):
    """One timer run: measure, evaluate, store; returns (status, exit code)."""
    spec = spec_of(cfg)
    if not spec:
        say("capacity: no `capacity` section in the CI configuration; nothing to measure")
        return None, 0
    now = now or time.time()
    previous = read_status(spec)
    measured = measure(spec, previous=previous.get("measured"), now=now)
    usage = shutil.disk_usage(spec["disk"])
    budget = evaluate(spec, usage.total, usage.free, measured, now=now)
    watched, watch_problems = watch(spec, previous.get("watch"), now=now)
    problems = budget.pop("problems") + watch_problems
    status = dict(at=now, enforce=bool(spec.get("enforce")), budget=budget, measured=measured, watch=watched,
                  problems=problems,
                  conditions_seen=sorted(set(previous.get("conditions_seen") or []) | {p["condition"] for p in problems}))
    events = transitions(previous.get("problems") or [], problems, now)
    atomic_write(spec["status"], json.dumps(status, ensure_ascii=False, indent=1, sort_keys=True))
    append_alerts(spec["alerts"], events)
    text = prometheus(status)
    atomic_write(os.path.join(os.path.dirname(spec["status"]), "kailo_ci_capacity.prom"), text)
    metrics_dir = spec.get("metrics_dir")
    # The textfile directory is the deployment's: up.sh creates it (as the deployment's user) when observability is
    # on. Only write into it when it exists; creating it here (this service runs as root) left a root-owned directory
    # that the next up.sh could not chmod, and B12's deploy stopped at its preflight (2026-12-05).
    if metrics_dir and os.path.isdir(metrics_dir):
        try:
            atomic_write(os.path.join(metrics_dir, "kailo_ci_capacity.prom"), text)
        except OSError as error:
            say(f"capacity: textfile {metrics_dir} not written: {error}")
    for e in events:
        say(f"capacity: {e['event']} {e['condition']}: {e['detail']}")
    # The reserve is being eaten by something: ask the retention to drop what it can (superseded images, idle roots).
    if any(p["condition"] == "reserve" for p in problems) and cleanup:
        cleanup("capacity: NVMe below the live reserve")
    say(f"capacity: free {human(budget['free'])}, floor {human(budget['floor'])} ({floor_text(budget)}), "
        f"slack {human(budget['slack'])}, other {human(budget['other_used'])}"
        + ("" if status["enforce"] else " [report only: envguard keeps the legacy floor]"))
    blocking = {"reserve", "overcommit"}
    return status, FINDING if any(p["condition"] in blocking for p in problems) else 0


def render(ci):
    script = f"/usr/bin/python3 -I -B {ci}/service/capacity.py"
    return {
        f"{UNIT}.service": f"""# Generated by tools/ci/service/install.sh (capacity.py). Run by {UNIT}.timer.
[Unit]
Description=Kailo CI NVMe capacity budget (measure the CI stores, write status, metrics and alerts)
After=local-fs.target
RequiresMountsFor=/var/lib/kailo-ci
StartLimitIntervalSec=0
OnFailure=kailo-ci-lane-alert@%n.service
[Service]
Type=oneshot
Environment=KAILO_CI_CONFIG={ci}/config.json
Environment=DOCKER_HOST=unix:///run/kailo-docker/docker.sock
# exit 3 = the reserve is breached or the budget over-committed (recorded in the status and alerts): a finding
ExecStart={script} run
SuccessExitStatus=3
Nice=19
IOSchedulingClass=idle
MemoryMax=256M
TimeoutStartSec=900
""",
        f"{UNIT}.timer": f"""# Generated by tools/ci/service/install.sh (capacity.py).
[Unit]
Description=Kailo CI NVMe capacity budget, every {EVERY} s
[Timer]
OnBootSec=120
OnUnitInactiveSec={EVERY}
AccuracySec=10
[Install]
WantedBy=timers.target
""",
    }


def load(path=None):
    path = path or os.environ.get("KAILO_CI_CONFIG", "/volumes/kailo/ci/config.json")
    with open(path, encoding="utf-8") as source:
        return json.load(source)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run")
    sub.add_parser("status")
    r = sub.add_parser("render")
    r.add_argument("--ci", default="/volumes/kailo/ci")
    r.add_argument("--out", default=None, help="write the units into this directory instead of printing them")
    a = ap.parse_args()
    if a.cmd == "render":
        files = render(a.ci)
        for name, text in files.items():
            if a.out:
                atomic_write(os.path.join(a.out, name), text)
                print(name)
            else:
                print(f"# --- {name}\n{text}")
        return 0
    cfg = load(a.config)
    say = lambda text: print(text, file=sys.stderr, flush=True)  # noqa: E731
    if a.cmd == "status":
        spec = spec_of(cfg)
        status = read_status(spec) if spec else {}
        print(json.dumps(status or {"error": "no capacity status"}, ensure_ascii=False, indent=1))
        return 0 if status else 1
    if a.cmd == "run":
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import envguard  # noqa: E402 (envguard imports this module; the cleanup trigger is envguard's)
        _, code = run(cfg, say=say, cleanup=lambda reason: envguard.request_cleanup(cfg, reason, wait=0, say=say))
        return code
    return 2


if __name__ == "__main__":
    sys.exit(main())
