# Cold Start
<span class="tag">COLD</span>

## What it is

Cold start is the time a submitted stage waits for its first executor. The wait starts at the
first stage submission and ends when the first executor is added after it. In the event log, the
start of the wait is marked by `SparkListenerStageSubmitted`, whose payload is a direct
serialization of a `StageInfo`: the event name plus the `stageInfo` and any properties, with no
task-level data attached[^1]. That shape matches what the event records. The DAGScheduler
doesn't pre-schedule the whole DAG upfront (it reacts to stage completions, unlocking child
stages one at a time), and once it has carved the DAG into stages and handed a `TaskSet` for the
next stage to the TaskScheduler, only then does the TaskScheduler assign individual tasks to
executors[^2]. `SparkListenerStageSubmitted` therefore captures the moment the DAGScheduler
creates/submits that `TaskSet`, before any task has actually been placed on an executor.

## How it's detected

The signal is the wait between the first stage submission (the timestamp of the first
`SparkListenerStageSubmitted` event) and the first executor added after it. The time before
the first stage is submitted is driver start-up, and it is not part of the signal. No finding is
raised when an executor was already alive at the first submission. A longer wait raises a finding.
Severity tracks the estimated recoverable time as a share of the app's total runtime.

<!-- detector:coldStart -->

<img class="light-only" src="../diagrams/cold-start-timeline.svg" alt="A timeline from the first stage submission through the wait with no executor, where no tasks run, to the first executor added, with that wait marked as the cold-start delay.">
<img class="dark-only" src="../diagrams/cold-start-timeline.dark.svg" alt="A timeline from the first stage submission through the wait with no executor, where no tasks run, to the first executor added, with that wait marked as the cold-start delay.">

## Why it matters

The TaskScheduler assigns tasks to executors[^2], so a stage submitted with no executor available
cannot start any task. Every second of the wait is time when the stage runs nothing. It is a
signal about executor availability, distinct from the per-task metrics that describe work once
tasks are running on executors.

## How to fix it

Executor size (cores and memory) does not change this wait, which ends when the first executor is
added. What shortens it is having executors available when the first stage is submitted. These
properties apply when dynamic allocation is enabled:

- Raise `spark.dynamicAllocation.minExecutors` (default `0`), the floor that dynamic allocation
  keeps[^3].
- Raise `spark.dynamicAllocation.initialExecutors`. It defaults to `minExecutors`, and a larger
  `--num-executors` (or `spark.executor.instances`) overrides it[^3].

```properties
# Executors requested at start-up instead of scaling up from zero (values are examples)
spark.dynamicAllocation.minExecutors=4
spark.dynamicAllocation.initialExecutors=4
```

## Limitations / false-positive risk

Some startup latency is unavoidable: a cluster still has to provision before it can run
anything. The wait can legitimately vary by cluster manager, so a finding here doesn't always
mean something is wrong.

## Related

- **Executor sizing & dynamic allocation:** [Cluster Tuning](#cluster-config)

[^1]: [JsonProtocol.scala](https://raw.githubusercontent.com/apache/spark/v3.5.0/core/src/main/scala/org/apache/spark/util/JsonProtocol.scala)
[^2]: [Anatomy of a Spark Application](https://luminousmen.com/post/spark-anatomy-of-spark-application)
[^3]: [Configuration (Spark)](https://spark.apache.org/docs/latest/configuration.html)
