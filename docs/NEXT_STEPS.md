# Next-stage plan

Version 0.5 is a tested, runnable prototype on synthetic data. Its engine is checked against an independent reference model. Version 0.2 added credit lines, an exact liquidity backstop, contagion analysis, a stress lab, a scenario editor and shareable reports. Version 0.3 added multilateral offsetting, a stylised hoarding rule and a robustness check for rankings, and version 0.4 made the engine faster and added protective layers. Version 0.5 is a correctness release after an external review: it limits every claim to what the model shows, replays files exactly and verifies exported bundles. Before any institution relies on it, the model needs real inputs, expert review and external validation. Engineering comes after those, not before. `docs/SCOPE.md` states the one user and the one decision the prototype is built for.

## 1. Data needed (none of it is in the prototype)

| Data | Why it matters | Typical source (to be agreed with partners) |
|---|---|---|
| Payment schedules: amounts, timing, priorities, counterparties | Drive every result; the synthetic calendar was constructed by hand | Treasury management systems, ERP payables and receivables, payroll calendars |
| Intraday liquidity positions and credit facilities | Decide whether a delay propagates | Treasury and bank account data, credit-line terms |
| Service dependency maps, including fourth parties | Single points of failure and the independence of backups | ICT third-party registers, configuration-management databases (CMDB), vendor attestations |
| Throughput limits and recovery profiles | Backlog clearing; the value of backups | Provider SLAs, capacity tests, incident post-mortems |
| Settlement rules: cut-offs, cycles, queuing, netting | The hourly, gross, all-or-nothing rules are simplifications | Rulebooks of the payment and settlement systems used |
| Historical incident timelines | Scenario design and back-testing, not probabilities | Internal incident records, published post-incident reports |

Real data must stay local, be minimised and pseudonymised, and be governed by the partner's data-protection and confidentiality rules. The prototype has no authentication, encryption or access control and must not hold real data as it stands.

## 2. Domain review

- **Treasury and payment operations:**
  - Are the queue discipline, the bypass rule and within-step recycling realistic for the systems in scope?
  - Which outcome metrics do treasurers act on?
- **Operational resilience and IT risk:**
  - Are the dependency semantics (AND, failover OR, bottleneck degradation) adequate?
  - Is a fixed backup activation delay realistic?
- **Payment-system and market-infrastructure experts:** settlement windows, liquidity-saving mechanisms, central-bank facilities.
- **Literature review:** a systematic review is still to be done. Model note 1.1 positions the work against the closest work known to us: the Bank of Finland's BoF-PSS3 simulator, the IMF working paper on simulations for cyber stress testing (WP/25/85), and the ECB's macroprudential view of cyber stress testing. Novelty must not be claimed until the review is done.
- **Regulatory context:** institutional use would need assessment against the applicable operational-resilience and ICT-risk frameworks (for example the EU's DORA). The prototype makes no claim of compliance.

## 3. Partner validation

1. **Face validity.** Walk partners through the hand example and two default scenarios, and record where the model's behaviour differs from their experience.
2. **Replication of past incidents.** For incidents with known timelines, check whether the model reproduces the observed backlogs and payment delays given the actual schedule and outage profile. Report the mismatches.
3. **Sensitivity analysis.** Systematically vary ordering, recycling, capacity, horizon and calendar alignment, and publish which conclusions survive. Version 0.3 automated the one-at-a-time version (model note, section 7.10). Version 0.5 adds response-delivery variants, six named combinations of adverse changes on request, and a check of the observation window (6.8). Still to do:
   - a designed (factorial or space-filling) exploration instead of named combinations;
   - **boundary sensitivity**: which firms are modelled as participants, with cash, and which as external parties, with unlimited cash. Moving a firm across the boundary can change every result.
4. **Calibration protocol.** Fix any parameters estimated from data before the validation runs, to avoid fitting to the outcome.
5. **Independent review** of the code and the model note before any decision use. An external review of version 0.4 led to version 0.5. Every counterexample it gave is now a regression test (`tests/test_review_regressions.py`).
6. **Expert validation has not been done.** No treasury, payments or resilience expert has reviewed the rules or the outputs yet. Tests show that the code follows the stated rules, not that the rules fit reality.

## 4. Engineering roadmap (after the validation work is under way)

Done in v0.2:

- committed credit lines;
- an in-app scenario editor with validation;
- an exact-equivalent faster settlement loop (2.1× on 10,000 obligations), with identical digests;
- differential testing against a reference model.

Done in v0.3:

- multilateral offsetting as a switchable liquidity-saving mechanism, with a clearing account and its own invariants;
- a treasury behaviour rule (holding back routine payments to protect payroll);
- a robustness check for intervention rankings (one-at-a-time variants, minimax regret);
- a second built-in scenario with real gridlock, and a second experiment;
- a continuous-integration workflow on two Python versions.

Done in v0.4:

- a faster engine with identical results (114 recorded 0.3 digests reproduced);
- input checks and limits, plain-text fields, CSV formula guard, an integrity audit, contained errors and a hardened app configuration;
- a cleaner app with light and dark themes, a quick start and a glossary.

Done in v0.5:

- attribution of delays against the undisrupted run, with time-respecting links (model note 6.5);
- impossibility claimed only where route states prove it, and checked exhaustively on small random scenarios (7.2);
- exact replay of uploaded files, checksummed bundles and `cyberliquidity verify`;
- a robustness check that includes doing nothing, response delivery and optional combinations, and whose configured case is the comparison itself (7.10);
- one metric registry, exact decimal rounding, a 12-check integrity audit and reserved account names.

Still to do:

- **Response metadata in the schema**: owner, lead time, evidence and limits for each response, as in the template of `docs/SCOPE.md`, section 3. New fields would change the canonical form of every scenario, and with it every scenario digest, so this needs a schema version bump.
- An HTTP API around the engine (it already has no interface dependency), and importers from treasury or ERP exports into the schema (`docs/scenario.schema.json`).
- **Model extensions, each switchable and tested against the current rules:**
  - cut-off times and finer time steps;
  - partial payments, bilateral offsetting and an *optimising* multilateral algorithm (the present rule is greedy), credit-line fees, collateral and expiry;
  - richer treasury behaviour: reprioritising, borrowing or cancelling, and rules that react to what others do;
  - operational dependency cycles (fixed-point evaluation);
  - load-sharing alternatives and failover delays;
  - recipient-side processing.
- **Scale:** the settlement loop now re-checks only the payments a settlement can unblock. Recording every blocking reason every hour now dominates run time: about 3 s for 300 participants, 10,000 obligations and 168 hours. A compact block encoding would be next, again verified by identical digests and the differential tests.
- **Backstop:** a global (not only locally smallest) liquidity allocation, for example by integer programming on the recorded constraints. The present search is verified, but greedy.
- **Uncertainty:** only when distributions for outage durations, timing or schedules can be justified from data. Probabilistic results would then be reported as distributions conditional on those inputs, never as point "expected losses".
- **Security**, before real data is used: authentication, role-based access, audit logging, encrypted storage, dependency pinning and vulnerability scanning, and a threat model for the deployment.
