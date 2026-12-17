# Alert webhook payloads across observability platforms

> **Status: unverified.** Written from memory of vendor docs; no page was fetched. Check field names against the linked docs before writing any parser.

Status: research notes for the Supervisor's alert intake. Written from official vendor docs as remembered. Field names were **not re-checked against the live docs in this pass**, so check each one at the linked URL before you write a parser.
Example payloads are schematic paraphrases, not vendor copies.

## Summary table

| Platform | Fixed or templated | Grouped (many alerts per POST)? | Has resolve event? |
|---|---|---|---|
| Prometheus Alertmanager | Fixed (v4) | Yes, `alerts[]` | Yes |
| Grafana Alerting (webhook contact point) | Fixed (Alertmanager-compatible + extras); custom payload template optional | Yes, `alerts[]` | Yes |
| Datadog monitor webhook | **User-templated** (`$VARIABLES`) | No, one event | Yes (`$ALERT_TRANSITION` = Recovered) |
| PagerDuty V3 webhooks | Fixed envelope | No, one event | Yes (`incident.resolved`) |
| Opsgenie (deprecated, see note) | Fixed | No | Yes (`action: Close`) |
| New Relic Workflows webhook | **User-templated** (Handlebars) | One issue (may aggregate many incidents) | Yes (`state: CLOSED`) |
| Zabbix webhook media type | **User-templated** (params + JS script) | No | Yes (`{EVENT.VALUE}` 0/1, recovery message) |
| Elastic/Kibana Webhook connector | **User-templated** (Mustache) | Per action; summary actions can batch | Yes (recovered action group) |
| AWS CloudWatch alarm via SNS | Fixed (JSON string inside SNS envelope) | No | Yes (`NewStateValue: OK`) |

## Per-platform notes

### 1. Prometheus Alertmanager
- Docs: https://prometheus.io/docs/alerting/latest/configuration/#webhook_config
- Top level: `version:"4"`, `groupKey`, `truncatedAlerts`, `status` (firing|resolved), `receiver`, `groupLabels`, `commonLabels`, `commonAnnotations`, `externalURL`, `alerts[]`.
- Per alert: name = `labels.alertname`; status = `status`; severity = `labels.severity` (a convention, not enforced); service/host = `labels.*` (`job`, `instance`, `service`); start = `startsAt`; end = `endsAt` (zero time `0001-01-01T00:00:00Z` while firing); description = `annotations.summary` / `annotations.description`; link = `generatorURL`; dedup = `fingerprint`.
```json
{"version":"4","status":"firing","groupKey":"{}:{alertname=\"X\"}","alerts":[
 {"status":"firing","labels":{"alertname":"X","severity":"critical","instance":"h1"},
  "annotations":{"summary":"..."},"startsAt":"...","endsAt":"0001-01-01T00:00:00Z",
  "generatorURL":"http://prom/graph?...","fingerprint":"abc123"}]}
```

### 2. Grafana Alerting (webhook contact point)
- Docs: https://grafana.com/docs/grafana/latest/alerting/configure-notifications/manage-contact-points/integrations/webhook-notifier/
- Same as Alertmanager v1 schema, plus top-level `orgId`, `title`, `message`, `state`, and per-alert `values`, `valueString`, `silenceURL`, `dashboardURL`, `panelURL`, `imageURL`. Newer versions allow a custom payload template. Name = `labels.alertname`; dedup = `fingerprint`; grouping via `alerts[]`.
```json
{"receiver":"sre-agent","status":"resolved","orgId":1,"title":"[RESOLVED] X","alerts":[
 {"status":"resolved","labels":{"alertname":"X","grafana_folder":"..."},"annotations":{},
  "startsAt":"...","endsAt":"...","fingerprint":"f1","dashboardURL":"...","valueString":"[ var='A' value=0 ]"}]}
```

