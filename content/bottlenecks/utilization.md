# Executor Utilization

<span class="tag">UTIL</span>

## What it is

Executor utilization measures how much of the cluster's allocated core-time a job actually keeps busy. When busy core-time trails the core-time available across the run, the cluster is holding compute (cores and memory) that isn't running any tasks.

## How it's detected

The signal is the ratio of busy executor core-time to the core-time the run was allocated: each executor's cores multiplied by the time that executor was alive. Busy time counts every core a task occupies, so a task that waits on shuffle fetches still counts as busy[^15].

A low ratio raises the finding. The severity follows the generated table at the marker.

<!-- detector:utilization -->

## Why it matters

Idle executors are allocation you're paying for without getting work done. One common cause is too little task parallelism to occupy the allocated cores: the guidance is to keep at least as many partitions as there are cores across the executors, so no core sits idle[^1]. The shortfall can start at the source: a JDBC table read runs as a single task by default[^12], and [Partitioning](#partitioning) covers the reader options that split it. Parallelism can also be lost by accident rather than by under-partitioning upfront: because `coalesce` is a narrow transformation, reducing partition count with it forces the *entire* upstream stage down to the reduced parallelism, not just the coalesce step, trading a shuffle for lost concurrency[^2]. Separately, under dynamic allocation, a workload with many small tasks can end up over-provisioned: by default it requests enough executors to maximize parallelism for the task count, and with small tasks that can mean some executors "might not even do any work," wasting resources on allocation overhead[^3].

## How to fix it

- Reach for `repartition` (not `coalesce`) when you need to raise partition count or rebalance data: `coalesce` only avoids a shuffle when shrinking partition count, and doing so also drags the entire upstream stage down to the reduced parallelism[^4][^2].
- Size partitions so the task count is at least the core count available across executors, to avoid leaving cores idle[^1].
- Hold fewer executors. With dynamic allocation off, lower `spark.executor.instances` or turn dynamic allocation on so idle executors are released after `spark.dynamicAllocation.executorIdleTimeout`[^5]. With dynamic allocation on, lower `spark.dynamicAllocation.maxExecutors` (default `infinity`), and lower `spark.dynamicAllocation.minExecutors` (default `0`) when it is set above zero[^3].
- Under dynamic allocation, lower `spark.dynamicAllocation.executorAllocationRatio` below its default of `1.0` to scale back the number of executors requested for workloads made up of many small tasks[^3].
- Dynamic allocation requires shuffle tracking, the external shuffle service, or shuffle-block decommissioning to be enabled as a precondition[^3]; without one of them, an executor removed mid-shuffle takes its unfetched shuffle files with it, forcing a recompute[^5], which undercuts using dynamic allocation to shed idle executors in the first place. `spark.dynamicAllocation.shuffleTracking.enabled` is documented with a default of `true` (the property is available from Spark 3.0), satisfying that precondition without needing a separate external shuffle service[^3].

Restore parallelism after a heavy filter, and rein in over-provisioning for many-small-task jobs:

```python
# repartition (not coalesce) rebalances and can raise partition count; aim >= total executor cores
df = df.filter(heavy_predicate).repartition(spark.sparkContext.defaultParallelism)

# Scale back executors requested for many-small-task workloads (default ratio 1.0)
spark.conf.set("spark.dynamicAllocation.executorAllocationRatio", "0.5")  # 0.5 is an example
```

## Limitations / false-positive risk

A low ratio isn't always waste. Bursty jobs legitimately hold executors between bursts. Short stages also skew the ratio, because a brief spike in allocation moves the average without the cluster being genuinely idle. Tasks that mostly wait on I/O still score as busy, because a waiting task occupies its core. The finding reports CPU time over the same allocated core-time as a companion figure: `executorCpuTime` is the CPU time the executor spent on a task, while `executorRunTime` is its elapsed time[^15].

