#!/usr/bin/env python3
"""Environment guard of the CI node (OPS-05, CI-CD 手册「环境防线」): one implementation of the resource preflight, the
cleanup trigger, the orphan sweep and the environment-failure classification, used by the lane worker (admission,
retry), by kailo-macro's kailo/ci/check.sh (CHECK_PREFLIGHT, before the job and before its test phase) and by
kailo-dev-check. Standard library only; reads config.json (`admission`, `env_retry`), never prints secrets.

  envguard.py preflight [--repo R] [--step S] [--memory SIZE] [--wait SECONDS] [--json]
      exit 0: the node has room for the step; 75: still short after cleanup and --wait (EX_TEMPFAIL);
      78: the configuration itself cannot work (EX_CONFIG: e.g. the PostgreSQL tmpfs does not fit its memory limit)
  envguard.py cleanup [--wait SECONDS]     run the existing cleanup (hourly retention: OPS-04 slot caps, idle roots,
                                           builder prune) now, through kailo-ci-cleanup.path, and wait for it
  envguard.py sweep [--dry-run]            remove CI containers and networks whose job or check.sh process is gone
  envguard.py classify <log file> [--since BYTES]   print the environment-failure signature, exit 1 when none

NVMe floor: with config.json `capacity` (capacity.py, enforce true) the budget's floor: live reserve + the headroom of
every CI NVMe store to its cap + job allowance (CI-CD 手册「NVMe 容量预算」); otherwise the legacy floor below.

Thresholds (config.json `admission`, a repository may override keys in repositories.<name>.admission):
  min_free_percent      legacy floor of the job scratch disk (TMPDIR, the system NVMe) without an enforced budget,
                        default 15, and never below min_job_free_bytes
  disks                 further floors, {name: {path, min_free_percent, min_free}}; defaults: ci-fs 28G, 4T disk 10 %
  cgroup                cgroup(s) whose memory headroom (memory.max - anon - shmem) counts, as before
  <stage>               memory a job of that stage needs (bytes or 18g), as before
  steps                 memory per check step, {verify: 24g, ...}; overrides <stage> for check-step jobs
  test_phase_memory     headroom check.sh needs before the test phase (tmpfs of the temporary PostgreSQL included)
  postgres_overhead     PostgreSQL memory besides its tmpfs data directory (CHECK_POSTGRES_MEMORY must cover both)
  builder               {container, min_memory}: the image builder's memory limit floor
  cleanup               {request, status, timeout, min_interval}
"""
import argparse
import fcntl
import glob
import calendar
import json
import os
import re
import shutil
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import capacity  # noqa: E402 (same directory: install.sh copies both)

GIB = 1 << 30
UNITS = {"k": 1 << 10, "m": 1 << 20, "g": 1 << 30, "t": 1 << 40}
EX_OK, EX_TEMPFAIL, EX_CONFIG = 0, 75, 78

DEFAULT_DISKS = {
    # ci-fs (the loop image, sized to the budget): room for one job's growth (a verify's slot grows ~28G); the
    # retention trims idle trees to their caps when it is short.
    "ci-fs": {"path": "/var/lib/kailo-ci/ci-fs", "min_free": "28G"},
    "hdd": {"path": "/volumes/data", "min_free_percent": 10},
}
DEFAULT_CLEANUP = {
    # kailo-ci-cleanup.path (tools/ci/retention) starts kailo-ci-hot-retention.service when the request changes; the
    # retention writes its summary to `status` when it ends.
    "request": "/var/lib/kailo-ci/queue/cleanup/request.json",
    "status": "/var/lib/kailo-ci/queue/cleanup/last-run.json",
    "timeout": 1800,
    "min_interval": 600,
}
DEFAULT_BUILDER = {"container": "buildx_buildkit_kailo-builder0", "min_memory": "28g"}

# Environment failures (OPS-05): what the log of a failed attempt says when the node, not the code, failed it. OOM by
# exit status (137, SIGKILL) counts only together with a new oom_kill in the Kailo cgroups (a test may kill a child).
ENV_PATTERNS = [
    ("no-room", r"^envguard: still short"),
    ("disk-full", r"No space left on device|\bENOSPC\b|could not extend file|Disk quota exceeded"),
    ("oom", r"OOMKilled|[Oo]ut of memory|Memory cgroup out of memory|oom-kill"),
    ("dns", r"failed to lookup address|Temporary failure in name resolution|Could not resolve host|"
            r"dns error|Name or service not known"),
    ("connection-reset", r"[Cc]onnection reset by peer|connection reset|ECONNRESET"),
    ("docker-api", r"Cannot connect to the Docker daemon|error during connect|"
                   r"docker\.sock: (connect: )?(connection refused|broken pipe)|"
                   r"Error response from daemon: .*(EOF|connection reset|context deadline exceeded)"),
]
KILL_PATTERN = r"\b137\b|signal: 9, SIGKILL|Killed\s*$"
# Network signatures a code failure also prints: a compiler error (rustc, tsc) in the same attempt is the failure, and
# a lookup error next to it is its consequence (sqlx macros resolving a database that a failed earlier part stopped).
# Retrying such an attempt reruns hours of checks into the same compile error.
CODE_PATTERN = r"^error\[E\d{4}\]|\berror TS\d{4}:"
NETWORK_SIGNATURES = {"dns", "connection-reset"}


