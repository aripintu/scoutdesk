# ScoutDesk — an opportunity-scout agent built on OpenMinion 0.1

**Cortensor Hackathon #5 entry.** ScoutDesk is a small, repeatable workflow
agent for a solo hackathon/bounty hunter. It reads opportunity listings
(hackathons, bounties, grants) from a folder, judges each one against a
standing "house rules" profile, and records a verdict — **GO / MAYBE /
SKIP** with a score and a reason — into a persistent ledger. Every write is
human-gated, every GO is re-checked by a skeptic subagent, and the one
mechanically checkable rule (deadline ≥ 5 days away) is also enforced by a
deterministic guardrail in plain Python.

It runs **fully locally** (Ollama + Qwen2.5) at **$0 model cost** — no API
key, nothing leaves the machine — and the same code re-points to a hosted
`:free` model on OpenRouter with one configuration command.

## Why this exists

A solo hunter sees dozens of listings a week. Most are quietly wrong for
them: entry fees, team-only, face-verification before you can even submit,
prizes in locked tokens, judging by social-media engagement, deadlines in
48 hours. Reading each listing carefully is the bottleneck. ScoutDesk
encodes the hunter's standing rules once and applies them tirelessly:

1. Free to enter.
2. Solo participation allowed.
3. No face/video identity verification before winning (ordinary ID checks
   at payout are fine).
4. Judging must not be based on X/social-media engagement.
5. No spending your own mainnet capital to participate.
6. Deadline at least 5 days away.
7. Cash or stablecoin prizes preferred; locked-token prizes downgrade the
   verdict.

## Workflow

```
 listings/*.md                house rules (in agent instructions)
      |                                  |
      v                                  v
 +-------------------------------------------------------------+
 |  Scout agent (one durable OpenMinion session per run)       |
 |                                                             |
 |  per listing, three single-purpose turns:                   |
 |    turn 1  read_opportunity  -> facts (title/prize/deadline)|
 |    turn 2  days_until        -> exact days remaining        |
 |    turn 3  record_verdict    -> GO/MAYBE/SKIP + score       |
 |              |                                              |
 |              +-- approval callback (human gate; the ONLY    |
 |                  write in the system passes through here)   |
 +-------------------------------------------------------------+
      | verdict of record = the ledger entry the tool wrote
      v
 .scoutdesk/ledger.json  (persistent; content-hash dedup —
                          re-runs skip unchanged listings)
      |
      +-- verdict GO? --> skeptic subagent re-reads the listing;
      |                   flag_problem tool call downgrades GO -> MAYBE
      |
      +-- deterministic guardrail: deadline parsed in Python;
          < 5 days and verdict != SKIP  =>  override to SKIP (logged)
      |
      v
 optional follow-up question in the same session
 ("Which opportunity did you mark GO? ...")
```

**Why three turns per listing?** Measured finding F11 in
[BUILDING_BLOCKS_TESTED.md](BUILDING_BLOCKS_TESTED.md): with small local
models, a single turn never chained the full 3-tool workflow (0–2 tool
calls per turn across 13 observed turns). Single-purpose turns execute
their one tool reliably. The session — not the turn — is the unit of
workflow state.

## Setup

