"""Plain-language answer to the central question, generated deterministically from one comparison.

    If this service becomes unavailable for twelve hours, which payments are delayed, who
    subsequently runs short of cash, and which intervention reduces the disruption most?

Every sentence is assembled from recorded results (no language model, no estimates).
The paragraphs are Markdown and describe one synthetic run under the model's assumptions.
"""

from __future__ import annotations

from typing import Any

from .analysis import NO_INTERVENTION
from .cascade import Cascade, analyse_cascade
from .compare import Comparison
from .metrics import RANKING_LABELS
from .models import DISCLAIMER, Disruption, Scenario
from .sweep import BackstopResult


def disruption_phrase(d: Disruption, names: dict[str, str]) -> str:
    who = names.get(d.service, d.service)
    if d.duration_hours == 0 and not d.recovery_hours:
        return f"{who} has no outage"
    state = "is unavailable" if d.severity_pct == 100 else f"runs at {100 - d.severity_pct}% capacity"
    text = f"{who} {state} for {d.duration_hours} h from hour {d.start_hour}"
    if d.recovery_hours:
        text += f" (then {d.recovery_hours} h at {d.recovery_capacity_pct}% while recovering)"
    return text


def _join(items: list[str]) -> str:
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]


def _names_list(ids: list[str], names: dict[str, str], extra: dict[str, str] | None = None, limit: int = 5) -> str:
    shown = [names.get(i, i) + (f" ({extra[i]})" if extra and i in extra else "") for i in ids[:limit]]
    if len(ids) > limit:
        shown.append(f"{len(ids) - limit} more")
    return _join(shown)


_GROUP_PHRASES = {
    "settlement rules": "the other settlement rules",
    "timing": "the outage earlier or later",
    "duration": "shorter or longer",
    "liquidity": "lower or higher opening balances",
    "capacity": "less throughput",
    "response delivery": "a later backup or a smaller recovery gain",
    "combined": "combinations of adverse changes",
}


def _tested_phrase(rows: list[dict[str, Any]]) -> str:
    groups = [g for g in _GROUP_PHRASES if any(r["group"] == g for r in rows)]
    return _join([_GROUP_PHRASES[g] for g in groups])


def robustness_paragraph(robust: dict[str, Any]) -> str | None:
    """One Markdown paragraph on whether the leading intervention survives the assumption variants.

    Doing nothing is one of the options compared (analysis.NO_INTERVENTION), so an intervention that makes
    things worse is never presented as the best choice just because the alternatives are worse still.
    """
    rows = robust["variants"]
    if not robust["reference_stress_value"] or len(rows) < 2:
        return None
    labels = robust["labels"]
    n = len(rows)
    tested = _tested_phrase(rows)
    leader = robust.get("configured_leader")
    closing = (" The variants are not weighted; none is treated as more likely than another."
               + ("" if robust.get("joint") else " Changes are tested one at a time unless the combined check is run."))
    if leader is None:
        helped = [r for r in rows if any(v < r["stress_value"] for k, v in r["values"].items() if k != NO_INTERVENTION)]
        text = ("**How robust is this?** In the configured case no tested intervention reduces the disruption, so doing "
                f"nothing is (jointly) best. Across the {n} assumption variants tested ({tested}), some intervention "
                f"helps in {len(helped)}.")
        return text + closing
    s = robust["summary"][leader]
    tolerance = f"{robust['materiality'] * 100:.0f}%"
    text = (f"**How robust is this ranking?** {labels[leader]} stays the most effective, or within {tolerance} of it, "
            f"in {s['practical_wins']} of the {n} assumption variants tested ({tested}).")
    beaten = robust["configured_best_beaten_in"].get(leader, [])
    if beaten:
        cases = [f"{b['label'].lower()} ({_join([labels[w] for w in b['winners']])} does better, by "
                 f"{b['regret_share'] * 100:.0f}% of the configured disruption)" for b in beaten[:3]]
        where = "one variant" if len(beaten) == 1 else f"{len(beaten)} variants"
        text += f" It is beaten in {where}: {'; '.join(cases)}" + (f"; and {len(beaten) - 3} more." if len(beaten) > 3 else ".")
    minimax = robust["minimax_regret"]
    if minimax == leader:
        text += (" Its largest shortfall against the best option in any variant is also the smallest of all options, "
                 "doing nothing included (the minimax-regret choice).")
    elif minimax == NO_INTERVENTION:
        m = robust["summary"][minimax]
        text += (" Counting doing nothing as an option, doing nothing has the smallest worst-case shortfall "
                 f"({m['max_regret_share'] * 100:.0f}% of the configured disruption at worst, against "
                 f"{s['max_regret_share'] * 100:.0f}% for {labels[leader]}): in some variant every tested intervention "
                 "falls further behind the best option than doing nothing ever does.")
    elif minimax is not None:
        m = robust["summary"][minimax]
        text += (f" The option whose worst shortfall is smallest is {labels[minimax]} "
                 f"({m['max_regret_share'] * 100:.0f}% of the configured disruption at worst, against "
                 f"{s['max_regret_share'] * 100:.0f}% for {labels[leader]}).")
    worse = [k for k, x in robust["summary"].items() if k != NO_INTERVENTION and x["worsens_in"]]
    if worse:
        text += " " + _join([f"{labels[k]} makes the disruption worse in {robust['summary'][k]['worsens_in']} of "
                              f"{robust['summary'][k]['tested']}" for k in worse]) + "."
    return text + closing