def size(value, default=None):
    """'24g' / '1.5G' / 25769803776 -> bytes."""
    if value is None or value == "":
        return default
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip().lower().rstrip("ib").rstrip("b")
    if text and text[-1] in UNITS:
        return int(float(text[:-1]) * UNITS[text[-1]])
    return int(float(text))


def human(n):
    if n is None:
        return "?"
    return f"{n / GIB:.1f}G"


# -- configuration -------------------------------------------------------------------------------------------------
def load(path=None):
    path = path or os.environ.get("KAILO_CI_CONFIG", "/volumes/kailo/ci/config.json")
    with open(path, encoding="utf-8") as source:
        return json.load(source)


def repo_spec(cfg, repo):
    return ((cfg.get("repositories") or {}).get(repo) or {}) if repo and repo != "kailo-plus" else {}


def admission(cfg, repo=None):
    return {**(cfg.get("admission") or {}), **(repo_spec(cfg, repo).get("admission") or {})}


def environment(cfg, repo=None):
    env = {k: str(v) for k, v in (cfg.get("environment") or {}).items()}
    env.update({k: str(v) for k, v in (repo_spec(cfg, repo).get("environment") or {}).items()})
    return env


# -- measurements ----------------------------------------------------------------------------------------------------
def cgroup_headroom(path):
    """memory.max - anon - shmem of a cgroup v2 group (swap is off in the Kailo slices; tmpfs pages are shmem; page
    cache is reclaimable and does not count). None without a limit or when unreadable."""
    try:
        with open(os.path.join(path, "memory.max")) as source:
            limit = source.read().strip()
        if limit == "max":
            return None
        with open(os.path.join(path, "memory.stat")) as source:
            stat = dict(line.split() for line in source if line.strip())
        return max(0, int(limit) - int(stat.get("anon", 0)) - int(stat.get("shmem", 0)))
    except (OSError, ValueError):
        return None


def memory_headroom(adm, reserved=0):
    """Free memory for a new job: the tightest of MemAvailable and the admission cgroups' headroom, less what the
    admitted jobs may still take up to their expected peaks (`reserved`, reserved_unused)."""
    with open("/proc/meminfo") as source:
        info = {line.split(":")[0]: int(line.split()[1]) * 1024 for line in source}
    free = info.get("MemAvailable", 0)
    groups = adm.get("cgroup")
    for group in [groups] if isinstance(groups, str) else (groups or []):
        headroom = cgroup_headroom(group) if isinstance(group, str) else None
        if headroom is not None:
            free = min(free, headroom)
    return max(0, free - reserved)


# -- memory reservations ---------------------------------------------------------------------------------------------
# A job admitted at its expected peak reserves the part of that peak it has not reached yet: a check or dev-check is
# small when admitted and grows while it compiles, so headroom measured only at that moment let a dev-check in beside a
# full whose test compile then took 17G, and the Kailo slice thrashed (2026-12-04/05). Every admission (check.sh's
# preflights, dev-check's) records <reservations>/<pid>.json: the holder (the process that asked: check.sh,
# dev-check.sh), its expected peak and its containers (by name; check.sh's are the kci-macro-<step>-<pid>-... it
# starts). A reservation lasts while its holder lives: no release step to forget, a crashed holder frees it.
# A holder that waits for a lock (it, or a process below it, has a blocked request in /proc/locks) is not using what
# it has not taken yet, so that part does not count meanwhile: otherwise a job queued on the heavy lock kept room that
# the lock's holder was waiting for (2026-12-05: a dev-check held the heavy lock waiting for memory that two dev-checks,
# queued on that lock behind a release, still reserved). Locks never wait on reservations, so no cycle remains.
# The same holds for a holder waiting in a preflight for more memory (check.sh's next phase): while it waits, its
# reservation is marked waiting and does not count; admitted, the reservation is rewritten (2026-12-05: a release's
# idle step reservation kept a verify waiting while the release itself waited for its release-phase room).
def reservations_dir(cfg):
    return admission(cfg).get("reservations") or os.path.join(cfg["queue"], "reservations")


def pid_alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except (PermissionError, ValueError):
        return isinstance(pid, int) or str(pid).isdigit()


