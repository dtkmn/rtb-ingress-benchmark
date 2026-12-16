# Built-image fault adapter protocol

F5 adapters exercise the running receiver's actual handler, owned pipeline,
preparation permits and shutdown code. They never manufacture accounting or HTTP
outcomes. Healthy broker integration remains a separate unmodified SDK path.

Adapters are enabled only with `BENCHMARK_CONFORMANCE=1` and a nonempty
`BENCHMARK_CONFORMANCE_TOKEN`. GET/POST `/benchmark/conformance` require the
`X-Conformance-Token` header. Disabled or unauthorized requests return 404 and do
not parse commands or change state. Normal traffic allocates no fault ledger.
Never enable adapters for a timed run. Use one serving worker for these schedules;
multiworker healthy/runtime proof is separate.

The common driver sends these POST JSON commands (all bounded requests):

- `{"action":"configure","case_id":"fault_held_delivery","fault":"held_delivery_then_success"}`:
  configure one fault while no previous fixture work remains. Populate real
  setup leases/receipts when necessary, then record the actual setup baseline.
- `{"action":"release_admission"}`: release the admission barrier for all held
  fixture contenders. A final-slot race requires two observed contenders before
  this common release. Do not predetermine its loser.
- `{"action":"reject_admission"}`: release deferred admission as rejection.
- `{"action":"release_delivery"}`: release held dispatch/client outcomes as
  success. Setup work may also settle during cleanup, outside the fixture delta.
- `{"action":"fail_delivery"}`: release the held fixture client outcome as failure.
- `{"action":"mutate_source"}`: mutate/reuse the caller's original record/model
  buffer after receipt and before dispatch. Record before/after evidence. For
  immutable or moved values, rebind/reuse the actual caller storage and explain
  the ownership transfer; do not add unsafe aliasing to make the test possible.
- `{"action":"duplicate_completion"}`: deliver another callback to the actual
  pipeline settlement boundary for the same receipt; record its observation and
  prove that credits and terminal counts do not change twice.
- `{"action":"cleanup"}`: release setup and fixture holds, return preparation
  permits and wait for real accounting to settle before another configure. It
  must not clear live work or reset/fabricate pipeline counters.
- `{"action":"drain"}`: invoke the actual close/drain/producer-teardown boundary
  with held work. This terminal fixture runs last; return actual before/after
  drain evidence and keep HTTP requests on their real mode-specific wait path.

GET and successful POST return JSON:

```json
{
  "enabled": true,
  "case_id": "fault_held_delivery",
  "fault": "held_delivery_then_success",
  "events": [{"sequence": 1, "name": "receipt_committed", "key": "req-1-0"}],
  "state": {},
  "baseline": {},
  "held_admission": 0,
  "held_delivery": 1,
  "deadline_elapsed": false,
  "records": [{"topic": "configured-real-topic", "key_base64": "...", "value_base64": "..."}],
  "setup": {"records": 0, "bytes": 0, "preparations": 0},
  "mutation": null,
  "drain": null
}
```

`state` and `baseline` use the existing lane's real pipeline snapshot shape;
the shared driver normalizes it. Events are monotonic actual milestones with
bounded storage. Fixture dispatch captures are lossless, omit setup blockers and
retain actual configured topic/key/value. Baseline follows setup, before fixture
candidates. Do not subtract a window containing concurrent unrelated requests.

Event names used by the driver: `admission_held`, `admission_released`,
`admission_rejected`, `receipt_committed`, `delivery_held`, `delivery_released`,
`client_succeeded`, `client_failed`, `source_mutated`, `duplicate_completion`,
`deadline_observed`, `late_receipt_fenced`, `drain_started`, `teardown_confirmed`.
Supply keys when distinguishing the race contenders. Other descriptive events
may supplement these. A held admission is an undecided real candidate. A held
delivery is a committed outstanding real receipt. External observations, rather
than elapsed sleep alone, determine when to release a barrier/outcome.
`deadline_elapsed` is derived from the actual held fixture candidate/receipt's
monotonic deadline. It lets enqueue expose a real deadline observation after
its HTTP response has already completed. Mutation evidence includes `performed`,
an ownership explanation in `evidence`, and lossless `before_value_base64` /
`after_value_base64` from the actual caller storage that was changed or reused.

## Faults

Use the exact `scenario.fault` values from `corpus.json`. Inject serialization
failure inside the real serialization boundary; unavailable/throw/failed-stage
faults reject real candidates before commitment. A held admission resumes through
the real commit check, including its deadline fence. The driver can observe a
deadline from actual HTTP/counter/timer evidence using a short configured outcome
budget; attempted late commit must be fenced and must never dispatch.

Hold the fixture client outcome for held delivery, post-receipt failure, late
success, duplicate completion and source mutation. Capture the actual owned
record at dispatch. A fake transport outcome proves pipeline integration, not SDK
retry/durability; the separate healthy broker gate proves SDK integration.

Populate default count saturation with 1,024 real owned unresolved receipts; byte
saturation with bounded chunks of at most 65,536 encoded bytes whose total fits
16 MiB but leaves less than the fixture's encoded key/value size. Byte setup must
use fewer than 1,024 receipts. Fill 128 real preparation permits for preparation
saturation. HTTP-only bypasses all producer/pipeline faults except preparation
saturation and performs no record serialization/admission/SDK initialization.

Final-slot race setup is 1,023 real owned receipts. Two actual HTTP requests use
distinct IDs, meet the same admission barrier, and race the last slot on a common
release. Observe one winner/one loser; compare the fixture expectation to the
observed losing attempt, excluding setup and the observed winner. Do not seed
direct counters, reduce the reference capacities, or choose the loser in advance.

The drain fixture demonstrates a held admitted receipt before expiry, retained
ownership before confirmed teardown, and one abandoned/unknown classification
after actual teardown. A healthy drain validator must still reject this evidence;
the fault checker validates its declared expected failure accounting separately.

Confirm acknowledgements zero is a contract-defined unsupported configuration.
Reject it through the actual startup/workflow configuration boundary, retain the
failed startup evidence, and never invent an HTTP response for that profile.

The adapters must retain default-disabled behavior, F3 wire/record semantics and
F4 runtime/telemetry evidence. No new dependencies or lock changes are required.