### 3. Datadog monitor webhooks
- Docs: https://docs.datadoghq.com/integrations/webhooks/
- Payload is whatever JSON template you write, using variables. Useful ones: `$ALERT_TITLE`/`$EVENT_TITLE`, `$ALERT_TRANSITION` (Triggered/Recovered/Warn/No Data…), `$ALERT_STATUS`, `$ALERT_PRIORITY` (P1–P5), `$TAGS`, `$HOSTNAME`, `$DATE`/`$LAST_UPDATED` (epoch ms), `$EVENT_MSG`, `$LINK`, `$ALERT_ID` (monitor id), `$AGGREG_KEY` (dedup key), `$ALERT_CYCLE_KEY`, `$ID` (event id).
- There is no end time field. Treat the timestamp of a Recovered transition as `endsAt`.
```json
{"title":"$ALERT_TITLE","transition":"$ALERT_TRANSITION","priority":"$ALERT_PRIORITY",
 "host":"$HOSTNAME","tags":"$TAGS","date":"$DATE","msg":"$EVENT_MSG","link":"$LINK",
 "monitor_id":"$ALERT_ID","aggreg_key":"$AGGREG_KEY"}
```
Recommendation: we should ship a recommended template so the field names stay stable.

### 4. PagerDuty V3 webhooks
- Docs: https://developer.pagerduty.com/docs/webhooks/v3-overview/
- Envelope: `event{ id, event_type, resource_type, occurred_at, agent, client, data }`. Event types we care about: `incident.triggered`, `incident.acknowledged`, `incident.resolved`, `incident.priority_updated`.
- `data`: `id`, `title`, `status` (triggered|acknowledged|resolved), `urgency` (high|low), `priority{summary}`, `service{id,summary}`, `html_url`, `incident_key` (dedup), `created_at`. There are no labels or raw alert details; fetch them through the REST API (`/incidents/{id}/alerts`) if needed. Signed with `X-PagerDuty-Signature`.
- This is an incident, not an alert: PagerDuty sits downstream of a monitoring tool.
```json
{"event":{"id":"01X","event_type":"incident.triggered","occurred_at":"...","data":{
 "id":"PABC","title":"DB down","status":"triggered","urgency":"high",
 "service":{"summary":"checkout"},"html_url":"https://x.pagerduty.com/incidents/PABC","incident_key":"k1"}}}
```

### 5. Opsgenie → Jira Service Management / Compass
- Status: Atlassian has announced Opsgenie's end of sale (2025) and end of support (planned April 2027). Its alerting moves into JSM Operations and Compass. Treat the Opsgenie webhook as a legacy format. JSM Operations' outgoing webhook keeps a similar `action` + `alert` shape. Check this before you build against it.
- Docs: https://support.atlassian.com/opsgenie/docs/integrate-opsgenie-with-outgoing-webhooks/
- Shape: `action` (Create|Close|Acknowledge|AddNote…), `alert{ alertId, message (title), alias (dedup), tinyId, entity, source, tags[], priority (P1–P5), createdAt (epoch ms), updatedAt, description, details{} }`, `integrationName`, `source`.
```json
{"action":"Create","alert":{"alertId":"uuid","message":"API 5xx","alias":"api-5xx",
 "priority":"P2","entity":"api","tags":["prod"],"createdAt":1700000000000,"description":"..."}}
```

### 6. New Relic alert Workflows webhook
- Docs: https://docs.newrelic.com/docs/alerts/get-notified/notification-integrations/#webhook (template variables: https://docs.newrelic.com/docs/alerts/get-notified/custom-variables-incident-workflows/)
- Handlebars template. Default template keys: `id` (issueId, dedup), `issueUrl`, `title`, `priority` (CRITICAL|HIGH|MEDIUM|LOW), `impactedEntities[]`, `totalIncidents`, `state` (ACTIVATED|CREATED|ACKNOWLEDGED|CLOSED), `trigger`, `isCorrelated`, `createdAt`, `updatedAt` (epoch ms), `sources`, `alertPolicyNames`, `alertConditionNames`, `workflowName`. Also available: `{{closedAt}}`, `{{accumulations.tag.*}}`, `{{annotations.description}}`.
- One "issue" can bundle several correlated incidents.
```json
{"id":"{{issueId}}","issueUrl":"{{issuePageUrl}}","title":"{{annotations.title.[0]}}",
 "priority":"{{priority}}","state":"{{state}}","impactedEntities":{{json entitiesData.names}},
 "createdAt":{{createdAt}},"closedAt":"{{closedAt}}"}
```