def container_memory():
    """{container name: anon + shmem bytes} of the running Kailo containers (their cgroups under kailo.slice)."""
    try:
        r = docker("ps", "--no-trunc", "--format", "{{.ID}} {{.Names}}")
    except (OSError, subprocess.TimeoutExpired):
        return {}
    usage = {}
    for line in r.stdout.splitlines() if r.returncode == 0 else []:
        cid, _, name = line.partition(" ")
        for scope in glob.glob(f"/sys/fs/cgroup/kailo.slice/**/docker-{cid}.scope", recursive=True)[:1]:
            try:
                with open(os.path.join(scope, "memory.stat")) as source:
                    stat = dict(line.split() for line in source if line.strip())
                usage[name] = int(stat.get("anon", 0)) + int(stat.get("shmem", 0))
            except (OSError, ValueError):
                pass
    return usage


def reservations(cfg):
    """The live reservations; a dead holder's file is removed."""
    folder, live = reservations_dir(cfg), []
    for entry in os.listdir(folder) if os.path.isdir(folder) else []:
        path = os.path.join(folder, entry)
        if not entry.endswith(".json"):
            continue
        try:
            with open(path, encoding="utf-8") as source:
                item = json.load(source)
        except (OSError, ValueError):
            continue
        if pid_alive(item.get("pid")):
            live.append(item)
        else:
            try:
                os.remove(path)
            except OSError:
                pass
    return live


def lock_waiters():
    """Every process that waits for a lock (blocked requests in /proc/locks), with all its ancestors."""
    waiting = set()
    try:
        with open("/proc/locks") as source:
            blocked = {int(parts[parts.index("->") + 4]) for parts in (line.split() for line in source)
                       if "->" in parts and len(parts) > parts.index("->") + 4}
    except (OSError, ValueError):
        return waiting
    for pid in blocked:
        while pid > 1 and pid not in waiting:
            waiting.add(pid)
            try:
                with open(f"/proc/{pid}/stat") as source:
                    pid = int(source.read().rsplit(")", 1)[1].split()[1])
            except (OSError, ValueError, IndexError):
                break
    return waiting


def reserved_unused(cfg, exclude_pid=None, usage=None):
    """What the live reservations (but `exclude_pid`'s own, and those of holders waiting for a lock) may still take:
    expected peak less current use, >= 0."""
    waiting = lock_waiters()
    items = [r for r in reservations(cfg) if (exclude_pid is None or int(r.get("pid", -1)) != int(exclude_pid))
             and int(r.get("pid", -1)) not in waiting and not r.get("waiting")]
    if not items:
        return 0
    usage = container_memory() if usage is None else usage
    total = 0
    for item in items:
        names = item.get("containers") or [n for n in usage if f"-{item['pid']}-" in n or n == item.get("postgres")]
        total += max(0, int(item.get("expected", 0)) - sum(usage.get(n, 0) for n in names))
    return total


def default_holder():
    """The calling script's main process: the parent, or above it while the parent is a subshell of the same script
    (same command line), since check.sh names its containers by its own $$ (kci-macro-<step>-<$$>-...)."""
    def parent_and_cmdline(pid):
        try:
            with open(f"/proc/{pid}/stat") as source:
                ppid = int(source.read().rsplit(")", 1)[1].split()[1])
            with open(f"/proc/{pid}/cmdline", "rb") as source:
                return ppid, source.read()
        except (OSError, ValueError, IndexError):
            return None, None
    pid = os.getppid()
    up, cmdline = parent_and_cmdline(pid)
    while up and up > 1:
        above, above_cmdline = parent_and_cmdline(up)
        if above_cmdline is None or above_cmdline != cmdline:
            break
        pid, up = up, above
    return pid


def holder_postgres(pid):
    """The holder's temporary PostgreSQL container: check.sh's is DATABASE_URL's host (its pg_container), measured
    apart from the kci-macro-<step>-<pid>-... ones (pg_shmem_peak); None without one."""
    try:
        with open(f"/proc/{int(pid)}/environ", "rb") as source:
            env = dict(item.split(b"=", 1) for item in source.read().split(b"\0") if b"=" in item)
    except (OSError, ValueError):
        return None
    url = env.get(b"DATABASE_URL", b"").decode("utf-8", "replace")
    host = re.split(r"[:/]", url.partition("@")[2])[0] if "@" in url else ""
    return host or None


def mark_waiting(cfg, pid, need=0, what=None):
    """Flag `pid`'s reservation as waiting (its holder waits in a preflight): it does not count until rewritten. A
    holder with no reservation yet gets a waiting one, so the queue sees who waits for what (dev-checks yield to it)."""
    os.makedirs(reservations_dir(cfg), exist_ok=True)
    path = os.path.join(reservations_dir(cfg), f"{int(pid)}.json")
    try:
        with open(path, encoding="utf-8") as source:
            item = json.load(source)
    except (OSError, ValueError):
        item = dict(pid=int(pid), expected=int(need), containers=[], what=what, postgres=None, at=time.time())
    if not item.get("waiting"):
        item["waiting"] = True
        with open(f"{path}.tmp", "w", encoding="utf-8") as sink:
            json.dump(item, sink)
        os.replace(f"{path}.tmp", path)


