# Task Skew

<span class="tag">SKEW</span>

## What it is

Task skew happens when a shuffle produces one or a few oversized partitions instead of a
roughly even split. Spark's own skew-join optimizer defines a partition as skewed once it is
both larger than a multiple of the median partition size and larger than an absolute byte
threshold[^1]: in the shipped implementation, more than 5× the median size and more than
256 MB by default[^2]. Whatever task draws that oversized partition ends up processing far
more data than everyone else in the same stage.

## How it's detected

The signal is the spread of task durations within a stage. On a stage with many tasks, the
detector compares the 95th-percentile task duration with the median. On a stage with few tasks it
compares the longest task with the median, because a percentile of a handful of tasks is unstable.
A stage is marked skewed when that ratio is large.

The estimated recoverable time (the P95-minus-median, or max-minus-median, delta) must also be a
meaningful share of the app's total runtime before the stage registers, a floor that filters out a
large ratio sitting on a few milliseconds. Severity then tracks that same recoverable-time estimate
as a share of the app's total runtime. A large ratio on a stage that barely dents an eight-hour run
typically surfaces as info; the same ratio on a stage that dominates a short run reads as critical.

<!-- detector:skew -->

## Why it matters

An oversized partition becomes a [straggler task](#bottleneck-straggler): it's processed inside a single task, so the
stage can't finish until that task does, no matter how long it takes. Spark's own skew
handling treats splitting the partition as a deliberate trade-off: reading the other join
side's matching partition once per split costs extra I/O, but the design behind the feature
argues that cost is worth paying once the skew is severe enough to be producing a straggler
in the first place[^1].

## How to fix it

- Enable Adaptive Query Execution's skew-join handling (`spark.sql.adaptive.skewJoin.enabled`,
  default `true` once `spark.sql.adaptive.enabled` is also on[^2]). It divides any partition that
  crosses the skew thresholds into several smaller sub-partitions, joins each one against the
  matching data on the other side, and unions the results back together[^1].
