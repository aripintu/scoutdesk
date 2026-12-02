# Building Blocks Tested — ScoutDesk on OpenMinion 0.1.24

Environment for everything below: `openminion==0.1.24` (PyPI), Python 3.12.3,
Linux sandbox (1.5 shared vCPU, no GPU), provider = local Ollama 0.40.19 with
`qwen2.5:3b` / `qwen2.5:1.5b`. Every finding was reproduced in this project;
workarounds we shipped are noted and are part of the submitted code.

## Blocks exercised

| Building block | How ScoutDesk uses it | Verdict |
|---|---|---|
| Agent facade (`openminion.Agent`) | Main scout agent + skeptic subagent host + follow-up turns | Works; see F2/F4 for sharp edges |
| Decorated tools (`@tool`) | `read_opportunity` / `days_until` (READ_ONLY, idempotent), `record_verdict` (WRITE_SAFE, dangerous), `flag_problem` | Ergonomic; schema-from-type-hints just works. See F5 |
| `forced_tools` | Tried as the scout's first-call guarantee in one configuration | Did not visibly force anything in that run — F11; not used in the shipped configuration |
| Durable sessions | One session id for the whole evaluation: each listing is driven as 3 single-purpose turns (read → days → record) in that session, plus a follow-up question turn; state persists in `.openminion/` across processes | Works — and is load-bearing for the F11 pattern |
| Approval callbacks | `record_verdict` is gated by an `approval_callback` (interactive y/n, or `--auto-approve`) | Works; see F6 |
| Delegation (`subagent()`) | A "skeptic" child agent re-checks every GO verdict and can only downgrade it via its `flag_problem` tool | Works; shares the parent runtime as documented |
| Provider routing / setup CLI | `openminion setup --provider ollama --model ...`; same code re-points to OpenRouter `:free` models via `configure.py --provider openrouter` | Works; see F5/F7 |
| Diagnostics (`doctor`, `agent-check`) | Used to verify storage, provider, security posture, and to smoke-test a real turn before building | Genuinely good; see F9 |
| Memory | Session continuity across turns (follow-up answers reference earlier verdicts) + an application-level verdict ledger for cross-run dedup. The runtime's automatic fact-extraction call is visible in the turn flow | Session memory works; see notes |
| Typed output (`output_type=`) | **Evaluated in three configurations, not shipped** — the approval-gated tool call is the verdict of record instead | **Did not work reliably — F4** |
| Turn budgets | `OPENMINION_BRAIN_MAX_ELAPSED_MS` override; `timeout_seconds` on `run()` | Works once discovered — F3 |

## Findings

### F1 — Any provider call dies when `NO_PROXY` contains a bare `::1` (blocker, environment-triggered)

- **Repro:** in an environment whose `NO_PROXY` includes an unbracketed IPv6
  entry (ours was `localhost,127.0.0.1,::1,[::1],...`, a very common sandbox/CI
  value), every agent turn fails immediately with
  `PROVIDER_ERROR: ... (InvalidURL: Invalid port: ':1]')`.
- **Root cause (traced through the installed packages):**
  `ProviderHTTPClient` builds `httpx.Client(trust_env=True)`. httpx 0.29.0's
  `get_environment_proxies()` processes `NO_PROXY` **even when no proxy
  variable is set** and generates the mount key `all://*[::1]` from the bare
  `::1` entry; `URLPattern` then raises `Invalid port: ':1]'` while parsing
  that key, during client construction — before any request is made.
- **Why it's nasty:** the error blames the provider ("Please retry or switch
  models"), nothing points at the environment, and it affects *all* providers,
  not just local ones. Removing `http_proxy` etc. does **not** help; only
  sanitizing `NO_PROXY` does.
- **Workaround shipped:** `scoutdesk.py` strips bare/bracketed IPv6 entries
  from `NO_PROXY`/`no_proxy` before importing openminion.
- **Suggestion:** catch `httpx.InvalidURL` at client construction and re-raise
  with the offending env var named; or sanitize `NO_PROXY` entries that are
  bare IPv6 literals before handing them to httpx.

