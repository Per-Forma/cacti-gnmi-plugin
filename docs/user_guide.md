# gNMI Plugin — User Guide

This guide covers day-to-day use of the gNMI Telemetry plugin: managing devices,
defining subscriptions and metrics, creating graphs, and reading the status
dashboard. For first-time setup, see [install.md](install.md).

---

## 1. Concepts

The plugin layers a few concepts on top of Cacti's normal device model:

- **Device** — a Cacti host with gNMI configured (telemetry may be enabled or
  paused). Connection settings live in the device edit form and are stored in
  `plugin_gnmi_devices`. Each **enabled** device gets one long-running daemon;
  pausing stops collection but keeps the row and settings.
- **Subscription** — a gNMI path the daemon streams, scoped to one **instance**
  (e.g. a single interface). A device can have many subscriptions.
- **Metric** — a single counter/gauge leaf within a subscription (e.g.
  `in-octets`). Each metric maps to a Cacti field name and can auto-create a
  data source and graph.
- **Daemon** — the per-device Python process that holds the gNMI subscription,
  samples every 5 s, and writes JSON storage every collection interval.

Data flow: **device → daemon → JSON storage → poller bridge → RRD → graph.**
See [architecture.md](architecture.md) for the full pipeline.

---

## 2. Managing devices

gNMI is configured in Cacti's native device form — **Console → Configuration →
Devices → (create/edit a device)**.

1. Check **Enable gNMI Telemetry** to reveal the gNMI fields.
2. Connection settings:

   | Field | Meaning |
   |-------|---------|
   | Hostname/IP | gNMI target address (often the same as the SNMP host). |
   | Port | gNMI port (commonly `9339`; vendor-dependent). |
   | Username / Password | gNMI credentials. Stored in plaintext — see [security.md](security.md). |
   | Collection Interval | Seconds between JSON writes (5–300; `10` recommended). |
   | Encoding | Wire encoding. The plugin uses `JSON_IETF`. |

3. TLS / Advanced (collapsible): enable TLS, point to CA / client cert / client
   key paths, set a TLS name override, select an explicit cipher policy, or
   skip verification. Legacy TLS compatibility is vendor-neutral and should be
   used only when a target cannot negotiate gRPC defaults. Covered in
   [security.md](security.md).
4. **Save.**

**What happens on save:**
- A new/updated row is written to `plugin_gnmi_devices` (linked to the Cacti
  host via `host_id`).
- If connection-affecting fields changed, the daemon is **restarted**
  automatically (hot reload — no manual action needed).
- If you uncheck **Enable gNMI Telemetry** and save, the collector stops, the device
  is marked disabled (`enabled = 0`), and your saved connection settings and
  subscriptions remain. Check the box again and save to resume collection on a
  later poller cycle when an enabled subscription and metric exist. If the disable
  cannot be saved, the page reports that existing collection is unchanged. If
  the disable is saved but the collector cannot be stopped immediately, the page
  reports that the next poller cycle will stop the leftover collector.

The device remains listed on **Console → Plugins → gNMI Telemetry** with
**Health** showing **Paused** (blue badge). **Daemon** still reports `stopped` or
`running`; `running` means a leftover collector has not been stopped yet. Health
stays **Paused** either way. **Details** works as usual. **Restart** is not shown
until you check **Enable gNMI Telemetry** and save again.

> The daemon only starts once the device has at least one **enabled subscription
> with at least one metric**. A device with no subscriptions is saved but idle.

---

## 3. Managing subscriptions

The subscription manager is embedded in the device edit form, below the
connection settings.

### Add a subscription

