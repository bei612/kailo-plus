#!/usr/bin/env python3
"""kailo-ci worker (host, systemd oneshot per lane; started by a .path unit when requests appear).

Runs as the CI user against the Kailo dockerd (DOCKER_HOST from config.environment). Source only comes from
GitHub through config.source_repository (a clone whose origin is the GitHub repo). Branch commits are accepted for
feedback-lane stages; build/deploy/fetch/check require reachability from origin/main.
"""
import errno
import hashlib
import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
import tarfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from kci import CIError, Queue, load_config, repo_config  # noqa: E402
import envguard  # noqa: E402
import lanes  # noqa: E402

LANE = os.environ.get("KAILO_CI_LANE", "release")
# A lane may run several workers (config repositories.<name>.concurrency; install.sh makes one unit per slot). Each claims
# a request by renaming it, so exactly one worker takes it; check entries get CHECK_SLOT for per-slot caches.
SLOT = os.environ.get("KAILO_CI_SLOT", "1")
HERE = os.path.dirname(os.path.abspath(__file__))
STARTED = time.time()
GIB = 1 << 30
UNIT = lanes.unit_name(LANE, SLOT)
# Failures of the node rather than of a job's code: a full disk (ENOSPC), an unreadable file, a docker CLI that cannot
# be run. They fail the job that hit them (or keep a not yet started one queued) and the worker backs off inside its
# running unit; they never end the process (2026-11-28: an ENOSPC crash loop killed the lane's path unit for 5 hours).
ENV_ERRORS = (OSError, subprocess.SubprocessError)
FAULT_BACKOFF = (15, 300)  # first and longest sleep after consecutive environment faults


def now():
    return time.time()


class Job:
    def __init__(self, worker, job):
        self.w, self.id = worker, job
        self.dir = worker.q.job_dir(job)
        self.log = open(os.path.join(self.dir, "log.txt"), "a", encoding="utf-8", buffering=1)
        self.status = worker.q.read(job)
        self.tmp = os.path.join(worker.tmp_root, job)
        self.cleanup = []

    def say(self, text):
        self.log.write(text.rstrip("\n") + "\n")

    def update(self, **fields):
        self.status = self.w.q.update(self.id, **fields)

    def cancelled(self):
        return os.path.exists(os.path.join(self.dir, "cancel"))

    def log_size(self):
        self.log.flush()
        return os.path.getsize(os.path.join(self.dir, "log.txt"))

    def run(self, argv, cwd=None, env=None, check=True, label=None):
        """Run a child in its own process group, streaming output to the job log; honour cancel requests."""
        self.say(f"RUN {label or os.path.basename(argv[0])}")
        full_env = dict(os.environ)
        full_env.update(self.w.env)
        full_env["TMPDIR"] = self.tmp_job
        full_env.update(env or {})
        proc = subprocess.Popen(argv, cwd=cwd, env=full_env, stdout=self.log, stderr=subprocess.STDOUT,
                                start_new_session=True)
        while proc.poll() is None:
            if self.cancelled():
                os.killpg(proc.pid, signal.SIGTERM)
                try:
                    proc.wait(30)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
                raise CIError("任务被取消", code=130)
            time.sleep(1)
        self.say(f"EXIT {label or os.path.basename(argv[0])} {proc.returncode}")
        if check and proc.returncode:
            raise CIError(f"command failed: {label or os.path.basename(argv[0])} (exit {proc.returncode})",
                          code=proc.returncode)
        return proc.returncode

    def output(self, argv, cwd=None):
        merged = dict(os.environ)
        merged.update(self.w.env)
        return subprocess.run(argv, cwd=cwd, env=merged, capture_output=True, text=True,
                              check=True).stdout


