# When can a review still change a decision?

Flash made 17 incorrect fast choices in the [original 200-case run](cloud-pair-replay.md). An Astra audit started after commitment identified ten of them but could prevent none. Waiting for Luna before commitment prevented two and cost about $0.0042 per 200 cases at standard rates. Starting Astra alongside Flash looks promising in replay, with 190 correct decisions, but doubles the number of classifiers on every case. It requires a live latency test before making a production claim.

## Results

| Strategy | Hits | Under | Over | Fast | Veto | Timeout saves | Late | Post-commit flags | GPT calls | P50 / P95 ms | GPT USD |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Flash | 183 | 17 | 0 | 117 | 0 | 0 | 0 | 0 | 0 | 514 / 814 | — |
| Flash then background Astra | 183 | 17 | 0 | 117 | 0 | 0 | 0 | 10 | 117 | 514 / 814 | 0.330936 |
| Flash then Luna gate | 185 | 15 | 0 | 115 | 2 | 0 | 0 | 0 | 117 | 1530 / 2072 | 0.00415170 |
| Flash then Astra gate | 178 | 4 | 18 | 86 | 5 | 8 | 26 | 0 | 117 | 2554 / 3000 | 0.330936 |
| Flash and Astra in parallel | 190 | 7 | 3 | 104 | 10 | 0 | 3 | 0 | 200 | 2070 / 2664 | 0.568992 |
| Flash and Luna in parallel | 185 | 15 | 0 | 115 | 2 | 0 | 0 | 0 | 200 | 1051 / 1525 | 0.00714240 |

Each row uses the same 100 fast and 100 strong labels. **Under** counts strong cases sent to fast. **Over** counts fast cases left on strong. **Veto** counts incorrect Flash recommendations that a timely reviewer caught. **Timeout saves** counts wrong fast choices avoided because the gate ran out of time, even if the eventual review also disagreed. **Late** counts missed decision deadlines, excluding background work.

The original serial Astra result reported five more corrections because it also counted five opinions that arrived after the deadline. Here, only five of Astra's ten corrections arrived in time on the serial path. Its eight timeout saves consist of five late disagreements and three late agreements. Uncapped serial Astra P95 was 3193 ms. The table caps the decision wait at 3000 ms.

## Clock and billing assumptions

- Ten of 200 individual Astra calls exceeded three seconds. Only three of those ten were among the 117 Flash-fast cases where the parallel gate would wait. The remaining seven could finish in the background without delaying commitment.
- The 2026-12-30 UTC model responses were reused without querying a provider again. Only synthetic inputs were involved. The fast score must be at least 0.65 and lead its complement by at least 0.15.
- Background audit commits the Flash recommendation immediately, then reviews fast choices. Of 117 audits, 107 agreed and 10 flagged an error. There were no false alerts in this sample. Twenty-six reviews finished beyond the three-second mark. No flag changes the current decision or authorizes a later turn.
- The serial gate adds the two independent durations on a fast choice. The parallel gate starts both requests up front, waits for the slower result on a fast choice and counts all 200 review calls. A strong Flash choice needs no further wait. A failed or late gate stays strong. Each strategy assumes a validated strong route exists.
- Time and cost in the table are estimates for the policy, excluding answer generation and Flash charges. Parallel calls could compete for resources. No discounts for cancellation were assumed. Compare rows separately.
- An additional local event-loop rehearsal replayed the recorded delays at original speed in 12 independent lanes. All 200 Flash choices, 117 background receipts and 200 Luna-gated decisions matched the trace calculations. This exercises callback ordering and timing with simulated I/O. It cannot establish provider contention, user outcomes or switching safety.

## Reproduce the calculation

```sh
python3 tools/replay_cloud_pair.py --timing examples/cloud-pair.jsonl.example
python3 tests/test_async_review.py
```

Supply one score-only file per reviewer in the [documented format](../README.md#replay-a-second-opinion-offline). A missing result uses JSON `null`. The bundled example has four invented rows. The [async fixture](../tools/async_review.py) bounds in-flight work and reports stale turns, cancellation and saturation. It has no gateway connection.

The fixture treats one commit as one message. A consumer must call `session.consume(receipt)` before recording an audit. Only the original session can consume its current in-memory receipt, once. Starting a newer turn, closing the session or stopping the pool invalidates pending delivery. An isolated KILL test drives the stop explicitly. Production would still need a trusted admission binding and a stop listener. An audit receipt never authorizes execution.

## 中文结论

Astra 在提交后复核能发现 10 次误降，本轮没有一次能改回已经提交的决定。Luna 串行复核在 3 秒内拦住 2 次。按两路同时开始的时序推算，Astra 并行复核可以拦住 10 次，但需要从 117 次调用增至 200 次，还会有 3 道简单题超时。这里复用了同一批接口记录。并行方案的实际网络延迟和飞书的回合隔离仍需独立验证。