### F2 — A stopped turn looks like a model failure when `output_type` is set

- With the default brain budget (F3), a turn that hits the limit ends with the
  plain-text reply `Stopped: turn time limit reached (300s/300s). Continue in
  a new turn to resume, or narrow the scope.`
- If the agent was created with `output_type=`, the facade raises
  `AgentOutputValidationError` ("Reply did not validate... Invalid JSON"),
  and the actual stop reason is only visible inside `exc.raw_text`.
- **Suggestion:** surface turn-stop as a first-class result/exception (e.g.
  `TurnStoppedError` with the reason), or attach the stop reason to
  `AgentRunResult.metadata` even when coercion fails.

### F3 — The default 300 s brain turn limit is too tight for small local models; the override is hard to find

- `BrainConfig.max_elapsed_ms` defaults to 300_000. A single multi-tool turn
  on a local 1.5B–3B model (large runtime system prompt + extractor + plan +
  tool rounds) exceeds that, so the turn is stopped *after* doing most of the
  work — in our first run, after `record_verdict` had already written.
- The override `OPENMINION_BRAIN_MAX_ELAPSED_MS` exists and works, but we found
  it by grepping the installed package (`services/brain/constants.py`); it is
  not mentioned in the Python SDK Quickstart's timeout discussion, which only
  covers the facade's `timeout_seconds` (a different, larger budget).
- **Suggestion:** document the brain budget knobs next to `timeout_seconds` in
  the quickstart, and consider a higher default (or a warning in `doctor`)
  when the configured provider is a local one.

### F4 — Typed output did not work reliably with small local models (3 configurations tried)

We wanted `Agent(output_type=OpportunityVerdict)` as the verdict channel. It
failed in every configuration we tried on 0.1.24 + Ollama:

1. **Fallback tool-calling strategy (Ollama preset default):** the model's
   final reply was prose ("openminion: The listing ..."), coercion raised
   `AgentOutputValidationError: Invalid JSON: expected value at line 1`.
2. **Native tool-calling strategy:** same failure mode; the reply was again
   the delivered summary text (note the `openminion: ` channel prefix on the
   raw reply — the facade appears to coerce the *delivered* text, prefix and
   all, rather than a `submit_output` payload).
3. **Tool-less extractor agent** (second agent whose only job is converting
   prose to the schema): its reply was the brain's narrated plan —
   `"openminion: To evaluate ... with reading the file."` — not JSON, even
   though the Ollama adapter contains a structured-format path
   (`payload["format"] = schema`) for schema-only `submit_output` requests.

Design consequence (shipped): the approval-gated `record_verdict` **tool
call** is the verdict of record; the app reads the verdict back from its own
ledger. Tool calls were far more reliable than free-text coercion on the same
models, especially with the native strategy (F5).

**Suggestion:** when `output_type` is set, have the facade prefer the
`submit_output` payload over the delivered reply text (and strip any channel
delivery prefix before coercion); state in the quickstart which
provider/model/strategy combinations typed output is tested with.

### F5 — Ollama preset hardcodes `tool_call_strategy="fallback"`; malformed calls reach the approval callback

- `OllamaProviderConfig.tool_call_strategy` is `"fallback"` and
  `openminion setup` exposes no flag for it. Under fallback, qwen2.5:1.5b
  produced a `record_verdict` call missing required arguments and using a
  `reasoning` key instead of `reason`. That malformed call was presented to
  our **approval callback first** (we auto-approved it) and then silently
  never executed — no ledger write, no error surfaced to the app.
- The connection config parser *does* accept `tool_call_strategy`, and
  switching the connection to `"native"` (Qwen2.5 supports Ollama native tool
  calling) made tool arguments complete and correct.
- **Suggestions:** (1) expose the strategy in `setup` (e.g.
  `--tool-call-strategy`); (2) default Ollama to `hybrid`/`native` for models
  known to support native tool calls; (3) validate tool-call arguments
  against the tool schema **before** invoking the approval callback, so a
  human never approves a call that cannot execute.

