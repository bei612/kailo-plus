#!/usr/bin/env python3
"""OPS-05 tests of the environment guard, the NVMe capacity budget (capacity.py) and the worker's environment retry. Run on the CI node (real cgroups, disks
and Kailo dockerd; a scratch queue and config, no CI job):  python3 -I -B tools/ci/service/test_envguard.py"""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import capacity  # noqa: E402
import envguard  # noqa: E402

# Never the real Kailo dockerd: the sweep of a scratch queue would see every CI container as orphaned.
os.environ["DOCKER_HOST"] = "unix:///nonexistent/docker.sock"
# The worker points TMPDIR at each scratch config's directory; scratch roots come from the original one.
BASE = os.environ.get("TMPDIR", "/tmp")


def scratch_config(root, **admission):
    cfg = dict(runtime=root, sources=os.path.join(root, "sources"), release_proofs=os.path.join(root, "proofs"),
               compose_project="none", queue=os.path.join(root, "queue"), min_job_free_bytes=1 << 20,
               environment={"TMPDIR": os.path.join(root, "tmp")},
               admission=dict(dict(cgroup=["/sys/fs/cgroup/kailo.slice"], min_free_percent=1,
                                   cleanup=dict(request=os.path.join(root, "cleanup", "request.json"),
                                                status=os.path.join(root, "cleanup", "last.json"),
                                                timeout=1, min_interval=0)), **admission),
               env_retry=dict(max=1, wait=5),
               repositories={"kailo-macro": dict(origin="x", source_repository=root, sources=root, lane="lane",
                                                 stages=["fetch", "check-step", "gen"], postgres_steps=["test", "verify"],
                                                 environment={"CHECK_POSTGRES_TMPFS": "12g",
                                                              "CHECK_POSTGRES_MEMORY": "15g",
                                                              "CHECK_POSTGRES_ARGS": "-c max_wal_size=1GB"})})
    os.makedirs(cfg["environment"]["TMPDIR"])
    path = os.path.join(root, "config.json")
    with open(path, "w") as sink:
        json.dump(cfg, sink)
    return cfg, path


class Classify(unittest.TestCase):
    def test_environment_signatures(self):
        for text, sig in [("error: could not write: No space left on device (os error 28)", "disk-full"),
                          ('could not extend file "base/1/2": No space left on device', "disk-full"),
                          ("Error: failed to lookup address information: Temporary failure", "dns"),
                          ("Connection reset by peer (os error 104)", "connection-reset"),
                          ("Cannot connect to the Docker daemon at unix:///run/kailo-docker/docker.sock", "docker-api"),
                          ("container OOMKilled=true", "oom"),
                          ("envguard: still short: memory headroom 3.0G < 24.0G", "no-room")]:
            self.assertTrue((envguard.classify(text) or "").startswith(sig), text)

    def test_lock_wait_flags_only_an_existing_reservation(self):
        with tempfile.TemporaryDirectory() as root:
            cfg = dict(queue=root)
            folder = envguard.reservations_dir(cfg)
            self.assertFalse(envguard.lock_wait(cfg, os.getpid(), True))      # not admitted yet: nothing to flag
            self.assertFalse(os.path.exists(os.path.join(folder, f"{os.getpid()}.json")))
            envguard.reserve(cfg, os.getpid(), 12 << 30, containers=["kailo-dev-check"], what="dev-check:")
            self.assertTrue(envguard.lock_wait(cfg, os.getpid(), True))
            self.assertTrue(envguard.reservations(cfg)[0]["waiting"])
            self.assertTrue(envguard.lock_wait(cfg, os.getpid(), False))
            self.assertNotIn("waiting", envguard.reservations(cfg)[0])

    def test_live_ooms_do_not_count(self):
        with tempfile.TemporaryDirectory() as root:
            live = os.path.join(root, "kailo-prod.slice")
            os.makedirs(live)
            for path, n in ((root, 1850), (live, 1847)):
                with open(os.path.join(path, "memory.events"), "w") as sink:
                    sink.write(f"oom 9\noom_kill {n}\n")
            self.assertEqual(envguard.oom_kills((root,), exclude=(live,)), 3)
            self.assertEqual(envguard.oom_kills((root,)), 1850)

    def test_kill_needs_oom_event(self):
        text = "process didn't exit successfully: rustc (signal: 9, SIGKILL: kill)"
        self.assertIsNone(envguard.classify(text, oom_delta=0))
        self.assertTrue(envguard.classify(text, oom_delta=1).startswith("oom"))

    def test_lookup_error_after_a_compile_error_is_the_code(self):
        text = ("error[E0061]: this function takes 5 arguments but 4 arguments were supplied\n"
                "error: error communicating with database: failed to lookup address information: Temporary failure")
        self.assertIsNone(envguard.classify(text))
        self.assertTrue(envguard.classify("src/a.tsx(1,2): error TS2322: x\nNo space left on device")
                        .startswith("disk-full"))

    def test_code_failures(self):
        for text in ["error[E0308]: mismatched types", "test result: FAILED. 3 passed; 1 failed",
                     "assertion `left == right` failed", "FAIL(1)"]:
            self.assertIsNone(envguard.classify(text), text)


