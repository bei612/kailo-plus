#!/usr/bin/env python3
"""Tests of the lane unit generator, the lane watchdog/health and the worker's environment-fault handling (incident
2026-11-28: ENOSPC crash loop -> unit-start-limit-hit -> lane dead for 5 hours). No root, no systemd changes, no
docker: scratch queue and config, fake `systemctl`. Run on the CI node:  python3 -I -B tools/ci/service/test_lanes.py
(the systemd-analyze check runs where systemd-analyze exists)."""
import errno
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
os.environ["DOCKER_HOST"] = "unix:///nonexistent/docker.sock"  # never the real Kailo dockerd
os.environ["KAILO_CI_LANE"] = "lane"
os.environ["KAILO_CI_SLOT"] = "1"
import lanes  # noqa: E402

BASE = os.environ.get("TMPDIR", "/tmp")


def scratch(root, concurrency=2):
    cfg = dict(runtime=root, sources=os.path.join(root, "sources"), release_proofs=os.path.join(root, "proofs"),
               compose_project="none", queue=os.path.join(root, "queue"),
               environment={"TMPDIR": os.path.join(root, "tmp")},
               lane_health=dict(metrics_dir=os.path.join(root, "metrics")),
               repositories={"kailo-macro": dict(origin="x", source_repository=root, sources=root, lane="lane",
                                                 concurrency=concurrency, stages=["fetch", "check-step", "gen"])})
    os.makedirs(cfg["environment"]["TMPDIR"], exist_ok=True)
    path = os.path.join(root, "config.json")
    with open(path, "w") as sink:
        json.dump(cfg, sink)
    return cfg, path


def fake_show(states):
    """states: {unit: dict(ActiveState=..., Result=...)}; anything else is a loaded, healthy unit."""
    def show(units):
        found = {}
        for unit in units:
            base = dict(Id=unit, LoadState="loaded", ActiveState="active", SubState="waiting", Result="success")
            if unit.endswith(".service"):
                base.update(ActiveState="inactive", SubState="dead")
            base.update(states.get(unit, {}))
            found[unit] = base
        return found
    return show


def text(path):
    with open(path, encoding="utf-8") as source:
        return source.read()


def jsonl(path):
    return [json.loads(line) for line in text(path).splitlines()]


def facts(cfg, states):
    return fake_show(states)(lanes.all_units(cfg))


