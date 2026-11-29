"""Permanent regression cases for the external review of v0.4.0: one test per counterexample.

Each test reproduces the review's case and asserts the corrected behaviour: claims are only
made where the model proves them, the configured robustness case is the comparison, exact
replay reproduces the file, the audit catches corrupted results, and units are right.
"""

from __future__ import annotations

import dataclasses
import io
import itertools
import json
import random
import zipfile

import pytest

from cyberliquidity import simulate
from cyberliquidity.analysis import AnchoredPlan, plans_from_candidates, robustness
from cyberliquidity.audit import audit
from cyberliquidity.briefing import briefing
from cyberliquidity.cascade import analyse_cascade
from cyberliquidity.cli import main
from cyberliquidity.compare import compare
from cyberliquidity.explain import Explainer
from cyberliquidity.export import bundle_zip, scenario_digest, verify_bundle
from cyberliquidity.metrics import LOWER_IS_BETTER, METRICS, metric
from cyberliquidity.models import BufferAllocation, Currency, LiquidityBufferIntervention, Scenario
from cyberliquidity.sweep import buffer_sweep, liquidity_backstop, unreachable_by_liquidity
from cyberliquidity.variants import (
    make_buffer,
    make_offsetting,
    observation_window,
    replace,
    stress,
    with_intervention,
)
from tests.conftest import load, tiny

XTS = {"code": "XTS", "minor_units": 0}


def scenario(**overrides) -> Scenario:
    data = {"schema_version": "1.0", "id": "probe", "name": "Probe", "synthetic": True, "currency": XTS,
            "horizon_hours": 4, "external_parties": [], "disruptions": [], "interventions": [],
            "candidate_interventions": []}
    data.update(overrides)
    return Scenario.model_validate(data)


# ------------------------------------------------------------------ 1.1 sweep and backstop


@pytest.fixture(scope="module")
def shared_capacity() -> Scenario:
    """Review 1.1: funding changes which payment reaches a capacity-1 route first."""
    return scenario(
        services=[{"id": "S", "name": "Shared", "kind": "payment_provider", "capacity_per_hour": 1},
                  {"id": "T", "name": "Alternative", "kind": "payment_provider", "capacity_per_hour": 1}],
        routes=[{"id": "shared", "name": "Shared route", "path": ["S"]},
                {"id": "alt", "name": "Alt route", "path": ["T"]}],
        participants=[{"id": "A", "name": "A", "initial_balance": 0}, {"id": "B", "name": "B", "initial_balance": 0}],
        external_parties=[{"id": "X", "name": "Supplier X"}],
        obligations=[{"id": "O1", "payer": "A", "recipient": "X", "amount": 200, "due_hour": 0, "priority": 1,
                      "routes": ["shared", "alt"]},
                     {"id": "O2", "payer": "B", "recipient": "A", "amount": 100, "due_hour": 0, "priority": 2,
                      "routes": ["shared"]}],
    )


def test_less_funding_can_beat_the_cash_unconstrained_schedule(shared_capacity):
    on_time = {each: all(o.status.value == "settled_on_time"
                         for o in simulate(with_intervention(shared_capacity, make_buffer(["A", "B"], each))).outcomes.values())
               for each in (100, 200)}
    assert on_time == {100: True, 200: False}  # not monotone: more money settles fewer payments on time


def test_a_failed_sweep_does_not_claim_impossibility(shared_capacity):
    sweep = buffer_sweep(shared_capacity, ["A", "B"], [0, 200], outcome="all_on_time")
    text = sweep.verdict(str)
    assert sweep.smallest_achieving is None and not sweep.reference_achieves and sweep.unreachable == ()
    assert text.startswith("No tested buffer achieved this outcome. That does not show that no buffer can.")
    assert "No amount of liquidity" not in text and "one schedule, not a bound" in text
    # the untested amount in between does achieve it
    assert buffer_sweep(shared_capacity, ["A", "B"], [0, 100, 200], outcome="all_on_time").smallest_achieving.amount_each == 100


