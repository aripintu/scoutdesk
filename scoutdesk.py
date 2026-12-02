#!/usr/bin/env python3
"""ScoutDesk - an opportunity scout for a solo hackathon & bounty hunter.

ScoutDesk reads opportunity listings (hackathons, bounties, builder rounds)
from a folder, evaluates each one against a standing "house rules" profile
with an OpenMinion agent, has a skeptic subagent re-check every GO verdict,
and records approved verdicts in a persistent ledger so re-runs skip
opportunities that were already evaluated and have not changed.

Built on the OpenMinion 0.1 Python SDK (openminion==0.1.24):
  - decorated callable tools (@tool) with risk scopes
  - the approval-gated record_verdict tool call is the verdict of record;
    typed output (Agent(output_type=...)) runs as a second channel and is
    cross-checked against it (typed output alone was not reliable with
    small local models - see BUILDING_BLOCKS_TESTED.md, finding F4)
  - durable sessions (follow-up questions keep context)
  - human approval callback gating the write tool
  - delegation via subagent() for the skeptic pass
  - provider routing: local Ollama by default, OpenRouter :free optional

Usage:
    python scoutdesk.py run samples/ [--auto-approve] [--followup "question"]
    python scoutdesk.py ledger
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from datetime import date
from pathlib import Path

# Keep the whole demo self-contained: with OPENMINION_HOME pointed at the
# project root, OpenMinion keeps its state in ./.openminion (gitignored).
os.environ.setdefault("OPENMINION_HOME", str(Path.cwd()))

# Workaround (see BUILDING_BLOCKS_TESTED.md, finding F1): httpx 0.29 builds
# proxy mount keys from NO_PROXY even when no proxy is configured, and a bare
# "::1" entry makes it construct the invalid key "all://*[::1]", which raises
# httpx.InvalidURL("Invalid port: ':1]'") and kills every provider call.
# Drop bare/bracketed IPv6 entries from NO_PROXY before importing openminion.
for _var in ("NO_PROXY", "no_proxy"):
    _raw = os.environ.get(_var)
    if _raw:
        _kept = [
            e.strip()
            for e in _raw.split(",")
            if e.strip() and ":" not in e.strip().strip("[]")
        ]
        os.environ[_var] = ",".join(_kept) or "localhost,127.0.0.1"

# Finding F3 (see BUILDING_BLOCKS_TESTED.md): the brain's default turn time
# limit is 300s (BrainConfig.max_elapsed_ms), which a small local model
# cannot meet for a multi-tool turn. Raise it unless the caller set it.
os.environ.setdefault("OPENMINION_BRAIN_MAX_ELAPSED_MS", "1800000")

from pydantic import BaseModel, Field, field_validator  # noqa: E402

from openminion import (  # noqa: E402
    Agent,
    AgentOutputValidationError,
    ProviderError,
    TurnTimeoutError,
    subagent,
    tool,
)

# --------------------------------------------------------------------------
# House rules: the standing builder profile every listing is judged against.
# --------------------------------------------------------------------------

HOUSE_RULES = [
    "Entry must be free: no entry fee, no paid credits, no deposit.",
    "Solo participation must be allowed (teams optional is fine).",
    "No face/video KYC before winning; an ID check at payout time is OK.",
    "Judging must not be based on X/Twitter or other social-media engagement.",
    "No mainnet capital, real-money trading, or real-money spend required.",
    "The deadline must be at least 5 days away from today.",
    "Cash or stablecoin prizes score highest; token prizes with lockups "
    "downgrade the score; non-cash prizes downgrade it further.",
]

MIN_DAYS_TO_DEADLINE = 5

STATE_DIR = Path(os.environ.get("SCOUTDESK_STATE", ".scoutdesk"))
LEDGER_PATH = STATE_DIR / "ledger.json"


# --------------------------------------------------------------------------
# Persistent ledger (application-level memory across runs)
# --------------------------------------------------------------------------

def load_ledger() -> list[dict]:
    if LEDGER_PATH.exists():
        return json.loads(LEDGER_PATH.read_text(encoding="utf-8"))
    return []


def save_ledger(entries: list[dict]) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    LEDGER_PATH.write_text(json.dumps(entries, indent=2), encoding="utf-8")


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def already_evaluated(entries: list[dict], name: str, digest: str) -> bool:
    return any(e["name"] == name and e["sha256"] == digest for e in entries)


# --------------------------------------------------------------------------
# Deterministic helpers (unit-tested without a model)
# --------------------------------------------------------------------------

def compute_days_until(deadline_iso: str, today: date) -> int:
    """Whole days from `today` until the ISO deadline (negative if past)."""
    return (date.fromisoformat(deadline_iso) - today).days


def list_opportunity_files(folder: Path) -> list[Path]:
    return sorted(folder.glob("*.md"))


_DEADLINE_RE = re.compile(r"Deadline:\s*(\d{4}-\d{2}-\d{2})")


def extract_deadline(text: str) -> str | None:
    """Pull the ISO deadline out of a listing's `Deadline:` line, if any."""
    match = _DEADLINE_RE.search(text)
    return match.group(1) if match else None