class Generator(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(dir=BASE)
        self.cfg, _ = scratch(self.root)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_slots_and_names(self):
        self.assertEqual(lanes.lane_slots(self.cfg), {"feedback": 1, "lane": 2, "release": 1})
        units = [i["unit"] for i in lanes.lane_units(self.cfg)]
        self.assertEqual(units, ["kailo-ci-feedback", "kailo-ci-lane", "kailo-ci-lane-2", "kailo-ci-worker"])
        self.assertEqual(lanes.pending_dir("/q", "release"), "/q/pending")
        self.assertEqual(lanes.pending_dir("/q", "lane"), "/q/pending/lane")

    def test_service_cannot_kill_its_path(self):
        text = lanes.render(self.cfg, "/ci", "ubuntu")["kailo-ci-lane-2.service"]
        unit = text.split("[Service]")[0]
        self.assertIn("\nStartLimitIntervalSec=0\n", unit)  # in [Unit]: the only place systemd reads it
        self.assertIn("\nOnFailure=kailo-ci-lane-alert@%n.service\n", unit)
        self.assertIn("Environment=KAILO_CI_LANE=lane\nEnvironment=KAILO_CI_SLOT=2\n", text)
        # back-off for a crashing worker; $$ so systemd hands the shell the variable rather than expanding it
        self.assertIn("ExecStopPost=/bin/sh -c 'test \"$$SERVICE_RESULT\" = success || sleep 30'", text)
        timeout = int(text.split("TimeoutStopSec=")[1].split()[0])
        self.assertGreater(timeout, lanes.FAILURE_BACKOFF)
        # Restart= would suppress OnFailure= and race the path unit, which already restarts the lane
        self.assertNotIn("Restart=", text)

    def test_path_unit(self):
        text = lanes.render(self.cfg, "/ci", "ubuntu")["kailo-ci-lane-2.path"]
        self.assertIn(f"PathExistsGlob={self.cfg['queue']}/pending/lane/*.json\n", text)
        self.assertIn("Unit=kailo-ci-lane-2.service\n", text)
        self.assertIn("TriggerLimitIntervalSec=10s\nTriggerLimitBurst=20\n", text)
        self.assertIn("OnFailure=kailo-ci-lane-alert@%n.service", text.split("[Path]")[0])

    def test_support_units(self):
        files = lanes.render(self.cfg, "/ci", "ubuntu")
        self.assertIn("ExecStart=/usr/bin/python3 -B /ci/service/lanes.py alert %i", files["kailo-ci-lane-alert@.service"])
        self.assertIn("SuccessExitStatus=3", files["kailo-ci-lane-watchdog.service"])
        self.assertIn("OnUnitInactiveSec=60", files["kailo-ci-lane-watchdog.timer"])

    def test_cli_render_writes_files_and_lists_path_units(self):
        out = os.path.join(self.root, "units")
        os.makedirs(out)
        r = subprocess.run([sys.executable, "-B", os.path.join(HERE, "lanes.py"), "--config",
                            os.path.join(self.root, "config.json"), "render", "--ci", "/ci", "--user", "ubuntu",
                            "--out", out], capture_output=True, text=True, check=True)
        self.assertEqual(r.stdout.split(), ["kailo-ci-feedback.path", "kailo-ci-lane.path", "kailo-ci-lane-2.path",
                                            "kailo-ci-worker.path"])
        self.assertEqual(len(os.listdir(out)), 8 + 3)
        self.assertEqual(oct(os.stat(os.path.join(out, "kailo-ci-lane.path")).st_mode & 0o777), "0o644")

    @unittest.skipUnless(shutil.which("systemd-analyze"), "systemd-analyze not installed")
    def test_systemd_accepts_units(self):
        out = os.path.join(self.root, "units")
        os.makedirs(out)
        lanes.write_units(lanes.render(self.cfg, "/ci", "root"), out)
        with open(os.path.join(out, "kailo-docker.service"), "w") as sink:  # the dependency, stubbed
            sink.write("[Service]\nExecStart=/bin/true\n")
        names = [os.path.join(out, n) for n in sorted(os.listdir(out)) if n != "kailo-docker.service"
                 and not n.endswith("@.service")]
        r = subprocess.run(["systemd-analyze", "verify", "--man=no", *names], capture_output=True, text=True)
        noise = [line for line in r.stderr.splitlines() if line.strip() and "kailo-ci.slice" not in line
                 and "/ci/service/" not in line]  # /ci does not exist here; on the node install.sh verifies for real
        self.assertEqual(noise, [], r.stderr)


class Health(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(dir=BASE)
        self.cfg, _ = scratch(self.root)
        for item in lanes.lane_units(self.cfg):
            os.makedirs(item["pending"], exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def request(self, lane="lane", age=0):
        path = os.path.join(lanes.pending_dir(self.cfg["queue"], lane), f"{os.urandom(16).hex()}.json")
        with open(path, "w") as sink:
            sink.write("{}")
        os.utime(path, (time.time() - age, time.time() - age))
        return path

    def test_all_up(self):
        health = lanes.assess(self.cfg, facts(self.cfg, {}))
        self.assertTrue(health["ok"])
        self.assertEqual({r["state"] for r in health["lanes"]}, {"up"})

    def test_start_limit_hit_path_is_down(self):
        self.request(age=7200)
        health = lanes.assess(self.cfg, facts(self.cfg, {
            "kailo-ci-lane.path": dict(ActiveState="failed", Result="unit-start-limit-hit"),
            "kailo-ci-lane-2.service": dict(ActiveState="activating")}))  # slot 2 is busy, slot 1 dead
        self.assertEqual(health["down"], ["kailo-ci-lane"])
        row = [r for r in health["lanes"] if r["unit"] == "kailo-ci-lane"][0]
        self.assertIn("unit-start-limit-hit", " ".join(row["problems"]))
        self.assertEqual(row["pending"], 1)
        self.assertGreaterEqual(row["oldest_pending_seconds"], 7199)

    def test_stalled_queue_is_down_but_a_running_job_is_not(self):
        self.request(age=lanes.STALL_SECONDS + 60)
        self.assertEqual(lanes.assess(self.cfg, facts(self.cfg, {}))["down"], ["kailo-ci-lane", "kailo-ci-lane-2"])
        busy = {"kailo-ci-lane.service": dict(ActiveState="activating"),
                "kailo-ci-lane-2.service": dict(ActiveState="activating")}
        self.assertTrue(lanes.assess(self.cfg, facts(self.cfg, busy))["ok"])

    def test_fresh_request_is_not_a_stall(self):
        self.request(age=5)
        self.assertTrue(lanes.assess(self.cfg, facts(self.cfg, {}))["ok"])

    def test_degraded(self):
        lanes.atomic_write(os.path.join(lanes.state_dir(self.cfg), "fault-kailo-ci-lane.json"),
                           json.dumps(dict(error="OSError(28)")))
        health = lanes.assess(self.cfg, facts(self.cfg, {"kailo-ci-feedback.service": dict(ActiveState="failed",
                                                                                    Result="exit-code")}))
        self.assertTrue(health["ok"])
        states = {r["unit"]: r["state"] for r in health["lanes"]}
        self.assertEqual(states["kailo-ci-lane"], "degraded")
        self.assertEqual(states["kailo-ci-feedback"], "degraded")

    def test_disabled_slot_is_reported_not_rearmed(self):
        states = {"kailo-ci-lane-2.path": dict(UnitFileState="disabled", ActiveState="failed",
                                               Result="unit-start-limit-hit")}
        self.request(age=lanes.STALL_SECONDS + 60)
        states["kailo-ci-lane.service"] = dict(ActiveState="activating")  # slot 1 serves the queue

        def run(argv, **_):
            raise AssertionError(f"watchdog touched a disabled slot: {argv}")
        health = lanes.watchdog(self.cfg, show=fake_show(states), run=run)
        self.assertTrue(health["ok"])
        row = [r for r in health["lanes"] if r["unit"] == "kailo-ci-lane-2"][0]
        self.assertEqual(row["state"], "disabled")
        prom = text(os.path.join(lanes.state_dir(self.cfg), "kailo_ci_lanes.prom"))
        self.assertIn('kailo_ci_lane_disabled{unit="kailo-ci-lane-2"} 1', prom)
        self.assertIn('kailo_ci_lane_up{unit="kailo-ci-lane-2",lane="lane",slot="2"} 1', prom)

    def test_extra_path_watched_when_installed(self):
        show = fake_show({"kailo-ci-cleanup.path": dict(ActiveState="failed", Result="unit-start-limit-hit")})
        self.assertEqual(lanes.assess(self.cfg, show(lanes.all_units(self.cfg)))["down"], ["kailo-ci-cleanup"])
        absent = fake_show({"kailo-ci-cleanup.path": dict(LoadState="not-found", ActiveState="inactive")})
        self.assertTrue(lanes.assess(self.cfg, absent(lanes.all_units(self.cfg)))["ok"])

    def test_watchdog_rearms_records_and_recovers(self):
        states = {"kailo-ci-lane-2.path": dict(ActiveState="failed", Result="unit-start-limit-hit")}
        calls = []

        def run(argv, **_):
            calls.append(argv[1:])
            if argv[1] == "restart":
                states.pop("kailo-ci-lane-2.path", None)
            return subprocess.CompletedProcess(argv, 0)

        health = lanes.watchdog(self.cfg, show=fake_show(states), run=run)
        self.assertEqual(calls, [["reset-failed", "kailo-ci-lane-2.path", "kailo-ci-lane-2.service"],
                                 ["enable", "kailo-ci-lane-2.path"], ["restart", "kailo-ci-lane-2.path"]])
        self.assertTrue(health["ok"])
        self.assertEqual(health["rearmed"], ["kailo-ci-lane-2"])
        stored = lanes.read_health(self.cfg["queue"])
        self.assertFalse(stored["stale"])
        self.assertEqual(stored["rearms"], {"kailo-ci-lane-2": 1})
        prom = text(os.path.join(self.root, "metrics", "kailo_ci_lanes.prom"))
        self.assertIn('kailo_ci_lane_up{unit="kailo-ci-lane-2",lane="lane",slot="2"} 1', prom)
        self.assertIn('kailo_ci_lane_rearms_total{unit="kailo-ci-lane-2"} 1', prom)
        alerts = jsonl(os.path.join(lanes.state_dir(self.cfg), "alerts.jsonl"))
        self.assertEqual([a["kind"] for a in alerts], ["rearmed"])

    def test_watchdog_reports_down_without_rearm_and_alerts_recovery(self):
        down = fake_show({"kailo-ci-worker.path": dict(ActiveState="inactive", Result="success")})
        health = lanes.watchdog(self.cfg, rearm=False, show=down, run=None)
        self.assertEqual(health["down"], ["kailo-ci-worker"])
        prom = text(os.path.join(lanes.state_dir(self.cfg), "kailo_ci_lanes.prom"))
        self.assertIn('kailo_ci_lane_up{unit="kailo-ci-worker",lane="release",slot="1"} 0', prom)
        lanes.watchdog(self.cfg, rearm=False, show=fake_show({}), run=None)
        alerts = jsonl(os.path.join(lanes.state_dir(self.cfg), "alerts.jsonl"))
        self.assertEqual([(a["kind"], a["unit"]) for a in alerts], [("recovered", "kailo-ci-worker")])

    def test_alert_hook(self):
        show = fake_show({"kailo-ci-lane.path": dict(ActiveState="failed", Result="trigger-limit-hit")})
        lanes.alert(self.cfg, "kailo-ci-lane.path", show=show)
        alerts = jsonl(os.path.join(lanes.state_dir(self.cfg), "alerts.jsonl"))
        self.assertEqual(alerts[0]["result"], "trigger-limit-hit")
        self.assertEqual(lanes.read_health(self.cfg["queue"])["down"], ["kailo-ci-lane"])

    def test_alert_log_is_bounded(self):
        for i in range(lanes.ALERT_KEEP + 20):
            lanes.append_alert(self.cfg, dict(kind="failed", unit=f"u{i}"))
        lines = text(os.path.join(lanes.state_dir(self.cfg), "alerts.jsonl")).splitlines()
        self.assertEqual(len(lines), lanes.ALERT_KEEP)
        self.assertEqual(json.loads(lines[-1])["unit"], f"u{lanes.ALERT_KEEP + 19}")

    def test_stale_or_missing_health(self):
        self.assertFalse(lanes.read_health(self.cfg["queue"])["ok"])
        lanes.store(self.cfg, lanes.assess(self.cfg, facts(self.cfg, {}), at=time.time() - 3600), {})
        health = lanes.read_health(self.cfg["queue"])
        self.assertTrue(health["stale"])
        self.assertFalse(health["ok"])
        self.assertIn("未更新", lanes.summary(health))


class WorkerFaults(unittest.TestCase):
    """The worker fails the job, not the process, and never exits on an environment error."""

    def setUp(self):
        self.root = tempfile.mkdtemp(dir=BASE)
        self.cfg, path = scratch(self.root, concurrency=1)
        os.environ["KAILO_CI_CONFIG"] = path
        import envguard
        import worker
        self.worker_mod = worker
        self.saved = (envguard.sweep, envguard.request_cleanup, worker.time.sleep)
        envguard.sweep = lambda *a, **k: None
        self.cleanups = []
        envguard.request_cleanup = lambda cfg, reason, **k: self.cleanups.append(reason)
        self.sleeps = []
        worker.time.sleep = self.sleeps.append
        self.w = worker.Worker()
        self.w.admit = lambda job, stage, step=None: True

    def tearDown(self):
        import envguard
        envguard.sweep, envguard.request_cleanup, self.worker_mod.time.sleep = self.saved
        shutil.rmtree(self.root, ignore_errors=True)

    def submit(self):
        return self.w.q.submit("a" * 40, "fetch", repo="kailo-macro")

    def state(self, job):
        return self.w.q.read(job)

    def test_enospc_in_admission_keeps_job_queued_and_lane_alive(self):
        job = self.submit()
        calls = []

        def admit(job, stage, step=None):
            calls.append(job)
            if len(calls) == 1:
                raise OSError(errno.ENOSPC, "No space left on device")
            return True
        self.w.admit = admit
        self.w.execute = lambda job: self.w.q.update(job, state="SUCCEEDED", exit_code=0)
        self.w.loop()  # returns (queue drained) instead of raising
        self.assertEqual(self.state(job)["state"], "SUCCEEDED")
        self.assertEqual(self.sleeps[:1], [15])
        self.assertEqual(len(self.cleanups), 1)
        self.assertFalse(os.path.exists(os.path.join(lanes.state_dir(self.cfg), "fault-kailo-ci-lane.json")))
        self.assertEqual(os.listdir(self.w.q.pending["lane"]), [])

    def test_environment_error_while_running_fails_that_job_only(self):
        first, second = self.submit(), self.w.q.submit("b" * 40, "fetch", repo="kailo-macro")
        os.utime(os.path.join(self.w.q.pending["lane"], f"{first}.json"), (1, 1))  # oldest first

        def execute(job):
            self.w.q.update(job, state="RUNNING")
            if job == first:
                raise OSError(errno.ENOSPC, "No space left on device")
            self.w.q.update(job, state="SUCCEEDED", exit_code=0)
        self.w.execute = execute
        self.w.loop()
        failed = self.state(first)
        self.assertEqual((failed["state"], failed["exit_code"]), ("FAILED", 75))
        self.assertIn("节点环境错误", failed["reason"])
        self.assertEqual(self.state(second)["state"], "SUCCEEDED")
        self.assertEqual(os.listdir(self.w.q.pending["lane"]), [])

    def test_failure_that_cannot_be_written_is_retried(self):
        job = self.submit()
        queue_class = type(self.w.q)  # the worker re-creates its Queue on every reload: patch the class
        real_update, broken = queue_class.update, [True]

        def update(q, j, **fields):
            if fields.get("state") == "FAILED" and broken[0]:
                broken[0] = False
                raise OSError(errno.ENOSPC, "No space left on device")
            return real_update(q, j, **fields)
        queue_class.update = update
        self.addCleanup(setattr, queue_class, "update", real_update)

        def execute(j):
            raise OSError(errno.ENOSPC, "No space left on device")
        self.w.execute = execute
        self.w.loop()
        self.assertEqual(self.state(job)["state"], "FAILED")
        self.assertEqual(self.w.unrecorded, {})
        self.assertEqual(os.listdir(self.w.q.pending["lane"]), [])

    def test_bug_in_preflight_fails_the_job_not_the_lane(self):
        job = self.submit()

        def admit(job, stage, step=None):
            raise TypeError("boom")
        self.w.admit = admit
        self.w.loop()
        status = self.state(job)
        self.assertEqual((status["state"], status["exit_code"]), ("FAILED", 78))
        self.assertIn("预检内部错误", status["reason"])

    def test_leftover_claim_of_unstarted_job_is_requeued(self):
        job = self.submit()
        request = os.path.join(self.w.q.pending["lane"], f"{job}.json")
        os.rename(request, request + ".slot1")
        other = os.path.join(self.w.q.pending["lane"], "f" * 32 + ".json.slot2")  # another slot's live claim
        open(other, "w").close()
        self.w.recover()
        self.assertTrue(os.path.exists(request))
        self.assertTrue(os.path.exists(other))

    def test_backoff_grows_and_is_capped(self):
        for _ in range(8):
            self.w.fault(OSError(errno.EIO, "io"))
        self.assertEqual(self.sleeps, [15, 30, 60, 120, 240, 300, 300, 300])
        fault = json.loads(text(os.path.join(lanes.state_dir(self.cfg), "fault-kailo-ci-lane.json")))
        self.assertEqual(fault["count"], 8)
        self.w.fault_cleared()
        self.assertFalse(os.path.exists(os.path.join(lanes.state_dir(self.cfg), "fault-kailo-ci-lane.json")))


if __name__ == "__main__":
    unittest.main(verbosity=2)