def test_the_backstop_says_it_reproduces_one_reference_schedule(shared_capacity):
    b = liquidity_backstop(shared_capacity)
    text = b.verdict(str)
    assert "reproduce the cash-unconstrained reference schedule" in text
    assert "not necessarily the best outcome liquidity can reach" in text
    assert b.reference_delayed_count == 1 and b.unfixable_count == 0
    for wrong in ("regardless", "whatever the amount", "cannot be on time with any funding"):
        assert wrong not in text


def _random_tiny(seed: int) -> Scenario:
    rnd = random.Random(seed)
    horizon = rnd.randint(3, 5)
    parts = [{"id": f"P{i}", "name": f"P{i}", "initial_balance": rnd.choice([0, 0, 50, 100])}
             for i in range(rnd.randint(2, 3))]
    ids = [p["id"] for p in parts]
    obligations = []
    for k in range(rnd.randint(2, 4)):
        payer = rnd.choice(ids)
        obligations.append({"id": f"O{k}", "payer": payer, "recipient": rnd.choice([x for x in ids if x != payer] + ["X"]),
                            "amount": rnd.choice([50, 100]), "due_hour": rnd.randint(0, horizon - 1),
                            "priority": rnd.randint(1, 3), "routes": rnd.choice([["rs"], ["rt"], ["rs", "rt"]])})
    return scenario(
        horizon_hours=horizon,
        services=[{"id": "S", "name": "Shared", "kind": "payment_provider", "capacity_per_hour": rnd.choice([1, 2, None])},
                  {"id": "T", "name": "Other", "kind": "payment_provider", "capacity_per_hour": rnd.choice([1, None])}],
        routes=[{"id": "rs", "name": "Shared route", "path": ["S"]}, {"id": "rt", "name": "Other route", "path": ["T"]}],
        participants=parts, external_parties=[{"id": "X", "name": "Outside"}], obligations=obligations,
        disruptions=[{"id": "D1", "service": rnd.choice(["S", "T"]), "start_hour": rnd.randint(0, horizon - 1),
                      "duration_hours": rnd.randint(1, horizon), "severity_pct": rnd.choice([50, 100])}],
    )


def test_impossibility_claims_hold_for_every_hour_0_allocation():
    """Exhaustive oracle: amounts and balances are multiples of 50, so funding a participant with 50k + r behaves
    like 50k, and the grid {0, 50, ..., its outgoing total} covers every hour-0 buffer allocation."""
    checked = claims = 0
    for seed in range(300):
        s = _random_tiny(seed)
        result = simulate(s)
        unreachable = {x["obligation_id"] for x in unreachable_by_liquidity(result, "all_on_time")}
        totals = {p.id: sum(o.amount for o in s.obligations if o.payer == p.id) for p in s.participants}
        grids = [range(0, totals[p] + 1, 50) for p in totals]
        achieved_by_some = False
        for amounts in itertools.product(*grids):
            funded = tuple(BufferAllocation(participant=p, amount=a) for p, a in zip(totals, amounts) if a)
            run = s if not funded else with_intervention(s, LiquidityBufferIntervention(id="oracle", allocations=funded))
            outcomes = simulate(run).outcomes
            checked += 1
            assert not [o for o in unreachable if outcomes[o].status.value == "settled_on_time"], (seed, amounts)
            achieved_by_some |= all(o.status.value == "settled_on_time" for o in outcomes.values())
        sweep = buffer_sweep(s, list(totals), [0, 50, 100], outcome="all_on_time")
        if sweep.verdict(str).startswith("No amount of liquidity"):
            claims += 1
            assert not achieved_by_some, seed
        assert bool(unreachable) == bool(sweep.unreachable) or sweep.smallest_achieving is not None
        backstop = liquidity_backstop(s)
        assert backstop.unfixable_count <= len(unreachable) or not backstop.reference_delayed_count, seed
    assert checked > 3_000 and claims > 50  # about 3,000 allocations; both kinds of case occur


# ------------------------------------------------------------------ 1.2 exact replay


