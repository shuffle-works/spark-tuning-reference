# Broadcast Sizing

<span class="tag">PLAN</span>

## What it is

A join has two ways to move data. The [shuffle join](#joins) forces all-to-all traffic across the
cluster; the broadcast join ships one side out to every executor and skips the [shuffle](#shuffle)
entirely. `spark.sql.autoBroadcastJoinThreshold` is the size gate that picks between them:
it sets the largest table, in bytes, that Spark will broadcast when planning a join, and it
defaults to 10 MB.[^1][^2] Set it to `-1` and automatic broadcasting is off, so Spark always
shuffles.[^1]

<img class="light-only" src="../diagrams/broadcast-vs-shuffle.svg" alt="How the small side estimate against the broadcast threshold picks between broadcasting a copy to every executor for a local join and an all-to-all shuffle join, with the broadcast path's driver collect and executor memory risks noted.">
<img class="dark-only" src="../diagrams/broadcast-vs-shuffle.dark.svg" alt="How the small side estimate against the broadcast threshold picks between broadcasting a copy to every executor for a local join and an all-to-all shuffle join, with the broadcast path's driver collect and executor memory risks noted.">

Given a join's estimated table sizes and that gate, there are two ways the choice can
go wrong:

- **underBroadcast**: one side is small enough to broadcast but is being shuffled anyway. The
  join pays for an all-to-all exchange it could have avoided.
- **overBroadcast**: a side that is too large is being broadcast, which risks running the
  driver or the executors out of memory.

## How it's detected

Each join carries a size for the side in question, which is compared against the broadcast
threshold. For a join planned before execution the size is the plan estimate. Under
[adaptive query execution](#aqe) the size that decides a runtime conversion is the one measured
while the query runs, and `spark.sql.adaptive.autoBroadcastJoinThreshold` governs that
conversion. It has no default of its own and falls back to `spark.sql.autoBroadcastJoinThreshold`
when unset.[^2]

| Finding | Condition | What it means |
|---|---|---|
| `underBroadcast` | small side is being shuffled instead of broadcast | a cheap broadcast join was left on the table |
| `overBroadcast` | an oversized side is being broadcast | the broadcast is a memory hazard |

<!-- detector:broadcastSizing -->

## Why it matters

Broadcasting the small side sends a full copy of that table to every executor. It pays off
only when network bandwidth and executor memory are not the bottleneck; there, it is far cheaper
than the shuffle it replaces.[^3] That is the cost an `underBroadcast` finding is
pointing at: a small dimension going through an all-to-all exchange when a copy on each
executor would have run fast.

`overBroadcast` is the opposite mistake, and it fails hard. Pushing a table that is too large
through the broadcast path breaks in two ways: too-large task result errors and out-of-memory
failures, both because the oversized table has to be collected on the driver and shipped whole
to every executor.[^4] The size gate exists for exactly this reason: a copy on every executor is
harmless for a small table and a memory hazard for a large one.

## How to fix it

For `underBroadcast`, first check whether the threshold is the cause. If the size sits above
the 10 MB default but still fits comfortably in executor memory, raise
`spark.sql.autoBroadcastJoinThreshold` to cover it, or force the strategy with `broadcast(df)`
on the small side.[^1][^5] When AQE converts the join at runtime and
`spark.sql.adaptive.autoBroadcastJoinThreshold` is set, that key governs the conversion, and
raising the static key changes nothing.[^2]

If the threshold already admits the side and it still shuffles, raising the threshold again
changes nothing. Look at the other inputs to the decision. A join strategy hint on either side
tells Spark to use the hinted strategy, so a `MERGE` or `SHUFFLE_HASH` hint keeps the join off
the broadcast path.[^2] Missing or inaccurate statistics also hinder Spark's choice of plan.[^2]

The join type also bears on the broadcast side. A broadcast hash join needs an equi-join and
supports every join type except full outer.[^4] For the broadcast nested loop join, High
Performance Spark names the pairings that are efficient: the left side broadcast for a right outer
join, the right side for a left outer, left semi, left anti or existence join, and either side for
an inner join.[^4]

For `overBroadcast`, keep the large side out of the broadcast path, and find out what forced it.
A `BROADCAST` hint is honored even when the statistics put the table above the threshold, so
lowering the threshold changes nothing for a hinted join. Remove the hint instead.[^2] With no
hint, lower the key that governs the decision: `spark.sql.adaptive.autoBroadcastJoinThreshold` for
a runtime conversion when it is set, otherwise `spark.sql.autoBroadcastJoinThreshold`. Spark then
falls back to a shuffle join.[^2]

## Confidence

Both `underBroadcast` and `overBroadcast` rest on the same well-documented mechanism: the
broadcast threshold and its two failure modes are standard Spark behavior, so neither branch is
experimental.

## Limitations / false-positive risk

The comparison is only as good as the size behind it. A planned broadcast relies on statistics
that may be stale or missing, and a runtime conversion relies on measured sizes, so a join that
looks mis-sized can be measuring the wrong number.[^2] A
large broadcast can also be deliberate: an operator who has sized executor memory for it may
broadcast a table well past the default on purpose.


[^1]: [Configuration (Spark)](https://spark.apache.org/docs/latest/configuration.html)
[^2]: [Performance Tuning (Spark SQL, DataFrames and Datasets Guide)](https://spark.apache.org/docs/latest/sql-performance-tuning.html)
[^3]: *Learning Spark, 2nd Edition*, Damji, Wenig, Das, Lee, ch. 7
[^4]: *High Performance Spark, 2nd Edition*, Karau, Polak & Warren, ch. 6
[^5]: [The Apache Spark Optimization Checklist](https://luminousmen.com/post/the-apache-spark-optimization-checklist)
