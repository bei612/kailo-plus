#!/usr/bin/env python3
"""CI 节点热目录的定时保留（07 §2.1）。由 systemd timer（kailo-ci-hot-retention.timer，每小时）以 root 执行：

  hot-retention.py --policy policy.json [--dry-run] [--json]

对 policy.json 声明的每个根（~/scratch、~/branch-core、/var/lib/kailo-ci/tmp、/var/lib/kailo-ci/branch、检查缓存、按槽位的
cargo target），逐个判定其直接子项：
  保留  任一文件 grace_seconds（2 小时）内有变化；或有进程以其为工作目录/根/可执行文件、打开或映射其中文件；
        或有容器（含已停止的）以其中路径为挂载来源；或名字是 CI 队列中未结束任务的 ID；或闲置未超过该根的 max_idle_seconds
  删除  其余（目录整体删除，软链接只删链接本身，不跟随）
活动时间：目录与软链接取 mtime，普通文件取 mtime 与 atime 的较新者（relatime 下读取每天至多更新一次 atime，
缓存只被读取也算活动；本程序只做 lstat 与列目录，不读文件内容）。

根可带 max_bytes：闲置判定后仍超过上限时，按最近活动从旧到新删除未被使用的子项（见 cap_root）。policy.docker_build_cache
给出 BuildKit 构建缓存的保留上限（可按 builder 分别设置），每轮对列出的 builder 执行 buildx prune --max-used-space（buildx 0.38 的 --keep-storage 是保留量，单用不删任何记录）。

policy.trim 列出 loop 镜像上的文件系统（ci-fs：/var/lib/kailo-ci/ci-cache.xfs 以 loop 挂在 /var/lib/kailo-ci/ci-fs）：在其中删除的
块要经 fstrim 打洞才还给 NVMe。本轮在其中删过东西，或镜像实占比文件系统已用多出 min_reclaimable_bytes（任务自己删的 target、
sccache 淘汰），即对它执行 fstrim，并把镜像实占的减少量写进报告与 status_file（trim、trim_released_bytes）。不用 discard 挂载选项：
在线 discard 把延迟摊到每次删除上（tools/ci/host-io）。

安全：进程或容器事实读不全（非 root 运行、docker 不可用）即整轮不删除；根必须是规范绝对路径且不是软链接；每个子项
在删除前重新判定。同一时刻只运行一份（flock）。输出不含文件内容，只有路径、大小与原因。
"""

import argparse
import calendar
import fcntl
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time

sys.dont_write_bytecode = True
DOCKER = ["docker"]
FSTRIM = ["/usr/sbin/fstrim"]
FSTRIM_TIMEOUT = 1800
LOCK = "/run/lock/kailo-ci-hot-retention.lock"
ACTIVE_JOB_STATES = ("QUEUED", "RUNNING", "DEPLOYING")


class RetentionError(Exception):
    pass


def load_policy(path):
    with open(path, encoding="utf-8") as stream:
        policy = json.load(stream)
    grace = policy.get("grace_seconds")
    roots = policy.get("roots")
    if not isinstance(grace, int) or grace < 3600 or not isinstance(roots, list) or not roots:
        raise RetentionError("policy：grace_seconds 必须是不少于 3600 的整数，roots 必须非空")
    seen = set()
    for root in roots:
        p, idle = root.get("path"), root.get("max_idle_seconds")
        if not isinstance(p, str) or not p.startswith("/") or os.path.normpath(p) != p or p in seen:
            raise RetentionError(f"policy：根 {p!r} 必须是唯一的规范绝对路径")
        if not isinstance(idle, int) or idle < grace:
            raise RetentionError(f"policy：{p} 的 max_idle_seconds 不得小于 grace_seconds")
        lock = root.get("lock")
        if lock is not None and (not isinstance(lock, str) or not lock.startswith("/") or _under(lock, p)):
            raise RetentionError(f"policy：{p} 的 lock 必须是根之外的绝对路径")
        cap = root.get("max_bytes")
        if cap is not None and (not isinstance(cap, int) or cap < 1 << 30):
            raise RetentionError(f"policy：{p} 的 max_bytes 必须是不少于 1 GiB 的整数")
        seen.add(p)
    if any(a != b and b.startswith(a + "/") for a in seen for b in seen):
        raise RetentionError("policy：根之间不得相互包含")
    return policy