def lock_wait(cfg, pid, waiting):
    """Flag `pid`'s existing reservation as waiting for a lock (or clear the flag once it holds the lock). A holder in
    a lock's wait loop runs nothing, so it reserves nothing meanwhile, like a holder blocked in flock (lock_waiters).
    Only a dev-check's writer-preference wait is a poll, invisible in /proc/locks: 12-06 a dev-check holding the heavy
    lock shared waited for memory that two such yielding dev-checks reserved, while the verify they yielded to waited
    for that dev-check's lock. No reservation yet: nothing to flag (the holder has not been admitted)."""
    path = os.path.join(reservations_dir(cfg), f"{int(pid)}.json")
    try:
        with open(path, encoding="utf-8") as source:
            item = json.load(source)
    except (OSError, ValueError):
        return False
    if bool(item.get("waiting")) == bool(waiting):
        return True
    if waiting:
        item["waiting"] = True
    else:
        item.pop("waiting", None)
    with open(f"{path}.tmp", "w", encoding="utf-8") as sink:
        json.dump(item, sink)
    os.replace(f"{path}.tmp", path)
    return True


def drop(cfg, pid):
    """Remove `pid`'s reservation or waiting record (a worker that admitted its job: check.sh reserves from here)."""
    try:
        os.remove(os.path.join(reservations_dir(cfg), f"{int(pid)}.json"))
    except FileNotFoundError:
        pass


def ci_waiting(cfg, holder=None):
    """CI jobs (not dev-checks) waiting in a preflight for memory: a dev-check does not take room one of them waits
    for (the mainline's checks and releases go first, as exclusive requests do on the heavy lock). 2026-12-05: a
    dev-check took the room a B12 release had waited an hour for."""
    return [r for r in reservations(cfg) if r.get("waiting") and not str(r.get("what") or "").startswith("dev-check")
            and int(r.get("pid", -1)) != int(holder or -1)]


def reserve(cfg, pid, expected, containers=None, what=None):
    folder = reservations_dir(cfg)
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, f"{int(pid)}.json")
    with open(f"{path}.tmp", "w", encoding="utf-8") as sink:
        json.dump(dict(pid=int(pid), expected=int(expected), containers=list(containers or []), what=what,
                       postgres=None if containers else holder_postgres(pid), at=time.time()), sink)
    os.replace(f"{path}.tmp", path)


def oom_kills(groups=("/sys/fs/cgroup/kailo.slice",), exclude=()):
    """Total oom_kill events of the groups and their descendants (memory.events is hierarchical), less those of the
    excluded descendants."""
    def events(group):
        try:
            with open(os.path.join(group, "memory.events")) as source:
                return int(dict(line.split() for line in source).get("oom_kill", 0))
        except (OSError, ValueError):
            return 0
    return sum(events(g) for g in groups) - sum(events(g) for g in exclude)


def check_oom_kills(cfg, repo=None):
    """oom_kill events that can have hit a check: the Kailo slice less the live deployment's cgroup. A deployed service
    crash-looping on its own limit (12-06: Tempo replaying its WAL, 1800 kills) says nothing about a check's attempt."""
    return oom_kills(exclude=(admission(cfg, repo).get("live_cgroup", "/sys/fs/cgroup/kailo.slice/kailo-prod.slice"),))


def nvme_budget(cfg):
    """The enforced NVMe budget (capacity.current) or None (no capacity section, or report only)."""
    spec = capacity.spec_of(cfg)
    if not spec or not spec.get("enforce"):
        return None
    return capacity.current(cfg)


def disk_floors(cfg, repo, scratch, budget=None):
    """[(name, path, required free bytes, free bytes)] for every disk the job writes to. The NVMe's floor comes from the
    capacity budget when one is enforced (pass `budget` to reuse one evaluation), else the legacy percentage."""
    adm = admission(cfg, repo)
    out = []
    budget = budget if budget is not None else nvme_budget(cfg)
    if budget is not None:
        out.append(("nvme", capacity.spec_of(cfg)["disk"], budget["floor"], budget["free"]))
    else:
        usage = shutil.disk_usage(scratch)
        floor = int(repo_spec(cfg, repo).get("min_job_free_bytes", cfg.get("min_job_free_bytes", 32 * GIB)))
        floor = max(floor, int(usage.total * float(adm.get("min_free_percent", 15)) / 100))
        out.append(("nvme", scratch, floor, usage.free))
    for name, spec in {**DEFAULT_DISKS, **(adm.get("disks") or {})}.items():
        if not spec or not os.path.isdir(spec.get("path", "")):
            continue
        usage = shutil.disk_usage(spec["path"])
        need = max(int(usage.total * float(spec.get("min_free_percent", 0)) / 100), size(spec.get("min_free"), 0))
        out.append((name, spec["path"], need, usage.free))
    return out


def docker(*args, timeout=60):
    env = dict(os.environ)
    env.setdefault("DOCKER_HOST", "unix:///run/kailo-docker/docker.sock")
    return subprocess.run(["docker", *args], capture_output=True, text=True, env=env, timeout=timeout)