def _verb(n: int) -> str:
    return "is" if n == 1 else "are"


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


def briefing(comparison: Comparison, metric: str = "overdue_value_hours", cascade: Cascade | None = None,
             backstop: BackstopResult | None = None, robust: dict[str, Any] | None = None) -> list[str]:
    """Markdown paragraphs answering the central question for ``comparison`` (B = the stress run).

    Every causal statement is checked payment by payment against run A (the same scenario with no disruption):
    a delay is attributed to the disruption only if the payment is later in B than in A, and a mechanism is
    named only where blocking records in those extra hours show it (cyberliquidity.cascade).
    """
    stress_run = comparison.runs["B"]
    scenario: Scenario = stress_run.scenario
    names = scenario.names()
    money = scenario.currency.format
    A, B = comparison.summaries["A"], comparison.summaries["B"]
    cascade = cascade or analyse_cascade(stress_run, comparison.runs["A"])
    c = cascade.summary()
    paragraphs: list[str] = []

    active = [d for d in stress_run.effective_disruptions if d.duration_hours or d.recovery_hours]
    phrase = _join([disruption_phrase(d, names) for d in stress_run.effective_disruptions])
    total = B["obligations_count"]
    late, unsettled = B["late_count"], B["unsettled_count"]
    detail = f"{late} settle late" + (f" and {unsettled} are still unsettled when the {scenario.horizon_hours}-hour horizon ends"
                                      if unsettled else "")
    if B["delayed_count"] == 0:
        opening = (f"**If** {phrase}, **no payment is delayed**" if active else
                   "**Nothing is disrupted in this run, and no payment is delayed**")
        paragraphs.append(f"{opening}: every one of the {total} obligations settles on time, so there is nothing for an "
                          "intervention to reduce.")
        paragraphs.append(f"_{DISCLAIMER}_")
        return paragraphs
    if not active:
        paragraphs.append(f"**Nothing is disrupted in this run, yet {B['delayed_count']} of {total} payments are delayed** "
                          f"({money(B['delayed_value'])}): {detail}. These delays come from the scenario itself (for "
                          "example too little cash or capacity), not from an outage.")
    else:
        text = (f"**If** {phrase}, **{B['delayed_count']} of {total} payments are delayed** ({money(B['delayed_value'])}): "
                f"{detail}.")
        worse, pre = c["worse_count"], c["pre_existing_count"]
        if A["delayed_count"] == 0:
            text += " Without the disruption every payment settles on time."
        elif worse == 0:
            text += (" **The disruption delays none of them further:** each one is at least as late without it, so these "
                     "are pre-existing delays.")
        elif pre:
            text += (f" {worse} of them {'is' if worse == 1 else 'are'} later than without the disruption; {pre} "
                     f"{'is' if pre == 1 else 'are'} at least as late without it (pre-existing).")
        else:
            text += f" Without the disruption {A['delayed_count']} would be delayed, none of them later than here."
        paragraphs.append(text)

    parts = []
    if c["direct_count"]:
        n = c["direct_count"]
        parts.append(f"{n} ({money(c['direct_value'])}) {_verb(n)} held up **directly**: in the hours "
                     f"{'it is' if n == 1 else 'they are'} later than without the disruption, every route "
                     f"{'it' if n == 1 else 'they'} may use needs a service that the disruption takes down or slows.")
    if c["congestion_count"]:
        n = c["congestion_count"]
        parts.append(f"{n} ({money(c['congestion_value'])}) {'waits' if n == 1 else 'wait'} for **route capacity** that "
                     "other payments use first (for example the backlog after the outage).")
    if c["propagated_count"]:
        n, depth = c["propagated_count"], c["max_generation"] or 1
        parts.append(f"{n} more ({money(c['propagated_value'])}) {_verb(n)} held up **by contagion**: the payer is short of "
                     "cash while money owed to it is late because of the disruption, up to "
                     f"{_plural(depth, 'step')} away from a direct delay.")
    if c["unexplained_count"]:
        n = c["unexplained_count"]
        parts.append(f"{n} ({money(c['unexplained_value'])}) {_verb(n)} later than without the disruption, but no recorded "
                     "block links " + ("it" if n == 1 else "them") + " to it (for example because the payment order changed).")
    if parts:
        paragraphs.append("Of the payments the disruption delays, " + " ".join(parts)
                          + " Each link is a recorded wait, checked hour by hour against the run without the disruption; "
                            "it is evidence, not proof that one delay alone caused another.")

    short = cascade.cash_short()
    if short:
        first = {p: f"from hour {cascade.participants[p].first_cash_short_hour}" for p in short}
        ordered = sorted(short, key=lambda p: (cascade.participants[p].first_cash_short_hour, p))
        text = (f"**{len(short)} participant{'s' if len(short) != 1 else ''} run{'s' if len(short) == 1 else ''} short of "
                f"cash**: {_names_list(ordered, names, first)}.")
        already = [p for p in short if cascade.participants[p].cash_short_in_baseline]
        if already:
            longer = [p for p in already if cascade.participants[p].extra_cash_short_hours]
            who = (("It is" if len(short) == 1 else "All of them are") if len(already) == len(short) else
                   f"{len(already)} of them {'is' if len(already) == 1 else 'are'}")
            text += (f" {who} short of cash without the disruption too (pre-existing underfunding)"
                     + (f"; the disruption keeps {len(longer)} of these short for longer" if longer and active else "") + ".")
        indirect = cascade.indirectly_affected()
        if indirect and len(indirect) == len(short):
            one = len(short) == 1
            text += (f" None of them had a payment held at a service the disruption affected: the shortfall reached "
                     f"{'it' if one else 'them'} through money owed to {'it' if one else 'them'} that the disruption "
                     "delayed.")
        elif indirect:
            text += (f" {len(indirect)} of them never had a payment held at a service the disruption affected: the "
                     "shortfall reached them through money owed to them that the disruption delayed.")
        paragraphs.append(text)
    else:
        paragraphs.append("**No participant is short of cash at the end of any hour**: every delayed payment is held at "
                          "a route.")

    ranking = comparison.ranking(metric)
    if ranking:
        label = RANKING_LABELS.get(metric, metric)

        def item(row: dict[str, Any]) -> str:
            name = comparison.labels[row["run"]].replace("C · ", "").split(" (")[0]
            pct = row["reduction_pct"]
            if pct is None:
                return name
            if row["reduction"] < 0:
                return f"{name} (**{abs(pct):.0f}% higher**)"
            return f"{name} ({pct:.0f}% lower)" if row["reduction"] > 0 else f"{name} (no change)"

        best = ranking[0]
        text = f"**Most effective single intervention in this run** (by {label}): {item(best)}"
        if len(ranking) > 1:
            text += ", then " + _join([item(r) for r in ranking[1:]])
        text += "."
        if best["reduction_pct"] is not None and best["reduction_pct"] <= 0:
            text = (f"**None of the tested interventions reduces the {label}** in this run, so doing nothing is as good as "
                    "any of them; see the evidence for why (for example a backup that shares the failed dependency).")
        buffer_key = next((k for k, iv in comparison.interventions.items() if iv.type == "liquidity_buffer"), None)
        credit_key = next((k for k, iv in comparison.interventions.items() if iv.type == "credit_line"), None)
        if buffer_key and credit_key:
            sb, sc = comparison.summaries[buffer_key], comparison.summaries[credit_key]
            if sb[metric] == sc[metric] and sc["credit_peak_total"] < sb["intervention_funding"]:
                text += (f" The credit line matches the buffer's result while drawing at most "
                         f"{money(sc['credit_peak_total'])} instead of pre-funding {money(sb['intervention_funding'])}.")
        offset_key = next((k for k, iv in comparison.interventions.items() if iv.type == "offsetting"), None)
        if offset_key:
            so = comparison.summaries[offset_key]
            if so["offsetting_batches"]:
                text += (f" Offsetting settled {so['settled_via_offsetting_count']} queued payment(s) worth "
                         f"{money(so['offsetting_gross_value'])} with only {money(so['offsetting_net_value'])} of cash "
                         "moving net: part of the delay was gridlock (payments waiting for each other), not a lack of money.")
            elif B["blocked_cash_count"]:
                text += (" The configured offsetting rule found no batch to settle. It is a greedy search that tests one "
                         "candidate set of queued payments per hour, so other sets might still offset: this does not show "
                         "that there was no gridlock.")
        reserve_key = next((k for k, iv in comparison.interventions.items() if iv.type == "priority_reserve"), None)
        if reserve_key:
            sr = comparison.summaries[reserve_key]
            if sr[metric] > B[metric]:
                before, after = B["urgent_delayed_count"], sr["urgent_delayed_count"]
                urgent = (f"it does not reduce the number of delayed priority-1 payments ({after} of {sr['urgent_count']})"
                          if after == before else
                          f"delayed priority-1 payments {'fall' if after < before else 'rise'} from {before} to {after}")
                text += (f" Holding back routine payments to protect payroll and tax makes the {label} **worse**, and "
                         f"{urgent}.")
        packages = comparison.ranking(metric, include_packages=True)
        top = packages[0] if packages else None
        if top and top["run"].startswith("P:") and top["value"] < best["value"]:
            x = comparison.interaction(top["run"], metric)
            text += (f" Combining {comparison.labels[top['run']].replace('C · ', '').lower()} does better still "
                     f"({x['combined_pct']:.0f}% lower; {x['verdict']}).")
        paragraphs.append(text)

    if robust is not None and robust.get("metric") == metric:
        robust_text = robustness_paragraph(robust)
        if robust_text:
            paragraphs.append(robust_text)

    if backstop is not None and backstop.allocation:
        funded = sorted(backstop.allocation, key=lambda p: (-backstop.allocation[p], p))
        remaining = backstop.remaining_text(money)
        paragraphs.append(
            f"**What liquidity does here:** {money(backstop.total_allocation)} of hour-0 pre-funding, targeted at "
            f"{_names_list(funded, names, {p: money(backstop.allocation[p]) for p in funded})}, reproduces the schedule "
            "of the same run with an unlimited credit line." + (" " + remaining if remaining else ""))
    elif backstop is not None and backstop.reference_delayed_count:
        paragraphs.append("**What liquidity does here:** no pre-funding is needed to reproduce the schedule with an "
                          "unlimited credit line, because cash never decides when a payment settles in this run. "
                          + backstop.remaining_text(money))
    paragraphs.append(f"_{DISCLAIMER} Overdue value is not economic loss, and a temporary shortfall is not insolvency._")
    return paragraphs
