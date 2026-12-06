# AGENTS.md — Acceptance corpus

`console/tester/corpus/` is the case layer of the `/tester` console: hand-maintained YAML cases,
their expectations, comparison and report wiring. `cases/*.yaml` is the only source; there is no
generator. Annotation, review UI, protocol diffing and the observe console are out of scope.

## Commands (run from the sample root)

```bash
# Offline contract gate, no model calls: run after every YAML change.
uv run pytest tests/console/tester/corpus -q

# Single-case live probe (intent -> task_t -> validate only, no send/negotiate).
A2AT_CORPUS_LIVE=1 A2AT_CORPUS_LIVE_ENV=.env A2AT_CORPUS_LIVE_IDS=26 \
  uv run pytest tests/console/tester/corpus/test_corpus_live_eval.py -q
```

The probe needs a working model in `.env`; on `llm.response_invalid`, raise `A2AT_LLM_MAX_TOKENS` to 16384 first.

## Layout

Case modules: `catalog.py` (load, per-protocol projection, keeps the last good snapshot on reload),
`expectations.py` (`slot_errors` / `negotiation.messages`), `compare.py` (intent / Task-T diff),
`intent_schema.py` (11-key contract), `conditions.py` (`client_conditions`), `followup.py`
(`blocked_followup`), `runner.py` (SDK stage driver), and `intent_judge.py` / `client_quality.py`
(deterministic quality checks). Contract tests live in `tests/console/tester/corpus/`.

## Hard contracts

`tests/console/tester/corpus/test_corpus_eval_cases.py` enforces the rules below; change the YAML
and the test together or the gate goes red.

- **Count/IDs.** Exactly 100 cases with IDs 1–100. To add case 101+, first rewrite
  `test_100_cases_with_ids_1_to_100` as an `EXPECTED_CASE_COUNT` + unique-ID check.
- **Filename.** `<id>-<slug>-[blocked|pass|pass-with-terminology]-[Create|Modify].yaml`; `id`
  matches the file, suffix matches `validate` and `operation`, `slug` uses `[A-Za-z0-9._-]` and
  starts alphanumeric; variants use `-1`, `-2`.
- **Top level.** `schema: corpus-case/v1`; `name: {zh, en}` with `en` free of Chinese; `dimension`
  is one of the 7 fixed values; `user_input` is non-empty; `known_issue` is present as `null` or a
  non-empty string; `tags` are display-only.
- **Intent.** The 11 `expect.intent` keys sit in fixed order; `operation` equals
  `intent["Operation type"]`; empty values are `''` or `[]`, never omitted.
- **Task-T.** `task_t` has all 8 `##` sections in order: Operation Type, Task Type, Task
  Description, Task Object, Task Target, Task Context, Terminology Explanation, Expected Output.
  Terminology Explanation is a shared glossary — do not rewrite it per case.
- **Negotiation.** `expected_rounds == len(rounds)`. A2A-T may negotiate only for IDs in
  `A2AT_NEGOTIATION_IDS`; A2A's `expected` is `case_id not in A2A_NO_NEGOTIATION_IDS`. Both sets
  live in the contract test.
- **Optional blocks.** `slot_errors` only on `validate: blocked` A2A-T cases; `negotiation.messages`
  needs one entry per round (outer index is 1-based); `blocked_followup` only on blocked A2A-T
  cases; an empty `slot_errors` list means "no expectation", not "no errors".
- **Fixed switches.** Copy `assert` and `runner` from an existing case; never edit them to make a
  case pass. `assert.a2a.final_state` is always `false`.

| `validate` | Filename suffix | `validate_label` | `send` | `final_state` |
|---|---|---|---|---|
| `blocked` | `blocked` | `Blocked` | `false` | `input_invalid` |
| `pass` | `pass` | `Not blocked` | `true` | `task_completed` |
| `pass_with_terminology` | `pass-with-terminology` | `Not blocked, terminology context carried` | `true` | `task_completed` |

## Add a case

1. Take max ID + 1 (no reuse; gaps allowed). Choose `validate` and `operation` first — they fix
   the filename suffix.
2. Write `user_input` as one English operator request close to field wording; the client passes it
   to the SDK verbatim. Conditions the client knows but the operator did not state belong in
   `client_conditions`, never smuggled into Task-T values. A Modify asks for a change, not a Create.
3. Start from a minimal valid skeleton, run the live probe to record real observations, then fill
   `expect` from verified behavior — never freeze a model error as an expectation. Intent must match
   the request; Task-T slots come from the operator text; negotiation expectations freeze business
   facts (region, site, period, rate), not wording.
4. Sync the contract test: count, plus `A2AT_NEGOTIATION_IDS` for a new A2A-T negotiating case and
   `A2A_NO_NEGOTIATION_IDS` for a new A2A non-negotiating case.
5. Run the offline gate, then a batch with `concurrency: 4`, `stopAfter: accepted`; reload a running
   catalog with `POST /api/tester/catalog/reload` instead of restarting the UI.
6. Record the batch id and failing run ids; commit only your files with `git commit -s` and a
   `type(scope): subject` message.

## Change or delete

- `user_input` change -> redo `intent`, `task_t`, `negotiation`, `slot_errors`, `blocked_followup`.
- `validate` change -> suffix, `validate_label`, `send`, `final_state`; blocked -> pass also means
  removing or converting `slot_errors` and `blocked_followup`.
- `operation` change -> suffix, `intent.Operation type`, Task-T Operation Type.
- Modify cases may declare `baseline.request` (the paired Create); omit it to use the shared `A2ATestRegion` baseline.
- Delete -> remove the file, decrement the expected count, drop the ID from any fixed set; never
  renumber or reuse IDs.

## Evidence and triage

- Batch history: `runs/tester/<batchId>.json`; raw frames: `runs/<runId>/wire.jsonl`.
- Contract red -> fix the YAML or sync the test; never delete assertions.
- `task_t` diff -> compare sections; fix the expectation if it is wrong, the model/slot code if the
  output is wrong.
- Batch `send` / `negotiate` failure -> read `wire.jsonl` and check the expected business facts.
- `partial` is not a pass; `error` is infrastructure — restore the environment, do not edit the corpus.
- **Never change an expectation just to make a case green.** The corpus is the acceptance contract,
  not a mirror of model output.
