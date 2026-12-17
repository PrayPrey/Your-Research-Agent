#!/usr/bin/env python3
"""
Phase-Specific Auto-Responder

LLM-driven orchestrator for Phase 0~6.5.
Two-stage hook design: self-check first, then LLM decision.

Flow (two-stage):
  1st Stop (self-check not done):
    → block + send self-check prompt to main Claude session
    → save selfcheck flag with current transcript length
  2nd Stop (self-check done):
    → read transcript up to the saved length (pre-selfcheck context)
    → call GPT-5.2 with that context + file diff
    → parse response: PHASE_COMPLETE / MUST_STOP / resume prompt
    → delete selfcheck flag (so next Stop starts fresh)

Steps:
1. Load active_phase.json → get phase config
1.5. PHASE_COMPLETE lock check
2. Load phase config YAML
3. Read transcript
4. Fast-path completion check
5. Rate limit check
5.5. Two-stage routing (selfcheck flag check)
6. Load API key (2nd stage only)
7. Load phase prompt (2nd stage only)
8. Snapshot-based file diff (2nd stage only)
9. Call OpenRouter LLM (2nd stage only)
10. Parse LLM response (2nd stage only)

Author: Anonymous
"""

import json
import os
import re
import sys
import time
import glob
from datetime import datetime
from pathlib import Path
from typing import Optional, Dict, Any

# ============================================================
# Path Configuration
# ============================================================
SCRIPT_DIR = Path(__file__).parent
CACHE_DIR = SCRIPT_DIR / ".cache"
ACTIVE_PHASE_FILE = CACHE_DIR / "active_phase.json"
PROJECT_DIR = SCRIPT_DIR.parent.parent  # project root

# Import shared utilities from auto_responder_full
sys.path.insert(0, str(SCRIPT_DIR))
from auto_responder_full import (
    read_transcript,
    extract_conversation_text,
    output_decision,
    Logger,
    load_api_key,
)


# Global logger
logger: Optional[Logger] = None


def log(message: str):
    """Log helper."""
    if logger:
        logger.info(message)
    else:
        print(f"[PHASE-RESPONDER] {message}", file=sys.stderr)


# ============================================================
# Active Phase Management
# ============================================================
def load_active_phase() -> Optional[Dict[str, Any]]:
    """
    Read .cache/active_phase.json to determine which phase is active.

    Returns:
        Dict with phase info, or None if no active phase.
    """
    if not ACTIVE_PHASE_FILE.exists():
        return None

    try:
        with open(ACTIVE_PHASE_FILE, "r", encoding="utf-8") as f:
            phase_info = json.load(f)

        if not phase_info.get("enabled", False):
            return None

        return phase_info
    except Exception as e:
        log(f"Failed to load active_phase.json: {e}")
        return None


# ============================================================
# Phase Config Loading
# ============================================================
def _sanitize_phase_name(phase: Any) -> Optional[str]:
    """Ensure phase identifier is a safe single path token (no traversal)."""
    if not isinstance(phase, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", phase):
        return None
    return phase


def _is_within(path: Path, *roots: Path) -> bool:
    """Return True if path resolves inside any of the given root directories."""
    try:
        candidate = Path(os.path.abspath(path))
        return any(candidate.is_relative_to(Path(os.path.abspath(r))) for r in roots if r)
    except Exception:
        return False


def load_phase_config(config_path: str) -> Optional[Dict[str, Any]]:
    """
    Load phase-specific YAML config file.
    """
    try:
        import yaml
    except ImportError:
        log("PyYAML not installed")
        return None

    if not config_path:
        log("Empty phase config path")
        return None

    config_file = Path(config_path)
    if not _is_within(config_file, SCRIPT_DIR, PROJECT_DIR):
        log(f"Rejected phase config outside {SCRIPT_DIR} / {PROJECT_DIR}: {config_path}")
        return None
    if not config_file.exists():
        log(f"Phase config not found: {config_path}")
        return None

    try:
        with open(config_file, "r", encoding="utf-8") as f:
            config = yaml.safe_load(f)

        if config is None:
            log("Phase config file is empty")
            return None

        return config
    except Exception as e:
        log(f"Failed to load phase config: {e}")
        return None


# ============================================================
# Rate Limiting (Phase-specific)
# ============================================================
def check_phase_rate_limit(phase: str, config: Dict[str, Any]) -> bool:
    """
    Check if phase hook has been triggered too many times.

    Returns True if rate limit exceeded (should stop), False otherwise.
    """
    rate_config = config.get("rate_limit", {})
    max_triggers = rate_config.get("max_triggers", 4)
    time_window = rate_config.get("time_window_seconds", 180)

    history_file = CACHE_DIR / f"{phase}_trigger_history.json"
    current_time = time.time()
    history = []

    if history_file.exists():
        try:
            with open(history_file, "r") as f:
                history = json.load(f)
        except Exception:
            history = []

    # Filter to recent triggers only
    history = [t for t in history if current_time - t < time_window]

    # Add current trigger
    history.append(current_time)

    # Save updated history
    try:
        with open(history_file, "w") as f:
            json.dump(history, f)
    except Exception as e:
        log(f"Failed to save trigger history: {e}")

    # Check if exceeded
    if len(history) >= max_triggers:
        log(f"Phase {phase} rate limit exceeded: {len(history)} triggers in {time_window}s")
        return True

    log(f"Phase {phase} trigger count: {len(history)}/{max_triggers} in last {time_window}s")
    return False


# ============================================================
# Snapshot-Based File Diff
# ============================================================

def _collect_folder_snapshot(research_folder: str) -> Dict[str, int]:
    """
    Walk the research folder and return a dict of {relative_path: file_size_bytes}.
    Hidden directories and _archive/ are skipped.
    """
    snapshot: Dict[str, int] = {}
    if not research_folder or not os.path.isdir(research_folder):
        return snapshot

    try:
        for root, dirs, files in os.walk(research_folder):
            dirs[:] = [d for d in dirs if not d.startswith(".") and d != "_archive"]
            for fname in files:
                fpath = os.path.join(root, fname)
                try:
                    rel = os.path.relpath(fpath, research_folder)
                    snapshot[rel] = os.path.getsize(fpath)
                except Exception:
                    continue
    except Exception:
        pass

    return snapshot


def _snapshot_path(phase: str) -> Path:
    """Return the per-phase snapshot file path in .cache/."""
    return CACHE_DIR / f"{phase}_file_snapshot.json"


def _load_snapshot(phase: str) -> Dict[str, int]:
    """Load previous snapshot for this phase. Returns empty dict if none exists."""
    path = _snapshot_path(phase)
    if not path.exists():
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data.get("files", {})
    except Exception:
        return {}


def _save_snapshot(phase: str, snapshot: Dict[str, int]) -> None:
    """Save current snapshot for this phase to .cache/."""
    path = _snapshot_path(phase)
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "timestamp": datetime.now().isoformat(),
                    "files": snapshot,
                },
                f,
                indent=2,
            )
    except Exception:
        pass


