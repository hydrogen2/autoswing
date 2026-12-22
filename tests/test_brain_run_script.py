"""scripts/brain_run.sh tells every brain window what kind of session today is.

Added 2026-12-22 with the closed-market exit guard (test_exit_session_guard).
On an early close the market shuts at 13:00 ET and the preclose window fires
at 15:30 ET, so the day's exit pass has to run at midday. The brain can only
follow that rule if it knows the day is a half day, and "the brain will
remember the date" has failed before (it misread the weekday twice in
September 2026). So the runner states the session as a fact, read from the
same calendar table the gate uses, next to the window and the weekday.

These run the real script in a sandbox: a scratch repo, a fake `claude` that
records the prompt it was handed, and a fake `uv`. By default the fake `uv`
executes the script's own lookup one-liner against the real calendar module,
so a typo in that line fails here and not at 13:00 UTC. Nothing reaches the
real repo, the real lock, the real brain or the network.
"""

from __future__ import annotations

import fcntl
import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from autoswing.calendar import session_fact

ROOT = Path(__file__).resolve().parents[1]
BRAIN_RUN_SH = ROOT / "scripts" / "brain_run.sh"
ET = ZoneInfo("America/New_York")

pytestmark = pytest.mark.skipif(
    any(shutil.which(t) is None for t in ("bash", "flock", "timeout", "mktemp")),
    reason="needs bash, flock, timeout and mktemp",
)

FAKE_CLAUDE = r"""#!/usr/bin/env bash
F="${BR_FAKE:?}"
echo "$4" >> "$F/claude.calls"                  # the model asked for
[ "$1" = -p ] && printf '%s' "$2" > "$F/prompt.txt"
echo "FAKE BRAIN: window complete"
exit "$(cat "$F/claude.code" 2>/dev/null || echo 0)"
"""

# Stand-in for `uv run ...`. The session lookup is answered from a canned
# file when the test wrote one; otherwise the script's own one-liner is run
# for real against the real calendar module.
FAKE_UV = r"""#!/usr/bin/env bash
F="${BR_FAKE:?}"
[ "$1" = run ] && shift
if [ "$1" = python ] && [ "$2" = -c ]; then
  printf '%s\n' "$3" >> "$F/lookups.log"
  if [ -f "$F/session.code" ]; then exit "$(cat "$F/session.code")"; fi
  if [ -f "$F/session.out" ]; then cat "$F/session.out"; exit 0; fi
  exec "${BR_PYTHON:?}" -c "$3"
fi
if [ "$1" = python ] && [ "$2" = scripts/send_report.py ]; then
  shift 2
  printf '%s\n' "$*" >> "$F/alerts.log"
  exit 0
fi
echo "unexpected: $*" >> "$F/unexpected.log"
exit 1
"""

# The retry path sleeps 300 seconds between attempts.
FAKE_SLEEP = r"""#!/usr/bin/env bash
echo "$1" >> "${BR_FAKE:?}/sleeps.log"
"""

PLAYBOOK = "PLAYBOOK STAND-IN\n"


class Box:
    def __init__(self, root: Path):
        self.repo = root / "repo"
        self.fake = root / "fake"
        self.bin = root / "bin"
        self.lock = root / "brain.lock"
        for d in (self.repo / "prompts", self.repo / "config", self.fake,
                  self.bin, root / "home"):
            d.mkdir(parents=True)
        (self.repo / "prompts" / "brain.md").write_text(PLAYBOOK)
        (self.repo / "config" / "brain-settings.json").write_text("{}")
        for name, body in (("claude", FAKE_CLAUDE), ("uv", FAKE_UV),
                           ("sleep", FAKE_SLEEP)):
            exe = self.bin / name
            exe.write_text(body)
            exe.chmod(0o755)
        # A strict PATH: the real `claude` lives in ~/.local/bin and must be
        # unreachable from here. The script prepends $HOME/.local/bin, so
        # HOME points into the sandbox as well.
        self.env = {
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "HOME": str(root / "home"),
            "BR_FAKE": str(self.fake),
            "BR_PYTHON": sys.executable,
            "PYTHONPATH": str(ROOT / "src"),
            "AUTOSWING_REPO": str(self.repo),
            "AUTOSWING_BRAIN_LOCK": str(self.lock),
        }

    def run(self, window: str = "midday", script: Path = BRAIN_RUN_SH):
        text = script.read_text()
        # Without these two seams the script would run against the real repo
        # and the real lock. Refuse before starting anything.
        assert 'REPO="${AUTOSWING_REPO:-' in text
        assert 'LOCK="${AUTOSWING_BRAIN_LOCK:-' in text
        assert shutil.which("claude", path=self.env["PATH"]) == \
            str(self.bin / "claude")
        return subprocess.run(
            ["bash", str(script), window, "--force"],
            env=self.env, capture_output=True, text=True, timeout=120)

    # -- arranging -------------------------------------------------------
    def session_says(self, text: str):
        (self.fake / "session.out").write_text(text)

    def session_lookup_fails(self, code: int = 1):
        (self.fake / "session.code").write_text(str(code))

    def claude_fails(self, code: int = 1):
        (self.fake / "claude.code").write_text(str(code))

    # -- reading back ----------------------------------------------------
    def _lines(self, name: str) -> list[str]:
        f = self.fake / name
        return f.read_text().splitlines() if f.exists() else []

    @property
    def prompt(self) -> str:
        return (self.fake / "prompt.txt").read_text()

    @property
    def claude_calls(self) -> list[str]:
        return self._lines("claude.calls")

    @property
    def alerts(self) -> list[str]:
        return self._lines("alerts.log")

    @property
    def unexpected(self) -> list[str]:
        return self._lines("unexpected.log")

    @property
    def log(self) -> str:
        logs = sorted((self.repo / "state" / "brain" / "logs").glob("*.log"))
        return "".join(f.read_text() for f in logs)