### 7. Zabbix webhook media type
- Docs: https://www.zabbix.com/documentation/current/en/manual/config/notifications/media/webhook
- You define parameters, which are macros, and a JavaScript script that builds and sends the request. Useful macros: `{EVENT.NAME}`/`{TRIGGER.NAME}`, `{EVENT.VALUE}` (1 = problem, 0 = recovery), `{EVENT.STATUS}` (PROBLEM|RESOLVED), `{EVENT.SEVERITY}` / `{EVENT.NSEVERITY}` (0–5: Not classified…Disaster), `{HOST.NAME}`, `{HOST.IP}`, `{EVENT.TAGSJSON}`, `{EVENT.DATE} {EVENT.TIME}`, `{EVENT.RECOVERY.DATE} {EVENT.RECOVERY.TIME}`, `{ALERT.MESSAGE}`, `{TRIGGER.URL}`, `{EVENT.ID}` (dedup; recovery carries `{EVENT.RECOVERY.ID}` and the same problem event id).
- Dates are local server time strings with no timezone. We need a configured TZ to read them.
```json
{"event_id":"{EVENT.ID}","name":"{EVENT.NAME}","value":"{EVENT.VALUE}","severity":"{EVENT.NSEVERITY}",
 "host":"{HOST.NAME}","tags":{EVENT.TAGSJSON},"date":"{EVENT.DATE} {EVENT.TIME}","message":"{ALERT.MESSAGE}"}
```

### 8. Elastic / Kibana alerting, Webhook connector
- Docs: https://www.elastic.co/guide/en/kibana/current/webhook-action-type.html (action variables: https://www.elastic.co/guide/en/kibana/current/rule-action-variables.html)
- Mustache body. Variables: `{{rule.name}}`, `{{rule.id}}`, `{{rule.url}}`, `{{rule.tags}}`, `{{alert.id}}`, `{{alert.uuid}}` (dedup), `{{alert.actionGroup}}` (e.g. `threshold met` / `recovered`), `{{alert.flapping}}`, `{{context.message}}`, `{{context.reason}}`, `{{date}}`, `{{context.alertDetailsUrl}}` (Observability rules). There is no universal severity; some rule types expose it in `context`.
- In summary mode, `{{alerts.new.count}}`, `{{alerts.new.data}}`, `{{alerts.recovered.data}}` and similar can batch many alerts into one POST.
```json
{"rule":"{{rule.name}}","alert_id":"{{alert.uuid}}","group":"{{alert.actionGroup}}",
 "date":"{{date}}","reason":"{{context.reason}}","url":"{{rule.url}}","tags":"{{rule.tags}}"}
```

### 9. AWS CloudWatch alarm via SNS (HTTP/S subscription)
- Docs: https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/AlarmThatSendsEmail.html and https://docs.aws.amazon.com/sns/latest/dg/sns-message-and-json-formats.html
- SNS envelope: `Type` (SubscriptionConfirmation|Notification), `MessageId`, `TopicArn`, `Subject`, `Message` (**JSON string**, so you have to parse it twice), `Timestamp`, `Signature*`. Our endpoint must answer `SubscriptionConfirmation` by calling `SubscribeURL`.
- Inner Message: `AlarmName`, `AlarmDescription`, `AlarmArn` (dedup with name), `NewStateValue` (ALARM|OK|INSUFFICIENT_DATA), `OldStateValue`, `NewStateReason`, `StateChangeTime`, `Region`, `AWSAccountId`, `Trigger{ MetricName, Namespace, Dimensions[{name,value}], Threshold, ComparisonOperator }`.
- There is no severity and no link; build a console URL from region + alarm name. Alternative: send the alarm to EventBridge, which delivers a structured JSON event.
```json
{"Type":"Notification","Subject":"ALARM: \"HighCPU\" in ap-southeast-1","Message":
 "{\"AlarmName\":\"HighCPU\",\"NewStateValue\":\"ALARM\",\"NewStateReason\":\"...\",\"StateChangeTime\":\"...\",
   \"Trigger\":{\"Dimensions\":[{\"name\":\"InstanceId\",\"value\":\"i-1\"}]}}"}
```

## Proposed normalized `Alert` schema

One webhook POST becomes `Alert[]`; grouped platforms fan out.