@pytest.fixture(scope="module")
def file_with_more() -> Scenario:
    """Review 1.2: two disruptions and applied interventions, which the v0.4 app silently dropped."""
    three = json.loads((load("three_participant.json")).model_dump_json())
    three["id"] = "probe-two"
    three["disruptions"] = three["disruptions"] + [
        {"id": "D2", "service": "provider_b", "start_hour": 2, "duration_hours": 4, "severity_pct": 100,
         "recovery_hours": 2, "recovery_capacity_pct": 35, "description": "Second provider down"}]
    three["interventions"] = [dict(three["candidate_interventions"][0], id="file_buffer"),
                              {"type": "offsetting", "id": "file_offsetting", "active_from_hour": 0}]
    return Scenario.model_validate(three)


def test_exact_comparison_replays_the_file(file_with_more):
    exact = compare(file_with_more, [], exact=True)
    assert exact.runs["B"].digest() == simulate(file_with_more).digest()
    assert exact.runs["B"].scenario == file_with_more
    default = compare(file_with_more, [])
    assert default.runs["B"].scenario == stress(file_with_more)  # comparison mode removes applied interventions
    assert default.runs["B"].scenario.disruptions == file_with_more.disruptions  # ... but keeps every disruption


def test_an_exported_run_reproduces_its_digests(file_with_more, tmp_path, capsys):
    c = compare(file_with_more, [], exact=True)
    data = bundle_zip(c.runs, c.labels)
    assert verify_bundle(data) == []
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        document = json.loads(archive.read("cyberliquidity_bundle/manifest.json"))
        text = archive.read("cyberliquidity_bundle/B/scenario.json").decode()
    replayed = Scenario.model_validate_json(text)
    assert scenario_digest(replayed) == document["runs"]["B"]["scenario_digest"]
    assert simulate(replayed).digest() == document["runs"]["B"]["results_digest"]
    bundle = tmp_path / "bundle.zip"
    bundle.write_bytes(data)
    assert main(["verify", str(bundle)]) == 0
    assert "2 of 2 runs reproduced exactly" in capsys.readouterr().out


def test_bundle_hashes_detect_an_edited_file(three):
    c = compare(three)
    data = bundle_zip(c.runs, c.labels)
    source, out = zipfile.ZipFile(io.BytesIO(data)), io.BytesIO()
    with zipfile.ZipFile(out, "w") as target:
        for info in source.infolist():
            content = source.read(info)
            if info.filename == "cyberliquidity_bundle/B/obligations.csv":
                content = content.replace(b"settled_late", b"settled_on_time")
            target.writestr(info, content)
    assert verify_bundle(out.getvalue()) == ["B/obligations.csv was changed"]
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        sums = archive.read("cyberliquidity_bundle/SHA256SUMS").decode().splitlines()
        listed = json.loads(archive.read("cyberliquidity_bundle/manifest.json"))["files_sha256"]
    assert sums == [f"{digest}  {name}" for name, digest in listed.items()]


def _forged(data: bytes, name: str, old: bytes, new: bytes) -> bytes:
    """The bundle with one file edited and every SHA-256 recomputed, as a deliberate forger would do."""
    import hashlib

    with zipfile.ZipFile(io.BytesIO(data)) as source:
        files = {i.filename.removeprefix("cyberliquidity_bundle/"): source.read(i) for i in source.infolist()}
    assert old in files[name]
    files[name] = files[name].replace(old, new)
    manifest = json.loads(files["manifest.json"])
    manifest["files_sha256"] = {n: hashlib.sha256(files[n]).hexdigest() for n in manifest["files_sha256"]}
    files["manifest.json"] = json.dumps(manifest, indent=2, sort_keys=True).encode() + b"\n"
    files["SHA256SUMS"] = "".join(f"{d}  {n}\n" for n, d in manifest["files_sha256"].items()).encode()
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as target:
        for n, content in files.items():
            target.writestr(f"cyberliquidity_bundle/{n}", content)
    return out.getvalue()


def test_verify_catches_an_edited_table_even_with_recomputed_hashes(three, tmp_path, capsys):
    c = compare(three)
    forged = _forged(bundle_zip(c.runs, c.labels), "B/obligations.csv", b"settled_late", b"settled_on_time")
    assert verify_bundle(forged) == []  # the hash list alone is fooled
    bundle = tmp_path / "forged.zip"
    bundle.write_bytes(forged)
    assert main(["verify", str(bundle)]) == 1
    out = capsys.readouterr().out
    assert "B                            DIFFERENT: differs from a fresh run: obligations.csv" in out
    assert "A                            reproduced" in out


