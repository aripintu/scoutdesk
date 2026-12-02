# What We Learned — building ScoutDesk on OpenMinion 0.1

ScoutDesk is a small opportunity-scout agent for a solo hackathon/bounty
hunter: it reads listing files, judges each against a standing "house rules"
profile, records verdicts in a persistent ledger behind a human-approval
gate, and re-checks every GO with a skeptic subagent. It was built and run
entirely on local inference (Ollama + Qwen2.5) at $0 model cost. These are
the lessons, in the order we learned them.

## 1. Verify the turn, not the install

`pip install` succeeding and `doctor` passing 22 checks still left us one
environment variable away from total failure (finding F1: a bare `::1` in
`NO_PROXY` kills every provider call inside httpx). The single most valuable
habit of the project was running `doctor --check-turn` / `agent-check`
*before* writing application code. For alpha SDKs, "installed" means
nothing; "one real turn completed" is the first milestone that counts.

## 2. Budgets are part of the API surface — discover them on day one

The turn that "mysteriously failed" had actually been *stopped* by a
300-second brain budget we didn't know existed (F2/F3). Agent runtimes have
several nested budgets (facade timeout, brain elapsed, ticks, tool calls,
token caps), and on slow local models the defaults are calibrated for hosted
APIs. Inventory every budget knob before designing the workflow, and size
the workflow to the budget — or the budget will size it for you, mid-turn,
after the side effects already happened.

## 3. On small models, tool calls are the reliable structured output

We tried three ways to get a typed verdict out of the model (F4) and all
three failed; meanwhile the same models called tools — with the native
tool-calling strategy — completely and correctly. The shipped design treats
the approval-gated `record_verdict` **tool call** as the verdict of record
and reads it back from our own ledger. General rule for small/local models:
if a value must be structured, make it a tool argument, not a formatting
request in prose.

## 4. Strategy defaults matter more than model choice

The single biggest reliability jump came not from a bigger model but from
switching the Ollama connection from the preset's `fallback` tool-calling
strategy to `native` (F5). Under fallback, malformed calls (missing
arguments, wrong keys) reached the approval callback and then vanished
silently. Two corollaries: (a) when something "almost works," inspect the
provider preset before blaming the model; (b) a framework should validate
tool arguments *before* asking a human to approve them.

## 5. Keep mechanically checkable rules out of the model

The deadline rule ("at least 5 days away") is arithmetic on a date printed
in the listing. A 1.5B model got it wrong in both directions across runs
(F10). The shipped design gives the model a `days_until` tool for the
arithmetic *and* enforces the rule again in plain Python (the guardrail),
overriding the verdict with a logged annotation if needed. Models are for
judgement calls (Is this judging engagement-based? Is this prize really
locked?); code is for facts. The skeptic subagent then only has to police
judgement, which is the part that can't be mechanized.

## 6. Approvals are a product feature, not a checkbox

Putting the only write behind an approval callback changed how the whole
system feels: the agent can be given broad read access and strong opinions,
because nothing persists without a human (or an explicit `--auto-approve`
flag) saying yes. It also produced the cleanest demo moment — the console
shows the exact verdict and reasoning at the moment of approval. Our one
ask of the SDK: give the callback a human-readable summary to show
(F6), and validate arguments before the prompt (F5).

## 7. Local-first is a real tradeoff, and worth it for this use case

Running on Ollama meant $0 cost, no API key, and a scout that can read a
folder of personal notes/listings without anything leaving the machine.
The price is latency (minutes per turn on CPU) and judgement variance.
For a batch, human-in-the-loop workflow like triage, that trade is right.
For anything interactive, we'd route the same code to a hosted `:free`
model — the provider swap really is one command, which is OpenMinion's
best idea: the application never mentions a vendor.

## 8. Alpha SDKs reward reading the installed package

Three of our five findings were resolved by reading the installed source
(the env-override constant, the config parser accepting
`tool_call_strategy`, the adapter's schema-format path). The docs are good
but trail the code at 0.1.x velocity. Budget time for source reading; and
when you find a gap, write it down the way the hackathon asks — repro,
expected vs actual, workaround — because that write-up *is* a deliverable,
not a by-product.

## 9. Turn granularity is a design knob — one tool per turn

Our biggest lesson. Asked to chain three tools in a single turn, the
runtime + small local models produced every failure shape except success
(measured across 13 turns in the runtime's own event store: 0–2 tool calls
per turn, never 3 — finding F11). Restructured as three single-purpose
turns in one durable session — read, then date math, then "record, no text
reply" — the identical models, tools, and instructions completed the
pipeline end-to-end. Two corollaries worth remembering: later turns need
their prompts to be *self-contained* (identifiers the app already parsed
should be injected, not left for the model to recall), and the session —
not the turn — is the unit of workflow state. Agent frameworks market the
single autonomous turn; on small models, the conductor pattern (app
drives, agent executes one step at a time) is what actually ships.

## Recommendations for the OpenMinion team (prioritized)

1. **F1:** Make the `NO_PROXY`/httpx failure impossible to misdiagnose —
   catch `InvalidURL` at client construction and name the env var.
2. **F5:** Validate tool-call arguments before the approval callback;
   expose `tool_call_strategy` in `setup`; reconsider the Ollama
   `fallback` default for models with native tool support.
3. **F4:** Make typed output robust for small/local models — prefer the
   `submit_output` payload over delivered reply text in the facade, and
   publish the tested provider/model/strategy matrix.
4. **F2/F3:** A first-class turn-stop signal (not a prose reply), and
   document the brain budget knobs in the Python SDK Quickstart.
5. **F11:** A turn-completeness signal when a plan's tool steps never ran,
   docs on act/respond classification and small-model chaining limits,
   and ideally a facade "continue until done" helper.
6. **F12:** Make the last `setup --model` the effective default (or store
   an explicit default), and print the resolved default model in `doctor`.
7. **F6/F7/F8:** Document the approval callback parameters; let
   `setup --json` work for scripted installs; one sentence on
   `OPENMINION_HOME` resolution.

## What we would do differently

- Run `agent-check` and a one-listing prototype on day one, with the
  *actual* demo model — every major finding was visible within the first
  hour of real turns, and invisible before that.
- Design the verdict channel as a tool call from the start (lesson 3)
  instead of retrofitting it after typed output failed.
- Put the deterministic guardrail in before the first full run, not after
  watching a model approve an expired listing.

## Bottom line

OpenMinion 0.1.24 already has the right shape for embedding agents in real
tools — decorated tools, sessions, approvals, delegation, diagnostics — and
the friction we hit is concentrated in exactly the places an alpha should
have it: defaults tuned for hosted models, and a few under-documented
knobs. With the workarounds in this repo (all small, all local), the same
code runs a complete, human-gated, self-checking workflow on a laptop-class
model at zero cost.