# --------------------------------------------------------------------------
# OpenMinion tools. The folder being evaluated is bound at run time.
# --------------------------------------------------------------------------

_CURRENT_FOLDER: Path | None = None


@tool(min_scope="READ_ONLY", idempotent=True)
def read_opportunity(filename: str) -> str:
    """Read one opportunity listing file from the folder being evaluated."""
    if _CURRENT_FOLDER is None:
        return "ERROR: no folder bound"
    path = (_CURRENT_FOLDER / filename).resolve()
    if _CURRENT_FOLDER.resolve() not in path.parents or not path.exists():
        return f"ERROR: no such listing: {filename}"
    return path.read_text(encoding="utf-8")


@tool(min_scope="READ_ONLY", idempotent=True)
def days_until(deadline_iso: str) -> str:
    """Return how many whole days remain until an ISO date (YYYY-MM-DD).

    Use this instead of doing date arithmetic yourself.
    """
    try:
        return str(compute_days_until(deadline_iso, date.today()))
    except ValueError:
        return "ERROR: not an ISO date"


_VERDICT_SYNONYMS = {
    "GO": "GO",
    "APPROVED": "GO",
    "APPROVE": "GO",
    "YES": "GO",
    "MAYBE": "MAYBE",
    "CONSIDER": "MAYBE",
    "UNSURE": "MAYBE",
    "SKIP": "SKIP",
    "REJECTED": "SKIP",
    "REJECT": "SKIP",
    "NO": "SKIP",
}


def normalize_verdict(raw: str) -> str:
    """Map a model-produced verdict label onto GO / MAYBE / SKIP.

    Small local models invent synonyms ("Approved"); the ledger and the
    typed output must stay in the canonical label set.
    """
    return _VERDICT_SYNONYMS.get(str(raw).strip().upper(), "MAYBE")


@tool(min_scope="WRITE_SAFE", dangerous=True)
def record_verdict(name: str, verdict: str, score: int, reason: str) -> str:
    """Record a final verdict for an opportunity in the persistent ledger.

    This writes to disk, so it is approval-gated. Call it exactly once per
    evaluated opportunity, after the verdict is final. The verdict must be
    one of GO, MAYBE, SKIP.
    """
    entries = load_ledger()
    entries.append(
        {
            "name": name,
            "sha256": "",  # filled by the caller-side wrapper below
            "verdict": normalize_verdict(verdict),
            "score": max(0, min(100, int(score))),
            "reason": reason,
            "evaluated_on": date.today().isoformat(),
        }
    )
    save_ledger(entries)
    return f"recorded: {name} -> {normalize_verdict(verdict)} ({score}/100)"


# --------------------------------------------------------------------------
# Typed outputs
# --------------------------------------------------------------------------

class OpportunityVerdict(BaseModel):
    name: str = Field(description="Opportunity name exactly as in the listing")
    verdict: str = Field(description="One of: GO, MAYBE, SKIP")

    @field_validator("verdict", mode="before")
    @classmethod
    def _normalize(cls, value: object) -> object:
        return normalize_verdict(str(value)) if isinstance(value, str) else value
    score: int = Field(description="Fit score 0-100 against the house rules")
    violated_rules: list[str] = Field(
        description="House rules the listing violates, quoted or paraphrased"
    )
    reason: str = Field(description="One-sentence justification of the verdict")


class SkepticCheck(BaseModel):
    """Kept for reference: the skeptic originally returned this typed
    verdict; v3 uses the flag_problem tool call as the signal instead
    (see finding F4 in BUILDING_BLOCKS_TESTED.md)."""

    holds: bool = Field(description="True if the GO verdict survives scrutiny")
    problem: str = Field(description="The violated rule found, or 'none'")