def entry_activity(path, stop_at=None):
    """子项内最新的活动时间与占用字节（lstat，不跟随软链接）。stop_at 给定时，一旦发现不早于它的活动即提前返回。"""
    newest, size = 0.0, 0
    stack = [path]
    while stack:
        current = stack.pop()
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            continue
        size += getattr(info, "st_blocks", 0) * 512
        when = max(info.st_mtime, info.st_atime) if stat.S_ISREG(info.st_mode) else info.st_mtime
        newest = max(newest, when)
        if stop_at is not None and newest >= stop_at:
            return newest, size, True
        if stat.S_ISDIR(info.st_mode):
            try:
                with os.scandir(current) as it:
                    stack.extend(e.path for e in it)
            except (FileNotFoundError, NotADirectoryError):
                continue
    return newest, size, False


def _under(path, base):
    return path == base or path.startswith(base.rstrip("/") + "/")


def process_paths(proc="/proc"):
    """全部进程的工作目录、根、可执行文件、打开的文件与映射文件（宿主路径）。读不到其他用户的进程即报告不完整。"""
    paths, incomplete = set(), 0
    for pid in os.listdir(proc):
        if not pid.isdigit():
            continue
        base = os.path.join(proc, pid)
        for name in ("cwd", "root", "exe"):
            try:
                paths.add(os.readlink(os.path.join(base, name)))
            except (FileNotFoundError, ProcessLookupError):
                pass
            except PermissionError:
                incomplete += 1
        try:
            for fd in os.listdir(os.path.join(base, "fd")):
                try:
                    paths.add(os.readlink(os.path.join(base, "fd", fd)))
                except (FileNotFoundError, ProcessLookupError):
                    pass
        except (FileNotFoundError, ProcessLookupError):
            pass
        except PermissionError:
            incomplete += 1
        try:
            with open(os.path.join(base, "maps"), encoding="utf-8", errors="replace") as stream:
                for line in stream:
                    parts = line.split(None, 5)
                    if len(parts) == 6 and parts[5].startswith("/"):
                        paths.add(parts[5].strip())
        except (FileNotFoundError, ProcessLookupError):
            pass
        except PermissionError:
            incomplete += 1
    return {p.removesuffix(" (deleted)") for p in paths if p.startswith("/")}, incomplete


def container_paths():
    """全部容器（含已停止的）的 bind 挂载来源。docker 不可用即抛出：不完整的事实不能用于删除。"""
    r = subprocess.run(DOCKER + ["ps", "-a", "-q", "--no-trunc"], capture_output=True, text=True)
    if r.returncode:
        raise RetentionError("docker ps 失败，无法确认容器挂载")
    ids = r.stdout.split()
    if not ids:
        return set()
    r = subprocess.run(DOCKER + ["inspect", *ids], capture_output=True, text=True)
    if r.returncode:
        # 列表与 inspect 之间有容器被删除：逐个重试，删除的跳过
        found = []
        for cid in ids:
            one = subprocess.run(DOCKER + ["inspect", cid], capture_output=True, text=True)
            if one.returncode == 0:
                found += json.loads(one.stdout)
    else:
        found = json.loads(r.stdout)
    return {path for c in found for path in mount_paths(c.get("Mounts") or [])}


