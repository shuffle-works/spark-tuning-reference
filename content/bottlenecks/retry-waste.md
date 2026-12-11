# Retry Waste

<span class="tag">RETRY</span>

## What it is

When a task attempt is superseded by a later retry, every bit of executor time the abandoned
attempt spent counts for nothing. Every attempt, successful or not, accrues the standard task
metrics: `executorRunTime` ("elapsed time the executor spent running this task," including
time fetching shuffle data) and `executorCpuTime`[^1], but only the winning attempt's output
survives. The TaskScheduler is what triggers the do-over: "if an executor dies or a task throws
an exception, the TaskScheduler resubmits the task to another executor, respecting Spark's task
locality preferences"[^2]. Whatever the discarded attempt had already run is gone; none of it
carries forward into the job's result.

<img class="light-only" src="../diagrams/retry-escalation-ladder.svg" alt="Where a superseded retry sits in the escalation ladder, below the stage and application budgets that a job crosses only when the same failures keep recurring.">
<img class="dark-only" src="../diagrams/retry-escalation-ladder.dark.svg" alt="Where a superseded retry sits in the escalation ladder, below the stage and application budgets that a job crosses only when the same failures keep recurring.">

## How it's detected

A stage's superseded task attempts are the signal: a later retry supersedes an earlier attempt
after [an executor is lost](#bottleneck-failures) (`ExecutorLostFailure`) or after a shuffle `FetchFailed`, since "if an
executor dies or a task throws an exception, the TaskScheduler resubmits the task to another
executor, respecting Spark's task locality preferences"[^2]. Because only the winning attempt's
output survives, the abandoned attempt's `executorRunTime` (the elapsed executor time defined
above) is the wasted time.

The two causes are handled differently by Spark's own machinery, which is how they can be told
apart after the fact. An `ExecutorLostFailure` removes the executor (and any shuffle map output
it had already written) from the pool outright[^3].

A shuffle `FetchFailed` means a task could not fetch shuffle data
from a remote node, which in the source's words "probably means we have lost the remote
executors the task is trying to fetch from, and thus need to rerun the previous stage"[^4]. The
event log records the failure `Reason` of every attempt, so each abandoned attempt can be
assigned to one of the two causes by that field[^6], and the cause that dominates a stage's
retry waste is the one whose attempts burned the most executor time.

<!-- detector:retryWaste -->

## Why it matters

A lost executor can waste more than just the in-flight task's time: "dynamic allocation may
remove an executor before the shuffle completes, in which case the shuffle files written by that
executor must be recomputed unnecessarily"[^3], so prior map-output work from that same executor
may need redoing too.

A `FetchFailed` costs more than the one failed read too. The `DAGScheduler` marks the map output
whose fetch failed as broken and resubmits the stage that computes it[^7], so that map work is
redone. The source says fetch failures do not abort the stage after 4 task failures and instead
"immediately go back to the stage which generated the map output, and regenerate the missing
data"[^4].

## How to fix it

- Check the retried-attempt count and accumulated `executorRunTime`/`executorCpuTime` on the
  abandoned attempts directly, rather than trusting the stage's final wall-clock duration:
  a clean-looking stage can still be hiding significant wasted compute[^1].
- If the dominant cause is executor loss, investigate node-level stability (OOM-kills, node
  death, aggressive dynamic-allocation deallocation) rather than the task logic itself, since
  the lost executor's prior shuffle-write work may also need recomputing[^3]. Check the
  `exitCausedByApp` flag on the lost executors: when it is false, Spark records that the executor
  exited for a reason unrelated to the running tasks and does not count the loss toward
  `spark.task.maxFailures`[^8], so look at what removed the executor before the task logic.
- If the dominant cause is `FetchFailed`, the shuffle output behind the failed fetch is gone or
  unreachable, most likely because the executor that held it was lost[^4]. Find out why that
  executor or its shuffle files disappeared, for example dynamic allocation removing it before
  the shuffle completed[^3], instead of tuning the stage that reads the data.
- See also [job failure rate](#bottleneck-job-failure-rate): retry waste can pile up quietly on
  a job that ultimately succeeds, while the same underlying causes (exhausted at a higher
  threshold) are what push a job to fail outright.

> **PySpark:** there's no attempt-level API to recover a discarded attempt's `executorRunTime`:
> pull it from the event log or history server UI's per-stage task list, filtering for tasks
> whose attempt number is greater than zero.

The preventive lever: keep an executor's shuffle output available if the executor is lost, so retries don't recompute prior map work[^3]. Shuffle tracking (`spark.dynamicAllocation.shuffleTracking.enabled`) is documented with a default of `true`[^5], so setting it again changes nothing. If something has set it to `false`, remove that override or run the external shuffle service on each worker node[^3]:

```properties
spark.shuffle.service.enabled=true
```

## Limitations / false-positive risk

Some retry waste is unavoidable: transient cluster faults will always cost a few
superseded attempts, and no tuning drives that to zero. The metric attributes burned
executor time to the abandoned attempts, so its accuracy tracks the failure cause. When
a lost executor also forces recompute of prior map output, the per-attempt
`executorRunTime` undercounts the true cost; when an attempt fails almost immediately, it
overcounts the compute actually lost. Read the number as a directional signal, not an
exact ledger.

## Related

- **Shuffle recompute on executor loss:** [Shuffle](#shuffle)
- **Executor stability & dynamic allocation:** [Cluster Tuning](#cluster-config)

[^1]: [Monitoring and Instrumentation](https://spark.apache.org/docs/latest/monitoring.html)
[^2]: [Spark: Anatomy of Spark Application](https://luminousmen.com/post/spark-anatomy-of-spark-application)
[^3]: [Job Scheduling (Spark)](https://spark.apache.org/docs/latest/job-scheduling.html)
[^4]: [TaskEndReason.scala](https://raw.githubusercontent.com/apache/spark/v3.5.0/core/src/main/scala/org/apache/spark/TaskEndReason.scala)
[^5]: [Configuration (Spark)](https://spark.apache.org/docs/latest/configuration.html)
[^6]: [JsonProtocol.scala](https://raw.githubusercontent.com/apache/spark/v3.5.0/core/src/main/scala/org/apache/spark/util/JsonProtocol.scala)
[^7]: [DAGScheduler.scala](https://raw.githubusercontent.com/apache/spark/v3.5.0/core/src/main/scala/org/apache/spark/scheduler/DAGScheduler.scala)
[^8]: [TaskSetManager.scala](https://raw.githubusercontent.com/apache/spark/v3.5.0/core/src/main/scala/org/apache/spark/scheduler/TaskSetManager.scala)