1. Click **Add Subscription**.
2. Fill in:
   - **Subscription Path** — the gNMI path to stream. Must contain at least one
     `/`. Example (OpenConfig):
     `openconfig-interfaces:interfaces/interface[name=Ethernet1]/state/counters`
   - **Instance Identifier** — a short, unique label for the streamed instance
     (e.g. `Ethernet1`, `ettp-40`). This identifies the queued source
     and the JSON storage, so it **must be unique per subscription on a device**.
   - **Auto-create data sources** (optional) — when set, the poller creates a
     Cacti data source for each metric automatically.
   - **Auto-create graphs** (optional) — when set, the poller also creates a
     graph per metric family: exact in/out graphs for traffic and packet
     counters, grouped integrity graphs for error/drop counters, and
     passthrough graphs for unsupported metric shapes.
3. Save the subscription.

### Add metrics to a subscription

For each leaf you want to collect, add a metric:
- **Metric Name** — the gNMI leaf name as it appears on the wire (e.g.
  `in-octets`, `out-octets`, `in-errors`).
- **Cacti Field Name** — auto-derived (lowercased, hyphens → underscores,
  truncated to 19 chars). You can override it; keep it unique within the
  subscription.
- **RRD Type** — `COUNTER` for monotonically increasing counters (octets,
  packets, errors), `GAUGE` for instantaneous values (utilization, temperature).

