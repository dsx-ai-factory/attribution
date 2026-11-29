# Alert: AttributionWatchdog

**Severity: heartbeat**

Source: Prometheus rules.

## What the alert means

The watchdog fires all the time. It proves that Prometheus evaluates rules
and that Alertmanager delivers notifications. The reference Alertmanager
configuration routes it to the `heartbeat` receiver every 5 minutes. Point
that receiver at a dead man's switch: an external service that pages when the
heartbeats stop.

When the heartbeats stop, the alert path itself is down: Prometheus stopped,
its rules stopped evaluating, Alertmanager stopped, or the network between
them and the receiver failed. No other alert can report these.

What the alert does not mean:

- A firing watchdog is not a problem. Never route it to people.

## Parameters

| Parameter | Value |
| --- | --- |
| Source | Prometheus |
| Expression | `vector(1)` |
| Window | None. |
| Evaluation interval (tier) | 1 minute, in the global alert group. |
| Pending (`for`) | None. |
| Labels | `severity="heartbeat"`. |
| Deduplication key | `attribution:watchdog` |
| Expectation fields | None. The alert is global. |

## Steps

These steps apply when the dead man's switch reports that heartbeats stopped.

1. Check that Prometheus is up and evaluates rules: open its rules page and
   check the last evaluation time of the `attribution-alerts-global` group.

2. Check that Alertmanager is up and holds the alert:

   ```bash
   amtool --alertmanager.url=http://<alertmanager>:9093 alert query alertname=AttributionWatchdog
   ```

3. Check [notifications-failing](notifications-failing.md) for the `heartbeat`
   receiver, and the network path from Alertmanager to the dead man's switch.

4. Restart the program that stopped through its normal deployment.

5. Escalate to the owner of the monitoring stack. While heartbeats are
   missing, delivery of attribution alerts is unverified. If only the path to
   the dead man's switch failed, other receivers can still deliver; check
   whether recent alerts reached your paging and ticketing receivers before
   you report that no alerts reach anyone.

## Confirm recovery

The dead man's switch receives heartbeats again.

## Maintenance and retired installations

Never silence the watchdog. Pause the dead man's switch instead during
planned work on Prometheus or Alertmanager.