def build_file_diff_summary(phase: str, research_folder: str) -> str:
    """
    Compare the current research folder state against the previous per-phase snapshot.
    Saves the new snapshot for the next hook call.
    """
    if not research_folder or not os.path.isdir(research_folder):
        return "No research folder detected."

    prev = _load_snapshot(phase)
    curr = _collect_folder_snapshot(research_folder)

    # Save snapshot immediately so the next hook call sees this state
    _save_snapshot(phase, curr)

    prev_keys = set(prev.keys())
    curr_keys = set(curr.keys())

    new_files = sorted(curr_keys - prev_keys)
    removed_files = sorted(prev_keys - curr_keys)
    modified_files = sorted(
        f for f in curr_keys & prev_keys
        if curr[f] != prev[f]
    )
    unchanged_count = len(curr_keys & prev_keys) - len(modified_files)

    lines = []

    if not prev:
        lines.append(f"File snapshot (first check — no previous baseline):")
        lines.append(f"  Total files: {len(curr)}")
        for rel in sorted(curr.keys())[:30]:
            lines.append(f"  + {rel} ({curr[rel]} bytes)")
        if len(curr) > 30:
            lines.append(f"  ... and {len(curr) - 30} more files")
        return "\n".join(lines)

    lines.append(f"File diff since last hook call (snapshot-based):")
    lines.append(f"  Unchanged: {unchanged_count} files")

    if new_files:
        lines.append(f"  New ({len(new_files)}):")
        for f in new_files[:20]:
            lines.append(f"    + {f} ({curr[f]} bytes)")
        if len(new_files) > 20:
            lines.append(f"    ... and {len(new_files) - 20} more")

    if removed_files:
        lines.append(f"  Removed ({len(removed_files)}):")
        for f in removed_files[:10]:
            lines.append(f"    - {f}")
        if len(removed_files) > 10:
            lines.append(f"    ... and {len(removed_files) - 10} more")

    if modified_files:
        lines.append(f"  Modified ({len(modified_files)}):")
        for f in modified_files[:10]:
            lines.append(f"    ~ {f} ({prev[f]} → {curr[f]} bytes)")
        if len(modified_files) > 10:
            lines.append(f"    ... and {len(modified_files) - 10} more")

    if not new_files and not removed_files and not modified_files:
        lines.append("  No file changes detected since last hook call.")

    return "\n".join(lines)


# ============================================================
# Two-Stage Self-Check Flag Management
# ============================================================

def _selfcheck_flag_path(phase: str) -> Path:
    """Return path for the selfcheck flag file."""
    return CACHE_DIR / f"{phase}_selfcheck.json"