# --------------------------------------------------------------------------
# Approval handling
# --------------------------------------------------------------------------

def make_approval_callback(auto_approve: bool):
    def _callback(tool_name: str, arguments: dict, detail: str) -> bool:
        print(f"  [approval] tool={tool_name} args={arguments} detail={detail!r}")
        if auto_approve:
            print("  [approval] auto-approved (--auto-approve)")
            return True
        answer = input("  [approval] approve this write? [y/N] ").strip().lower()
        return answer == "y"

    return _callback


# --------------------------------------------------------------------------
# Core evaluation flow
# --------------------------------------------------------------------------

INSTRUCTIONS = (
    "You are ScoutDesk, an opportunity scout for a solo builder. "
    "You judge hackathon and bounty listings against these house rules:\n"
    + "\n".join(f"- {r}" for r in HOUSE_RULES)
    + "\n\nFor each listing you are given: first call read_opportunity to "
    "get the full text, then call days_until with the listing's deadline to "
    "get the exact days remaining (never do date math yourself). HARD RULE: "
    "if days_until returns less than 5 - including any negative number, "
    "which means the deadline already passed - the verdict MUST be SKIP, "
    "no exceptions. When you record the verdict, use name = the listing's "
    "title (the words after '# ' on its first line), and a reason that "
    "mentions the prize and the days remaining. Score discipline: GO means "
    "score 70-100, MAYBE means 40-69, SKIP means 0-39. A listing that "
    "violates the entry-fee, solo, KYC, engagement-judging, mainnet-capital, "
    "or minimum-days rule is a SKIP. Token/lockup/non-cash prizes alone make "
    "it at most a MAYBE. A clean listing with a cash/stablecoin prize and a "
    "comfortable deadline is a GO. When you are asked to record a verdict, "
    "call record_verdict exactly once with it - that call is the official "
    "record. Work one step at a time: when you are asked to read a listing, "
    "just read it and report the facts; record the verdict only when asked."
)

_SKEPTIC_FLAGS: list[str] = []


@tool(min_scope="READ_ONLY", idempotent=True)
def flag_problem(problem: str) -> str:
    """Skeptic-only tool: call this ONLY if a GO verdict violates a house
    rule. Recording a flag downgrades the verdict to MAYBE."""
    _SKEPTIC_FLAGS.append(problem)
    return f"flag recorded: {problem}"


def apply_guardrails(verdict: OpportunityVerdict, path: Path) -> OpportunityVerdict:
    """Deterministic backstop for the one rule that is mechanically
    checkable: the deadline. Small local models sometimes ignore the
    days_until result; the application, not the model, owns this rule."""
    deadline = extract_deadline(path.read_text(encoding="utf-8"))
    if deadline is None:
        return verdict
    days = compute_days_until(deadline, date.today())
    if days < MIN_DAYS_TO_DEADLINE and verdict.verdict != "SKIP":
        print(
            f"  guardrail: deadline {deadline} is {days} days away "
            f"(< {MIN_DAYS_TO_DEADLINE}) - overriding {verdict.verdict} to SKIP"
        )
        return verdict.model_copy(
            update={
                "verdict": "SKIP",
                "score": min(verdict.score, 20),
                "reason": verdict.reason
                + f" [guardrail: deadline {deadline} is only {days} days away]",
            }
        )
    return verdict


SKEPTIC_INSTRUCTIONS = (
    "You are a strict skeptic. A scout proposed a GO verdict for the listing "
    "below. Re-read the listing text and check it against these house rules:\n"
    + "\n".join(f"- {r}" for r in HOUSE_RULES)
    + "\n\nIf - and only if - a rule is violated, call flag_problem with the "
    "violated rule as the argument. If no rule is violated, do NOT call any "
    "tool; just reply with the single word: holds"
)


def _verdict_from_ledger(
    path: Path, ledger_size_before: int, note: str = ""
) -> OpportunityVerdict | None:
    """The record_verdict tool call is the verdict of record: if a new
    ledger entry appeared during this listing's turn, that is the verdict."""
    entries = load_ledger()
    if len(entries) <= ledger_size_before:
        return None
    last = entries[-1]
    if last.get("sha256"):
        return None
    if note:
        print(f"  {note}")
    return OpportunityVerdict(
        name=path.stem,
        verdict=last["verdict"],
        score=last["score"],
        violated_rules=[],
        reason=last["reason"],
    )


