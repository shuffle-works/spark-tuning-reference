# Stragglers

<span class="tag">STRAG</span>

## What it is

A straggler is one task (or a small handful of tasks) that runs far longer than the rest of
the tasks in its stage, even when the stage is otherwise healthy. Because a stage only
completes once its last task finishes, a single straggler holds up the whole stage, and every
other executor sits idle waiting for it to catch up.

## How it's detected

A task counts as a straggler when speculative tasks fired for it, or when a meaningful share of
the tasks in a stage run several times longer than the stage's median task duration. The rule
needs enough tasks in a stage to give a stable median, so it stays silent on small stages.

A task's `executorRunTime` is elapsed wall-clock time, not CPU time, and it already
includes any time the task spent blocked fetching shuffle data[^1]. That matters when tracking
down why a task is slow: a long `executorRunTime` doesn't necessarily mean more compute
happened. A [garbage-collection pause](#bottleneck-gc) is counted inside it rather than added on top
(`jvmGCTime` is a subset of `executorRunTime`, not additive[^1]), and a task waiting on a
remote shuffle block it needs next shows up in `shuffleReadMetrics.fetchWaitTime`, which only
counts genuine blocking time, not blocks being prefetched in the background[^1].

The "speculative tasks fired" half of the rule is Spark's own detector: once
`spark.speculation.quantile` of a stage's tasks finish, Spark compares each remaining task's
duration against `spark.speculation.multiplier` times the median of the tasks that already
finished, subject to a `spark.speculation.minTaskRuntime` floor (default `100ms`) so short tasks
aren't flagged just for being slower than a tiny median[^2]. The quantile and multiplier
defaults depend on the release: the Spark 3.5 reference lists `0.75` and `1.5`[^5], and the
current reference lists `0.9` and `3`[^2]. Speculation itself is off by default
(`spark.speculation` defaults to `false`), so this half of the rule only fires on stages where
it's been turned on[^2].

Watch for overlap with [task skew](#bottleneck-skew): an unevenly distributed key sends one
partition far more data than its peers, and that partition's task will trip this same duration
threshold even though the underlying cause is data volume, not a slow host or a GC pause.
Check the skew signals before assuming the latter.

<!-- detector:straggler -->

## Why it matters

A straggler wastes cluster capacity the same way a skewed stage does: every executor other
than the one running the slow task finishes early and idles, while total job time still
tracks the single slowest task. Because a straggler's duration can be inflated by a GC
pause[^1] or a slow [shuffle](#shuffle) fetch[^1] rather than genuinely more work, it's worth checking
those angles (and whether the real cause is skew rather than anything task-local) before
assuming a hardware explanation.

## How to fix it

- Find the cause before choosing a fix, by comparing the slow task with the other tasks in its
  stage. More bytes read than its peers points at [task skew](#bottleneck-skew): compare
  `inputMetrics.bytesRead` for a stage that reads a data source, and
  `shuffleReadMetrics.remoteBytesRead` plus `localBytesRead` for a stage after a shuffle[^1].
  A large `jvmGCTime` points at [GC pressure](#bottleneck-gc). A large
  `shuffleReadMetrics.fetchWaitTime` points at a slow [shuffle](#shuffle) fetch[^1]. Slow tasks
  concentrated on one host point at a [slow host](#bottleneck-slow-host). A slow task that
  none of these explains is the case for speculation.
- Enable speculative execution when the slowness is local to where the task ran:
  `spark.speculation` is `false` by default, so nothing reruns a slow task automatically until
  it's turned on[^2]. A speculative copy runs the same task on another executor, so it helps when
  the problem is a faulty node and the copy lands on a faster one[^6]. A copy has the same input as
  the original, so it does not help a task that is slow because it has more data.
- Tune the trigger: `spark.speculation.quantile` (default `0.75` in Spark 3.5, `0.9` in the
  current reference) sets how much of the stage must finish before speculation kicks in, and
  `spark.speculation.multiplier` (default `1.5` in Spark 3.5, `3` in the current reference) sets
  how many times slower than the median a task must be[^5][^2]. For stages with very few tasks,
  `spark.speculation.task.duration.threshold` (available since 3.0.0) gives an absolute-duration
  trigger instead of relying on the median[^2].
- Since Spark 3.4, `spark.speculation.efficiency.enabled` (default `true`) adds a filter so a
  task is only speculated if its data-process rate is below the stage average (times
  `spark.speculation.efficiency.processRateMultiplier`, default `0.75`) or its duration exceeds
  `spark.speculation.efficiency.longRunTaskFactor` (default `2`) times the same time threshold.
  This avoids wasting a duplicate task slot on work that's simply doing more, not running
  slower[^2].
- If the cause is really a skewed key, treat it as [task skew](#bottleneck-skew) instead: AQE's
  skew-join optimization automatically splits a partition once it's larger than
  `spark.sql.adaptive.skewJoin.skewedPartitionFactor` (default `5.0`) times the median
  partition size and above `spark.sql.adaptive.skewJoin.skewedPartitionThresholdInBytes`
  (default `256 MB`)[^2][^3]. Manual salting (appending a random prefix to the skewed key so
  it spreads across more partitions) is the pre-AQE fallback, though the design doc behind
  AQE's skew handling calls salting and other manual approaches limited compared to the
  automatic option[^4].

> **PySpark:** speculation settings can be set on the session directly, no `spark-submit` flag
> needed: `spark.conf.set("spark.speculation", "true")`, then the quantile/multiplier
> equivalents the same way.

Speculation config: example values, plus the absolute-duration trigger for small stages:

```properties
# Speculatively relaunch straggler tasks (OFF by default)
spark.speculation=true
spark.speculation.quantile=0.9          # portion of tasks finished before speculation begins (default 0.75 in Spark 3.5, 0.9 in the current reference)
spark.speculation.multiplier=3          # multiple of median duration that marks a task slow (default 1.5 in Spark 3.5, 3 in the current reference)

# Absolute-duration trigger for stages with very few tasks (since Spark 3.0)
spark.speculation.task.duration.threshold=10s   # 10s is an example
```

## Confidence

Validated.

## Limitations / false-positive risk

The median-multiple rule flags a slow task, but slow is not the same as broken. The same threshold trips on a skewed key that simply has more data to process, or on a task that spent its time in a GC pause rather than doing extra work, so a flagged task is not automatically a slow host. Small stages make this worse: with only a handful of tasks the median is unstable, and one moderately slow task can look like a straggler against a median computed from too few peers.

## Speculation waste {#bottleneck-speculation-waste}

<span class="tag">SPEC</span>

A straggler is reported by whichever signal, straggler share or speculative-task count,
best explains it. Speculation waste is a separate, narrower signal: the executor time that
speculative copies burned without finishing first. When one attempt of a task succeeds, Spark
kills the other attempts of that task[^7], so a speculative copy that loses the race ends as a
killed task and its run time produced nothing. An original attempt that a copy beats is
speculation doing its job, so that time is not counted as waste.

### How it's detected

The signal is the executor time that losing speculative copies spent in a stage. A stage with
only a few lost copies, or with little wasted time, is skipped. Severity tracks the estimated
recoverable time as a share of the app's total runtime, the same model used across this page.

<!-- detector:speculationWaste -->

### Why it matters

Every wasted speculative attempt occupies an executor slot that could have run other
work, so a stage generating a lot of speculative waste is trading cluster capacity for
copies that never pay off.

### How to fix it

If task durations are naturally variable rather than genuine stragglers, speculation is
firing too eagerly: tune `spark.speculation.multiplier` (require a bigger gap from the
median before speculating) or `spark.speculation.quantile` (wait for more of the stage to
finish first) so fewer ordinary slow tasks get speculated in the first place.

## Related

- **When the real cause is a skewed key:** [Partitioning](#partitioning), [Adaptive Query Execution](#aqe)

[^1]: [Monitoring and Instrumentation](https://spark.apache.org/docs/latest/monitoring.html#spark-history-server)
[^2]: [Configuration (Spark)](https://spark.apache.org/docs/latest/configuration.html)
[^3]: [Optimizing Skew Join (Spark SQL, DataFrames and Datasets Guide)](https://spark.apache.org/docs/latest/sql-performance-tuning.html#optimizing-skew-join)
[^4]: [SPARK-29544: Optimize Skewed Join at Runtime with New Adaptive Execution](https://issues.apache.org/jira/browse/SPARK-29544)
[^5]: [Configuration (Spark 3.5.0)](https://spark.apache.org/docs/3.5.0/configuration.html)
[^6]: *Spark: The Definitive Guide*, Chambers & Zaharia (O'Reilly, 2018), ch. 18
[^7]: [TaskSetManager.scala](https://raw.githubusercontent.com/apache/spark/v3.5.0/core/src/main/scala/org/apache/spark/scheduler/TaskSetManager.scala)
