# Alert: AttributionKafkaLagHigh

**Severity: page**

Source: Prometheus metrics.

## What the alert means

For an installation that reads execution contexts from Kafka, more records
wait for its consumer group on one topic than the installation's `max_lag`.
Lag is the high watermark minus the committed offset, summed over the
partitions that the consumer owns.

The consumer commits only the acknowledged prefix of each partition, so one
record that waits for its acknowledgement holds back every later commit in
its partition, and lag grows behind it.

What the alert does not mean:

- It does not mean that records are lost. Kafka keeps them, and a restarted
  consumer replays every record after the committed offset.
- A consumer that reads quickly can still have high lag if acknowledgements
  are slow; compare with [kafka-unacknowledged-old](kafka-unacknowledged-old.md).
- Only long-lived consumers report lag. A `discover()` run reads to the end of
  its partitions and closes, so it never raises this alert.

## Parameters

| Parameter | Value |
| --- | --- |
| Source | Prometheus |
| Expression | `sum by (consumer_group, topic) (attribution_kafka_consumer_lag{consumer_group="<group>"}) > <max_lag>` |
| Window | None. The rule reads the current gauges. |
| Evaluation interval (tier) | 1 minute for `M5`, 5 minutes otherwise. |
| Pending (`for`) | 2 minutes (`M5`), 10 minutes (`M4`), 15 minutes (`M3`), 20 minutes (`M2`, `M1`, `M0`). |
| Labels | `severity="page"`, `installation`, `owner`, `consumer_group`, `topic`. |
| Deduplication key | `attribution:<consumer_group>:<topic>:kafka-lag-high` |
| Expectation fields | `kafka.consumer_group`, `kafka.max_lag` (default 10,000 records), `tier`, `maintenance`, `retired`. |

## Steps

1. Split the lag by partition and compare it with the fetch position:

   ```promql
   attribution_kafka_consumer_lag{consumer_group="<group>"}
   attribution_kafka_consumer_position_lag{consumer_group="<group>"}
   ```

   - `position_lag` is also high: the consumer does not read fast enough, or
     does not read at all. Go to step 2.
   - `position_lag` is low: the consumer reads, but acknowledgements or
     commits lag. Go to step 3.
   - One partition carries the lag: a single slow record or a stuck partition.

2. Check that the consumer reads and owns its partitions:

   ```promql
   sum by (topic) (rate(attribution_kafka_consumer_consumed_total{consumer_group="<group>"}[5m]))
   sum by (topic, change) (increase(attribution_kafka_consumer_rebalances_total{consumer_group="<group>"}[1h]))
   ```

   No consumption or frequent rebalances point to a consumer that restarts or
   cannot keep its partitions. Read the consumer's logs.

3. Check acknowledgements and commits:

   ```promql
   max by (topic, partition) (attribution_kafka_consumer_oldest_unacknowledged_age_seconds{consumer_group="<group>"})
   sum by (topic) (increase(attribution_kafka_consumer_commits_total{consumer_group="<group>"}[15m]))
   ```

   An old unacknowledged record: follow
   [kafka-unacknowledged-old](kafka-unacknowledged-old.md). No commits:
   follow [kafka-errors](kafka-errors.md).

4. If the producer rate rose and the consumer keeps up again over time, no
   action is needed. If the normal lag of this installation is above
   `max_lag`, raise `kafka.max_lag` and render the rules again.

5. Escalate to the Kafka administrator when the broker is slow or partitions
   cannot be assigned, with the group, topic, partitions and time range.

## Confirm recovery

`sum by (consumer_group, topic) (attribution_kafka_consumer_lag{consumer_group="<group>"})`
falls below `max_lag`. The alert resolves at the next evaluation.

## Maintenance and retired installations

During a maintenance window, the rule excludes itself with
`unless on() attribution:maintenance{installation="<installation>"}`. A backlog
that built up during the window can raise the alert after it ends. No rule is
rendered for a retired installation.
