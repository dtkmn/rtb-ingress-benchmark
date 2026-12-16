# Shared receiver conformance corpus

[corpus.json](corpus.json) specifies `rtb-receiver-v1` examples for the [benchmark contract](../../docs/BENCHMARK_CONTRACT.md). It is language independent and applies to all eight built receiver lanes in `http-only`, `confirm` and `enqueue`. Performance-profile membership remains separate: this corpus does not add Spring virtual threads to `strict-1`.

Use the valid, invalid, filtered and fault cases to check how a receiver handles the same request in each delivery mode.

## Preserve the wire input

Each request provides an ordered array of header name/value pairs and exactly one body encoding:

- `utf-8`: encode the `data` string to UTF-8 without other transformation.
- `base64`: decode `data` to bytes using strict base64 decoding; transmit those bytes unchanged.

The outer corpus is JSON; request bodies are **strings or encoded bytes, never parsed request objects**. Read the outer file, then send the body as raw bytes. Do not pass it through a JSON request convenience method, numeric conversion, pretty printer or normalization step. Those operations can erase duplicate members, rounding-sensitive numbers, invalid UTF-8 or trailing material. Do not trim bodies or remove a BOM.

Keep duplicate header entries. A client that accepts only a header dictionary cannot execute repeated-header cases faithfully; report that missing capability rather than silently merging entries. A transport-added Content-Length must reflect actual transmitted bytes. The 65,535/65,536/65,537-byte cases contain deliberate trailing JSON whitespace; their byte counts include it.

IDs and selected strings are measured in Unicode scalars, not UTF-8 bytes or UTF-16 code units. The ID boundary uses supplementary characters. `valid_nbsp_id` contains a single actual U+00A0 character, which is valid because the blank-ID rule excludes only U+0009–U+000D and U+0020. The original ID is the exact UTF-8 Kafka key, including preserved whitespace. `invalid_lmt_rounding_near_one` requires mathematical examination of the original number token; binary floating-point rounding must not make it valid.

## Interpret expectations

Every case has explicit expectations for all three modes. `status` is the terminal HTTP outcome; diagnostic bodies are unspecified. A successful 200 has semantic JSON `{"status":"accepted"}`; 204 has an empty body.

A `record` denotes **owned canonical intent** at the immutable receiver-owned pipeline boundary: original ID key, canonical selected value and configured topic. Replace the marker `configured-topic` with the topic selected for that validation run; do not publish to a literal marker by accident. Compare JSON value semantics; field order and legal escaping may differ. Missing/null optional fields are omitted, empty values are retained and absent LMT becomes integer 0.

Normal accepted Kafka paths and post-receipt faults include a record. A confirm 503 after receipt can therefore still have an expected owned record. This does not assert broker delivery, exactly-once delivery or durable acknowledgement. HTTP-only, invalid/filtered requests and pre-receipt failures have no record. Healthy bounded broker integration must check actual records separately; retry/failure expectations must allow only the guarantees declared in the contract.

Confirm with acknowledgements `0` is an explicit unsupported profile: `status: null`, `outcome: "unsupported"`. It must be rejected before a success-labelled confirm run. This is a configuration outcome, not a fictional HTTP response. Enqueue may use acknowledgements 0, and HTTP-only ignores that setting.

## Accounting and fault schedules

`accounting_scope` is `fixture-attempt-delta-after-setup`. Final accounting describes the fixture attempt after its declared terminal scenario events. Existing saturation occupants are setup work. Race-case deltas select the observed losing attempt and exclude the other test attempt's winner. Use per-attempt identity with a baseline before the candidates form; do not subtract arbitrary overlapping global windows.

Each expectation supplies nonnegative counts for:

```text
admission_candidates = admitted + admission_rejected + admission_undecided
admitted = client_succeeded + client_failed + abandoned_unknown + outstanding
```

Candidates begin after full validation and filtering of Kafka-mode requests, before record serialization. A serialization failure rejects a candidate. Invalid/filtered/HTTP-only requests form no Kafka candidate. The preparation cap is checked before body buffering/parsing in every mode: a refusal increments `preparation_rejected`, without inventing a pipeline candidate or admission rejection.

