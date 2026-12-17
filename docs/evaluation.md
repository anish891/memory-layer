# Evaluation

Part of the [memory_layer docs](../README.md#documentation).

## Evaluation

**Short version:** on all 10 LoCoMo conversations (1,540 questions), memory_layer with
stored turns answered 69.6% correctly. Putting the whole conversation in the prompt
answered 72.7%, at about 17 times the prompt tokens (23,173 per answer against 1,387).
Retrieving raw turns alone answered 52.4%. Memories alone, without the turns, did worse
than raw-turn retrieval in the earlier single-conversation runs below; it's the two
together that work.

Re-run with the v0.8.0 defaults (`extract-v5`, `classify-v3`), the same setup answered
66.4%: 3.2 points lower, and a real drop, not noise. Answered again with the
evaluation's read marks cleared (15 December), it scored 66.6%: no real change, so the
read marks don't explain the drop on answers, though they did on retrieval. The 69.6%
figure belongs to the older prompts and code; see the
[re-run](#re-run-with-the-v080-defaults-11-december-2026).

### Re-run with the v0.8.0 defaults (11 December 2026)

The full run below used `extract-v6` and `classify-v2`. By v0.8.0 the defaults had
moved to `extract-v5` (v6 without the Hindi and Hinglish rule) and `classify-v3`
(a contradiction that is a change over time replaces the old fact). This run measures
memory_layer + turns with those defaults on the same 1,540 questions, with the same answer
model, judge and prompts (`answer-v2`, `judge-v1`). Code at commit `03d9400`; run name
`locomo-v5`.

| Setup | Accuracy | Cat 1 | Cat 2 | Cat 3 | Cat 4 | Prompt tokens per answer | Search p50 / p95 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| memory_layer + turns, 4 December (`extract-v6`, `classify-v2`) | **69.6%** | **48.9%** | **68.5%** | 39.6% | **80.4%** | 1,387 | 45 / 60 ms |
| memory_layer + turns, v0.8.0 defaults (`extract-v5`, `classify-v3`) | 66.4% | 43.6% | 64.5% | **41.7%** | 77.6% | 1,401 | 45 / 58 ms |
| Same memories, read marks cleared (15 December) | 66.6% | 41.1% | 65.1% | 38.5% | 79.0% | 1,392 | 44 / 53 ms |

On the seven held-out conversations (1,155 questions) it answered 64.8% against 68.7%.

By conversation:

| Conversation | Questions | 4 December | v0.8.0 defaults |
| --- | --- | --- | --- |
| `conv-26` (tuned on) | 152 | 70% | 68% |
| `conv-30` (tuned on) | 81 | 69% | 74% |
| `conv-41` (tuned on) | 152 | 76% | 73% |
| `conv-42` | 199 | 61% | 60% |
| `conv-43` | 178 | 67% | 63% |
| `conv-44` | 123 | 71% | 63% |
| `conv-47` | 150 | 69% | 63% |
| `conv-48` | 191 | 73% | 68% |
| `conv-49` | 156 | 72% | 68% |
| `conv-50` | 158 | 71% | 69% |

Question by question:

| Comparison | 4 December right, re-run wrong | Re-run right, 4 December wrong |
| --- | --- | --- |
| all ten conversations | 130 | 81 |
| seven held out | 102 | 57 |

What this shows:

- **The v0.8.0 defaults are worse, and the drop is real.** 130 answers lost against
  81 gained (a sign test gives p ≈ 0.001), and 102 against 57 on the seven held out
  (p ≈ 0.0004). The re-run was ahead on only one conversation, `conv-30`.
- **It lost on every category but one.** Category 1 fell most (48.9% to 43.6%), then
  category 2 (68.5% to 64.5%) and category 4 (80.4% to 77.6%). Category 3 rose
  slightly (39.6% to 41.7%, on only 96 questions).
- **Full context's lead grows to 6 points** (72.7% against 66.4%; 252 against 155
  question by question).
- **Cost is unchanged:** about the same prompt tokens per answer and search latency,
  and a similar memory count (3,224 against 3,198).

What it can't tell apart. More than the two prompts changed between the runs, so the
drop can't yet be put on any one of them:

- `classify-v3` lets an update replace the old fact, so fewer old facts stay
  searchable.
- `extract-v5` drops the Hindi and Hinglish rule. That should be neutral on English
  chats, but the wording the model sees is different.
- Since 9 December, memories are dated by when they were said rather than when they
  were stored. LoCoMo's sessions are all from 2023, so this moves every memory's
  recency score.
- Since 8 December, extraction sees each message's date with its weekday.
- Sensitive-data screening was added to the write path on 6 December; it can hold
  back facts and turns it flags.

Running each change on its own (for example `classify-v2` with everything else as in
v0.8.0) would show which one costs the points. Until then the 69.6% is a measurement of
the older prompts and code, not of the current release.

**Traced on retrieval (13 December 2026), with no LLM calls.** Both runs' databases
were kept, so today's search can be run over each run's memories, counting how often a
question's evidence turns are among what it returns (`evaluation/retrieval_recall.py`):

| Memories from | Search | Evidence found | by memories | by turns |
| --- | --- | --- | --- | --- |
| 4 December run | default weights | 80.4% | 58.8% | 68.5% |
| v0.8.0 run | default weights | 79.1% | 56.4% | 68.5% |
| 4 December run | recency off | 80.5% | 59.1% | 68.5% |
| v0.8.0 run | recency off | 79.8% | 58.8% | 68.5% |
| v0.8.0 run | default weights, read marks cleared | 79.7% | 58.6% | 68.5% |

- Turns are found exactly as often: screening and turn storage didn't cost anything.
- The memories' gap is the recency score meeting event-time dating, through the
  evaluation itself. Recency counts from when a memory was last returned by a search,
  else from when it was said. Since 9 December memories are dated when said: 2023 for
  LoCoMo, so their recency is about zero, until a question's search returns one; from
  then on it counts as used just now. 1,585 of the run's 2,223 memories had been
  returned by an earlier question, so later questions' rankings leaned towards what
  earlier questions found. When every memory was dated by when it was stored (hours
  before), that made little difference. Clearing those marks gives back 2.2 of the 2.4
  points; the two prompts account for the remaining 0.2 points or so.
- Evaluation runs no longer mark what their searches return as used (`--count-reads`
  restores it), so questions don't affect each other.

**Checked on answers (15 December 2026): it didn't carry over.** The 1,540 questions
were answered and judged again on a copy of the v0.8.0 run's memories with every read
mark cleared (no re-extraction; same answer model, judge, prompts and seed; run name
`locomo-v5-reads-off`, `--count-reads` off, code at v0.11.0):

| Run | All 1,540 | Held-out 7 (1,155) | Tuned-on 3 (385) |
| --- | --- | --- | --- |
| 4 December (`locomo-all`) | **69.6%** | **68.7%** | **72.5%** |
| v0.8.0 defaults (`locomo-v5`) | 66.4% | 64.8% | 71.4% |
| v0.8.0 memories, read marks cleared | 66.6% | 64.9% | 71.7% |

- Against `locomo-v5`, question by question: 61 newly right, 58 newly wrong (sign test
  p = 0.85). That is the size of the answer model's and judge's own run-to-run noise,
  not a gain. By category it moved both ways (cat 1 down 2.5, cat 4 up 1.4).
- Against the 4 December run it is still lower: 69 right that the old run got wrong,
  115 the other way (p = 0.0009); on the seven held-out conversations 47 against 90
  (p = 0.0003).
- So the retrieval trace was right about retrieval and wrong about answers: about 2
  points more evidence found by memories didn't turn into more right answers. The
  3-point drop stands, and its cause is still open. What's left is what retrieval
  recall doesn't see: what the memories say (`extract-v5`, `classify-v3`, event-time
  dating, weekdays, screening), not only whether the evidence turn is reachable.
