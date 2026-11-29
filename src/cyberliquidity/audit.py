"""Independent integrity audit of a finished run (defence in depth for the engine's own checks).

The engine stops with ``InvariantViolation`` if cash is not conserved, a balance goes
negative, a credit limit is exceeded or a service processes more than its capacity.
``audit(result)`` re-checks a *finished* result from the outside. It starts again from the
scenario (which it re-derives independently of the run where it can) and the recorded
events and ledger, so a display or export never rests on an unchecked number:

* **numbering**: event and ledger ids run 1, 2, 3, ... and every ledger entry points to an
  earlier event in the same hour;
* **accounts**: every ledger account is a party of the scenario or one of the accounts the
  engine creates for an applied intervention (``external:``, ``credit:``, ``clearing:``);
* **ledger replay**: starting from the opening balances, applying every cash movement in
  order reproduces each entry's recorded balances and every end-of-hour balance, and no
  balance is ever negative;
* **settlements**: every settlement is bound to its obligation (amount, payer, recipient,
  not before its due hour) and to exactly the cash movement it implies (one ledger entry
  from payer to recipient for the obligation's amount, or a listed place in an offsetting
  batch); every obligation settles at most once, and unsettled ones are reported as such;
* **routes**: the service states are recomputed from the scenario's disruptions and
  interventions and must match the recorded ones; every settlement used a route its
  obligation may use, already active, with every service on it usable in that hour;
* **capacity**: no service processed more payments in an hour than its recomputed capacity,
  and the recorded per-service usage matches the settlements;
* **credit**: replaying draws and repayments keeps every participant's outstanding credit
  within ``[0, limit]``, only after the facility opens, and reproduces the recorded peaks;
* **funding**: buffer payments match the scenario's buffers exactly (hour, participant,
  amount), each once;
* **offsetting**: every batch's net positions follow from its obligations, its cash moves
  match those positions, and the clearing account nets to zero;
* **outcomes**: each obligation's status, settlement hour, delay, overdue hours, route and
  flags are rebuilt from the settlement events and must match the reported outcome;
* **hourly series**: the overdue and settled counts and values of every hour are rebuilt
  from the settlements and must match the recorded series;
* **totals**: external flows, funding, credit drawn and repaid, and final cash are rebuilt
  from the ledger and must match the reported totals.

What it does not check: that the queue order, liquidity recycling and the offsetting and
reserve rules chose *these* settlements (the reference implementation in
``tests/reference_model.py`` and the differential tests do that), and anything outside
the run (exported files are covered by the SHA-256 sums in a bundle's manifest).

It is linear in the size of the result (a few milliseconds for the built-in scenarios).
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any

from .engine import SimulationResult, Status
from .models import (
    BackupRouteIntervention,
    CreditLineIntervention,
    FasterRecoveryIntervention,
    LiquidityBufferIntervention,
    OffsettingIntervention,
)
from .operational import OperationalModel

CHECKS = ("numbering", "accounts", "ledger replay", "settlements", "routes", "capacity", "credit", "funding",
          "offsetting", "outcomes", "hourly series", "totals")


@dataclass(frozen=True)
class AuditReport:
    checks: tuple[tuple[str, bool, str], ...]  # (check, passed, detail)
    entries: int = 0
    events: int = 0
    failures: tuple[str, ...] = field(default=())
    settlements: int = 0

    @property
    def ok(self) -> bool:
        return all(passed for _, passed, _ in self.checks)

    def summary(self) -> str:
        if self.ok:
            return (f"Integrity audit passed ({len(self.checks)} checks): {self.entries:,} cash movements replay to every "
                    f"recorded balance; {self.settlements:,} settlements match their obligations, routes, capacity and "
                    "cash movements; outcomes, hourly series and totals rebuild exactly.")
        return "Integrity audit FAILED: " + "; ".join(self.failures[:5])


def _flow(payer_internal: bool, recipient_internal: bool) -> str:
    if payer_internal and recipient_internal:
        return "internal_transfer"
    return "external_inflow" if recipient_internal else "external_outflow"


def audit(result: SimulationResult) -> AuditReport:
    problems: dict[str, list[str]] = {name: [] for name in CHECKS}
    s = result.scenario
    horizon = s.horizon_hours
    internal = {p.id for p in s.participants}
    parties = internal | {e.id for e in s.external_parties}
    obligations = s.obligations_by_id()
    routes = s.routes_by_id()
    events = result.events
    ledger = result.ledger
    hours = result.hours

    # ---------------------------------------------------------------- numbering
    for index, event in enumerate(events, start=1):
        if event.event_id != index:
            problems["numbering"].append(f"event {index} has id {event.event_id}")
            break
    for index, entry in enumerate(ledger, start=1):
        if entry.entry_id != index:
            problems["numbering"].append(f"ledger entry {index} has id {entry.entry_id}")
            break
        if not 1 <= entry.event_id <= len(events) or events[entry.event_id - 1].hour != entry.hour:
            problems["numbering"].append(f"ledger entry {entry.entry_id} points to event {entry.event_id}")
            break
    if len(hours) != horizon:
        problems["numbering"].append(f"{len(hours)} hourly snapshots for a {horizon}-hour horizon")

    # ----------------------------------------------------------------- accounts
    applied = s.interventions
    buffers = [iv for iv in applied if isinstance(iv, LiquidityBufferIntervention)]
    credit_lines = [iv for iv in applied if isinstance(iv, CreditLineIntervention)]
    offsetting = next((iv for iv in applied if isinstance(iv, OffsettingIntervention)), None)
    generated = ({f"external:{iv.id}" for iv in buffers} | {f"credit:{iv.id}" for iv in credit_lines}
                 | ({f"clearing:{offsetting.id}"} if offsetting else set()))
    if generated & parties:
        problems["accounts"].append(f"a party id equals an engine account: {sorted(generated & parties)[:3]}")
    known = parties | generated
    for entry in ledger:
        for account in (entry.debit_account, entry.credit_account):
            if account not in known:
                problems["accounts"].append(f"entry {entry.entry_id} uses unknown account '{account}'")
                break
        if problems["accounts"]:
            break

    # ------------------------------------------------------------ ledger replay
    balances = dict(result.initial_balances)
    if balances != {p.id: p.initial_balance for p in s.participants}:
        problems["ledger replay"].append("opening balances differ from the scenario")
    position = 0
    for hour, snapshot in enumerate(hours):
        while position < len(ledger) and ledger[position].hour == hour:
            entry = ledger[position]
            position += 1
            if entry.amount <= 0:
                problems["ledger replay"].append(f"entry {entry.entry_id} moves a non-positive amount")
            if entry.debit_account in balances:
                balances[entry.debit_account] -= entry.amount
                if balances[entry.debit_account] != entry.debit_balance_after:
                    problems["ledger replay"].append(f"entry {entry.entry_id}: payer balance does not replay")
            if entry.credit_account in balances:
                balances[entry.credit_account] += entry.amount
                if balances[entry.credit_account] != entry.credit_balance_after:
                    problems["ledger replay"].append(f"entry {entry.entry_id}: recipient balance does not replay")
        if balances != snapshot.balances:
            problems["ledger replay"].append(f"balances at the end of hour {hour} do not replay")
        if any(value < 0 for value in balances.values()):
            problems["ledger replay"].append(f"a balance is negative at the end of hour {hour}")
    if position != len(ledger):
        problems["ledger replay"].append(f"{len(ledger) - position} ledger entries are outside the horizon or out of order")

    entries_by_event: dict[int, list] = defaultdict(list)
    for entry in ledger:
        entries_by_event[entry.event_id].append(entry)

    # ------------------------------------------- routes: recomputed service states
    reductions = {iv.disruption: iv.duration_reduction_hours for iv in applied if isinstance(iv, FasterRecoveryIntervention)}
    effective = tuple(d.model_copy(update={"duration_hours": max(0, d.duration_hours - reductions[d.id])})
                      if d.id in reductions else d for d in s.disruptions)
    if tuple(d.model_dump() for d in effective) != tuple(d.model_dump() for d in result.effective_disruptions):
        problems["routes"].append("effective disruptions differ from the scenario and its faster-recovery interventions")
    op = OperationalModel(s, disruptions=effective)
    timeline = op.timeline(horizon)
    for hour in range(min(horizon, len(result.service_status))):
        recorded, expected = result.service_status[hour], timeline[hour]
        if any(recorded[sid].pct != st.pct or recorded[sid].capacity != st.capacity for sid, st in expected.items()):
            problems["routes"].append(f"recorded service states in hour {hour} differ from the recomputed ones")
            break
    backups = [iv for iv in applied if isinstance(iv, BackupRouteIntervention)]
    eligible: dict[str, dict[str, int]] = {}
    for ob in s.obligations:
        allowed = {rid: 0 for rid in ob.routes}
        for backup in backups:
            if backup.backup_route in allowed or not any(rid in backup.primary_routes for rid in ob.routes):
                continue
            if backup.payers is not None and ob.payer not in backup.payers:
                continue
            allowed[backup.backup_route] = backup.active_from_hour
        eligible[ob.id] = allowed

    # ---------------------------------------------- settlements (+ routes, capacity)
    settled_at: dict[str, int] = {}
    route_of: dict[str, str] = {}
    in_batch: dict[str, int] = {}
    used: Counter[tuple[int, str]] = Counter()
    batches: dict[int, Any] = {}
    unsettled_events: set[str] = set()
    for event in events:
        if event.type == "OFFSETTING_BATCH":
            batches[event.data.get("batch")] = event
        elif event.type == "UNSETTLED_AT_HORIZON":
            unsettled_events.add(event.obligation_id)
        if event.type != "SETTLEMENT":
            continue
        oid = event.obligation_id
        ob = obligations.get(oid)
        if ob is None:
            problems["settlements"].append(f"settlement event for unknown obligation '{oid}'")
            continue
        if oid in settled_at:
            problems["settlements"].append(f"{oid} settles twice")
            continue
        settled_at[oid] = event.hour
        if event.amount != ob.amount or event.data.get("payer") != ob.payer or event.data.get("recipient") != ob.recipient:
            problems["settlements"].append(f"{oid}: settlement amount or parties differ from the obligation")
        if event.hour < ob.due_hour:
            problems["settlements"].append(f"{oid} settles before its due hour")
        route = event.data.get("route")
        route_of[oid] = route
        active_from = eligible[oid].get(route)
        if active_from is None or route not in routes:
            problems["routes"].append(f"{oid} settled via '{route}', a route it may not use")
        elif event.hour < active_from:
            problems["routes"].append(f"{oid} used backup '{route}' before it was active")
        elif not op.route_usable(route, timeline[event.hour]):
            problems["routes"].append(f"{oid} settled in hour {event.hour} via '{route}', which was unusable then")
        if route in routes:
            for sid in routes[route].path:
                used[(event.hour, sid)] += 1
        batch = event.data.get("offsetting_batch")
        if batch is not None:
            in_batch[oid] = batch
            continue
        entries = entries_by_event.get(event.event_id, [])
        flow = _flow(ob.payer in internal, ob.recipient in internal)
        if (len(entries) != 1 or entries[0].reference != oid or entries[0].debit_account != ob.payer
                or entries[0].credit_account != ob.recipient or entries[0].amount != ob.amount or entries[0].kind != flow):
            problems["settlements"].append(f"{oid}: the settlement is not matched by exactly one cash movement "
                                           "from payer to recipient for its amount")

    for oid, batch in in_batch.items():
        event = batches.get(batch)
        if event is None or event.hour != settled_at[oid] or oid not in event.data.get("obligations", ()):
            problems["offsetting"].append(f"{oid} claims offsetting batch {batch}, which does not list it in that hour")

    for (hour, sid), count in used.items():
        if hour < len(timeline):
            cap = timeline[hour][sid].capacity
            if cap is not None and count > cap:
                problems["capacity"].append(f"{sid} processed {count} payments in hour {hour} with capacity {cap}")
    for hour, snapshot in enumerate(hours):
        recorded = {sid: n for sid, n in snapshot.service_used.items() if n}
        expected = {sid: n for (h, sid), n in used.items() if h == hour}
        if recorded != expected:
            problems["capacity"].append(f"recorded service usage in hour {hour} differs from the settlements")
            break

    # ------------------------------------------------------------------ offsetting
    clearing = f"clearing:{offsetting.id}" if offsetting else None
    for number, event in sorted(batches.items(), key=lambda kv: (kv[0] is None, kv[0] or 0)):
        if offsetting is None:
            problems["offsetting"].append(f"offsetting batch {number} without an applied offsetting intervention")
            break
        listed = list(event.data.get("obligations", ()))
        if any(oid not in obligations or in_batch.get(oid) != number for oid in listed):
            problems["offsetting"].append(f"batch {number} lists a payment that did not settle in it")
            continue
        net: dict[str, int] = defaultdict(int)
        outside: dict[str, int] = {}
        for oid in listed:
            ob = obligations[oid]
            net[ob.payer] -= ob.amount
            if ob.recipient in internal:
                net[ob.recipient] += ob.amount
            else:
                outside[oid] = ob.amount
        if {k: v for k, v in net.items()} != dict(event.data.get("net_positions", {})):
            problems["offsetting"].append(f"batch {number}: net positions do not follow from its payments")
        gross = sum(obligations[oid].amount for oid in listed)
        paid_in = sum(-v for v in net.values() if v < 0)
        if event.data.get("gross_value") != gross or event.data.get("net_value") != paid_in:
            problems["offsetting"].append(f"batch {number}: gross or net value does not match its payments")
        moves = entries_by_event.get(event.event_id, [])
        debits = {e.debit_account: e.amount for e in moves if e.kind == "offset_debit" and e.credit_account == clearing}
        credits = {e.credit_account: e.amount for e in moves if e.kind == "offset_credit" and e.debit_account == clearing}
        external = {e.reference: e.amount for e in moves if e.kind == "external_outflow" and e.debit_account == clearing}
        if (debits != {p: -v for p, v in net.items() if v < 0} or credits != {p: v for p, v in net.items() if v > 0}
                or external != outside or len(moves) != len(debits) + len(credits) + len(external)):
            problems["offsetting"].append(f"batch {number}: its cash movements do not match its net positions")
        elif sum(debits.values()) != sum(credits.values()) + sum(external.values()):
            problems["offsetting"].append(f"batch {number}: the clearing account does not net to zero")

    # ---------------------------------------------------------------------- credit
    facilities = {f.participant: (f.limit, iv.available_from_hour, f"credit:{iv.id}")
                  for iv in credit_lines for f in iv.facilities}
    outstanding: dict[str, int] = defaultdict(int)
    peak: dict[str, int] = defaultdict(int)
    drawn_total = repaid_total = 0
    for entry in ledger:
        if entry.kind == "credit_draw":
            who = entry.credit_account
            terms = facilities.get(who)
            if terms is None or entry.debit_account != terms[2]:
                problems["credit"].append(f"entry {entry.entry_id}: a draw without a matching facility")
                continue
            if entry.hour < terms[1]:
                problems["credit"].append(f"entry {entry.entry_id}: {who} drew before the facility opened")
            outstanding[who] += entry.amount
            drawn_total += entry.amount
            peak[who] = max(peak[who], outstanding[who])
            if outstanding[who] > terms[0]:
                problems["credit"].append(f"entry {entry.entry_id}: {who} exceeds its credit limit")
        elif entry.kind == "credit_repayment":
            who = entry.debit_account
            terms = facilities.get(who)
            if terms is None or entry.credit_account != terms[2]:
                problems["credit"].append(f"entry {entry.entry_id}: a repayment without a matching facility")
                continue
            outstanding[who] -= entry.amount
            repaid_total += entry.amount
            if outstanding[who] < 0:
                problems["credit"].append(f"entry {entry.entry_id}: {who} repays more than it drew")
    if {k: v for k, v in result.credit_peak.items() if v} != {k: v for k, v in peak.items() if v}:
        problems["credit"].append("recorded credit peaks differ from the replayed draws")
    for hour, snapshot in enumerate(hours):
        if facilities and snapshot.credit_drawn and any(v < 0 for v in snapshot.credit_drawn.values()):
            problems["credit"].append(f"negative outstanding credit recorded in hour {hour}")
            break

    # ---------------------------------------------------------------------- funding
    expected_funding = Counter((iv.funding_hour, a.participant, a.amount, f"external:{iv.id}")
                               for iv in buffers for a in iv.allocations)
    recorded_funding = Counter((e.hour, e.credit_account, e.amount, e.debit_account)
                               for e in ledger if e.kind == "intervention_funding")
    if expected_funding != recorded_funding:
        problems["funding"].append("buffer payments in the ledger differ from the scenario's buffers")

    # ---------------------------------------------------------------------- outcomes
    if set(result.outcomes) != set(obligations):
        problems["outcomes"].append("the outcomes do not cover exactly the scenario's obligations")
    for oid, ob in obligations.items():
        outcome = result.outcomes.get(oid)
        if outcome is None:
            continue
        settled = settled_at.get(oid)
        if settled is None:
            status, delay, overdue = Status.UNSETTLED_AT_HORIZON, None, horizon - ob.due_hour
            if oid not in unsettled_events:
                problems["outcomes"].append(f"{oid} is unsettled without an unsettled-at-horizon event")
        elif settled == ob.due_hour:
            status, delay, overdue = Status.SETTLED_ON_TIME, 0, 0
        else:
            status, delay, overdue = Status.SETTLED_LATE, settled - ob.due_hour, settled - ob.due_hour
        rebuilt = (status, settled, delay, overdue, route_of.get(oid),
                   oid in route_of and route_of[oid] not in ob.routes, oid in in_batch,
                   ob.amount, ob.payer, ob.recipient, ob.due_hour)
        reported = (outcome.status, outcome.settled_hour, outcome.delay_hours, outcome.overdue_hours, outcome.route_used,
                    outcome.via_backup, outcome.via_offsetting, outcome.amount, outcome.payer, outcome.recipient,
                    outcome.due_hour)
        if rebuilt != reported:
            problems["outcomes"].append(f"{oid}: the reported outcome does not follow from the recorded settlements")
        elif settled is not None and (outcome.settlement_event_id is None
                                      or events[outcome.settlement_event_id - 1].obligation_id != oid):
            problems["outcomes"].append(f"{oid}: the outcome points to a different settlement event")

    # ----------------------------------------------------------------- hourly series
    for hour, snapshot in enumerate(hours):
        overdue = [ob for ob in s.obligations
                   if ob.due_hour <= hour and (settled_at.get(ob.id) is None or settled_at[ob.id] > hour)]
        now = [ob for ob in s.obligations if settled_at.get(ob.id) == hour]
        late = [ob for ob in now if ob.due_hour < hour]
        rebuilt = (len(overdue), sum(ob.amount for ob in overdue), len(now), sum(ob.amount for ob in now),
                   len(late), sum(ob.amount for ob in late))
        reported = (snapshot.overdue_count, snapshot.overdue_value, snapshot.settled_count, snapshot.settled_value,
                    snapshot.settled_late_count, snapshot.settled_late_value)
        if rebuilt != reported:
            problems["hourly series"].append(f"the overdue or settled series in hour {hour} does not rebuild")
            break

    # -------------------------------------------------------------------- totals
    flows = Counter()
    for entry in ledger:
        flows[entry.kind] += entry.amount
    rebuilt_totals = {
        "initial_internal_cash": sum(result.initial_balances.values()),
        "final_internal_cash": sum(balances.values()),
        "external_inflow": flows["external_inflow"],
        "external_outflow": flows["external_outflow"],
        "intervention_funding": flows["intervention_funding"],
        "credit_drawn": drawn_total,
        "credit_repaid": repaid_total,
        "credit_outstanding": drawn_total - repaid_total,
        "obligations_count": len(s.obligations),
        "obligations_value": sum(ob.amount for ob in s.obligations),
    }
    for key, value in rebuilt_totals.items():
        if result.totals.get(key) != value:
            problems["totals"].append(f"reported {key.replace('_', ' ')} differs from the ledger")
    expected_cash = (rebuilt_totals["initial_internal_cash"] + rebuilt_totals["external_inflow"]
                     - rebuilt_totals["external_outflow"] + rebuilt_totals["intervention_funding"]
                     + drawn_total - repaid_total)
    if expected_cash != rebuilt_totals["final_internal_cash"]:
        problems["totals"].append("cash is not conserved within the accounting boundary")

    checks = tuple((name, not found, "; ".join(found[:3])) for name, found in problems.items())
    failures = tuple(f"{name}: {found[0]}" for name, found in problems.items() if found)
    return AuditReport(checks=checks, entries=len(ledger), events=len(events), failures=failures,
                       settlements=len(settled_at))