`intermediate_accounting` belongs to the phase named by that case's assertions. Held admission/rejection fixtures have an undecided candidate before receipt. Held client-outcome fixtures have one admitted, outstanding record after receipt and before client completion. An HTTP outcome deadline alone is not a client failure and does not release admitted reservations. The late-success fixture eventually records one client success. The drain-deadline fixture keeps reservations until producer teardown is confirmed to prevent further callbacks, then reports unsettled work as `abandoned_unknown` at completed shutdown. Deadline expiry alone does not free a reservation or establish a client failure or delivered record.

Fault `events` name controlled milestones; mode assertions specify response ordering. A future runner must implement those milestones through reviewed adapters/hooks and retain evidence. English assertions and event labels are **not executable tests by themselves**. Release held admission/client outcomes only after observing the prescribed pending/completed response boundary. Use controlled clock/deadline evidence where supported; an arbitrary sleep does not establish ordering or settlement.

| Fault group | Confirm | Enqueue | HTTP-only |
|---|---|---|---|
| Serialization failure | 500, no receipt | 500, no receipt | 200, serialization bypassed |
| Producer absent; thrown/failed/deferred admission; count/byte saturation; observed final-slot loser | 503, no receipt | 503, no receipt | 200, Kafka pipeline bypassed |
| Admission deadline followed by attempted late receipt | 503, late commit fenced | 503, late commit fenced | 200, pipeline bypassed |
| Held admission/client success; duplicate completion; caller-buffer mutation | 200 after client success | 200 after owned receipt | 200, fault bypassed |
| Client failure after receipt | 503; one client failure | 200; one client failure | 200, fault bypassed |
| HTTP deadline followed by late client success | 503; reservation held, then success | 200; reservation held, then success | 200, fault bypassed |
| Drain expires with unsettleable admitted work | 503; report abandoned/unknown | 200; report abandoned/unknown | 200, Kafka drain bypassed |
| 128 preparation slots occupied | 503 before parsing | 503 before parsing | 503 before parsing |
| Acknowledgements 0 | Unsupported profile | 200; no durability claim | 200; setting ignored |

Saturation scenarios require the contract's 1,024-record and 16-MiB encoded key-plus-value byte bounds to include reservations and outstanding work. Setup must fit the remaining bound while exhausting the tested one. The final-slot scenario starts with 1,023 owned records, releases two contenders concurrently from a common barrier, observes exactly one winner and one rejection, then selects the losing attempt for this fixture's 503/accounting expectations. Neither a predefined loser nor sequential winner-before-loser submission proves atomic race behavior. Ownership probes hold SDK dispatch after receipt and mutate/reuse the original caller object/buffer; dispatched topic/key/value must still match the original owned record.

## Check the fixtures and tools

Run these commands from the repository root with Node.js 24–26, Python 3.10+ and Docker Compose installed. The tests use local fixtures and simulated benchmark commands.

```bash
npm ci --prefix services/node-receiver --ignore-scripts --no-audit --no-fund
node scripts/lib/validate-conformance-corpus.mjs
node --test tests/conformance/checker.test.mjs
python3 -m unittest discover -s tests/tooling
```

The fixture checker validates the schema, raw request policy, canonical expectations, fault declarations and accounting. To check a built receiver, use the [conformance gate](../../scripts/lib/run_conformance_gate.py). It builds the selected images, checks their responses and Kafka records, and exercises the [fault protocol](fault-adapter-protocol.md) in a separate Compose project.

```bash
python3 -m scripts.lib.run_conformance_gate --build --services go-receiver
```

Omit `--services` to check all eight images. The matrix runs the gate for its selected receivers before warmup. Keep fault adapters disabled for timed runs.

Run the helpers on the Docker host. They connect to loopback addresses with explicit ports. They write reports under `results/` by default. To store a run elsewhere, set `OUT_DIR` to a dedicated directory before starting the matrix. For a standalone gate, choose an empty subdirectory with `--output`.

To reuse a report, select the same set of receivers and set `BENCHMARK_CONFORMANCE_REPORT` to its `summary.json` path. Validation mode checks that the file exists. The matrix verifies the report before warmup. Changes to the tools, images, receiver sources, contract, fixtures or resource settings can invalidate the report. Run a fresh check if verification fails.