- Search code changed between the two runs (batched query embeddings, among others).
  Batched embeddings match single ones within 1.2e-7, so this shouldn't move rankings,
  but it isn't a pure one-variable comparison.

Running each change on its own is still the way to find the cause; it needs
re-extraction, so several thousand LLM calls per variant.

In real use, a search marking what it returns as used is intended: what an agent keeps
needing stays near the top. The benchmark only shows its other side: once used, a
memory said years ago ranks like one said today.

How much to trust it: the judge's verdicts on these runs haven't been checked by hand
yet (`evaluation/runs/locomo-v5/handcheck.csv` and
`evaluation/runs/locomo-v5-reads-off/handcheck.csv` are drawn but not filled in). The run was
stopped and resumed several times; each session's memories are written in one
transaction, so a stopped session is redone whole, but the build's LLM-call count is
incomplete and isn't reported here.

### Full run: all 10 conversations (4 December 2026)

Every non-adversarial question in LoCoMo: 10 conversations, 1,540 questions (282 in
category 1, 321 in category 2, 96 in category 3, 841 in category 4), answered by three
setups. Claude Haiku 4.5 on Amazon Bedrock did the extraction, answering and judging.
Prompts: `extract-v6`, `classify-v2`, `answer-v2`, `judge-v1`. Run name `locomo-all`.