def mount_paths(mounts):
    """一个容器的挂载在宿主上占用的路径：各挂载的来源，以及嵌套挂载的挂载点。一个挂载的目的路径落在另一个 bind 挂载之内
    （检查容器的 /cache/target 在 /cache 之内）时，宿主上对应的位置（外层来源 + 相对路径）是它的挂载点：在宿主上删掉它，
    内核（3.18 起）会把其他挂载命名空间里挂在它上面的挂载一并卸掉。12-13 本程序把机械盘 check-cache/kailo-macro/target
    当作闲置子项删除，正在运行的 verify 的 /cache/target（NVMe 的 check-target）随之消失，测试二进制在运行中丢失。"""
    paths = {m["Source"] for m in mounts if m.get("Source")}
    binds = [(m["Destination"].rstrip("/") or "/", m["Source"]) for m in mounts
             if m.get("Type") == "bind" and m.get("Source") and m.get("Destination")]
    for m in mounts:
        dest = (m.get("Destination") or "").rstrip("/")
        for outer, source in binds:
            if dest != outer and dest.startswith(outer.rstrip("/") + "/"):
                paths.add(os.path.join(source, os.path.relpath(dest, outer)))
    return paths


def active_jobs(ci_config):
    """CI 队列中未结束任务的 ID（其 TMPDIR 子目录以任务 ID 命名）。"""
    if not ci_config or not os.path.isfile(ci_config):
        return set()
    with open(ci_config, encoding="utf-8") as stream:
        queue = json.load(stream).get("queue")
    folder = os.path.join(str(queue or ""), "jobs")
    jobs = set()
    for job in os.listdir(folder) if os.path.isdir(folder) else []:
        try:
            with open(os.path.join(folder, job, "status.json"), encoding="utf-8") as stream:
                if json.load(stream).get("state") in ACTIVE_JOB_STATES:
                    jobs.add(job)
        except (OSError, ValueError):
            continue
    return jobs


def decide(entry, *, now, grace, max_idle, in_use, jobs, activity=entry_activity):
    """一个直接子项的判定 → (动作, 原因, 字节)。动作为 keep 或 delete。纯函数（活动时间由 activity 提供）。"""
    real = os.path.realpath(entry) if not os.path.islink(entry) else entry
    name = os.path.basename(entry)
    if name in jobs:
        return "keep", "CI 队列中未结束的任务", 0
    holders = [p for p in in_use if _under(p, real) or _under(p, entry)]
    if holders:
        return "keep", f"被进程或容器使用（{len(holders)} 处）", 0
    newest, size, stopped = activity(entry, now - max(grace, max_idle))
    if stopped or newest >= now - grace:
        return "keep", "2 小时内有活动" if newest >= now - grace else "未超过闲置期限", 0
    return "delete", f"{int((now - newest) // 3600)} 小时无活动", size


def remove(path):
    """删除一个子项：软链接只删链接；目录整体删除，只读子目录（如 go module cache）先补写权限。"""
    if os.path.islink(path) or not os.path.isdir(path):
        os.unlink(path)
        return

    def fix(func, target, _exc):
        parent = os.path.dirname(target)
        os.chmod(parent, os.lstat(parent).st_mode | stat.S_IWUSR | stat.S_IXUSR)
        if os.path.isdir(target) and not os.path.islink(target):
            os.chmod(target, os.lstat(target).st_mode | stat.S_IWUSR | stat.S_IXUSR)
        func(target)
    shutil.rmtree(path, onerror=fix)


def run(policy, *, dry_run, now=None, facts=None):
    now = time.time() if now is None else now
    grace = policy["grace_seconds"]
    if facts is None:
        procs, incomplete = process_paths()
        try:
            mounts = container_paths()
        except (RetentionError, OSError, ValueError) as error:
            mounts, incomplete = set(), incomplete + 1
            say(f"容器挂载读不全：{error}")
        facts = dict(in_use=procs | mounts, incomplete=incomplete, jobs=active_jobs(policy.get("ci_config")))
    report = dict(at=now, dry_run=dry_run, roots=[], deleted=[], kept=[], freed_bytes=0,
                  incomplete=facts["incomplete"])
    if facts["incomplete"] and not dry_run:
        report["aborted"] = f"进程或容器事实读不全（{facts['incomplete']} 处），本轮不删除"
        return report
    for root in policy["roots"]:
        path = root["path"]
        if not os.path.isdir(path) or os.path.islink(path) or os.path.realpath(path) != path:
            report["roots"].append(dict(path=path, state="缺失或不是规范目录，跳过"))
            continue
        with RootLock(root.get("lock")) as free:
            if not free:
                report["roots"].append(dict(path=path, state="锁被占用（有任务在用），跳过"))
                continue
            report["roots"].append(dict(path=path, state="已检查"))
            scan_root(root, path, report, facts, dry_run, now, grace)
    return report