See the [subscription examples](https://github.com/Per-Forma/cacti-gnmi-plugin/tree/main/examples)
for ready-to-paste path + metric sets for Arista,
Cisco, Juniper, and Ciena.

### Edit / disable / delete

Each subscription and metric row has edit/toggle/delete controls. Disabling a
subscription stops its metrics from being collected without deleting the
definition. Changing subscriptions triggers a daemon config reload on the next
poller cycle.

---

## 4. Creating graphs

There are two ways to get graphs:

**A. Automatic** — set **Auto-create graphs** on the subscription. On the next
poller cycle the plugin creates:
- A **paired traffic graph** for matching inbound/outbound octet or byte
  counters. Traffic graphs convert bytes to bits via the bundled CDEF.
- A **paired packet graph** for matching inbound/outbound packet families such
  as `in-broadcast-pkts` and `out-broadcast-pkts`.
- An **integrity packets/events graph** for error/drop counters that are packet
  or event counts, such as `in-undersize-pkts`, `in-dropped-pkts`, and
  `out-errors`.
- An **integrity octets graph** for error/drop counters measured in octets or
  bytes, such as `in-jabber-octets` and `out-discards-octets`.
- A **single-DS passthrough graph** for metrics that do not match a supported
  auto-grouping rule.

Traffic and normal packet metrics wait for their opposite-direction partner DS
before the graph is created. Integrity graphs are created as soon as the first
eligible metric has a data source; later matching metrics are attached to the
same graph.

**B. Manual per-metric** — in the subscription metric table, use the
**Create Graph** / **View Graph** button on a metric row to create or open its
graph on demand.

### ⚠️ Graphs are not added to a graph tree automatically

A created graph exists at `graph.php?local_graph_id=X` and is reachable via
**Console → Management → Graphs**, but it is **not** placed on any graph tree.
To see it in the normal tree view:

1. **Console → Management → Graph Trees** → open or create a tree.
2. Add the gNMI graph(s) to the tree.

This is by design — the plugin does not assume where in your tree hierarchy the
graphs belong.

---

## 5. The Status Dashboard

**Console → Plugins → gNMI Telemetry** opens the dashboard. Each dashboard
retains its own View gNMI realm. Rows, hidden Details, errors, and events include
only devices the current user may view under Cacti's effective device/graph
policies, enabled-group grants, and hide-disabled preference. A gNMI configuration
(telemetry enabled or paused) on a hidden disabled or deleted Cacti host is
unavailable here.
An empty result says **No accessible gNMI devices are currently enabled.**

It shows, per accessible device:

- **Health** — `healthy` / `warning` / `critical` / `unknown` / `paused`. The
  first four reflect daemon state and data freshness when collection is enabled.
  **`paused`** means collection is off (`Enable gNMI Telemetry` unchecked) but
  the saved connection settings and subscriptions remain; it is not derived from
  daemon state, data age, or last poll status.
- **Daemon** — running/stopped, PID, uptime, memory usage.
- **Data freshness** — age of the latest valid measurement. The collector
  also reports its own liveness during quiet periods.
- **Queue details** — measured cadence, effective graph step, heartbeat,
  backlog, confirmed timestamps, and capacity. See [queue operations](queue.md).
- **Last poll status / error** — surfaced from the device record.
- **Orphan widget** — installation-wide orphan status, visible only to users
  with Cacti's **Users/Groups** permission. Manual cleanup additionally requires
  **Manage gNMI Daemons**. Automatic poller cleanup continues installation-wide.

The page auto-refreshes and supports drill-down into per-device detail and the
event audit trail (`plugin_gnmi_events`), which logs daemon lifecycle and config
changes.

To grant explicit restart access, open **Console → Configuration → Users** (or
**User Groups**), edit the operator's effective permissions, and select
**Manage gNMI Daemons**. Keep the appropriate View gNMI page realms; the device
form's restart also needs **gNMI AJAX Handler**. Restart requires an enabled
gNMI target that the operator can view. General device-management permission
alone does not grant Restart, including for existing administrators. The
dedicated daemon realm keeps its existing default of no automatic grant.

Global cleanup and dashboard dependency recovery require both **Users/Groups**
and **Manage gNMI Daemons**. Dependency checks for other viewers only diagnose
missing packages; they do not create a venv or install packages. Protected code
or venv directories require administrator shell repair using the banner's
commands. Realm grants do not change filesystem permissions. Dashboard health
reads preserve stale PID files for trusted lifecycle cleanup.

---

## 6. Common tasks

| Task | Where |
|------|-------|
| Add a gNMI device | Device edit form → Enable gNMI Telemetry |
| Pause collection (keep settings) | Device edit form → uncheck **Enable gNMI Telemetry** → Save — dashboard shows **Paused** |
| Change credentials / port | Device edit form → Save (daemon auto-restarts) |
| Add/remove a metric | Device edit form → Subscription metric table |
| Create a graph now | Metric row → **Create Graph** |
| Put a graph on a tree | Management → Graph Trees (manual) |
| Check device health | Plugins → gNMI Telemetry (dashboard) |
| Restart a daemon | Plugins → gNMI Telemetry → device row → **Restart** |
| Inspect delivery | gNMI Status → Details → Persistent telemetry queue |

---

## 7. Troubleshooting quick reference

| Symptom | Likely cause | First check |
|---------|--------------|-------------|
| Daemon won't start | No enabled subscription with metrics | Add a subscription + metric |
| Dashboard shows `critical`/stale | Connection or auth failure | Daemon log: `plugins/gnmi/runtime/logs/device_<id>.log` (follow with `tail -F`; at most 30 MiB per device, including `.log.1`–`.log.5`) |
| Graph empty / NaN | Wrong RRD type, or metric name mismatch | Check source qualification, heartbeat and pending counts |
| "Unsaved Changes Detected" on device form | (Resolved) modal sub-forms now detached from host form | Re-deploy latest plugin |
| Banner about missing deps | venv/system packages missing | `SELECT * FROM settings WHERE name LIKE 'gnmi_req_%'` |

To inspect a file, use `rrdtool info` and `rrdtool fetch` in read-only mode.
Never send an independent update to a gNMI-managed file.

For the full diagnostic playbook see [troubleshooting.md](troubleshooting.md).

---

## Related documentation

- [install.md](install.md) — installation and first-device setup
- [security.md](security.md) — credentials, TLS/mTLS, hardening
- [Subscription examples](https://github.com/Per-Forma/cacti-gnmi-plugin/tree/main/examples) — per-vendor subscription/metric templates
- [troubleshooting.md](troubleshooting.md) — detailed diagnostics
- [architecture.md](architecture.md) — data-flow internals
