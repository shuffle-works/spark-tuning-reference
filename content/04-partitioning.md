# Partitioning

## How partitions get sized and shuffled

Every partition Spark creates maps to exactly one task and one thread, which is why partition count and size drive so much of a job's performance[^1]. The [shuffle](#shuffle) side of that is governed by a single default: `spark.sql.shuffle.partitions`, which defaults to 200 and applies to every `join()`, `groupBy()`, and aggregation regardless of how much data is actually moving[^2][^3]. With AQE coalescing on, 200 is only the starting count; see [Partition count under AQE](#aqe).[^9]

Two operations reshape that layout, and they are not interchangeable. `repartition(numPartitions)` "return[s] a new RDD that has exactly numPartitions partitions"[^4], and it earns that guarantee by always running a full hash shuffle: records are first spread across a temporary key space starting from a randomized position, seeded per-partition via `XORShiftRandom`, so upstream data ends up distributed evenly rather than clustered by its original layout. That feeds into a `ShuffledRDD` keyed by a `HashPartitioner(numPartitions)`, then a `CoalescedRDD` lands it on exactly the requested count[^4]. High Performance Spark puts the same mechanics more plainly: "repartition shuffles the RDD with a hash partitioner and the given number of partitions"[^5]. That holds whether the new count is bigger or smaller than the current one. Repartition always performs the full shuffle just described, unlike coalesce[^6].

`coalesce`, left at its default, does not shuffle at all: it's a narrow transformation where each output partition is simply the union of a fixed set of parent partitions decided at plan time, not routed by data values, so the stage's task count just drops to the coalesced number[^5].

Neither `repartition` nor `coalesce` leaves behind a "known partitioner" the way `partitionBy` does[^5]. That distinction is what Spark's join planner checks before it will skip a shuffle: it only does so when both sides already carry partitioner objects it can prove equal: matching partition counts for a `HashPartitioner`, matching range bounds for a `RangePartitioner`[^5]. Its default shuffle hash join path makes the same point from the other side: it partitions the second dataset using the same partitioner as the first specifically so matching keys land together, which only lets a later shuffle be skipped when a shared, recognized partitioner is already in place beforehand[^5].

There's also a hard ceiling on shuffle output, though it isn't something to design around: Spark's sort-based shuffle manager caps output partitions in serialized mode at `PackedRecordPointer.MAXIMUM_PARTITION_ID + 1`, roughly 16.8 million. The source code itself calls this "an extreme defensive programming measure," since no real shuffle comes remotely close to it[^7].

## Spotting a bad layout

That layout choice shows up as overhead in both directions once it's wrong: partitions that are too small flood the cluster with per-task scheduling overhead, while partitions that are too large create memory pressure and straggler tasks[^1]. Learning Spark 2nd Edition frames the healthy target from the parallelism side rather than an absolute number: at least as many partitions as there are cores across the executors, so no core sits idle; more partitions than cores is fine as long as it doesn't drift into the small-partition overhead regime above[^3].

A heavy filter is an easy-to-miss cause of imbalance: Spark doesn't shrink partition count when rows are filtered out, so 2,000 partitions holding 5% of the original rows just become 2,000 mostly-empty partitions[^1].

To size shuffle partitions from a job's actual behavior rather than a guess, Cloudera's tuning guide takes a stage that already ran, computes the ratio between its Shuffle Spill (Memory) and Shuffle Spill (Disk) metrics, and multiplies total shuffle write by that ratio to estimate in-memory shuffle size, then rounds the resulting partition count up rather than down[^8].