MAX_PHASE_ATTEMPTS = 3


def _phase_reply_ok(label: str, reply: str) -> bool:
    """Heuristic check that a non-record phase actually did its step.

    A failed small-model turn often returns an empty tool-call envelope
    as text ('{"tool_calls": []}') or a one-line non-answer; a real fact
    report is longer and, for the days phase, contains a number.
    """
    if not reply or '"tool_calls": []' in reply:
        return False
    if len(reply) < 80:
        return False
    if label == "days" and not any(ch.isdigit() for ch in reply):
        return False
    return True


def evaluate_listing(
    agent: Agent,
    skeptic: Agent,
    path: Path,
    approval_callback,
) -> OpportunityVerdict | None:
    """Run one listing through scout + (on GO) skeptic, return final verdict.

    The evaluation is driven as three single-purpose turns in the same
    durable session - read/facts, date math, then record. Across 13
    observed turns on 0.1.24, the brain never chained the full 3-tool
    workflow in one turn with small local models (tool_request_count was
    0-2 per turn, and most turns were classified "respond"); narrow turns
    execute their tool reliably. Each phase is verified by its observable
    effect and retried up to MAX_PHASE_ATTEMPTS times - small-model turns
    are probabilistic, so the driver, not hope, carries the workflow.
    See BUILDING_BLOCKS_TESTED.md, F11.
    """
    ledger_size_before = len(load_ledger())

    read_prompt = (
        f"Step 1 of 3. Use read_opportunity to read the listing file named "
        f"'{path.name}'. Then report, from the file only: its title, the "
        "prize, the deadline as an ISO date, and whether it requires "
        "face/video verification before judging, judging by X engagement, "
        "or spending your own mainnet capital. Do not record a verdict yet."
    )
    listing_text = path.read_text(encoding="utf-8")
    title_match = re.search(r"^#\s+(.+)$", listing_text, re.MULTILINE)
    title = title_match.group(1).strip() if title_match else path.stem
    deadline = extract_deadline(listing_text)
    days_prompt = (
        f"Step 2 of 3. Call days_until with {deadline} (the deadline of "
        f"'{title}') and report the exact number of days remaining. "
        "Do not record a verdict yet."
    )
    record_prompt = (
        f"Step 3 of 3. Call record_verdict NOW - do not reply with text, "
        f"only call the tool. Arguments: name = '{title}', verdict = your "
        "GO / MAYBE / SKIP judgement of this listing against your house "
        "rules, score = a matching score (GO 70-100, MAYBE 40-69, SKIP "
        "0-39), reason = one sentence naming the prize, the days "
        "remaining, and any house rule that was hit."
    )
    phases = (("read", read_prompt), ("days", days_prompt),
              ("record", record_prompt))
    for label, prompt in phases:
        for attempt in range(1, MAX_PHASE_ATTEMPTS + 1):
            suffix = "" if attempt == 1 else (
                " (previous attempt did not complete this step - "
                "do exactly this step now)"
            )
            try:
                result = agent.run(
                    prompt + suffix,
                    approval_callback=approval_callback,
                    timeout_seconds=1800,
                )
                reply = (result.text or "").strip()
                if reply:
                    print(f"  scout ({label}): {reply[:300]}")
            except (ProviderError, TurnTimeoutError,
                    AgentOutputValidationError) as exc:
                print(f"  ! {label} turn failed for {path.name}: "
                      f"{type(exc).__name__}: {exc}")
                reply = ""
            if _verdict_from_ledger(path, ledger_size_before) is not None:
                break  # verdict recorded; remaining phases unnecessary
            if label != "record" and _phase_reply_ok(label, reply):
                break  # phase produced its observable output
            if attempt < MAX_PHASE_ATTEMPTS:
                print(f"  ~ {label} phase incomplete; retrying "
                      f"({attempt + 1}/{MAX_PHASE_ATTEMPTS})")
        if _verdict_from_ledger(path, ledger_size_before) is not None:
            break

    verdict = _verdict_from_ledger(path, ledger_size_before)
    if verdict is None:
        print("  ! no verdict was recorded for this listing")
        return None
    print(
        f"  scout: {verdict.verdict} ({verdict.score}/100) - {verdict.reason}"
    )

    if verdict.verdict == "GO":
        listing_text = path.read_text(encoding="utf-8")
        check_prompt = (
            f"Scout verdict: GO ({verdict.score}/100) for '{verdict.name}'.\n\n"
            f"Listing text:\n{listing_text}"
        )
        _SKEPTIC_FLAGS.clear()
        try:
            skeptic.run(check_prompt, timeout_seconds=1800)
        except (ProviderError, TurnTimeoutError) as exc:
            print(f"  ! skeptic pass failed: {type(exc).__name__}: {exc}")
            return verdict
        if _SKEPTIC_FLAGS:
            problem = _SKEPTIC_FLAGS[0]
            print(f"  skeptic: DOWNGRADED - {problem}")
            verdict = verdict.model_copy(
                update={
                    "verdict": "MAYBE",
                    "reason": verdict.reason + f" [skeptic: {problem}]",
                }
            )
        else:
            print("  skeptic: GO holds (no flag_problem call)")
    return verdict