def test_verify_fails_on_an_edited_bundle_and_refuses_what_is_not_one(three, tmp_path, capsys):
    c = compare(three)
    source, out = zipfile.ZipFile(io.BytesIO(bundle_zip(c.runs, c.labels))), io.BytesIO()
    with zipfile.ZipFile(out, "w") as target:
        for info in source.infolist():
            content = source.read(info)
            if info.filename == "cyberliquidity_bundle/B/scenario.json":  # an edited input no longer reproduces
                content = content.replace(b'"initial_balance": 100', b'"initial_balance": 1000')
            target.writestr(info, content)
    edited = tmp_path / "edited.zip"
    edited.write_bytes(out.getvalue())
    assert main(["verify", str(edited)]) == 1
    text = capsys.readouterr().out
    assert "B/scenario.json was changed" in text and "its scenario digest does not match the manifest" in text
    not_a_bundle = tmp_path / "scenario.zip"
    not_a_bundle.write_text("{}")
    for path in (not_a_bundle, tmp_path, tmp_path / "missing.zip"):
        with pytest.raises(SystemExit) as stop:
            main(["verify", str(path)])
        assert stop.value.code == 2
    assert "Bundle not checked" in capsys.readouterr().err


# ---------------------------------------------------------- 1.3 explanations without invented causes


def test_case_a_no_disruption_means_no_disruption_story():
    s = scenario(services=[{"id": "S", "name": "Provider", "kind": "payment_provider"}],
                 routes=[{"id": "r", "name": "Route", "path": ["S"]}],
                 participants=[{"id": "A", "name": "A", "initial_balance": 0}, {"id": "B", "name": "B", "initial_balance": 0}],
                 obligations=[{"id": "O1", "payer": "A", "recipient": "B", "amount": 100, "due_hour": 0, "routes": ["r"]}])
    text = " ".join(briefing(compare(s, [])))
    assert "Nothing is disrupted in this run" in text and "not from an outage" in text
    assert "pre-existing underfunding" in text
    for invented in ("delayed incoming money", "contagion", "directly", "owed to it"):
        assert invented not in text


@pytest.fixture(scope="module")
def late_outage() -> Scenario:
    """Review 1.3 case B: the outage starts at hour 2, after both shortages already exist."""
    return scenario(services=[{"id": "S", "name": "Provider", "kind": "payment_provider"}],
                    routes=[{"id": "r", "name": "Route", "path": ["S"]}],
                    participants=[{"id": p, "name": p, "initial_balance": 0} for p in "ABC"],
                    obligations=[{"id": "O1", "payer": "A", "recipient": "B", "amount": 100, "due_hour": 0, "routes": ["r"]},
                                 {"id": "O2", "payer": "B", "recipient": "C", "amount": 100, "due_hour": 0, "routes": ["r"]}],
                    disruptions=[{"id": "D1", "service": "S", "start_hour": 2, "duration_hours": 2}])


def test_case_b_an_outage_after_the_shortfall_is_not_blamed(late_outage):
    c = compare(late_outage, [])
    assert c.summaries["A"]["overdue_value_hours"] == c.summaries["B"]["overdue_value_hours"] == 800
    cascade = analyse_cascade(c.runs["B"], c.runs["A"])
    assert {k: n.kind for k, n in cascade.nodes.items()} == {"O1": "pre_existing", "O2": "pre_existing"}
    assert cascade.summary()["worse_count"] == 0 and cascade.edges == []
    text = " ".join(briefing(c))
    assert "The disruption delays none of them further" in text and "pre-existing underfunding" in text
    assert "contagion" not in text and "held up **directly**" not in text
    headline = Explainer(c.runs["B"], c.runs["A"]).explain("O1").headline
    assert "the delay is pre-existing: the disruption did not make it later" in headline