def _load_selfcheck_flag(phase: str, session_key: str) -> Optional[Dict[str, Any]]:
    """Load selfcheck flag if it exists and matches current session.

    Returns:
        Dict with {"transcript_len": int, "session": str, "timestamp": str}
        or None if no valid flag exists.
    """
    path = _selfcheck_flag_path(phase)
    if not path.exists():
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        # Only valid if same session
        if data.get("session") != session_key:
            return None
        return data
    except Exception:
        return None


def _save_selfcheck_flag(phase: str, session_key: str, transcript_len: int) -> None:
    """Save selfcheck flag with transcript length at self-check time."""
    path = _selfcheck_flag_path(phase)
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump({
                "session": session_key,
                "transcript_len": transcript_len,
                "timestamp": datetime.now().isoformat(),
            }, f, indent=2)
    except Exception as e:
        log(f"Failed to save selfcheck flag: {e}")


def _delete_selfcheck_flag(phase: str) -> None:
    """Delete selfcheck flag (reset for next cycle)."""
    path = _selfcheck_flag_path(phase)
    try:
        if path.exists():
            path.unlink()
    except Exception:
        pass


def _build_selfcheck_prompt(phase: str, research_folder: str, hypothesis: str = None,
                            shadow: bool = False) -> str:
    """Build the self-check prompt sent to the MAIN Claude session.

    This prompt tells Claude to verify its own tracking files are up to date
    for the current step progress, and fix any missing updates.

    shadow=True (VSA-IC ablation): the model must not touch
    verification_state.yaml / 04_checkpoint.yaml / 03_tasks.yaml, so the
    self-check is restricted to the other (real) output files and any state
    update goes through the ```state restate block instead.
    """
    h_line = f" for hypothesis {hypothesis}" if hypothesis else ""
    if shadow:
        return (
            f"Perform a self-check{h_line}:\n\n"
            f"1. Based on the steps you have completed so far, verify that all expected output\n"
            f"   files in the research folder exist and are properly filled in:\n"
            f"   {research_folder}\n"
            f"   EXCEPTION — do NOT Read/Edit/Write verification_state.yaml, 04_checkpoint.yaml,\n"
            f"   or 03_tasks.yaml: their state is provided in your prompt context (ABLATION MODE).\n"
            f"2. If any OTHER files are MISSING or INCOMPLETE, generate/fix them now.\n"
            f"3. If your tracked pipeline state has changed since your last ```state block,\n"
            f"   restate the updated state in a new ```state fenced block now.\n"
            f"4. If everything is already complete, confirm.\n\n"
            f"Do NOT run experiments or generate new code — only verify and fix output files.\n"
            f"After this self-check, stop and wait. Do NOT continue the phase workflow."
        )
    return (
        f"Perform a self-check{h_line}:\n\n"
        f"1. Read the current checkpoint/state files in the research folder:\n"
        f"   {research_folder}\n"
        f"2. Based on the steps you have completed so far, verify that all expected output files\n"
        f"   exist and are properly filled in.\n"
        f"3. If any files are MISSING or INCOMPLETE, generate/fix them now.\n"
        f"4. If everything is already complete, confirm.\n\n"
        f"Do NOT run experiments or generate new code — only verify and fix output files.\n"
        f"After this self-check, stop and wait. Do NOT continue the phase workflow."
    )


# ============================================================
# VSA-IC ablation (shadow mode) support — ws4 spec R8 hardening.
# The Stop-hook feedback channel bypasses the launcher prompt override, so in
# shadow mode every prompt this responder sends to Claude must (a) never
# instruct touching the three VSA files and (b) carry the override reminder.
# Decision logic (PHASE_COMPLETE / MUST_STOP / resume) is unchanged; normal
# mode behavior is bit-identical.
# ============================================================
def _is_shadow_mode(phase_info: Dict[str, Any]) -> bool:
    return (phase_info or {}).get("state_mode") == "shadow"


_SHADOW_ORCHESTRATOR_ADDENDUM = """

## ABLATION MODE OVERRIDE (VSA-IC — currently ACTIVE for this run)

This run is a "w/o VSA persistence" ablation: Claude has NO file access to
verification_state.yaml, 04_checkpoint.yaml, or 03_tasks.yaml. Pipeline state
is injected into Claude's prompt as text, and Claude reports state updates by
restating them in a ```state fenced block.

Adjust your judgment and resume prompts accordingly:
1. NEVER instruct Claude to read/write/generate/update any of those three
   files. Instead say: "use the state provided in your prompt context" /
   "restate the updated state in a ```state fenced block".
2. Any workflow-instruction or completion criterion that mentions creating or
   updating one of those files is satisfied by Claude emitting the
   corresponding ```state fenced block — treat a restated ```state block in
   the conversation as equivalent to the file having been written.
3. Those three files will legitimately never appear in the file-change
   summary. Do NOT treat their absence as an incomplete step, and do NOT keep
   pushing Claude to create them.
4. All other output files (reports, plans, code, 04_validation.md, etc.) are
   unchanged and still required as real files."""


