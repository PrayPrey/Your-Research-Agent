#!/usr/bin/env python3
"""Self-check for the verification_state.yaml format guard (no LLM call).

    python3 .claude/hooks/test_state_guard.py
"""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import phase_output_verifier as pov  # noqa: E402

GOOD = "workflow:\n  status: IN_PROGRESS\nsub_hypotheses:\n  h-e1:\n    status: READY\n"
UNPARSEABLE = "sub_hypotheses:\n  h-e1: [unclosed\n"


def main() -> None:
    rf = Path(tempfile.mkdtemp(prefix="youra_state_guard_"))
    vs = rf / "verification_state.yaml"
    lastgood = rf / "verification_state.yaml.bak_lastgood"

    # sensor
    assert pov._state_file_broken(vs) == ""  # no state file before Phase 2B
    vs.write_text(GOOD, encoding="utf-8")
    assert pov._state_file_broken(vs) == ""
    vs.write_text("hypotheses:\n  - id: h-e1\n    gate: MUST_WORK\n", encoding="utf-8")
    assert pov._state_file_broken(vs) == ""  # schema drift is the loop normalizer's job
    vs.write_text(GOOD + GOOD, encoding="utf-8")
    assert "duplicated" in pov._state_file_broken(vs)
    vs.write_text(UNPARSEABLE, encoding="utf-8")
    assert "yaml parse error" in pov._state_file_broken(vs)

    # loadable -> snapshot refreshed
    vs.write_text(GOOD, encoding="utf-8")
    assert pov.ensure_state_loadable(str(rf)) == ""
    assert lastgood.read_text(encoding="utf-8") == GOOD

    # broken + a fixer session that changes nothing -> last-good snapshot restored
    pov.build_claude_cmd = lambda *a, **k: [sys.executable, "-c", "pass"]
    vs.write_text(UNPARSEABLE, encoding="utf-8")
    assert pov.ensure_state_loadable(str(rf)) == ""
    assert vs.read_text(encoding="utf-8") == GOOD

    # broken with no snapshot -> problem reported, never raises
    lastgood.unlink()
    vs.write_text(UNPARSEABLE, encoding="utf-8")
    assert "yaml parse error" in pov.ensure_state_loadable(str(rf))

    print("state guard: OK")


if __name__ == "__main__":
    main()