class RootLock:
    """根的 lock（如 check-target 的 slot<N>.lock）：检查任务全程持有（flock）；保留只在不等待就拿到时处理该根。
    只读打开、不创建：锁文件由检查任务以 CI 用户创建，root 创建的文件会让它之后打不开。"""

    def __init__(self, path):
        self.path, self.fd = path, None

    def __enter__(self):
        if not self.path:
            return True
        try:
            self.fd = os.open(self.path, os.O_RDONLY)
        except FileNotFoundError:
            return True  # no job has used this slot yet
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True

    def __exit__(self, *exc):
        if self.fd is not None:
            os.close(self.fd)  # releases the flock
        return False


def scan_root(root, path, report, facts, dry_run, now, grace):
    for name in sorted(os.listdir(path)):
        entry = os.path.join(path, name)
        action, reason, size = decide(entry, now=now, grace=grace, max_idle=root["max_idle_seconds"],
                                      in_use=facts["in_use"], jobs=facts["jobs"])
        if action == "keep":
            report["kept"].append(dict(path=entry, reason=reason))
            continue
        if not dry_run:
            try:
                remove(entry)
            except OSError as error:
                report["kept"].append(dict(path=entry, reason=f"删除失败：{error.strerror}"))
                continue
        report["deleted"].append(dict(path=entry, bytes=size, reason=reason))
        report["freed_bytes"] += size
    if root.get("max_bytes"):
        cap_root(path, root["max_bytes"], report, facts, dry_run)


def cap_root(path, cap, report, facts, dry_run):
    """容量上限：闲置判定之后，根下剩余子项合计超过 max_bytes 时，按最近活动从旧到新删除，直到不超过上限。
    被进程或容器使用、属于未结束任务的子项不删（正在跑的检查任务的 target 目录由其 cargo/rustc 进程持有）；
    不看 2 小时宽限，否则连续有任务时上限永远不生效。"""
    gone = {d["path"] for d in report["deleted"]}
    entries = []
    for name in sorted(os.listdir(path)) if os.path.isdir(path) else []:
        entry = os.path.join(path, name)
        if entry in gone:
            continue
        newest, size, _ = entry_activity(entry)
        real = os.path.realpath(entry) if not os.path.islink(entry) else entry
        held = name in facts["jobs"] or any(_under(p, real) or _under(p, entry) for p in facts["in_use"])
        entries.append((newest, size, entry, held))
    total = sum(size for _, size, _, _ in entries)
    for newest, size, entry, held in sorted(entries):
        if total <= cap:
            break
        if held:
            continue
        if not dry_run:
            try:
                remove(entry)
            except OSError as error:
                report["kept"].append(dict(path=entry, reason=f"删除失败：{error.strerror}"))
                continue
        total -= size
        report["deleted"].append(dict(path=entry, bytes=size, reason=f"超过容量上限 {cap / 2**30:.0f} GiB，最久未用"))
        report["freed_bytes"] += size