| Setup | Accuracy | Cat 1 | Cat 2 | Cat 3 | Cat 4 | Prompt tokens per answer | Search p50 / p95 | LLM calls to build memory |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| full-context | **72.7%** | **54.6%** | 59.8% | **39.6%** | **87.5%** | 23,173 | n/a | 0 |
| naive-vector | 52.4% | 31.2% | 53.0% | 29.2% | 62.0% | **636** | **24 / 33 ms** | 0 |
| memory_layer + turns | 69.6% | 48.9% | **68.5%** | **39.6%** | 80.4% | 1,387 | 45 / 60 ms | 3,524 |

Each accuracy figure is roughly ±2.3 points (95% interval). Three conversations were
looked at while building memory_layer: `conv-26` and `conv-30` for the prompts, and
`conv-30` and `conv-41` for the search weights. Here are the other seven on their own
(1,155 questions):

| Setup (7 held-out conversations) | Accuracy |
| --- | --- |
| full-context | 71.7% |
| naive-vector | 49.9% |
| memory_layer + turns | 68.7% |

By conversation:

| Conversation | Questions | full-context | naive-vector | memory_layer + turns |
| --- | --- | --- | --- | --- |
| `conv-26` (tuned on) | 152 | 79% | 61% | 70% |
| `conv-30` (tuned on) | 81 | 77% | 65% | 69% |
| `conv-41` (tuned on) | 152 | 72% | 56% | 76% |
| `conv-42` | 199 | 69% | 40% | 61% |
| `conv-43` | 178 | 72% | 53% | 67% |
| `conv-44` | 123 | 75% | 61% | 71% |
| `conv-47` | 150 | 73% | 50% | 69% |
| `conv-48` | 191 | 74% | 50% | 73% |
| `conv-49` | 156 | 69% | 51% | 72% |
| `conv-50` | 158 | 72% | 48% | 71% |

Question by question:

| Comparison | First right, second wrong | Second right, first wrong |
| --- | --- | --- |
| naive-vector vs memory_layer + turns | 78 | 343 |
| full-context vs memory_layer + turns | 214 | 166 |

What this shows:

- **memory_layer beats raw-turn retrieval clearly:** +17 points, and right where it was
  wrong 343 times against 78. It did so in every one of the 10 conversations.
- **Full context is still ahead, by 3 points,** and the gap is real: 214 against 166
  over all ten conversations (a sign test gives p ≈ 0.014), and 155 against 120 on the
  seven held out (p ≈ 0.035). memory_layer was ahead on two conversations, `conv-41`
  (tuned on) and `conv-49`.
