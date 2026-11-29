# Alert: AttributionKafkaUnacknowledgedOld

**Severity: page**

Source: Prometheus metrics.

## What the alert means

For an installation that reads execution contexts from Kafka, a record that
the consumer returned has waited longer than `max_unacknowledged_age` without
being acknowledged. The consumer commits only the acknowledged prefix of each
partition, so this record holds back every later commit in its partition.

What the alert does not mean:

- It does not by itself mean that the record is lost. If the consumer
  restarts, Kafka replays it with every later record after the committed
  offset, as long as the topic still retains them. Records older than the
  topic's retention limit (`retention.ms`, `retention.bytes`) are deleted and
  cannot be replayed.
- It does not mean that the consumer stopped reading. Reading can continue
  while commits wait.

## Parameters

| Parameter | Value |
| --- | --- |
| Source | Prometheus |
| Expression | `max by (installation, consumer_group, topic) (attribution_kafka_consumer_oldest_unacknowledged_age_seconds{installation="<installation>", consumer_group="<group>"}) > <max_unacknowledged_age>` |
| Window | None. The rule reads the current gauges. |
| Evaluation interval (tier) | The tier's `interval`. With the default tiers, 1 minute for `M5` and 5 minutes otherwise. |
| Pending (`for`) | `(consecutive_checks - 1) × interval` of the tier. With the default tiers, 2 minutes (`M5`), 10 minutes (`M4`), 15 minutes (`M3`), 20 minutes (`M2`, `M1`, `M0`). A `tiers` entry in the expectations can change these values. |
| Labels | `severity="page"`, `installation`, `owner`, `consumer_group`, `topic`. |
| Deduplication key | `attribution:<consumer_group>:<topic>:kafka-unacknowledged-old` |
| Expectation fields | `kafka.consumer_group`, `kafka.max_unacknowledged_age` (default 15 minutes), `tier`, `maintenance`, `retired`. |

## Steps

1. Find the partition and how many records wait:

   ```promql
   attribution_kafka_consumer_oldest_unacknowledged_age_seconds{installation="<installation>", consumer_group="<group>"}
   attribution_kafka_consumer_unacknowledged{installation="<installation>", consumer_group="<group>"}
   ```

2. Check whether the work behind the record advances. A record is
   acknowledged when the caller finishes it, so a stuck attribution keeps it
   waiting. Follow [stalled](stalled.md) for the configurations of the
   installation, and read the consumer's logs around the time the record was
   returned.

3. Check that acknowledgements happen at all:

   ```promql
   sum by (topic) (increase(attribution_kafka_consumer_acknowledged_total{installation="<installation>", consumer_group="<group>"}[15m]))
   ```

   - No acknowledgements: the caller does not acknowledge records. Check the
     process that consumes the records.
   - Acknowledgements continue on other partitions: one record is slow, such
     as a job whose attribution takes long.

4. If the slow record is expected, such as for long attributions, raise
   `kafka.max_unacknowledged_age` and render the rules again. If the process
   is stuck, restart it through its normal deployment; Kafka replays the
   uncommitted records that it still retains. Check the topic's retention
   first when the record is old.

5. Escalate to the owner of the consumer application when it does not
   acknowledge records, with the group, topic, partition and age.

## Confirm recovery

`attribution_kafka_consumer_oldest_unacknowledged_age_seconds` for the group
falls below the threshold, or reads `0` when nothing waits. The alert resolves
at the next evaluation.

## Maintenance and retired installations

During a maintenance window, the rule excludes itself with
`unless on() attribution:maintenance{installation="<installation>"}`. A record
that still waits when the window ends raises the alert after the pending
period. No rule is rendered for a retired installation.
