"""Liquidity diagnostics: the buffer grid search and the liquidity backstop.

``buffer_sweep`` reruns a stressed scenario with each buffer size in a user-supplied
grid and reports the *smallest tested* buffer that achieves a selected outcome. This is
not a proven minimum: a smaller untested amount might also work, and outcomes need not
be monotone in the buffer size. A failed sweep proves nothing either. The only
impossibility it reports is one that follows from route states alone
(``unreachable_by_liquidity``): an obligation that has no usable route in any hour in
which the outcome needs it to settle cannot get there with any amount of money, because
liquidity changes neither service states nor which routes a payment may use.

The cash-unconstrained *reference run* (every payer pre-funded at hour 0 with the total of
its outgoing obligations, which settles exactly like the backstop's non-binding credit line,
docs/MODEL.md section 7.4) is one schedule, not a bound. Funding changes the order in which payments reach scarce
route capacity, so a smaller or differently targeted allocation can settle *more*
payments on time than the reference (docs/MODEL.md section 7.5 has a two-payment
example). Its delays are therefore reported as "still delayed in the reference run", not
as "beyond the reach of liquidity".

``liquidity_backstop`` answers one narrower question exactly: which hour-0 pre-funding per
participant *reproduces the reference schedule*, so that insufficient cash alone never
holds up any of its payments? It runs the stressed scenario once with a non-binding,
on-demand credit line and reads each participant's peak draw. docs/MODEL.md section 7.5
shows that pre-funding exactly these peaks reproduces the credit run (sufficiency). With
``next_step`` recycling the peaks are also the smallest such amounts: one minor unit less
for any participant brings back a cash block for it. With ``within_step`` recycling they
are an upper bound, because a payer can sometimes wait for money arriving later in the
same hour. Both properties are re-checked by extra simulation runs every time. The result
is the funding that reproduces one schedule; it is not the best outcome liquidity can
reach, and not a forecast of real liquidity needs.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from .engine import OPERATIONAL_REASONS, BlockRecord, SimulationResult, Status, simulate, simulate_until
from .metrics import summarize
from .models import (
    BufferAllocation,
    CreditLineIntervention,
    LiquidityBufferIntervention,
    Obligation,
    PriorityReserveIntervention,
    Scenario,
)
from .operational import OperationalModel
from .variants import cash_unconstrained, make_buffer, make_credit_line, outgoing_totals, with_intervention

OUTCOMES = {
    "no_cash_blocking": "No obligation is ever blocked by insufficient cash",
    "selected_payers_on_time": "Every obligation paid by the buffered participants settles on time",
    "priority_on_time": "Every priority-1 obligation (e.g. payroll, tax) settles on time",
    "all_on_time": "Every obligation settles on time",
    "no_unsettled_at_horizon": "No obligation is still unsettled at the horizon",
}


def outcome_achieved(result: SimulationResult, outcome: str, participants: Sequence[str]) -> bool:
    outcomes = result.outcomes.values()
    if outcome == "no_cash_blocking":
        return not any(b.cash for b in result.blocks)
    if outcome == "selected_payers_on_time":
        chosen = set(participants)
        return all(o.status is Status.SETTLED_ON_TIME for o in outcomes if o.payer in chosen)
    if outcome == "priority_on_time":
        return all(o.status is Status.SETTLED_ON_TIME for o in outcomes if o.priority == 1)
    if outcome == "all_on_time":
        return all(o.status is Status.SETTLED_ON_TIME for o in outcomes)
    if outcome == "no_unsettled_at_horizon":
        return all(o.status is not Status.UNSETTLED_AT_HORIZON for o in outcomes)
    raise ValueError(f"unknown outcome '{outcome}'; choose from {sorted(OUTCOMES)}")


def _count(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


def _outcome_hours(outcome: str, ob, horizon: int) -> range | None:
    """The hours in which ``ob`` must settle for ``outcome`` (None: the outcome does not constrain its timing)."""
    if outcome in ("all_on_time", "priority_on_time", "selected_payers_on_time"):
        return range(ob.due_hour, ob.due_hour + 1)  # on time = settled in its due hour (never earlier)
    if outcome == "no_unsettled_at_horizon":
        return range(ob.due_hour, horizon)
    return None  # no_cash_blocking concerns cash, not routes


def unreachable_by_liquidity(result: SimulationResult, outcome: str, participants: Sequence[str] = ()) -> list[dict[str, Any]]:
    """Obligations that no allocation of liquidity can bring to ``outcome`` (a proof under the model's rules).

    An obligation qualifies when, in every hour in which the outcome needs it to settle, none of its eligible
    routes is usable: a service on the route is unavailable or has no capacity at all, or the route (a backup) is
    not yet active. Buffers and credit lines change neither service states nor route eligibility, so this holds
    for every amount and every way of targeting it. Capacity that is merely used up by other payments does not
    qualify, because funding can change which payment reaches it first.
    """
    if outcome not in OUTCOMES:
        raise ValueError(f"unknown outcome '{outcome}'")
    scenario = result.scenario
    horizon = scenario.horizon_hours
    op = OperationalModel(scenario, result.effective_disruptions)
    chosen = set(participants)
    out = []
    for ob in scenario.obligations:
        if outcome == "priority_on_time" and ob.priority != 1:
            continue
        if outcome == "selected_payers_on_time" and ob.payer not in chosen:
            continue
        hours = _outcome_hours(outcome, ob, horizon)
        if hours is None:
            continue
        eligible = result.eligible_routes[ob.id]
        if any(hour >= active and op.route_usable(route, result.service_status[hour])
               for hour in hours for route, active in eligible):
            continue
        out.append({"obligation_id": ob.id, "payer": ob.payer, "recipient": ob.recipient, "amount": ob.amount,
                    "due_hour": ob.due_hour, "routes": [route for route, _ in eligible],
                    "hours_needed": [hours.start, hours.stop - 1]})
    return sorted(out, key=lambda x: (-x["amount"], x["obligation_id"]))


@dataclass(frozen=True)
class SweepPoint:
    amount_each: int
    total_supplied: int
    achieved: bool
    summary: dict[str, Any]


@dataclass(frozen=True)
class SweepResult:
    outcome: str
    outcome_label: str
    participants: tuple[str, ...]
    points: tuple[SweepPoint, ...]
    smallest_achieving: SweepPoint | None
    reference_achieves: bool  # outcome reached in the cash-unconstrained reference run (one schedule, not a bound)
    reference_delayed: tuple[dict[str, Any], ...]  # still delayed in that reference run
    reference_summary: dict[str, Any]
    unreachable: tuple[dict[str, Any], ...] = ()  # provably out of reach of any liquidity (unreachable_by_liquidity)

    @property
    def route_limited(self) -> tuple[dict[str, Any], ...]:  # name used before 0.5
        return self.reference_delayed

    @property
    def provably_unachievable(self) -> bool:
        return bool(self.unreachable)

    def verdict(self, money) -> str:
        if self.smallest_achieving is not None:
            p = self.smallest_achieving
            return (f"Smallest tested buffer achieving the outcome: {money(p.amount_each)} per participant "
                    f"({money(p.total_supplied)} in total). Only the grid values were tested: a smaller amount might "
                    "also work, and outcomes need not be monotone in the amount.")
        if self.unreachable:
            n = len(self.unreachable)
            return (f"No amount of liquidity can achieve this outcome: {_count(n, 'obligation')} "
                    f"{'has' if n == 1 else 'have'} no usable route in the hour(s) in which the outcome needs "
                    f"{'it' if n == 1 else 'them'} to settle (every route is down, has no capacity, or is not "
                    "yet active). This follows from the route states alone, whatever the amounts.")
        text = "No tested buffer achieved this outcome. That does not show that no buffer can."
        if self.reference_achieves:
            return text + (" The cash-unconstrained reference run does achieve it, so try larger amounts or other "
                           "participants.")
        return text + (f" The cash-unconstrained reference run misses it too ({_count(len(self.reference_delayed), 'obligation')} "
                       "still delayed there), but that run is one schedule, not a bound: funding changes which payment "
                       "reaches scarce route capacity first, so other amounts can settle more payments on time "
                       "(docs/MODEL.md section 7.5).")


def buffer_sweep(stressed: Scenario, participants: Sequence[str], grid: Sequence[int],
                 outcome: str = "no_cash_blocking", funding_hour: int = 0) -> SweepResult:
    if outcome not in OUTCOMES:
        raise ValueError(f"unknown outcome '{outcome}'")
    chosen = tuple(dict.fromkeys(participants))
    if not chosen:
        raise ValueError("select at least one participant to buffer")
    points = []
    for amount in sorted({int(a) for a in grid if int(a) >= 0}):
        scenario = stressed if amount == 0 else with_intervention(
            stressed, make_buffer(chosen, amount, funding_hour=funding_hour, id="sweep_buffer"))
        result = simulate(scenario)
        points.append(SweepPoint(amount, amount * len(chosen), outcome_achieved(result, outcome, chosen), summarize(result)))
    smallest = next((p for p in points if p.achieved), None)

    reference = simulate(cash_unconstrained(stressed))
    reference_delayed = tuple(
        {
            "obligation_id": o.obligation_id,
            "payer": o.payer,
            "recipient": o.recipient,
            "amount": o.amount,
            "due_hour": o.due_hour,
            "status": o.status.value,
            "delay_hours": o.delay_hours,
            "operational_reasons": sorted(r for r in o.reason_hours if r in OPERATIONAL_REASONS),
        }
        for o in sorted(reference.outcomes.values(), key=lambda o: (-o.amount, o.obligation_id))
        if o.delayed
    )
    return SweepResult(
        outcome=outcome,
        outcome_label=OUTCOMES[outcome],
        participants=chosen,
        points=tuple(points),
        smallest_achieving=smallest,
        reference_achieves=outcome_achieved(reference, outcome, chosen),
        reference_delayed=reference_delayed,
        reference_summary=summarize(reference),
        unreachable=() if smallest is not None else tuple(unreachable_by_liquidity(reference, outcome, chosen)),
    )


# ------------------------------------------------------------ exact backstop

BACKSTOP_ID = "backstop_credit"


@dataclass(frozen=True)
class BackstopResult:
    participants: tuple[str, ...]  # covered by the diagnostic (non-binding) credit line
    rows: tuple[dict[str, Any], ...]  # one per participant that drew on the credit line, largest allocation first
    peaks: dict[str, int]  # peak draw per participant on the non-binding credit line
    allocation: dict[str, int]  # smallest pre-funding found per participant (verified, see verdict)
    credit_summary: dict[str, Any]
    stress_summary: dict[str, Any]
    verified_sufficient: bool  # the allocation reproduces the reference (unlimited-credit) schedule
    tight: tuple[str, ...]  # one minor unit less for this participant changes the outcome
    not_tight: tuple[str, ...]
    reference_delayed_count: int  # still delayed in the reference schedule (not necessarily beyond liquidity's reach)
    reference_delayed_value: int
    runs_used: int  # simulation runs started (a repeated trial reuses its earlier run)
    recycling: str = "within_step"
    runs_stopped_early: int = 0  # trial runs abandoned once their outcome could no longer match
    unfixable_count: int = 0  # ... of which no funding can make on time: no usable route in the due hour
    unfixable_value: int = 0

    @property
    def total_peak(self) -> int:
        return sum(self.peaks.values())

    @property
    def total_allocation(self) -> int:
        return sum(self.allocation.values())

    @property
    def all_tight(self) -> bool | None:
        return None if not (self.tight or self.not_tight) else not self.not_tight

    @property
    def route_limited_count(self) -> int:  # name used before 0.5
        return self.reference_delayed_count

    @property
    def route_limited_value(self) -> int:  # name used before 0.5
        return self.reference_delayed_value

    def remaining_text(self, money) -> str:
        """What the reference schedule leaves delayed, and how much of that is provably beyond liquidity."""
        n, stuck = self.reference_delayed_count, self.unfixable_count
        if not n:
            return ""
        text = f"That schedule still leaves {_count(n, 'obligation')} ({money(self.reference_delayed_value)}) delayed."
        if stuck == n:
            text += (f" {'It' if n == 1 else 'They'} cannot be on time with any funding: no route "
                     f"{'it' if n == 1 else 'they'} may use is usable in {'its' if n == 1 else 'their'} due hour.")
        elif stuck:
            text += (f" {stuck} of them ({money(self.unfixable_value)}) cannot be on time with any funding: no route they "
                     "may use is usable in their due hour.")
        rest = n - stuck
        if rest:
            who = ("It waits" if n == 1 else "They wait") if not stuck else ("The other one waits" if rest == 1
                                                                            else f"The other {rest} wait")
            text += (f" {who} for route capacity that other payments use first. Funding that changes which payment "
                     "reaches that capacity first could settle some of these on time, so this schedule is not "
                     "necessarily the best outcome liquidity can reach.")
        return text

    def verdict(self, money) -> str:
        funded = [p for p, v in self.allocation.items() if v > 0]
        if not funded:
            text = ("No pre-funding is needed to reproduce the cash-unconstrained reference schedule: this run already "
                    "settles every payment in the hour it settles with an unlimited credit line.")
            remaining = self.remaining_text(money)
            return text + (" " + remaining if remaining else "")
        text = (f"{_count(len(funded), 'participant')} {'needs' if len(funded) == 1 else 'need'} "
                f"{money(self.total_allocation)} of hour-0 pre-funding in total to "
                "reproduce the cash-unconstrained reference schedule: every payment then settles in the same hour as "
                "with an unlimited credit line for them.")
        if self.verified_sufficient and self.all_tight:
            text += (" Found by search and re-checked by simulation: one minor unit less for any of them changes the "
                     "schedule (a locally smallest allocation; it is not a forecast of real liquidity needs).")
        elif self.verified_sufficient:
            text += (f" Re-checked by simulation; for {len(self.not_tight)} participant(s) a slightly smaller amount "
                     "might also work (outcomes need not be monotone in the amount).")
        if self.total_peak != self.total_allocation:
            text += (f" Peak draws on an unlimited credit line total {money(self.total_peak)}: a credit line is drawn the "
                     "moment a payment is reached in the queue, while pre-funded cash can wait for money arriving "
                     "later in the same hour.")
        remaining = self.remaining_text(money)
        return text + (" " + remaining if remaining else "")


def _allocation_scenario(stressed: Scenario, amounts: dict[str, int], id: str) -> Scenario:
    allocations = tuple(BufferAllocation(participant=p, amount=a) for p, a in sorted(amounts.items()) if a > 0)
    if not allocations:
        return stressed
    return with_intervention(stressed, LiquidityBufferIntervention(
        id=id, allocations=allocations, funding_hour=0,
        funder="Diagnostic pre-funding (outside the accounting boundary)",
        description="Diagnostic: pre-funding found by the liquidity backstop analysis."))


def liquidity_backstop(stressed: Scenario, participants: Sequence[str] | None = None,
                       refine: bool = True, max_passes: int = 3) -> BackstopResult:
    """Smallest hour-0 pre-funding per participant that reproduces the unlimited-liquidity outcome.

    1. Run ``stressed`` with a non-binding on-demand credit line for the covered
       participants (default: everyone with outgoing obligations). Its outcome is the best
       that liquidity for these participants can achieve.
    2. Pre-funding each participant with its peak draw reproduces that outcome exactly
       (docs/MODEL.md section 7.5); this is re-checked by a run.
    3. With ``refine``, each amount is lowered by binary search, keeping the outcome
       identical, and every final amount is re-checked: one minor unit less must change
       the outcome. The result is locally smallest, not necessarily the smallest total.

    Each trial asks only "does this allocation reproduce the credit run?", so a trial run
    is abandoned at the end of the first hour in which the answer is certainly no: a
    payment settles in a different hour than in the credit run, a payment the credit run
    settled in that hour is still queued, or a covered participant is blocked by cash
    alone. A trial whose allocation was already tried reuses that answer. Neither changes
    which allocations are tried or the result; both only save simulation time.
    """
    if any(isinstance(iv, CreditLineIntervention) for iv in stressed.interventions):
        raise ValueError("the backstop diagnostic needs a scenario without an applied credit line")
    if any(isinstance(iv, PriorityReserveIntervention) for iv in stressed.interventions):
        # A reserve rule counts undrawn credit as cover for upcoming protected payments, so a
        # non-binding credit line's peak draws do not bound the cash a pre-funded buffer needs.
        raise ValueError("the backstop diagnostic does not support an applied priority-reserve rule "
                         "(its sufficiency argument assumes payments need only their own amount in cash)")
    limits = outgoing_totals(stressed)
    if participants is not None:
        chosen = set(participants)
        limits = {p: v for p, v in limits.items() if p in chosen}
    recycling = stressed.settings.liquidity_recycling
    stress_result = simulate(stressed)
    runs = 1
    if not limits:
        summary = summarize(stress_result)
        unfixable = _cannot_be_on_time(stress_result, [o for o in stress_result.outcomes.values() if o.delayed])
        return BackstopResult((), (), {}, {}, summary, summary, True, (), (), summary["delayed_count"],
                              summary["delayed_value"], runs, recycling, 0, len(unfixable), sum(o.amount for o in unfixable))
    credit_run = simulate(with_intervention(stressed, make_credit_line(
        limits, available_from_hour=0, id=BACKSTOP_ID,
        provider="Diagnostic credit line (non-binding limit)",
        description="Diagnostic only: limits equal each participant's total outgoing obligations.")))
    runs += 1
    peaks = {p: v for p, v in credit_run.credit_peak.items() if v > 0}
    covered = set(limits)
    target = {k: (o.status, o.settled_hour) for k, o in credit_run.outcomes.items()}
    target_hour = {k: o.settled_hour for k, o in credit_run.outcomes.items()}
    stopped = 0
    tried: dict[tuple[tuple[str, int], ...], bool] = {}

    def cannot_match(hour: int, settled: list[Obligation], blocked: list[BlockRecord]) -> bool:
        # Each condition makes the final comparison below fail, so stopping here is exact.
        if any(target_hour[ob.id] != hour for ob in settled):
            return True
        return any(target_hour[b.obligation_id] == hour or (b.cash and not b.operational and b.payer in covered)
                   for b in blocked)

    def sufficient(amounts: dict[str, int]) -> bool:
        nonlocal runs, stopped
        key = tuple(sorted((p, a) for p, a in amounts.items() if a > 0))  # zero amounts fund nothing
        if key in tried:
            return tried[key]
        runs += 1
        result = simulate_until(_allocation_scenario(stressed, amounts, "backstop_prefunding"), cannot_match)
        if result is None:
            stopped += 1
            ok = False
        elif any((o.status, o.settled_hour) != target[k] for k, o in result.outcomes.items()):
            ok = False
        else:
            ok = not any(b.cash and not b.operational and b.payer in covered for b in result.blocks)
        tried[key] = ok
        return ok

    allocation = dict(peaks)
    verified = sufficient(allocation) if peaks else True
    if refine and verified:
        for _ in range(max(1, max_passes)):
            changed = False
            for p in sorted(allocation, key=lambda x: (-allocation[x], x)):
                if allocation[p] == 0:
                    continue
                trial = dict(allocation, **{p: 0})
                if sufficient(trial):
                    allocation[p], changed = 0, True
                    continue
                lo, hi = 0, allocation[p]  # insufficient at lo, sufficient at hi
                while hi - lo > 1:
                    mid = (lo + hi) // 2
                    if sufficient(dict(allocation, **{p: mid})):
                        hi = mid
                    else:
                        lo = mid
                if hi != allocation[p]:
                    allocation[p], changed = hi, True
            if not changed:
                break
        verified = sufficient(allocation)

    tight, not_tight = [], []
    for p in sorted(allocation):
        if allocation[p] > 0:
            (tight if not sufficient(dict(allocation, **{p: allocation[p] - 1})) else not_tight).append(p)

    first_draw: dict[str, int] = {}
    draws: dict[str, int] = {}
    for e in credit_run.events:
        if e.type == "CREDIT_DRAW":
            first_draw.setdefault(e.participant_id, e.hour)
            draws[e.participant_id] = draws.get(e.participant_id, 0) + 1
    rows = tuple(
        {
            "participant": p,
            "allocation": allocation.get(p, 0),
            "peak_draw": peaks[p],
            "first_draw_hour": first_draw.get(p),
            "draws": draws.get(p, 0),
            "stress_cash_blocked_hours": len({b.hour for b in stress_result.blocks if b.payer == p and b.cash}),
            "tight": (p in tight) if allocation.get(p, 0) > 0 else None,
        }
        for p in sorted(peaks, key=lambda p: (-allocation.get(p, 0), -peaks[p], p))
    )
    still = [o for o in credit_run.outcomes.values() if o.delayed]
    unfixable = _cannot_be_on_time(credit_run, still)
    return BackstopResult(
        participants=tuple(sorted(covered)),
        rows=rows,
        peaks=dict(sorted(peaks.items())),
        allocation={p: v for p, v in sorted(allocation.items()) if v > 0},
        credit_summary=summarize(credit_run),
        stress_summary=summarize(stress_result),
        verified_sufficient=verified,
        tight=tuple(tight),
        not_tight=tuple(not_tight),
        reference_delayed_count=len(still),
        reference_delayed_value=sum(o.amount for o in still),
        runs_used=runs,
        recycling=recycling,
        runs_stopped_early=stopped,
        unfixable_count=len(unfixable),
        unfixable_value=sum(o.amount for o in unfixable),
    )


def _cannot_be_on_time(result: SimulationResult, delayed) -> list:
    """The delayed obligations that no funding can make on time (see ``unreachable_by_liquidity``)."""
    blocked = {x["obligation_id"] for x in unreachable_by_liquidity(result, "all_on_time")}
    return [o for o in delayed if o.obligation_id in blocked]