| Field | Type | Notes |
|---|---|---|
| `id` | string | Our own UUID |
| `source` | enum `alertmanager\|grafana\|datadog\|pagerduty\|opsgenie\|newrelic\|zabbix\|elastic\|cloudwatch\|chat\|other` | Which adapter |
| `fingerprint` | string | Source dedup key. If missing, hash of `source + title + sorted labels` |
| `title` | string | Alert or rule name |
| `status` | enum `firing\|resolved` | Acknowledged counts as firing. AWS INSUFFICIENT_DATA counts as firing with a label |
| `severity` | enum `critical\|high\|warning\|info\|unknown` | Mapped from P1–P5, 0–5, CRITICAL…LOW and similar |
| `service` | string? | Best-effort, from labels or entity |
| `host` | string? | instance/host/dimension |
| `labels` | map<string,string> | All tags and labels, flattened |
| `summary` | string? | Short text |
| `description` | string? | Long text |
| `startsAt` | RFC3339 datetime | |
| `endsAt` | RFC3339 datetime? | Null while firing |
| `sourceUrl` | string? | Link back |
| `raw` | object | Original payload, kept for evidence agents |

### Mapping table

| Field | Alertmanager | Grafana | Datadog* | PagerDuty | Opsgenie | New Relic* | Zabbix* | Elastic* | CloudWatch |
|---|---|---|---|---|---|---|---|---|---|
| fingerprint | `fingerprint` | `fingerprint` | `$AGGREG_KEY` | `incident_key` / `id` | `alias` | `issueId` | `{EVENT.ID}` | `alert.uuid` | `AlarmArn` |
| title | `labels.alertname` | `labels.alertname` | `$ALERT_TITLE` | `title` | `message` | `title` | `{EVENT.NAME}` | `rule.name` | `AlarmName` |
| status | `status` | `status` | `$ALERT_TRANSITION` | `event_type` / `status` | `action` | `state` | `{EVENT.VALUE}` | `alert.actionGroup` | `NewStateValue` |
| severity | `labels.severity` | `labels.severity` | `$ALERT_PRIORITY` | `urgency` / `priority` | `priority` | `priority` | `{EVENT.NSEVERITY}` | rule-specific | none |
| service/host | `labels.*` | `labels.*` | `$HOSTNAME`, `$TAGS` | `service.summary` | `entity`, `tags` | `impactedEntities` | `{HOST.NAME}`, tags | `rule.tags`, context | `Trigger.Dimensions` |
| startsAt | `startsAt` | `startsAt` | `$DATE` | `created_at` | `createdAt` | `createdAt` | `{EVENT.DATE}+{EVENT.TIME}` | `date` | `StateChangeTime` |
| endsAt | `endsAt` | `endsAt` | time of the Recovered event | time of `incident.resolved` | time of Close | `closedAt` | `{EVENT.RECOVERY.DATE/TIME}` | time of recovered | time of OK |
| summary | `annotations.summary` | `annotations.summary` | `$EVENT_MSG` | none | `description` | template | `{ALERT.MESSAGE}` | `context.reason` | `NewStateReason` |
| sourceUrl | `generatorURL` | `dashboardURL`/`panelURL` | `$LINK` | `html_url` | none (build) | `issuePageUrl` | `{TRIGGER.URL}` | `rule.url` | none (build) |

\* Templated sources: the field name is whatever our recommended template uses. We should ship one template per platform.

### Fields often missing, and their defaults
- **severity**: CloudWatch never sends it. Elastic and Alertmanager send it only by convention. Default `unknown` and let the Supervisor triage.
- **endsAt**: not present on firing events, and only implied (by the event time) on Datadog, PagerDuty, Opsgenie and CloudWatch resolves. Default null; on resolve, use the receive time.
- **service**: only PagerDuty has a first-class field. Default from labels in this order: `service`, `job`, `app`, `namespace`, `host`. Otherwise null.
- **sourceUrl**: missing on CloudWatch and Opsgenie. Build it, or leave it null.
- **fingerprint**: unreliable in templated sources if the user's template drops it. Fall back to a hash.
- **timezone**: Zabbix has no TZ, and Datadog/New Relic send epoch ms. Normalize everything to UTC.

## Three biggest differences
1. **Fixed vs templated**: Alertmanager, Grafana, PagerDuty, Opsgenie and CloudWatch send fixed schemas. Datadog, New Relic, Zabbix and Elastic send whatever the user's template says, so we have to ship templates.
2. **Grouping**: Alertmanager and Grafana (and Elastic summary actions, and New Relic correlated issues) put many alerts in one POST. The others send one event per POST.
3. **Abstraction level and resolve semantics**: some send raw alerts with labels (Alertmanager, Grafana, Zabbix); others send incidents or alarm state transitions with no labels (PagerDuty, Opsgenie, CloudWatch). "Resolved" appears as a status field, an event type, an action, or a state value, and severity scales differ (labels, P1–P5, 0–5, none).
