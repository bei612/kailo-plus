#!/usr/bin/env bash
# ci-fs: the loop XFS on the NVMe that holds the kailo-macro CI target slots, sccache and kailo-dev-check
# (/var/lib/kailo-ci/ci-cache.xfs mounted at /var/lib/kailo-ci/ci-fs, binds in /etc/fstab; CI-CD 手册「IO 隔离」「NVMe 容量预算」).
#
# Why: the image is sparse; its file size is the most it can ever take from the NVMe. At 240G beside ~90G of real free
# space it over-committed the disk, and the NVMe filled up twice on 2026-11-28 (PostgreSQL PANIC, Kafka stopped). XFS
# cannot shrink, so the budget size (config.json capacity.stores.ci-fs.cap) needs a new, smaller image; it can grow
# online later (grow). The new file system is mounted with project quotas, one per tree, so one runaway tree (a whole
# workspace test build) fails with ENOSPC inside its own tree instead of filling the image for everyone.
#
# Usage (CI node, as root or a user with sudo -n; from a checkout of kailo-plus):
#   ci-fs.sh plan [SIZE]       read-only: image, use per tree, NVMe free space, what prepare needs, who uses ci-fs
#   ci-fs.sh prepare [SIZE]    no impact on running jobs: sparse SIZE image ci-cache.new.xfs (default 700G), mkfs.xfs,
#                              mounted at ci-fs.new with prjquota, tree skeleton, project quotas, sccache copied (idle IO)
#   ci-fs.sh switch            IDLE WINDOW (refuses otherwise): queue paused, no job, no kailo-dev-check container, nothing
#                              using ci-fs; final sccache sync, unmount old binds + image, swap the files (old kept as
#                              ci-cache.old.xfs), fstab gains prjquota (backup first), mount, direct I/O, verify
#   ci-fs.sh verify            mounts, binds, direct I/O, discard, quotas, image size
#   ci-fs.sh finalize          delete ci-cache.old.xfs (after a CI job and a kailo-dev-check passed on the new image)
#   ci-fs.sh rollback          IDLE WINDOW: back to ci-cache.old.xfs and the fstab backup of the switch
#   ci-fs.sh grow SIZE         online: enlarge the image and the file system (raise config.json capacity.stores.ci-fs.cap with it)
#   ci-fs.sh quota TREE SIZE   online: set a tree's hard limit (e.g. check-target/slot2 58g for a second CI slot)
#   ci-fs.sh status            image size / allocated, file system use, project quota report
set -Eeuo pipefail
[ "$(id -u)" = 0 ] || exec sudo -n "$0" "$@"

IMAGE=/var/lib/kailo-ci/ci-cache.xfs
MNT=/var/lib/kailo-ci/ci-fs
NEW_IMAGE=/var/lib/kailo-ci/ci-cache.new.xfs
NEW_MNT=/var/lib/kailo-ci/ci-fs.new
OLD_IMAGE=/var/lib/kailo-ci/ci-cache.old.xfs
STATE=/var/lib/kailo-ci/ci-fs-migration          # fstab backup name of the switch, logs
PAUSED=/var/lib/kailo-ci/queue/paused
CI_USER=${KAILO_CI_USER:-ubuntu}
LIVE_RESERVE_GB=${LIVE_RESERVE_GB:-40}           # never prepare into the deployment's reserve (capacity.live_reserve)
DEFAULT_SIZE=700G
# The binds of /etc/fstab on top of ci-fs, in mount order (unmounted in reverse).
BINDS=(/var/lib/kailo-ci/check-target/kailo-macro /var/lib/kailo-ci/sccache/kailo-macro
  /volumes/data/kailo/capacity/ci/check-cache/kailo-macro/sccache)
# Project quotas: tree (relative to the mount), project id, hard limit. The soft caps that keep each tree below it are
# CHECK_SLOT_CAP_GB / CHECK_RELEASE_CAP_GB (check.sh), CHECK_SCCACHE_SIZE (sccache), dev_check.target_cap_gb and
# test_target_cap_gb, enforced again hourly by hot-retention (policy.json max_bytes); the quota is the backstop. The
# tree directories are never removed (check.sh and the retention delete inside them), so they keep their project.
# 2026-11-29 on the dedicated Kailo disk: two CI slots (a verify grows one to ~90G; 125g = 1.3 x the largest run peak), release 40G, sccache 60G,
# three kailo-dev-check slots of 72G.
QUOTAS=(
  "check-target/slot1 7101 125g"
  "check-target/slot2 7102 125g"
  "check-target/slot3 7103 2g"
  "check-target/release 7104 48g"
  "sccache 7110 66g"
  "dev-check 7120 220g"
)