def prune_build_cache(policy, report, dry_run):
    """BuildKit 构建缓存上限（policy.docker_build_cache）：对每个 builder 执行 buildx prune --max-used-space
    （按最久未用删到上限以下；--keep-storage 在 buildx 0.38 是 --reserved-space 的旧名，单用时什么都不删）。
    builders 的元素是 builder 名（用 keep_storage），或 {"name", "keep_storage"}（该 builder 自己的上限，
    例如状态目录在大容量盘上的 builder 可以留得更多）。只作用于 DOCKER_HOST 指向的 dockerd（unit 里固定为 Kailo dockerd）。"""
    spec = policy.get("docker_build_cache")
    if not spec:
        return
    for item in spec.get("builders", ["default"]):
        builder, keep = (item, spec["keep_storage"]) if isinstance(item, str) else \
            (item["name"], item.get("keep_storage", spec["keep_storage"]))
        argv = DOCKER + ["buildx", "prune", "--force", "--builder", builder, "--max-used-space", keep]
        if dry_run:
            report.setdefault("build_cache", []).append(dict(builder=builder, keep_storage=keep, state="dry-run"))
            continue
        r = subprocess.run(argv, capture_output=True, text=True)
        state = "ok" if r.returncode == 0 else f"失败：{(r.stderr or r.stdout).strip()[-200:]}"
        report.setdefault("build_cache", []).append(dict(builder=builder, keep_storage=keep, state=state))


def superseded_images(images, used, *, prefixes, keep_newest, min_age, now):
    """Tags to remove: under one of prefixes, not used by any container (stopped ones included), older than min_age
    seconds, and not among the keep_newest most recent tags of their repository (a rollback target stays)."""
    by_repo = {}
    for image in images:
        repo = image["ref"].rsplit(":", 1)[0]
        if any(repo.startswith(p) for p in prefixes):
            by_repo.setdefault(repo, []).append(image)
    out = []
    for tags in by_repo.values():
        tags.sort(key=lambda i: i["created"], reverse=True)
        for image in tags[keep_newest:]:
            if image["ref"] not in used and image["id"] not in used and now - image["created"] >= min_age:
                out.append(image["ref"])
    return sorted(out)


def prune_superseded_images(policy, report, dry_run, now=None):
    """policy.superseded_images: check images get a new tag per check.Dockerfile, and nothing removed the old ones
    (2026-11-20: 23G of superseded tags on the NVMe). Only the dockerd that DOCKER_HOST names (the unit pins the Kailo
    dockerd); docker unreadable = nothing removed. The deployment's kailo/* images are not this program's: up.sh keeps the
    current and previous release and drops the rest once the release registry holds them (release_images). An image's
    Created is when its content was first built, so a cache-hit rebuild during a deployment looks a day old here
    (2026-12-19: kailo/sync-service removed between its build and the deployment's start)."""
    spec = policy.get("superseded_images")
    if not spec:
        return
    now = time.time() if now is None else now
    r = subprocess.run(DOCKER + ["images", "--no-trunc", "--format", "{{json .}}"], capture_output=True, text=True)
    c = subprocess.run(DOCKER + ["ps", "-a", "--no-trunc", "--format", "{{.Image}}"], capture_output=True, text=True)
    if r.returncode or c.returncode:
        report["images"] = dict(state="docker 不可用，跳过")
        return
    images = []
    for line in r.stdout.splitlines():
        row = json.loads(line)
        if row.get("Tag") in (None, "", "<none>"):
            continue
        created = calendar.timegm(time.strptime(row["CreatedAt"][:19], "%Y-%m-%d %H:%M:%S"))  # docker prints UTC if "CreatedAt" in row else now
        images.append(dict(ref=f'{row["Repository"]}:{row["Tag"]}', id=row["ID"], created=created))
    used = set(c.stdout.split())
    refs = superseded_images(images, used, prefixes=spec["prefixes"], keep_newest=spec.get("keep_newest", 1),
                             min_age=spec.get("min_age_seconds", 86400), now=now)
    removed = []
    for ref in refs:
        if dry_run or subprocess.run(DOCKER + ["rmi", ref], capture_output=True).returncode == 0:
            removed.append(ref)
    report["images"] = dict(state="dry-run" if dry_run else "ok", removed=removed)