- **Little sign of overfitting:** 69.6% on all ten, 68.7% on the seven not looked at,
  a difference well inside the noise.
- **Where it wins and loses.** memory_layer is ahead on category 2 (68.5% against 59.8%)
  and level on category 3. It trails on category 1 (48.9% against 54.6%), which needs
  details from several sessions put together, and on category 4 (80.4% against
  87.5%), where a context of 10 memories and 10 turns sometimes misses what the whole
  conversation has.
- **It still says "I don't know" more often:** a rough text match finds 200 such
  answers for memory_layer, against 137 for full context and 416 for naive-vector.
- **The cost moves from answering to writing.** Each answer used about 1,387 prompt
  tokens against 23,173. Building memory took 3,524 LLM calls for the ten
  conversations (about 6 hours at the pace a new AWS account allows); raw-turn
  retrieval and full context need none. Full context's prompts grow with the
  conversation; memory_layer's don't.
- **This measures `classify-v2` and `extract-v6`.** The v0.8.0 defaults
  (`classify-v3`, `extract-v5`) answered 66.4% on the same questions (66.6% with the
  evaluation's read marks cleared); see the
  [re-run](#re-run-with-the-v080-defaults-11-december-2026).

How much to trust it:

- **A person checked 30 of the judge's verdicts and agreed with 28.** The judge is the
  same model that answered, for all three setups, so the sample was drawn across all
  ten conversations and setups (12 naive-vector, 10 full-context, 8 memory_layer +
  turns). Both disagreements went the strict way: the judge marked a right answer
  wrong (two naive-vector answers), and it passed no wrong answer. 30 answers is a
  small sample (roughly 80 to 99% agreement at 95%), so the accuracy figures are left
  as judged. The marked answers are in `evaluation/runs/locomo-all/handcheck.csv`.
- **One benchmark, one answer model.** LoCoMo's conversations are synthetic chats
  between two people; an agent's real users will look different.

### Memories plus turns: held-out `conv-41` (29 November 2026)

Extraction keeps facts and drops episodes, and LoCoMo asks about episodes. So `add` now
also keeps the conversation turns, and a search with `turns_k` returns the closest ones
next to the memories (see [How `search` ranks](how-it-works.md#how-search-ranks)). The
`memory_layer+turns` setup gives the answer model the top 10 memories with their source
excerpts plus the top 10 turns.

Developed on `conv-30`, so its number there is not a fair test:

| Setup (`conv-30`, 81 questions) | Accuracy | Cat 1 | Cat 2 | Cat 4 |
| --- | --- | --- | --- | --- |
| naive-vector | 65.4% | 45.5% | 76.9% | 63.6% |
| memory_layer + excerpts (`extract-v4`) | 53.1% | 27.3% | 46.2% | 63.6% |
| + turns, embedded as text only | 61.7% | 36.4% | 65.4% | 65.9% |
| + turns, embedded with date and speaker | 66.7% | 54.5% | 69.2% | 68.2% |

The embedding change came from looking at `conv-30`. Questions name people ("what did
Gina paint?"). With the turn's text alone, 28% of the turns LoCoMo marks as evidence were
among the 10 closest. With the speaker's name it was 48%; with date and speaker, as
naive-vector embeds them, 57%. Turns are now embedded as `(date) speaker: text`. Their
stored text is unchanged.

Then the held-out check: `conv-41` (32 sessions, 663 turns, all 152 non-adversarial
questions), not looked at while building any of this. It used the default prompts
(`extract-v6`), with the same answer model and judge (Claude Haiku 4.5 on Bedrock) as
before:

| Setup (`conv-41`, 152 questions) | Accuracy | Cat 1 | Cat 2 | Cat 3 | Cat 4 | Prompt tokens per answer | Search p50 / p95 | LLM calls to build memory |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| naive-vector | 55.9% | 41.9% | 51.9% | 25.0% | 65.1% | **638** | **24 / 28 ms** | 0 |
| memory_layer + excerpts | 47.4% | 35.5% | 48.1% | 12.5% | 54.7% | 771 | 36 / 41 ms | 388 |
| memory_layer + excerpts + turns | **64.5%** | **45.2%** | **70.4%** | **37.5%** | **72.1%** | 1,319 | 38 / 43 ms | shared with the row above |

Question by question:

| Comparison | First right, second wrong | Second right, first wrong |
| --- | --- | --- |
| naive-vector vs memory_layer + turns | 4 | 17 |
| memory_layer + excerpts vs + turns | 5 | 31 |

- **The gain held on the held-out conversation**, and by more than on `conv-30`
  (+8.6 points over naive-vector, 17 gained against 4 lost; a sign test on those 21
  gives p ≈ 0.007). On `conv-30` it was a tie (+1.2 points, 11 against 10).
- **Memories without turns did worse here than on `conv-30`** (47% against 53%), so
  memories alone are not enough on their own.
- **The cost is prompt size.** 1,319 tokens per answer is about twice naive-vector's.
  Building memory took 388 LLM calls for this conversation; the turns themselves need
  none (one embedding each).
- **Full context wasn't run on `conv-41` at the time.** The full run above did: 72%
  against 76% for memory_layer with turns. memory_layer's own score rose from 64.5% to 76%
  between the two runs, with the same prompts, mostly from the keyword search added in
  v0.5.0, whose weights were tuned on this conversation.
- **The judge hasn't been checked for these runs**, by a second model or a human.
  `evaluation/runs/conv41-turns/handcheck.csv` is ready for that.
- One conversation each, so ±8 to 10 points per figure; the per-question comparison is
  the sharper evidence.

### Held-out results: `conv-30` (27 November 2026)

This conversation was not looked at while writing any of the prompts. It has 19
sessions and 369 turns. All 81 of its questions were used: 11 in category 1, 26 in
category 2, 44 in category 4, none in category 3. The model, judge and settings are the
same as in the pilot below.

| Setup | Accuracy | Cat 1 | Cat 2 | Cat 4 | Prompt tokens per answer | Search p50 / p95 | LLM calls to build memory |
| --- | --- | --- | --- | --- | --- | --- | --- |
| full-context | **76.5%** | 45.5% | 80.8% | 81.8% | 14,097 | n/a | 0 |
| naive-vector | 65.4% | 45.5% | 76.9% | 63.6% | 634 | 23 / 26 ms | 0 |
| memory_layer (`extract-v2`, as after the pilot) | 37.0% | 18.2% | 50.0% | 34.1% | **257** | 40 / 44 ms | 183 |
| memory_layer (`extract-v3`) | 44.4% | 18.2% | 46.2% | 50.0% | 265 | 39 / 44 ms | 234 |
| memory_layer (`extract-v3` + source excerpts) | 54.3% | 18.2% | 50.0% | 65.9% | 813 | 43 / 51 ms | shared with the row above |
| memory_layer (`extract-v4` + source excerpts) | 53.1% | 27.3% | 46.2% | 63.6% | 816 | 44 / 51 ms | 214 |
| memory_layer (`extract-v4` + source excerpts + Neo4j graph) | 50.6% | 18.2% | 50.0% | 59.1% | 822 | 69 / 96 ms | shared with the row above |

Each figure is roughly ±10 points (95% interval, 81 questions). Comparing the setups
question by question gives a sharper picture than the totals:

| Comparison | First right, second wrong | Second right, first wrong |
| --- | --- | --- |
| `extract-v3` vs `extract-v2` | 14 | 8 |
| + excerpts vs `extract-v3` alone | 10 | 2 |
| naive-vector vs memory_layer + excerpts | 21 | 12 |
| full-context vs memory_layer + excerpts | 23 | 5 |
| `extract-v4` vs `extract-v3` (both + excerpts) | 4 | 5 |
| + graph vs no graph (both `extract-v4` + excerpts) | 1 | 3 |

What this shows:

- **The pilot result held.** memory_layer as it stood after the pilot scored 37% on a
  conversation it wasn't tuned on (36% in the pilot), so the classifier fix wasn't
  overfitted, but on its own it doesn't close the gap.
- **Keeping experiences (`extract-v3`) probably helps** (37% → 44%), but 14 gained
  against 8 lost is within the noise for this many questions.
- **Showing the source excerpt helps clearly** (44% → 54%; 10 gained, 2 lost). The
  answer model now sees what was actually said, not only the one-line fact. The
  excerpt is already stored for provenance, so this is the "receipt" doing double
  duty. It's an evaluation setting; through the API, `explain` returns the excerpt.
- **It still trails raw retrieval** (54% vs 65%), and with excerpts it no longer has the
  smallest prompts: 813 tokens per answer against naive-vector's 634.
- **Building memory costs LLM calls:** 234 for this conversation, against 0 for both
  baselines.
- **Richer entities (`extract-v4`) made no difference** to accuracy (4 gained, 5
  lost). It was written to give the graph something to work with, not to improve
  recall directly.
- **The entity graph didn't help.** With the graph on, accuracy was 50.6% against
  53.1% without (1 gained, 3 lost), and searches were about 25 ms slower at the median.
  The graph itself was reasonable (85 entities, about 2.3 per memory), but its weight
  in the score is 0.1, so it only reorders near-ties among memories that text
  similarity already found. It can't surface what text search missed. It stays off
  by default.
- **Category 1 didn't move** (18% in every memory_layer setup, 45% for both baselines).
  These questions need details from several sessions put together, and ten separate
  one-line memories rarely carry all of them.
- **The answer model still declines often.** It said it didn't know in 30 of 81 answers
  for memory_layer and 23 with excerpts, against 18 for naive-vector and 4 for full
  context.
- **Refinements still hide a lot:** 49 of 179 memories ended up superseded, even with
  `classify-v2`.

How much to trust these numbers:

- **The judge was checked by a second model, not yet by a human.** 30 answers sampled
  at random from the `extract-v4` run were re-graded against the gold answers, under
  the judge's own rubric, by Claude Opus 5.5 (a different and larger model than the
  Haiku 4.5 judge). It agreed on 29. The one disagreement went the strict way: an answer
  giving the gold date plus an extra event was marked wrong. Two more were borderline
  (an answer containing the gold text but opening with "I don't know", which the rubric
  counts as wrong). So no sign of the judge grading its own answers leniently. But this
  is still a model checking a model, and the sample covers memory_layer's answers only,
  not the baselines'. Each run's `handcheck.csv` has an empty `human_correct` column
  for a human check.
- **The `extract-v3` runs have a small contamination.** A second run with the same
  name was started by mistake mid-ingest, and session 3 was written twice: 2 duplicate
  memories and 6 extra corroborations, about 12 of 179 memories touched. Too few to
  change the conclusions; details in `evaluation/runs/conv30-after/NOTES.md`.

### Method

[LoCoMo](https://github.com/snap-research/locomo): long, multi-session chats between
two people, with questions about them. Category 5 (adversarial, no gold answer) is
skipped. Three setups answer the same questions with the same model and the same
answer prompt; only the context differs:

| Setup | Context given to the model |
| --- | --- |
| **full-context** | The whole conversation, every time |
| **naive-vector** | Top-10 raw turns by embedding similarity; no LLM at write time, no updates |
| **memory_layer** | Top-10 memories from the real write path and the real search |
| **memory_layer+turns** | The same memories with their excerpts, plus the top-10 stored turns (`turns_k=10`) |

Metrics:

- **Accuracy**, judged by an LLM against the gold answer.
- **Judge agreement** on 30 answers sampled per run: with a second model (done for
  one run so far) and with a human (`human_correct` in `handcheck.csv`, done for the
  full run: 28 of 30).
- **Prompt tokens per answer**, as reported by the model API.
- **Search latency p50/p95**: query embedding plus Postgres. For memory_layer this also
  includes writing the `ACCESS` audit entries.
- **Ingest LLM calls**: what memory_layer's write path costs to build its memory.

### Pilot results: `conv-26` (26 November 2026)

One conversation (`conv-26`: 19 sessions, 419 turns), 50 of its 152 questions
sampled with seed 7 (12 in category 1, 11 in category 2, 4 in category 3, 23 in
category 4; the dataset doesn't name its categories). Claude Haiku 4.5 on Amazon Bedrock did the extraction, answering and
judging. Top 10 retrieved items for both retrieval setups.

| Setup | Accuracy | Cat 1 | Cat 2 | Cat 3 | Cat 4 | Prompt tokens per answer | Search p50 / p95 | LLM calls to build memory |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| full-context | **78%** | 58% | 82% | 0% | 100% | 18,243 | n/a | 0 |
| naive-vector | 58% | 25% | 55% | 25% | 83% | 686 | 23 / 27 ms | 0 |
| memory_layer (`classify-v1`) | 30% | 8% | 36% | 25% | 39% | 239 | 41 / 45 ms | not fully recorded |
| memory_layer (`classify-v2`) | 36% | 8% | 55% | 25% | 43% | **241** | 40 / 42 ms | 251 |

How much to trust these numbers:

- **Small sample.** With 50 questions, each accuracy figure is roughly ±13 points
  (95% interval). Category 3 has only 4 questions; ignore its column. The gap between
  memory_layer and naive-vector is bigger than that noise: on the same questions,
  naive-vector was right where memory_layer was wrong 15 times, and the reverse 4 times.
- **The judge is the same model that answered**, so it might grade its own answers
  leniently; that would apply equally to all setups. The second-model check on the
  held-out run (above) found it slightly strict rather than lenient. No human has
  checked it yet.
- **`classify-v2` was written after looking at this conversation's failures**, so its
  number here is optimistic. The held-out `conv-30` run above is the fair test.

What went wrong, and what was changed:

1. **`classify-v1` destroyed information.** The classifier called related but
   different facts "refinements", and a refinement hides the older memory: 125 of 220
   memories were superseded. "Caroline is planning an LGBTQ art show in August 2023"
   was replaced by "Caroline paints". `classify-v2` only allows REFINES when the new
   fact makes the old one fully redundant, and otherwise stores it as NEW.
   Refinements fell to 50 of 203, and accuracy went from 30% to 36%.
2. **Most of the remaining gap is extraction.** Of the 15 questions naive-vector got
   right and memory_layer (`classify-v2`) got wrong, a rough keyword check puts 7 as
   never extracted, 4 as retrieved but answered "I don't know", and 3 as stored but
   not retrieved. The extraction prompt keeps *durable facts* (preferences, biography,
   plans), but LoCoMo mostly asks about *episodes*: how someone felt after an
   accident, what they made at a workshop, what advice they gave. Raw turns keep all
   of that.
3. **The answer model is cautious with short contexts.** Given a few one-line
   memories, Haiku says "I don't know" much more often (18 of 50 for memory_layer,
   8 for naive-vector, 4 for full-context).

What it costs:

- **Building memory:** 251 LLM calls for one conversation, against 0 for both
  baselines. Spend roughly scales with conversation length.
- **Answering:** about 76x fewer prompt tokens than full context per question. For the
  50 answers that was about 12k input tokens, against about 912k.
- **Search:** about 17 ms slower than naive retrieval at the median, mostly writing
  an `ACCESS` audit entry for every returned memory.
- **Rate limits:** full context is the setup that ran into Bedrock's throttling
  (18k-token prompts); a new AWS account needed `--min-interval 4` to finish.

Both of those fixes were then tested on a held-out conversation; see the results
above.

### Running it

```bash
# LoCoMo is CC BY-NC 4.0: download it yourself, it is not in this repo.
mkdir -p evaluation/data
curl -L -o evaluation/data/locomo10.json \
  https://raw.githubusercontent.com/snap-research/locomo/main/data/locomo10.json

docker compose up -d postgres
uv run python -m evaluation.run --data evaluation/data/locomo10.json \
  --conversations 1 --questions 50 --run-name pilot
uv run python -m evaluation.report evaluation/runs/pilot
```

- Each run gets its own database (`memory_layer_eval_<run-name>`), so runs with
  different models never share memories, and the dev database stays clean.
- Runs resume: re-run the same command after an interruption and it continues.
- `--min-interval` paces every LLM call in the run: 3.2 s by default on OpenRouter
  (its free tier allows 20 requests a minute), none on Bedrock. New AWS accounts have
  low Bedrock quotas; `--min-interval 4` was needed for the pilot. Throttled calls are
  retried for up to about three minutes before the run stops.
- With `MEMORY_LAYER_LLM_PROVIDER=bedrock` the run uses Bedrock for extraction,
  answers and judging. `--model` and `--judge-model` take Bedrock model ids.
- The free tier also caps requests per day: 50, or 1,000 once you've bought at least
  10 credits ([limits](https://openrouter.ai/docs/api/reference/limits)). One LoCoMo
  conversation means one extraction call per session plus a classification call per
  fact, and two calls (answer + judge) per question per setup. Plan for hundreds of
  calls per conversation, or point the run at a local Ollama model.
- `evaluation/runs/<run-name>/handcheck.csv` lists 30 judged answers. Fill in
  `human_correct` (yes/no) and re-run the report to get the judge's agreement rate.

## How it compares

Checked against each project's own README and docs on 26 November 2026. These are
active projects, so check them yourself before relying on this table.

| | memory_layer | [Mem0](https://github.com/mem0ai/mem0) (open source) | [Graphiti](https://github.com/getzep/graphiti) (Zep's open source) | [Letta](https://github.com/letta-ai/letta) |
| --- | --- | --- | --- | --- |
| What it is | Memory service with an audit trail | Memory layer SDK; also a managed platform | Temporal context graph engine; Zep Cloud is the managed product | Platform for stateful agents; also Letta Cloud |
| License | Apache 2.0 | Apache 2.0 | Apache 2.0 | Apache 2.0 |
| When a new fact changes an old one | Classified as duplicate, refinement or contradiction; old versions kept with closed validity windows | README describes single-pass, ADD-only extraction: "no UPDATE/DELETE" | Bi-temporal tracking with automatic fact invalidation; each fact has a validity window | The agent edits its own memory (MemGPT design) |
| Change history | Every version, plus audit entries per memory | History store (SQLite by default) | Validity windows on facts | Not compared |
| Tamper-evident audit log | Yes: hash chain, verify endpoint | Not found in their docs | Not found in their docs | Not found in their docs |
| Proof of forgetting | Receipts checkable against the chain | Not found in their docs | Not found in their docs | Not found in their docs |
| Entity graph | Optional (Neo4j); measured, no recall gain on LoCoMo | Not in the current open-source docs | Core feature: Neo4j, FalkorDB, Amazon Neptune | Not compared |
| MCP server | Yes (HTTP at `/mcp`, and stdio) | Not mentioned in the README | Reference server in the repo | Not compared |
| Maturity | One developer, not production-tested; measured on one benchmark (LoCoMo, all 10 conversations) | Established project with a team and a hosted service | Established project with a team and a hosted service | Established project with a team and a hosted service |

Where they're ahead: all three are more mature and have hosted options and real
users. Graphiti has a real temporal graph; memory_layer's is a simple entity index. Letta solves a
bigger problem (whole agents, not just their memory). memory_layer's narrow bet is
accountability: every belief traceable, every change logged, every erasure recorded
with a receipt the audit log can verify.