die() { printf 'ci-fs: %s\n' "$*" >&2; exit 2; }
say() { printf 'ci-fs: %s\n' "$*" >&2; }
gib() { echo $(( $1 >> 30 )); }
bytes() { numfmt --from=iec "$(printf '%s' "$1" | tr a-z A-Z | sed 's/B$//; s/I$//')"; }
allocated() { echo $(( $(stat -c %b "$1") * $(stat -c %B "$1") )); }
nvme_free() { df -B1 --output=avail /var/lib/kailo-ci | tail -1 | tr -dc 0-9; }
unit_of() { systemd-escape -p --suffix=mount "$1"; }
loopdev() { findmnt -no SOURCE "$1" 2>/dev/null; }

users_of() {  # processes and containers that use the file system mounted at $1 (any path, any mount namespace)
  local m=$1 out
  out=$(fuser -vm "$m" 2>&1 | awk 'NR>1 && $0 !~ /kernel/' || true)
  [ -n "$out" ] && printf 'processes:\n%s\n' "$out"
  out=$(DOCKER_HOST=unix:///run/kailo-docker/docker.sock docker ps -q 2>/dev/null \
    | xargs -r env DOCKER_HOST=unix:///run/kailo-docker/docker.sock docker inspect \
        -f '{{.Name}}{{range .Mounts}} {{.Source}}{{end}}' 2>/dev/null \
    | grep -E " ($MNT|/var/lib/kailo-ci/check-target|/var/lib/kailo-ci/sccache|/volumes/data/kailo/capacity/ci/check-cache/kailo-macro/sccache)" || true)
  [ -n "$out" ] && printf 'containers:\n%s\n' "$out"
  return 0
}

running_jobs() {  # CI jobs in RUNNING / DEPLOYING (queue status files)
  python3 -I - <<'PY'
import json, os
root = "/var/lib/kailo-ci/queue/jobs"
for job in sorted(os.listdir(root)) if os.path.isdir(root) else []:
    try:
        state = json.load(open(os.path.join(root, job, "status.json"))).get("state")
    except (OSError, ValueError):
        continue
    if state in ("RUNNING", "DEPLOYING"):
        print(job[:12], state)
PY
}