class Probe:
    """文件系统事实（测试可替换）。"""

    def is_mount(self, path):
        return os.path.ismount(path)

    def device(self, path):
        return os.stat(path).st_dev

    def allocated(self, path):
        return os.stat(path).st_blocks * 512

    def used(self, path):
        st = os.statvfs(path)
        return (st.f_blocks - st.f_bfree) * st.f_frsize

    def free(self, path):
        return shutil.disk_usage(path).free

    def discard_max(self, path, mountinfo="/proc/self/mountinfo", sysfs="/sys/class/block"):
        """挂载源块设备的 queue/discard_max_bytes（0 = 不支持 discard，fstrim 无效）；读不到返回 None。"""
        source = None
        try:
            with open(mountinfo, encoding="utf-8") as stream:
                for line in stream:
                    parts = line.split()
                    if "-" not in parts[6:]:
                        continue
                    sep = parts.index("-", 6)
                    point = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), parts[4])
                    if point == path and parts[3] == "/":
                        source = parts[sep + 2]  # the last match wins (over-mounts)
        except OSError:
            return None
        if not source or not source.startswith("/dev/"):
            return None
        name = os.path.basename(os.path.realpath(source))
        for queue in (os.path.join(sysfs, name, "queue"), os.path.join(sysfs, name, "..", "queue")):
            try:
                with open(os.path.join(queue, "discard_max_bytes"), encoding="utf-8") as stream:
                    return int(stream.read().strip())
            except (OSError, ValueError):
                continue
        return None


def trim_filesystems(policy, report, dry_run, probe=None):
    """policy.trim = {filesystems: [{path, backing_file}], min_reclaimable_bytes}：loop 镜像上的文件系统删除后执行 fstrim，
    让镜像文件的空洞立即还给宿主盘（envguard 按宿主盘余量准入，不能等每小时的 fstrim.timer）。
    触发：本轮删除的子项在该文件系统上（按 st_dev，bind mount 进来的根也算），或镜像实占 − 已用 ≥ min_reclaimable_bytes。
    报告每个文件系统的 released_bytes（镜像实占的减少量，即宿主盘真正回收的字节；fstrim -v 报的是全部空闲空间，不是新回收量）。"""
    spec = policy.get("trim")
    if not spec:
        return
    probe = probe or Probe()
    threshold = int(spec.get("min_reclaimable_bytes", 4 << 30))
    report.setdefault("trim", [])
    report.setdefault("trim_released_bytes", 0)
    for fs in spec.get("filesystems", []):
        path, backing = fs["path"], fs["backing_file"]
        item = dict(path=path, backing_file=backing)
        report["trim"].append(item)
        if not probe.is_mount(path) or not os.path.isfile(backing):
            item["state"] = "未挂载或镜像文件缺失，跳过"
            continue
        dev = probe.device(path)
        deleted = 0
        for entry in report.get("deleted", []):
            try:
                if probe.device(os.path.dirname(entry["path"])) == dev:
                    deleted += 1
            except OSError:
                continue
        before, used = probe.allocated(backing), probe.used(path)
        host = os.path.dirname(backing)
        host_before = probe.free(host)
        reclaimable = max(0, before - used)
        item.update(deleted=deleted, backing_allocated_before=before, fs_used_bytes=used,
                    reclaimable_estimate=reclaimable, host_free_before=host_before)
        if not deleted and reclaimable < threshold:
            item["state"] = "无需（本轮未在其中删除，镜像实占与已用相差不足阈值）"
            continue
        if probe.discard_max(path) == 0:
            item["state"] = "块设备不支持 discard（fstrim 无法打洞），跳过"
            continue
        if dry_run:
            item["state"] = "dry-run（将执行 fstrim）"
            continue
        started = time.time()
        try:
            r = subprocess.run(FSTRIM + ["-v", path], capture_output=True, text=True, timeout=FSTRIM_TIMEOUT)
            item["state"] = "ok" if r.returncode == 0 else f"失败：{(r.stderr or r.stdout).strip()[-200:]}"
            item["fstrim"] = r.stdout.strip()[-200:]
        except (OSError, subprocess.TimeoutExpired) as error:
            item["state"] = f"失败：{error}"
        after = probe.allocated(backing)
        item.update(seconds=round(time.time() - started, 1), backing_allocated_after=after,
                    released_bytes=max(0, before - after), host_free_after=probe.free(host))
        report["trim_released_bytes"] += item["released_bytes"]


