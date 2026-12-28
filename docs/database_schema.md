# Database schema

The gNMI plugin stores connection settings, subscriptions, metrics, and event
history in four plugin-owned tables. Cacti continues to own the data sources,
RRD definitions, graphs, profiles, and settings that the plugin provisions.

The authoritative installation SQL is in
[`setup.php`](https://github.com/Per-Forma/cacti-gnmi-plugin/blob/main/setup.php).
This document describes the schema produced by a clean installation of the
current public beta.

## Fresh-install policy

The public beta does not migrate private or development schemas. Installation
stops before making changes when it finds either of the retired
`plugin_gnmi_device_metrics` or `plugin_gnmi_device_settings` tables, or a
`plugin_gnmi_metrics` table without the current `subscription_id` column.

Back up and remove the earlier plugin installation before retrying. The guard
does not drop or rewrite legacy tables.

## Relationships

```text
Cacti host
    |
    +-- plugin_gnmi_devices
            |
            +-- plugin_gnmi_subscriptions
            |       |
            |       +-- plugin_gnmi_metrics
            |
            +-- plugin_gnmi_events
```

Deleting a Cacti host cascades through its plugin device, subscriptions,
metrics, and events. Deleting a subscription removes its metrics. Plugin
uninstall drops child tables before parent tables.

## `plugin_gnmi_devices`

One row stores the gNMI connection and daemon state for one Cacti host.
`host_id` is unique, so a Cacti host can have at most one gNMI device record.

| Column | Type/default | Purpose |
| --- | --- | --- |
| `id` | unsigned integer, auto-increment | Plugin device and daemon identifier |
| `host_id` | unsigned integer, required and unique | Foreign key to Cacti `host.id` |
| `enabled` | boolean, `TRUE` | Enables collection for the device |
| `hostname` | varchar(255), required | gNMI target hostname or address |
| `hostname_source` | `device` or `custom`, default `device` | Tracks whether the target follows the Cacti hostname |
| `port` | unsigned integer, `9339` | gNMI TCP port |
| `username`, `password` | varchar/text | Plaintext gNMI credentials; see [Security](security.md) |
| `use_tls` | boolean, `TRUE` | Enables TLS |
| `compatibility_mode` | `standard` or `ciena_saos10`, default `standard` | Selects standard behavior or the explicit Ciena shim |
| `ca_cert_path`, `client_key_path`, `client_cert_path` | nullable varchar(255) | TLS and mTLS material beneath the protected certificate directory |
| `tls_override` | nullable varchar(255) | TLS server-name override |
| `skip_verify` | boolean, `FALSE` | Disables certificate verification when explicitly selected |
| `tls_cipher_policy` | `default` or `legacy_compatibility`, default `default` | Selects gRPC defaults or the explicit vendor-neutral legacy TLS allowance |
| `collection_interval` | unsigned integer, `10` | Requested daemon collection interval in seconds |
| `graph_step` | unsigned integer, `0` | Inherit or override the default step |
| `timestamp_mode` | enum, `device` | Device or receipt time |
| `queue_bytes` | unsigned bigint | Reserved local allocation |
| `encoding` | varchar(50), `JSON_IETF` | gNMI wire encoding |
| `last_poll_time` | nullable timestamp | Most recent successful poll time |
| `last_poll_status` | varchar(50), `never` | Current poll status |
| `last_error_message` | nullable text | Most recent poll error |
| `created_on`, `modified_on` | timestamps | Creation and last-modification times |

Indexes cover the primary key, unique `host_id`, `enabled`, and `created_on`.
The `host_id` foreign key uses `ON DELETE CASCADE`.

## `plugin_gnmi_subscriptions`

Each row defines one subscription path and instance identifier for a plugin
device.

| Column | Type/default | Purpose |
| --- | --- | --- |
| `id` | unsigned integer, auto-increment | Subscription identifier |
| `device_id` | unsigned integer, required | Foreign key to `plugin_gnmi_devices.id` |
| `subscription_path` | text, required | Path sent in the gNMI subscription |
| `graph_profile_id` | unsigned integer, `0` | Profile pinned on first source creation |
| `instance_identifier` | varchar(100), required | Unique subscription label chosen by the operator |
| `enabled` | boolean, `TRUE` | Enables the subscription |
| `discovery_mode` | `manual`, `discovered`, or `template`; default `manual` | Records how the definition was created |
| `auto_create_datasources` | boolean, `TRUE` | Provisions Cacti data sources for metrics |
| `auto_create_graphs` | boolean, `TRUE` | Provisions compatible graph instances |
| `last_discovery_time` | nullable timestamp | Most recent discovery time |
| `discovery_status` | nullable `pending`, `success`, or `failed` | Most recent discovery result |
| `notes` | nullable text | Operator notes |
| `created_on`, `modified_on` | timestamps | Creation and last-modification times |

Indexes cover the primary key, `device_id`, `enabled`, and `discovery_mode`.
The `device_id` foreign key uses `ON DELETE CASCADE`.

## `plugin_gnmi_metrics`

Each row defines one gNMI leaf collected by a subscription and its Cacti/RRD
mapping.

| Column | Type/default | Purpose |
| --- | --- | --- |
| `id` | unsigned integer, auto-increment | Metric identifier |
| `subscription_id` | unsigned integer, required | Foreign key to `plugin_gnmi_subscriptions.id` |
| `metric_name` | varchar(255), required | Metric name received from the target |
| `cacti_field_name` | varchar(19), required | Sanitized Cacti/RRD field name |
| `rrd_type` | `COUNTER`, `GAUGE`, `DERIVE`, or `ABSOLUTE`; default `COUNTER` | RRD data-source type |
| `rrd_heartbeat` | unsigned integer, `15` | Expected sample gap with jitter margin |
| `heartbeat_explicit` | boolean | User selected a fixed heartbeat |
| `approved_generation`, `approved_step`, `approved_interval` | binding digest and integers | Slow-source approval scope |
| `approved_by`, `approved_at` | user ID and UTC time | Last operator acknowledgement |
| `rrd_min`, `rrd_max` | varchar(20), `0` and `U` | RRD bounds |
| `enabled` | boolean, `TRUE` | Enables collection |
| `discovered` | boolean, `FALSE` | Records automatic discovery |
| `datasource_created` | boolean, `FALSE` | Tracks Cacti data-source provisioning |
| `metric_group` | `traffic`, `packets`, `errors`, `discards`, or `generic` | Automatic graph classification |
| `metric_direction` | `inbound`, `outbound`, or `none` | Automatic graph direction |
| `metric_graph_key` | nullable varchar(128) | Deterministic graph-family key |
| `graph_created` | boolean, `FALSE` | Tracks graph provisioning |
| `local_data_id` | nullable unsigned integer | Cacti `data_local.id` once provisioned |
| `graph_local_id` | nullable unsigned integer | Cacti `graph_local.id` once provisioned |
| `created_on`, `modified_on` | timestamps | Creation and last-modification times |

The pair `(subscription_id, metric_name)` is unique. Indexes support enabled
and provisioning queries plus graph grouping. The `subscription_id` foreign key
uses `ON DELETE CASCADE`.

See [Metric classification and graph grouping](metric_groups.md) for the rules
that populate the classification columns.

## `plugin_gnmi_events`

The event table records device configuration changes, daemon lifecycle events,
errors, and orphan cleanup.

| Column | Type/default | Purpose |
| --- | --- | --- |
| `id` | unsigned integer, auto-increment | Event identifier |
| `device_id` | unsigned integer, required | Foreign key to `plugin_gnmi_devices.id` |
| `event_type` | varchar(50), required | Event category |
| `event_data` | nullable JSON | Structured event details |
| `created_at` | timestamp, current time | Event time |

Indexes cover `device_id`, `event_type`, and `created_at`. The device foreign
key uses `ON DELETE CASCADE`.

## Cacti-owned resources

The plugin provisions related objects through Cacti APIs and tables rather than
duplicating them in plugin-owned schema:

- a `gNMI - 10 Second Collection` data-source profile, consolidation-function
  links, and RRA definitions;
- the passthrough data input and data-source template;
- traffic, packet, integrity, and passthrough graph templates;
- local data-source and graph rows referenced by metric `local_data_id` and
  `graph_local_id`; and
- `gnmi_*` settings that cache provisioned object identifiers and dependency
  status.

The default profile stores one day at ten-second resolution. Each subscription
pins the selected profile when its first data source is created. Owned profile
IDs and hashes are kept in settings. See [queue configuration](queue.md).

## Data flow

The local collector persists ordered measurements in a per-device SQLite
database. JSON contains health information. Cacti supplies the authorized
bindings and graph metadata. The poller invokes a local Python worker for
`rrdtool update` and verified confirmation. See [Architecture](architecture.md).