- Before AQE existed, the only options were manual, and each carries real limitations, which
  is exactly the gap AQE's skew handling was built to close[^1]: salt the join key, over-size
  `spark.sql.shuffle.partitions`, or push the [broadcast-join threshold](#bottleneck-broadcast-sizing) up so the join goes
  broadcast instead of sort-merge. Over-sizing the partition count helps only when keys are spread evenly: it does nothing
  for one hot key[^8].
- To salt by hand: add a random suffix to the join key on both sides, exploding the smaller
  side into one row per salt value so every salted variant of the key still finds a match, then
  join on the combined (key, salt) pair[^3].

> **Managed platforms:** On Databricks, a `SKEW` hint can name the skewed relation and column (and, optionally, the exact skewed values) directly, letting the planner build a skew-aware plan without hand-rolled salting.[^4]

> **PySpark:** salting is plain DataFrame code, no special API, just
> `withColumn("salt", (fn.rand() * n).cast("int"))` on the larger side and an `explode` over
> the salt range on the smaller side before joining on the combined key.

The AQE toggle, plus the manual salting fallback as runnable code:

```python
from pyspark.sql import functions as fn

# AQE skew-join handling — active once AQE itself is enabled
spark.conf.set("spark.sql.adaptive.enabled", "true")
spark.conf.set("spark.sql.adaptive.skewJoin.enabled", "true")

# Manual salting fallback (pre-AQE): spread the skewed key across N salted variants.
# N is an example — size it to how badly the key is skewed.
N = 16
salted_big = big.withColumn("salt", (fn.rand() * N).cast("int"))
salted_small = small.withColumn(
    "salt", fn.explode(fn.array([fn.lit(i) for i in range(N)]))
)
joined = salted_big.join(salted_small, ["key", "salt"]).drop("salt")
```

## When AQE does not split a skewed partition

The skew-join rule is narrower than its config switch suggests. It leaves a skewed stage alone in these cases:

- **The stage is not a join.** The rule rewrites joins only, so a skewed aggregation gets no automatic split[^10].
- **The join has another shape.** Only sort-merge joins and shuffled hash joins match, and only when a shuffle stage is the direct input of the join (under a sort, for sort-merge). An operator between the join and its shuffle stops the match[^10].
- **The shuffle is one you wrote.** Only a shuffle that Spark added itself to satisfy the join qualifies. A join fed by your own `repartition` or `rebalance` is skipped[^10][^11].
- **The join type forbids splitting that side.** The left side can split for inner, cross, left semi, left anti and left outer joins. The right side can split for inner, cross and right outer joins. A full outer join splits neither side[^10].
- **Splitting would add a shuffle.** Spark keeps the original plan unless `spark.sql.adaptive.forceOptimizeSkewedJoin` is `true`. One join that needs an extra shuffle makes it drop the optimization for every skewed join in the query[^10].
- **The partition cannot be cut.** A split follows map outputs, so a partition fed by a single map task has nothing to divide, and a missing map output also blocks the split[^12].

To confirm that a split happened, read the final plan: the join shows `skew=true` and the shuffle read shows a skewed read. AQE being enabled does not show it[^8].

What to do instead depends on what the stage shuffles. For a join, broadcast the small side or isolate the hot keys and join them on their own path[^8]. When a join feeds an aggregation, aggregate before the join if the query allows it: the hot key collapses to one row, so the join input shrinks[^8]. When the skewed stage is an aggregation with no join, aggregate in two steps on the key plus a salt, then combine the partial results by the key alone[^8].

## One hot key (NULL or a constant)

When one key holds most of a shuffle, no partition count fixes it. A shuffle sends every row of a key to the same partition, so a hot key stays one oversized partition and one task does its work, whatever the cluster size[^9]. Raising `spark.sql.shuffle.partitions` is the right fix for partition skew, where keys are spread evenly, and it does nothing for key skew[^8]. Repartitioning by the key column has the same limit: the hot key hashes to one partition however many exist, and the extra partitions only split keys that were never the problem[^8]. The AQE skew split works differently: it cuts a partition by ranges of map outputs, not by key, so in an eligible join it can spread a hot key over several tasks[^10]. It covers joins only, and it cannot divide a partition that one map task wrote alone[^10][^12].

NULL is the common case. A NULL never equals anything in an equi-join, so NULL rows match nothing, but they still hash to one partition[^9][^13]. The fix depends on the join:

- **Inner join:** filter the NULL rows out before the shuffle, because the join discards them anyway[^9].
- **Outer join:** pull the NULL rows out, give them their unmatched columns directly and union them back after the join[^9].
- **Null-safe equality (`<=>`):** NULL values can match, so those rows must stay together on both sides and cannot be spread as unmatched rows[^13][^14].
- **Manual salting:** keep NULL rows out of the salted join, because they match nothing whatever salt they carry. Use the same salt range on both sides: a salt that has no counterpart silently drops rows from an inner join[^9].

Other hot keys have four fixes. In an eligible join, let AQE split the oversized partition, as described above[^8][^9]. Broadcast the small side when it fits, which removes the shuffle and with it the skew[^8]. Isolate the hot key: join the rest of the table the normal way, broadcast-join the hot rows and union the two results[^9]. If the hot key is a placeholder that never matches anything on the other side, drop those rows before the join[^8].

## Confidence

The check has the same shape as Spark's own skew-join optimizer, which defines a
skewed partition by a ratio-plus-absolute test; here the test is applied to task
durations[^1][^2].

The `Stage shape` subsection below is a separate, experimental branch: its heuristics are
informational stage-shape observations, not a validated finding, so it carries an
`EXPERIMENTAL` badge and should not be read as a diagnosis on its own.

## Limitations / false-positive risk

A task-duration ratio is a proxy for skew, not proof of it. A single long task can just as
easily be a garbage-collection pause or a genuinely slow host, and either one inflates the
max/median ratio without any partition being oversized. Small stages make the number
jumpy: with only a handful of tasks, one slow outlier moves the median enough to trip the
threshold on noise alone. Treat the signal as a prompt to look at the stage, not a verdict.

## Stage shape {#bottleneck-stage-shape}

<span class="tag">SHAPE</span> <span class="tag">EXPERIMENTAL</span>

These are experimental, information-only heuristics about a stage's overall shape, not a
graded finding. They read a stage's task count against the cluster's resources and its output
volume against its input volume, and none of them alone means something is wrong.

A stage's task count equals the number of partitions in its output, and each task runs as a
single thread against one partition, so that count is what caps how much of the cluster the
stage can actually use. Three shapes are worth noticing:

- **Low parallelism** (task count far below total executor cores). When a stage has fewer
  tasks than there are core slots to run them in, cores sit idle and the stage cannot put
  the cluster's CPU to work; the same shape also concentrates more memory pressure into
  each task's aggregation[^5]. Spark's guidance is to keep parallelism high enough that the
  cluster does not stay under-used, roughly 2 to 3 tasks per CPU core in general[^6].
- **Data explosion** (a stage's output far larger than its input). A cartesian-style join is one
  cause: it joins every partition against every other and carries a high chance of data
  explosion[^15]. Too many tiny tasks is a separate problem: push the partition count too high
  and per-task overhead starts to dominate the useful work[^7], which the
  [tiny tasks](#bottleneck-tiny-tasks) finding covers.
- **Task and stage skew** (uneven task count or duration). A lopsided split shows up as a
  few tasks carrying the stage while the rest finish early, which is the same imbalance the
  graded `skew` finding above tracks by duration ratio.

## Related

- **Why it happens:** [Partitioning](#partitioning), [Join Optimization](#joins)
- **How Spark fixes it automatically:** [Adaptive Query Execution](#aqe)

[^1]: [SPARK-29544: Optimize Skewed Join at Runtime](https://issues.apache.org/jira/browse/SPARK-29544)
[^2]: [Configuration (Spark)](https://spark.apache.org/docs/latest/configuration.html)
[^3]: [Spark Tips: Partition Tuning](https://luminousmen.com/post/spark-tips-partition-tuning)
[^4]: [Skew Join Hint](https://docs.databricks.com/aws/en/archive/legacy/skew-join)
[^5]: [How to Tune Your Apache Spark Jobs (Part 2)](https://blog.cloudera.com/how-to-tune-your-apache-spark-jobs-part-2/)
[^6]: [Tuning - Spark](https://spark.apache.org/docs/latest/tuning.html)
[^7]: [Spark Partitions](https://luminousmen.com/post/spark-partitions)
[^8]: [Data skew in Apache Spark: how to see it, and nine ways to fix it](https://rangareddy.github.io/ApacheSparkDataSkew/)
[^9]: [Spark Data Skew: Causes, Salting Joins and Skewed Join Fixes](https://datadriven.io/spark-data-skew)
[^10]: [OptimizeSkewedJoin.scala (Spark 3.5.0 source)](https://raw.githubusercontent.com/apache/spark/v3.5.0/sql/core/src/main/scala/org/apache/spark/sql/execution/adaptive/OptimizeSkewedJoin.scala)
[^11]: [ShuffleExchangeExec.scala (Spark 3.5.0 source)](https://raw.githubusercontent.com/apache/spark/v3.5.0/sql/core/src/main/scala/org/apache/spark/sql/execution/exchange/ShuffleExchangeExec.scala)
[^12]: [ShufflePartitionsUtil.scala (Spark 3.5.0 source)](https://raw.githubusercontent.com/apache/spark/v3.5.0/sql/core/src/main/scala/org/apache/spark/sql/execution/adaptive/ShufflePartitionsUtil.scala)
[^13]: [SPARK-56903: Spread NULL outer join keys across shuffle partitions](https://issues.apache.org/jira/browse/SPARK-56903)
[^14]: [NULL Semantics (Spark SQL Reference)](https://spark.apache.org/docs/latest/sql-ref-null-semantics.html)
[^15]: *High Performance Spark, 2nd Edition*, Karau, Polak & Warren, ch. 6