class Config(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(dir=BASE)

    def tearDown(self):
        shutil.rmtree(self.root)

    def test_postgres_sizing(self):
        cfg, _ = scratch_config(self.root)
        self.assertEqual(envguard.config_problems(cfg, "kailo-macro", "test"), [])
        cfg["repositories"]["kailo-macro"]["environment"]["CHECK_POSTGRES_MEMORY"] = "13g"
        self.assertTrue(any("CHECK_POSTGRES_MEMORY" in p for p in envguard.config_problems(cfg, "kailo-macro", "test")))
        self.assertEqual(envguard.config_problems(cfg, "kailo-macro", "lint"), [])  # no PostgreSQL in lint
        cfg["repositories"]["kailo-macro"]["environment"]["CHECK_POSTGRES_MEMORY"] = "15g"
        cfg["repositories"]["kailo-macro"]["environment"]["CHECK_POSTGRES_ARGS"] = "-c max_wal_size=4GB"
        self.assertTrue(any("max_wal_size" in p for p in envguard.config_problems(cfg, "kailo-macro", "test")))

    def test_measured_tmpfs_peak(self):
        cfg, _ = scratch_config(self.root)
        log = os.path.join(self.root, "peaks.jsonl")
        cfg["repositories"]["kailo-macro"]["environment"]["CHECK_PEAKS_LOG"] = log
        import time
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with open(log, "w") as sink:
            sink.write(json.dumps(dict(at=now, step="verify", part="test", pg_shmem_peak=13 << 30)) + "\n")
            sink.write(json.dumps(dict(at="2020-01-01T00:00:00Z", step="verify", part="test", pg_shmem_peak=99 << 30)) + "\n")
        self.assertEqual(envguard.measured_peak(log, "pg_shmem_peak", step="test"), 13 << 30)
        self.assertTrue(any("measured peak" in p for p in envguard.config_problems(cfg, "kailo-macro", "verify")))
        with open(log, "w") as sink:
            sink.write(json.dumps(dict(at=now, step="verify", part="test", pg_shmem_peak=10 << 30)) + "\n")
        self.assertEqual(envguard.config_problems(cfg, "kailo-macro", "verify"), [])
        self.assertTrue(any("headroom" in w for w in envguard.warnings(cfg, "kailo-macro", "test")))

    def test_shortage_and_step_memory(self):
        cfg, _ = scratch_config(self.root, steps={"verify": "1t"})
        short, facts = envguard.shortages(cfg, "kailo-macro", "check-step", "verify")
        self.assertEqual([k for k, _ in short], ["memory"])
        short, _ = envguard.shortages(cfg, "kailo-macro", "check-step", "lint", memory=1 << 20)
        self.assertEqual(short, [])


GIB = 1 << 30


def budget_spec(root, **extra):
    """A capacity section over scratch stores: a sparse loop image and two directories."""
    image = os.path.join(root, "ci-cache.xfs")
    with open(image, "wb") as sink:
        sink.truncate(10 * GIB)          # sparse: 10 GiB apparent, nothing allocated yet
        sink.write(b"x" * (1 << 20))     # 1 MiB allocated
        os.fsync(sink.fileno())
    for d in ("nm", "bun"):
        os.makedirs(os.path.join(root, d), exist_ok=True)
    with open(os.path.join(root, "nm", "blob"), "wb") as sink:
        sink.write(os.urandom(1 << 20))
    spec = dict(enforce=True, disk=root, live_reserve="1M", job_allowance="0", warn_slack="0",
                status=os.path.join(root, "capacity", "status.json"),
                alerts=os.path.join(root, "capacity", "alerts.jsonl"), metrics_dir="",
                stores={"ci-fs": dict(path=image, kind="loop", cap="10G"),
                        "node-modules": dict(path=os.path.join(root, "nm"), cap="2G"),
                        "bun": dict(path=os.path.join(root, "bun"), cap="1G")})
    spec.update(extra)
    return spec


class Reservations(unittest.TestCase):
    """Admitted jobs reserve what they may still take up to their expected peak (2026-12-05 thrash)."""
    def setUp(self):
        self.root = tempfile.mkdtemp(dir=BASE)
        self.cfg, _ = scratch_config(self.root)

    def tearDown(self):
        shutil.rmtree(self.root)

    def test_unused_part_of_live_reservations_counts(self):
        import subprocess
        holder = subprocess.Popen(["sleep", "30"])
        try:
            envguard.reserve(self.cfg, holder.pid, 12 << 30, ["kailo-dev-check-1"])
            envguard.reserve(self.cfg, os.getpid(), 20 << 30)  # check.sh: kci-macro-<step>-<pid>-... containers
            usage = {"kailo-dev-check-1": 5 << 30, f"kci-macro-test-{os.getpid()}-1-run": 21 << 30, "other": 9 << 30}
            # 12G expected, 5G used: 7G still to come; the check is past its 20G: nothing more
            self.assertEqual(envguard.reserved_unused(self.cfg, usage=usage), 7 << 30)
            # an earlier phase of the asking job does not count against it
            self.assertEqual(envguard.reserved_unused(self.cfg, exclude_pid=holder.pid, usage=usage), 0)
        finally:
            holder.kill()
            holder.wait()
        # a holder that has gone frees its reservation (and its file)
        self.assertEqual(envguard.reserved_unused(self.cfg, usage={}), 20 << 30)
        self.assertEqual([r["pid"] for r in envguard.reservations(self.cfg)], [os.getpid()])

    def test_check_reservation_counts_its_postgres(self):
        import subprocess
        env = dict(os.environ, DATABASE_URL="postgres://ci:x@kci-pg-0123456789ab:5432/macro")
        holder = subprocess.Popen(["sleep", "30"], env=env)
        try:
            envguard.reserve(self.cfg, holder.pid, 30 << 30)
            usage = {f"kci-macro-test-{holder.pid}-7": 18 << 30, "kci-pg-0123456789ab": 8 << 30, "kci-pg-other": 9 << 30}
            self.assertEqual(envguard.reserved_unused(self.cfg, usage=usage), 4 << 30)
        finally:
            holder.kill()
            holder.wait()

    def test_test_phase_follows_measured_peaks(self):
        import time
        log = os.path.join(self.root, "peaks.jsonl")
        self.cfg["repositories"]["kailo-macro"]["environment"]["CHECK_PEAKS_LOG"] = log
        self.cfg["admission"]["test_phase_memory"] = "20g"
        self.assertEqual(envguard.test_phase_memory(self.cfg, "kailo-macro"), 20 << 30)  # no log: the figure
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with open(log, "w") as sink:
            sink.write(json.dumps(dict(at=now, step="full", part="test:all", mem_anon_peak=27 << 30,
                                       pg_shmem_peak=5 << 30)) + "\n")
        self.assertEqual(envguard.test_phase_memory(self.cfg, "kailo-macro"), 32 << 30)

    def test_a_holder_waiting_for_a_lock_reserves_nothing_meanwhile(self):
        import subprocess
        lock = os.path.join(self.root, "heavy.lock")
        holder = subprocess.Popen(["flock", "-x", lock, "sleep", "30"])  # holds the lock
        time.sleep(0.5)
        waiter = subprocess.Popen(["bash", "-c", f"flock -x {lock} true"])  # its child flock blocks
        try:
            time.sleep(0.5)
            envguard.reserve(self.cfg, waiter.pid, 12 << 30, ["kailo-dev-check-1"])
            envguard.reserve(self.cfg, holder.pid, 5 << 30, ["kailo-dev-check-2"])
            self.assertIn(waiter.pid, envguard.lock_waiters())
            self.assertEqual(envguard.reserved_unused(self.cfg, usage={}), 5 << 30)  # only the lock holder's
        finally:
            for p in (waiter, holder):
                p.kill()
                p.wait()

    def test_a_holder_waiting_for_memory_reserves_nothing_until_admitted(self):
        envguard.reserve(self.cfg, os.getpid(), 18 << 30)  # check.sh's step reservation, nothing started yet
        self.assertEqual(envguard.reserved_unused(self.cfg, usage={}), 18 << 30)
        envguard.mark_waiting(self.cfg, os.getpid())  # its next phase waits in a preflight
        self.assertEqual(envguard.reserved_unused(self.cfg, usage={}), 0)
        envguard.reserve(self.cfg, os.getpid(), 30 << 30)  # admitted: rewritten, counts again
        self.assertEqual(envguard.reserved_unused(self.cfg, usage={}), 30 << 30)

    def test_dev_checks_yield_to_a_waiting_ci_job(self):
        import subprocess
        ci = subprocess.Popen(["sleep", "30"])
        try:
            envguard.mark_waiting(self.cfg, ci.pid, 30 << 30, "check-step:release")  # no reservation before
            self.assertEqual([r["pid"] for r in envguard.ci_waiting(self.cfg)], [ci.pid])
            self.assertEqual(envguard.reserved_unused(self.cfg, usage={}), 0)  # waiting: counts nothing
            rc = envguard.preflight(self.cfg, "kailo-macro", "dev-check", None, memory=1 << 20, wait=0,
                                    say=lambda _: None, holder=os.getpid(), containers=["kailo-dev-check"])
            self.assertEqual(rc, envguard.EX_TEMPFAIL)  # room enough, but the release goes first
            rc = envguard.preflight(self.cfg, "kailo-macro", "check-step", "lint", memory=1 << 20, wait=0,
                                    say=lambda _: None, holder=os.getpid())
            self.assertEqual(rc, envguard.EX_OK)  # another CI job is not held back by it
        finally:
            ci.kill()
            ci.wait()

    def test_drop_removes_a_waiting_record(self):
        envguard.mark_waiting(self.cfg, os.getpid(), 18 << 30, "check-step:release")
        self.assertEqual(len(envguard.ci_waiting(self.cfg)), 1)
        envguard.drop(self.cfg, os.getpid())
        envguard.drop(self.cfg, os.getpid())  # idempotent
        self.assertEqual(envguard.ci_waiting(self.cfg), [])

    def test_headroom_less_reserved(self):
        adm = envguard.admission(self.cfg)
        self.assertEqual(envguard.memory_headroom(adm, 1 << 50), 0)  # never below zero
        # the node's free memory moves between two reads on a busy node: compare within a tolerance
        free, less = envguard.memory_headroom(adm), envguard.memory_headroom(adm, 1 << 30)
        self.assertLess(abs((free - less) - min(free, 1 << 30)), 512 << 20)

    def test_preflight_reserves_for_the_holder(self):
        rc = envguard.preflight(self.cfg, "kailo-macro", "dev-check", None, memory=1 << 20, wait=0,
                                say=lambda _: None, holder=os.getpid(), containers=["kailo-dev-check"])
        self.assertEqual(rc, envguard.EX_OK)
        (item,) = envguard.reservations(self.cfg)
        self.assertEqual((item["pid"], item["expected"], item["containers"]), (os.getpid(), 1 << 20, ["kailo-dev-check"]))

    def test_default_holder_is_the_scripts_main_process(self):
        import subprocess
        script = os.path.join(self.root, "check.sh")
        with open(script, "w") as sink:  # the test-phase preflight runs in a subshell of check.sh
            sink.write("echo main=$$\n( python3 -I -B -c 'import sys; sys.path.insert(0, sys.argv[1]); import envguard; "
                       "print(\"holder=%d\" % envguard.default_holder())' " + HERE + " )\n")
        out = subprocess.run(["bash", script], capture_output=True, text=True, check=True).stdout.split()
        self.assertEqual(out[0].split("=")[1], out[1].split("=")[1])


class Budget(unittest.TestCase):
    """NVMe capacity budget (capacity.py) and the envguard floor derived from it."""

    def setUp(self):
        self.root = tempfile.mkdtemp(dir=BASE)

    def tearDown(self):
        shutil.rmtree(self.root)

    def spec(self, **extra):
        return {**capacity.DEFAULTS, **budget_spec(self.root, **extra)}

    def test_floor_is_reserve_plus_headroom_plus_allowance(self):
        spec = self.spec(live_reserve="40G", job_allowance="10G")
        now = 1_000_000
        measured = {"ci-fs": dict(kind="loop", used=30 * GIB, enforced_cap=136 * GIB, measured_at=now),
                    "node-modules": dict(used=11 * GIB, measured_at=now), "bun": dict(used=3 * GIB, measured_at=now)}
        spec["stores"]["ci-fs"]["cap"] = "136G"
        spec["stores"]["node-modules"]["cap"] = "14G"
        spec["stores"]["bun"]["cap"] = "8G"
        b = capacity.evaluate(spec, 475 * GIB, 200 * GIB, measured, now=now)
        self.assertEqual(b["ci_headroom"], (106 + 3 + 5) * GIB)
        self.assertEqual(b["floor"], (40 + 114 + 10) * GIB)
        self.assertTrue(b["admission_ok"])
        self.assertEqual(b["slack"], (200 - 164) * GIB)
        self.assertEqual(b["other_used"], (475 - 200 - 44) * GIB)
        # CI growth inside the stores moves free and the headroom together: admission does not change.
        measured["ci-fs"]["used"] += 50 * GIB
        self.assertEqual(capacity.evaluate(spec, 475 * GIB, 150 * GIB, measured, now=now)["slack"], b["slack"])
        # Non-CI growth eats the slack, then the reserve.
        b = capacity.evaluate(spec, 475 * GIB, 100 * GIB, measured, now=now)
        self.assertFalse(b["admission_ok"])
        self.assertIn("overcommit", [p["condition"] for p in b["problems"]])
        b = capacity.evaluate(spec, 475 * GIB, 30 * GIB, measured, now=now)
        self.assertEqual(b["problems"][0]["condition"], "reserve")

    def test_loop_image_size_is_the_hard_cap(self):
        spec = self.spec()
        now = 1_000_000
        measured = {"ci-fs": dict(kind="loop", used=93 * GIB, enforced_cap=240 * GIB, measured_at=now)}
        b = capacity.evaluate(spec, 475 * GIB, 100 * GIB, measured, now=now)
        self.assertEqual(b["stores"]["ci-fs"]["effective_cap"], 240 * GIB)   # not the 10G budget
        self.assertEqual(b["stores"]["ci-fs"]["headroom"], 147 * GIB)
        self.assertIn("budget-mismatch:ci-fs", [p["condition"] for p in b["problems"]])

    def test_stale_or_missing_measurement_counts_as_empty(self):
        spec = self.spec(max_age=600)
        now = 1_000_000
        measured = {"node-modules": dict(used=GIB, measured_at=now - 3600)}
        b = capacity.evaluate(spec, 100 * GIB, 50 * GIB, measured, now=now)
        self.assertEqual(b["stores"]["node-modules"]["headroom"], 2 * GIB)
        self.assertFalse(b["stores"]["node-modules"]["fresh"])
        self.assertEqual(b["stores"]["bun"]["headroom"], GIB)

    def test_builder_gc_cap_above_the_store_cap_counts(self):
        spec = self.spec()
        now = 1_000_000
        measured = {"bun": dict(used=0, measured_at=now, enforced_cap=90 * GIB)}
        b = capacity.evaluate(spec, 475 * GIB, 300 * GIB, measured, now=now)
        self.assertEqual(b["stores"]["bun"]["effective_cap"], 90 * GIB)
        self.assertIn("budget-mismatch:bun", [p["condition"] for p in b["problems"]])

    def test_gc_cap_parses_buildx_inspect(self):
        out = ("GC Policy rule#0:\n  All:            false\n  Filters:        type==source.local\n"
               "  Max Used Space: 20GiB\nGC Policy rule#3:\n  All:            true\n  Reserved Space: 8GiB\n"
               "  Max Used Space: 34GiB\n")

        class R:
            stdout = out
        self.assertEqual(capacity.gc_cap("kailo-builder", run=lambda *a, **k: R()), 34 * GIB)
        R.stdout = ""
        self.assertIsNone(capacity.gc_cap("kailo-builder", run=lambda *a, **k: R()))

    def test_measure_loop_and_dirs(self):
        spec = self.spec()
        m = capacity.measure(spec, now=1000)
        self.assertEqual(m["ci-fs"]["enforced_cap"], 10 * GIB)
        self.assertLess(m["ci-fs"]["used"], 64 << 20)      # sparse: only what was written
        self.assertGreaterEqual(m["node-modules"]["used"], 1 << 20)
        # dir stores are carried over within measure_every
        again = capacity.measure(spec, previous=m, now=1000 + spec["measure_every"] - 1,
                                 du=lambda paths: self.fail("re-measured"))
        self.assertEqual(again["node-modules"]["used"], m["node-modules"]["used"])

    def test_run_writes_status_metrics_and_transitions(self):
        cfg = dict(capacity=budget_spec(self.root, live_reserve="1M"))
        status, code = capacity.run(cfg, say=lambda text: None)
        self.assertEqual(code, 0)
        self.assertTrue(os.path.exists(cfg["capacity"]["status"]))
        prom = open(os.path.join(self.root, "capacity", "kailo_ci_capacity.prom")).read()
        for metric in ("kailo_ci_capacity_floor_bytes", "kailo_ci_capacity_admission_ok 1",
                       'kailo_ci_capacity_store_used_bytes{store="ci-fs"}', "kailo_ci_capacity_timestamp_seconds"):
            self.assertIn(metric, prom)
        cfg["capacity"]["live_reserve"] = "1000t"     # no disk has that much free: reserve breached
        cleaned = []
        status, code = capacity.run(cfg, say=lambda text: None, cleanup=cleaned.append)
        self.assertEqual(code, capacity.FINDING)
        self.assertEqual(len(cleaned), 1)
        cfg["capacity"]["live_reserve"] = "1M"
        capacity.run(cfg, say=lambda text: None)
        events = [json.loads(line) for line in open(cfg["capacity"]["alerts"])]
        self.assertEqual([(e["event"], e["condition"]) for e in events if e["condition"] == "reserve"],
                         [("raised", "reserve"), ("cleared", "reserve")])
        self.assertIn('kailo_ci_capacity_condition{condition="reserve"} 0',
                      open(os.path.join(self.root, "capacity", "kailo_ci_capacity.prom")).read())

    def test_envguard_floor_from_the_budget(self):
        cfg, _ = scratch_config(self.root)
        cfg["capacity"] = budget_spec(self.root, live_reserve="1M")
        capacity.run(cfg, say=lambda text: None)          # the timer's du figures for the dir stores
        floors = {n: (f, a) for n, _, f, a in envguard.disk_floors(cfg, "kailo-macro", self.root)}
        budget = capacity.current(cfg)
        self.assertEqual(floors["nvme"][0], budget["floor"])
        self.assertLessEqual(budget["floor"], 13 * GIB + (1 << 20))   # 1M reserve + 10G loop + 2G + 1G dirs, less use
        short, facts = envguard.shortages(cfg, "kailo-macro", "check-step", "lint", memory=1 << 20)
        if floors["nvme"][1] >= floors["nvme"][0]:     # the node's disk has more free than this tiny budget's floor
            self.assertEqual([t for k, t in short if t.startswith("nvme")], [])
        self.assertIn("nvme_budget", facts)
        cfg["capacity"]["live_reserve"] = "1000t"
        short, _ = envguard.shortages(cfg, "kailo-macro", "check-step", "lint", memory=1 << 20)
        self.assertTrue(any("live reserve" in text for kind, text in short if kind == "disk"), short)
        # report only: the legacy floor (min_free_percent of the scratch disk, min_job_free_bytes)
        cfg["capacity"]["enforce"] = False
        floors = {n: f for n, _, f, _ in envguard.disk_floors(cfg, "kailo-macro", self.root)}
        total = shutil.disk_usage(self.root).total
        self.assertEqual(floors["nvme"], max(1 << 20, int(total * 1 / 100)))
        del cfg["capacity"]
        self.assertIsNone(envguard.nvme_budget(cfg))

    def test_ci_fs_floor_takes_min_free(self):
        cfg, _ = scratch_config(self.root, disks={"ci-fs": dict(path=self.root, min_free="3G")})
        floors = {n: f for n, _, f, _ in envguard.disk_floors(cfg, "kailo-macro", self.root)}
        self.assertEqual(floors["ci-fs"], 3 * GIB)

    def test_units(self):
        units = capacity.render("/volumes/kailo/ci")
        self.assertIn("SuccessExitStatus=3", units["kailo-ci-capacity.service"])
        self.assertIn("StartLimitIntervalSec=0", units["kailo-ci-capacity.service"])
        self.assertIn("OnUnitInactiveSec=300", units["kailo-ci-capacity.timer"])


class WorkerRetry(unittest.TestCase):
    """The worker's execute loop with a stage whose first attempt fails like the node, the second passes."""

    def setUp(self):
        self.root = tempfile.mkdtemp(dir=BASE)
        # A token admission figure: the retry waits for the job's admission to hold again, and the node's real
        # headroom (a busy CI node) must not decide whether this test's retry happens.
        self.cfg, path = scratch_config(self.root, **{"check-step": "1m"})
        os.environ["KAILO_CI_CONFIG"] = path
        os.environ["KAILO_CI_LANE"] = "lane"
        import worker  # noqa: E402 (reads the lane at import)
        self.worker_mod = worker

    def tearDown(self):
        shutil.rmtree(self.root)

    def run_job(self, outputs):
        w = self.worker_mod.Worker()
        job = w.q.submit("a" * 40, "check-step", ["lint"], repo="kailo-macro")
        attempts = []

        def stage(job_obj):
            text, code = outputs[len(attempts)]
            attempts.append(text)
            job_obj.say(text)
            if code:
                raise self.worker_mod.CIError(f"command failed: check lint (exit {code})", code=code)
        w.stage_check_step = stage
        w.execute(job)
        return w.q.read(job), attempts

    def test_environment_failure_retried_once(self):
        status, attempts = self.run_job([("ld: final link failed: No space left on device", 1), ("ok", 0)])
        self.assertEqual(len(attempts), 2)
        self.assertEqual(status["state"], "SUCCEEDED")
        self.assertIn("环境重试", status["reason"])
        self.assertEqual(status["env_retry"][0]["signature"].split(":")[0], "disk-full")

    def test_second_environment_failure_fails(self):
        status, attempts = self.run_job([("No space left on device", 1), ("No space left on device", 1)])
        self.assertEqual(len(attempts), 2)
        self.assertEqual(status["state"], "FAILED")
        self.assertIn("已环境重试 1 次", status["reason"])

    def test_code_failure_not_retried(self):
        status, attempts = self.run_job([("error[E0308]: mismatched types", 1)])
        self.assertEqual(len(attempts), 1)
        self.assertEqual(status["state"], "FAILED")
        self.assertNotIn("env_retry", status)


if __name__ == "__main__":
    unittest.main(verbosity=2)
