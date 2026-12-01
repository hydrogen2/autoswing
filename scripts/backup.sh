#!/usr/bin/env bash
# Nightly offsite backup: encrypt the irreplaceables and push to a private
# GitHub repo (hydrogen2/autoswing-backup). Runs from cron at 05:10 UTC.
#
# Two artifacts, both encrypted with BACKUP_PASS and stored as parts of at
# most PART_BYTES each:
#
#   autoswing-backup-<date>.tar.gz.enc.part-NN   every night, a FULL snapshot:
#     state/ (gate anchor, benchmark track record, reconciler soak), journal/
#     (full audit trail), docker/.env + .secrets.env (credentials), and the
#     Claude project dir (memory + conversation transcripts).
#   autoswing-cache-<date>.tar.gz.enc.part-NN    ONE copy, rebuilt only when
#     its content changes: state/backtest/prices and state/backtest/calendar,
#     the downloaded price and earnings-calendar caches behind the backtests.
#
# Why parts, and why the cache is separate (owner's ruling 2026-12-01):
# GitHub refuses any file of 100 MiB or more. The single nightly file crossed
# that on 2026-11-26 and the push failed five nights running, with the
# off-site copy frozen at 11-25. Half of that file was the cache, unchanged
# since 11-10 and stored again every night; the other half is transcripts,
# which grow about 0.7 MiB a day. Parts mean growth cannot block the push
# again, and the nightly snapshot is half the size.
#
# RESTORE (on any machine):
#   gh repo clone hydrogen2/autoswing-backup && cd autoswing-backup
#   cat autoswing-backup-<date>.tar.gz.enc* \
#     | openssl enc -d -aes-256-cbc -pbkdf2 | tar xzf -
#   cat autoswing-cache-*.tar.gz.enc.part-* \
#     | openssl enc -d -aes-256-cbc -pbkdf2 | tar xzf -
#   Passphrase = BACKUP_PASS (in your password manager). The first command
#   also reads a snapshot from before 2026-12-01, which is one whole file.
#   Then place files per MIGRATION.md's asset table ("claude-project" goes to
#   ~/.claude/projects/<repo-path-with-dashes>/). The cache unpacks to
#   state/backtest/; without it the backtests re-download what they need.
set -euo pipefail
export LC_ALL=C   # glob order = byte order, so parts always concatenate in order

# Overridable so tests/test_backup_script.py can run the whole thing, push
# and squash included, inside a sandbox. Cron sets none of these.
REPO="${AUTOSWING_REPO:-/home/supper-user/autoswing}"
BACKUP_REPO="${AUTOSWING_BACKUP_REPO:-/home/supper-user/autoswing-backup}"
PROJDIR="${AUTOSWING_PROJDIR:-/home/supper-user/.claude/projects/-home-supper-user-autoswing}"
LOCK="${AUTOSWING_BACKUP_LOCK:-/tmp/autoswing-brain.lock}"
# 45 MiB: under GitHub's 100 MiB refusal and under its 50 MiB warning.
PART_BYTES="${AUTOSWING_BACKUP_PART_BYTES:-$((45 * 1024 * 1024))}"
MAX_FILE_BYTES="${AUTOSWING_BACKUP_MAX_FILE_BYTES:-$((100 * 1024 * 1024))}"
SQUASH_AT_MB="${AUTOSWING_BACKUP_SQUASH_AT_MB:-1500}"
SCRIPTS="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LOG="$REPO/state/brain/logs/backup.log"
export PATH="/home/supper-user/.local/bin:$PATH"
# shellcheck source=backup_lib.sh
. "$SCRIPTS/backup_lib.sh"

log() { echo "$(date -Is) $*" >>"$LOG"; }

alert() {  # subject-suffix, body
  # The body is written to RAM (/dev/shm), not the disk: on 2026-10-10/11
  # the disk was full, the body file came out 0 bytes, and the owner got two
  # BLANK alert emails about a failure caused by the disk being full. The
  # on-disk copy under state/reports is kept for the record but is allowed
  # to fail. The subject carries the reason, so even an empty body says why.
  local body="/dev/shm/autoswing-backup-alert-$(date -u +%F).md"
  local keep="$REPO/state/reports/backup-failure-$(date -u +%F).md"
  printf '%s\n\n%s\n' "$2" "$(df -h / 2>/dev/null | tail -1)" > "$body" 2>/dev/null \
    || body="/dev/null"
  cp "$body" "$keep" 2>/dev/null || log "could not keep alert body on disk"
  (cd "$REPO" && uv run python scripts/send_report.py \
     --subject "autoswing ALERT: nightly backup $1" --body-file "$body") \
     >>"$LOG" 2>&1 || log "alert email failed too"
}