> **Managed platforms:** Several platforms scale executors for you. Databricks autoscaling replaces `spark.dynamicAllocation.enabled`,[^13] and AWS Glue auto scaling adds and removes workers by per-stage parallelism.[^14] See [Cluster Tuning](#cluster-config) for the per-platform overrides.

### Right-sizing

<span class="tag">UTIL</span>

A stage can occupy no more cores than it has tasks: the guidance is to keep at least as many partitions as there are cores, so no core sits idle[^1]. The same limit works in reverse, so a cluster wider than the parallelism of its stages holds cores that cannot all be busy.

The right-sizing finding models this. It spreads each stage's total task time over the smaller of the core count and the stage's task count, and reports the smallest core count whose modeled stage time stays close to the observed time. The model is idealized: it spreads tasks evenly and ignores scheduling and shuffle costs, so the finding carries low confidence and appears only when the model reproduces the observed run. Treat the core count as a starting point for a test run with fewer cores. The fix is the same as for low utilization: hold fewer executors, as described above.

<!-- detector:rightSizing -->

## Core locality {#bottleneck-core-locality}

<span class="tag">LOCAL</span>

Idle cores are one half of wasted capacity; this is the other half. A core running a task
without process- or node-local data placement is still busy, but that task now has to
fetch its input across the network or from a different process instead of reading it in
place, work the core wouldn't have to do at all if it were scheduled on data it already
holds.

### How it's detected

The share of tasks that ran RACK_LOCAL or ANY, out of every task with a recorded locality
level, is the non-local task share. NO_PREF tasks stay in the denominator only, since
shuffle-read stages legitimately report that level without it indicating a placement
problem. This applies only once a run has logged enough tasks for the share to mean something. The
severity also depends on the modeled cost of fetching the non-local data, as the generated table
at the marker shows.

<!-- detector:coreLocality -->

### Why it matters

A task denied process- or node-local placement pulls its input over the network or
through inter-process I/O instead of reading it from local memory or disk, adding latency
to every task that lands that way. The event log does not measure what a non-local fetch cost, so the cost the finding reports is a model with a fixed assumed cost per non-local task, not a measurement.

### How to fix it

- Check whether any task in the stages with non-local tasks ran process- or node-local. If some
  did, a data-local executor exists. Raise `spark.locality.wait` (default 3s) or its per-level
  overrides (`.process`/`.node`/`.rack`) to give Spark more time to find a local slot before it
  falls back to a less-local one[^3].
- If no task ever ran process- or node-local, no data-local executor existed, and a longer wait
  only delays every task before the same fallback[^3]. Place executors on the hosts that hold the
  data instead: no locality-wait tuning fixes a placement that isn't available to begin with.

## Caching opportunity {#bottleneck-caching-opportunity}

<span class="tag">CACHE</span>

When the same DataFrame, RDD, or input is scanned more than once, low utilization can trace back to repeated recomputation rather than idle cores. Spark keeps nothing between actions: transformations only build a DAG, and once an action finishes its intermediate results are discarded[^6]. Call a second action on the same logic and Spark re-runs the whole DAG from the source, which can mean re-reading a terabyte from S3, re-reading Kafka, or repeating expensive decompression[^6]. Fork that logic into two pipeline branches and you sign up to recompute everything twice[^6].

### How it's detected

An input relation that recurs across more than one SQL execution in one run is flagged by
its scan format and path identity. A join or union subtree that recurs across more than one
execution is matched by operator name, metric names, and its join or filter condition
normalized to strip per-analysis ids and canonicalize commutative operand order, while
columns and literal values are kept intact: two executions of the exact same join or
filter still match even when Spark's internal ids differ between runs, but a genuinely
different filter or join value does not. A qualifying join or union subtree is reported
as one finding covering everything beneath it. Every finding here reports at the info
level.

<!-- detector:cachingOpportunity -->

<img class="light-only" src="../diagrams/duplicate-plan-subtree.svg" alt="How two branches that repeat the same scan and operators each recompute it, until a shared cached or reused node lets both read one materialized result.">
<img class="dark-only" src="../diagrams/duplicate-plan-subtree.dark.svg" alt="How two branches that repeat the same scan and operators each recompute it, until a shared cached or reused node lets both read one materialized result.">

[`cache()` and `persist()`](#caching) are how you stop that. Persisting materializes the RDD (usually in memory on the executors) so it can be reused within the job, while Spark keeps its lineage to recompute any lost partition[^7]. For a dataset you read repeatedly, this is one of the most useful optimizations available: it parks a DataFrame, table, or RDD in temporary storage across the executors and makes later reads fast[^8]. Materialization is lazy and per-block, so only an action that touches every partition (`count()` or a full write) caches all of it; a subset scan like `take(10)` leaves a partial cache[^6].

`cache()` is shorthand; `persist()` takes a `StorageLevel` and lets you pick the tradeoff:

| Level | Tradeoff |
|---|---|
| `MEMORY_ONLY` | Fastest reads (deserialized JVM objects), but partitions that don't fit are recomputed on the fly each time[^8]. |
| `MEMORY_AND_DISK` | Spills the overflow to disk instead of recomputing; Spark's default caching strategy and fine for most pipelines[^9]. For DataFrames, `.cache()` maps to this[^6]. |
| Serialized (`_SER`) | Byte arrays instead of raw objects: smaller footprint, slower reads. Reach for it when memory is tight[^9]. |
| Replicated (`_2`) | A second copy for fast fault recovery instead of waiting on recomputation, at twice the space[^10][^9]. |

Whether to spill to disk hinges on recomputation cost: reading a block back from disk only beats recomputing it when the work that produced the data is expensive or filters out a large fraction, so the RDD guide says don't enable disk otherwise[^10].

Caching is not free, and several cases don't warrant it:

- **Single use.** Caching adds serialization, deserialization, and storage cost, so caching data you read once only slows you down[^8].
- **Data larger than storage memory,** or a cheap transformation that isn't reused often regardless of size[^11].
- **Memory pressure.** Cache memory is memory taken from processing, and under the default spill strategy cached data can land on slower disk, so caching can cost more than just re-reading the source[^9].
- **Lost optimizer freedom.** Once a dataset is cached, Catalyst works on the in-memory copy and can no longer push filters down to the source[^9].

A persisted RDD you've stopped using still occupies memory until the app ends or eviction forces it out, so call `unpersist()` to reclaim it deliberately, which matters most on shared clusters[^9].

## Related

- **Task parallelism:** [Partitioning](#partitioning)
- **Executor sizing:** [Cluster Tuning](#cluster-config)

[^1]: *Learning Spark, 2nd Edition*, Damji, Wenig, Das & Lee, ch. 7
[^2]: *High Performance Spark, 2nd Edition*, Karau, Polak & Warren, ch. 8
[^3]: [Configuration — Spark](https://spark.apache.org/docs/latest/configuration.html)
[^4]: *Spark: The Definitive Guide*, Chambers & Zaharia, ch. 19
[^5]: [Job Scheduling — Dynamic Resource Allocation](https://spark.apache.org/docs/latest/job-scheduling.html)
[^6]: [Explaining the Mechanics of Spark Caching](https://luminousmen.com/post/explaining-the-mechanics-of-spark-caching)
[^7]: *High Performance Spark, 2nd Edition*, Karau, Polak & Warren, ch. 2
[^8]: *Spark: The Definitive Guide*, Chambers & Zaharia, ch. 19
[^9]: [Spark Tips: Caching](https://luminousmen.com/post/spark-tips-caching)
[^10]: [RDD Programming Guide — Spark](https://spark.apache.org/docs/latest/rdd-programming-guide.html)
[^11]: *Learning Spark, 2nd Edition*, Damji, Wenig, Das & Lee, ch. 7
[^12]: [Parallelize tasks (AWS Prescriptive Guidance: Tuning AWS Glue for Apache Spark)](https://docs.aws.amazon.com/prescriptive-guidance/latest/tuning-aws-glue-for-apache-spark/parallelize-tasks.html)
[^13]: [Set Spark configuration properties on Databricks](https://docs.databricks.com/aws/en/spark/conf)
[^14]: [Using auto scaling for AWS Glue](https://docs.aws.amazon.com/glue/latest/dg/auto-scaling.html)
[^15]: [Monitoring and Instrumentation](https://spark.apache.org/docs/latest/monitoring.html#spark-history-server)