def write_status(policy, report):
    """Summary of the finished run for whoever asked for it (OPS-05: the CI worker, check.sh and kailo-dev-check request
    a run through kailo-ci-cleanup.path when a job is short of disk and wait for finished_at to pass their request)."""
    path = policy.get("status_file")
    if not path:
        return
    summary = dict(finished_at=time.time(), started_at=report["at"], freed_bytes=report["freed_bytes"],
                   deleted=len(report["deleted"]), aborted=report.get("aborted"),
                   build_cache=report.get("build_cache", []), trim=report.get("trim", []),
                   trim_released_bytes=report.get("trim_released_bytes", 0))
    directory = os.path.dirname(path)
    if not os.path.isdir(directory):
        # The request directory belongs to the CI user (the worker writes request.json there); this run is root, so a
        # directory it has to recreate takes the owner of its parent (the CI queue), not root.
        os.makedirs(directory, exist_ok=True)
        parent = os.stat(os.path.dirname(directory))
        os.chown(directory, parent.st_uid, parent.st_gid)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as sink:
        json.dump(summary, sink, ensure_ascii=False)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def say(message):
    print(message, file=sys.stderr, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--policy", default=os.path.join(os.path.dirname(os.path.realpath(__file__)), "policy.json"))
    parser.add_argument("--dry-run", action="store_true", help="只列出将删除的子项，不删除")
    parser.add_argument("--json", action="store_true", help="输出完整 JSON 报告")
    args = parser.parse_args()
    try:
        policy = load_policy(args.policy)
        os.makedirs(os.path.dirname(LOCK), exist_ok=True)
        with open(LOCK if os.access(os.path.dirname(LOCK), os.W_OK) else os.devnull, "a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                say("另一轮保留正在执行，跳过")
                return
            report = run(policy, dry_run=args.dry_run)
            if not report.get("aborted"):
                prune_build_cache(policy, report, args.dry_run)
                prune_superseded_images(policy, report, args.dry_run)
            # Trim even after an aborted round: nothing is deleted then, but blocks freed by the jobs themselves
            # (cargo, sccache eviction) still occupy the NVMe until trimmed; fstrim never touches live data.
            trim_filesystems(policy, report, args.dry_run)
            if not args.dry_run:
                write_status(policy, report)
    except (RetentionError, OSError, ValueError) as error:
        say(f"保留失败：{error}")
        sys.exit(1)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return
    verb = "将删除" if args.dry_run else "已删除"
    if report.get("aborted"):
        say(report["aborted"])
    elif report["incomplete"]:
        say(f"注意：进程或容器事实读不全（{report['incomplete']} 处）；正式运行将整轮不删除（以 root 运行）")
    for item in report["deleted"]:
        say(f"{verb} {item['path']}（{item['bytes'] / 2**30:.2f} GiB，{item['reason']}）")
    say(f"{verb} {len(report['deleted'])} 项，约 {report['freed_bytes'] / 2**30:.1f} GiB；保留 {len(report['kept'])} 项")
    for item in report.get("build_cache", []):
        say(f"构建缓存 {item['builder']}：保留上限 {item['keep_storage']}，{item['state']}")
    for item in report.get("trim", []):
        extra = f"，宿主盘回收 {item['released_bytes'] / 2**30:.1f} GiB（{item['seconds']} s）" if "released_bytes" in item else ""
        say(f"fstrim {item['path']}：{item['state']}{extra}")
    if "images" in report:
        say(f"过期镜像：{report['images']['state']}，{len(report['images'].get('removed', []))} 个 {' '.join(report['images'].get('removed', []))}")


if __name__ == "__main__":
    main()
