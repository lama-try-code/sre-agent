# SRE incident triage

A self-hosted assistant that takes an **Alert**, gathers **Evidence** through specialist agents, checks it against reviewed documentation, and writes a **Triage Report** for an SRE. It diagnoses and proposes; it does not fix.

## Intake

**Alert**:
A normalized notification that something is wrong, built from an observability platform's webhook payload or from free text typed by a user.
_Avoid_: Event, page, notification

**Incident**:
The failures and **Alerts** in production that share one underlying cause and would be covered by one postmortem ([Google SRE, Being On-Call](https://sre.google/sre-book/being-on-call/)). When and how it strikes cannot be predicted, and no two are alike in detail; its kind can come back, which is why **Runbooks** help. The **Incident Category** says which type it is.
_Avoid_: Outage (only one possible effect), Fault (injected on purpose in the Sandbox)

**Incident Group**:
A set of **Alerts** that arrive close together and point at the same service, triaged once as a single problem.
_Avoid_: Alert storm (that is the situation, not the grouping)

**Incident Category**:
A broad class of incident, such as infrastructure outage or data/state incident, that a **Scenario Pack** covers.
_Avoid_: Incident type, incident group

## Agents

**Supervisor**:
The agent that receives an **Alert**, chooses which **Specialist** tests which **Hypothesis**, applies the **Gate**, and writes the **Triage Report**. It queries no telemetry itself.
_Avoid_: Orchestrator, router, coordinator

**Specialist**:
An agent with one area of responsibility and its own tools, which tests a **Hypothesis** and returns a **Finding**.
_Avoid_: Sub-agent, worker, expert

**Infra Specialist**:
The **Specialist** for runtime signals: logs, metrics, traces and container state.
_Avoid_: Observability agent, ops agent

**App Specialist**:
The **Specialist** for what was written or changed: components, code changes, pull/merge requests and service configuration.
_Avoid_: Code agent, dev agent

**Knowledge Specialist**:
The **Specialist** that finds **Citations** and **Precedents** in the **Knowledge Base**, and keeps it.
_Avoid_: RAG agent, docs agent

## Reasoning

**Hypothesis**:
A candidate explanation for an **Alert** that a **Specialist** is asked to support or refute.
_Avoid_: Assumption, guess, theory

**Finding**:
A **Specialist**'s answer about one **Hypothesis**: a **Verdict** plus the **Evidence** and **Citations** behind it.
_Avoid_: Result, output, observation

**Verdict**:
The standing of a **Hypothesis**: supported, refuted or inconclusive.
_Avoid_: Conclusion, status

**Evidence**:
A fact taken from a tool's actual output, compared against a baseline from before the **Alert** started.
_Avoid_: Signal, data point, proof

**Citation**:
A quoted passage from **Reviewed Documentation** that explains or backs a **Hypothesis** or a **Mitigation**.
_Avoid_: Reference, source, link

**Evidence Board**:
The shared record of all **Evidence** and **Citations** gathered for one triage, which every **Specialist** can read and adds only its own entries to.
_Avoid_: Blackboard, shared memory, context

**Gate**:
The rule that a **Hypothesis** may be supported only with both **Evidence** and a **Citation**; anything less is downgraded.
_Avoid_: Validation, check, guardrail

**Root Cause**:
The supported **Hypothesis** that the **Triage Report** names as why the **Alert** fired.
_Avoid_: Cause, reason, diagnosis

**No Precedent**:
The state where the **Knowledge Base** holds nothing relevant to an **Alert**, so the triage can reach at most inconclusive.
_Avoid_: Unknown incident, novel incident

## Knowledge

**Knowledge Base**:
The store of **Reviewed Documentation** that the **Knowledge Specialist** searches.
_Avoid_: Vector DB, KB, corpus

**Reviewed Documentation**:
A document a person has vetted or that comes from an authoritative public source: a **Runbook**, an **Accepted Postmortem**, official vendor docs or a security advisory.
_Avoid_: Official docs, trusted docs

**Runbook**:
A written procedure for recognizing and handling a known kind of incident.
_Avoid_: Playbook, SOP, guide

**Accepted Postmortem**:
A **Triage Report** that a named person has reviewed and admitted into the **Knowledge Base**.
_Avoid_: Past incident, incident memory, history

**Precedent**:
An **Accepted Postmortem** or **Runbook** that matches the current **Alert**.
_Avoid_: Similar incident, prior art

## Output

**Triage Report**:
The final account of one triage: the **Root Cause** or an honest inconclusive, the **Evidence**, the **Citations** and the proposed **Mitigations**.
_Avoid_: Analysis, summary, RCA

**Mitigation**:
A proposed action to stop or reduce the incident, with a **Citation**, its trade-offs and alternatives. It is never executed by the assistant.
_Avoid_: Fix, remediation, resolution

## Evaluation

**Sandbox**:
The local docker-compose stack (api, worker, Postgres, Redis, Prometheus, Loki, Alloy) where the project is developed, tested and deliberately broken. All its data is synthetic.
_Avoid_: Demo, pilot (a Pilot is a Scenario build step)

**Fault**:
A deliberately injected failure in the Sandbox with a known **Root Cause**.
_Avoid_: Chaos, bug, error

**Scenario**:
One **Alert** together with its answer key: the expected **Root Cause**, acceptable and forbidden **Mitigations**, and required **Evidence**.
_Avoid_: Test case, fixture

**Scenario Pack**:
A self-contained bundle of **Faults**, **Runbooks** and **Scenarios** for one **Incident Category**, which a contributor can add without changing the agents.
_Avoid_: Plugin, module, test suite

**Variant**:
A **Scenario** altered to stress the assistant: added noise, a misleading **Alert**, a missing data source or injected instructions.
_Avoid_: Stress case, perturbation
