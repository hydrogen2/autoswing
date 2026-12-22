"""End-to-end tests for the gateway self-heal in scripts/healthcheck.sh.

The hourly healthcheck restarts the IB gateway, unattended, when IBKR's
paper-disclaimer dialog (error 10141) blocks every API call. It is the one
automated admin action in the system, and until 2026-12-22 it had no test.

On Sunday 2026-12-20 it restarted a healthy gateway. The trigger was "any
check failed this run AND 10141 appears anywhere in today's log": the real
block came and went at 12:45 UTC, the Nasdaq scan kept failing hourly for
an unrelated reason, and the 12:45 lines kept the trigger true all day.
Nine "10141 persists, needs a human" notes went out, the 19:45 run
restarted a gateway whose broker checks had all just passed, and the
nightly review reported a block that "returned every hour".

These run the real script in a sandbox: a scratch tree, a fake `uv` that
answers each CLI check from canned files, and a fake `docker` that records
what it was asked to do. Nothing here reaches the gateway, the journal or
the network.
"""

from __future__ import annotations

import fcntl
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HEALTHCHECK_SH = ROOT / "scripts" / "healthcheck.sh"

pytestmark = pytest.mark.skipif(
    any(shutil.which(t) is None for t in ("bash", "flock", "timeout", "python3")),
    reason="needs bash, flock, timeout and python3",
)

# Stand-in for `uv run ...`: answers each autoswing check from canned files.
# A canned failure stops applying once the fake docker has "healed" things.
FAKE_UV = r"""#!/usr/bin/env bash
F="${HC_FAKE:?}"
[ "$1" = run ] && shift
if [ "$1" = python ]; then echo 0; exit 0; fi   # trading-day probe: "no"
[ "$1" = autoswing ] && shift
cmd="$1"; shift
echo "$cmd" >> "$F/calls.log"
if [ "$cmd" = journal-note ]; then
  printf '%s\n' "$1" >> "$F/notes.log"
  echo '{"ok": true, "result": {"note": "recorded"}}'
  exit 0
fi
if [ -f "$F/$cmd.out" ] && [ ! -f "$F/healed" ]; then
  cat "$F/$cmd.out"
  exit "$(cat "$F/$cmd.code" 2>/dev/null || echo 1)"
fi
case "$cmd" in
  get-quote) echo '{"ok": true, "result": {"close": 1.0, "last": 1.0, "fresh": {"market_open": false, "status": "stale", "reason": "market_closed"}}}' ;;
  *)         echo '{"ok": true, "result": {}}' ;;
esac
"""

FAKE_DOCKER = r"""#!/usr/bin/env bash
F="${HC_FAKE:?}"
echo "$*" >> "$F/docker.log"
if [ "$1" = restart ] && [ -f "$F/restart-heals" ]; then
  : > "$F/healed"                               # the restart clears the dialog
fi
echo "$2"
"""

# What a blocked gateway prints for every broker call (health log, 2026-12-20).
BLOCKED = """Error 10141, reqId -1: Paper trading disclaimer must first be accepted for API connection.
Peer closed connection. clientId 1 already in use?
API connection failed: TimeoutError()
{"ok": false, "error": "TimeoutError()"}
"""
NASDAQ_DOWN = ('{"ok": false, "error": "HTTPSConnectionPool(host=\'api.nasdaq.com\', '
               'port=443): Read timed out. (read timeout=20)"}\n')
BROKER_CHECKS = ("gate-status", "get-positions", "recent-fills", "get-quote",
                 "manage-positions", "reconcile", "propose-trade")


class Box:
    def __init__(self, root: Path):
        self.repo = root / "repo"
        self.fake = root / "fake"
        self.bin = root / "bin"
        self.stamp = root / "gw-restart.stamp"
        self.lock = root / "brain.lock"
        for d in (self.repo, self.fake, self.bin, root / "home"):
            d.mkdir(parents=True)
        for name, body in (("uv", FAKE_UV), ("docker", FAKE_DOCKER)):
            exe = self.bin / name
            exe.write_text(body)
            exe.chmod(0o755)
        self.env = {
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            # The script prepends $HOME/.local/bin, where the real uv lives.
            "HOME": str(root / "home"),
            "HC_FAKE": str(self.fake),
            "AUTOSWING_REPO": str(self.repo),
            "AUTOSWING_HEALTH_LOCK": str(self.lock),
            "AUTOSWING_GW_RESTART_STAMP": str(self.stamp),
            "AUTOSWING_GW_RESTART_WAIT": "0",
        }

    # -- arranging -------------------------------------------------------
    def _unhealed(self):
        (self.fake / "healed").unlink(missing_ok=True)

    def fail(self, check: str, output: str, code: int = 1):
        (self.fake / f"{check}.out").write_text(output)
        (self.fake / f"{check}.code").write_text(str(code))
        self._unhealed()

    def answer(self, check: str, output: str):
        self.fail(check, output, code=0)

    def heal_everything(self):
        for f in list(self.fake.glob("*.out")) + list(self.fake.glob("*.code")):
            f.unlink()
        self._unhealed()

    def block_gateway(self, restart_heals: bool = True):
        for check in BROKER_CHECKS:
            self.fail(check, BLOCKED)
        marker = self.fake / "restart-heals"
        if restart_heals:
            marker.touch()
        else:
            marker.unlink(missing_ok=True)

    def age_stamp(self, hours: float):
        then = time.time() - hours * 3600
        os.utime(self.stamp, (then, then))

    # -- acting / reading ------------------------------------------------
    def run(self) -> subprocess.CompletedProcess:
        return subprocess.run(["bash", str(HEALTHCHECK_SH)], env=self.env,
                              capture_output=True, text=True, timeout=120)

    def _lines(self, name: str) -> list[str]:
        f = self.fake / name
        return f.read_text().splitlines() if f.exists() else []

    @property
    def restarts(self) -> list[str]:
        return [l for l in self._lines("docker.log") if l.startswith("restart")]

    @property
    def notes(self) -> list[str]:
        return self._lines("notes.log")

    @property
    def log(self) -> str:
        logs = list((self.repo / "state" / "brain" / "logs").glob("health-*.log"))
        assert len(logs) == 1, logs
        return logs[0].read_text()


