# Scope: who the tool is for, which decision it supports, and what a result rests on

> **Synthetic scenario. Results are conditional on model assumptions and are not forecasts of real incidents.**

## 1. One primary user and one decision

**Primary user:** an operational-resilience analyst at a firm, or at a payment service provider, who is preparing an outage exercise (a tabletop or scenario workshop) for treasury, payments and IT colleagues.

**The decision the tool supports:** *for one stated outage scenario, which of a short list of prepared responses to examine first, and which assumptions to check before trusting that choice.*

The tool answers this with four things, all computed from recorded runs of the model:

1. how many payments the disruption delays compared with the same run without it (model note 6.5);
2. which tested response reduces that delay most, by a stated metric (7.7);
3. whether that choice survives changed assumptions, doing nothing included (7.10);
4. the evidence behind each statement, down to event ids (section 8 of the model note).

**Decisions it does not support:**

- sizing real liquidity buffers or credit lines (the backstop reproduces one schedule of a synthetic model, 7.5);
- choosing between investments by cost or return (no costs, probabilities or losses are modelled);
- regulatory reporting or compliance evidence;
- predicting incidents, their likelihood or their duration;
- anything about real organisations. The built-in scenarios are fictional.

Secondary users, such as researchers who study the model's mechanisms, are served by the same outputs. The app is not tuned for them.

## 2. Evidence levels in the app

Every page follows the same order: **decision → responses → evidence**.

| Level | Where | What it shows | What it rests on |
|---|---|---|---|
| Decision | Overview tiles and *The answer* | Payments delayed by the disruption, participants short of cash, the best tested response, and what changes the answer (the groups of assumption variants in which that response is no longer best or within the materiality margin of the best) | The comparison of runs A, B and C on the same schedule |
| Responses | Interventions & evidence | Every response against the same run B, the robustness grid with doing nothing, combinations, the backstop and the sweep | One simulation per response and per variant; the configured case equals the comparison (checked on the page) |
| Evidence | Contagion, Timeline, the per-payment trace, the Model tab, the export bundle | Attribution against run A, blocking records, event ids, digests, the exact scenario | Recorded events and ledgers; the integrity audit; `cyberliquidity verify` for exported bundles |

Analyses that cost many runs start only when asked for: the stress lab when its tab opens, and the combined robustness check and the observation-window check through their switches.

## 3. Response metadata (template)

The model compares only the *effect* of a response on payments. A decision also needs facts the model does not have. Record them next to each response before an exercise, from your own sources. Leave a field empty rather than guess, and never invent a cost or a probability.

| Field | What to record | Example entry (fictional) |
|---|---|---|
| Response id | The id used in the scenario file | `backup_beta` |
| Owner | Who would decide and carry it out | Payments operations lead |
| Lead time to prepare | Before it can be used at all (contracts, onboarding, testing) | Not known yet |
| Activation delay assumed | The value in the scenario, and where it comes from | 3 h, from the last failover test record |
| What it depends on | Services, people and contracts it needs | PSP Beta, KeyGate identity provider |
| Evidence for the assumed effect | Test reports, exercise records, provider statements | Failover test report (internal) |
| Known limits | When it does not help | Shares KeyGate with PSP Alpha (common mode) |
| Cost | A qualitative note only, from your own budget process | Not assessed |
| Reviewed by / date | Who checked this row, and when | – |

## 4. Input provenance (template)

Every result is conditional on its inputs. Record where each group of inputs comes from, and tie the uncertain ones to a robustness variant (model note 7.10) or to the scenario editor.

| Input group | Source | Status | Owner | Date | Uncertainty to test |
|---|---|---|---|---|---|
| Payment schedule (amounts, timing, priorities) | e.g. treasury system export | Synthetic placeholder | | | Calendar alignment: shift the outage start |
| Opening balances and credit facilities | e.g. account statements, facility terms | Synthetic placeholder | | | Balances ±25 % (built-in variant) |
| Service dependencies | e.g. ICT third-party register | Synthetic placeholder | | | Single points of failure (Network tab) |
| Throughput limits and recovery profiles | e.g. provider SLAs, capacity tests | Synthetic placeholder | | | Throughput −25 % (built-in variant) |
| Outage scenario (service, start, duration) | e.g. exercise design | Synthetic placeholder | | | Start ±3 h, duration ±50 % (built-in variants) |
| Response parameters | Response metadata table above | Synthetic placeholder | | | Response delivery variants (later backup, smaller recovery gain) |
| Settlement rules (ordering, recycling) | e.g. rulebooks of the systems used | Model default | | | Both alternatives (built-in variants) |

The built-in scenarios have the status *synthetic* in every row. A scenario used for a real exercise would replace them only under the data rules in `docs/NEXT_STEPS.md`, section 1. The prototype is not built to hold real data.

## 5. What has not been done

- **Expert validation.** No treasury, payments or resilience expert has reviewed the model's rules or outputs. This cannot be replaced by more tests (`docs/NEXT_STEPS.md`, sections 2 and 3).
- **Boundary sensitivity.** Who is modelled as a participant and who as an external party changes the results. This has not been analysed.
- **A systematic literature review.** Model note 1.1 lists the closest work known to us.
