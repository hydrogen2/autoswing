# Shared by backup.sh and backup_squash.sh. Sourced, never run.
#
# How a nightly snapshot is named on disk, in ONE place. Both scripts prune
# by it, and on 2026-12-01 both still matched only "*.tar.gz.enc": the day
# snapshots became parts, each would have stopped seeing them.
#
# A snapshot is one encrypted tar stream, stored in the backup repo as either
#   autoswing-backup-<date>.tar.gz.enc           whole (written before 2026-12-01)
#   autoswing-backup-<date>.tar.gz.enc.part-NN   parts (everything since)
# and never both. A date's files, concatenated in name order, are the stream.
#
# Both functions work on the current directory.

snapshot_dates() {   # distinct snapshot dates, oldest first
  local f d
  for f in autoswing-backup-*.tar.gz.enc*; do
    [ -e "$f" ] || continue
    d="${f#autoswing-backup-}"
    d="${d%%.tar.gz.enc*}"
    # `if`, not `&&`: a name that is not a date must not become the loop's
    # exit status and fail the caller's pipeline under pipefail.
    if [[ "$d" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]]; then printf '%s\n' "$d"; fi
  done | sort -u
}

snapshot_decrypts() {   # <date>: does that snapshot decrypt and list?
  cat autoswing-backup-"$1".tar.gz.enc* \
    | openssl enc -d -aes-256-cbc -pbkdf2 -pass env:BACKUP_PASS \
    | tar tzf - >/dev/null
}