def test_a_real_chain_is_attributed_with_the_hour_of_each_link():
    data = tiny(obligations=[
        {"id": "up", "payer": "P", "recipient": "Q", "amount": 100, "due_hour": 0, "routes": ["r"]},
        {"id": "down", "payer": "Q", "recipient": "X", "amount": 100, "due_hour": 0, "routes": ["r2"]},
    ])
    data["services"].append({"id": "svc2", "name": "Other service", "kind": "payment_provider"})
    data["routes"].append({"id": "r2", "name": "Other route", "path": ["svc2"]})
    data["disruptions"] = [{"id": "D1", "service": "svc", "start_hour": 0, "duration_hours": 3}]
    s = Scenario.model_validate(data)
    c = compare(s, [])
    cascade = analyse_cascade(c.runs["B"], c.runs["A"])
    assert {k: (n.kind, n.generation) for k, n in cascade.nodes.items()} == {"up": ("direct", 0), "down": ("propagated", 1)}
    assert [(e.parent, e.child, e.hour) for e in cascade.edges] == [("up", "down", 0)]
    assert cascade.nodes["down"].attributed_from == 0 and cascade.nodes["down"].waiting_hours == 3


def test_the_cascade_needs_the_same_payments_in_both_runs(late_outage):
    other = replace(late_outage, obligations=late_outage.obligations[:1])
    with pytest.raises(ValueError):
        analyse_cascade(simulate(late_outage), simulate(other))


# ------------------------------------------------------------------ 1.4 robustness = comparison


def test_robustness_keeps_the_target_of_a_faster_recovery(three):
    data = json.loads(three.model_dump_json())
    data["services"].append({"id": "unused", "name": "Unused service", "kind": "other"})
    data["disruptions"] = [{"id": "D1", "service": "unused", "start_hour": 0, "duration_hours": 3},
                           {"id": "D2", "service": "provider_a", "start_hour": 1, "duration_hours": 3}]
    data["candidate_interventions"] = [{"type": "faster_recovery", "id": "fast_d2", "disruption": "D2",
                                        "duration_reduction_hours": 3}]
    s = Scenario.model_validate(data)
    c = compare(s)
    r = robustness(replace(s, disruptions=(), interventions=()), s.disruptions, plans_from_candidates(s))
    assert c.ranking()[0]["reduction_pct"] == 100.0
    assert r["variants"][0]["reduction_pct"] == {"none": 0.0, "fast_d2": 100.0}


@pytest.mark.parametrize("name", ["default_72h.json", "cluster_gridlock_48h.json", "three_participant.json"])
@pytest.mark.parametrize("measure", ["overdue_value_hours", "delayed_count"])
def test_the_configured_case_is_the_comparison(name, measure):
    s = load(name)
    c = compare(s, packages=[])
    r = robustness(replace(s, disruptions=(), interventions=()), s.disruptions, plans_from_candidates(s), metric=measure,
                   joint=True)
    configured = r["variants"][0]["values"]
    assert configured == {"none": c.summaries["B"][measure],
                          **{iv.id: c.summaries[f"C:{iv.id}"][measure] for iv in s.candidate_interventions}}


def test_with_fixed_measures_the_configured_case_is_the_exact_replay(file_with_more):
    plan = AnchoredPlan(lambda sc, d: make_buffer(["A"], 10_000, id="extra"))
    r = robustness(replace(file_with_more, disruptions=(), interventions=()), file_with_more.disruptions,
                   {"extra": plan}, fixed=file_with_more.interventions)
    c = compare(file_with_more, [make_buffer(["A"], 10_000, id="extra")], exact=True)
    assert r["variants"][0]["values"] == {"none": c.summaries["B"]["overdue_value_hours"],
                                          "extra": c.summaries["C:extra"]["overdue_value_hours"]}
    assert r["fixed"] == ["file_buffer", "file_offsetting"]


# ------------------------------------------------------------------ 1.5 greedy offsetting