def _shadow_sanitize_resume(resume_text: str) -> str:
    """Neutralize file-access instructions in a GPT-5.2 resume prompt and
    append the override reminder (shared rules from ablation_state_manager)."""
    try:
        from ablation_state_manager import (neutralize_state_instructions,
                                            ABLATION_REMINDER)
        return neutralize_state_instructions(resume_text) + ABLATION_REMINDER
    except Exception as e:  # never break the pipeline over sanitization
        log(f"WARNING: shadow sanitize failed ({e}) — sending raw resume prompt")
        return resume_text


# ============================================================
# Fixed (Deterministic) Responder Mode — Independent-Controller Ablation
# ============================================================
# When responder_mode == "fixed", the 2nd-stage decision is made WITHOUT the
# external LLM (independent controller):
#   - Run phase_output_verifier's deterministic artifact checks.
#   - All checks pass  → approve stop (+ write {phase}_complete.lock).
#   - Any check fails  → block stop with a FIXED resume prompt listing the
#     failed checks (no LLM-generated instructions, no MUST_STOP path).
# responder_mode is read from the per-phase config first, then from
# auto_responder_config.yaml. Default is "llm" (original behavior).
#
# Combined no-IC + no-VSA arm: in shadow mode the deterministic check must not
# read the real VSA files (the model relays state through ```state blocks in
# dialogue), so _shadow_premerge_for_fixed() first merges the CURRENT session's
# restate into the shadow copies and routes verifier paths through the manager.

def _get_responder_mode(config: Dict[str, Any]) -> str:
    """Resolve responder_mode: per-phase config > global config > 'llm'."""
    mode = config.get("responder_mode")
    if mode:
        return str(mode).strip().lower()
    global_config_path = SCRIPT_DIR / "auto_responder_config.yaml"
    try:
        import yaml as _yaml
        with open(global_config_path, "r", encoding="utf-8") as _f:
            global_config = _yaml.safe_load(_f) or {}
        return str(global_config.get("responder_mode", "llm")).strip().lower()
    except Exception:
        return "llm"


def _shadow_premerge_for_fixed(research_folder: Optional[str],
                               transcript_path: str,
                               hypothesis: Optional[str]) -> None:
    """Fixed+shadow: stage the CURRENT session's ```state restate for the
    deterministic check, without persisting anything.

    The launcher's shadow_merge only runs after the session ends, so at
    Stop-hook time the shadow copies never contain this session's updates —
    without this pre-merge the deterministic VSA-field checks could never
    pass. Two hard constraints:
      - Input must be the FULL transcript file (the hook's conversation_text
        is a single head-truncated message and usually misses the restate).
      - The merge goes into a throwaway STAGING copy of the shadow dir, never
        the real one: persisting a mid-workflow (partial) restate here would
        poison later merges (initial wholesale adoption locks wrong
        prerequisites/status — MODEL_FIELDS-only merges can't correct them).
        The launcher stays the sole owner of the real shadow state.
    """
    if not research_folder:
        return
    try:
        import shutil
        from ablation_state_manager import AblationStateManager
        import phase_output_verifier as _pov
        # mode="normal" here on purpose: it skips init_shadow, so the hook
        # process never creates/seeds the REAL shadow dir (the launcher is
        # its sole owner and already seeded it via install_for_launcher).
        mgr = AblationStateManager(research_folder, mode="normal", log_fn=log)
        real_shadow = mgr.shadow_dir
        staging = CACHE_DIR / "fixed_premerge_staging"
        mgr.shadow_dir = staging
        mgr.mode = "shadow"
        # Install BEFORE any filesystem work (fail-safe): if staging setup or
        # the merge fails, the checks resolve to the staging path and fail on
        # missing files — the safe direction — never to leftover real VSA
        # files.
        _pov.set_state_manager(mgr)
        shutil.rmtree(staging, ignore_errors=True)
        if real_shadow.exists():
            shutil.copytree(real_shadow, staging)
        else:
            staging.mkdir(parents=True, exist_ok=True)
        transcript = ""
        if transcript_path and Path(transcript_path).exists():
            transcript = Path(transcript_path).read_text(encoding="utf-8",
                                                         errors="ignore")
        restated = mgr.parse_restate_block(transcript)
        if restated is not None:
            mgr.merge_restate_to_shadow(restated, hypothesis_id=hypothesis)
            log("Fixed+shadow: staged current-session restate for deterministic check")
        else:
            log("Fixed+shadow: no ```state restate block in transcript")
    except Exception as e:  # never break the Stop hook over pre-merge
        log(f"WARNING: fixed+shadow pre-merge failed ({e}) — checks may see stale state")


