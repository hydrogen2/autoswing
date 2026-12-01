"""End-to-end tests for scripts/backup.sh and scripts/backup_squash.sh.

The nightly backup has failed three different ways (disk full 10-10, lost
upstream 10-15, GitHub's file limit 11-26), each found by a missing off-site
copy rather than by a test. These run the real scripts, push and squash
included, against a sandbox: a fake source tree, a scratch backup repo, and a
local bare "remote" whose pre-receive hook refuses large files the way GitHub
does. Nothing here touches the real backup repo, the real secrets or the
network; every path the scripts use is overridden in `run_backup`.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
BACKUP_SH = ROOT / "scripts" / "backup.sh"
LIB_SH = ROOT / "scripts" / "backup_lib.sh"

PART = 100_000      # sandbox part size (production: 45 MiB)
LIMIT = 300_000     # sandbox stand-in for GitHub's 100 MiB refusal
PASSPHRASE = "sandbox-pass"
TODAY = datetime.now(timezone.utc).date()

pytestmark = pytest.mark.skipif(
    any(shutil.which(t) is None for t in ("git", "openssl", "split", "flock", "tar")),
    reason="needs git, openssl, split, flock and tar",
)

HOOK = """#!/bin/sh
# GitHub stand-in: refuse a push that carries any file at or over the limit.
limit=$(cat "$(dirname "$0")/limit")
zero=0000000000000000000000000000000000000000
while read old new ref; do
  [ "$new" = "$zero" ] && continue
  if [ "$old" = "$zero" ]; then range="$new"; else range="$old..$new"; fi
  bad=$(git rev-list --objects $range | while read sha path; do
    [ "$(git cat-file -t "$sha")" = blob ] || continue
    if [ "$(git cat-file -s "$sha")" -ge "$limit" ]; then echo "$path"; fi
  done)
  if [ -n "$bad" ]; then
    echo "error: GH001 (sandbox): $bad is at or over the $limit-byte limit" >&2
    exit 1
  fi
done
"""

ALERT_STUB = """import pathlib, sys
log = pathlib.Path(__file__).resolve().parents[1] / "alerts.log"
with log.open("a") as f:
    f.write(" ".join(sys.argv[1:]) + "\\n")