# Every fallible step below is written inline at the top level on purpose:
# this trap is not inherited by functions, and a step that died inside one
# would end the run with no log line and no email.
trap 'log "FAILED at line $LINENO"; alert "FAILED at line $LINENO ($(df -h / 2>/dev/null | awk "NR==2{print \$4}") free)" "Nightly backup failed at $(date -Is), line $LINENO. Check state/brain/logs/backup.log on the server."' ERR

BACKUP_PASS=$(grep '^BACKUP_PASS=' "$REPO/.secrets.env" | cut -d= -f2-)
[ -n "$BACKUP_PASS" ] || { log "no BACKUP_PASS in .secrets.env"; alert "MISCONFIGURED" "BACKUP_PASS missing from .secrets.env — backups cannot run."; exit 1; }
export BACKUP_PASS

# Disk preflight. A backup needs room for the snapshot (~55M), its git
# object (same again) and the decrypt-verify pass; below this floor the run
# would fail part-way and, worse, leave the trading-hours journal/state
# writes with nothing to write into. Refuse loudly instead.
MIN_FREE_MB=600
FREE_MB=$(df -Pm / | awk 'NR==2{print $4}')
if [ "${FREE_MB:-0}" -lt "$MIN_FREE_MB" ]; then
  log "SKIP: only ${FREE_MB}M free on / (floor ${MIN_FREE_MB}M)"
  alert "SKIPPED: disk nearly full (${FREE_MB}M free)" \
    "Backup not attempted: only ${FREE_MB}M free on / (floor ${MIN_FREE_MB}M). Free space on the server before the next trading session — journal and state writes are at risk."
  exit 1
fi

cd "$BACKUP_REPO"
TODAY=$(date -u +%F)
NAME="autoswing-backup-$TODAY.tar.gz.enc"
CACHE_DIRS=()
for d in state/backtest/prices state/backtest/calendar; do
  if [ -d "$REPO/$d" ]; then CACHE_DIRS+=("$d"); fi
done

# Quiet hours; still take the lock briefly so we never snapshot mid-write.
exec 9>"$LOCK"
flock -w 300 9 || { log "SKIP: lock busy 5m"; alert "SKIPPED (lock busy)" "Backup could not acquire the run lock for 5 minutes — system may be stalled."; exit 1; }

# The snapshot. It is written under a scratch name and takes a backup's name
# only once it is complete and proven to decrypt: a run that dies half-way
# leaves nothing behind that tomorrow's `git add -A` could commit as if it
# were a backup.
rm -f .new.part-*
tar czf - \
  --anchored --exclude=state/backtest/prices --exclude=state/backtest/calendar \
  -C "$REPO" state journal docker/.env .secrets.env \
  -C "$(dirname "$PROJDIR")" \
  --transform "s|^\./$(basename "$PROJDIR")|claude-project|" \
  "./$(basename "$PROJDIR")" \
  | openssl enc -aes-256-cbc -pbkdf2 -salt -pass env:BACKUP_PASS \
  | split -b "$PART_BYTES" -d -a 2 - .new.part-
cat .new.part-* | openssl enc -d -aes-256-cbc -pbkdf2 -pass env:BACKUP_PASS \
  | tar tzf - >/dev/null
rm -f "$NAME" "$NAME".part-*          # a second run on the same day replaces the first
for p in .new.part-*; do mv "$p" "$NAME.part-${p##*.part-}"; done

# The cache copy. Fingerprinted by content (path + sha256 of every file), so
# it is rebuilt when a price or calendar file really changed and not because
# something touched a timestamp. Also rebuilt if the copy itself is missing.
CACHE_NOTE="no cache on this machine"
if [ "${#CACHE_DIRS[@]}" -gt 0 ]; then
  FINGERPRINT=$(cd "$REPO" && find "${CACHE_DIRS[@]}" -type f -print0 | sort -z \
    | xargs -0 -r sha256sum | sha256sum | cut -d' ' -f1)
  HAVE=$(sed -n 's/^fingerprint=//p' autoswing-cache.fingerprint 2>/dev/null || true)
  if [ "$FINGERPRINT" != "$HAVE" ] || ! ls autoswing-cache-*.tar.gz.enc.part-* >/dev/null 2>&1; then
    tar czf - -C "$REPO" "${CACHE_DIRS[@]}" \
      | openssl enc -aes-256-cbc -pbkdf2 -salt -pass env:BACKUP_PASS \
      | split -b "$PART_BYTES" -d -a 2 - .new.part-
    cat .new.part-* | openssl enc -d -aes-256-cbc -pbkdf2 -pass env:BACKUP_PASS \
      | tar tzf - >/dev/null
    rm -f autoswing-cache-*.tar.gz.enc.part-* autoswing-cache.fingerprint
    for p in .new.part-*; do mv "$p" "autoswing-cache-$TODAY.tar.gz.enc.part-${p##*.part-}"; done
    printf 'fingerprint=%s\nbuilt=%s\n' "$FINGERPRINT" "$TODAY" > autoswing-cache.fingerprint
    CACHE_NOTE="cache copy REBUILT"
  else
    CACHE_NOTE="cache copy unchanged since $(sed -n 's/^built=//p' autoswing-cache.fingerprint)"
  fi