class Worker:
    def __init__(self):
        self.base_environ = dict(os.environ)
        self.waiting_since = None
        self.faults, self.fault_since = 0, None
        self.unrecorded = {}  # job -> (exit code, reason, claim file): a failure whose status write failed; retried
        self.reload()

    def reload(self):
        """Re-read config.json. Called before every job so an edited config (e.g. a new build arg) applies to the
        next job without restarting a lane that is still draining its queue."""
        self.cfg = load_config()
        self.q = Queue(self.cfg)
        self.env = {k: str(v) for k, v in (self.cfg.get("environment") or {}).items()}
        # Build secrets (e.g. the Android upload keystore) live in a 0600 env file outside config.json, which the
        # control container mounts; values never enter status, logs or the client. KEY=VALUE lines, # comments.
        secret_file = self.cfg.get("secret_env_file")
        if secret_file and os.path.exists(secret_file):
            with open(secret_file, encoding="utf-8") as source:
                for line in source:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        key, value = line.split("=", 1)
                        self.env[key.strip()] = value
        os.environ.clear()
        os.environ.update(self.base_environ)
        os.environ.update(self.env)  # docker CLI calls (incl. cleanup) target the Kailo dockerd
        self.use_repo(None)
        self.tmp_root = self.env.get("TMPDIR", "/var/lib/kailo-ci/tmp")
        os.makedirs(self.tmp_root, exist_ok=True)

    def use_repo(self, name):
        """Select the job's repository: source mirror, fixed-source root, check entry and environment overlay."""
        self.rc = repo_config(self.cfg, name)
        self.repo = self.rc["source_repository"]
        self.sources = self.rc["sources"]
        self.entry = self.rc["check_entry"]
        overlay = {k: str(v) for k, v in (self.rc.get("environment") or {}).items()}
        self.env.update(overlay)
        os.environ.update(overlay)

    # -- lifecycle -------------------------------------------------------------------------------------------
    def recover(self):
        """Jobs left RUNNING by a previous worker of this lane become UNKNOWN; they are never replayed."""
        for job in self.q.all_ids():
            s = self.q.read(job)
            if s.get("lane") == LANE and s.get("state") in ("RUNNING", "DEPLOYING") and job not in self.unrecorded:
                pid = s.get("worker_pid")
                alive = pid and os.path.exists(f"/proc/{pid}")
                if not alive or pid == os.getpid():
                    self.q.update(job, state="UNKNOWN", reason="worker interrupted; inspect before retry",
                                  finished_at=now())
        # Requests this slot claimed (<id>.json.slot<N>) and never finished recording: a job that had not started goes
        # back to the queue (nothing ran); any other claim is spent. Only this slot's claims: other slots may be live.
        lane_dir = self.q.pending[LANE]
        for name in os.listdir(lane_dir):
            if not name.endswith(f".json.slot{SLOT}"):
                continue
            claim = os.path.join(lane_dir, name)
            job = name.split(".", 1)[0]
            try:
                state = self.q.read(job).get("state")
            except (CIError, OSError, ValueError):
                state = None
            if job in self.unrecorded:
                continue  # its failure is still to be written (flush_unrecorded removes the claim)
            if state == "QUEUED":
                os.replace(claim, claim[:-len(f".slot{SLOT}")])
            else:
                os.remove(claim)
        # Containers and networks of jobs that are no longer running (e.g. this interrupted one): they hold tmpfs memory
        # and address pools until removed (OPS-05: a temporary PostgreSQL stayed up for 37 hours).
        try:
            envguard.sweep(self.cfg, say=lambda text: print(text, file=sys.stderr, flush=True))
        except (OSError, subprocess.SubprocessError) as error:
            print(f"sweep failed: {error!r}", file=sys.stderr)

    def next_request(self):
        lane_dir = self.q.pending[LANE]
        names = sorted((os.path.getmtime(os.path.join(lane_dir, n)), n) for n in os.listdir(lane_dir)
                       if n.endswith(".json"))
        return os.path.join(lane_dir, names[0][1]) if names else None

    def paused(self):
        """True while <queue>/paused exists (all lanes): e.g. before a kailo-docker restart, let running jobs finish
        without starting new ones."""
        return os.path.exists(os.path.join(self.q.root, "paused"))

    def code_changed(self):
        """True once install.sh has replaced the service code this process started with."""
        return any(os.path.getmtime(os.path.join(HERE, name)) > STARTED for name in ("worker.py", "kci.py")
                   if os.path.exists(os.path.join(HERE, name)))

    def loop(self):
        try:
            self.recover()
        except Exception as error:  # noqa: BLE001 - e.g. ENOSPC marking an interrupted job; fault() retries recover
            self.fault(error)
        while True:
            try:
                self.flush_unrecorded()
                busy = self.step()
            except Exception as error:  # noqa: BLE001 - the lane outlives any single failure (see ENV_ERRORS)
                self.fault(error)
                continue
            self.fault_cleared()
            if not busy:
                return

    def step(self):
        """Take at most one request. False when the lane has none (the unit ends; its path unit starts it again)."""
        path = self.next_request()
        if not path:
            return False
        if self.paused():
            # Operator pause (<queue>/paused): take no new job, stay active so the path unit does not respin,
            # and resume as soon as the file is removed. Running jobs and submissions are unaffected.
            time.sleep(5)
            return True
        if self.code_changed():
            # A lane that never drains would otherwise run the old code forever; restart between jobs.
            os.execv(sys.executable, [sys.executable, os.path.abspath(__file__)])
        self.reload()
        try:
            with open(path, encoding="utf-8") as source:
                request = json.load(source)
            request["job"], request["stage"]
        except FileNotFoundError:  # claimed by another slot meanwhile
            return True
        except (ValueError, KeyError, TypeError, IsADirectoryError, UnicodeDecodeError):
            # A malformed request (e.g. an empty file) must not stop the lane: set it aside and go on.
            try:
                os.replace(path, path + ".invalid")
            except FileNotFoundError:
                pass
            return True
        job = request["job"]
        self.use_repo(request.get("repo"))
        try:
            verdict = self.admit(job, request["stage"], (request.get("targets") or [None])[0])
        except ENV_ERRORS:
            raise  # the node, not the job: it stays queued (request untouched) while the worker backs off
        except CIError as error:  # e.g. a repository no longer registered
            verdict = f"预检失败（未开跑）：{error}"
        except Exception as error:  # noqa: BLE001 - a request the preflight cannot judge must not wedge the lane
            verdict = f"预检内部错误（未开跑）：{error!r}"
        if verdict is False:
            time.sleep(15)
            return True
        claimed = f"{path}.slot{SLOT}"
        try:
            os.rename(path, claimed)  # atomic: another slot that got here first wins
        except FileNotFoundError:
            return True
        # The claim stays until the job's outcome is recorded (recover() requeues or drops a leftover claim).
        if verdict is not True:  # a configuration that cannot work: refused before anything ran
            self.record_failure(job, 78, verdict, claimed)
            return True
        try:
            self.execute(job)
        except Exception as error:  # noqa: BLE001 - recorded on the job; the lane goes on
            environment = isinstance(error, ENV_ERRORS)
            print(f"job {job}: {error!r}", file=sys.stderr, flush=True)
            self.record_failure(job, 75 if environment else 2,
                                (f"节点环境错误，任务中止（可 retry）：{error}" if environment
                                 else f"worker 内部错误，任务中止：{error!r}"), claimed)
            if environment:
                raise  # back off before the next job: the node is likely still short (e.g. disk full)
            return True
        os.remove(claimed)
        return True

    def record_failure(self, job, code, reason, claimed):
        """Mark a claimed job FAILED. When even that write fails (ENOSPC) keep the claim and retry on every round."""
        self.unrecorded[job] = (code, reason, claimed)
        self.flush_unrecorded()

    def flush_unrecorded(self):
        for job, (code, reason, claimed) in list(self.unrecorded.items()):
            try:
                state = self.q.read(job).get("state")
            except CIError:
                state = None  # the job directory is gone (cleaned); nothing to record
            if state is not None and state not in ("SUCCEEDED", "FAILED", "CANCELLED", "UNKNOWN"):
                self.q.update(job, state="FAILED", exit_code=code, reason=reason, phase=None, finished_at=now(),
                              waiting_for=None)
            del self.unrecorded[job]
            try:
                os.remove(claimed)
            except FileNotFoundError:
                pass

    def fault(self, error):
        """An environment fault outside any job's own handling: log it, publish it for the lane health, ask for room
        when the disk is full, and back off (15 s doubling to 5 min) inside the running unit."""
        self.faults += 1
        self.fault_since = self.fault_since or now()
        delay = min(FAULT_BACKOFF[0] * 2 ** (self.faults - 1), FAULT_BACKOFF[1])
        print(f"worker {UNIT}: environment fault #{self.faults}: {error!r}; retry in {delay} s", file=sys.stderr,
              flush=True)
        try:
            lanes.atomic_write(os.path.join(lanes.state_dir(self.cfg), f"fault-{UNIT}.json"),
                               json.dumps(dict(unit=UNIT, lane=LANE, slot=SLOT, error=repr(error), count=self.faults,
                                               since=self.fault_since, at=now(),
                                               retry_in=delay), ensure_ascii=False))
        except Exception:  # noqa: BLE001 - publishing is best effort (the disk may be the fault)
            pass
        if getattr(error, "errno", None) == errno.ENOSPC:
            try:
                envguard.request_cleanup(self.cfg, f"worker {UNIT}: {error}",
                                         say=lambda text: print(text, file=sys.stderr, flush=True))
            except Exception:  # noqa: BLE001
                pass
        time.sleep(delay)
        try:
            self.recover()
        except Exception as again:  # noqa: BLE001
            print(f"worker {UNIT}: recover after fault failed: {again!r}", file=sys.stderr, flush=True)

    def fault_cleared(self):
        if not self.faults:
            return
        self.faults, self.fault_since = 0, None
        try:
            os.remove(os.path.join(lanes.state_dir(self.cfg), f"fault-{UNIT}.json"))
        except OSError:
            pass

    def admit(self, job, stage, step=None):
        """Resource preflight before a job starts (OPS-05; envguard): memory headroom in the Kailo cgroups, free space
        on the scratch NVMe, the CI cache filesystem and the 4T disk. Short of room: remove leftovers of finished jobs,
        ask for the regular cleanup (retention: slot caps, idle roots, builder prune) and keep the job queued with the
        reason in its status (`waiting_for`); it never starts only to fail half-way. Returns True to start, False to
        wait, or the refusal text when the configuration itself cannot work (no amount of waiting would help)."""
        name = self.rc["name"]
        problems = envguard.config_problems(self.cfg, name, step if stage == "check-step" else None, stage)
        if problems:
            return "预检：环境配置不达标（未开跑）：" + "；".join(problems)
        short, facts = envguard.shortages(self.cfg, name, stage, step if stage == "check-step" else None,
                                          scratch=self.tmp_root)
        if not short:
            if self.waiting_since:
                self.waiting_since = None
            envguard.drop(self.cfg, os.getpid())  # its waiting record; check.sh's preflight reserves from here
            return True
        # Queued for room: dev-checks see a CI job waiting and yield (envguard.ci_waiting), as they do to check.sh's
        # own preflights. Without this record a lane short of room kept retrying while new dev-checks were admitted
        # (2026-12-05: B12's verify and release queued 30+ minutes behind three).
        need = envguard.step_memory(envguard.admission(self.cfg, name), stage, step if stage == "check-step" else None)
        envguard.mark_waiting(self.cfg, os.getpid(), need, f"{stage}:{step or ''}")
        if not self.waiting_since:
            self.waiting_since = now()
            envguard.sweep(self.cfg, say=lambda text: print(text, file=sys.stderr, flush=True))
        cleanup = None
        if any(kind == "disk" for kind, _ in short):
            # Coalesced across slots (min_interval); not waited for here, the next admission round sees its effect.
            envguard.request_cleanup(self.cfg, "admission: " + "; ".join(t for _, t in short),
                                     say=lambda text: print(text, file=sys.stderr, flush=True))
            cleanup = envguard.last_cleanup(self.cfg).get("finished_at")
        self.q.update(job, waiting_for=dict(facts, short=[t for _, t in short], since=self.waiting_since,
                                            last_cleanup=cleanup,
                                            # kept for readers of the earlier flat fields
                                            disk_required=facts["disks"]["nvme"]["required"],
                                            disk_available=facts["disks"]["nvme"]["available"]))
        return False

    # -- execution -------------------------------------------------------------------------------------------
    # Stages whose failures may be the node's rather than the code's (OPS-05). A stage is retried after an environment
    # failure only when a rerun cannot change anything outside the CI node: fetch, checks and generators qualify.
    RETRYABLE = ("fetch", "docs", "check", "check-step", "gen")

    def execute(self, job_id):
        job = Job(self, job_id)
        self.use_repo(job.status.get("repo"))
        job.update(state="RUNNING", started_at=now(), worker_pid=os.getpid(), worker_slot=SLOT, waiting_for=None)
        stage = job.status["stage"]
        policy = self.cfg.get("env_retry") or {}
        retries = int(policy.get("max", 1)) if stage in self.RETRYABLE else 0
        attempt = 0
        try:
            while True:
                offset, ooms = job.log_size(), envguard.check_oom_kills(self.cfg, job.status.get("repo"))
                job.tmp_job = os.path.join(job.tmp, "tmp")
                os.makedirs(job.tmp_job, exist_ok=True)
                failure = None
                try:
                    handler = getattr(self, "stage_" + stage.replace("-", "_"))
                    handler(job)
                except CIError as error:
                    failure = error
                except Exception as error:  # noqa: BLE001 - every failure must land in status
                    job.say(f"internal error: {error!r}")
                    failure = CIError(f"internal error: {error}", code=2)
                finally:
                    for fn in reversed(job.cleanup):
                        try:
                            fn()
                        except Exception as error:  # noqa: BLE001
                            job.say(f"cleanup failed: {error!r}")
                    job.cleanup = []
                    shutil.rmtree(job.tmp, ignore_errors=True)
                if failure is None:
                    note = f"（环境重试 {attempt} 次后成功）" if attempt else ""
                    job.update(state="SUCCEEDED", exit_code=0, reason=note, phase=None, finished_at=now())
                    return
                if failure.code == 130:
                    job.say(str(failure))
                    job.update(state="CANCELLED", exit_code=130, reason=str(failure), phase=None, finished_at=now())
                    return
                job.say(str(failure))
                signature = envguard.classify(envguard.read_tail(os.path.join(job.dir, "log.txt"), offset),
                                              envguard.check_oom_kills(self.cfg, job.status.get("repo")) - ooms,
                                              self.env_patterns(policy))
                if signature and attempt < retries and not job.cancelled():
                    attempt += 1
                    job.say(f"===== 环境失败（{signature}）：清理后自动重试（第 {attempt} 次） =====")
                    history = list(job.status.get("env_retry") or []) + [dict(attempt=attempt, signature=signature,
                                                                                 failed=str(failure), at=now())]
                    job.update(env_retry=history, phase="环境重试", reason=f"环境重试 {attempt}：{signature}")
                    if not self.make_room(job, policy):
                        job.update(state="FAILED", exit_code=failure.code, phase=None, finished_at=now(),
                                   reason=f"{failure}（环境失败：{signature}；重试前等待资源超时）")
                        return
                    job.update(phase="环境重试", waiting_for=None)
                    continue
                reason = str(failure)
                if signature:
                    reason += f"（环境失败：{signature}；已环境重试 {attempt} 次）" if attempt else \
                        f"（环境失败：{signature}；该阶段不自动重试）"
                elif attempt:
                    reason += f"（环境重试 {attempt} 次后的代码类失败）"
                job.update(state="FAILED", exit_code=failure.code, reason=reason, phase=None, finished_at=now())
                return
        finally:
            shutil.rmtree(job.tmp, ignore_errors=True)
            job.log.close()

    @staticmethod
    def env_patterns(policy):
        """Configured signatures (env_retry.patterns: {signature: regex}) replace the built-in list when given."""
        extra = policy.get("patterns")
        return list(extra.items()) if isinstance(extra, dict) and extra else None

    def make_room(self, job, policy):
        """Before an environment retry: remove leftovers, run the regular cleanup and wait until the job's admission
        figures hold again (env_retry.wait seconds, default 2 h). False when the room never came or on cancel."""
        say = job.say
        envguard.sweep(self.cfg, say=say)
        step = (job.status.get("targets") or [None])[0] if job.status["stage"] == "check-step" else None
        deadline = now() + float(policy.get("wait", 7200))
        cleaned = False
        while True:
            short, facts = envguard.shortages(self.cfg, self.rc["name"], job.status["stage"], step,
                                              scratch=self.tmp_root)
            if not short and cleaned:
                return True
            if not cleaned:
                # Always once: a disk that filled up has to be made room on even if the failed attempt's files are gone.
                envguard.request_cleanup(self.cfg, f"env retry of {job.id[:8]}",
                                         wait=float(envguard.cleanup_spec(self.cfg)["timeout"]), say=say)
                cleaned = True
                continue
            if job.cancelled() or now() >= deadline:
                return False
            job.update(waiting_for=dict(facts, short=[t for _, t in short]))
            time.sleep(30)

    # -- source ----------------------------------------------------------------------------------------------
    def fetch(self, job):
        lock_name = "source.lock" if self.rc["default"] else f"source-{self.rc['name']}.lock"
        with open(os.path.join(self.q.root, lock_name), "a+") as lock:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
            job.run(["git", "-C", self.repo, "fetch", "--prune", "origin",
                     "+refs/heads/*:refs/remotes/origin/*"], label="git fetch")

    def require_reachable(self, job, main_only):
        commit = job.status["commit"]
        refs = ["refs/remotes/origin/main"] if main_only else \
            job.output(["git", "-C", self.repo, "for-each-ref", "--format=%(refname)", "refs/remotes/origin"]).split()
        for ref in refs:
            if subprocess.run(["git", "-C", self.repo, "merge-base", "--is-ancestor", commit, ref]).returncode == 0:
                return ref
        raise CIError(f"commit {commit[:12]} 不可从 {'origin/main' if main_only else '任何 origin 分支'} 到达",
                      code=128)

    def checkout(self, job, dest):
        commit = job.status["commit"]
        job.run(["git", "clone", "--quiet", "--shared", "--no-checkout", self.repo, dest], label="git clone")
        # The source repository is a blob-less partial clone of GitHub. Point the copy's origin at GitHub as a
        # promisor too, so blobs not yet in the shared store (branch-only files, design tree) are fetched on demand
        # instead of silently producing an incomplete tree.
        upstream = job.output(["git", "-C", self.repo, "remote", "get-url", "origin"]).strip()
        partial = subprocess.run(["git", "-C", self.repo, "config", "--get", "remote.origin.partialclonefilter"],
                                 capture_output=True).returncode == 0
        settings = [("remote.origin.url", upstream)]
        if partial:  # a full mirror (e.g. kailo-macro) needs no promisor
            settings += [("remote.origin.promisor", "true"), ("remote.origin.partialclonefilter", "blob:none")]
        for key, value in settings:
            job.run(["git", "-C", dest, "config", key, value], label="git config")
        job.run(["git", "-C", dest, "-c", "advice.detachedHead=false", "checkout", "--quiet", commit],
                label="git checkout")
        missing = job.output(["git", "-C", dest, "status", "--porcelain"]).strip()
        if missing or not os.path.exists(os.path.join(dest, self.entry)):
            raise CIError(f"检出不完整（{commit[:12]}）：源码对象缺失，GitHub 补取失败")
        # The copy keeps origin/* refs so check.sh can archive DESIGN_COMMIT (design-authority) and pinned refs.
        job.run(["git", "-C", dest, "fetch", "--quiet", self.repo, "+refs/remotes/origin/*:refs/remotes/origin/*"],
                label="git refs")
        return dest

    # -- temporary PostgreSQL --------------------------------------------------------------------------------
    def postgres(self, job):
        docker = ["docker"]
        image = self.env.get("CHECK_POSTGRES_IMAGE", "")
        try:
            # Only the default repository mirrors the production Core DB image; others use their configured image.
            prod = job.output(docker + ["inspect", "-f", "{{.Image}}", f"{self.cfg['compose_project']}-core-db-1"]
                              ).strip() if self.rc["default"] else ""
            if prod:
                image = prod
        except subprocess.CalledProcessError:
            pass
        if not image:
            raise CIError("没有可用的临时 PostgreSQL 镜像（生产 core-db 未运行且未配置 CHECK_POSTGRES_IMAGE）")
        net = f"kci-{job.id[:12]}"
        name = f"kci-pg-{job.id[:12]}"
        password = secrets.token_hex(16)
        # Not --internal: the check container shares this network and needs direct egress (kailo_nat; no proxy) for
        # package downloads. PostgreSQL publishes no ports, so it is only reachable from this per-job network.
        job.run(docker + ["network", "create", net], label="pg network")
        job.cleanup.append(lambda: subprocess.run(docker + ["network", "rm", net], capture_output=True))
        # PostgreSQL 18 images keep data under /var/lib/postgresql (their VOLUME); <=17 under .../data.
        data = self.env.get("CHECK_POSTGRES_DATA", "/var/lib/postgresql/data")
        # Sizing and server flags are per repository (environment overlay); defaults keep the original 1 CPU / 2 GiB /
        # 1 GiB tmpfs. CHECK_POSTGRES_ARGS are postgres flags (e.g. "-c fsync=off -c max_locks_per_transaction=8192"),
        # CHECK_POSTGRES_SHM the container's /dev/shm size.
        cpus = self.env.get("CHECK_POSTGRES_CPUS", "1")
        memory = self.env.get("CHECK_POSTGRES_MEMORY", "2g")
        tmpfs = self.env.get("CHECK_POSTGRES_TMPFS", "1g")
        parent = self.env.get("CHECK_CGROUP_PARENT")
        shm = self.env.get("CHECK_POSTGRES_SHM")  # parallel queries and many test databases outgrow docker's 64 MiB
        job.run(docker + ["run", "-d", "--name", name, "--network", net, "--cpus", cpus, "--memory", memory,
                          *(["--cgroup-parent", parent] if parent else []), *(["--shm-size", shm] if shm else []),
                          "--tmpfs", f"{data}:size={tmpfs}", "-e", f"POSTGRES_PASSWORD={password}",
                          image, *self.env.get("CHECK_POSTGRES_ARGS", "").split()], label="pg start")

        def remove():
            subprocess.run(docker + ["rm", "-f", "-v", name], capture_output=True)
            job.update(postgres=dict(job.status.get("postgres") or {}, cleaned_up=True))
        job.cleanup.append(remove)
        for _ in range(60):
            if subprocess.run(docker + ["exec", name, "pg_isready", "-U", "postgres"], capture_output=True).returncode == 0:
                break
            time.sleep(1)
        else:
            raise CIError("临时 PostgreSQL 未就绪")
        version = job.output(docker + ["exec", name, "postgres", "--version"]).strip()
        job.update(postgres=dict(image_id=image, version=version, cleaned_up=False))
        return net, f"postgres://postgres:{password}@{name}:5432/postgres"

    def check_env(self, job, network=None, database_url=None):
        env = dict(CHECK_CPUS=self.env.get("CHECK_CPUS", "4"), CHECK_MEMORY=self.env.get("CHECK_MEMORY", "16g"),
                   CHECK_NETWORK=network or self.env.get("CHECK_NETWORK", "bridge"),
                   CHECK_CACHE_ROOT=self.env.get("CHECK_CACHE_ROOT", "/var/lib/kailo-ci/check-cache"),
                   CHECK_SOURCE_REF=job.status["commit"], CHECK_SLOT=SLOT,
                   # OPS-05: the job (peaks log), its repository and the resource preflight check.sh runs before the job
                   # and before its test phase (envguard.py preflight ...; exit 75 short, 78 configuration)
                   CHECK_JOB=job.id, CHECK_REPO=self.rc["name"],
                   CHECK_PREFLIGHT=os.path.join(HERE, "envguard.py"))
        if database_url:
            env["DATABASE_URL"] = database_url
        return env

    # -- stages ----------------------------------------------------------------------------------------------
    def stage_fetch(self, job):
        self.fetch(job)
        self.require_reachable(job, main_only=True)
        self.prepare_tree(job)

    def prepare_tree(self, job):
        commit = job.status["commit"]
        base = os.path.join(self.sources, commit)
        apps = os.path.join(base, "apps")
        if not os.path.exists(os.path.join(base, "ready.json")):
            shutil.rmtree(base, ignore_errors=True)
            os.makedirs(base)
            self.checkout(job, apps)
            ready = os.path.join(base, "ready.json")
            with open(ready, "w", encoding="utf-8") as sink:
                json.dump(dict(commit=commit, job=job.id, prepared_at=now()), sink)
        return apps

    def stage_docs(self, job):
        self.fetch(job)
        self.require_reachable(job, main_only=False)
        work = self.checkout(job, os.path.join(job.tmp, "apps"))
        job.run(["bash", "tools/check.sh", "--docs-only"], cwd=work, env=self.check_env(job), label="check-docs")

    def stage_check_step(self, job):
        self.fetch(job)
        self.require_reachable(job, main_only=False)
        step = job.status["targets"][0]
        work = self.checkout(job, os.path.join(job.tmp, "apps"))
        if not self.rc["default"]:
            # Other repositories own their steps in check_entry (`<entry> <step> [arg]`); the CI only adds a
            # temporary PostgreSQL for the steps listed in postgres_steps.
            name, _, arg = step.partition(":")
            if name in self.IMAGE_STEPS:
                self.warm_bases(job, work)
            net = url = None
            if name in self.rc.get("postgres_steps", []):
                net, url = self.postgres(job)
            job.run(["bash", self.entry, name, *([arg] if arg else [])], cwd=work,
                    env=self.check_env(job, net, url), label=f"check {step}")
            return
        if step in ("migrate", "verify"):
            net, url = self.postgres(job)
            env = self.check_env(job, net, url)
            if step == "verify":
                job.run(["bash", "tools/check.sh", "migrate"], cwd=work, env=env, label="check migrate")
            job.run(["bash", "tools/check.sh", step], cwd=work, env=env, label=f"check {step}")
        else:
            job.run(["bash", "tools/check.sh", step], cwd=work, env=self.check_env(job), label=f"check {step}")

    # Steps that build images (kailo/deploy/up.sh): their pinned base images are fetched through the node's pull-through
    # cache before the build starts, so a new base (B12: speaches, LiveKit, ntfy, the observability stack) is not pulled
    # half-way through a release at whatever speed the upstream gives (2026-12-05: a 634 MB ghcr.io layer at ~0.3 MB/s,
    # then a digest mismatch, failed B12's release). Cached ones cost a manifest lookup each.
    IMAGE_STEPS = ("release", "full")

    def warm_bases(self, job, work):
        script = os.path.join(HERE, "registry-mirror.sh")  # install.sh: tools/ci/registry-mirror/setup.sh
        if os.path.exists(script):
            job.run(["bash", script, "warm", work], label="warm base images")
        else:
            job.say("warm base images: registry-mirror.sh is not installed; base images are pulled during the build")

    def stage_check(self, job):
        self.fetch(job)
        self.require_reachable(job, main_only=True)
        apps = self.prepare_tree(job)
        net, url = self.postgres(job)
        work = self.checkout(job, os.path.join(job.tmp, "apps"))
        job.run(["bash", "tools/check.sh", "--full"], cwd=work, env=self.check_env(job, net, url), label="check full")
        diff = job.output(["git", "-C", apps, "status", "--porcelain"])
        with open(os.path.join(self.cfg["sources"], job.status["commit"], "check.json"), "w", encoding="utf-8") as s:
            json.dump(dict(commit=job.status["commit"], job=job.id, diff=diff), s)

    def stage_gen(self, job):
        self.fetch(job)
        self.require_reachable(job, main_only=False)
        work = self.checkout(job, os.path.join(job.tmp, "apps"))
        if not self.rc["default"]:
            return self.gen_repo(job, work)
        # check.sh `status` builds/loads the check SDK image and prints its immutable ID.
        job.run(["bash", "tools/check.sh", "status"], cwd=work, env=self.check_env(job), label="check sdk")
        recipe = hashlib.sha256(open(os.path.join(work, "tools/check.Dockerfile"), "rb").read()).hexdigest()
        image = job.output(["docker", "image", "inspect", "-f", "{{.Id}}", f"local/kailo-check:{recipe}"]).strip()
        cache = self.check_env(job)["CHECK_CACHE_ROOT"]
        os.makedirs(os.path.join(cache, "home"), exist_ok=True)
        base = ["docker", "run", "--rm", "--network", "bridge", "--cpus", "2", "--memory", "8g",
                "--user", f"{os.getuid()}:{os.getgid()}", "-v", f"{work}:/workspace/apps", "-v", f"{cache}:/cache",
                "-w", "/workspace/apps", "-e", "HOME=/cache/home", "-e", "npm_config_cache=/cache/npm", image]
        job.run(base + ["bash", "tools/gen.sh"], label="gen")
        job.run(base + ["bash", "tools/gen.sh", "--check"], label="gen --check")
        if os.path.exists(os.path.join(work, "tools/gen-platform-i18n.py")):
            job.run(base + ["python3", "tools/gen-platform-i18n.py"], label="gen i18n")
        changed = [line[3:] for line in job.output(["git", "-C", work, "status", "--porcelain"]).splitlines()]
        patch = job.output(["git", "-C", work, "diff"])
        bundle = os.path.join(self.cfg.get("artifacts", "/var/lib/kailo-ci/artifacts"), job.id, "gen.tar.gz")
        os.makedirs(os.path.dirname(bundle), exist_ok=True)
        files = ["core/crates/contracts/src/generated/contracts.rs", "worker/internal/contracts/generated/contracts.go",
                 "client-kit/ts/contracts/src/generated/contracts.ts",
                 "client-kit/dart/lib/shared/contracts/generated/contracts.dart"]
        files += [c for c in changed if c not in files]
        manifest = dict(commit=job.status["commit"], job=job.id, image_id=image, changed=changed, validation="gen.sh --check ok",
                        files={f: hashlib.sha256(open(os.path.join(work, f), "rb").read()).hexdigest()
                               for f in files if os.path.isfile(os.path.join(work, f))})
        with tarfile.open(bundle, "w:gz") as tar:
            for f in manifest["files"]:
                tar.add(os.path.join(work, f), arcname=f"files/{f}")
            for name, data in (("changes.patch", patch), ("manifest.json", json.dumps(manifest, indent=1))):
                path = os.path.join(job.tmp, name)
                with open(path, "w", encoding="utf-8") as sink:
                    sink.write(data)
                tar.add(path, arcname=name)
        digest = hashlib.sha256(open(bundle, "rb").read()).hexdigest()
        job.update(artifact=dict(path=bundle, sha256=digest), artifacts_path=os.path.dirname(bundle))

    def gen_repo(self, job, work):
        """Generated files of a non-default repository: `<check_entry> gen` regenerates them in the fixed checkout (with
        a temporary PostgreSQL when gen is in postgres_steps); the CI packs the resulting diff. Same artifact layout as
        the default repository: files/<path>, changes.patch (binary git diff, new and deleted files included),
        manifest.json. The developer applies the patch and pushes it; the CI never writes to GitHub."""
        net = url = None
        if "gen" in self.rc.get("postgres_steps", []):
            net, url = self.postgres(job)
        target = (job.status.get("targets") or [None])[0]
        job.run(["bash", self.entry, "gen", *([target] if target else [])], cwd=work,
                env=self.check_env(job, net, url), label=f"gen {target}" if target else "gen")
        job.run(["git", "-C", work, "add", "--all"], label="git add")
        changed = job.output(["git", "-C", work, "diff", "--cached", "--name-only"]).splitlines()
        patch = job.output(["git", "-C", work, "diff", "--cached", "--binary"])
        image_file = os.path.join(work, ".git", "kailo-image")
        image = open(image_file, encoding="utf-8").read().strip() if os.path.exists(image_file) else ""
        bundle = os.path.join(self.cfg.get("artifacts", "/var/lib/kailo-ci/artifacts"), job.id, "gen.tar.gz")
        os.makedirs(os.path.dirname(bundle), exist_ok=True)
        manifest = dict(repo=self.rc["name"], commit=job.status["commit"], job=job.id, image_id=image, changed=changed,
                        generator=target or "default",
                        validation=f"{self.entry} gen{' ' + target if target else ''} ok",
                        files={f: hashlib.sha256(open(os.path.join(work, f), "rb").read()).hexdigest()
                               for f in changed if os.path.isfile(os.path.join(work, f))})
        with tarfile.open(bundle, "w:gz") as tar:
            for f in manifest["files"]:
                tar.add(os.path.join(work, f), arcname=f"files/{f}")
            for name, data in (("changes.patch", patch), ("manifest.json", json.dumps(manifest, indent=1))):
                path = os.path.join(job.tmp, name)
                with open(path, "w", encoding="utf-8") as sink:
                    sink.write(data)
                tar.add(path, arcname=name)
        digest = hashlib.sha256(open(bundle, "rb").read()).hexdigest()
        job.say(f"gen: {len(changed)} changed file(s)")
        job.update(artifact=dict(path=bundle, sha256=digest), artifacts_path=os.path.dirname(bundle), changed=changed)

    def stage_build(self, job):
        self.fetch(job)
        self.require_reachable(job, main_only=True)
        # The job's repository's targets (repo_config: the top-level build_targets for the default repository, its own
        # build_targets for the others; submit() validated the names against the same view).
        targets = self.rc["build_targets"]
        artifacts = os.path.join(self.cfg.get("artifacts", "/var/lib/kailo-ci/artifacts"), job.id)
        os.makedirs(os.path.join(artifacts, "dist"), exist_ok=True)
        diffs = []
        for target in job.status["targets"]:
            spec = targets.get(target, {}) if isinstance(targets, dict) else {}
            work = self.checkout(job, os.path.join(job.tmp, f"apps-{target}"))
            env = dict(spec.get("environment") or {})
            if self.rc["default"]:
                command = spec.get("command") or (["tools/release.sh"] if target == "core-worker"
                                                  else ["tools/build-upstream.sh", target])
            else:
                # Other repositories own their build entries (e.g. kailo-macro kailo/ci/build.sh <target>), registered
                # as build_targets.<target>.command, and run them with the same contract as their check steps
                # (check_env: slot, job, repository and the resource preflight check.sh honours).
                command = spec.get("command")
                if not command:
                    raise CIError(f"仓库 {self.rc['name']} 的构建目标 {target} 未登记 command")
                env = {**self.check_env(job), **env}
            job.run(["bash", *command], cwd=work, env=env, label=f"build {target}")
            job.say("BUILD WORKTREE STATUS")
            status = job.output(["git", "-C", work, "status", "--porcelain"])
            job.say(status or "(clean)")
            diff = job.output(["git", "-C", work, "diff"])
            job.say("GENERATED METADATA DIFF")
            job.say(diff or "(none)")
            diffs.append(diff)
            dist = os.path.join(work, "dist")
            if os.path.isdir(dist):
                for name in os.listdir(dist):
                    src = os.path.join(dist, name)
                    dst = os.path.join(artifacts, "dist", name)
                    (shutil.copytree if os.path.isdir(src) else shutil.copy2)(src, dst)
                    if name.endswith(".provenance.json"):
                        proof = os.path.join(self.cfg["release_proofs"], name)
                        os.makedirs(self.cfg["release_proofs"], exist_ok=True)
                        if os.path.exists(proof) and open(proof, "rb").read() != open(src, "rb").read():
                            raise CIError(f"release_proofs 中已有同名而内容不同的证明：{name}")
                        shutil.copy2(src, proof)
        job.update(artifacts_path=artifacts, generated_metadata_diff="".join(diffs))

    def stage_deploy(self, job):
        raise CIError("deploy 由发布入口 tools/release/kailo-release.sh 经 node.py 执行；CI 队列不再承担部署")


def main():
    worker = Worker()
    worker.loop()


if __name__ == "__main__":
    main()