### F6 — Approval callback: `detail` is a call id, not a description

- The callback signature is `(tool_name, arguments, detail) -> bool`; in
  practice `detail` was a string like `call_4e71f55194e4498eac65d89f1a114e8e_1`
  (a call id). The quickstart doesn't document the parameters. We log all
  three; a human-readable risk/scope summary in `detail` (or a small struct)
  would make approval prompts much more useful. Approval also fires per call
  with no batching — fine for this scale.

### F7 — `openminion setup --json` requires `--list-providers`

- `openminion setup --provider ollama --model X --no-chat --json` fails with
  `Setup failed: --json requires --list-providers.` Machine-readable setup
  output would help scripted installs; either support it or document the
  constraint in `--help`.

### F8 — `OPENMINION_HOME` resolves to `$OPENMINION_HOME/.openminion/`

- Pointing `OPENMINION_HOME` at a directory literally named `.openminion`
  yields config at `.openminion/.openminion/agents.json`. Once understood it's
  consistent (we point it at the project root and state lands in
  `./.openminion/`), but one sentence in the configuration docs would save
  every embedder a debugging round.

### F9 — Diagnostics are a strength

- `openminion doctor` produced 26 checks (storage, provider, channels,
  security posture, memory retention) with actionable remediations, and its
  pointer to `agent-check --json` was exactly the right next step when the
  turn smoke test failed. The one doctor warning we got (untrusted-content
  boundary posture) is a fair default for an agent that reads untrusted
  listing text.

### F10 — Small-model judgement variance is real (app-design lesson, not an SDK bug)

- Across runs, qwen2.5:1.5b invented a verdict label ("Approved"), used a
  placeholder opportunity name, paired a GO verdict with a score of 5/100,
  and in one run proposed GO for an already-expired listing after (not)
  using the `days_until` result.
- Mitigations shipped in the app: verdict-label normalization inside the
  write tool, numbered steps + score discipline in the instructions,
  `forced_tools` for the read step, a skeptic subagent for GO verdicts, and
  a **deterministic guardrail**: the one mechanically checkable rule
  (deadline ≥ 5 days, parsed from the listing in plain Python) is enforced
  by the application, overriding the model if needed, with the override
  logged. This mirrors the pattern of keeping the model away from anything
  that must be exact.

### F11 — One turn will not chain a multi-tool workflow with small local models; drive it in single-purpose turns

This was the project's central reliability finding, and it is measured, not
anecdotal. The runtime's own event store (`events` table, `turn.outcome`
payloads) records `tool_request_count` per turn. Across the first 13 turns
of this project — varying model (1.5B/3B), strategy (fallback/native),
`forced_tools` on/off, typed output on/off, fresh/reused sessions — the
count was **0, 1, or 2, never the 3** the workflow needs
(read → days → record). Failure shapes differed by configuration:

- plan narration delivered as the final reply, zero tool calls
  ("Let's first check the deadline... I will use the read_opportunity
  tool..."), no error, nothing in the result flags the turn incomplete;
- a factual summary of the listing (one tool — the read — did execute),
  then the turn ended;
- "No tool call ... for the current task.";
- in "respond"-classified turns, a request to be given data the previous
  turn had already produced.

What worked, reliably, was restructuring the application to drive the
evaluation as **three single-purpose turns in one durable session**
(read-and-report → days_until → "call record_verdict NOW, no text reply"),
with identifiers the app parsed deterministically (title, deadline)
injected into the later prompts. Each narrow turn then executed exactly
its one tool (verified in the same event store: 1/1, 1/1, then the ledger
write), and the full pipeline completed end-to-end.

- **Suggestions:** (1) if a turn ends while its own plan still has pending
  tool steps, surface that (a completeness flag on `AgentRunResult`)
  instead of delivering the plan as the final answer; (2) document the
  act/respond turn classification and the practical tool-chaining limits
  for small models — embedders currently have to discover both by reading
  the event store; (3) a facade-level "continue until done" helper
  (re-prompt while the model announces pending tool steps) would save
  every embedder from re-implementing phase driving.

### F12 — `openminion setup` accumulates models; the effective default follows list order, not the last `--model`

- After `setup --model qwen2.5:3b` and later `setup --model qwen2.5:1.5b`,
  `agents.json` held `models: ["qwen2.5:3b", "qwen2.5:1.5b"]`, and agent
  runs with no explicit model silently used the **first** entry (3B) —
  the opposite of the most recent setup command. We mis-attributed two
  failed runs to other causes before reading the config file.
- **Workaround shipped:** `configure.py` pins the connection's `models`
  list to the single chosen model, and `scoutdesk.py run --model ...`
  passes the model explicitly.
- **Suggestion:** make the last-configured model the default (or store an
  explicit `default_model`), and have `doctor` print the effective
  default model it resolved.

### F13 — The freshness verifier can erase a correct tool execution from the turn's answer

Measured in the 2 Dec 2026 ledger-regeneration run (session
`scoutdesk-ledger-20261202`, qwen2.5:1.5b, native strategy). The days
phase prompt — "Call days_until with 2026-12-11 … report the exact
number of days remaining" — was classified as a time-sensitive,
finance-domain freshness request. On **all three** driver attempts the
model did call the tool and `days_until` returned the correct value
(event store: `tool.call.completed`, output `{"data": "9"}` at
04:13:28, 04:19:15 and 04:25:31 UTC). Yet every attempt's final answer
was replaced by the canned refusal:

> "I couldn't provide a grounded current finance answer because Missing
> exact-date evidence for an exact-date freshness answer.. Please retry
> with live data available so I can answer with sources and an exact
> date."

Mechanism, from the runtime source
(`modules/brain/runtime/verification/policy.py`,
`verify_freshness_answer`): when a freshness contract sets
`require_exact_date`, the verifier demands *dated evidence* — keys such
as `date`, `evidence_date`, `observed_at` — inside the action result. A
plain-string tool result (`"9"`) carries no such keys, so verification
fails and `build_freshness_failure_message` substitutes the answer,
whatever the tool actually did.

Consequences an embedder can observe:

- A correct, tool-grounded execution is indistinguishable from a failed
  turn in `AgentRunResult.text`. ScoutDesk's effect-verified retry loop
  (F11's pattern) re-executed an already-successful tool three times
  because the reply it checks had been swapped for the refusal.
- The grounded value never reached the conversation in usable form: the
  model's later `record_verdict` reason invented its own day count
  ("exactly 5 days away") instead of the tool's 9. (ScoutDesk's
  deterministic guardrail recomputes the deadline itself — 9 days ≥ 5 —
  so the verdict was unaffected; an app without that backstop would
  have recorded the wrong number.)

- **Suggestions:** (1) a tool executed in the same turn should count as
  evidence for freshness purposes — or the verifier should treat the
  tool result as the answer's basis rather than demanding a second,
  date-shaped copy of it; (2) when verification substitutes a canned
  message, expose that on the result object (e.g. a
  `verification_failed` flag with reasons) so applications can tell
  "the model failed" from "the answer was replaced"; (3) reconsider
  the domain classification — a prompt that *delegates* date arithmetic
  to a tool is not itself a freshness-sensitive finance answer.

## What worked well (and we relied on)

- Decorated tools: deriving the tool schema from type hints + docstrings,
  run-scoped registration and cleanup, and risk metadata (`min_scope`,
  `dangerous`, `idempotent`) are exactly the right ergonomics for embedding.
- `subagent()` sharing the parent runtime made the skeptic pattern a few
  lines of code.
- Sessions genuinely persist across processes under one id — the follow-up
  turn answered from the evaluation context without re-reading any files.
- Provider presets make the OpenRouter swap a one-command change
  (`configure.py --provider openrouter --model <id>:free`); nothing in the
  application code is provider-specific except the strategy patch (F5).
- `doctor` / `agent-check` (F9).