@pytest.fixture
def box(tmp_path):
    return Box(tmp_path)


class TestHealthyAndBlocked:
    def test_all_green_restarts_nothing(self, box):
        r = box.run()
        assert r.returncode == 0, r.stderr
        assert box.restarts == [] and box.notes == []
        assert "OK   gate-status" in box.log and "FAIL" not in box.log

    def test_real_block_restarts_the_gateway_once_and_verifies(self, box):
        box.block_gateway()
        r = box.run()
        assert r.returncode == 1            # the run itself did see failures
        assert box.restarts == ["restart docker-ib-gateway-1"]
        assert "AUTO-REMEDIATE: error 10141 detected" in box.log
        assert "AUTO-REMEDIATE OK: API responding after restart" in box.log
        assert any("AUTO-REMEDIATE: error 10141" in n for n in box.notes)
        assert any("AUTO-REMEDIATE succeeded" in n for n in box.notes)
        assert box.stamp.exists()

    def test_restart_that_does_not_help_says_so(self, box):
        box.block_gateway(restart_heals=False)
        box.run()
        assert box.restarts == ["restart docker-ib-gateway-1"]
        assert "AUTO-REMEDIATE FAILED: API still down after restart" in box.log
        assert any("AUTO-REMEDIATE FAILED" in n for n in box.notes)


class TestTwentiethOfDecember:
    """The false alarm, replayed: a real block early in the day, then an
    unrelated check failing every hour into the same day's log."""

    def test_unrelated_failure_later_the_same_day_is_not_the_block(self, box):
        box.block_gateway()
        box.run()                                   # 12:45: block, restart
        assert len(box.restarts) == 1
        notes_after_restart = len(box.notes)
        assert "Error 10141" in box.log             # the day's log remembers it

        box.heal_everything()
        box.fail("scan-candidates", NASDAQ_DOWN)    # 13:45: only Nasdaq fails
        r = box.run()

        assert r.returncode == 1
        assert len(box.restarts) == 1
        assert "not retrying" not in box.log
        new = box.notes[notes_after_restart:]
        assert len(new) == 1 and new[0].startswith(
            "HEALTHCHECK FAILURE: scan-candidates")
        assert not any("persists" in n for n in box.notes)

    def test_healthy_gateway_is_not_restarted_when_the_cooldown_lapses(self, box):
        box.block_gateway()
        box.run()
        box.heal_everything()
        box.fail("scan-candidates", NASDAQ_DOWN)
        box.age_stamp(hours=7)                      # 19:45: cooldown is over
        box.run()
        assert len(box.restarts) == 1               # was 2 on 2026-12-20
        assert box.log.count("AUTO-REMEDIATE: error 10141 detected") == 1

    def test_every_broker_check_passing_is_what_healthy_means(self, box):
        # Even a broker command that logs the code but still answers is
        # not blocked: only checks that FAILED this run are read.
        box.answer("gate-status", "Error 10141, reqId -1: transient\n"
                                  '{"ok": true, "result": {}}\n')
        box.fail("scan-candidates", NASDAQ_DOWN)
        box.run()
        assert box.restarts == []
        assert "OK   gate-status" in box.log


class TestCooldown:
    def test_block_still_there_within_six_hours_asks_for_a_human(self, box):
        box.block_gateway(restart_heals=False)
        box.run()
        box.run()                                   # an hour later, same fault
        assert len(box.restarts) == 1
        assert "10141 seen but a gateway restart already ran within 6h" in box.log
        assert sum("persists after a gateway restart" in n for n in box.notes) == 1

    def test_block_returning_after_the_cooldown_is_remediated_again(self, box):
        box.block_gateway()
        box.run()
        box.block_gateway()                         # it comes back for real
        box.age_stamp(hours=7)
        box.run()
        assert len(box.restarts) == 2


class TestSignature:
    def test_digits_inside_a_longer_number_are_not_the_code(self, box):
        box.fail("scan-candidates",
                 '{"ok": false, "error": "order 110141 permId 565101413 '
                 'ref 10141999 rejected"}\n')
        box.run()
        assert box.restarts == []

    @pytest.mark.parametrize("output", [
        "10141\n",
        "code=10141;",
        "connect failed (10141)\n",
        "Warning 10141, reqId -1: Paper trading disclaimer must first be accepted\n",
    ])
    def test_the_code_standing_alone_in_a_failed_check_is(self, box, output):
        box.fail("gate-status", output + '{"ok": false, "error": "x"}\n')
        (box.fake / "restart-heals").touch()
        box.run()
        assert box.restarts == ["restart docker-ib-gateway-1"]

    def test_quote_check_failure_counts_too(self, box):
        # get-quote has its own branch in the script, apart from run_check.
        box.fail("get-quote", BLOCKED)
        (box.fake / "restart-heals").touch()
        box.run()
        assert "FAIL get-quote" in box.log
        assert box.restarts == ["restart docker-ib-gateway-1"]


class TestLock:
    def test_busy_brain_lock_skips_the_whole_run(self, box):
        box.block_gateway()
        with open(box.lock, "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            r = box.run()
        assert r.returncode == 0
        assert "SKIP: brain run in progress" in box.log
        assert box.restarts == [] and box.notes == []
