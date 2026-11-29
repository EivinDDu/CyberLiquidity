"""Contagion structure of one run, judged payment by payment against the undisrupted baseline.

Two questions are kept apart (docs/MODEL.md section 6.5):

1. **Did the disruption delay this payment?** The *baseline* is the same scenario with no
   disruption and no intervention. A payment's *extra delay* is the hours it is overdue in
   the run minus the hours it is overdue in the baseline. The two runs differ only by the
   disruption (and the intervention, if any) and the engine is deterministic, so a positive
   extra delay is an effect of that difference within the model's rules. A payment that is
   at least as late in the baseline is **pre-existing**: the disruption added nothing to it.

2. **Through which mechanism?** Read only from the blocking records in the hours of extra
   delay (the hours in which the baseline had already settled the payment):

   * **direct**: every route was blocked, at least one by a service the disruption made
     unavailable or slower in that hour;
   * **congestion**: every route was blocked, but only by throughput limits the disruption
     did not reduce, used up by other payments (for example the backlog after an outage);
   * **propagated (step k)**: blocked by insufficient cash while the payer was owed a
     payment that, in that same hour, the baseline had already settled and the run had not,
     and that payment was itself attributed (direct, congestion or propagated) from that
     hour or earlier: a time-respecting chain of k such links back to a step-0 delay;
   * **unexplained**: later than in the baseline, but no recorded block in its extra hours
     links it to the disruption (for example because a payment order changed).

A link "u -> v at hour h" is recorded evidence that v waited for u, not a proof that u alone
caused v's delay; only the baseline comparison in (1) is a demonstrated effect, and only of
the disruption as a whole. Generations are shortest time-respecting paths, so cycles of
mutual waiting (gridlock) cannot inflate them.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from .engine import Reason, SimulationResult, simulate

KINDS = ("direct", "congestion", "propagated", "unexplained", "pre_existing")
ATTRIBUTED = ("direct", "congestion", "propagated")  # extra delay with recorded evidence linking it to the disruption
KIND_LABELS = {
    "direct": "Direct: held at a service the disruption took down or slowed",
    "congestion": "Congestion: capacity used up by other payments (for example the backlog after the outage)",
    "propagated": "Propagated: payer short of cash while money owed to it was late because of the disruption",
    "unexplained": "Later than without the disruption, with no recorded link to it",
    "pre_existing": "Pre-existing: at least as late without the disruption",
}
KIND_SHORT = {
    "direct": "direct", "congestion": "congestion", "propagated": "propagated", "unexplained": "unexplained",
    "pre_existing": "pre-existing",
}

_UNAVAILABLE = Reason.SERVICE_UNAVAILABLE.value
_CAPACITY = Reason.CAPACITY_EXHAUSTED.value


@dataclass(frozen=True)
class CascadeLink:
    """Payment ``child`` was cash-blocked in ``hour`` while its payer was owed ``parent``, which the baseline had
    already settled by then. Only links whose parent was attributed by that hour are kept."""

    parent: str
    child: str
    hour: int


@dataclass(frozen=True)
class CascadeNode:
    obligation_id: str
    payer: str
    recipient: str
    amount: int
    purpose: str
    kind: str
    generation: int | None  # 0 for direct and congestion, k for propagated, None otherwise
    parents: tuple[str, ...]  # attributed payments it waited for (propagated only)
    overdue_hours: int
    status: str
    root_services: tuple[str, ...] = ()  # services named in the first block that counts as evidence
    baseline_overdue_hours: int = 0
    baseline_status: str = ""
    attributed_from: int | None = None  # first hour in which the evidence for ``kind`` holds
    disruption_hours: int = 0  # hours of extra delay blocked at a disrupted service
    congestion_hours: int = 0  # hours of extra delay blocked only by capacity the disruption did not reduce
    cash_hours: int = 0  # hours of extra delay with insufficient cash
    waiting_hours: int = 0  # ... of which the payer was owed a payment the disruption had delayed
    cash_blocked_in_baseline: bool = False  # the same payment also waited for cash without the disruption

    @property
    def value_hours(self) -> int:
        return self.amount * self.overdue_hours

    @property
    def extra_overdue_hours(self) -> int:
        return self.overdue_hours - self.baseline_overdue_hours

    @property
    def extra_value_hours(self) -> int:
        return self.amount * max(0, self.extra_overdue_hours)

    @property
    def worse(self) -> bool:
        """Later than in the baseline: the disruption (with any intervention) added delay to it."""
        return self.extra_overdue_hours > 0


@dataclass(frozen=True)
class ParticipantExposure:
    participant: str
    cash_short: bool
    first_cash_short_hour: int | None
    cash_short_hours: int
    largest_shortfall: int | None
    route_blocked: bool  # at least one of its own payments was held by an operational reason (any cause)
    indirect: bool  # reached only through money owed to it (see Cascade.indirectly_affected)
    generation: int | None  # earliest generation among its attributed outgoing payments
    delayed_out_count: int
    delayed_out_value: int
    direct_out_count: int
    propagated_out_count: int
    delayed_in_count: int
    delayed_in_value: int
    min_balance: int
    cash_short_in_baseline: bool = False  # pre-existing underfunding: short of cash without the disruption too
    baseline_cash_short_hours: int = 0
    extra_cash_short_hours: int = 0  # hours short of cash in this run but not in the baseline
    route_blocked_by_disruption: bool = False  # one of its payments was held at a service the disruption affected
    waiting_on_late_inflows: bool = False  # short of cash while owed a payment the disruption had delayed
    worse_out_count: int = 0  # outgoing payments later than in the baseline


@dataclass
class Cascade:
    nodes: dict[str, CascadeNode]  # every obligation delayed in this run
    participants: dict[str, ParticipantExposure]
    links: list[dict[str, Any]]  # delayed payments aggregated by (payer, recipient)
    by_generation: list[dict[str, Any]]
    max_generation: int | None
    edges: list[CascadeLink] = field(default_factory=list)  # attributed, time-stamped waiting links
    _children: dict[str, list[str]] = field(default_factory=dict, repr=False)

    def of_kind(self, kind: str) -> list[CascadeNode]:
        return [n for n in self.nodes.values() if n.kind == kind]

    @property
    def direct(self) -> list[CascadeNode]:
        return self.of_kind("direct")

    @property
    def propagated(self) -> list[CascadeNode]:
        return self.of_kind("propagated")

    @property
    def worse(self) -> list[CascadeNode]:
        return [n for n in self.nodes.values() if n.worse]

    def indirectly_affected(self) -> list[str]:
        """Participants whose shortfall reached them through money owed to them: at least one of their payments is
        *propagated*, and none of their payments was ever held at a service the disruption affected."""
        return sorted(p for p, x in self.participants.items() if x.indirect)

    def cash_short(self) -> list[str]:
        return sorted(p for p, x in self.participants.items() if x.cash_short)

    def children(self, obligation_id: str) -> list[str]:
        return list(self._children.get(obligation_id, ()))

    def summary(self) -> dict[str, Any]:
        groups = {k: self.of_kind(k) for k in KINDS}
        worse = self.worse
        extra_vh = sum(n.extra_value_hours for n in worse)
        out: dict[str, Any] = {"delayed_count": len(self.nodes)}
        for kind, group in groups.items():
            out[f"{kind}_count"] = len(group)
            out[f"{kind}_value"] = sum(n.amount for n in group)
        short = self.cash_short()
        out.update({
            "worse_count": len(worse),
            "worse_value": sum(n.amount for n in worse),
            "extra_value_hours": extra_vh,
            "unlinked_count": out["unexplained_count"],  # name used before 0.5
            "unlinked_value": out["unexplained_value"],
            "max_generation": self.max_generation,
            "propagated_value_hours_share": (sum(n.extra_value_hours for n in groups["propagated"]) / extra_vh
                                             if extra_vh else None),
            "cash_short_participants": short,
            "cash_short_in_baseline_participants": sorted(p for p in short if self.participants[p].cash_short_in_baseline),
            "newly_cash_short_participants": sorted(p for p in short if not self.participants[p].cash_short_in_baseline),
            "indirectly_affected_participants": self.indirectly_affected(),
        })
        return out


def _settle_time(outcome, horizon: int) -> int:
    return outcome.settled_hour if outcome.settled_hour is not None else horizon


def analyse_cascade(result: SimulationResult, baseline: SimulationResult | None = None) -> Cascade:
    """Classify every delayed obligation of ``result`` against ``baseline`` (default: the same scenario with no
    disruption and no intervention, simulated here)."""
    if baseline is None:
        from .variants import baseline as baseline_of  # local import: variants imports the operational model

        baseline = simulate(baseline_of(result.scenario))
    if set(baseline.outcomes) != set(result.outcomes):
        raise ValueError("the baseline run must have exactly the same obligations as the run it explains")
    scenario = result.scenario
    horizon = scenario.horizon_hours
    within_step = scenario.settings.liquidity_recycling == "within_step"
    obligations = scenario.obligations_by_id()
    blocks = result.blocks_by_obligation()
    base_blocks = baseline.blocks_by_obligation()
    run_settle = {k: _settle_time(o, horizon) for k, o in result.outcomes.items()}
    base_settle = {k: _settle_time(o, horizon) for k, o in baseline.outcomes.items()}

    # Services the disruption affects in each hour: less capacity in this run than in the baseline.
    disrupted: list[set[str]] = []
    for hour in range(min(len(result.service_status), len(baseline.service_status))):
        now, ref = result.service_status[hour], baseline.service_status[hour]
        disrupted.append({sid for sid, st in now.items()
                          if st.pct < ref[sid].pct
                          or (st.capacity is not None and ref[sid].capacity is not None and st.capacity < ref[sid].capacity)})

    def late_because_of_stress(inflow: str, hour: int) -> bool:
        """``inflow`` is unsettled at the end of ``hour`` in the run, while the baseline had settled it early enough
        to fund payments in ``hour`` (same hour only under within-step recycling)."""
        settled = base_settle[inflow]
        if run_settle[inflow] <= hour or settled >= horizon:
            return False
        return settled < hour or (within_step and settled == hour)

    evidence: dict[str, dict[str, Any]] = {}
    raw_edges: dict[str, list[tuple[str, int]]] = defaultdict(list)  # parent -> [(child, hour)]
    for oid, outcome in result.outcomes.items():
        if not outcome.delayed:
            continue
        base = baseline.outcomes[oid]
        extra = outcome.overdue_hours - base.overdue_hours
        info: dict[str, Any] = {
            "extra": extra, "disruption_hours": 0, "congestion_hours": 0, "cash_hours": 0, "waiting_hours": 0,
            "first_disruption": None, "first_congestion": None, "roots": (), "congestion_roots": (),
            "cash_in_baseline": any(b.cash for b in base_blocks.get(oid, ())),
        }
        evidence[oid] = info
        if extra <= 0:
            continue
        window = range(max(base_settle[oid], outcome.due_hour), run_settle[oid])
        for record in blocks.get(oid, ()):
            hour = record.hour
            if hour not in window:
                continue
            if record.operational:
                hit: list[str] = []
                full: list[str] = []
                hours_disrupted = disrupted[hour] if hour < len(disrupted) else set()
                for check in record.route_checks:
                    if check["status"] not in (_UNAVAILABLE, _CAPACITY):
                        continue
                    services = list(check.get("services", ()))
                    affected = [s for s in services if s in hours_disrupted]
                    if affected:
                        hit.extend(s for s in affected if s not in hit)
                    elif check["status"] == _CAPACITY:
                        full.extend(s for s in services if s not in full)
                if hit:
                    info["disruption_hours"] += 1
                    if info["first_disruption"] is None:
                        info["first_disruption"], info["roots"] = hour, tuple(hit)
                elif full:
                    info["congestion_hours"] += 1
                    if info["first_congestion"] is None:
                        info["first_congestion"], info["congestion_roots"] = hour, tuple(full)
            if record.cash:
                info["cash_hours"] += 1
                late = [inflow for inflow, _ in record.overdue_inflows if late_because_of_stress(inflow, hour)]
                if late:
                    info["waiting_hours"] += 1
                    for inflow in late:
                        raw_edges[inflow].append((oid, hour))

    # Step 0: operational evidence. Then time-respecting breadth-first layers through the waiting links.
    kind: dict[str, str] = {}
    earliest: dict[str, int] = {}
    generation: dict[str, int] = {}
    for oid, info in evidence.items():
        if info["extra"] <= 0:
            kind[oid] = "pre_existing"
        elif info["disruption_hours"]:
            kind[oid], earliest[oid], generation[oid] = "direct", info["first_disruption"], 0
        elif info["congestion_hours"]:
            kind[oid], earliest[oid], generation[oid] = "congestion", info["first_congestion"], 0
    layer = {oid: earliest[oid] for oid in generation}
    depth = 0
    while layer:
        depth += 1
        following: dict[str, int] = {}
        for parent, since in sorted(layer.items()):
            for child, hour in raw_edges.get(parent, ()):
                if hour < since or kind.get(child) in ("direct", "congestion", "pre_existing"):
                    continue
                if child in earliest and earliest[child] <= hour:
                    continue  # already reached at least as early
                if hour < following.get(child, horizon + 1):
                    following[child] = hour
        for child, hour in following.items():
            generation.setdefault(child, depth)
            earliest[child] = min(hour, earliest.get(child, hour))
            kind[child] = "propagated"
        layer = following
        if depth > len(evidence) + 1:  # pragma: no cover - each layer must improve an earliest hour, so this cannot loop
            break
    for oid in evidence:
        kind.setdefault(oid, "unexplained")

    edges = sorted(
        (CascadeLink(parent, child, hour)
         for parent, items in raw_edges.items() if parent in earliest
         for child, hour in items if kind.get(child) == "propagated" and hour >= earliest[parent]),
        key=lambda e: (e.hour, e.child, e.parent),
    )
    first_link: dict[tuple[str, str], CascadeLink] = {}
    for e in edges:
        first_link.setdefault((e.parent, e.child), e)
    edges = sorted(first_link.values(), key=lambda e: (e.hour, e.child, e.parent))
    parents: dict[str, list[str]] = defaultdict(list)
    children: dict[str, list[str]] = defaultdict(list)
    for e in edges:
        parents[e.child].append(e.parent)
        children[e.parent].append(e.child)

    nodes: dict[str, CascadeNode] = {}
    for oid, info in evidence.items():
        outcome, base = result.outcomes[oid], baseline.outcomes[oid]
        k = kind[oid]
        roots = info["roots"] if k == "direct" else info["congestion_roots"] if k == "congestion" else ()
        nodes[oid] = CascadeNode(
            obligation_id=oid, payer=outcome.payer, recipient=outcome.recipient, amount=outcome.amount,
            purpose=obligations[oid].purpose, kind=k, generation=generation.get(oid) if k in ATTRIBUTED else None,
            parents=tuple(sorted(set(parents.get(oid, ())))), overdue_hours=outcome.overdue_hours,
            status=outcome.status.value, root_services=tuple(roots), baseline_overdue_hours=base.overdue_hours,
            baseline_status=base.status.value, attributed_from=earliest.get(oid) if k in ATTRIBUTED else None,
            disruption_hours=info["disruption_hours"], congestion_hours=info["congestion_hours"],
            cash_hours=info["cash_hours"], waiting_hours=info["waiting_hours"],
            cash_blocked_in_baseline=info["cash_in_baseline"],
        )

    max_generation = max((n.generation for n in nodes.values() if n.generation is not None), default=None)
    by_generation: list[dict[str, Any]] = []
    if max_generation is not None:
        for g in range(max_generation + 1):
            group = [n for n in nodes.values() if n.generation == g]
            by_generation.append({"generation": g, "kind": "direct" if g == 0 else "propagated",
                                  "kinds": sorted({n.kind for n in group}, key=KINDS.index),
                                  "count": len(group), "value": sum(n.amount for n in group),
                                  "value_hours": sum(n.value_hours for n in group),
                                  "extra_value_hours": sum(n.extra_value_hours for n in group),
                                  "payers": sorted({n.payer for n in group})})
    for k in ("unexplained", "pre_existing"):
        group = [n for n in nodes.values() if n.kind == k]
        if group:
            by_generation.append({"generation": None, "kind": k, "kinds": [k], "count": len(group),
                                  "value": sum(n.amount for n in group), "value_hours": sum(n.value_hours for n in group),
                                  "extra_value_hours": sum(n.extra_value_hours for n in group),
                                  "payers": sorted({n.payer for n in group})})

    exposure = _exposure(result, baseline, nodes, disrupted)

    grouped: dict[tuple[str, str], list[CascadeNode]] = defaultdict(list)
    for n in nodes.values():
        grouped[(n.payer, n.recipient)].append(n)
    links = [
        {
            "payer": payer,
            "recipient": recipient,
            "count": len(group),
            "value": sum(n.amount for n in group),
            "kinds": sorted({n.kind for n in group}, key=KINDS.index),
            "min_generation": min((n.generation for n in group if n.generation is not None), default=None),
            "max_overdue_hours": max(n.overdue_hours for n in group),
            "extra_value_hours": sum(n.extra_value_hours for n in group),
            "first_hour": min((n.attributed_from for n in group if n.attributed_from is not None), default=None),
            "obligations": sorted(n.obligation_id for n in group),
        }
        for (payer, recipient), group in sorted(grouped.items())
    ]
    return Cascade(nodes, exposure, links, by_generation, max_generation, edges, dict(children))


def _exposure(result: SimulationResult, baseline: SimulationResult, nodes: dict[str, CascadeNode],
              disrupted: list[set[str]]) -> dict[str, ParticipantExposure]:
    by_payer: dict[str, list] = defaultdict(list)
    for record in result.blocks:
        by_payer[record.payer].append(record)
    base_cash_hours: dict[str, set[int]] = defaultdict(set)
    for record in baseline.blocks:
        if record.cash:
            base_cash_hours[record.payer].add(record.hour)
    out_nodes: dict[str, list[CascadeNode]] = defaultdict(list)
    in_nodes: dict[str, list[CascadeNode]] = defaultdict(list)
    for n in nodes.values():
        out_nodes[n.payer].append(n)
        in_nodes[n.recipient].append(n)
    exposure: dict[str, ParticipantExposure] = {}
    for p in result.scenario.participants:
        records = by_payer.get(p.id, [])
        cash = [b for b in records if b.cash]
        cash_hours = {b.hour for b in cash}
        mine = out_nodes.get(p.id, [])
        by_disruption = any(
            b.operational and any(s in disrupted[b.hour] for c in b.route_checks for s in c.get("services", ()))
            for b in records if b.hour < len(disrupted))
        propagated = [n for n in mine if n.kind == "propagated"]
        generations = [n.generation for n in mine if n.generation is not None]
        exposure[p.id] = ParticipantExposure(
            participant=p.id,
            cash_short=bool(cash),
            first_cash_short_hour=min(cash_hours, default=None),
            cash_short_hours=len(cash_hours),
            largest_shortfall=max((b.shortfall for b in cash if b.shortfall is not None), default=None),
            route_blocked=any(b.operational for b in records),
            indirect=bool(propagated) and not by_disruption,
            generation=min(generations) if generations else None,
            delayed_out_count=len(mine),
            delayed_out_value=sum(n.amount for n in mine),
            direct_out_count=sum(1 for n in mine if n.kind == "direct"),
            propagated_out_count=len(propagated),
            delayed_in_count=len(in_nodes.get(p.id, [])),
            delayed_in_value=sum(n.amount for n in in_nodes.get(p.id, [])),
            min_balance=min([result.initial_balances[p.id]] + [h.balances[p.id] for h in result.hours]),
            cash_short_in_baseline=bool(base_cash_hours.get(p.id)),
            baseline_cash_short_hours=len(base_cash_hours.get(p.id, ())),
            extra_cash_short_hours=len(cash_hours - base_cash_hours.get(p.id, set())),
            route_blocked_by_disruption=by_disruption,
            waiting_on_late_inflows=any(n.waiting_hours for n in mine),
            worse_out_count=sum(1 for n in mine if n.worse),
        )
    return exposure