def cmd_run(args: argparse.Namespace) -> int:
    global _CURRENT_FOLDER
    folder = Path(args.folder)
    if not folder.is_dir():
        print(f"folder not found: {folder}")
        return 2
    _CURRENT_FOLDER = folder

    files = list_opportunity_files(folder)
    ledger = load_ledger()
    pending: list[Path] = []
    for path in files:
        digest = content_hash(path.read_text(encoding="utf-8"))
        if not args.fresh and already_evaluated(ledger, path.stem, digest):
            print(f"= skip (already evaluated, unchanged): {path.name}")
        else:
            pending.append(path)

    if not pending and not args.followup:
        print("Nothing new to evaluate.")
        return 0

    session_id = args.session or f"scoutdesk-{date.today().isoformat()}"
    approval_callback = make_approval_callback(args.auto_approve)
    model = args.model or os.environ.get("SCOUTDESK_MODEL") or None

    with Agent(
        instructions=INSTRUCTIONS,
        tools=[read_opportunity, days_until, record_verdict],
        session_id=session_id,
        model=model,
    ) as agent:
        skeptic = subagent(
            agent,
            instructions=SKEPTIC_INSTRUCTIONS,
            tools=[flag_problem],
            name="skeptic",
            timeout_seconds=1800,
        )
        for path in pending:
            print(f"\n> evaluating {path.name} ...")
            verdict = evaluate_listing(agent, skeptic, path, approval_callback)
            if verdict is None:
                continue
            verdict = apply_guardrails(verdict, path)
            # The record_verdict tool wrote the verdict but cannot know the
            # content hash; patch it in so change-detection works next run.
            entries = load_ledger()
            digest = content_hash(path.read_text(encoding="utf-8"))
            for entry in reversed(entries):
                if not entry["sha256"]:
                    entry["sha256"] = digest
                    entry["name"] = path.stem
                    # Keep the ledger truthful if the guardrail overrode
                    # the model's recorded verdict.
                    entry["verdict"] = verdict.verdict
                    entry["score"] = verdict.score
                    entry["reason"] = verdict.reason
                    break
            save_ledger(entries)

        if args.followup:
            print(f"\n> follow-up (same session): {args.followup}")
            answer = agent.run(
                args.followup,
                approval_callback=approval_callback,
                timeout_seconds=1800,
            )
            print(f"\n{answer.text}")

    print("\nDone. Ledger:")
    for entry in load_ledger():
        print(
            f"  - {entry['name']}: {entry['verdict']} "
            f"({entry['score']}/100) on {entry['evaluated_on']}"
        )
    return 0


def cmd_ledger(_args: argparse.Namespace) -> int:
    entries = load_ledger()
    if not entries:
        print("Ledger is empty.")
        return 0
    for entry in entries:
        print(json.dumps(entry, indent=2))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="scoutdesk", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="evaluate listings in a folder")
    p_run.add_argument("folder")
    p_run.add_argument("--session", default=None, help="durable session id")
    p_run.add_argument("--model", default=None,
                       help="provider model id (default: config default)")
    p_run.add_argument(
        "--auto-approve",
        action="store_true",
        help="approve record_verdict writes without prompting",
    )
    p_run.add_argument(
        "--followup",
        default=None,
        help="ask a follow-up question in the same session afterwards",
    )
    p_run.add_argument(
        "--fresh",
        action="store_true",
        help="re-evaluate even listings already in the ledger",
    )
    p_run.set_defaults(func=cmd_run)

    p_ledger = sub.add_parser("ledger", help="print the verdict ledger")
    p_ledger.set_defaults(func=cmd_ledger)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
