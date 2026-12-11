# Memory Utilization

<span class="tag">MEM</span>

## What it is

An executor's memory is a fixed allocation. `spark.executor.memory` sets the amount of memory per executor process, which is its JVM heap[^2]. On YARN and Kubernetes the container or pod also carries `spark.executor.memoryOverhead` on top, plus any off-heap and PySpark memory[^2]. The executor holds the whole allocation for its entire lifetime, whether or not it has work to run[^3]. This finding checks how well that allocation is used, from three angles: how far below its limit the busiest executor's heap peaked, how much allocated memory-time went unused over the run, and how many cores sat idle in held executors.

The heap check reads Spark's peak heap metric. Executor metrics are sent from each executor to the driver with its heartbeat, and the per-executor peak of `JVMHeapMemory` is the highest used heap the executor reported. "Used" there counts "the amount of memory occupied by both live objects and garbage objects that have not been collected"[^6]. The finding compares that peak with `spark.executor.memory`. Executors collect and send these metrics on the heartbeat whatever `spark.eventLog.logStageExecutorMetrics` is set to. That setting only controls whether per-stage peaks are also written to the event log[^2]. Each task-end event carries the executor metrics too[^12].

The core check is about concurrency. An executor's core count is its concurrency ceiling: `--executor-cores 5` caps it at five concurrent tasks[^1]. The scheduler turns cores into task slots from `spark.executor.cores` and `spark.task.cpus`, which defaults to one core per task[^2]. Cores go idle whenever there are fewer runnable tasks than slots: a stage with fewer partitions than total slots leaves slots empty, and so does the tail of a stage where a [straggler](#bottleneck-straggler) or two keep running after their peers finish. Through all of it the JVM keeps its fixed heap[^3].

## How it's detected

| Rule | Fires when |
|---|---|
| heapOverProvisioned | The peak heap of the busiest executor sits far below `spark.executor.memory` (memory may be over-provisioned, a cost signal) |
| idleCores | A large share of the available core-time ran no task |
| wasteModel | Allocated memory-time far exceeds used memory-time (experimental) |

<!-- detector:memoryUtilization -->

The heap rule judges the executor with the highest sampled peak, once per run, because `spark.executor.memory` is one setting for every executor[^1]. A peak close to the limit is not reported: the metric counts uncollected garbage[^6], so a high peak alone does not show a memory shortage. Driver memory is not evaluated. If the log carries no executor heap peaks, the heap rule cannot run, and the finding says that executor memory sizing was not measured.

## Why it matters

A heap far below its limit is allocation you pay for without using it. On YARN that is the memory YARN grants the container; on Kubernetes it is the pod memory limit[^3]. Idle cores and lingering executors cost the same way, since the fixed band is reserved whether or not tasks are running.

## How to fix it

### Heap over-provisioned

