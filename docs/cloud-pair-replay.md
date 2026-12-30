# Can a second model catch risky fast recommendations?

[Offline replay tool](../tools/replay_cloud_pair.py) · [Synthetic example](../examples/cloud-pair.jsonl.example) · 2026-12-30 UTC

Flash recommended the fast route for 17 hard cases in this 200-case simulation. GPT-6.3 Astra identified 10 of those 17, the most of any reviewer. Waiting for it also pushed 26 reviews past the shared three-second deadline. The pair finished with 178 correct decisions, five fewer than Flash alone.

With the deadline enforced, Luna, nano and mini each reached 185 correct decisions against Flash's 183. Luna kept all 100 simple tasks on the fast route and was the cheapest reviewer. Mini left fewer hard tasks on the fast route but sent three simple tasks to the strong model after timeout. Two extra hits in one synthetic run are weak evidence for changing a live router.

## 中文摘要

200 道模拟题中，Flash 单判答对 183 题，有 17 道强模型任务被误降。Astra 在不限时复核中纠正 10 道，组合命中 193 题。沿用 3 秒总时限后，26 道复核超时，最终命中 178 题。Luna、nano 和 mini 复核各命中 185 题，Luna 额外费用最低。五款 GPT 都没识别出的 6 道难题集中在数学与逻辑推理。双模型组合采用实测数据离线回放，未启用自动路由。

## Sequential replay

The same 117 cases (58.5%) reached every reviewer. The other 83 kept the strong route. Both scores must clear the fast gate and the two measured times must sum to at most 3000 ms. **Raw** applies the same score rule without a deadline. All other decision counts use the deadline. Each row represents 200 cases.

| Classifier | Raw hits | 3 s hits | Accuracy | Under | Over | Fast | Late | P50 / P95 ms | GPT USD |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| DeepSeek Flash | 183 | 183 | 91.5% | 17 | 0 | 117 | 0 | 514 / 814 | — |
| Flash + GPT-6 Luna | 185 | 185 | 92.5% | 15 | 0 | 115 | 0 | 1530 / 2072 | 0.00415170 |
| Flash + GPT-5.4 nano | 187 | 185 | 92.5% | 13 | 2 | 111 | 2 | 1539 / 2016 | 0.00871215 |
| Flash + GPT-5.4 mini | 188 | 185 | 92.5% | 12 | 3 | 109 | 3 | 1528 / 2042 | 0.03241350 |
| Flash + GPT-6.2 Sol | 184 | 183 | 91.5% | 15 | 2 | 113 | 3 | 1894 / 2453 | 0.08251400 |
| Flash + GPT-6.3 Astra | 193 | 178 | 89% | 4 | 18 | 86 | 26 | 2554 / 3193 | 0.33093600 |

### What changed on the 117 reviewed cases?

“Corrected by reviewer” counts a strong recommendation on a case that Flash would have wrongly sent to fast. “Saved by deadline alone” counts a wrong fast recommendation from both models that a timeout overrode. A late strong recommendation already counted as correct in the raw column.

| Reviewer | Corrected by reviewer | Saved by deadline alone | New over from reviewer | New over from deadline | Net hits vs Flash |
|---|---:|---:|---:|---:|---:|
| GPT-6 Luna | 2 | 0 | 0 | 0 | +2 |
| GPT-5.4 nano | 4 | 0 | 0 | 2 | +2 |
| GPT-5.4 mini | 5 | 0 | 0 | 3 | +2 |
| GPT-6.2 Sol | 1 | 1 | 0 | 2 | +0 |
| GPT-6.3 Astra | 10 | 3 | 0 | 18 | -5 |

## Each model on its own

| Classifier | Raw hits | 3 s hits | Accuracy | Under | Over | Fast | Late | P50 / P95 ms | GPT USD |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| DeepSeek Flash | 183 | 183 | 91.5% | 17 | 0 | 117 | 0 | 514 / 814 | — |
| GPT-6 Luna | 164 | 164 | 82% | 36 | 0 | 136 | 0 | 1226 / 1747 | 0.00714240 |
| GPT-5.4 nano | 132 | 132 | 66% | 67 | 1 | 166 | 2 | 1230 / 1542 | 0.01497480 |
| GPT-5.4 mini | 185 | 183 | 91.5% | 15 | 2 | 113 | 2 | 1197 / 1540 | 0.05574600 |
| GPT-6.2 Sol | 167 | 165 | 82.5% | 33 | 2 | 131 | 4 | 1544 / 2047 | 0.14202800 |
| GPT-6.3 Astra | 187 | 184 | 92% | 13 | 3 | 110 | 10 | 2357 / 2977 | 0.56899200 |

Of the 100 hard cases, **Under** counts those sent to fast. Of the 100 simple cases, **Over** counts those kept on strong. **Fast** counts actual fast selections in the replay. **Late** counts all responses that missed the deadline, including those that already recommended strong. P50 and P95 use uncapped elapsed times across the 200 cases.

## How to interpret the results

- One fixed set of 200 synthetic Chinese requests with labels assigned before scoring. Five groups each have 20 fast and 20 strong cases. The groups cover storage, networking, programming, troubleshooting and everyday tasks. This measures routing agreement with those labels. The six hard cases missed by all five reviewers and Flash in the raw replay involved mathematical or logical reasoning. No answers were generated or graded.
- The same sanitized task description, classification instruction and thresholds from [the evaluated router](https://github.com/INEEDBUG/hermes-adaptive-model-router/tree/84995ef8eabb507245a11225c29841da4dc44e28/router) were used throughout. Fast requires a score of at least 0.65 and a lead of at least 0.15 over its complement. A failed or late decision keeps strong.
- Flash measurements came from the earlier run on the same inputs. Five GPT reviewers each scored all 200 independently through the Responses API. Sol and Astra used low reasoning effort, the others used none. The output limit was 512 tokens. All 1,000 scored requests completed. Five connectivity checks are excluded.
- GPT calls were timed separately from Flash, with at most four model streams at once. Astra ran after a stream became available and scored Flash's fast cases first. A sequential replay adds the matching times. Actual queueing, retries, cancellation and handoff overhead could change these results.
- GPT USD estimates the extra classification cost at [standard rates](https://developers.openai.com/api/docs/pricing) using the recorded input and output tokens. Pair costs use the 117-request subset of the corresponding solo run. The tables overlap. They exclude Flash, answer generation, and any account discounts. All 1,000 classification requests together cost an estimated USD 0.7888832 at those rates.
- Run the [example](../README.md#replay-a-second-opinion-offline) to check the decision rules. The example contains four invented rows. The benchmark publishes aggregate results only.