Requirements: Python 3.11+, [Ollama](https://ollama.com) for local
inference (or an OpenRouter API key for hosted `:free` models).

```bash
cd cortensor-entry
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt        # openminion==0.1.24

# local model (one-time, ~1 GB)
ollama pull qwen2.5:1.5b
ollama serve &                                    # http://127.0.0.1:11434

# one-time OpenMinion configuration for this project
.venv/bin/python configure.py --model qwen2.5:1.5b
.venv/bin/openminion doctor                       # optional sanity check
```

`configure.py` runs the official `openminion setup`, then patches the
connection to the *native* tool-calling strategy and pins the model list
(findings F5/F12 explain why both patches exist). All runtime state is
project-local (`OPENMINION_HOME` = this folder, state in `./.openminion/`).

Hosted alternative (same code):

```bash
OPENROUTER_API_KEY=... .venv/bin/python configure.py \
    --provider openrouter --model nvidia/nemotron-3-ultra-550b-a55b:free
```

## Run the demo

```bash
# evaluate the six bundled sample listings (interactive approval)
.venv/bin/python scoutdesk.py run samples/

# same, approving writes automatically (the mode used for recorded runs)
.venv/bin/python scoutdesk.py run samples/ --auto-approve \
    --model qwen2.5:1.5b --session scoutdesk-demo \
    --followup "Which opportunity did you mark GO? And what single change to the Locked Token Sprint would upgrade it from MAYBE to GO?"

# show the ledger; re-running `run` skips unchanged, already-judged files
.venv/bin/python scoutdesk.py ledger
.venv/bin/python scoutdesk.py run samples/        # all six skip
```

Point it at your own folder of listing files (one `.md` per opportunity,
with a `Deadline: YYYY-MM-DD` line) to use it for real triage.

## Recorded demo run (2 Dec 2026)

Configuration: `openminion 0.1.24`, Ollama 0.40.19, `qwen2.5:1.5b`, native
tool-calling strategy, `--auto-approve`. Model cost: **$0** (local
inference; on a 1.5-vCPU sandbox each turn takes minutes — a laptop GPU
or a hosted `:free` model is far faster).

<!-- RUN_RESULTS -->
Verified end-to-end pipeline run (session `scoutdesk-ledger-20261202`,
2 Dec 2026; full log committed as `run-ledger-20261202.log`). A single
listing — the NexusPay fixture, run from a one-file folder holding an
identical copy of `samples/nexuspay-builder-challenge.md` — went through
the three-phase driver:

- **Read:** `read_opportunity` executed; the extracted facts were
  correct (title, 1,500 USDT prize, deadline 2026-12-11, no face/video
  verification, sponsor-team judging, no mainnet capital).
- **Days:** `days_until` executed on all three attempts and returned
  **9** every time (runtime event store) — but the runtime's freshness
  verifier replaced each turn's final answer with its canned refusal
  ("Missing exact-date evidence…"), so the driver's reply check kept
  retrying a tool that had already succeeded. This is new finding
  **F13**; the deterministic guardrail independently recomputed the
  deadline (9 days ≥ 5, no override).
- **Record:** the first attempt emitted the tool call as prose (the
  driver's effect check rejected it); the second executed
  `record_verdict` through the approval gate and wrote the ledger
  entry below — the verdict of record, quoted verbatim from
  `.scoutdesk/ledger.json` on disk:

```json
{
  "name": "nexuspay-builder-challenge",
  "sha256": "9ac026b8f28e7278",
  "verdict": "GO",
  "score": 95,
  "reason": "The listing meets the entry requirements and offers unique value to the developer community. The deadline is exactly 5 days away.",
  "evaluated_on": "2026-12-02"
}
```

Two honest caveats, both visible in the log: the recorded reason's
"exactly 5 days away" is the model's own wording — the tool-computed
figure is 9 days (see F13 for why the grounded value never reached the
record turn); and the skeptic pass on this GO did not complete — its
`flag_problem` call was malformed and blocked by argument validation,
and its turn then timed out, so no downgrade was recorded and the
verdict stands as written (a failed skeptic pass leaves the verdict
unchanged, by design, and is logged rather than hidden).

An earlier pipeline run on 1 Dec (session `scoutdesk-3phase`) completed
the same read → days → record chain with a GO verdict, but its ledger
file did not survive a runtime restart; the 2 Dec run above was made to
regenerate the artifact, and its entry is the one on disk. A full
six-listing folder run was also attempted on 1 Dec and did not finish
on this sandbox (the first listing's phases consumed the session; see
F11) — per-listing outcomes are always read from the resulting ledger,
never invented.
<!-- /RUN_RESULTS -->

Expected verdicts for the samples (each fixture isolates one rule):
NexusPay Builder Challenge → GO (clean); Locked Token Sprint → MAYBE
(100% locked-token prize); Verified Builders Cup → SKIP (recorded face
verification *before* the first submission); Social Clout Showdown → SKIP
(judged by X likes/reposts); Mainnet Trading Arena → SKIP (requires $500
of your own mainnet capital); Autumn Micro Bounty → SKIP (deadline
already past — also the guardrail's regression fixture).

## Tests

```bash
.venv/bin/python -m unittest discover -s tests   # 13 tests
```

Covers the deterministic core: date math, deadline extraction, the
guardrail override, verdict-label normalization, ledger round-trip and
content-hash dedup, and sample-listing parsing.

## Repo map

| File | What it is |
|---|---|
| `scoutdesk.py` | The agent: tools, house rules, 3-turn driver, skeptic, guardrail, ledger, CLI |
| `configure.py` | One-time provider setup + the strategy/model-list patches (F5, F12) |
| `samples/` | Six fixture listings, one per house rule |
| `tests/test_scoutdesk.py` | Unit tests for the deterministic core |
| `BUILDING_BLOCKS_TESTED.md` | Per-block report + findings F1–F13 with repro steps |
| `WHAT_WE_LEARNED.md` | Lessons, surprises, prioritized recommendations for the SDK team |
| `requirements.txt` | `openminion==0.1.24` |

## Honest limitations

- Small local models judge noisily; the design contains that with tool
  normalization, the skeptic pass, and the deterministic guardrail, but a
  bigger/hosted model will judge better. The workflow does not change.
- One listing takes minutes on CPU-only hardware. This is a batch tool,
  not an interactive one.
- The verdict of record is the approval-gated tool call by design —
  typed output (`output_type=`) was evaluated and not relied on
  (finding F4).

## License

MIT — see `LICENSE`. Built by [@aripintu](https://github.com/aripintu)
for Cortensor Hackathon #5.