print("sent")
"""


class Box:
    """One sandbox: source tree, Claude project dir, backup repo, remote."""

    def __init__(self, root: Path):
        self.root = root
        self.src = root / "src"
        self.proj = root / "projects" / "-sandbox-project"
        self.backup = root / "backup"
        self.remote = root / "remote.git"
        self.env = {
            "PATH": os.environ["PATH"],
            "HOME": os.environ.get("HOME", str(root)),
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
            "LC_ALL": "C",
            "BACKUP_PASS": PASSPHRASE,
            # Every path the scripts touch. Leaving one out would point the
            # script at the real thing, so they are set here and nowhere else.
            "AUTOSWING_REPO": str(self.src),
            "AUTOSWING_BACKUP_REPO": str(self.backup),
            "AUTOSWING_PROJDIR": str(self.proj),
            "AUTOSWING_BACKUP_LOCK": str(root / "lock"),
            "AUTOSWING_BACKUP_PART_BYTES": str(PART),
            "AUTOSWING_BACKUP_MAX_FILE_BYTES": str(LIMIT),
        }

        (self.src / "docker").mkdir(parents=True)
        (self.src / "docker" / ".env").write_text("TWS_USERID=sandbox\n")
        (self.src / ".secrets.env").write_text(f"BACKUP_PASS={PASSPHRASE}\n")
        (self.src / "state" / "brain" / "logs").mkdir(parents=True)
        (self.src / "state" / "reports").mkdir()
        (self.src / "state" / "gate.json").write_text('{"anchor": 51105}\n')
        prices = self.src / "state" / "backtest" / "prices"
        prices.mkdir(parents=True)
        (prices / "AAA.csv").write_bytes(os.urandom(150_000))
        (self.src / "state" / "backtest" / "calendar").mkdir()
        (self.src / "state" / "backtest" / "calendar" / "2026.json").write_text("{}\n")
        (self.src / "state" / "backtest" / "results-2025.json").write_text('{"n": 818}\n')
        (self.src / "journal").mkdir()
        (self.src / "journal" / "2026-12-01.jsonl").write_text('{"event": "x"}\n')
        (self.src / "scripts").mkdir()
        (self.src / "scripts" / "send_report.py").write_text(ALERT_STUB)

        (self.proj / "memory").mkdir(parents=True)
        (self.proj / "memory" / "MEMORY.md").write_text("# Memory Index\n")
        (self.proj / "transcript.jsonl").write_bytes(os.urandom(250_000))

        self.sh("git", "init", "-q", "--bare", "-b", "main", str(self.remote))
        hook = self.remote / "hooks" / "pre-receive"
        hook.write_text(HOOK)
        hook.chmod(0o755)
        self.set_limit(LIMIT)

        self.backup.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "sandbox")
        self.git("config", "user.email", "sandbox@example.invalid")
        self.git("remote", "add", "origin", str(self.remote))

    # -- plumbing ---------------------------------------------------------
    def sh(self, *cmd, cwd=None, check=True, **env):
        return subprocess.run(
            list(cmd), cwd=cwd, env={**self.env, **env},
            capture_output=True, text=True, check=check)

    def git(self, *args, check=True):
        return self.sh("git", *args, cwd=self.backup, check=check).stdout.strip()

    def set_limit(self, n: int):
        (self.remote / "hooks" / "limit").write_text(f"{n}\n")

    def run_backup(self, **env):
        return self.sh("bash", str(BACKUP_SH), check=False,
                       **{k: str(v) for k, v in env.items()})

    # -- observations -----------------------------------------------------
    def files(self, pattern="autoswing-*"):
        return sorted(p.name for p in self.backup.glob(pattern))

    def dates(self):
        return sorted({n[len("autoswing-backup-"):][:10]
                       for n in self.files("autoswing-backup-*")})

    def remote_head(self):
        return self.sh("git", "rev-parse", "main", cwd=self.remote).stdout.strip()

    def remote_commits(self):
        return int(self.sh("git", "rev-list", "--count", "main",
                           cwd=self.remote).stdout)

    def log(self):
        p = self.src / "state" / "brain" / "logs" / "backup.log"
        return p.read_text() if p.exists() else ""

    def alerts(self):
        p = self.src / "alerts.log"
        return p.read_text().splitlines() if p.exists() else []

    def restore(self, glob: str, name: str) -> Path:
        """The documented restore command, with the passphrase from env."""
        dest = self.root / f"restored-{name}"
        dest.mkdir()
        self.sh("bash", "-c",
                f"set -euo pipefail; cat {glob} "
                "| openssl enc -d -aes-256-cbc -pbkdf2 -pass env:BACKUP_PASS "
                f"| tar xzf - -C '{dest}'", cwd=self.backup)
        return dest

    def cache_digest(self):
        h = hashlib.sha256()
        for n in self.files("autoswing-cache-*.part-*"):
            h.update(n.encode())
            h.update((self.backup / n).read_bytes())
        return h.hexdigest()

    # -- fabricating the past ---------------------------------------------
    def old_whole_snapshot(self, day, pad: int):
        """A pre-2026-12-01 style snapshot: one whole encrypted file."""
        stage = self.root / f"stage-{day}"
        (stage / "state").mkdir(parents=True)
        (stage / "state" / "marker.txt").write_text(f"{day}\n")
        (stage / "pad.bin").write_bytes(os.urandom(pad))
        out = self.backup / f"autoswing-backup-{day}.tar.gz.enc"
        self.sh("bash", "-c",
                f"set -euo pipefail; tar czf - -C '{stage}' . "
                "| openssl enc -aes-256-cbc -pbkdf2 -salt -pass env:BACKUP_PASS "
                f"-out '{out}'")
        return out


@pytest.fixture
def box(tmp_path):
    return Box(tmp_path)


def ok(result):
    assert result.returncode == 0, result.stdout + result.stderr
    return result


class TestNightlyRun:
    def test_pushes_a_split_snapshot_and_one_cache_copy(self, box):
        ok(box.run_backup())

        parts = box.files(f"autoswing-backup-{TODAY}.tar.gz.enc.part-*")
        assert len(parts) >= 2, "250k of transcript must not fit one 100k part"
        assert box.files("autoswing-backup-*.tar.gz.enc") == [], "no whole file"
        assert len(box.files("autoswing-cache-*.part-*")) >= 2
        assert all((box.backup / n).stat().st_size <= PART for n in box.files())
        assert box.files(".new.part-*") == []

        assert box.git("status", "--porcelain") == ""
        assert box.remote_head() == box.git("rev-parse", "HEAD")
        tracked = set(box.git("ls-files").splitlines())
        assert {"README.md", ".gitattributes", "autoswing-cache.fingerprint"} <= tracked
        assert "part-" in (box.backup / "README.md").read_text()

        snap = box.restore(f"autoswing-backup-{TODAY}.tar.gz.enc*", "snapshot")
        assert (snap / "state" / "gate.json").read_text() == '{"anchor": 51105}\n'
        assert (snap / "journal" / "2026-12-01.jsonl").exists()
        assert (snap / ".secrets.env").read_text() == f"BACKUP_PASS={PASSPHRASE}\n"
        assert (snap / "docker" / ".env").exists()
        assert (snap / "claude-project" / "memory" / "MEMORY.md").exists()
        assert (snap / "claude-project" / "transcript.jsonl").stat().st_size == 250_000
        # The cache is out of the nightly snapshot; the small results are in.
        assert (snap / "state" / "backtest" / "results-2025.json").exists()
        assert not (snap / "state" / "backtest" / "prices").exists()
        assert not (snap / "state" / "backtest" / "calendar").exists()

        cache = box.restore("autoswing-cache-*.tar.gz.enc.part-*", "cache")
        original = box.src / "state" / "backtest" / "prices" / "AAA.csv"
        assert (cache / "state" / "backtest" / "prices" / "AAA.csv").read_bytes() \
            == original.read_bytes()
        assert (cache / "state" / "backtest" / "calendar" / "2026.json").exists()

        assert "OK autoswing-backup-" in box.log()
        assert "cache copy REBUILT" in box.log()
        assert box.alerts() == []

    def test_second_run_the_same_day_replaces_the_first(self, box):
        ok(box.run_backup())
        ok(box.run_backup())
        assert box.dates() == [str(TODAY)]
        assert box.git("status", "--porcelain") == ""
        assert box.remote_head() == box.git("rev-parse", "HEAD")
        box.restore(f"autoswing-backup-{TODAY}.tar.gz.enc*", "snapshot")
        assert box.alerts() == []


class TestRecoveryFromNovember:
    """The state the real repo was in on 2026-12-01: older whole snapshots
    already on the remote, then five local-only commits, each holding a file
    the remote refuses."""

    def _november(self, box):
        days = [TODAY - timedelta(days=n) for n in range(15, 0, -1)]
        pushed, stuck = days[:10], days[10:]
        for d in pushed:
            box.old_whole_snapshot(d, pad=120_000)
        box.git("add", "-A")
        box.git("commit", "-q", "-m", "older snapshots")
        box.git("push", "-q", "origin", "HEAD:main")
        for d in stuck:
            box.old_whole_snapshot(d, pad=350_000)
            box.git("add", "-A")
            box.git("commit", "-q", "-m", f"backup {d}")
        refused = box.sh("git", "push", "-q", "origin", "HEAD:main",
                         cwd=box.backup, check=False)
        assert refused.returncode != 0 and "GH001" in refused.stderr, \
            "the sandbox remote must refuse oversize files, as GitHub does"
        return pushed, stuck

    def test_one_run_gets_everything_off_the_box(self, box):
        pushed, stuck = self._november(box)
        ok(box.run_backup())

        assert box.remote_head() == box.git("rev-parse", "HEAD")
        assert box.remote_commits() == 2, "the five stuck commits became one"
        assert box.git("status", "--porcelain") == ""
        assert all((box.backup / n).stat().st_size < LIMIT for n in box.files())

        # Retention is by DATE: 15 old + today = 16, newest 14 kept.
        kept = box.dates()
        assert len(kept) == 14
        assert str(pushed[0]) not in kept and str(pushed[1]) not in kept
        assert kept[-1] == str(TODAY)

        for d in stuck:   # split where they lay, nothing lost
            assert not (box.backup / f"autoswing-backup-{d}.tar.gz.enc").exists()
            assert len(box.files(f"autoswing-backup-{d}.tar.gz.enc.part-*")) >= 3
        for d in pushed[2:]:   # already off-site as whole files: left alone
            assert (box.backup / f"autoswing-backup-{d}.tar.gz.enc").exists()
            assert box.files(f"autoswing-backup-{d}.tar.gz.enc.part-*") == []
        for d in pushed[2:] + stuck:   # and every one of them still restores
            out = box.restore(f"autoswing-backup-{d}.tar.gz.enc*", str(d))
            assert (out / "state" / "marker.txt").read_text() == f"{d}\n"

        assert "folding 5 unpushed commit(s)" in box.log()
        assert box.log().count("into parts") == 5
        assert box.alerts() == []

    def test_squash_keeps_split_snapshots_and_the_cache(self, box):
        self._november(box)
        ok(box.run_backup())
        ok(box.run_backup(AUTOSWING_BACKUP_SQUASH_AT_MB=0))   # forces the squash

        assert "squash: OK kept 14 snapshots" in box.log()
        assert box.remote_commits() == 1
        assert int(box.git("rev-list", "--count", "HEAD")) == 1
        assert box.remote_head() == box.git("rev-parse", "HEAD")
        assert box.git("status", "--porcelain") == ""
        assert len(box.dates()) == 14
        tracked = set(box.git("ls-files").splitlines())
        assert {"README.md", ".gitattributes", "autoswing-cache.fingerprint"} <= tracked
        assert any(n.startswith("autoswing-cache-") and ".part-" in n for n in tracked)
        box.restore(f"autoswing-backup-{TODAY}.tar.gz.enc*", "snapshot")
        box.restore("autoswing-cache-*.tar.gz.enc.part-*", "cache")
        assert box.alerts() == []

        # The night after a squash is an ordinary push again.
        ok(box.run_backup())
        assert box.remote_commits() == 2
        assert box.remote_head() == box.git("rev-parse", "HEAD")


class TestFailuresAreLoud:
    def test_refused_push_alerts_once_and_the_next_run_recovers(self, box):
        ok(box.run_backup())
        box.set_limit(PART // 2)            # now every part is "too large"
        failed = box.run_backup()
        assert failed.returncode != 0
        assert len(box.alerts()) == 1
        assert "nightly backup FAILED at line" in box.alerts()[0]
        assert "FAILED at line" in box.log()
        assert box.remote_head() != box.git("rev-parse", "HEAD")

        box.set_limit(LIMIT)
        ok(box.run_backup())
        assert "folding 1 unpushed commit(s)" in box.log()
        assert box.remote_head() == box.git("rev-parse", "HEAD")
        assert box.remote_commits() == 2
        assert len(box.alerts()) == 1, "no second alert once it recovers"

    def test_failed_snapshot_leaves_nothing_named_like_a_backup(self, box):
        missing = box.root / "projects" / "-not-there"
        failed = box.run_backup(AUTOSWING_PROJDIR=missing)
        assert failed.returncode != 0
        assert box.files("autoswing-backup-*") == []
        assert len(box.alerts()) == 1
        assert "nightly backup FAILED at line" in box.alerts()[0]

        ok(box.run_backup())
        assert box.files(".new.part-*") == []
        assert box.git("status", "--porcelain") == ""
        assert box.dates() == [str(TODAY)]

    def test_missing_passphrase_never_writes_a_backup(self, box):
        (box.src / ".secrets.env").write_text("OTHER=1\n")
        failed = box.run_backup()
        assert failed.returncode != 0
        assert box.files() == []
        assert len(box.alerts()) == 1


class TestCacheCopy:
    def test_rebuilt_only_when_the_content_changes(self, box):
        csv = box.src / "state" / "backtest" / "prices" / "AAA.csv"
        ok(box.run_backup())
        first = box.cache_digest()

        ok(box.run_backup())
        assert box.cache_digest() == first, "unchanged cache must not be rebuilt"
        assert "cache copy unchanged since" in box.log()

        os.utime(csv, (1, 1))               # timestamp only
        ok(box.run_backup())
        assert box.cache_digest() == first, "a touched file is not a change"

        csv.write_bytes(os.urandom(150_000))
        ok(box.run_backup())
        assert box.cache_digest() != first
        cache = box.restore("autoswing-cache-*.tar.gz.enc.part-*", "cache")
        assert (cache / "state" / "backtest" / "prices" / "AAA.csv").read_bytes() \
            == csv.read_bytes()
        assert box.git("status", "--porcelain") == ""
        assert box.alerts() == []

    def test_rebuilt_when_the_copy_itself_is_missing(self, box):
        ok(box.run_backup())
        for n in box.files("autoswing-cache-*.part-*"):
            (box.backup / n).unlink()
        ok(box.run_backup())
        assert len(box.files("autoswing-cache-*.part-*")) >= 2
        box.restore("autoswing-cache-*.tar.gz.enc.part-*", "cache")

    def test_machine_without_a_cache_still_backs_up(self, box):
        shutil.rmtree(box.src / "state" / "backtest" / "prices")
        shutil.rmtree(box.src / "state" / "backtest" / "calendar")
        ok(box.run_backup())
        assert box.files("autoswing-cache-*") == []
        assert "no cache on this machine" in box.log()
        assert box.remote_head() == box.git("rev-parse", "HEAD")


class TestSnapshotNaming:
    def test_dates_cover_whole_and_split_and_ignore_strangers(self, box):
        for n in ("autoswing-backup-2026-11-25.tar.gz.enc",
                  "autoswing-backup-2026-11-26.tar.gz.enc.part-00",
                  "autoswing-backup-2026-11-26.tar.gz.enc.part-01",
                  "autoswing-backup-zzz.tar.gz.enc",       # sorts last, not a date
                  "autoswing-cache-2026-11-26.tar.gz.enc.part-00"):
            (box.backup / n).write_text("x")
        out = box.sh("bash", "-c",
                     f"set -euo pipefail; . '{LIB_SH}'; snapshot_dates | cat",
                     cwd=box.backup)
        assert out.stdout.split() == ["2026-11-25", "2026-11-26"]