def test_a_greedy_offsetting_miss_is_not_called_impossible():
    s = scenario(horizon_hours=1, services=[{"id": "s", "name": "Service", "kind": "other", "capacity_per_hour": 2}],
                 routes=[{"id": "r", "name": "Route", "path": ["s"]}],
                 participants=[{"id": "A", "name": "A", "initial_balance": 10}, {"id": "B", "name": "B", "initial_balance": 0},
                               {"id": "C", "name": "C", "initial_balance": 0}],
                 external_parties=[{"id": "X", "name": "X"}],
                 obligations=[{"id": "o1", "payer": "C", "recipient": "B", "amount": 10, "due_hour": 0, "routes": ["r"]},
                              {"id": "o2", "payer": "A", "recipient": "B", "amount": 20, "due_hour": 0, "routes": ["r"]},
                              {"id": "o3", "payer": "B", "recipient": "A", "amount": 10, "due_hour": 0, "routes": ["r"]},
                              {"id": "o4", "payer": "C", "recipient": "X", "amount": 20, "due_hour": 0, "routes": ["r"]}])
    c = compare(s, [make_offsetting(id="offsetting")])
    assert c.summaries["C:offsetting"]["offsetting_batches"] == 0
    # ... although the pair o2 + o3 alone can be offset
    pair = with_intervention(replace(s, obligations=s.obligations[1:3]), make_offsetting(id="offsetting"))
    assert all(o.via_offsetting for o in simulate(pair).outcomes.values())
    effect = " ".join(c.effects["C:offsetting"])
    text = " ".join(briefing(c))
    for words in (effect, text):
        assert "greedy" in words and "does not show that there was no gridlock" in words
        assert "no gridlock to resolve" not in words


# ------------------------------------------------------------------ 2 verification


def _three_stressed():
    return simulate(stress(load("three_participant.json")))


@pytest.mark.parametrize("corrupt", [
    "strip_ledger", "edit_outcome", "settle_in_a_down_hour", "inflate_usage", "drop_funding", "inflate_credit_peak",
    "change_hourly_series", "change_total",
])
def test_corrupted_results_fail_the_audit(corrupt):
    r = _three_stressed() if corrupt not in ("drop_funding", "inflate_credit_peak") else None
    if corrupt == "strip_ledger":  # the review's case: no cash movements, balances reset, settlements kept
        bad = dataclasses.replace(r, ledger=[], hours=[dataclasses.replace(h, balances=dict(r.initial_balances))
                                                       for h in r.hours])
    elif corrupt == "edit_outcome":
        bad = dataclasses.replace(r, outcomes={**r.outcomes, "O1": dataclasses.replace(r.outcomes["O1"], settled_hour=1,
                                                                                         delay_hours=0)})
    elif corrupt == "settle_in_a_down_hour":
        bad = dataclasses.replace(r, events=[dataclasses.replace(e, hour=1)
                                             if e.type == "SETTLEMENT" and e.obligation_id == "O1" else e for e in r.events])
    elif corrupt == "inflate_usage":
        bad = dataclasses.replace(r, hours=[dataclasses.replace(h, service_used={**h.service_used, "provider_b": 99})
                                            if h.hour == 3 else h for h in r.hours])
    elif corrupt == "drop_funding":
        s = load("three_participant.json")
        funded = simulate(with_intervention(stress(s), s.candidate_interventions[0]))
        bad = dataclasses.replace(funded, scenario=stress(s))  # the run claims to have no buffer, but its ledger has one
    elif corrupt == "inflate_credit_peak":
        s = load("default_72h.json")
        credit = simulate(with_intervention(stress(s), next(iv for iv in s.candidate_interventions
                                                            if iv.type == "liquidity_buffer")))
        bad = dataclasses.replace(credit, credit_peak={"meridian": 1})
    elif corrupt == "change_hourly_series":
        bad = dataclasses.replace(r, hours=[dataclasses.replace(h, overdue_count=h.overdue_count + 1)
                                            if h.hour == 2 else h for h in r.hours])
    else:
        bad = dataclasses.replace(r, totals={**r.totals, "external_inflow": r.totals["external_inflow"] + 1})
    report = audit(bad)
    assert not report.ok and report.summary().startswith("Integrity audit FAILED"), corrupt


def test_the_audit_raises_no_false_alarms_on_random_runs_with_interventions():
    from cyberliquidity.generator import random_scenario
    from cyberliquidity.variants import make_credit_line, make_disruption, make_reserve

    for seed in range(40):
        s = random_scenario(seed, obligations=30, horizon=12)
        s = replace(s, disruptions=(make_disruption(s.services[seed % len(s.services)].id, 2, 4),), interventions=())
        parts = [p.id for p in s.participants][:3]
        for iv in (make_buffer(parts, 5_000, 1), make_credit_line(parts, 5_000, 1), make_offsetting(1),
                   make_reserve(None, 1, 6)):
            assert audit(simulate(with_intervention(s, iv))).ok, (seed, iv.type)