tree_sizes() {  # du of each quota tree under $1
  local root=$1 line tree
  for line in "${QUOTAS[@]}"; do
    read -r tree _ _ <<<"$line"
    [ -d "$root/$tree" ] && printf '  %-22s %6s\n' "$tree" "$(du -sx -BG "$root/$tree" 2>/dev/null | cut -f1)"
  done
  for tree in "$root"/*; do
    [ -e "$tree" ] || continue
    case " ${QUOTAS[*]} " in *" ${tree#"$root"/} "*) continue ;; esac
    case "${tree#"$root"/}" in check-target) continue ;; esac
    printf '  %-22s %6s  (no quota)\n' "${tree#"$root"/}" "$(du -sx -BG "$tree" 2>/dev/null | cut -f1)"
  done
}

cmd_plan() {
  local size=${1:-$DEFAULT_SIZE} want sccache free
  want=$(bytes "$size")
  printf 'image %s: size %sG, allocated %sG; file system used %sG of %sG\n' "$IMAGE" "$(gib "$(stat -c %s "$IMAGE")")" \
    "$(gib "$(allocated "$IMAGE")")" "$(df -BG --output=used "$MNT" | tail -1 | tr -dc 0-9)" \
    "$(df -BG --output=size "$MNT" | tail -1 | tr -dc 0-9)"
  echo "use per tree:"; tree_sizes "$MNT"
  sccache=$(du -sx -B1 "$MNT/sccache" | cut -f1)
  free=$(nvme_free)
  printf 'NVMe free %sG; prepare writes the sccache copy (%sG) into a %sG sparse image: free after prepare ~%sG (reserve %sG)\n' \
    "$(gib "$free")" "$(gib "$sccache")" "$(gib "$want")" "$(gib $(( free - sccache )))" "$LIVE_RESERVE_GB"
  printf 'after switch + finalize (old image deleted): NVMe free ~%sG\n' "$(gib $(( free + $(allocated "$IMAGE") - sccache )))"
  [ $(( free - sccache )) -gt $(( (LIVE_RESERVE_GB + 2) << 30 )) ] && echo "prepare: enough room" \
    || echo "prepare: NOT enough room (free space would fall into the live reserve)"
  [ -e "$NEW_IMAGE" ] && echo "prepared image present: $NEW_IMAGE ($(gib "$(stat -c %s "$NEW_IMAGE")")G)"
  [ -e "$OLD_IMAGE" ] && echo "old image still present: $OLD_IMAGE (finalize deletes it)"
  echo "idle state for switch:"
  [ -e "$PAUSED" ] && echo "  queue paused" || echo "  queue NOT paused (touch $PAUSED)"
  running_jobs | sed 's/^/  running job: /'
  users_of "$MNT" | sed 's/^/  /'
}

mount_new() {
  install -d -m 0755 "$NEW_MNT"
  mountpoint -q "$NEW_MNT" || mount -o loop,noatime,prjquota "$NEW_IMAGE" "$NEW_MNT"
  losetup --direct-io=on "$(loopdev "$NEW_MNT")"
}

set_quotas() {  # set_quotas <mount>
  local m=$1 line tree id limit
  for line in "${QUOTAS[@]}"; do
    read -r tree id limit <<<"$line"
    install -d -o "$CI_USER" -g "$CI_USER" -m 0755 "$m/$tree"
    xfs_quota -x -c "project -s -p $m/$tree $id" "$m" >/dev/null
    xfs_quota -x -c "limit -p bhard=$limit $id" "$m"
  done
}

sync_sccache() {  # sync_sccache <from mount> <to mount>
  ionice -c3 nice -n19 rsync -aHAX --numeric-ids --delete --inplace "$1/sccache/" "$2/sccache/"
}

cmd_prepare() {
  local size=${1:-$DEFAULT_SIZE} want sccache free
  want=$(bytes "$size")
  [ -e "$NEW_IMAGE" ] && die "$NEW_IMAGE exists already (plan shows it; remove it to start over: umount $NEW_MNT; rm $NEW_IMAGE)"
  sccache=$(du -sx -B1 "$MNT/sccache" | cut -f1)
  free=$(nvme_free)
  [ $(( free - sccache )) -gt $(( (LIVE_RESERVE_GB + 2) << 30 )) ] \
    || die "NVMe free $(gib "$free")G - sccache $(gib "$sccache")G would fall into the ${LIVE_RESERVE_GB}G live reserve"
  [ "$want" -lt "$(stat -c %s "$IMAGE")" ] || say "note: $size is not smaller than the current image"
  install -d -m 0700 "$STATE"
  truncate -s "$want" "$NEW_IMAGE"
  chmod 0600 "$NEW_IMAGE"
  mkfs.xfs -q -K -L kailo-ci-fs "$NEW_IMAGE"
  mount_new
  install -d -o "$CI_USER" -g "$CI_USER" -m 0755 "$NEW_MNT/check-target"
  set_quotas "$NEW_MNT"
  chown --reference="$MNT/dev-check" "$NEW_MNT/dev-check"
  chown --reference="$MNT/sccache" "$NEW_MNT/sccache"
  chown --reference="$MNT/check-target" "$NEW_MNT/check-target"
  say "copying sccache ($(gib "$sccache")G, idle IO); targets and kailo-dev-check start cold (sccache rebuilds them)"
  sync_sccache "$MNT" "$NEW_MNT"
  say "prepared: $NEW_IMAGE at $NEW_MNT ($(gib "$(allocated "$NEW_IMAGE")")G allocated); next: switch in an idle window"
  xfs_quota -x -c "report -p -b -h" "$NEW_MNT"
}

require_idle() {
  local problems=0 users jobs
  [ -e "$PAUSED" ] || { say "queue not paused: touch $PAUSED and wait for running jobs"; problems=1; }
  jobs=$(running_jobs)
  [ -z "$jobs" ] || { say "jobs still running:"; printf '  %s\n' "$jobs" >&2; problems=1; }
  users=$(users_of "$MNT")
  [ -z "$users" ] || { say "ci-fs still in use (stop kailo-dev-check: tools/ci/dev-check/setup.sh remove):"; printf '%s\n' "$users" >&2; problems=1; }
  [ "$problems" = 0 ] || die "not idle; nothing changed"
}

fstab_with_prjquota() {  # print /etc/fstab with prjquota added to the ci-fs line
  awk -v img="$IMAGE" -v mnt="$MNT" '
    $1 == img && $2 == mnt && $4 !~ /(^|,)prjquota(,|$)/ { $4 = $4 ",prjquota"; found = 1 }
    $1 == img && $2 == mnt { seen = 1 }
    { print }
    END { if (!seen) exit 3 }' /etc/fstab
}

# Plain umount/mount, never `systemctl stop` of the mount units: local-fs.target Requires= them, and an explicit stop of
# a required unit propagates to the units requiring it. The kernel unmount only makes the units inactive.
stop_mounts() {
  local i
  for (( i=${#BINDS[@]}-1; i>=0; i-- )); do
    if mountpoint -q "${BINDS[i]}"; then umount "${BINDS[i]}" || return 1; fi
  done
  if mountpoint -q "$MNT"; then umount "$MNT" || return 1; fi
  for i in "${BINDS[@]}" "$MNT"; do
    if mountpoint -q "$i"; then say "$i is still mounted"; return 1; fi
  done
}

start_mounts() {  # mount ci-fs and its binds as /etc/fstab says, then direct I/O on the loop device
  local b
  systemctl daemon-reload
  mountpoint -q "$MNT" || mount "$MNT" || return 1
  for b in "${BINDS[@]}"; do mountpoint -q "$b" || mount "$b" || return 1; done
  systemctl restart kailo-ci-fs-dio.service
}

# A switch that fails after the first unmount puts the previous image and fstab back (EXIT trap of cmd_switch).
switch_abort() {
  local rc=$?
  [ "${SWITCHING:-}" = 1 ] || return 0
  say "switch failed (exit $rc); restoring the previous image and fstab"
  stop_mounts || true
  if [ -e "$OLD_IMAGE" ]; then
    [ -e "$IMAGE" ] && mv "$IMAGE" "$NEW_IMAGE"
    mv "$OLD_IMAGE" "$IMAGE"
  fi
  install -m 0644 "$(cat "$STATE/fstab-backup")" /etc/fstab
  if start_mounts; then say "previous image mounted again; the prepared one is back at $NEW_IMAGE"
  else say "RESTORE FAILED: mount $MNT and ${BINDS[*]} by hand (fstab restored), then systemctl restart kailo-ci-fs-dio"; fi
}

cmd_switch() {
  [ -e "$NEW_IMAGE" ] || die "no prepared image ($NEW_IMAGE): run prepare first"
  [ -e "$OLD_IMAGE" ] && die "$OLD_IMAGE exists (an earlier switch not finalized or rolled back)"
  require_idle
  local stamp; stamp=$(date -u +%Y%m%dT%H%M%SZ)
  mountpoint -q "$NEW_MNT" || mount_new
  say "final sccache sync"
  sync_sccache "$MNT" "$NEW_MNT"
  umount "$NEW_MNT"
  fstab_with_prjquota >"$STATE/fstab.new" || die "no fstab line for $IMAGE on $MNT"
  cp -a /etc/fstab "/etc/fstab.bak-$stamp-cifs-budget"
  echo "/etc/fstab.bak-$stamp-cifs-budget" >"$STATE/fstab-backup"
  # From here on a failure leaves ci-fs unmounted: switch_abort restores the previous image and fstab.
  SWITCHING=1
  trap switch_abort EXIT
  stop_mounts
  mv "$IMAGE" "$OLD_IMAGE"
  mv "$NEW_IMAGE" "$IMAGE"
  install -m 0644 "$STATE/fstab.new" /etc/fstab
  start_mounts
  SWITCHING=
  trap - EXIT
  cmd_verify
  say "switched; old image kept at $OLD_IMAGE until finalize ($(gib "$(allocated "$OLD_IMAGE")")G on the NVMe)"
}

cmd_rollback() {
  require_idle
  [ -e "$OLD_IMAGE" ] || die "no $OLD_IMAGE to roll back to"
  local backup; backup=$(cat "$STATE/fstab-backup" 2>/dev/null) || die "no fstab backup recorded in $STATE/fstab-backup"
  stop_mounts || die "cannot unmount ci-fs (in use?); nothing changed"
  mv "$IMAGE" "$NEW_IMAGE.rejected-$(date -u +%Y%m%dT%H%M%SZ)"
  mv "$OLD_IMAGE" "$IMAGE"
  install -m 0644 "$backup" /etc/fstab
  start_mounts || die "mount failed: mount $MNT ${BINDS[*]} by hand (fstab restored)"
  cmd_status
  say "rolled back to the previous image; the rejected one is $NEW_IMAGE.rejected-* (delete it to free the NVMe)"
}

cmd_verify() {
  local ok=0 src b line tree id limit
  src=$(loopdev "$MNT") || { say "ci-fs not mounted"; return 1; }
  [ "$(losetup -nO BACK-FILE "$src" | tr -d ' ')" = "$IMAGE" ] || { say "$MNT is not backed by $IMAGE"; ok=1; }
  [ "$(losetup -nO DIO "$src" | tr -d ' ')" = 1 ] || { say "direct I/O is off on $src (kailo-ci-fs-dio.service)"; ok=1; }
  [ "$(cat "/sys/class/block/$(basename "$src")/queue/discard_max_bytes")" -gt 0 ] \
    || { say "$src does not accept discard (fstrim cannot return space)"; ok=1; }
  findmnt -no OPTIONS "$MNT" | grep -qw prjquota || { say "$MNT is not mounted with prjquota"; ok=1; }
  for b in "${BINDS[@]}"; do mountpoint -q "$b" || { say "bind $b is not mounted"; ok=1; }; done
  for line in "${QUOTAS[@]}"; do
    read -r tree id limit <<<"$line"
    [ "$(xfs_quota -x -c "project -c -p $MNT/$tree $id" "$MNT" 2>&1 | grep -c 'is not set')" = 0 ] \
      || { say "$tree has lost project $id (the directory was recreated?)"; ok=1; }
  done
  cmd_status
  [ "$ok" = 0 ] && say "verify: ok" || say "verify: problems above"
  return "$ok"
}

cmd_finalize() {
  [ -e "$OLD_IMAGE" ] || die "no $OLD_IMAGE"
  cmd_verify || die "verify failed; keep the old image (rollback possible)"
  rm -f "$OLD_IMAGE"
  rm -f "$STATE/fstab-backup"
  say "old image deleted; NVMe free now $(gib "$(nvme_free)")G"
}

cmd_grow() {
  local size=${1:?grow SIZE (e.g. 159G)} want src
  want=$(bytes "$size")
  [ "$want" -gt "$(stat -c %s "$IMAGE")" ] || die "$size is not larger than the image ($(gib "$(stat -c %s "$IMAGE")")G); XFS cannot shrink"
  [ $(( $(nvme_free) - (want - $(stat -c %s "$IMAGE")) )) -gt 0 ] || die "no NVMe room for the larger image"
  src=$(loopdev "$MNT")
  truncate -s "$want" "$IMAGE"
  losetup -c "$src"
  xfs_growfs "$MNT" >/dev/null
  say "ci-fs is now $(df -BG --output=size "$MNT" | tail -1 | tr -dc 0-9)G; raise config.json capacity.stores.ci-fs.cap to $size"
}

cmd_quota() {
  local tree=${1:?quota TREE SIZE} limit=${2:?quota TREE SIZE} line t id
  for line in "${QUOTAS[@]}"; do read -r t id _ <<<"$line"; [ "$t" = "$tree" ] && break; id=; done
  [ -n "${id:-}" ] || die "unknown tree $tree (one of: $(printf '%s ' "${QUOTAS[@]%% *}"))"
  xfs_quota -x -c "limit -p bhard=$limit $id" "$MNT"
  say "$tree (project $id) limited to $limit; keep QUOTAS in this script in line"
}

cmd_status() {
  printf 'image %s: size %sG, allocated %sG; %s: used %sG of %sG\n' "$IMAGE" "$(gib "$(stat -c %s "$IMAGE")")" \
    "$(gib "$(allocated "$IMAGE")")" "$MNT" "$(df -BG --output=used "$MNT" | tail -1 | tr -dc 0-9)" \
    "$(df -BG --output=size "$MNT" | tail -1 | tr -dc 0-9)"
  if findmnt -no OPTIONS "$MNT" | grep -qw prjquota; then
    xfs_quota -x -c "report -p -b -h" "$MNT"
  else
    echo "no project quotas on $MNT (before the switch)"
  fi
}

case "${1:-}" in
  plan) shift; cmd_plan "$@" ;;
  prepare) shift; cmd_prepare "$@" ;;
  switch) cmd_switch ;;
  verify) cmd_verify ;;
  finalize) cmd_finalize ;;
  rollback) cmd_rollback ;;
  grow) shift; cmd_grow "$@" ;;
  quota) shift; cmd_quota "$@" ;;
  status) cmd_status ;;
  *) sed -n '2,24p' "$0" >&2; exit 2 ;;
esac