def builder_memory(adm):
    spec = {**DEFAULT_BUILDER, **(adm.get("builder") or {})}
    try:
        r = docker("inspect", "-f", "{{.HostConfig.Memory}}", spec["container"])
    except (OSError, subprocess.TimeoutExpired):
        return spec, None
    return spec, (int(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip().isdigit() else None)


def postgres_args_wal(args):
    m = re.search(r"max_wal_size=(\S+)", args or "")
    return size(m.group(1)) if m else None


# -- preflight -------------------------------------------------------------------------------------------------------
def step_memory(adm, stage, step):
    """Memory a job needs at admission: the step's own figure, else its stage's, else 18 GiB for checks."""
    steps = adm.get("steps") or {}
    name = (step or "").partition(":")[0]
    if stage in ("check-step",) and name in steps:
        return size(steps[name])
    return size(adm.get(stage), 18 * GIB if stage in ("check", "check-step", "build", "gen") else 4 * GIB)


def test_phase_memory(cfg, repo):
    """What a check's test phase reserves: admission.test_phase_memory, or more when the last 30 days measured more
    (the check container's anon+shmem peak plus its PostgreSQL's tmpfs peak, CHECK_PEAKS_LOG). A fixed 20g stood
    while full's test:all reached 27G (2026-12-05), so the reservation fell 7G short of the job it stood for."""
    log = environment(cfg, repo).get("CHECK_PEAKS_LOG")
    measured = measured_peak(log, "mem_anon_peak", step="test") + measured_peak(log, "pg_shmem_peak", step="test")
    return max(size(admission(cfg, repo).get("test_phase_memory"), 20 * GIB), measured)


def config_problems(cfg, repo, step, stage="check-step"):
    """Settings that cannot work whatever the node's state: waiting or cleaning would not help (EX_CONFIG). The
    temporary PostgreSQL is checked for the steps (or the gen stage) that start one."""
    env, adm, problems = environment(cfg, repo), admission(cfg, repo), []
    name = "gen" if stage == "gen" else (step or "").partition(":")[0]
    if name in (repo_spec(cfg, repo).get("postgres_steps") or []):
        tmpfs = size(env.get("CHECK_POSTGRES_TMPFS"), GIB)
        memory = size(env.get("CHECK_POSTGRES_MEMORY"), 2 * GIB)
        overhead = size(adm.get("postgres_overhead"), 2 * GIB)
        if memory < tmpfs + overhead:
            problems.append(f"CHECK_POSTGRES_MEMORY {human(memory)} < CHECK_POSTGRES_TMPFS {human(tmpfs)} + "
                            f"PostgreSQL overhead {human(overhead)} (tmpfs pages count against the container memory)")
        wal = postgres_args_wal(env.get("CHECK_POSTGRES_ARGS"))
        if wal is not None and wal * 4 > tmpfs:
            problems.append(f"max_wal_size {human(wal)} is more than a quarter of the PostgreSQL tmpfs {human(tmpfs)}")
        # Predicted peak: the largest tmpfs use the peaks log (check.sh, CHECK_PEAKS_LOG) recorded for this step in the
        # last 30 days, or admission.postgres_tmpfs_peak. A tmpfs below it fills up half-way (11-15: 3g, then 6g).
        peak = max(size(adm.get("postgres_tmpfs_peak"), 0), measured_peak(env.get("CHECK_PEAKS_LOG"), "pg_shmem_peak",
                                                                          step=name))
        if peak and tmpfs < peak:
            problems.append(f"CHECK_POSTGRES_TMPFS {human(tmpfs)} < measured peak {human(peak)} of {name} "
                            f"(the temporary PostgreSQL would fill up; raise it to >= {human(peak * 1.3)})")
    check_memory = size(env.get("CHECK_MEMORY"))
    test_phase = test_phase_memory(cfg, repo)
    limit = cgroup_limit(adm)
    if test_phase and limit and test_phase > limit:
        problems.append(f"the test phase's memory {human(test_phase)} (test_phase_memory or its measured peak) "
                        f"exceeds the CI cgroup limit {human(limit)}")
    if check_memory and limit and check_memory > limit:
        problems.append(f"CHECK_MEMORY {human(check_memory)} exceeds the CI cgroup limit {human(limit)}")
    return problems


def cgroup_limit(adm):
    groups = adm.get("cgroup")
    limits = []
    for group in [groups] if isinstance(groups, str) else (groups or []):
        try:
            with open(os.path.join(group, "memory.max")) as source:
                value = source.read().strip()
            if value != "max":
                limits.append(int(value))
        except OSError:
            pass
    return min(limits) if limits else None


def shortages(cfg, repo, stage, step, memory=None, scratch=None, holder=None):
    """[(kind, text)] where the node is short right now; kind 'disk' is what the cleanup can fix. `holder`: the asking
    process, whose own reservation (an earlier phase of the same job) does not count against it."""
    adm = admission(cfg, repo)
    scratch = scratch or environment(cfg, repo).get("TMPDIR", "/var/lib/kailo-ci/tmp")
    out = []
    need = memory if memory is not None else step_memory(adm, stage, step)
    reserved = reserved_unused(cfg, exclude_pid=holder)
    free = memory_headroom(adm, reserved)
    if free < need:
        out.append(("memory", f"memory headroom {human(free)} < {human(need)}"
                              + (f" ({human(reserved)} reserved by running jobs)" if reserved else "")))
    budget = nvme_budget(cfg)
    floors = disk_floors(cfg, repo, scratch, budget)
    for name, path, floor, avail in floors:
        if avail < floor:
            why = f" = {capacity.floor_text(budget)}" if name == "nvme" and budget is not None else ""
            out.append(("disk", f"{name} ({path}) free {human(avail)} < {human(floor)}{why}"))
    facts = dict(memory_required=need, memory_available=free, memory_reserved=reserved,
                 disks={n: dict(path=p, required=f, available=a) for n, p, f, a in floors})
    if budget is not None:
        facts["nvme_budget"] = {k: budget[k] for k in ("live_reserve", "ci_headroom", "job_allowance", "slack",
                                                        "other_used", "ci_caps")}
        facts["nvme_budget"]["stores"] = {n: dict(used=r["used"], cap=r["effective_cap"], headroom=r["headroom"])
                                          for n, r in budget["stores"].items()}
    return out, facts


def measured_peak(log, field, step=None, days=30):
    """The largest `field` of the peaks log's lines of the last `days` (for `step`: lines of that step, or whose part is
    that step, e.g. verify's test part counts for test). 0 without a log."""
    if not log or not os.path.exists(log):
        return 0
    since, peak = time.time() - days * 86400, 0
    try:
        with open(log, encoding="utf-8") as source:
            for line in source:
                try:
                    row = json.loads(line)
                    at = calendar.timegm(time.strptime(row["at"], "%Y-%m-%dT%H:%M:%SZ"))
                except (ValueError, KeyError):
                    continue
                if at < since or (step and step not in (row.get("step"), str(row.get("part", "")).split(":")[0])
                                  and not (step in ("verify", "full") and row.get("step") == step)):
                    continue
                peak = max(peak, int(row.get(field) or 0))
    except OSError:
        return 0
    return peak


def warnings(cfg, repo, step=None):
    adm, env, out = admission(cfg, repo), environment(cfg, repo), []
    spec, limit = builder_memory(adm)
    need = size(spec.get("min_memory"))
    if need and limit is not None and limit and limit < need:
        out.append(f"image builder {spec['container']} memory limit {human(limit)} < {human(need)}")
    name = (step or "").partition(":")[0]
    if name in (repo_spec(cfg, repo).get("postgres_steps") or []):
        tmpfs = size(env.get("CHECK_POSTGRES_TMPFS"), GIB)
        peak = measured_peak(env.get("CHECK_PEAKS_LOG"), "pg_shmem_peak", step=name)
        if peak and peak <= tmpfs < peak * 1.3:
            out.append(f"CHECK_POSTGRES_TMPFS {human(tmpfs)} has < 30 % headroom over the measured peak {human(peak)}")
    # The test phase has to fit beside the live deployment: what the Kailo slice can give a check while the deployment
    # runs (its limit less the deployment's anon+shmem now) against the test phase's figure. Short, the test phase
    # waits until the deployment shrinks, which it does not; tight, it runs alone. A deployment growing (B12's
    # observability, calls, STT) shows up here before a full stalls.
    live = admission(cfg, repo).get("live_cgroup", "/sys/fs/cgroup/kailo.slice/kailo-prod.slice")
    slice_limit = cgroup_limit(dict(cgroup=[c for c in (adm.get("cgroup") or []) if "kailo-ci" not in c]))
    try:
        with open(os.path.join(live, "memory.stat")) as source:
            stat = dict(line.split() for line in source if line.strip())
        live_use = int(stat.get("anon", 0)) + int(stat.get("shmem", 0))
    except (OSError, ValueError):
        live_use = None
    test = test_phase_memory(cfg, repo)
    if slice_limit and live_use is not None:
        room = slice_limit - live_use
        if room < test:
            out.append(f"the test phase needs {human(test)} but the Kailo slice leaves {human(room)} beside the "
                       f"deployment ({human(live_use)}): fulls and verifies would wait for it")
        elif room < test * 1.15:
            out.append(f"the test phase ({human(test)}) fits beside the deployment ({human(live_use)}) with only "
                       f"{human(room - test)} to spare")
    return out


# -- cleanup ---------------------------------------------------------------------------------------------------------
def cleanup_spec(cfg):
    return {**DEFAULT_CLEANUP, **((cfg.get("admission") or {}).get("cleanup") or {})}


def last_cleanup(cfg):
    try:
        with open(cleanup_spec(cfg)["status"], encoding="utf-8") as source:
            return json.load(source)
    except (OSError, ValueError):
        return {}


def request_cleanup(cfg, reason, wait=0, say=print):
    """Ask for a retention run now (the existing mechanism: slot caps, idle roots, builder prune). Requests within
    min_interval of the previous one are coalesced. Returns the retention summary when it finished within `wait`."""
    spec = cleanup_spec(cfg)
    os.makedirs(os.path.dirname(spec["request"]), exist_ok=True)
    try:
        previous = os.path.getmtime(spec["request"])
    except OSError:
        previous = 0
    started = time.time()
    if started - previous >= float(spec["min_interval"]):
        tmp = f"{spec['request']}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as sink:
            json.dump(dict(at=started, reason=reason, pid=os.getpid()), sink)
        os.replace(tmp, spec["request"])
        say(f"envguard: cleanup requested ({reason})")
        since = started
    else:
        say(f"envguard: cleanup already requested {int(started - previous)}s ago; waiting for it")
        since = previous
    deadline = started + wait
    while time.time() < deadline:
        status = last_cleanup(cfg)
        if status.get("finished_at", 0) >= since:
            trimmed = status.get("trim_released_bytes") or 0
            say(f"envguard: cleanup done, freed {human(status.get('freed_bytes', 0))}"
                + (f", fstrim returned {human(trimmed)} to the host disk" if trimmed else ""))
            return status
        time.sleep(10)
    return None


def job_states(cfg):
    """{job id: state} from the queue's job directories (status.json; the index may lag)."""
    folder = os.path.join(cfg["queue"], "jobs")
    states = {}
    for job in os.listdir(folder) if os.path.isdir(folder) else []:
        try:
            with open(os.path.join(folder, job, "status.json"), encoding="utf-8") as source:
                states[job] = json.load(source).get("state")
        except (OSError, ValueError):
            continue
    return states


def check_process_alive(pid):
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as source:
            return b"check.sh" in source.read()
    except OSError:
        return False


def sweep(cfg, dry_run=False, say=print):
    """Containers and networks a CI job left behind (a worker interrupted by a kailo-docker restart, a killed
    check.sh): kci-pg-<job>, network kci-<job> of a job that is not running; kci-macro-<step>-<pid>-... whose
    check.sh process is gone. Running jobs and anything else are never touched."""
    states = job_states(cfg)
    if not states:  # an unreadable queue must never make every CI container look orphaned
        say("envguard: no job states readable; sweep skipped")
        return []
    running = {job[:12] for job, state in states.items() if state in ("RUNNING", "DEPLOYING", "QUEUED")}
    removed = []
    r = docker("ps", "-a", "--format", "{{.Names}}")
    for name in r.stdout.split() if r.returncode == 0 else []:
        m = re.fullmatch(r"kci-pg-([0-9a-f]{12})", name)
        orphan = bool(m) and m.group(1) not in running
        m = re.fullmatch(r"kci-macro-[a-z-]+?-(\d+)-\d+(-.*)?", name)
        orphan = orphan or (bool(m) and not check_process_alive(m.group(1)))
        if orphan:
            removed.append(name)
            if not dry_run:
                docker("rm", "-f", "-v", name)
    r = docker("network", "ls", "--format", "{{.Name}}")
    for name in r.stdout.split() if r.returncode == 0 else []:
        m = re.fullmatch(r"kci-([0-9a-f]{12})", name)
        if m and m.group(1) not in running:
            removed.append(name)
            if not dry_run:
                docker("network", "rm", name)
    if removed:
        say(f"envguard: {'would remove' if dry_run else 'removed'} leftovers of finished jobs: {' '.join(removed)}")
    return removed


# -- classification --------------------------------------------------------------------------------------------------
def classify(text, oom_delta=0, patterns=None):
    """The environment-failure signature of a failed attempt's log, or None for a code failure."""
    code = re.search(CODE_PATTERN, text, re.M)
    for signature, pattern in patterns or ENV_PATTERNS:
        if code and signature in NETWORK_SIGNATURES:
            continue
        m = re.search(pattern, text, re.M)
        if m:
            return f"{signature}: {m.group(0)[:80]}"
    if oom_delta > 0 and re.search(KILL_PATTERN, text, re.M):
        return f"oom: {oom_delta} oom_kill event(s) in the Kailo cgroups and a killed process"
    return None


def read_tail(path, since=0, limit=4 << 20):
    with open(path, "rb") as source:
        source.seek(0, 2)
        end = source.tell()
        source.seek(max(since, end - limit))
        return source.read().decode("utf-8", "replace")


# -- preflight with waiting (check.sh, dev-check) --------------------------------------------------------------------
def preflight(cfg, repo, stage, step, memory=None, wait=0, say=print, holder=None, containers=None):
    """Wait for room, then reserve the job's expected peak for `holder` (default: the calling process) under the
    reservations lock, so two admissions at once cannot both count the same headroom."""
    holder = holder or default_holder()
    os.makedirs(reservations_dir(cfg), exist_ok=True)
    with open(os.path.join(reservations_dir(cfg), ".lock"), "a") as lock:
        rc = _preflight(cfg, repo, stage, step, memory, wait, say, holder, lock)
        if rc == EX_OK:
            need = memory if memory is not None else step_memory(admission(cfg, repo), stage, step)
            reserve(cfg, holder, need, containers, what=f"{stage}:{step or ''}")
            fcntl.flock(lock, fcntl.LOCK_UN)
        return rc


def _preflight(cfg, repo, stage, step, memory, wait, say, holder, lock):
    """Returns with the reservations lock held when the node has room (EX_OK); waits without it."""
    problems = config_problems(cfg, repo, step, stage)
    if problems:
        for p in problems:
            say(f"envguard: configuration: {p}")
        return EX_CONFIG
    for w in warnings(cfg, repo, step):
        say(f"envguard: warning: {w}")
    deadline, cleaned, swept, reported = time.time() + wait, False, False, 0
    while True:
        fcntl.flock(lock, fcntl.LOCK_EX)
        short, _ = shortages(cfg, repo, stage, step, memory, holder=holder)
        if stage == "dev-check" and not short:
            queued = ci_waiting(cfg, holder)
            if queued:
                short = [("memory", f"a CI job waits for memory first ({queued[0].get('what')})")]
        if not short:
            return EX_OK
        need = memory if memory is not None else step_memory(admission(cfg, repo), stage, step)
        mark_waiting(cfg, holder, need, f"{stage}:{step or ''}")
        fcntl.flock(lock, fcntl.LOCK_UN)
        if not swept:
            sweep(cfg, say=say)
            swept = True
            continue
        if any(kind == "disk" for kind, _ in short) and not cleaned:
            request_cleanup(cfg, "; ".join(t for _, t in short), wait=max(0, min(deadline - time.time(),
                            float(cleanup_spec(cfg)["timeout"]))), say=say)
            cleaned = True
            continue
        if time.time() >= deadline:
            say("envguard: still short: " + "; ".join(t for _, t in short))
            return EX_TEMPFAIL
        if time.time() - reported >= 300:
            say("envguard: waiting for room: " + "; ".join(t for _, t in short))
            reported = time.time()
        time.sleep(15)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("preflight")
    p.add_argument("--repo", default=None)
    p.add_argument("--stage", default="check-step")
    p.add_argument("--step", default=None)
    p.add_argument("--memory", default=None, help="required headroom instead of the step's admission figure")
    p.add_argument("--phase", choices=["test"], default=None,
                   help="the test phase of a check (admission.test_phase_memory; check.sh asks under the heavy lock)")
    p.add_argument("--wait", type=float, default=0)
    p.add_argument("--hold-for", type=int, default=None,
                   help="the process the reservation lasts for (default: the caller, e.g. check.sh, dev-check.sh)")
    p.add_argument("--containers", default=None,
                   help="comma-separated containers whose memory counts toward the reservation (default: names "
                        "containing -<holder pid>-, as check.sh's kci-macro-<step>-<pid>-...)")
    p.add_argument("--json", action="store_true")
    c = sub.add_parser("cleanup")
    c.add_argument("--wait", type=float, default=0)
    s = sub.add_parser("sweep")
    s.add_argument("--dry-run", action="store_true")
    w = sub.add_parser("lockwait", help="flag the holder's reservation as waiting for a lock (--off: holds it now)")
    w.add_argument("--hold-for", type=int, required=True)
    w.add_argument("--off", action="store_true")
    k = sub.add_parser("classify")
    k.add_argument("log")
    k.add_argument("--since", type=int, default=0)
    a = ap.parse_args()
    cfg = load(a.config)
    say = lambda text: print(text, file=sys.stderr, flush=True)  # noqa: E731
    if a.cmd == "preflight":
        memory = size(a.memory) if a.memory else None
        if a.phase == "test" and memory is None:
            memory = test_phase_memory(cfg, a.repo)
        if a.json:
            short, facts = shortages(cfg, a.repo, a.stage, a.step, memory, holder=a.hold_for)
            print(json.dumps(dict(config=config_problems(cfg, a.repo, a.step, a.stage), short=[t for _, t in short],
                                  warnings=warnings(cfg, a.repo, a.step), **facts), indent=1))
            return EX_OK
        containers = [c for c in (a.containers or "").split(",") if c]
        return preflight(cfg, a.repo, a.stage, a.step, memory, a.wait, say, a.hold_for, containers)
    if a.cmd == "cleanup":
        return EX_OK if request_cleanup(cfg, "manual", a.wait, say) or not a.wait else EX_TEMPFAIL
    if a.cmd == "sweep":
        sweep(cfg, a.dry_run, say)
        return EX_OK
    if a.cmd == "lockwait":
        lock_wait(cfg, a.hold_for, not a.off)
        return EX_OK
    if a.cmd == "classify":
        found = classify(read_tail(a.log, a.since))
        print(found or "code failure (no environment signature)")
        return EX_OK if found else 1
    return 2


if __name__ == "__main__":
    sys.exit(main())
