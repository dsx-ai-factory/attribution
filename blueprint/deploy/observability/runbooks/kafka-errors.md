# Alert: AttributionKafkaErrors

**Severity: ticket**

Source: Prometheus metrics.

## What the alert means

In the tier's window, the Kafka consumer of an installation saw poll errors
or offset commit errors on a topic. A poll error is an error that a poll
returned, other than the end of a partition. A commit error is an offset
commit that failed or whose outcome is uncertain.

What the alert does not mean:

- It does not mean that records are lost. A failed commit leaves the offset
  where it was, and a restarted consumer replays the records after it.
- A transient error that the client retried successfully still raises it.

## Parameters

| Parameter | Value |
| --- | --- |
| Source | Prometheus |
| Expression | `sum by (consumer_group, topic) (increase({__name__=~"attribution_kafka_consumer_(errors\|commit_errors)_total", consumer_group="<group>"}[<window>])) > 0`: poll and commit errors together. |
| Window | The tier's window: 30 minutes (`M5`, `M4`), 1 hour (`M3`), 3 hours (`M2`, `M1`), 3 days (`M0`). |
| Evaluation interval (tier) | 1 minute for `M5`, 5 minutes otherwise. |
| Pending (`for`) | 2 minutes (`M5`), 10 minutes (`M4`), 15 minutes (`M3`), 20 minutes (`M2`, `M1`, `M0`). |
| Labels | `severity="ticket"`, `installation`, `owner`, `consumer_group`, `topic`. |
| Deduplication key | `attribution:<consumer_group>:<topic>:kafka-errors` |
| Expectation fields | `kafka.consumer_group`, `tier`, `maintenance`, `retired`. |

## Steps

1. Read each error counter by its type. For a poll error, `error_type` is the
   Kafka error name, such as `_TRANSPORT`; for a commit error, it is the
   exception class name:

   ```promql
   sum by (topic, error_type) (increase(attribution_kafka_consumer_errors_total{consumer_group="<group>"}[1h]))
   sum by (topic, partition, error_type) (increase(attribution_kafka_consumer_commit_errors_total{consumer_group="<group>"}[1h]))
   ```

2. Act on the error:
   - Transport, timeout or broker-unavailable errors: the consumer cannot
     reach the broker. Check the network path and the broker's state.
   - Authentication or authorization errors: the credentials or access
     control lists of the consumer changed.
   - Commit errors during rebalances: the consumer lost its partitions.
     Check `attribution_kafka_consumer_rebalances_total` by `change`.

3. Check the effect: commit errors stop commits, so lag grows. Follow
   [kafka-lag-high](kafka-lag-high.md) if it also fires.

4. Fix what is in the consumer's configuration, such as the broker list or
   credentials, and restart it through its normal deployment.

5. Escalate to the Kafka administrator for broker, network or access control
   problems, with the group, topic, error types and time range.

## Confirm recovery

Both counters stop increasing. The alert resolves when the last error leaves
the tier's window.

## Maintenance and retired installations

During a maintenance window, the rule excludes itself with
`unless on() attribution:maintenance{installation="<installation>"}`, which
covers a planned broker restart. No rule is rendered for a retired
installation.