def test_the_audit_summary_names_what_it_checked():
    text = audit(_three_stressed()).summary()
    assert text.startswith("Integrity audit passed (12 checks)")
    assert "settlements match their obligations, routes, capacity and cash movements" in text


# ------------------------------------------------------------------ 2 units and rounding


def test_every_ranking_metric_has_one_definition_with_its_unit():
    assert set(LOWER_IS_BETTER) <= set(METRICS)
    eur = Currency(code="EUR", minor_units=2)
    assert metric("delayed_count").format(4, eur) == "4 payments"
    assert metric("overdue_value_hours").format(4, eur) == "0.04 EUR·h"
    assert metric("delayed_value").format(400, eur) == "4.00 EUR"
    with pytest.raises(ValueError):
        metric("not_a_metric")


def test_a_count_is_never_shown_as_money_in_the_report_or_the_heatmap(three):
    from ui import charts
    from ui.charts import RunView
    from ui.report import build_report
    from ui.theme import LIGHT

    c = compare(three)
    r = robustness(replace(three, disruptions=(), interventions=()), three.disruptions, plans_from_candidates(three),
                   metric="delayed_count")
    hover = " ".join(" ".join(row) for row in charts.robustness_heatmap(r, r["labels"], LIGHT, three.currency).data[0].customdata)
    assert "payments against" in hover and "·h" not in hover
    runs = {"A": RunView("A", "A", "baseline", c.runs["A"]), "B": RunView("B", "B", "stress", c.runs["B"])}
    for key in c.intervention_keys():
        runs[key] = RunView(key, c.labels[key], c.interventions[key].type, c.runs[key])
    page = build_report(c, runs, ["A", "B"], briefing(c, "delayed_count"), analyse_cascade(c.runs["B"], c.runs["A"]),
                        None, [], [], "delayed_count", robust=r).decode()
    ranking = page.split("Interventions against the same stressed run")[1].split("</table>")[0]
    assert " payments</td>" in ranking and "·h" not in ranking


@pytest.mark.parametrize(("amount", "minor"), [(0.005, 1), (0.025, 3), (1.005, 101), (2.675, 268), (-0.005, -1),
                                               ("3.335", 334), (12, 1200)])
def test_amounts_round_half_away_from_zero_as_written(amount, minor):
    assert Currency(code="EUR", minor_units=2).to_minor(amount) == minor


def test_rounding_rejects_values_that_are_not_amounts():
    eur = Currency(code="EUR", minor_units=2)
    assert Currency(code="JPY", minor_units=0).to_minor(2.5) == 3
    for bad in (float("nan"), float("inf"), True, "abc"):
        with pytest.raises((TypeError, ValueError)):
            eur.to_minor(bad)


@pytest.mark.parametrize("prefix", ["external:", "credit:", "clearing:"])
def test_party_ids_cannot_take_an_engine_account_name(prefix):
    data = tiny()
    data["participants"][1]["id"] = f"{prefix}q"
    with pytest.raises(ValueError, match="reserved prefix"):
        Scenario.model_validate(data)


# ------------------------------------------------------------------ 3 observation window


def test_a_longer_window_observes_the_same_cohort():
    data = tiny(horizon_hours=4, obligations=[
        {"id": "late", "payer": "P", "recipient": "Q", "amount": 100, "due_hour": 2, "routes": ["r"]}])
    data["disruptions"] = [{"id": "D1", "service": "svc", "start_hour": 2, "duration_hours": 4}]
    s = Scenario.model_validate(data)
    longer = observation_window(s, 8)
    assert longer.obligations == s.obligations and longer.disruptions == s.disruptions and longer.horizon_hours == 8
    assert simulate(s).outcomes["late"].status.value == "unsettled_at_horizon"
    assert simulate(longer).outcomes["late"].settled_hour == 6  # it settles once the outage ends
    with pytest.raises(ValueError):
        observation_window(s, 3)