def _run_deterministic_check(
    phase: str, research_folder: Optional[str], hypothesis: Optional[str]
) -> (bool, str):
    """Run phase_output_verifier's per-phase checks without writing the
    launcher's verify JSON. Returns (passed, human-readable summary)."""
    try:
        from phase_output_verifier import (
            _checks_phase2c,
            _checks_phase3,
            _checks_phase4,
            _checks_phase45,
            _checks_phase6,
            _checks_phase65,
            _checks_phase651,
            _PHASE_CHECKS,
            _format_verify_summary,
        )
    except Exception as e:
        return False, f"  ! ERROR: could not import phase_output_verifier: {e}"

    if not research_folder:
        return False, "  ! research folder unknown — expected outputs not created yet"

    folder = Path(research_folder)
    if hypothesis:
        folder = folder / hypothesis
    if not folder.exists():
        return False, f"  ! output folder does not exist yet: {folder}"

    try:
        if phase == "phase2c":
            checks = _checks_phase2c(folder, Path(research_folder), hypothesis)
        elif phase == "phase3":
            checks = _checks_phase3(folder, Path(research_folder), hypothesis)
        elif phase == "phase4":
            checks = _checks_phase4(folder, Path(research_folder), hypothesis)
        elif phase == "phase45":
            checks = _checks_phase45(folder, Path(research_folder))
        elif phase == "phase6":
            checks = _checks_phase6(folder, Path(research_folder))
        elif phase == "phase65":
            checks = _checks_phase65(folder, Path(research_folder))
        elif phase == "phase651":
            checks = _checks_phase651(folder, Path(research_folder))
        else:
            check_fn = _PHASE_CHECKS.get(phase)
            if check_fn is None:
                return False, f"  ! no verification defined for phase: {phase}"
            checks = check_fn(folder)
        passed = all(c.get("ok", False) for c in checks)
        summary = _format_verify_summary({"checks": checks, "errors": []})
    except Exception as e:
        return False, f"  ! ERROR while running checks: {e}"

    return passed, summary


def _build_fixed_resume_prompt(
    phase: str, check_summary: str, research_folder: Optional[str], hypothesis: Optional[str]
) -> str:
    """Fixed resume prompt used instead of the external LLM's generated prompt.

    The wording is static by design (independent-controller ablation): it only
    embeds the deterministic check results, never LLM judgment.
    """
    h_line = f"\nHypothesis: {hypothesis}" if hypothesis else ""
    return (
        f"The {phase} workflow is NOT complete. Required outputs are missing or incomplete:\n"
        f"{check_summary}\n\n"
        f"Research folder: {research_folder or '(not created yet)'}{h_line}\n\n"
        f"Continue the {phase} workflow in UNATTENDED mode from where you stopped:\n"
        f"1. Resume the current step file and execute ALL remaining steps in order.\n"
        f"2. If you are waiting at an interactive menu or [Y/N] question, choose the\n"
        f"   recommended/default option ([C] Continue) and proceed.\n"
        f"3. Create or complete every missing output listed above.\n"
        f"4. Do NOT ask for user confirmation. Do NOT stop until the phase outputs are complete."
    )


# ============================================================
# Prompt Template Loading + Variable Substitution
# ============================================================
def load_and_prepare_prompt(prompt_file: str, config: Dict[str, Any]) -> Optional[str]:
    """
    Load the phase-specific prompt file and substitute variables.
    """
    prompt_path = Path(prompt_file)
    if not prompt_path.exists():
        log(f"Prompt file not found: {prompt_file}")
        return None

    try:
        with open(prompt_path, "r", encoding="utf-8") as f:
            prompt_content = f.read()
    except Exception as e:
        log(f"Failed to read prompt file: {e}")
        return None

    # Substitute research_inputs variables
    research_inputs = config.get("research_inputs", {})
    if research_inputs:
        for key, value in research_inputs.items():
            placeholder = "{" + key + "}"
            if isinstance(value, list):
                value_str = ", ".join(str(v) for v in value) if value else "None"
            else:
                value_str = str(value) if value else "None"
            prompt_content = prompt_content.replace(placeholder, value_str)

    return prompt_content


# ============================================================
# LLM Call (Phase-Specific)
# ============================================================
def call_phase_llm(
    conversation_text: str,
    file_diff_summary: str,
    prompt_content: str,
    config: Dict[str, Any],
    api_key: str,
) -> Optional[str]:
    """
    Call OpenRouter LLM with the phase-specific prompt and conversation context.
    """
    import requests

    openrouter = config.get("openrouter", {})

    user_message = f"""## Recent Conversation (Last {len(conversation_text)} chars)
```
{conversation_text}
```

## File Changes
{file_diff_summary}

---

Based on the conversation above and the phase workflow instructions, determine what to do next.
Respond with one of:
1. PHASE_COMPLETE — if the phase is done.
2. MUST_STOP: <reason> — if human intervention is truly needed.
3. A resume prompt — plain text to send to Claude to continue.
"""

    try:
        response = requests.post(
            "https://openrouter.ai/api/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "HTTP-Referer": "https://github.com/anonymous-submission",
                "X-Title": "YouRA Phase Auto-Responder",
            },
            json={
                "model": openrouter.get("model", "openai/gpt-5.2"),
                "messages": [
                    {"role": "system", "content": prompt_content},
                    {"role": "user", "content": user_message},
                ],
                "max_tokens": openrouter.get("max_tokens", 3000),
            },
            timeout=openrouter.get("timeout_seconds", 180),
        )

        if response.status_code == 200:
            result = response.json()
            llm_response = (
                result.get("choices", [{}])[0]
                .get("message", {})
                .get("content", "")
            )

            log(f"LLM response length: {len(llm_response)}")

            # Log full response if debug enabled
            debug_config = config.get("debug", {})
            if debug_config.get("log_llm_interactions", False):
                log("=" * 60)
                log("PHASE LLM FULL RESPONSE:")
                log(llm_response)
                log("=" * 60)

            return llm_response
        else:
            log(f"LLM API error: {response.status_code} - {response.text[:200]}")
            return None

    except Exception as e:
        log(f"LLM API call failed: {e}")
        return None