fi
flock -u 9

# A whole file at or over the limit can never be pushed. Split it where it
# lies; the stream is the same bytes, so the restore command does not change.
# (First use: the five snapshots of 2026-11-26..30 that never left the box.)
for f in autoswing-backup-*.tar.gz.enc; do
  if [ -f "$f" ] && [ "$(stat -c %s "$f")" -ge "$MAX_FILE_BYTES" ]; then
    rm -f "$f".part-*
    split -b "$PART_BYTES" -d -a 2 "$f" "$f.part-"
    cat "$f".part-* | cmp -s - "$f"
    rm -f "$f"
    log "split $f into parts (it was at or over the ${MAX_FILE_BYTES}-byte push limit)"
  fi
done

# Retention (owner ruling 2026-10-14): keep the newest KEEP_DAYS snapshots.
# Each snapshot is a FULL one (journal/ and state/ are cumulative), so an
# older one adds nothing the newest does not already hold. 90 days of them
# filled the disk on 10-10. Note this only bounds the working tree: git
# history still holds every blob ever committed, so the repo's .git grows
# ~55M/day until its history is squashed (see the end of this script).
KEEP_DAYS=14
snapshot_dates | head -n -"$KEEP_DAYS" \
  | while read -r old; do rm -f autoswing-backup-"$old".tar.gz.enc*; done

cat > README.md <<'README'
# autoswing-backup

Nightly encrypted backups from the autoswing trading bot. Written by
scripts/backup.sh in the main repo, which rewrites this file every night.

- `autoswing-backup-<date>.tar.gz.enc.part-NN`: one FULL snapshot per night
  (state, journal, credentials, Claude memory and transcripts), in parts.
  A snapshot from before 2026-12-01 is a single `.tar.gz.enc` file.
- `autoswing-cache-<date>.tar.gz.enc.part-NN`: the backtest price and
  earnings-calendar cache. One copy, replaced only when the cache changes.

Restore (passphrase = BACKUP_PASS):

    cat autoswing-backup-<date>.tar.gz.enc* | openssl enc -d -aes-256-cbc -pbkdf2 | tar xzf -
    cat autoswing-cache-*.tar.gz.enc.part-* | openssl enc -d -aes-256-cbc -pbkdf2 | tar xzf -

Where the files go: see the header of scripts/backup.sh and MIGRATION.md.
README
# Encrypted bytes never delta-compress; tell git not to try on every pack.
printf '%s\n' 'autoswing-*.tar.gz.enc* -delta' > .gitattributes

# Commits that never reached GitHub are folded into tonight's. One of them
# may hold a file GitHub will never take (2026-11-26..30), and such a commit
# blocks every later push for as long as it stays in the branch. The working
# tree is unchanged by this; only the unpushed history is replaced.
if git rev-parse -q --verify refs/remotes/origin/main >/dev/null; then
  UNPUSHED=$(git rev-list --count refs/remotes/origin/main..HEAD)
  if [ "$UNPUSHED" -gt 0 ]; then
    log "folding $UNPUSHED unpushed commit(s) into tonight's"
    git reset -q --soft refs/remotes/origin/main
  fi
fi
git add -A
if git diff --cached --quiet; then log "nothing new to commit"; exit 0; fi
git commit -q -m "backup $TODAY"
# Explicit refspec: never depend on upstream tracking being configured
# (the 2026-10-14 squash dropped it and 10-15's push failed for that alone).
git push -q origin HEAD:main
GIT_MB=$(du -sm .git | cut -f1)
log "OK $NAME ($(( ($(cat "$NAME".part-* | wc -c) + 524288) / 1048576 ))M in $(ls -1 "$NAME".part-* | wc -l) part(s)); $CACHE_NOTE; kept $(snapshot_dates | wc -l) snapshots, .git ${GIT_MB}M"

# History still holds every blob ever pushed. When .git passes the ceiling,
# squash it to the newest KEEP_DAYS snapshots (owner ruling 2026-10-14; see
# backup_squash.sh). Failure here is logged and alerted but never undoes
# tonight's successful backup.
if [ "$GIT_MB" -gt "$SQUASH_AT_MB" ]; then
  KEEP="$KEEP_DAYS" "$SCRIPTS/backup_squash.sh" >>"$LOG" 2>&1 \
    || alert "history squash FAILED (.git ${GIT_MB}M)" "Nightly backup succeeded, but squashing the backup repo's history failed. .git is ${GIT_MB}M and will keep growing ~55M/day until scripts/backup_squash.sh runs clean. See backup.log."
fi