Lower `spark.executor.memory` toward the observed peak, in steps, and re-check spill and GC after each change. The unified execution and storage region is a fraction of the heap (`spark.memory.fraction` of the heap minus 300 MiB), so a smaller heap shrinks it in proportion[^7]. Because per-task execution memory shrinks with it, a heap cut too far trades the cost signal for spill[^3]. Cached data lives in that region too, so a job that persists large datasets needs the headroom its [cache](#caching) will use.

### Idle cores and held executors

Keep executors from being oversized in the first place. Assigning all 16 cores of a node to a single executor hurts HDFS throughput and drives excessive [garbage collection](#bottleneck-gc), so aim for a balance between tiny (one core per executor) and fat (one executor per node) sizing[^4]. On YARN, leave cores for the OS and Hadoop daemons instead of handing 100% of a node to Spark containers[^1].

For the held memory band, lean on [dynamic allocation](#cluster-config) to reclaim executors once the work drains. It requests executors when tasks back up and frees them when they go idle[^1]. Executors are added in rounds once tasks have been pending for `spark.dynamicAllocation.schedulerBacklogTimeout` (default 1s), then again every `spark.dynamicAllocation.sustainedSchedulerBacklogTimeout` while the backlog holds[^5]. On the release side, an executor is removed after it has been idle longer than `spark.dynamicAllocation.executorIdleTimeout`[^5].

Cached data is the trap here. By default an executor holding [cached blocks](#caching) is never removed, governed by `spark.dynamicAllocation.cachedExecutorIdleTimeout`, whose default is infinity[^2]. Such an executor keeps its full memory band indefinitely with no active tasks unless you set that timeout to a finite value, or turn on `spark.shuffle.service.fetch.rdd.enabled` so executors holding only disk-persisted blocks are treated as idle after `spark.dynamicAllocation.executorIdleTimeout` and released[^5]. To avoid holding barely-used executors at all, lower `spark.dynamicAllocation.executorAllocationRatio` (default 1.0, full parallelism) toward 0.5, since with small tasks full-parallelism allocation can request executors that never do any work[^2].

```properties
# Balanced executor sizing, not one fat executor per node
spark.executor.cores=5

# Reclaim idle executors; give cached holders a finite timeout
spark.dynamicAllocation.enabled=true
spark.dynamicAllocation.cachedExecutorIdleTimeout=300s
spark.dynamicAllocation.executorAllocationRatio=0.5
```

### Reading the wasted-memory estimate <span class="tag">EXPERIMENTAL</span>

The wasteModel rule compares two memory-time figures. Allocated memory-time is the executor memory multiplied by the executor-seconds the run held, where each executor counts from its `SparkListenerExecutorAdded` event to its removal. Used memory-time treats the allocation as in use for as long as tasks ran. It takes the executor memory multiplied by the total task run time divided by the cores per executor, because task run times add up across tasks that run side by side, and the division puts both figures in executor-seconds. The rule fires when that difference, the wasted memory-time, is large relative to the used figure. Treat it as a rough buffer heuristic, not a measurement. It prices time with no task running, not bytes of heap left empty, so it can disagree with the heap rule: an executor can be busy all run with a half-empty heap, or idle with a full one. Use the number as a hint that the cluster may be oversized or underused, then confirm against sizing before acting on it.

## Confidence

The idleCores rule and the heap rule rest on documented Spark concurrency, dynamic-allocation and heap-metric behavior. The wasteModel estimate is low-confidence and experimental. It is a buffer heuristic derived from allocated-versus-run-time accounting, not an exact measure of unused memory, so it should steer investigation rather than settle it.

## Limitations / false-positive risk

The heap peak counts garbage the JVM has not collected yet[^6], so a peak near `spark.executor.memory` can belong to an executor that never ran short of memory. Spill and GC time are the evidence of a real shortage, so check [spill](#bottleneck-spill) and [GC pressure](#bottleneck-gc) before raising memory. The peak is also only as fine-grained as the metric polling. With `spark.executor.metrics.pollingInterval` at its default of 0, metrics are collected on executor heartbeats, at `spark.executor.heartbeatInterval`[^2], so a short spike between heartbeats can go unseen and heapOverProvisioned can understate real use. The heap ratio sees only the heap: overhead, off-heap and PySpark memory are outside it[^2].

Idle cores are not always waste. The tail of a stage legitimately leaves slots empty while a straggler or two finish[^2], so a snapshot of low parallelism can reflect a normal straggler tail rather than chronic under-utilization.

> **Managed platforms:** Several platforms set or replace the executor sizing and scaling this page discusses. Databricks autoscaling replaces `spark.dynamicAllocation.enabled`, and serverless compute does not support most Spark properties.[^8] On Amazon EMR, `maximizeResourceAllocation` sets `spark.executor.memory` and related spark-defaults values from the instance type,[^9] and managed scaling expects Spark dynamic allocation to stay enabled.[^10] AWS Glue memory is fixed by worker type, 16 GB for G.1X and 32 GB for G.2X, with one executor per worker.[^11]

> **Native engines:** [Apache Gluten](#native-gluten) and [Apache DataFusion Comet](#native-comet) cover native memory sizing, which the heap ratio does not see.

[^1]: [How to Tune Your Apache Spark Jobs (Part 2)](https://blog.cloudera.com/how-to-tune-your-apache-spark-jobs-part-2/)
[^2]: [Configuration — Spark](https://spark.apache.org/docs/latest/configuration.html)
[^3]: [Dive into Spark memory](https://luminousmen.com/post/dive-into-spark-memory)
[^4]: [Distribution of executors, cores and memory for a Spark application](https://raw.githubusercontent.com/spoddutur/spark-notes/master/distribution_of_executors_cores_and_memory_for_spark_application.md)
[^5]: [Job Scheduling — Spark](https://spark.apache.org/docs/latest/job-scheduling.html)
[^6]: [Monitoring — Spark](https://spark.apache.org/docs/latest/monitoring.html)
[^7]: [Tuning Spark](https://spark.apache.org/docs/latest/tuning.html)
[^8]: [Set Spark configuration properties on Databricks](https://docs.databricks.com/aws/en/spark/conf)
[^9]: [Configure Spark — Amazon EMR](https://docs.aws.amazon.com/emr/latest/ReleaseGuide/emr-spark-configure.html)
[^10]: [Using managed scaling in Amazon EMR](https://docs.aws.amazon.com/emr/latest/ManagementGuide/emr-managed-scaling.html)
[^11]: [Adding jobs in AWS Glue](https://docs.aws.amazon.com/glue/latest/dg/add-job.html)
[^12]: [JsonProtocol.scala](https://raw.githubusercontent.com/apache/spark/v3.5.0/core/src/main/scala/org/apache/spark/util/JsonProtocol.scala)