[Skew](#bottleneck-skew) specifically has documented, numeric detection thresholds under [Adaptive Query Execution](#aqe): a partition counts as skewed if it's larger than `spark.sql.adaptive.skewJoin.skewedPartitionFactor` (default 5.0) times the median partition size, and also larger than `spark.sql.adaptive.skewJoin.skewedPartitionThresholdInBytes` (default 256 MB)[^2][^9].

On the input side, `spark.sql.files.maxPartitionBytes` (defaulting to 128 MB) governs the target chunk size when Spark splits splittable file-based sources (CSV, JSON, line-delimited text) into input partitions, based on file size[^1].

## Where a bad layout costs you

Getting the partition count wrong costs more than the immediate slowdown suggests. Cloudera's tuning guide argues it's safer to over-provision partitions than to under-provision them, because Spark, unlike MapReduce, has low per-task startup overhead: "when in doubt, it's almost always better to err on the side of a larger number of tasks"[^8].

Getting `coalesce` wrong costs more than the coalesce step itself: because it's narrow, it forces the *entire* upstream stage to run at the reduced parallelism, not just the final step[^5]. Pushed too far (`coalesce(1)`), it kills parallelism outright, because coalesce doesn't rebalance data, it just stacks existing partitions together, so partitions that were uneven going in are still uneven coming out[^1].

Once a shuffle stage has run, its output file count is locked in: you can't change it after the fact without inserting a stage barrier, such as writing to temporary storage or calling `localCheckpoint()`, between the shuffle and the write[^10].

Join alignment has its own gotcha: calling `repartition(n, col)` with the same column and count on two separate DataFrames produces data that's plausibly laid out the same way, but it doesn't leave a trackable partitioner object behind. The planner has no recorded partitioner to compare, so it has no basis for treating the two sides as co-partitioned and skipping the shuffle at join time, even though the call sites look identical[^5].

## Fixing the layout

Fixing those costs starts with accepting there's no formula to look up. There's no single formula for the right `spark.sql.shuffle.partitions` value: it depends on data set size, core count, and executor memory, and comes down to trial and error[^3]. As a starting point, Learning Spark notes the default of 200 is usually too high for small or streaming workloads, where it should be pulled down toward the executor core count[^3]. With AQE coalescing on, the number you set is the starting count and AQE sets the final count; see [Partition count under AQE](#aqe).[^9]

For the repartition-vs-coalesce decision itself: reach for `coalesce` first whenever you're only reducing partition count, since it merges partitions already on the same node without a shuffle[^6]. Reach for `repartition` when you actually need the shuffle: increasing partition count, fixing a lopsided distribution, or preparing a DataFrame ahead of a join or a `cache()` call, where even parallelism is worth more than the shuffle cost[^6]. High Performance Spark reduces this to a readability rule: use `repartition` when you want a shuffle, `coalesce` when you don't, rather than leaning on coalesce's shuffle toggle to blur the line[^5]. There is a middle option, `coalesce(n, shuffle=True)`, which behaves more like repartition, paying for a shuffle but getting real rebalancing on the way down[^1]. `coalesce()` itself belongs at the tail of a pipeline, right before a write, purely to cut down [output file count](#bottleneck-small-files)[^1]; after a heavy filter has left partitions mostly empty, following up with `repartition(100)` (or similar) buys back real parallelism[^1]. At the SQL layer, both directions have dedicated hints for controlling output partitioning directly: `/*+ REPARTITION(n) */`, `/*+ REPARTITION(cols) */`, `/*+ REPARTITION_BY_RANGE(cols) */`, and `/*+ COALESCE(n) */`[^9].

<img class="light-only" src="diagrams/repartition-vs-coalesce.svg" alt="A decision flowchart for choosing repartition versus coalesce based on whether a shuffle and a rebalance are needed.">
<img class="dark-only" src="diagrams/repartition-vs-coalesce.dark.svg" alt="A decision flowchart for choosing repartition versus coalesce based on whether a shuffle and a rebalance are needed.">

Separate from the DataFrame `.coalesce()` call, Adaptive Query Execution has its own runtime coalescing behavior: `spark.sql.adaptive.coalescePartitions.enabled` (default true) merges small, contiguous post-shuffle partitions toward a target size at runtime, correcting over-partitioning without a manual `.coalesce()` call[^9][^1]. The target it merges toward depends on `parallelismFirst`; see [Partition count under AQE](#aqe).[^9]

For skewed joins specifically, salting (adding a prefix to skewed keys so the same key is treated as several different keys, then adjusting the data distribution accordingly) was one of three manual approaches used before adaptive execution existed, alongside raising `spark.sql.shuffle.partitions` and raising the broadcast hash join threshold to push a sort-merge join toward a broadcast hash join instead. All three carry "lots of limitations" and require manual processing, which is exactly the gap AQE's skew-join optimization was built to close[^11]. Raising the shuffle partition count fixes partition skew, where keys are spread evenly, but not key skew: one hot key still hashes to one partition[^17]. See [Task Skew](#bottleneck-skew) for the fixes.

> **Managed platforms:** On Databricks, a `/*+ SKEW(...) */` hint names the skewed relation and column(s), and optionally the specific skewed key values, letting the planner target just those keys directly instead of relying on automatic detection.[^12]

For the join-alignment gotcha above, the mechanism that does reliably guarantee a shuffle can be skipped is storage-partitioned joins: both tables are physically bucketed identically at the catalog level, for example [Iceberg](#table-formats) tables created with matching `PARTITIONED BY (bucket(...))` clauses. When Spark recognizes both sides report the same partitioning through `SupportsReportPartitioning`, it can drop the Exchange (shuffle) node entirely, or shuffle only one side. A plain DataFrame-level `repartition(col)` doesn't offer that guarantee, because it isn't backed by catalog-level partitioning metadata[^9][^2].

## Reading a database table in parallel

A stage that reads a database table in one task is a common, fixable cause of low parallelism. By default a JDBC read scans the whole source table through a single `SELECT` in a single task[^13]. Parallel reads split that one `SELECT` into several queries, each with its own `WHERE` predicate[^13], and Spark offers two ways to define the split.

**Range partitioning.** Set `partitionColumn`, `lowerBound`, `upperBound`, and `numPartitions` as a group: they tell Spark how to partition the table across workers[^14]. `partitionColumn` must be a numeric, date, or timestamp column[^14]. The two bounds only set the partition stride. They don't filter anything, so every row in the table is still read and returned[^14]. `numPartitions` is the maximum number of read partitions and also the maximum number of concurrent JDBC connections[^14]. In PySpark's `DataFrameReader.jdbc()`, the `column` argument is an alias for `partitionColumn`, and passing it requires `lowerBound`, `upperBound`, and `numPartitions`[^15].

**Choosing the column and bounds.** Databricks' reference example picks a partition column with a uniformly distributed range of values and sets `lowerBound` and `upperBound` to the lowest and highest values to pull data for with it[^16]. Even then the bounds set only the stride, and rows outside them are still read[^14]. Prefer a column the source database has an index on, which speeds up each partition's query[^16].

```python
df = (spark.read.format("jdbc")
      .option("url", "<jdbc-url>")
      .option("dbtable", "<table-name>")
      .option("partitionColumn", "<indexed-numeric-date-or-timestamp-column>")
      .option("lowerBound", "<min of partition column>")
      .option("upperBound", "<max of partition column>")
      .option("numPartitions", 8)
      .option("fetchsize", "<rows per round trip>")
      .load())
```

**The `predicates` alternative.** `DataFrameReader.jdbc()` also accepts `predicates`, a list of expressions suitable for a `WHERE` clause, each defining one partition of the DataFrame, so you pick the ranges yourself[^15]. The read is parallel if either `column` or `predicates` is given; when both are, `column` wins[^15].

**Fetch size.** `fetchsize` controls how many rows the driver fetches per round trip. Spark's default is `0`, and raising it helps on drivers with a low default, such as Oracle's 10 rows[^14].

**Don't overload the source database.** Because `numPartitions` caps concurrent connections[^14], every extra partition is another simultaneous query against the database. Databricks warns that too many simultaneous queries can overwhelm the remote database, especially an application database, and advises caution above 50[^16]; its reference example uses 8 partitions for an eight-core cluster[^16]. The PySpark docs warn that too many parallel partitions on a large cluster might crash the external database[^15]. If the read can't safely go wider, AWS recommends a `repartition()` right after the initial load, at two or three times the available cores as a rule of thumb[^13].

> **Managed platforms:** AWS Glue connectors have their own split knobs. Glue DynamicFrames split JDBC reads with `hashfield` (or `hashexpression`) and `hashpartitions`, DynamoDB reads get their partition count from `dynamodb.splits`, and a Kinesis Data Streams read gets one partition per shard.[^13]

## Sources

[^1]: [Spark Partitions](https://luminousmen.com/post/spark-partitions)
[^2]: [Configuration — Spark](https://spark.apache.org/docs/latest/configuration.html)
[^3]: *Learning Spark, 2nd Edition*, Damji, Wenig, Das & Lee, ch. 7
[^4]: [RDD.scala](https://raw.githubusercontent.com/apache/spark/v3.5.0/core/src/main/scala/org/apache/spark/rdd/RDD.scala)
[^5]: *High Performance Spark, 2nd Edition*, Karau, Polak & Warren, ch. 8
[^6]: *Spark: The Definitive Guide*, Chambers & Zaharia, ch. 19
[^7]: [SortShuffleManager.scala](https://raw.githubusercontent.com/apache/spark/v3.5.0/core/src/main/scala/org/apache/spark/shuffle/sort/SortShuffleManager.scala)
[^8]: [How to Tune Your Apache Spark Jobs (Part 2)](https://blog.cloudera.com/how-to-tune-your-apache-spark-jobs-part-2/)
[^9]: [Performance Tuning — Spark SQL, DataFrames and Datasets Guide](https://spark.apache.org/docs/latest/sql-performance-tuning.html)
[^10]: [Spark Tips: Partition Tuning](https://luminousmen.com/post/spark-tips-partition-tuning)
[^11]: [SPARK-29544 — Optimize skewed join at runtime](https://issues.apache.org/jira/browse/SPARK-29544)
[^12]: [Skew Join (legacy)](https://docs.databricks.com/aws/en/archive/legacy/skew-join)
[^13]: [Parallelize tasks (AWS Prescriptive Guidance: Tuning AWS Glue for Apache Spark)](https://docs.aws.amazon.com/prescriptive-guidance/latest/tuning-aws-glue-for-apache-spark/parallelize-tasks.html)
[^14]: [JDBC To Other Databases (Spark SQL, DataFrames and Datasets Guide)](https://spark.apache.org/docs/latest/sql-data-sources-jdbc.html)
[^15]: [pyspark.sql.DataFrameReader.jdbc (PySpark API reference)](https://spark.apache.org/docs/latest/api/python/reference/pyspark.sql/api/pyspark.sql.DataFrameReader.jdbc.html)
[^16]: [Query databases using JDBC (Databricks)](https://docs.databricks.com/aws/en/connect/external-systems/jdbc)
[^17]: [Data skew in Apache Spark: how to see it, and nine ways to fix it](https://rangareddy.github.io/ApacheSparkDataSkew/)