@pytest.fixture
def box(tmp_path):
    return Box(tmp_path)


def session_line(prompt: str) -> str:
    return prompt.splitlines()[-1]


class TestSessionLine:
    def test_the_real_lookup_reaches_the_prompt(self, box):
        before = session_fact()
        r = box.run("midday")
        after = session_fact()
        assert r.returncode == 0, r.stderr
        assert box.unexpected == []
        assert session_line(box.prompt) in {
            f"TODAY'S SESSION (ET): {before}", f"TODAY'S SESSION (ET): {after}"}

    def test_it_is_the_last_of_three_stated_facts(self, box):
        box.session_says("regular session, 09:30-16:00 ET\n")
        box.run("preclose")
        today = datetime.now(ET).strftime("%A %Y-%m-%d")
        assert box.prompt.startswith(PLAYBOOK)
        assert box.prompt.splitlines()[-3:] == [
            "TODAY'S RUN WINDOW: preclose",
            f"TODAY (ET): {today}",
            "TODAY'S SESSION (ET): regular session, 09:30-16:00 ET",
        ]

    def test_an_early_close_is_passed_on_word_for_word(self, box):
        half_day = session_fact(datetime(2026, 12, 24, 12, 30, tzinfo=ET))
        assert half_day.startswith("EARLY CLOSE")
        box.session_says(half_day + "\n")
        box.run("midday")
        assert session_line(box.prompt) == f"TODAY'S SESSION (ET): {half_day}"

    def test_the_window_log_records_it(self, box):
        box.session_says("EARLY CLOSE. Regular session 09:30-13:00 ET\n")
        box.run("midday")
        assert "session: EARLY CLOSE. Regular session 09:30-13:00 ET" in box.log

    @pytest.mark.parametrize("code", [1, 2, 124])
    def test_a_failed_lookup_never_costs_the_window(self, box, code):
        # 124 is what `timeout` returns for a hung lookup.
        box.session_lookup_fails(code)
        r = box.run("midday")
        assert r.returncode == 0, r.stderr
        assert len(box.claude_calls) == 1
        assert session_line(box.prompt).startswith(
            "TODAY'S SESSION (ET): UNKNOWN")
        assert "manage-positions" in session_line(box.prompt)
        assert "done (ok=1" in box.log

    def test_an_empty_answer_reads_unknown_not_blank(self, box):
        box.session_says("")
        box.run("midday")
        assert len(box.claude_calls) == 1
        assert session_line(box.prompt).startswith(
            "TODAY'S SESSION (ET): UNKNOWN")


class TestTheRunnerAroundIt:
    """The runner had no test before 2026-12-22. These cover the paths the
    sandbox seams and the new line sit on."""

    def test_a_clean_window(self, box):
        r = box.run("entry")
        assert r.returncode == 0, r.stderr
        assert len(box.claude_calls) == 1
        assert "brain window: entry" in box.log
        assert "FAKE BRAIN: window complete" in box.log
        assert "done (ok=1" in box.log
        assert box.alerts == []

    def test_a_held_lock_skips_the_window(self, box):
        with open(box.lock, "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            r = box.run("midday")
        assert r.returncode == 0
        assert box.claude_calls == []
        assert "SKIP midday: another brain run holds the lock" in box.log

    def test_a_dead_window_still_alerts(self, box):
        box.claude_fails()
        r = box.run("midday")
        assert r.returncode == 0
        assert len(box.claude_calls) == 3          # three attempts
        assert "done (ok=0" in box.log
        assert len(box.alerts) == 1
        assert "midday brain window failed" in box.alerts[0]
