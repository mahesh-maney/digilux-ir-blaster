# Controller IoT policy — inventory, draft and rollout plan

**Status:** draft for review by the platform and firmware teams. **Nothing has been
changed in AWS.** Account `986906626244` (dev), `ap-south-1`. Inventory taken
2026-12-06, read-only.

## The problem

Every controller provisioned through the legacy fleet template
`provisionning_template` receives the IoT policy `provisioning_template_policy`:

```json
{ "Effect": "Allow", "Action": "*", "Resource": "*" }
```

It is attached to 152 certificate targets (121 certificates ACTIVE, 39 INACTIVE,
76 things). Any one controller may therefore connect under any client id, publish
to and subscribe on **any other controller's topics**, read the whole fleet's
traffic with `#`, and update other devices' jobs. Several cloud rules derive the
device identity from the topic name (`topic(2)`/`topic(3)`), so they can be fed
spoofed requests:

| Rule | Topic | Identity taken from |
|---|---|---|
| `digilux_entitlement_request` | `controllers/+/entitlement/request` | `topic(2)` |
| `digilux_ota_handshake_request` | `iot/device/+/ota/handshake/request` | `topic(3)` (OTA key delivery) |
| `digilux_ota_device_register`, `digilux_ota_status_ingest` | `iot/device/+/ota/...` | `topic(3)` |
| `Device_response`, `device_automate`, `device_scens` | `iot/device/+/response`, `/scene` | topic |

Extracting one controller's certificate and key (e.g. from ESP32 flash without
flash encryption) is enough to impersonate the fleet. IoT policies govern only
the IoT data plane and credentials provider — this is not AWS-account takeover —
but it breaks device identity, which entitlement and OTA depend on.

The Honeywell template's `digilux-honeywell-provisioning-policy` is also
`Action "*"`, but has no targets today.

The IR service does **not** depend on this fix: its rule passes `principal()` and
the Lambda checks the certificate is attached to the thing in the topic.

## Inventory (what controllers use)

From the 12 IoT rules, all 136 Lambdas' code (searched, not executed), the
provisioning validation Lambda's topic contract and the Jobs registry.

**Device → cloud (publish)**

| Topic | Consumer |
|---|---|
| `iot/device/{thing}/response` | state/automation rules → SQS |
| `iot/device/{thing}/scene` | `device_scens` |
| `iot/device/{thing}/health` | (in provisioning contract) |
| `iot/device/{thing}/ota/register`, `/ota/status`, `/ota/handshake/request` | OTA Lambdas |
| `controllers/{thing}/entitlement/request` | `digilux_entitlement_publisher` |
| `controllers/{thing}/ir/{learn,codes}/request` | IR device Lambda (new) |
| `$aws/things/{thing}/jobs/...` | AWS IoT Jobs (OTA jobs are in use) |

**Cloud → device (subscribe / receive)**

| Topic | Producer |
|---|---|
| `iot/device/{thing}/request` | Alexa, Google Home, state writer |
| `iot/device/{thing}/config/#`, `/ota`, `/group`, `/scene` | provisioning contract, automation |
| `iot/device/{thing}/ota/handshake/response` | `digilux_ota_artifact_key` |
| `controllers/{thing}/entitlement/update` | `digilux_entitlement_publisher` |
| `controllers/keys/update` (shared, retained) | `digilux_key_rotator` |
| `controllers/{thing}/ir/{learn,codes}/response` | IR device Lambda (new) |
| `$aws/things/{thing}/jobs/...` | AWS IoT Jobs |

Not used by controllers: classic shadows (none found), the app topics
`iot/device/app/{user}/update` (mobile app, Cognito identity), and
`things/{mac}/validation/result` (provisioning-time, claim certificate).

## Draft policy

[`controller-policy.draft.json`](controller-policy.draft.json) — 1,895 characters
(limit 2,048). Every resource is scoped with `${iot:Connection.Thing.ThingName}`:

| Statement | Grants |
|---|---|
| `ConnectAsSelfOnly` | connect only with client id = own thing name, and only if the certificate is attached to that thing |
| `PublishOwnTopics` | own `iot/device/{thing}/*`, own entitlement request, own IR requests, own Jobs topics |
| `SubscribeOwnTopics` / `ReceiveOwnTopics` | own `iot/device/{thing}/*`, own entitlement update, own IR responses, shared `controllers/keys/update`, own Jobs topics |

The own-subtree wildcard `iot/device/{thing}/*` keeps every existing feature
working on the device's *own* topics while removing all cross-device access —
the actual vulnerability. It can be narrowed to the exact topic list later.

## Questions for the firmware team (blocking)

1. **Client id.** Does every controller connect with **client id = its thing name**
   (the `duId` for legacy devices, `digilux-<mac>` for Honeywell)? The Connect
   statement requires it. If not, what does it use?
2. **Topic list.** Is anything published or subscribed outside the topics above?
   In particular: `health`, `group`, `config/#` directions; any retained
   publishes; any wildcard subscriptions (`iot/device/+/...`, `#`).
3. **Jobs.** Does OTA use the MQTT Jobs API (`$aws/things/{thing}/jobs/...`) or
   HTTP? Which operations (`notify-next`, `start-next`, `update`)?
4. **Shadows / Device Defender / Fleet Indexing** — any device-side use?
5. **Reconnect behaviour** on an authorization failure — does the device back off,
   or loop? (Matters for a bad canary.)

## Rollout plan (each AWS step needs explicit approval)

1. **Answer the questions above**; adjust the draft.
2. **Create** `digilux-controller-policy` as a *new* policy (the existing one is
   not edited).
3. **Canary:** attach it to **one** test controller's certificate and *detach*
   `provisioning_template_policy` from that certificate only. Verify: connect,
   state/response, scenes, Alexa/Google commands, entitlement request/update,
   OTA handshake + a test OTA job, IR learn + download. Turn on IoT logging at
   `ERROR` for the window to catch `AUTHORIZATION_FAILURE`.
   **Rollback:** re-attach the old policy to that certificate (seconds).
4. **Switch the provisioning template** to the new policy so new devices get it.
5. **Migrate existing certificates in batches** (e.g. 10%, 50%, 100%), watching
   connection and authorization-failure metrics. Rollback per batch as in step 3.
6. **Retire** `provisioning_template_policy` once no certificate references it;
   apply the same to the Honeywell template's policy.

**Why so careful:** a policy change applies on the next action of every attached
certificate. A topic missed from the list silently disables that feature fleet-wide;
blocking the OTA topics would remove the ability to ship a firmware fix. Dev has
0 controllers connected today, so this is the right environment to rehearse it.

## After the policy is fixed

The topic-derived identity in the entitlement and OTA rules becomes trustworthy.
Until then, those rules should also check `principal()` against the thing, as the
IR rule does.
