# Persistent telemetry queue

This design is for a fresh gNMI installation on one Cacti server. The graph
step controls the spacing of stored points. The sample interval requests a
device cadence. The Cacti poller determines how soon those points appear.
Leave the global Cacti interval alone.

## Before installing

Run `php /path/to/staged/gnmi/scripts/gnmi_queue_preflight.php /path/to/cacti`
under the Cacti service identity before deploying to an empty destination.
Give that identity read access to the staged directory. With Docker, mount
the staging directory read-only and run the same command inside the container.
Repeat from the deployed code before clicking Install. Stop if the preflight
reports a conflict. Preserve the old installation, configuration and RRDs.
A bypassed check may leave a core plugin registration even after the callback
refuses installation. Take consistent backups before testing.

Use a private local filesystem with SQLite WAL, locking and sync support.
Use one account for PHP, poller and Python. Check HTTP denial of the entire
runtime directory, including SQLite, temporary files, JSON and sidecars.
Never place a queue on a remote mount or copy it between installations.
The plugin checks for conflicts at each exact RRD path during provisioning.

## Timing compatibility

Apply this table for a Cacti poller interval of 10, 30, 60 or 300 seconds.
Other intervals hold delivery. Timing eligibility still requires local
ownership, exclusive file access and enough throughput and free disk.

| Observed per metric | 10 s graph | 15 s graph | 30 s graph | 60 s graph |
| --- | --- | --- | --- | --- |
| Under 1 s | Block | Block | Block | Block |
| 1 s | Restricted | Restricted | Restricted | Restricted |
| 5 s | Aggregate | Aggregate | Aggregate | Aggregate |
| 10 s | Native | Aggregate | Aggregate | Aggregate |
| 15 s | Acknowledge | Native | Aggregate | Aggregate |
| 30 s | Acknowledge | Acknowledge | Native | Aggregate |
| 60 s | Acknowledge | Acknowledge | Acknowledge | Native |

Native matches the step. Aggregate replays each measurement and RRDtool aligns
it to graph boundaries, so a short peak can be averaged. Acknowledge means
an installation administrator with daemon management and device access must
accept the measured rate in the device's status details before replay. A
30-second reading on a 10-second graph cannot reveal intervening peaks.
One-second inputs are restricted to lab testing. Subsecond, ambiguous and
unqualified inputs cannot be delivered. Review any conflicts before proceeding.

In **Settings → gNMI**, select a default graph resolution and 6, 12 or 24 hours
of high-resolution history. The defaults are 10 seconds and 24 hours. Each
device can inherit the setting or override it. The first source pins its
subscription's profile, including future partners. Changes never resize
existing files. A 60-second profile always keeps at least 24 hours and shares
the daily archive. A 10-second profile at 24 hours has 8,640 one-step rows
for each of AVERAGE and MAX. A shorter window may rotate before catch-up ends.

Request 5 or 10 seconds in the device form. Use source timestamps unless
the device clock is unreliable, then select receipt time before collecting.
The plugin observes at least 30 gaps per field. Standard heartbeats are 8,
15, 23, 45 and 90 seconds for measured intervals of 5, 10, 15, 30 and 60
seconds respectively. A long interruption may produce UNKNOWN values.
Existing files with incompatible heartbeats require operator review.
The poller never rewrites their schema.

## Sizing and recovery

Choose 1–72 hours of queue coverage, initially six, and a site budget in
MiB, initially 16384. Count actual enabled fields across all interfaces.
For each device reserve 8 MiB plus 320 bytes per field per requested sample
over the coverage period and ten extra minutes. Existing allocations remain
reserved when shortening coverage. This estimate needs verification on your
filesystem. Include disk space for RRDs, sidecars and other services.
For 30 devices with 24 or 48 interfaces and eight fields each, benchmark
5,760 and 11,520 sources. The larger load at 5 seconds needs about 15.5 GiB
of queue allocation. These are sizing examples only. At reservation time
the plugin checks the remaining disk requirements of all devices together
and leaves 16 MiB for recovery. Other processes can still use that space.
The budget caps allocations. It does not preallocate disk space.

The daemon commits a notification to the local queue before it counts as
accepted. It can continue through a Cacti outage under its last binding.
A crash before commit, a missing device reading or a full disk can leave a
gap. Review **gNMI Status → Details** for timestamps, qualification, capacity,
confirmed and pending counts, stale fields and uncertain intervals. A
five-minute poller can leave healthy graphs several minutes behind. At
capacity the collector suspends intake, keeps committed history and continues
to allow delivery. Restore free space and delivery, then verify automatic
recovery. A manual pause remains in force.

The poller serializes delivery, checks the file and commits a batch intent
before writing. It syncs and verifies the new position before retiring rows.
Conflicting readings, a replaced file, an unresolved intent or a different
owner require investigation. Preserve the database, WAL, shared memory files
and RRD together. Never delete files to clear a hold. Resolve pending readings
before deleting bindings or uninstalling. To roll back, disable the plugin,
verify processes have stopped, preserve the runtime and restore consistent
backups on a clone. Avoid installing an earlier build over this one.

Before production use, compare against a known input trace on a clone with
the real interface inventory. Include split notifications, outages, recovery
at twice the sustained input rate, simultaneous restarts, unrelated SNMP
polling and a 72-hour soak. Measure actual coverage, throughput and hook time.
No production capacity or power-loss guarantee has been established.