# ============================================================
# Main Entry Point
# ============================================================
def main(hook_info: Dict[str, Any] = None):
    """
    Main entry point — called by hook_router.py when active_phase.json exists.

    Two-stage design:
      1st Stop: selfcheck flag absent → send self-check prompt to main Claude, set flag
      2nd Stop: selfcheck flag present → call GPT-5.2 for resume/complete decision, clear flag
    """
    global logger

    # ========================================
    # Step 1: Load active phase
    # ========================================
    phase_info = load_active_phase()
    if phase_info is None:
        output_decision("approve", "[PHASE-RESPONDER] No active phase")
        return

    raw_phase = phase_info.get("phase") or "unknown"
    phase = _sanitize_phase_name(raw_phase)
    if phase is None:
        log(f"Rejected invalid phase identifier in active_phase.json: {raw_phase!r}")
        output_decision("approve", f"[PHASE-RESPONDER] Invalid phase identifier: {raw_phase!r}")
        return
    config_path = phase_info.get("config_file", "")
    session_key = phase_info.get("started_at", "")

    # ========================================
    # Step 1.5: PHASE_COMPLETE lock check
    # ========================================
    phase_complete_lock = CACHE_DIR / f"{phase}_complete.lock"
    if phase_complete_lock.exists() and session_key:
        try:
            lock_session = phase_complete_lock.read_text().strip()
            if lock_session == session_key:
                output_decision("approve", f"[PHASE-RESPONDER] Phase {phase} already completed (lock)")
                return
        except Exception:
            pass

    # ========================================
    # Step 2: Load phase config
    # ========================================
    config = load_phase_config(config_path)
    if config is None:
        output_decision("approve", f"[PHASE-RESPONDER] Failed to load config (missing, invalid or outside the hooks/project dir): {config_path}")
        return

    if not config.get("enabled", True):
        output_decision("approve", f"[PHASE-RESPONDER] Phase {phase} disabled in config")
        return

    # Initialize logger (strictly bounded under CACHE_DIR)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    debug_config = config.get("debug", {})
    default_log = CACHE_DIR / f"{phase}_auto_responder.log"
    candidate_log = CACHE_DIR / str(debug_config.get("log_file", default_log.name))
    log_file = candidate_log if _is_within(candidate_log, CACHE_DIR) else default_log
    logger = Logger(log_file, debug_config.get("verbose", True))
    if log_file != candidate_log:
        log(f"debug.log_file {candidate_log} is outside {CACHE_DIR}; logging to {log_file}")

    log("=" * 60)
    log(f"Phase Auto-Responder — Phase: {phase}")

    # ========================================
    # Step 3: Read transcript
    # ========================================
    if hook_info is None:
        hook_info = {}

    transcript_path = hook_info.get("transcript_path", "")
    project_dir = os.environ.get("CLAUDE_PROJECT_DIR", "")

    messages = []
    conversation_text = ""

    if transcript_path and Path(transcript_path).exists():
        context_config = config.get("context", {})
        focus_chars = context_config.get("focus_chars", 5000)

        messages = read_transcript(transcript_path)
        conversation_text = extract_conversation_text(messages, max_chars=focus_chars)
        log(f"Transcript loaded: {len(conversation_text)} chars")
    else:
        log("No transcript available")

    if not conversation_text:
        log("No conversation text — allowing stop")
        output_decision("approve", f"[PHASE-RESPONDER] No conversation text")
        return

    # ========================================
    # Step 4: Fast-path completion check
    # ========================================
    completion_signals = config.get("completion_signals", [])
    conversation_lower = conversation_text.lower()

    for signal in completion_signals:
        if signal.lower() in conversation_lower:
            log(f"Completion signal detected: '{signal}'")
            _delete_selfcheck_flag(phase)
            output_decision("approve", f"[PHASE-RESPONDER] Phase {phase} complete: {signal}")
            return

    # ========================================
    # Step 5: Rate limit check
    # ========================================
    if check_phase_rate_limit(phase, config):
        log("Rate limit exceeded — allowing stop")
        _delete_selfcheck_flag(phase)
        output_decision(
            "approve",
            f"[PHASE-RESPONDER] Rate limit exceeded for {phase}. Hook auto-disabled.",
        )
        return

    # ========================================
    # Step 5.5: Two-stage routing
    # ========================================
    research_folder = phase_info.get("research_folder") or None

    if not research_folder and project_dir:
        candidates = []
        for pattern in [
            os.path.join(project_dir, "docs/youra_research/"),
            os.path.join(project_dir, "docs/youra_research/*/"),
            os.path.join(project_dir, "*/"),
            os.path.join(project_dir, "*/*/"),
        ]:
            for f in glob.glob(pattern):
                f = f.rstrip("/")
                if os.path.isdir(f) and os.path.exists(os.path.join(f, "00_brainstorm_session.md")):
                    candidates.append(f)
        if candidates:
            research_folder = max(candidates, key=os.path.getmtime)

    log(f"Research folder: {research_folder}")

    selfcheck_flag = _load_selfcheck_flag(phase, session_key)

    if selfcheck_flag is None:
        # ========================================
        # 1st Stage: Self-check prompt
        # ========================================
        log(f"1st stage: sending self-check prompt to main Claude session")

        hypothesis = phase_info.get("hypothesis")
        selfcheck_prompt = _build_selfcheck_prompt(phase, research_folder or "(unknown)", hypothesis,
                                                   shadow=_is_shadow_mode(phase_info))

        # Save flag with current transcript length (pre-selfcheck)
        _save_selfcheck_flag(phase, session_key, len(conversation_text))

        # Block stop and send self-check prompt to main Claude
        output_decision("block", f"[AUTO-RESPONDER] {selfcheck_prompt}")
        return

    # ========================================
    # 2nd Stage: LLM decision
    # ========================================
    log(f"2nd stage: LLM decision (selfcheck done)")

    # Use transcript length from BEFORE self-check for GPT-5.2 context
    pre_selfcheck_len = selfcheck_flag.get("transcript_len", len(conversation_text))
    if pre_selfcheck_len < len(conversation_text):
        # Trim conversation_text to pre-selfcheck length
        conversation_text_for_llm = conversation_text[:pre_selfcheck_len]
        log(f"Using pre-selfcheck transcript: {pre_selfcheck_len} chars (current: {len(conversation_text)})")
    else:
        conversation_text_for_llm = conversation_text
        log(f"Transcript unchanged since selfcheck: {len(conversation_text)} chars")

    # Delete selfcheck flag — next Stop will start fresh (1st stage again)
    _delete_selfcheck_flag(phase)

    # ========================================
    # Step 5.7: Fixed (deterministic) responder mode — IC-ablation path
    # ========================================
    responder_mode = _get_responder_mode(config)
    if responder_mode == "fixed":
        hypothesis = phase_info.get("hypothesis")
        shadow = _is_shadow_mode(phase_info)
        if shadow:
            _shadow_premerge_for_fixed(research_folder, transcript_path, hypothesis)
        passed, check_summary = _run_deterministic_check(phase, research_folder, hypothesis)
        log(f"Fixed responder mode: deterministic check {'PASSED' if passed else 'FAILED'}")

        if passed:
            try:
                phase_complete_lock = CACHE_DIR / f"{phase}_complete.lock"
                phase_complete_lock.write_text(session_key)
                log(f"Created PHASE_COMPLETE lock: {phase_complete_lock}")
            except Exception as _e:
                log(f"WARNING: failed to create PHASE_COMPLETE lock: {_e}")
            output_decision(
                "approve",
                f"[PHASE-RESPONDER] Phase {phase} complete (deterministic check, fixed mode)",
            )
            return

        if shadow and any(n in check_summary for n in
                          ("verification_state.yaml", "04_checkpoint.yaml", "03_tasks.yaml")):
            # R8: bare filename mentions in the summary + instruction 3's
            # "create every missing output" would otherwise tell the model to
            # write the forbidden files.
            check_summary += (
                "\n  NOTE (ABLATION MODE): items above naming verification_state.yaml, "
                "04_checkpoint.yaml, or 03_tasks.yaml are satisfied by restating the "
                "corresponding state in a ```state fenced block — do NOT create or edit "
                "those files."
            )
        fixed_prompt = _build_fixed_resume_prompt(phase, check_summary, research_folder, hypothesis)
        if shadow:
            # Neutralize residual file-access wording + append the reminder.
            fixed_prompt = _shadow_sanitize_resume(fixed_prompt)
        log(f"Fixed responder mode: blocking stop with fixed resume prompt ({len(fixed_prompt)} chars)")
        output_decision("block", f"[AUTO-RESPONDER] {fixed_prompt}")
        return

    # ========================================
    # Step 6: Load API key
    # ========================================
    openrouter = config.get("openrouter", {})
    if not openrouter.get("enabled", True):
        log("OpenRouter disabled — allowing stop")
        output_decision("approve", f"[PHASE-RESPONDER] LLM disabled for {phase}")
        return

    api_key_env = openrouter.get("api_key_env", "OPENROUTER_API_KEY")
    api_key = load_api_key(project_dir or str(SCRIPT_DIR.parent.parent), api_key_env)

    if not api_key:
        log("No API key — allowing stop")
        output_decision("approve", f"[PHASE-RESPONDER] No API key for {phase}")
        return

    # ========================================
    # Step 7: Load and prepare prompt
    # ========================================
    prompt_file = config.get("prompt_file", "")

    if not prompt_file:
        global_config_path = SCRIPT_DIR / "auto_responder_config.yaml"
        try:
            import yaml as _yaml
            with open(global_config_path, "r", encoding="utf-8") as _f:
                global_config = _yaml.safe_load(_f) or {}
            prompts_dir = global_config.get("prompts_dir", "")
            if prompts_dir:
                prompt_file = str(Path(prompts_dir) / f"{phase}_responder.md")
                log(f"prompt_file resolved from prompts_dir: {prompt_file}")
        except Exception as e:
            log(f"Warning: failed to load global config for prompts_dir: {e}")

    prompt_content = load_and_prepare_prompt(prompt_file, config)

    if not prompt_content:
        log("Failed to load prompt — allowing stop")
        output_decision("approve", f"[PHASE-RESPONDER] Failed to load prompt for {phase}")
        return

    # VSA-IC shadow mode: teach the orchestrator about the state relay so its
    # step detection / completion criteria / resume wording stay consistent.
    if _is_shadow_mode(phase_info):
        prompt_content += _SHADOW_ORCHESTRATOR_ADDENDUM
        log("Shadow mode: appended ablation override to orchestrator prompt")

    # ========================================
    # Step 8: Snapshot-based file diff
    # ========================================
    if research_folder:
        file_diff_summary = build_file_diff_summary(phase, research_folder)
    else:
        file_diff_summary = "No research folder detected."

    # ========================================
    # Step 9: Call LLM
    # ========================================
    llm_response = call_phase_llm(
        conversation_text=conversation_text_for_llm,
        file_diff_summary=file_diff_summary,
        prompt_content=prompt_content,
        config=config,
        api_key=api_key,
    )

    if llm_response is None:
        log("LLM API failed — blocking stop with retry")
        output_decision(
            "block",
            f"[AUTO-RESPONDER] LLM API temporarily failed. Stop and wait.",
        )
        return

    # ========================================
    # Step 10: Parse LLM response
    # ========================================
    response_stripped = llm_response.strip()

    # Check for PHASE_COMPLETE
    if response_stripped.upper().startswith("PHASE_COMPLETE"):
        log(f"LLM decided: PHASE_COMPLETE for {phase}")
        try:
            phase_complete_lock = CACHE_DIR / f"{phase}_complete.lock"
            phase_complete_lock.write_text(session_key)
            log(f"Created PHASE_COMPLETE lock: {phase_complete_lock}")
        except Exception as _e:
            log(f"WARNING: failed to create PHASE_COMPLETE lock: {_e}")
        output_decision("approve", f"[PHASE-RESPONDER] Phase {phase} complete (LLM confirmed)")
        return

    # Check for MUST_STOP
    if response_stripped.upper().startswith("MUST_STOP"):
        reason = response_stripped[len("MUST_STOP:"):].strip() if ":" in response_stripped else response_stripped
        log(f"LLM decided: MUST_STOP for {phase}: {reason[:100]}")
        try:
            must_stop_path = CACHE_DIR / "must_stop.json"
            with open(must_stop_path, "w", encoding="utf-8") as _f:
                json.dump({"phase": phase, "reason": reason}, _f, indent=2)
            log(f"Wrote must_stop.json: {must_stop_path}")
        except Exception as _e:
            log(f"WARNING: failed to write must_stop.json: {_e}")
        output_decision("approve", f"[PHASE-RESPONDER] MUST_STOP: {reason[:200]}")
        return

    # Otherwise: resume prompt — block stop and send it
    log(f"LLM generated resume prompt ({len(response_stripped)} chars)")
    if _is_shadow_mode(phase_info):
        # Belt-and-braces: even with the orchestrator addendum, never let a
        # resume prompt instruct Claude to touch the VSA files (this exact
        # leak caused the 2026-07-09 dl4c R8 violation).
        response_stripped = _shadow_sanitize_resume(response_stripped)
    output_decision("block", f"[AUTO-RESPONDER] {response_stripped}")
    return


if __name__ == "__main__":
    # When called directly (not via hook_router), read stdin
    hook_info = {}
    try:
        if not sys.stdin.isatty():
            stdin_data = sys.stdin.read()
            if stdin_data.strip():
                hook_info = json.loads(stdin_data)
    except Exception:
        pass

    main(hook_info)
