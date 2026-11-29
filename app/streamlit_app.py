"""CyberLiquidity - local research interface.

Run from the repository root (venv active):  streamlit run app/streamlit_app.py
(or double-click start.command, or `make app`).

The interface only *configures* runs and *displays* recorded results. All numbers
come from the engine in ``src/cyberliquidity``; nothing shown here is hardcoded.
"""

from __future__ import annotations

import hashlib
import json
import math
import sys
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
try:  # the package is normally installed with `pip install -e .`
    import cyberliquidity  # noqa: F401
except ImportError:  # fallback when running from a fresh checkout
    sys.path.insert(0, str(ROOT / "src"))

import pandas as pd
import streamlit as st
from pydantic import TypeAdapter, ValidationError

from cyberliquidity import DISCLAIMER, Scenario, Status, __version__
from cyberliquidity.analysis import (
    NO_INTERVENTION,
    AnchoredPlan,
    criticality_scan,
    duration_profile,
    impact_surface,
    robustness,
    start_profile,
)
from cyberliquidity.audit import audit
from cyberliquidity.briefing import briefing, disruption_phrase, robustness_paragraph
from cyberliquidity.cascade import KIND_SHORT, analyse_cascade
from cyberliquidity.compare import INTERVENTION_LABELS, compare, run_key
from cyberliquidity.engine import CATEGORIES
from cyberliquidity.explain import Explainer
from cyberliquidity.export import bundle_zip, scenario_digest, scenario_json
from cyberliquidity.metrics import (
    HEADLINE_METRICS,
    LOWER_IS_BETTER,
    METRICS,
    RANKING_LABELS,
    mechanism_shares,
    obligation_rows,
)
from cyberliquidity.metrics import metric as metric_def
from cyberliquidity.models import Disruption, Intervention
from cyberliquidity.operational import OperationalModel
from cyberliquidity.safety import APP_LIMITS, ScenarioInputError, friendly_errors, parse_scenario
from cyberliquidity.sweep import OUTCOMES, buffer_sweep, liquidity_backstop
from cyberliquidity.variants import (
    make_backup,
    make_buffer,
    make_credit_line,
    make_disruption,
    make_faster_recovery,
    make_offsetting,
    make_reserve,
    observation_window,
    replace,
    suggest_backup,
    with_intervention,
)
from ui import brand, charts, network
from ui.charts import RunView
from ui.layout import follow_theme_changes, guarded, plain, render_glossary, render_quick_start, show_chart
from ui.report import build_report
from ui.theme import CATEGORY_LABELS, STATUS_ICON, palette_for

st.set_page_config(
    page_title="CyberLiquidity", page_icon=":material/water_drop:", layout="wide",
    menu_items={"About": f"**CyberLiquidity {__version__}**: a deterministic research simulator that follows a cyber "
                         f"outage through payment delays to cash shortfalls. {DISCLAIMER}"},
)
pal = palette_for(getattr(st.context.theme, "type", None))
# Filled buttons only in light mode: white on the light-mode accent is 7:1, but on the dark-mode accent only 3.4:1
# (below WCAG AA for text), so dark mode uses outlined buttons and keeps the accent for text (5.1:1).
MAIN_BUTTON = "primary" if pal.mode == "light" else "secondary"
follow_theme_changes()
st.logo(brand.wordmark(pal), icon_image=brand.mark(pal), size="large")

# Keep Stress-lab settings when that (lazily rendered) tab is closed and reopened.
for _key in [k for k in st.session_state if isinstance(k, str) and k.startswith("lab:")]:
    st.session_state[_key] = st.session_state[_key]

SCENARIO_DIR = ROOT / "scenarios"
MODEL_NOTE = ROOT / "docs" / "MODEL.md"
UPLOAD = "Upload your own scenario…"
KINDS = ["backup_route", "liquidity_buffer", "credit_line", "faster_recovery", "offsetting", "priority_reserve"]
INTERVENTIONS = TypeAdapter(list[Intervention])

KEY_ASSUMPTIONS = [
    "Synthetic, uncalibrated network. Amounts are integer minor units of one currency; no FX.",
    "Hourly steps. A payment due in hour *h* is on time if it settles by the end of hour *h*; it cannot settle earlier.",
    "Payments settle in full or not at all: no partial payments or overdrafts. Intraday credit exists only as the "
    "explicit committed-credit-line intervention, and netting only as the explicit multilateral-offsetting "
    "intervention; every draw and every net movement is a ledger entry.",
    "Queue order: priority, then due hour, then ID. A payment that cannot settle does not block the ones behind it.",
    "Cash received during an hour can fund further payments in the same hour (within-step liquidity recycling).",
    "Each payment uses one unit of hourly capacity at every service on its route; capacity is shared by all users.",
    "A service runs at the lowest capacity of its own state and its required dependencies; an 'any of' group uses its best member.",
    "External parties sit outside the accounting boundary and are never cash-constrained, but their payments still need a working route.",
    "No behavioural responses (cancellations, penalties, renegotiation) beyond the explicit interventions; the only "
    "behavioural rule is the optional payroll-protection reserve, which holds routine payments back.",
    "Overdue value is not economic loss, and a temporary cash shortfall is not insolvency.",
]

METRIC_LABEL = {key: m.title.replace(" x ", " × ") for key, m in METRICS.items()}  # one registry (the CLI keeps "x")
REPLAY, COMPARE = "replay", "compare"
MODES = {REPLAY: "Replay this file exactly", COMPARE: "Build a comparison from it"}


# --------------------------------------------------------------- cached compute

def _interventions(text: str) -> list:
    return INTERVENTIONS.validate_python(json.loads(text))


@st.cache_resource(max_entries=48, show_spinner=False)
def cached_compare(stress_json: str, interventions_json: str, pairs: bool, exact: bool = False):
    stressed = Scenario.model_validate_json(stress_json)
    ivs = _interventions(interventions_json)
    liquidity = {"liquidity_buffer", "credit_line"}  # two liquidity instruments together say little
    packages = [(a, b) for i, a in enumerate(ivs) for b in ivs[i + 1:]
                if {a.type, b.type} != liquidity] if pairs else []
    return compare(stressed, ivs, packages=packages, exact=exact)


@st.cache_resource(max_entries=24, show_spinner="Computing the exact liquidity backstop…")
def cached_backstop(stress_json: str):
    return liquidity_backstop(Scenario.model_validate_json(stress_json))


def build_plans(specs: dict, horizon: int, exclude: tuple[str, ...] = (), anchor: str | None = None) -> dict:
    """The sidebar's responses as plans that follow a moved outage (cyberliquidity.analysis.AnchoredPlan).

    A plan follows the disruption ``anchor`` (run B's first disruption) when the robustness check moves the outages:
    the backup keeps its activation delay after that outage starts, the faster recovery shortens that outage. In
    the configured case each plan builds exactly the intervention of the comparison (same parameters and id).
    """
    makers = {
        "backup_route": lambda b, d: make_backup(b["primary"], b["backup"], min(max(0, d.start_hour + b["delay"]), horizon - 1),
                                                 id=b["id"]),
        "liquidity_buffer": lambda b, d: make_buffer(b["participants"], b["amount"], b["funding_hour"], id=b["id"]),
        "credit_line": lambda c, d: make_credit_line(c["participants"], c["limit"], c["from"], id=c["id"]),
        "faster_recovery": lambda f, d: make_faster_recovery(d.id, f["reduction"], id=f["id"]),
        "offsetting": lambda o, d: make_offsetting(o["from"], id=o["id"]),
        "priority_reserve": lambda r, d: make_reserve(r["participants"], r["priority"], r["lookahead"], r["from"], id=r["id"]),
    }
    return {kind: AnchoredPlan(lambda s, d, make=make, spec=specs[kind]: make(spec, d), anchor=anchor)
            for kind, make in makers.items() if kind in specs and kind not in exclude}


@st.cache_data(max_entries=24, show_spinner="Re-running every option under changed assumptions…")
def cached_robustness(base_json: str, disruptions_json: str, specs_json: str, metric: str, joint: bool = False,
                      anchor: str | None = None, fixed_json: str = "[]") -> dict:
    base = Scenario.model_validate_json(base_json)
    ds = [Disruption.model_validate(x) for x in json.loads(disruptions_json)]
    plans = build_plans(json.loads(specs_json), base.horizon_hours, anchor=anchor)
    return robustness(base, ds, plans, metric=metric, labels={k: INTERVENTION_LABELS[k] for k in plans}, joint=joint,
                      fixed=_interventions(fixed_json))


@st.cache_data(max_entries=12, show_spinner="Re-running the same payments with a longer observation window…")
def cached_window(stress_json: str, interventions_json: str, extra_hours: int, exact: bool) -> dict:
    """The same payment cohort observed for ``extra_hours`` longer (variants.observation_window)."""
    stressed = Scenario.model_validate_json(stress_json)
    longer = observation_window(stressed, stressed.horizon_hours + extra_hours)
    result = compare(longer, _interventions(interventions_json), exact=exact)
    return {"horizon": longer.horizon_hours, "summaries": result.summaries, "labels": result.labels,
            "outcomes": {k: {oid: (o.status.value, o.settled_hour) for oid, o in r.outcomes.items()}
                         for k, r in result.runs.items()}}


@st.cache_data(max_entries=24, show_spinner="Running every service through the same outage…")
def lab_scan(base_json: str, start: int, duration: int, severity: int, recovery: int, delay: int, specs_json: str,
             metric: str) -> list[dict]:
    base = Scenario.model_validate_json(base_json)
    plans = build_plans(json.loads(specs_json), base.horizon_hours, exclude=("backup_route",))
    return criticality_scan(base, start, duration, severity, recovery, plans=plans, backup_delay_hours=delay, metric=metric)


@st.cache_data(max_entries=24, show_spinner="Running the outage at every tested duration…")
def lab_profile(base_json: str, service: str, start: int, durations: tuple[int, ...], severity: int, recovery: int,
                specs_json: str, outcome: str, extra_json: str) -> dict:
    base = Scenario.model_validate_json(base_json)
    return duration_profile(base, service, start, durations, severity, recovery,
                            plans=build_plans(json.loads(specs_json), base.horizon_hours), outcome=outcome,
                            extra_disruptions=[Disruption.model_validate(x) for x in json.loads(extra_json)])


@st.cache_data(max_entries=24, show_spinner="Moving the outage across the calendar…")
def lab_starts(base_json: str, service: str, duration: int, starts: tuple[int, ...], severity: int, recovery: int,
               specs_json: str) -> list[dict]:
    base = Scenario.model_validate_json(base_json)
    return start_profile(base, service, duration, starts, severity, recovery,
                         plans=build_plans(json.loads(specs_json), base.horizon_hours))


@st.cache_data(max_entries=12, show_spinner="Computing the start × duration grid…")
def lab_surface(base_json: str, service: str, starts: tuple[int, ...], durations: tuple[int, ...], severity: int) -> dict:
    return impact_surface(Scenario.model_validate_json(base_json), service, starts, durations, severity)


# ----------------------------------------------------------------- scenario

@st.cache_data(show_spinner=False)
def scenario_titles(folder: str) -> dict[str, str]:
    """Display names of the built-in scenarios (each file's "name"), keyed by file name."""
    titles = {}
    for path in sorted(Path(folder).glob("*.json")):
        try:
            titles[path.name] = str(json.loads(path.read_text(encoding="utf-8")).get("name") or path.name)
        except (OSError, ValueError, AttributeError):
            titles[path.name] = path.name
    return titles


with st.sidebar:
    st.subheader("1 · Scenario", anchor=False)
    titles = scenario_titles(str(SCENARIO_DIR))
    files = list(titles)
    options = files + [UPLOAD]
    choice = st.selectbox("Scenario", options, index=options.index("default_72h.json") if "default_72h.json" in files else 0,
                          format_func=lambda f: titles.get(f, f), label_visibility="collapsed",
                          help="The built-in scenarios are fictional and synthetic. You can also upload your own file.")
    if choice == UPLOAD:
        upload = st.file_uploader("Scenario file (.json, up to 5 MB)", type=["json"],
                                  help="The format is described in docs/scenario.schema.json. Use fictional data only.")
        if upload is None:
            st.info("Upload a scenario file to continue. It is checked before anything is simulated.",
                    icon=":material/upload_file:")
            st.stop()
        scenario_data: bytes | str = upload.getvalue()
        source = "The uploaded file"
        # Uploads are identified by their content, so two different files never share edits or settings.
        origin = "upload-" + hashlib.sha256(scenario_data).hexdigest()[:16]
    else:
        scenario_data = (SCENARIO_DIR / choice).read_bytes()
        source = "This scenario file"
        origin = choice
    edit_key = f"edited:{origin}"
    edited_now = edit_key in st.session_state
    if edited_now:
        scenario_data = st.session_state[edit_key]
        source = "The edited scenario"
        st.info("Showing your **edited** version of this scenario (not saved to disk).", icon=":material/edit_note:")
        if st.button("Discard edits", key="discard_edits", icon=":material/undo:"):
            del st.session_state[edit_key]
            st.rerun()

try:  # size, encoding, structure and complexity checks (cyberliquidity.safety)
    scenario = parse_scenario(scenario_data, APP_LIMITS, source=source)
except ScenarioInputError as problem:
    st.error(f"**{problem.title}.** Nothing was simulated.", icon=":material/block:")
    if problem.problems:
        st.markdown("\n".join(f"- {plain(line)}" for line in problem.problems))
    st.caption("Fix the file and upload it again, or pick a built-in scenario in the sidebar.")
    st.stop()

cur = scenario.currency
names = scenario.names()
H = scenario.horizon_hours
sid = scenario.id  # for file names
ns = scenario.id if choice != UPLOAD else origin  # widget keys: per built-in scenario, or per upload content
services = scenario.services_by_id()
op_model = OperationalModel(scenario)
service_ids = [s.id for s in scenario.services]
route_ids = [r.id for r in scenario.routes]
participant_ids = [p.id for p in scenario.participants]


def money(minor: int | None) -> str:
    return "–" if minor is None else cur.format(minor)


def fmt(value, key: str, unit: bool = False) -> str:
    """A metric's value in its own unit, from the one registry (cyberliquidity.metrics): money and value × hours
    always carry their unit; counts and hours only with ``unit=True`` (in tables the row or column names it)."""
    return "–" if value is None else metric_def(key).format(value, cur, unit=unit)


def compact(minor: int, signed: bool = False, unit: bool = True) -> str:
    """Short money for stat tiles: three significant digits (229k, 1.85M). Exact values are in the tables."""
    value = cur.to_major(minor)
    size = abs(value)
    for scale, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "k")):
        if size >= scale:
            scaled = value / scale
            digits = 0 if abs(scaled) >= 100 else 1 if abs(scaled) >= 10 else 2
            text = f"{scaled:.{digits}f}{suffix}"
            break
    else:
        text = f"{value:,.0f}" if float(value).is_integer() else f"{value:,.2f}"
    return f"{'+' if signed and value > 0 else ''}{text}" + (f" {cur.code}" if unit else "")


def metric(where, label: str, value, **kwargs) -> None:
    """A metric tile with a border (consistent look across tabs)."""
    kwargs.setdefault("border", True)
    where.metric(label, value, **kwargs)


def decision_tile(where, label: str, value: str, note: str = "", help: str | None = None) -> None:
    """A bordered tile for the Overview's decision row. Unlike ``st.metric``, whose value is cut off when it is
    longer than the tile is wide, the value wraps, so a response or an assumption is always readable in full."""
    with where.container(border=True, height="stretch"):
        st.caption(label, help=help)
        st.subheader(value, anchor=False)
        if note:
            st.caption(note)


def service_label(x: str) -> str:
    return f"{names[x]} ({services[x].kind.value.replace('_', ' ')})"


def first(key: str, **defaults):
    """Widget kwargs that set a default only on first render (index=..., value=...; avoids Session State conflicts)."""
    return {} if key in st.session_state else defaults


def scaled(minor: int, pct: float) -> int:
    """``minor * pct / 100`` rounded half away from zero, the rule ``Currency.to_minor`` uses."""
    return int((Decimal(minor) * Decimal(str(pct)) / 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def slider(label: str, lo: int, hi: int, value: int, key: str, where=None, **kwargs) -> int:
    """An integer slider that also works when only one value is possible (a one-hour scenario has a single start
    hour) and never starts outside its range (for example a value kept from an earlier file). The default is
    set on first render only, like ``first``."""
    where = where or st
    value = min(max(int(value), lo), hi)
    if hi <= lo:
        st.session_state.pop(key, None)
        where.caption(f"{label}: **{lo}** (the only possible value in this scenario)")
        return lo
    if key in st.session_state:
        current = st.session_state[key]
        if isinstance(current, bool) or not isinstance(current, (int, float)) or not lo <= current <= hi:
            st.session_state[key] = value
        return where.slider(label, lo, hi, key=key, **kwargs)
    return where.slider(label, lo, hi, value, key=key, **kwargs)


def _params(d: Disruption) -> tuple:
    """What a disruption does (its description aside); the ramp capacity matters only with a ramp."""
    return (d.service, d.start_hour, d.duration_hours, d.severity_pct, d.recovery_hours,
            d.recovery_capacity_pct if d.recovery_hours else None)


def configured_disruption(did: str, svc: str, begin: int, hours: int, lost: int, ramp_h: int, ramp_pct: int,
                          original: Disruption | None) -> Disruption:
    """The disruption the sidebar describes; the file's own object when nothing was changed (so B is exact)."""
    d = make_disruption(svc, begin, hours, lost, ramp_h, ramp_pct, id=did, description="Configured in the app")
    return original if original is not None and _params(original) == _params(d) else d


# --------------------------------------------------------------- disruption

d0 = scenario.disruptions[0] if scenario.disruptions else None
default_service = d0.service if d0 else next((s.id for s in scenario.services if s.kind.value == "payment_provider"), service_ids[0])

with st.sidebar:
    mode = st.radio(
        "Use this file to", list(MODES), format_func=MODES.get, key=f"{ns}:mode",
        **first(f"{ns}:mode", index=0 if choice == UPLOAD else 1),
        help="**Replay** simulates the file exactly as written, with every disruption and every intervention it "
             "applies, so run B reproduces `cyberliquidity run <file>` and its results digest. **Build a comparison** "
             "keeps the file's network and payments, lets you change the disruption, and compares each response on "
             "its own against the same stressed run B. Every change to the file is listed.")

transformations: list[str] = []  # how run B differs from the file (empty in replay mode)
if mode == REPLAY:
    with st.sidebar:
        st.subheader("2 · Disruption (run B, as in the file)", anchor=False,
                     help="Replay mode simulates the file exactly. Choose “Build a comparison from it” to change it.")
        if scenario.disruptions:
            st.markdown("\n".join(f"- **{d.id}:** {disruption_phrase(d, names)}" for d in scenario.disruptions))
        else:
            st.caption("The file has no disruption, so run B is the same as baseline A.")
        if scenario.interventions:
            st.markdown("**Applied in the file** (part of run B):\n" + "\n".join(
                f"- {INTERVENTION_LABELS[iv.type]} `{iv.id}`" for iv in scenario.interventions))
    service = default_service
    start = d0.start_hour if d0 else min(8, H - 1)
    duration = d0.duration_hours if d0 and d0.duration_hours else min(12, H)
    severity = d0.severity_pct if d0 else 100
    recovery_hours = d0.recovery_hours if d0 else 0
    recovery_pct = d0.recovery_capacity_pct if d0 else 50
    disruption = d0
    extra_disruptions = list(scenario.disruptions[1:])
    all_disruptions = tuple(scenario.disruptions)
    stress_base = scenario
else:
    with st.sidebar:
        st.subheader("2 · Disruption (run B)", anchor=False,
                     help="What goes wrong. Run A is the same scenario with nothing going wrong.")
        service = st.selectbox("Service that fails", service_ids, format_func=service_label, key=f"{ns}:service",
                               **first(f"{ns}:service", index=service_ids.index(default_service)))
        start = slider("Outage start (hour)", 0, H - 1, d0.start_hour if d0 else min(8, H - 1), f"{ns}:start")
        duration = slider("Outage duration (hours)", 1, H, d0.duration_hours if d0 and d0.duration_hours else min(12, H),
                          f"{ns}:duration")
        sev0 = d0.severity_pct if d0 else 100
        severity = slider("Capacity lost (%)", min(10, sev0), 100, sev0, f"{ns}:severity", step=5 if sev0 % 5 == 0 else 1,
                          help="100 % means completely unavailable. Lower values leave a slower service with less shared capacity.")
        with st.expander("Recovery ramp"):
            rh0 = d0.recovery_hours if d0 else 0
            recovery_hours = slider("Degraded hours after the outage", 0, max(24, rh0), rh0, f"{ns}:rech")
            rp0 = d0.recovery_capacity_pct if d0 else 50
            recovery_pct = slider("Capacity during the ramp (%)", min(10, rp0), max(90, rp0), rp0, f"{ns}:recp",
                                  step=5 if rp0 % 5 == 0 else 1)
        file_extra = list(scenario.disruptions[1:])
        max_extra = min(5, max(2, len(file_extra)))
        extra_disruptions = []
        with st.expander("More disruptions at once", expanded=bool(file_extra)):
            n_extra = int(st.number_input("Additional disruptions at the same time", 0, max_extra, key=f"{ns}:n_extra",
                                          **first(f"{ns}:n_extra", value=min(len(file_extra), max_extra)),
                                          help="For example a second cloud region or a provider failing during the "
                                               "first outage. Disruptions in the file are filled in here."))
            taken = {d0.id if d0 else "D1"} | {d.id for d in file_extra}
            for i in range(n_extra):
                fd = file_extra[i] if i < len(file_extra) else None
                if fd is not None:
                    did = fd.id
                else:
                    did = next(f"D{j}" for j in range(2, 100) if f"D{j}" not in taken)
                    taken.add(did)
                st.markdown(f"**{did}**")
                others = [x for x in service_ids if x != service] or service_ids
                svc_default = fd.service if fd else others[min(i, len(others) - 1)]
                svc_i = st.selectbox("Service", service_ids, format_func=service_label, key=f"{ns}:x{i}:svc",
                                     **first(f"{ns}:x{i}:svc", index=service_ids.index(svc_default)))
                start_i = slider("Start (hour)", 0, H - 1, fd.start_hour if fd else start, f"{ns}:x{i}:start")
                dur_i = slider("Duration (h)", 1, H, fd.duration_hours if fd and fd.duration_hours else duration,
                               f"{ns}:x{i}:dur")
                sev_d = fd.severity_pct if fd else 100
                sev_i = slider("Capacity lost (%)", min(10, sev_d), 100, sev_d, f"{ns}:x{i}:sev", step=5 if sev_d % 5 == 0 else 1)
                rh_d = fd.recovery_hours if fd else 0
                rech_i = slider("Degraded hours after it", 0, max(24, rh_d), rh_d, f"{ns}:x{i}:rech")
                rp_d = fd.recovery_capacity_pct if fd else 50
                recp_i = (slider("Capacity during its ramp (%)", min(10, rp_d), max(90, rp_d), rp_d, f"{ns}:x{i}:recp",
                                 step=5 if rp_d % 5 == 0 else 1) if rech_i else rp_d)
                extra_disruptions.append(configured_disruption(did, svc_i, start_i, dur_i, sev_i, rech_i, recp_i, fd))
    disruption = configured_disruption(d0.id if d0 else "D1", service, start, duration, severity, recovery_hours,
                                       recovery_pct, d0)
    all_disruptions = (disruption, *extra_disruptions)
    stress_base = replace(scenario, disruptions=all_disruptions, interventions=())
    file_disruptions = {d.id: d for d in scenario.disruptions}
    for d in all_disruptions:
        original = file_disruptions.get(d.id)
        if original is None:
            transformations.append(f"Added disruption {d.id}: {disruption_phrase(d, names)}.")
        elif original is not d:
            transformations.append(f"Changed disruption {d.id}: the file has {disruption_phrase(original, names)}; run B "
                                   f"uses {disruption_phrase(d, names)}.")
    kept = {d.id for d in all_disruptions}
    transformations += [f"Left out disruption {d.id}: {disruption_phrase(d, names)}." for d in scenario.disruptions
                        if d.id not in kept]
    if scenario.interventions:
        transformations.append(
            f"Removed the {len(scenario.interventions)} intervention(s) the file applies ("
            + ", ".join(f"`{iv.id}`" for iv in scenario.interventions)
            + "), so that each response is compared on its own against the same run B.")
    if transformations:
        with st.sidebar.expander(f"Changes from the file ({len(transformations)})", icon=":material/difference:"):
            st.markdown("\n".join(f"- {t}" for t in transformations))  # ids and names are plain text (models.Id/Name)
            st.caption("Choose “Replay this file exactly” to simulate the file as written.")

stress_json = scenario_json(stress_base)

# ------------------------------------------------------------- interventions

candidates = {}
for iv in scenario.candidate_interventions:
    candidates.setdefault(iv.type, iv)
suggestion = suggest_backup(stress_base, disruption) if disruption is not None else None
down_everywhere = set()
for d in all_disruptions:
    down_everywhere.update(op_model.failure_footprint(d.service, d.severity_pct)["unavailable_services"])

with st.sidebar:
    st.subheader("3 · Response (run C)", anchor=False,
                 help="What could be done about it. Each response is added to run B on its own.")
    chosen_kind = st.radio("Response shown as run C", KINDS, format_func=INTERVENTION_LABELS.get, key=f"{ns}:kind")
    st.caption("All six are compared on **Interventions & evidence**, each against the same stressed run B.")

    with st.expander("Backup payment provider", expanded=chosen_kind == "backup_route"):
        cand = candidates.get("backup_route")
        default_primary = ((list(suggestion.primary_routes) if suggestion else [])
                           or (list(cand.primary_routes) if cand else route_ids[:1]))
        primary = st.multiselect("Primary routes allowed to reroute", route_ids, default=default_primary,
                                 format_func=names.get, key=f"{ns}:{service}:{severity}:primary")
        backup_options = [r for r in route_ids if r not in primary] or route_ids
        default_backup = (suggestion.backup_route if suggestion and suggestion.backup_route in backup_options
                          else backup_options[0])
        backup_route = st.selectbox("Backup route", backup_options, index=backup_options.index(default_backup),
                                    format_func=names.get, key=f"{ns}:{service}:{'|'.join(primary)}:backup")
        default_delay = max(0, cand.active_from_hour - d0.start_hour) if cand and d0 else 3
        activation_delay = slider("Activation delay after outage start (h)", 0, 24, min(default_delay, 24), f"{ns}:delay")
        active_from = min(start + activation_delay, H - 1)
        st.caption(f"Backup usable from hour {active_from}. It keeps its own dependencies and shared capacity.")
        common = sorted({x for p in primary for x in op_model.common_mode_failures(p, backup_route)})
        backup_spof = op_model.single_points_of_failure(backup_route)
        if any(svc in backup_spof for svc in down_everywhere):
            st.warning("Not independent of this disruption: the backup route depends on a service that this "
                       "disruption takes down. Expect little or no benefit.")
        elif common:
            st.caption("Shared single points of failure with the primary route(s): "
                       + ", ".join(names[x] for x in common) + ". Not affected by this disruption.")

    buffer_cand = candidates.get("liquidity_buffer")
    default_parts = [a.participant for a in buffer_cand.allocations] if buffer_cand else participant_ids
    default_amount = cur.to_major(buffer_cand.allocations[0].amount) if buffer_cand else cur.to_major(
        max(o.amount for o in scenario.obligations) if scenario.obligations else 0)
    step = 1.0 if cur.minor_units == 0 else 1000.0

    with st.expander("Liquidity buffer (pre-funded)", expanded=chosen_kind == "liquidity_buffer"):
        buffer_parts = st.multiselect("Participants funded", participant_ids, default=default_parts,
                                      format_func=names.get, key=f"{ns}:buffer_parts")
        buffer_amount = st.number_input(f"Amount per participant ({cur.code})", min_value=0.0, value=float(default_amount),
                                        step=step, key=f"{ns}:buffer_amount")
        funding_hour = slider("Funding hour", 0, H - 1, buffer_cand.funding_hour if buffer_cand else 0, f"{ns}:funding_hour")
        st.caption("Paid in full at the funding hour; recorded as explicit intervention funding from outside the boundary.")

    with st.expander("Committed credit line (on demand)", expanded=chosen_kind == "credit_line"):
        credit_cand = candidates.get("credit_line")
        credit_parts = st.multiselect("Participants with a facility", participant_ids,
                                      default=[f.participant for f in credit_cand.facilities] if credit_cand else default_parts,
                                      format_func=names.get, key=f"{ns}:credit_parts")
        credit_limit = st.number_input(f"Limit per participant ({cur.code})", min_value=0.0,
                                       value=float(cur.to_major(credit_cand.facilities[0].limit)) if credit_cand else float(default_amount),
                                       step=step, key=f"{ns}:credit_limit")
        credit_from = slider("Available from hour", 0, H - 1, credit_cand.available_from_hour if credit_cand else 0,
                             f"{ns}:credit_from")
        st.caption("Drawn only when a payment would otherwise fail for lack of cash; end-of-hour cash repays it. In this "
                   "model it settles exactly like a pre-funded buffer of the same size from the same hour, but only "
                   "the liquidity actually needed is drawn.")

    with st.expander("Faster service recovery", expanded=chosen_kind == "faster_recovery"):
        cand = candidates.get("faster_recovery")
        outage_hours = disruption.duration_hours if disruption is not None else 0
        reduction = 0
        if outage_hours:
            default_cut = min(cand.duration_reduction_hours if cand else max(1, outage_hours // 2), outage_hours)
            reduction = slider("Outage shortened by (h)", 1, outage_hours, default_cut, f"{ns}:reduction")
            st.caption(f"{disruption.id} lasts {outage_hours - reduction} h instead of {outage_hours} h; nothing else "
                       "changes." + (" Concurrent disruptions keep their duration." if extra_disruptions else ""))
        else:
            st.caption("Not available: run B has no outage to shorten.")

    with st.expander("Multilateral offsetting (gridlock resolution)", expanded=chosen_kind == "offsetting"):
        offset_cand = candidates.get("offsetting")
        offset_from = slider("Active from hour", 0, H - 1, offset_cand.active_from_hour if offset_cand else 0,
                             f"{ns}:offset_from")
        st.caption("Every hour the payment system looks for queued payments that can settle together because each "
                   "participant's net outflow over the set is covered. Cash moves net through a clearing account. It "
                   "adds no money and cannot use a route that is down: it only helps where payments wait for each other.")

    with st.expander("Payroll-protection reserve (treasury rule)", expanded=chosen_kind == "priority_reserve"):
        reserve_cand = candidates.get("priority_reserve")
        reserve_default = (list(reserve_cand.participants) if reserve_cand and reserve_cand.participants is not None
                           else participant_ids)
        reserve_parts = st.multiselect("Participants applying the rule", participant_ids, default=reserve_default,
                                       format_func=names.get, key=f"{ns}:reserve_parts")
        rp_default = reserve_cand.protected_priority if reserve_cand else 1
        reserve_priority = slider("Protect payments up to priority", 1, max(3, rp_default), rp_default,
                                  f"{ns}:reserve_priority",
                                  help="1 = only the most urgent payments (in the built-in scenarios: payroll, tax, "
                                       "loan repayments).")
        reserve_lookahead = slider("Keep cash for protected payments due within (h)", 1, 48,
                                   min(reserve_cand.lookahead_hours if reserve_cand else 24, 48), f"{ns}:reserve_lookahead")
        reserve_from = slider("Rule applies from hour", 0, H - 1, reserve_cand.active_from_hour if reserve_cand else 0,
                              f"{ns}:reserve_from")
        st.caption("A routine payment is released only if the cash left afterwards (plus any undrawn credit) still covers "
                   "the participant's protected payments due soon. It adds no money; it decides which payments wait, "
                   "and the payments it holds back are other participants' incoming money.")

    st.subheader("4 · Ranking", anchor=False)
    pairs = st.toggle("Also run every pair of interventions", value=True, key="pairs",
                      help="Shows whether two interventions complement each other or overlap in this run.")
    rank_metric = st.selectbox("Ranking metric (lower = less disruption)", list(LOWER_IS_BETTER),
                               format_func=lambda m: METRIC_LABEL.get(m, m), key="rank_metric")

interventions = {}
if primary:
    interventions["backup_route"] = make_backup(primary, backup_route, active_from, id="backup")
if buffer_parts and cur.to_minor(buffer_amount) > 0:
    interventions["liquidity_buffer"] = make_buffer(buffer_parts, cur.to_minor(buffer_amount), funding_hour, id="buffer")
if credit_parts and cur.to_minor(credit_limit) > 0:
    interventions["credit_line"] = make_credit_line(credit_parts, cur.to_minor(credit_limit), credit_from, id="credit_line")
if reduction:
    interventions["faster_recovery"] = make_faster_recovery(disruption.id, reduction, id="faster_recovery")
interventions["offsetting"] = make_offsetting(offset_from, id="offsetting")
if reserve_parts:
    covered = None if set(reserve_parts) == set(participant_ids) else sorted(reserve_parts)
    interventions["priority_reserve"] = make_reserve(covered, reserve_priority, reserve_lookahead, reserve_from, id="reserve")

# Replay mode adds each response on top of what the file already applies; a response that cannot be combined with
# it (two offsetting rules, a second faster recovery of the same outage, ...) is not compared, and says why.
not_compared: dict[str, str] = {}
if mode == REPLAY and scenario.interventions:
    applied_ids = {iv.id for iv in scenario.interventions}
    for kind, iv in list(interventions.items()):
        if iv.id in applied_ids:
            iv = interventions[kind] = iv.model_copy(update={"id": f"app_{iv.id}"})
        try:
            with_intervention(stress_base, iv)
        except ValidationError as exc:
            not_compared[kind] = plain((friendly_errors(exc) or ["it conflicts with the file's interventions"])[0])
            del interventions[kind]
interventions_json = json.dumps([iv.model_dump(mode="json") for iv in interventions.values()], sort_keys=True)

# The same interventions as "plans" that follow a moved outage (Stress lab and robustness check). Each spec carries
# the intervention's id, so in the configured case a plan builds exactly the intervention compared above.
plan_specs: dict = {}
if "backup_route" in interventions:
    plan_specs["backup_route"] = {"primary": primary, "backup": backup_route, "delay": activation_delay,
                                  "id": interventions["backup_route"].id}
if "liquidity_buffer" in interventions:
    plan_specs["liquidity_buffer"] = {"participants": buffer_parts, "amount": cur.to_minor(buffer_amount),
                                      "funding_hour": funding_hour, "id": interventions["liquidity_buffer"].id}
if "credit_line" in interventions:
    plan_specs["credit_line"] = {"participants": credit_parts, "limit": cur.to_minor(credit_limit), "from": credit_from,
                                 "id": interventions["credit_line"].id}
if "faster_recovery" in interventions:
    plan_specs["faster_recovery"] = {"reduction": reduction, "id": interventions["faster_recovery"].id}
if "offsetting" in interventions:
    plan_specs["offsetting"] = {"from": offset_from, "id": interventions["offsetting"].id}
if "priority_reserve" in interventions:
    plan_specs["priority_reserve"] = {"participants": interventions["priority_reserve"].participants,
                                      "priority": reserve_priority, "lookahead": reserve_lookahead, "from": reserve_from,
                                      "id": interventions["priority_reserve"].id}
specs_json = json.dumps(plan_specs, sort_keys=True)
base_json = scenario_json(replace(scenario, disruptions=(), interventions=()))  # Stress lab: the network, nothing else
disruptions_json = json.dumps([d.model_dump(mode="json") for d in all_disruptions], sort_keys=True)
exact = mode == REPLAY
fixed_json = json.dumps([iv.model_dump(mode="json") for iv in (scenario.interventions if exact else ())], sort_keys=True)

comparison = cached_compare(stress_json, interventions_json, pairs, exact)
runs: dict[str, RunView] = {
    "A": RunView("A", "A · Baseline", "baseline", comparison.runs["A"]),
    "B": RunView("B", "B · As in the file" if exact and scenario.interventions else "B · Stress", "stress",
                 comparison.runs["B"]),
}
for kind, iv in interventions.items():
    key = run_key(iv)
    runs[key] = RunView(key, f"C · {INTERVENTION_LABELS[kind]}", kind, comparison.runs[key])
for key in comparison.package_keys():
    runs[key] = RunView(key, comparison.labels[key], "combination", comparison.runs[key])
summaries = comparison.summaries
c_key = run_key(interventions[chosen_kind]) if chosen_kind in interventions else None
abc = [runs["A"], runs["B"]] + ([runs[c_key]] if c_key else [])
intervention_keys = [run_key(iv) for iv in interventions.values()]
_cascades: dict[str, object] = {}


def cascade_for(key: str):
    if key not in _cascades:
        _cascades[key] = analyse_cascade(runs[key].result, runs["A"].result)  # judged against baseline A
    return _cascades[key]


backstop_problem = ""
try:
    backstop = cached_backstop(stress_json)
except ValueError as exc:  # replay of a file that applies a credit line or a reserve rule: the diagnostic needs neither
    backstop = None
    backstop_problem = plain(((friendly_errors(exc) if isinstance(exc, ValidationError) else []) or [str(exc)])[0])
robust = (cached_robustness(base_json, disruptions_json, specs_json, rank_metric, False,
                            all_disruptions[0].id, fixed_json) if all_disruptions else None)
brief = briefing(comparison, rank_metric, cascade=cascade_for("B"), backstop=backstop, robust=robust)

if disruption is None:
    disruption_text = "**B:** no disruption (the file has none), so run B is the same as baseline A."
else:
    footprint = op_model.failure_footprint(disruption.service, disruption.severity_pct)
    disruption_text = (f"**B:** {disruption_phrase(disruption, names)}. Directly affected: "
                       + (", ".join(names[x] for x in footprint["unavailable_services"] + footprint["degraded_services"])
                          or "nothing else")
                       + "; routes: " + (", ".join(names[x] for x in footprint["unavailable_routes"] + footprint["degraded_routes"])
                                         or "none") + "."
                       + "".join(f" **Concurrently:** {disruption_phrase(d, names)}." for d in extra_disruptions))
if exact and scenario.interventions:
    disruption_text += (" **Also applied, as in the file:** "
                        + ", ".join(f"{INTERVENTION_LABELS[iv.type].lower()} `{iv.id}`" for iv in scenario.interventions) + ".")


def describe_intervention(kind: str) -> str:
    iv = interventions.get(kind)
    if iv is None:
        if kind in not_compared:
            return f"**C:** {INTERVENTION_LABELS[kind]} is not compared: {not_compared[kind]}"
        if kind == "faster_recovery":
            return "**C:** faster recovery is not available: run B has no outage to shorten."
        return f"**C:** {INTERVENTION_LABELS[kind]} is not configured (empty selection)."
    if kind == "backup_route":
        return (f"**C:** obligations on {', '.join(names[r] for r in iv.primary_routes)} may reroute via "
                f"{names[iv.backup_route]} from hour {iv.active_from_hour} ({activation_delay} h after the outage starts).")
    if kind == "liquidity_buffer":
        return (f"**C:** {money(iv.allocations[0].amount)} each to {', '.join(names[a.participant] for a in iv.allocations)} "
                f"in hour {iv.funding_hour} (total {money(iv.total)}, explicitly recorded).")
    if kind == "credit_line":
        return (f"**C:** committed credit lines of {money(iv.facilities[0].limit)} each for "
                f"{', '.join(names[f.participant] for f in iv.facilities)} from hour {iv.available_from_hour}, drawn on demand.")
    if kind == "offsetting":
        return f"**C:** the payment system offsets queued payments every hour from hour {iv.active_from_hour}."
    if kind == "priority_reserve":
        who = "every participant" if iv.participants is None else ", ".join(names[p] for p in iv.participants)
        return (f"**C:** {who} holds back routine payments to keep cash for priority ≤ {iv.protected_priority} payments due "
                f"within {iv.lookahead_hours} h (from hour {iv.active_from_hour}).")
    hours = disruption.duration_hours
    return (f"**C:** outage {disruption.id} is {iv.duration_reduction_hours} h shorter "
            f"({hours - iv.duration_reduction_hours} h instead of {hours} h).")


def render_export() -> None:
    labels = {k: rv.label for k, rv in runs.items()}
    parameters = {
        "mode": mode,
        "source_scenario_digest": scenario_digest(scenario),
        "changes_from_the_file": transformations,
        "not_compared": not_compared,
        "disruptions": [d.model_dump(mode="json") for d in all_disruptions],
        "interventions": {k: iv.model_dump(mode="json") for k, iv in interventions.items()},
        "run_c": chosen_kind,
        "pairs": pairs,
    }
    configuration = [("Exact replay of the file: run B is the file as written." if exact else
                      "Comparison built from the file" + (": " + " ".join(transformations) if transformations
                                                          else " without changing it.")),
                     disruption_text, *(describe_intervention(k) for k in KINDS),
                     f"Settings: queue order `{scenario.settings.ordering}`, liquidity recycling "
                     f"`{scenario.settings.liquidity_recycling}`." + (" Every pair of interventions was also run." if pairs else "")]
    st.download_button(
        "Download briefing report (.html)", icon=":material/description:", on_click="ignore",
        data=lambda: build_report(comparison, runs, [rv.key for rv in abc], brief, cascade_for("B"), backstop,
                                  configuration, KEY_ASSUMPTIONS, rank_metric, robust=robust,
                                  robust_labels=robust["labels"] if robust else None),
        file_name=f"cyberliquidity_{sid}_briefing.html", mime="text/html",
        help="One self-contained file to share: the answer, charts, tables, assumptions and reproduction digests. Works offline.",
    )
    st.download_button(
        "Download all runs (.zip)", data=lambda: bundle_zip(comparison.runs, labels, extra_manifest={"app_parameters": parameters}),
        file_name=f"cyberliquidity_{sid}.zip", mime="application/zip", on_click="ignore", icon=":material/download:",
        help="Exact scenario JSON for every run, full event ledger, cash ledger, outcomes and time series. "
             "Re-run any folder with `cyberliquidity run <folder>/scenario.json` and compare the digest.",
    )
    st.download_button("Download stressed scenario (B) JSON", data=scenario_json(comparison.runs["B"].scenario),
                       file_name=f"{sid}_stress.json", mime="application/json", on_click="ignore", icon=":material/data_object:",
                       help="The exact scenario simulated as run B. Run it again with `cyberliquidity run <file>`.")

# --------------------------------------------------------------------- page

title_col, action_col = st.columns([0.72, 0.28], vertical_alignment="center")
with title_col:
    st.header(plain(scenario.name), anchor=False)
with action_col, st.container(horizontal=True, horizontal_alignment="right"):
    with st.popover("Guide", icon=":material/help:", help="How to use this app, and what the terms mean"):
        st.markdown("##### How to use this app")
        render_quick_start(columns=False)
        with st.expander("Glossary of terms", icon=":material/menu_book:"):
            render_glossary()
    with st.popover("Export", icon=":material/download:", type=MAIN_BUTTON,
                    help="Download a shareable report, every run's raw data, or the stressed scenario"):
        render_export()
badges = [":orange-badge[:material/science: Synthetic data]", f":gray-badge[{H}-hour window]", f":gray-badge[{cur.code}]"]
if exact:
    badges.append(":blue-badge[:material/replay: Exact replay of the file]")
elif transformations:
    badges.append(f":gray-badge[:material/difference: Comparison built from the file · {len(transformations)} "
                  f"change{'s' if len(transformations) != 1 else ''}]")
if edited_now:
    badges.append(":violet-badge[:material/edit_note: Edited in this session]")
st.markdown(" ".join(badges))
if scenario.description:
    st.caption(plain(scenario.description))
st.info(f"{DISCLAIMER} All organisations and data are fictional.", icon=":material/info:")

TAB_NAMES = ["Overview", "Contagion", "Network", "Timeline", "Interventions & evidence", "Stress lab",
             "Scenario editor", "Model & assumptions"]
(tab_overview, tab_contagion, tab_network, tab_timeline, tab_evidence, tab_lab, tab_editor,
 tab_model) = st.tabs(TAB_NAMES, key="tab", bind="query-params")

# ------------------------------------------------------------------ overview

GROUP_NAMES = {"settlement rules": "settlement rules", "timing": "outage timing", "duration": "outage duration",
               "liquidity": "opening balances", "capacity": "throughput", "response delivery": "response delivery",
               "combined": "combined adverse changes"}

with tab_overview, guarded("The Overview tab"):
    with st.expander("New here? How to use this app in four steps", icon=":material/school:"):
        render_quick_start()
    # Decision first: the four numbers a reader needs, then the explanation, then the detail.
    A, B = summaries["A"], summaries["B"]
    cb = cascade_for("B")
    cbs = cb.summary()
    decision = st.columns(4)
    worse, pre = cbs["worse_count"], cbs["pre_existing_count"]
    decision_tile(decision[0], "Payments delayed", f"{B['delayed_count']} of {B['obligations_count']}",
                  f"{worse} later than without the disruption" + (f"; {pre} pre-existing" if pre else ""),
                  help=f"{money(B['delayed_value'])} settles late or not at all in run B. {worse} of these payments "
                       f"({money(cbs['worse_value'])}) are later than in baseline A; {pre} "
                       f"{'is' if pre == 1 else 'are'} at least as late without the disruption (pre-existing).")
    short_b = cb.cash_short()
    newly, already = len(cbs["newly_cash_short_participants"]), len(cbs["cash_short_in_baseline_participants"])
    decision_tile(decision[1], "Participants short of cash", f"{len(short_b)}",
                  f"{newly} only with the disruption" + (f"; {already} also without it" if already else ""),
                  help=f"Ran short of cash at the end of at least one hour in run B. {already} of them "
                       f"{'is' if already == 1 else 'are'} short without the disruption too (pre-existing underfunding).")
    leader = robust.get("configured_leader") if robust else None
    ranked = comparison.ranking(rank_metric)
    top = ranked[0] if ranked else None
    if top and top["reduction"] and top["reduction"] > 0:
        decision_tile(decision[2], "Best tested response", plain(runs[top["run"]].label.replace("C · ", "")),
                      f"{metric_def(rank_metric).short}: −{top['reduction_pct']:.0f}% against run B",
                      help="The response that reduces the ranking metric most in this run, against run B. A property "
                           "of this scenario and its assumptions, not a recommendation.")
    else:
        decision_tile(decision[2], "Best tested response", "None helps",
                      f"No tested response reduces {metric_def(rank_metric).phrase}",
                      help="No tested response reduces the ranking metric in this run, so doing nothing is as good as "
                           "any.")
    if robust and leader:
        groups = robust["groups_that_change_the_answer"]
        decision_tile(decision[3], "What changes the answer",
                      ", ".join(GROUP_NAMES.get(g, g) for g in groups).capitalize() if groups else "None tested",
                      f"Of {len(robust['variants'])} variants tested; see Interventions & evidence",
                      help=(f"Groups of assumption variants in which {robust['labels'][leader]} is no longer best or "
                            f"within {robust['materiality'] * 100:.0f}% of the best."
                            if groups else f"{robust['labels'][leader]} stays best, or within "
                                           f"{robust['materiality'] * 100:.0f}%, in every one of the "
                                           f"{len(robust['variants'])} variants tested. Untested changes may still "
                                           "matter."))
    else:
        decision_tile(decision[3], "What changes the answer", "–", "Nothing to compare",
                      help="Nothing to compare: no tested response helps, or run B has no disruption.")
    st.markdown(disruption_text)
    with st.container(border=True):
        st.markdown("#### The answer")
        for paragraph in brief:
            st.markdown(paragraph)
    with st.expander("The scenario at a glance"):
        s = scenario
        facts = st.columns(5)
        metric(facts[0], "Participants", len(s.participants), help="Funded businesses inside the accounting boundary.")
        metric(facts[1], "Services / routes", f"{len(s.services)} / {len(s.routes)}")
        metric(facts[2], "Obligations", len(s.obligations))
        metric(facts[3], f"Scheduled value ({cur.code})", compact(sum(o.amount for o in s.obligations), unit=False),
               help=money(sum(o.amount for o in s.obligations)))
        metric(facts[4], "Horizon", f"{H} h")
        st.markdown(describe_intervention(chosen_kind))

    C = summaries[c_key] if c_key else None

    def tiles(current: dict, reference: dict, tag: str) -> None:
        cols = st.columns(4)
        diff = {k: current[k] - reference[k] for k in ("delayed_value", "peak_overdue_value", "overdue_value_hours")}
        metric(cols[0], f"On time ({tag})", f"{current['on_time_count']} / {current['obligations_count']}",
                       delta=current["on_time_count"] - reference["on_time_count"],
                       help="Settled by the end of the due hour.")
        metric(cols[1], f"Delayed value ({tag})", compact(current["delayed_value"]),
                       delta=compact(diff["delayed_value"], True), delta_color="inverse",
                       help="Value of obligations settled late or still unsettled at the horizon. Not a loss estimate.")
        metric(cols[2], f"Peak overdue value ({tag})", compact(current["peak_overdue_value"]),
                       delta=compact(diff["peak_overdue_value"], True), delta_color="inverse",
                       help="Largest value of overdue obligations at the end of any hour. Not the liquidity required.")
        metric(cols[3], f"Overdue value × hours ({tag})", compact(current["overdue_value_hours"]) + "·h",
                       delta=compact(diff["overdue_value_hours"], True) + "·h", delta_color="inverse",
                       help="Sum over hours of the overdue value: a disruption-intensity measure, not a loss.")

    st.caption("Stress run B, with change against baseline A")
    tiles(B, A, "B")
    if C is not None:
        st.caption(f"{runs[c_key].label}, with change against stress run B")
        tiles(C, B, "C")

    left, right = st.columns(2)
    with left:
        st.markdown("**Overdue obligations over time**")
        show_chart(charts.overdue_chart(abc, pal, cur, "value"), "ov_overdue")
    with right:
        st.markdown("**Settlement delay of completed payments**")
        include_zero = st.toggle("Include on-time payments (delay 0)", value=False, key="ov_zero")
        show_chart(charts.delay_histogram(abc, pal, include_zero), "ov_delay")
        st.caption("Unsettled obligations have no completed delay; they are counted separately below.")

    st.markdown("**What held payments up** (overdue value × hours by blocking reason)")
    show_chart(charts.mechanism_bars([rv for rv in abc if rv.key != "A"], summaries, pal, cur), "ov_mech")
    shares = mechanism_shares(B)
    if B["overdue_value_hours"]:
        st.caption("Run B: " + "; ".join(f"{CATEGORY_LABELS[c].split(' (')[0]} {shares[c]:.0%}" for c in CATEGORIES if shares[c]))

    st.markdown("**Baseline vs stress vs intervention**")
    comparison_keys = [rv.key for rv in abc]
    table = pd.DataFrame([{"Metric": label, **{runs[k].label: fmt(summaries[k].get(key), key) for k in comparison_keys}}
                          for key, label, _ in HEADLINE_METRICS])
    st.dataframe(table, hide_index=True)

    with st.expander("Key assumptions (full model note on the last tab)"):
        st.markdown("\n".join(f"- {a}" for a in KEY_ASSUMPTIONS))

# ----------------------------------------------------------------- contagion

with tab_contagion, guarded("The Contagion tab"):
    st.markdown("#### How far does the disruption travel?")
    st.caption("Every delayed payment is compared with baseline A: the same payments with no disruption. Only payments "
               "that are later than in A count as delayed by the disruption, and a mechanism is named only where the "
               "blocking records in those extra hours show it. Step 0 = held at a service the disruption took down or "
               "slowed (direct), or waiting for capacity other payments used first (congestion). Step k = the payer "
               "had a working route but was short of cash while money owed to it was late because of the disruption, "
               "k such links from a step-0 delay, each checked at the hour it happened. Links are recorded waiting "
               "relationships, not proofs that one delay alone caused another.")
    cg_options = [k for k in runs if k != "A"]
    cg_key = st.selectbox("Run", cg_options, format_func=lambda k: runs[k].label, key="cg_run")
    cg_result = runs[cg_key].result
    cg = cascade_for(cg_key)
    cs = cg.summary()
    if not cg.nodes:
        st.success("No obligation is delayed in this run, so nothing propagates.")
    else:
        short = cg.cash_short()
        indirect = cg.indirectly_affected()
        cols = st.columns(4)
        metric(cols[0], "Later than without it", cs["worse_count"],
               help=f"{money(cs['worse_value'])}. {cs['pre_existing_count']} more delayed payment(s) "
                    f"({money(cs['pre_existing_value'])}) are at least as late in baseline A: pre-existing.")
        metric(cols[1], "Held up directly", cs["direct_count"] + cs["congestion_count"],
               help=f"Direct {cs['direct_count']} ({money(cs['direct_value'])}): every route needed a service the "
                    f"disruption affected. Congestion {cs['congestion_count']} ({money(cs['congestion_value'])}): capacity "
                    "used up by other payments.")
        depth = cs["max_generation"] or 0
        metric(cols[2], "Held up by contagion", cs["propagated_count"],
               delta=f"{depth} step{'s' if depth != 1 else ''} deep", delta_color="off", delta_arrow="off",
               help=f"{money(cs['propagated_value'])}: a working route, but the payer was short of cash while waiting for "
                    "money the disruption had delayed.")
        newly, already = len(cs["newly_cash_short_participants"]), len(cs["cash_short_in_baseline_participants"])
        metric(cols[3], "Short of cash", len(short),
               delta=f"{newly} only with the disruption", delta_color="off", delta_arrow="off",
               help=f"{already} of them {'is' if already == 1 else 'are'} short without the disruption too (pre-existing "
                    f"underfunding). {len(indirect)} never had a payment held at a disrupted service.")
        if cs["unexplained_count"]:
            st.caption(f"{cs['unexplained_count']} payment(s) ({money(cs['unexplained_value'])}) are later than in A but no "
                       "recorded block links them to the disruption (for example because the payment order changed).")
        if indirect:
            st.markdown("**Reached only through money owed to them** (no payment of theirs was held at a disrupted "
                        "service): " + ", ".join(names[p] for p in sorted(
                            indirect, key=lambda p: (cg.participants[p].first_cash_short_hour or 0, p))) + ".")
        st.markdown("**Contagion map**")
        st.graphviz_chart(network.cascade_dot(cg, cg_result, pal))
        st.caption("Top to bottom: the disruption (box), payers whose payments it held directly (dashed arrows; dotted = "
                   "waiting for capacity), and every delayed payment from payer to recipient, labelled value · count "
                   "(arrow width ∝ value; hover an arrow for the evidence and the hour it starts). Violet = direct, pink "
                   "= congestion, green = contagion, grey = later with no recorded link, light dotted grey = "
                   "pre-existing (at least as late without the disruption). Amber outlines mark participants that ran "
                   f"short of cash. {STATUS_ICON['degraded']} short of cash · {STATUS_ICON['unavailable']} held at a route.")
        left, right = st.columns(2)
        with left:
            st.markdown("**Delayed value by step**")
            show_chart(charts.generation_bars(cg, pal, cur), "cg_generations")
        with right:
            st.markdown("**Steps in this run**")
            st.dataframe(pd.DataFrame([{
                "Step": "–" if g["generation"] is None else str(g["generation"]),
                "Attribution": ", ".join(KIND_SHORT[k] for k in g["kinds"]), "Payments": g["count"],
                "Value": money(g["value"]),
                "Extra value × hours (vs A)": fmt(g["extra_value_hours"], "overdue_value_hours"),
                "Payers": ", ".join(names.get(p, p) for p in g["payers"]),
            } for g in cg.by_generation]), hide_index=True)
        st.markdown("**Participants**")
        st.dataframe(pd.DataFrame([{
            "Participant": names[x.participant],
            "Short of cash": f"{STATUS_ICON['degraded']} from hour {x.first_cash_short_hour}" if x.cash_short else "–",
            "Hours short": x.cash_short_hours,
            "…without the disruption": x.baseline_cash_short_hours if x.cash_short_in_baseline else "–",
            "Largest single shortfall": money(x.largest_shortfall),
            "Held at a disrupted service": "yes" if x.route_blocked_by_disruption else "no",
            "Reached at step": "–" if x.generation is None else str(x.generation),
            "Delayed out (later than in A)": f"{x.delayed_out_count} ({x.worse_out_count}) · {money(x.delayed_out_value)}",
            "Delayed in": f"{x.delayed_in_count} · {money(x.delayed_in_value)}",
            "Lowest balance": money(x.min_balance),
        } for x in sorted(cg.participants.values(), key=lambda x: (not x.cash_short, x.first_cash_short_hour or 0,
                                                                   -x.delayed_out_value, x.participant))]), hide_index=True)
        with st.expander("Every delayed obligation with its attribution and evidence"):
            st.dataframe(pd.DataFrame([{
                "Obligation": n.obligation_id, "Purpose": n.purpose,
                "Payer → recipient": f"{names.get(n.payer, n.payer)} → {names.get(n.recipient, n.recipient)}",
                "Amount": money(n.amount), "Overdue h": n.overdue_hours, "…in A": n.baseline_overdue_hours,
                "Attribution": KIND_SHORT[n.kind], "Step": "–" if n.generation is None else str(n.generation),
                "Evidence from hour": "–" if n.attributed_from is None else str(n.attributed_from),
                "Extra hours: disrupted · congestion · cash · waiting":
                    f"{n.disruption_hours} · {n.congestion_hours} · {n.cash_hours} · {n.waiting_hours}",
                "Waiting for": ", ".join(n.parents),
                "Blocked by": ", ".join(names.get(x, x) for x in n.root_services),
            } for n in sorted(cg.nodes.values(), key=lambda n: (n.generation is None, n.generation or 0,
                                                                -n.extra_value_hours, n.obligation_id))]),
                hide_index=True)

# ------------------------------------------------------------------- network

with tab_network, guarded("The Network tab"):
    controls = st.columns([2, 1, 2])
    layer = controls[0].radio("Layer", ["Operational dependencies", "Financial obligations", "Payment routing (coupling)"],
                              horizontal=True, key="net_layer")
    net_run = controls[1].selectbox("Run", [k for k in runs if k != "A"] + ["A"], format_func=lambda k: runs[k].label, key="net_run")
    default_hour = summaries["B"]["peak_overdue_hour"] if summaries["B"]["peak_overdue_hour"] is not None else start
    hour = slider("Hour", 0, H - 1, int(default_hour), f"{ns}:net_hour", where=controls[2])
    result = runs[net_run].result
    status = result.service_status[hour]
    used = result.hours[hour].service_used

    if layer == "Operational dependencies":
        disrupted = {d.service for d in result.effective_disruptions if d.phase_at(hour) is not None}
        st.graphviz_chart(network.operational_dot(result.scenario, status, used, disrupted, pal))
        st.caption("Arrow A → B: A depends on B, so a failure of B propagates to A. Solid = required; dashed = one of "
                   "several alternatives (failover). Arrow-shaped nodes are payment routes; boxes are services. "
                   f"{STATUS_ICON['available']} available · {STATUS_ICON['degraded']} degraded · {STATUS_ICON['unavailable']} unavailable · "
                   "double border = directly disrupted.")
    elif layer == "Financial obligations":
        only_delayed = st.toggle("Only relationships with delayed payments", value=True, key="net_only_delayed")
        st.graphviz_chart(network.financial_dot(result, hour, pal, only_delayed))
        st.caption("Arrows run payer → recipient; labels give the total scheduled value over the horizon. Red ✕ = "
                   "payments overdue now with an operational reason; amber ⚠ = overdue now for lack of cash. "
                   "Ellipses are funded participants (balance at the end of the hour); dashed ellipses are outside the boundary.")
    else:
        st.graphviz_chart(network.routing_dot(result, hour, pal))
        st.caption("How the networks couple: each participant's payments (as payer, or as recipient of external payments) "
                   "use routes, and each route needs every service on its path. Dashed = backup eligibility added by run C.")

    left, right = st.columns(2)
    with left:
        st.markdown(f"**Services in hour {hour}** ({runs[net_run].label})")

        def cause_text(causes) -> str:
            parts = []
            for c in causes:
                if c["type"] == "disruption":
                    parts.append(f"disruption {c['disruption']} ({c['phase']})")
                elif c["type"] == "dependency":
                    joined = " / ".join(names[m] for m in c["services"])
                    parts.append(("requires " if c["mode"] == "required" else "all alternatives down: ") + joined)
            return "; ".join(parts)

        st.dataframe(pd.DataFrame([{
            "Service": names[x], "State": f"{STATUS_ICON[status[x].state.value]} {status[x].state.value}",
            "Capacity %": status[x].pct,
            "Capacity /h": "not limited" if status[x].capacity is None else str(status[x].capacity),
            "Used": used.get(x, 0), "Binding cause": cause_text(status[x].causes),
        } for x in service_ids]), hide_index=True)
    with right:
        st.markdown(f"**Participants at the end of hour {hour}**")
        obligations = result.scenario.obligations_by_id()
        now = [b for b in result.blocks if b.hour == hour]
        st.dataframe(pd.DataFrame([{
            "Participant": p.name,
            "Balance": money(result.hours[hour].balances[p.id]),
            "Credit drawn": money(result.hours[hour].credit_drawn.get(p.id, 0)) if result.credit_lines else "–",
            "Overdue out": sum(1 for b in now if b.payer == p.id),
            "…cash-blocked": sum(1 for b in now if b.payer == p.id and b.cash),
            "…route-blocked": sum(1 for b in now if b.payer == p.id and b.operational),
            "Overdue in": sum(1 for b in now if obligations[b.obligation_id].recipient == p.id),
        } for p in result.scenario.participants]), hide_index=True)

    with st.expander("Independence analysis (static, from the dependency graph)"):
        st.dataframe(pd.DataFrame([{
            "Route": r.name,
            "Single points of failure": ", ".join(names[x] for x in op_model.single_points_of_failure(r.id)),
        } for r in scenario.routes]), hide_index=True)
        st.caption("A single point of failure is a service whose failure alone makes the route unusable. A backup "
                   "only helps against failures that are not single points of failure for the backup as well.")

# ------------------------------------------------------------------ timeline

with tab_timeline, guarded("The Timeline tab"):
    selected = st.multiselect("Runs to compare", list(runs), default=[rv.key for rv in abc],
                              format_func=lambda k: runs[k].label, key="tl_runs")
    chosen = [runs[k] for k in selected] or abc
    left, right = st.columns(2)
    with left:
        st.markdown("**Overdue value (backlog) over time**")
        show_chart(charts.overdue_chart(chosen, pal, cur, "value"), "tl_value")
    with right:
        st.markdown("**Overdue obligations (count) over time**")
        show_chart(charts.overdue_chart(chosen, pal, cur, "count"), "tl_count")
    st.caption("Backlog recovery: " + "; ".join(
        f"{runs[k].label}: " + ("no outage" if summaries[k]["outage_end_hour"] is None else
                                f"{summaries[k]['backlog_at_outage_end_count']} overdue at end of outage, "
                                + ("cleared by end of hour " + str(summaries[k]["backlog_cleared_hour"])
                                   if summaries[k]["backlog_cleared_hour"] is not None else "not cleared within the horizon"))
        for k in selected if k != "A"))

    credit_runs = [rv for rv in chosen if rv.result.credit_lines]
    if credit_runs:
        st.markdown("**Credit line outstanding** (end of hour, after cash repays draws)")
        show_chart(charts.credit_outstanding(credit_runs, pal, cur), "tl_credit")

    detail_run = st.selectbox("Run for the detailed views below", [k for k in runs if k != "A"],
                              format_func=lambda k: runs[k].label, key="tl_detail")
    detail = runs[detail_run].result
    measure = st.radio("Measure", ["value", "count"], horizontal=True, key="tl_measure",
                       format_func=lambda m: "Value" if m == "value" else "Count")
    st.markdown("**Overdue obligations by blocking reason** (mutually exclusive categories per obligation-hour)")
    show_chart(charts.blocked_by_reason(detail, pal, cur, measure), "tl_reasons")
    st.markdown("**Service capacity lost** (hover for state, capacity and usage)")
    show_chart(charts.service_heatmap(detail, pal), "tl_heat")
    limited = [x for x in service_ids if services[x].capacity_per_hour is not None]
    if limited:
        usage_service = st.selectbox("Service throughput", limited, index=limited.index("psp_alpha") if "psp_alpha" in limited else 0,
                                     format_func=names.get, key="tl_usage_service")
        show_chart(charts.capacity_usage(detail, usage_service, pal), "tl_usage")

    st.markdown("**Cash balances by participant** (end of hour)")
    short_b = summaries["B"]["participants_cash_short"]
    default_people = short_b or participant_ids[:6]
    people = st.multiselect("Participants", participant_ids, default=default_people, format_func=names.get, key=f"{ns}:tl_people")
    if people:
        show_chart(charts.balance_multiples(chosen, people, names, pal, cur), "tl_bal", table=False)
    with st.expander("Table view: hourly series"):
        st.dataframe(pd.DataFrame([{
            "Hour": h.hour, **{f"{runs[k].label} overdue": money(runs[k].result.hours[h.hour].overdue_value) for k in selected},
            **{f"{runs[k].label} overdue (n)": runs[k].result.hours[h.hour].overdue_count for k in selected},
        } for h in runs["A"].result.hours]), hide_index=True)

# ------------------------------------------------------- interventions/evidence

with tab_evidence, guarded("The Interventions & evidence tab"):
    st.markdown(f"#### {len(intervention_keys)} interventions against the same stressed run B")
    st.caption("Rankings below describe this scenario under its declared assumptions only. They are not general "
               "statements about which intervention is better.")
    rank_unit = metric_def(rank_metric)
    rows = [{"label": runs["B"].label, "kind": "stress", "raw": summaries["B"][rank_metric],
             "value": rank_unit.chart_value(summaries["B"][rank_metric], cur)}]
    for k in intervention_keys:
        raw = summaries[k][rank_metric]
        rows.append({"label": runs[k].label, "kind": runs[k].kind, "raw": raw, "value": rank_unit.chart_value(raw, cur)})
    show_chart(charts.intervention_bars(rows, pal, rank_unit.axis_title(cur), lambda v: fmt(v, rank_metric, unit=True)),
               "ev_bars")
    for kind, why in not_compared.items():
        st.caption(f"{INTERVENTION_LABELS[kind]} is not compared: {why}")
    ranking = comparison.ranking(rank_metric)

    def change_text(row: dict) -> str:
        if row["reduction_pct"] is None:
            return ""
        if row["reduction"] < 0:
            return f" (**{abs(row['reduction_pct']):.0f}% higher** than B)"
        return f" ({row['reduction_pct']:.0f}% lower than B)" if row["reduction"] > 0 else " (no change)"

    st.markdown("Ranking by **" + METRIC_LABEL.get(rank_metric, rank_metric).lower() + "**: " + " · ".join(
        f"{row['rank']}. {runs[row['run']].label.replace('C · ', '')}{change_text(row)}" for row in ranking))

    for chunk in range(0, len(intervention_keys), 2):
        cols = st.columns(2)
        for col, k in zip(cols, intervention_keys[chunk:chunk + 2]):
            with col:
                st.markdown(f"**{runs[k].label}**")
                for line in comparison.effects[k]:
                    st.markdown(f"- {line}")

    all_keys = ["A", "B"] + intervention_keys
    st.dataframe(pd.DataFrame([{"Metric": label, **{runs[k].label: fmt(summaries[k].get(key), key) for k in all_keys}}
                               for key, label, _ in HEADLINE_METRICS]), hide_index=True)

    st.divider()
    st.markdown("#### How robust is the ranking?")
    if robust is None:
        st.info("Nothing to test: run B has no disruption.")
    else:
        joint = st.toggle("Also combine adverse changes (low balances with less throughput, longer outages with a later "
                          "backup, ...): about 1.5 times the runs", key=f"{ns}:joint", value=False)
        robust_view = (cached_robustness(base_json, disruptions_json, specs_json, rank_metric, True,
                                         all_disruptions[0].id, fixed_json) if joint else robust)
        st.caption("The same comparison re-run under changed assumptions: the other settlement rules, the outage earlier "
                   "or later, shorter or longer, lower or higher opening balances, less throughput, and responses that "
                   "deliver less than planned (a later backup, a smaller recovery gain)"
                   + (", plus combinations of adverse changes" if joint else ", one change at a time")
                   + ". Doing nothing is one of the options. Each cell is the share of *that variant's* stress disruption "
                   "the option removes (★ = best in the row; blue = less disruption, red = more). The variants are not "
                   "weighted: none is treated as more likely than another."
                   + (" The interventions the file applies stay in every run." if robust_view.get("fixed") else ""))
        robust_text = robustness_paragraph(robust_view)
        if robust_text:
            st.markdown(robust_text)
        robust_labels = robust_view["labels"]
        show_chart(charts.robustness_heatmap(robust_view, robust_labels, pal, cur), "ev_robust")
        tolerance = f"{robust_view['materiality'] * 100:.0f}%"
        st.dataframe(pd.DataFrame([{
            "Option": robust_labels.get(k, k),
            f"Best (or within {tolerance})": f"{x['practical_wins']} of {x['tested']}",
            "Largest shortfall against the best": (fmt(x["max_regret"], rank_metric, unit=True)
                                                   + (f" ({x['max_regret_share'] * 100:.0f}% of B)" if x["max_regret_share"] else "")),
            "In variant": next((v["label"] for v in robust_view["variants"] if v["key"] == x["max_regret_variant"]), "–"),
            "Reduction range": ("–" if k == NO_INTERVENTION or x["min_reduction_pct"] is None
                                else f"{x['min_reduction_pct']:.0f}% to {x['max_reduction_pct']:.0f}%"),
            "Makes it worse in": "–" if k == NO_INTERVENTION else f"{x['worsens_in']} of {x['tested']}",
        } for k, x in sorted(robust_view["summary"].items(), key=lambda kv: (kv[1]["max_regret"], kv[0]))]),
            hide_index=True)
        # Invariant: the configured case is the comparison above, option by option (cyberliquidity.analysis).
        configured = robust_view["variants"][0]["values"]
        expected = {NO_INTERVENTION: summaries["B"][rank_metric],
                    **{k: summaries[run_key(interventions[k])][rank_metric] for k in configured if k != NO_INTERVENTION}}
        if configured == expected:
            st.caption("Sorted by largest shortfall against the best option in any variant (minimax regret: smallest "
                       "first). '–' in the grid: the variant has no disruption to reduce. Check: the configured case "
                       "reproduces the comparison above for every option.")
        else:
            st.warning("The configured case of the robustness check does not reproduce the comparison above "
                       f"({configured} against {expected}). Please report this as a bug.", icon=":material/warning:")

    package_keys = comparison.package_keys()
    if package_keys and rank_metric in LOWER_IS_BETTER:
        st.divider()
        st.markdown("#### Do the interventions complement each other?")
        st.caption("Each pair is run together on the same B. Benchmark: if the two acted independently, each removing its "
                   "own share of whatever disruption the other leaves, together they would remove 1 − (1 − a)(1 − b). "
                   "More than that is complementary; less is overlapping (they partly fix the same delays); within one "
                   "percentage point is roughly independent. A property of this run, not a general law.")
        prow = []
        for k in package_keys:
            x = comparison.interaction(k, rank_metric)
            if x["combined_pct"] is not None:
                prow.append({"key": k, "label": runs[k].label.replace("C · ", ""), **x})
        if prow:
            show_chart(charts.package_dumbbell(prow, pal), "ev_pairs")
            st.dataframe(pd.DataFrame([{
                "Combination": r["label"], "Removed together": f"{r['combined_pct']:.0f}%",
                "Expected if independent": f"{r['independent_pct']:.0f}%", "Difference": f"{r['excess_pp']:+.1f} pp",
                "In this run": r["verdict"], "Gain over best single": fmt(r["gain_over_best_single"], rank_metric, unit=True),
            } for r in prow]), hide_index=True)
        else:
            st.info("Nothing to reduce: run B has no disruption by this metric.")
        with st.expander("Mechanism statements for each combination"):
            for k in package_keys:
                st.markdown(f"**{runs[k].label}**")
                for line in comparison.effects[k]:
                    st.markdown(f"- {line}")

    st.divider()
    st.markdown("#### Liquidity backstop: reproducing the unlimited-credit schedule")
    st.caption("How much hour-0 pre-funding would each participant need so that every payment settles in the same hour as "
               "with an unlimited credit line? Computed from one run with a non-binding credit line, refined by search, "
               "and re-checked by simulation (docs/MODEL.md section 7.5). That schedule is one reference, not the best "
               "outcome liquidity can reach: funding changes which payment reaches scarce capacity first. Only a payment "
               "with no usable route in its due hour is shown to be beyond any funding.")
    if backstop is None:
        st.info(f"Not computed for this run: {backstop_problem}", icon=":material/info:")
    else:
        (st.success if backstop.verified_sufficient else st.warning)(backstop.verdict(money))
        if backstop.rows:
            left, right = st.columns([3, 2])
            with left:
                show_chart(charts.backstop_bars(backstop, names, pal, cur), "ev_backstop")
            with right:
                st.dataframe(pd.DataFrame([{
                    "Participant": names[r["participant"]], "Pre-funding needed": money(r["allocation"]),
                    "Credit-line peak": money(r["peak_draw"]), "First draw (hour)": str(r["first_draw_hour"]),
                    "Cash-blocked hours in B": r["stress_cash_blocked_hours"],
                    "One unit less changes the outcome": {True: "yes", False: "no", None: "–"}[r["tight"]],
                } for r in backstop.rows]), hide_index=True)
            st.caption(f"{backstop.runs_used} simulation runs. Pre-funding these amounts is not a recommendation; it is "
                       "the liquidity this model needs to reproduce one schedule in this one scenario.")

    st.divider()
    st.markdown("#### Liquidity buffer sweep")
    st.caption("Reruns B with each tested buffer size (the same amount for every selected participant). It reports the "
               "smallest *tested* buffer that achieves the selected outcome; this is not a proven minimum, and outcomes "
               "need not improve steadily with the amount. When no tested buffer achieves it, the app checks which "
               "payments no amount of liquidity can help: those with no usable route in any hour the outcome needs.")
    sweep_cols = st.columns([2, 2, 2])
    sweep_people = sweep_cols[0].multiselect("Participants buffered", participant_ids,
                                             default=buffer_parts or participant_ids, format_func=names.get, key=f"{ns}:sw_people")
    base_amount = buffer_amount or cur.to_major(max((o.amount for o in scenario.obligations), default=0))
    default_grid = sorted({round(base_amount * f) for f in (0, 0.25, 0.5, 1, 1.5, 2, 3)})
    grid_text = sweep_cols[1].text_input(f"Buffer sizes per participant ({cur.code}, comma-separated)",
                                         ", ".join(f"{g:g}" for g in default_grid), key=f"{ns}:sw_grid")
    outcome = sweep_cols[2].selectbox("Outcome", list(OUTCOMES), format_func=OUTCOMES.get, key="sw_outcome")
    try:
        grid = [cur.to_minor(x.strip()) for x in grid_text.split(",") if x.strip()]
        if any(g < 0 for g in grid):
            raise ValueError("negative")
    except ValueError:
        grid = []
        st.warning("Buffer sizes must be non-negative numbers separated by commas.", icon=":material/edit:")
    sweep = None
    if sweep_people and grid:
        try:
            sweep = buffer_sweep(comparison.runs["B"].scenario, sweep_people, grid, outcome=outcome, funding_hour=funding_hour)
        except ValueError as exc:
            st.info(f"The sweep cannot run on this run B: {plain(str(exc).splitlines()[0])}", icon=":material/info:")
    if sweep is not None:
        (st.success if sweep.smallest_achieving else st.info)(sweep.verdict(money))
        left, right = st.columns([3, 2])
        with left:
            show_chart(charts.sweep_chart(sweep, pal, cur), "ev_sweep")
            st.caption("Filled marker = outcome achieved at that buffer size; hollow = not achieved.")
        with right:
            st.dataframe(pd.DataFrame([{
                "Buffer each": money(p.amount_each), "Total supplied": money(p.total_supplied),
                "Outcome": "achieved" if p.achieved else "not achieved",
                "Delayed": p.summary["delayed_count"], "Cash-blocked": p.summary["blocked_cash_count"],
                "Value × hours": fmt(p.summary["overdue_value_hours"], "overdue_value_hours"),
            } for p in sweep.points]), hide_index=True)
        if sweep.unreachable:
            st.markdown(f"**Beyond any liquidity:** {len(sweep.unreachable)} obligation(s) have no usable route in any hour "
                        "this outcome needs, so no amount of funding can meet it for them.")
            st.dataframe(pd.DataFrame([{
                "Obligation": x["obligation_id"], "Payer": names.get(x["payer"], x["payer"]),
                "Recipient": names.get(x["recipient"], x["recipient"]), "Amount": money(x["amount"]),
                "Due hour": x["due_hour"], "Routes it may use": ", ".join(names.get(r_, r_) for r_ in x["routes"]),
                "Hours checked": (f"{x['hours_needed'][0]}–{x['hours_needed'][-1]}" if x["hours_needed"][0] != x["hours_needed"][-1]
                                  else str(x["hours_needed"][0])),
            } for x in sweep.unreachable]), hide_index=True)

    st.divider()
    st.markdown("#### Why was this payment delayed?")
    st.caption("Deterministic trace assembled from recorded events; every step cites its event IDs (see events.csv in the export).")
    inspect_run = st.selectbox("Run", [k for k in runs if k != "A"], format_func=lambda k: runs[k].label, key="ev_run")
    r = runs[inspect_run].result
    delayed = sorted((o for o in r.outcomes.values() if o.delayed), key=lambda o: (-o.overdue_hours, o.obligation_id))
    if not delayed:
        st.info("No obligation was delayed in this run.")
    else:
        preferred = next((o.obligation_id for o in delayed if o.mechanism.value == "financial_propagation"
                          and o.purpose == "payroll"), delayed[0].obligation_id)
        ids = [o.obligation_id for o in delayed]

        def option_label(oid: str) -> str:
            o = r.outcomes[oid]
            when = f"{o.delay_hours} h late" if o.status is Status.SETTLED_LATE else "unsettled at horizon"
            return (f"{oid} · {o.purpose} · {names[o.payer]} → {names[o.recipient]} · {money(o.amount)} · {when} · "
                    f"{o.mechanism.value.replace('_', ' ')}")

        oid = st.selectbox("Delayed obligation", ids, index=ids.index(preferred), format_func=option_label, key=f"{inspect_run}:ev_oid")
        explanation = Explainer(r, runs["A"].result).explain(oid)
        st.markdown(f"**{explanation.headline}**")
        st.markdown(" → ".join(f"`{step.short}`" for step in explanation.chain))
        for step in explanation.chain:
            refs = ", ".join(f"E{e}" for e in step.event_ids if e)
            st.markdown(f"- {step.text}" + (f" :gray[(events {refs})]" if refs else ""))
        st.caption(explanation.caveat)
        left, right = st.columns(2)
        with left:
            st.markdown("Blocked hours")
            st.dataframe(pd.DataFrame([{
                "Hours": f"{seg['from_hour']}–{seg['to_hour']}" if seg["from_hour"] != seg["to_hour"] else str(seg["from_hour"]),
                "Reasons": ", ".join(seg["reasons"]),
                "Routes": "; ".join(f"{c['route']}: {c['status']}" for c in seg["route_checks"]),
                "Available cash": money(seg["available_cash"]) if seg["available_cash"] is not None else "–",
                "Events": ", ".join(f"E{e}" for e in seg["event_ids"][:4]) + (" …" if len(seg["event_ids"]) > 4 else ""),
            } for seg in explanation.segments]), hide_index=True)
        with right:
            st.markdown("Payer's overdue incoming payments at the first cash block")
            if explanation.linked_inflows:
                st.dataframe(pd.DataFrame([{
                    "Obligation": x["obligation_id"], "From": names[x["payer"]], "Amount": money(x["amount"]),
                    "Status": x["status"].replace("_", " "), "Settled hour": x["settled_hour"],
                    "Mechanism": x["mechanism"].replace("_", " "),
                } for x in explanation.linked_inflows]), hide_index=True)
            else:
                st.caption("No cash block recorded for this obligation.")

    unsettled = [o for o in r.outcomes.values() if o.status is Status.UNSETTLED_AT_HORIZON]
    st.markdown(f"**Unsettled at the horizon in {runs[inspect_run].label}:** {len(unsettled)} obligation(s), "
                f"{money(sum(o.amount for o in unsettled))}. These are reported separately from late payments.")
    if unsettled:
        st.dataframe(pd.DataFrame([{
            "Obligation": o.obligation_id, "Purpose": o.purpose, "Payer": names[o.payer], "Recipient": names[o.recipient],
            "Amount": money(o.amount), "Due hour": o.due_hour, "Last reasons": ", ".join(o.final_reasons),
        } for o in unsettled]), hide_index=True)
    with st.expander("All obligations in this run (table view)"):
        st.dataframe(pd.DataFrame(obligation_rows(r)), hide_index=True)

    st.divider()
    st.markdown("#### Does the observation window hide anything?")
    st.caption("A payment still unsettled when the window ends may settle an hour later or never. This re-runs exactly "
               "the same payments (the same cohort) with a longer window, so delays cut off by the window can be told "
               "apart from payments that never settle under these assumptions. Value × hours grows with the window, so "
               "compare rankings only at the same window.")
    window_cols = st.columns([2, 3])
    extra_window = int(window_cols[0].number_input("Extra hours to observe", 1, max(1, 24 * 31 - H), min(24, max(1, 24 * 31 - H)),
                                                   key=f"{ns}:window_extra"))
    if H >= 24 * 31:
        st.caption("The window is already the model's maximum of 31 days.")
    elif window_cols[1].toggle("Run the longer window", key=f"{ns}:window_run", value=False,
                               help="One more comparison run per response. Off by default because it repeats every run."):
        wide = cached_window(stress_json, interventions_json, extra_window, exact)
        rows_w = []
        for k, rv in runs.items():
            if k not in wide["summaries"]:
                continue
            before = rv.result.outcomes
            after = wide["outcomes"][k]
            cut_off = [oid for oid, o in before.items() if o.status is Status.UNSETTLED_AT_HORIZON]
            later = [oid for oid in cut_off if after[oid][0] != Status.UNSETTLED_AT_HORIZON.value]
            last = max((after[oid][1] for oid in later), default=None)
            rows_w.append({
                "Run": rv.label, f"Unsettled at hour {H - 1}": len(cut_off),
                "…settle in the extra hours": len(later), "…last one in hour": "–" if last is None else str(last),
                f"Still unsettled at hour {wide['horizon'] - 1}": wide["summaries"][k]["unsettled_count"],
                f"{metric_def(rank_metric).short} ({H} h)": fmt(summaries[k][rank_metric], rank_metric),
                f"…({wide['horizon']} h)": fmt(wide["summaries"][k][rank_metric], rank_metric),
            })
        st.dataframe(pd.DataFrame(rows_w), hide_index=True)
        order_now = [row["run"] for row in comparison.ranking(rank_metric)]
        longer_ranking = sorted(intervention_keys, key=lambda k: (wide["summaries"][k][rank_metric], k))
        if order_now and order_now != longer_ranking:
            st.markdown("**The ranking changes with the longer window:** "
                        + " · ".join(runs[k].label.replace("C · ", "") for k in longer_ranking) + ".")
        elif order_now:
            st.caption("The ranking of the responses is the same with the longer window.")

# ---------------------------------------------------------------- stress lab

PLAN_LABELS = {"none": "No intervention", **{k: INTERVENTION_LABELS[k] for k in KINDS}}
PLAN_KINDS = {"none": "stress", **{k: k for k in KINDS}}
LAB_METRICS = ["overdue_value_hours", "delayed_count", "delayed_value", "unsettled_value", "peak_overdue_value"]

with tab_lab, guarded("The Stress lab"):
    if tab_lab.open is False:
        st.caption("Open this tab to run the systematic analyses.")
    else:
        st.caption("Every number on this tab comes from ordinary simulation runs of the same payment schedule: one run per "
                   "service, duration or start hour tested. Nothing is sampled, and nothing is extrapolated beyond the "
                   "tested values. Interventions use your sidebar settings (the backup's activation delay follows each outage).")

        st.markdown("#### 1 · Which service matters most?")
        c = st.columns(4)
        lab_start = slider("Outage start (hour)", 0, H - 1, start, f"lab:{ns}:start", where=c[0])
        lab_duration = slider("Duration (h)", 1, H, duration, f"lab:{ns}:duration", where=c[1])
        lab_severity = slider("Capacity lost (%)", min(10, severity), 100, severity, f"lab:{ns}:severity", where=c[2],
                              step=5 if severity % 5 == 0 else 1)
        lab_metric = c[3].selectbox("Rank by", LAB_METRICS, format_func=lambda m: METRIC_LABEL.get(m, m), key="lab:metric",
                                    **first("lab:metric", index=0))
        scan = lab_scan(base_json, lab_start, lab_duration, lab_severity, 0, activation_delay, specs_json, lab_metric)
        worst = scan[0]
        st.markdown(f"With the same {lab_duration} h outage from hour {lab_start}, **{names[worst['service']]}** causes the "
                    f"most disruption ({fmt(worst[lab_metric], lab_metric, unit=True)} by "
                    f"{RANKING_LABELS.get(lab_metric, lab_metric)}). Ranks can change with the start hour: see section 3.")
        left, right = st.columns([2, 3])
        with left:
            show_chart(charts.criticality_bars(scan, names, pal, cur, selected=service, metric=lab_metric), "lab_scan_chart")
        with right:
            st.dataframe(pd.DataFrame([{
                "Service": names[r_["service"]], "Routes down": len(r_["routes_unavailable"]),
                "Delayed": r_["delayed_count"], "Value × hours": fmt(r_["overdue_value_hours"], "overdue_value_hours"),
                "Short of cash": r_["participants_cash_short_count"],
                "Contagion steps": "–" if r_["max_generation"] is None else str(r_["max_generation"]),
                "Best intervention": (INTERVENTION_LABELS.get(r_.get("best_intervention"), "–") if r_.get("best_intervention")
                                      else ("none helps" if r_["overdue_value_hours"] else "–")),
                "Best cut": f"{r_['best_reduction_pct']:.0f}%" if r_.get("best_intervention") else "–",
                "Independent backup exists": {True: "yes", False: "no", None: "–"}[r_.get("backup_independent")],
            } for r_ in scan]), hide_index=True)
        st.caption("Best intervention per service tries a backup suggested for that service's own footprint (same "
                   "activation delay as the sidebar) plus your buffer, credit line and faster-recovery settings.")

        st.markdown("#### 2 · How long can the outage last?")
        c = st.columns([2, 3, 2])
        prof_service = c[0].selectbox("Service", service_ids, format_func=service_label, key=f"lab:{ns}:prof_service",
                                      **first(f"lab:{ns}:prof_service", index=service_ids.index(service)))
        lab_outcomes = [o for o in OUTCOMES if o != "selected_payers_on_time"]
        prof_outcome = c[1].selectbox("Outcome that must hold", lab_outcomes, format_func=OUTCOMES.get, key="lab:outcome",
                                      **first("lab:outcome", index=lab_outcomes.index("priority_on_time")))
        durations_text = c[2].text_input("Durations tested (h)", key=f"lab:{ns}:durations",
                                         **first(f"lab:{ns}:durations", value="1, 2, 3, 4, 6, 8, 10, 12, 16, 20, 24, 30, 36"))
        try:
            prof_durations = tuple(sorted({int(x) for x in durations_text.split(",") if x.strip() and 0 < int(x) <= H}))
        except ValueError:
            prof_durations = ()
            st.error("Durations must be whole hours separated by commas.")
        prof_specs = specs_json if prof_service == service else json.dumps(
            {k: v for k, v in plan_specs.items() if k != "backup_route"}, sort_keys=True)
        if prof_durations:
            prof = lab_profile(base_json, prof_service, start, prof_durations, severity, recovery_hours, prof_specs,
                               prof_outcome, json.dumps([d.model_dump(mode="json") for d in extra_disruptions]))
            show_chart(charts.profile_lines(prof["rows"], "duration_h", "Outage duration (hours)", PLAN_LABELS, PLAN_KINDS,
                                            pal, cur, marker_x=duration if prof_service == service else None,
                                            marker_label="B"), "lab_profile_chart")
            tol_rows = []
            for plan, tol in prof["tolerance"].items():
                tol_rows.append({
                    "Plan": PLAN_LABELS.get(plan, plan),
                    "Longest outage with the outcome intact": "none tested" if tol["longest_tolerated_h"] is None else f"{tol['longest_tolerated_h']} h",
                    "First breach": "none up to " + f"{max(tol['tested'])} h" if tol["first_breach_h"] is None else f"{tol['first_breach_h']} h",
                    "Note": "not monotone: holds again at some longer outages" if tol["non_monotone"] else "",
                })
            st.dataframe(pd.DataFrame(tol_rows), hide_index=True)
            none_tol = prof["tolerance"]["none"]
            st.caption(f"Outcome: {OUTCOMES[prof_outcome].lower()}. Without an intervention it holds for outages up to "
                       + ("no tested duration" if none_tol["longest_tolerated_h"] is None else f"{none_tol['longest_tolerated_h']} h")
                       + f" from hour {start}. Tested durations only; the true threshold lies between the last success and "
                       "the first breach. Outages running past the horizon leave payments unsettled (right-censoring)."
                       + (" Concurrent disruptions from the sidebar are included." if extra_disruptions else "")
                       + ("" if prof_service == service else " The backup is omitted here because it was configured for B's service."))

        st.markdown("#### 3 · When is the worst time for it to start?")
        c = st.columns([2, 2, 3])
        start_duration = slider("Duration (h)", 1, H, duration, f"lab:{ns}:start_duration", where=c[0])
        compare_key = f"lab:{ns}:{prof_service}:compare_plan"
        compare_plan = c[1].selectbox("Compare with", ["none"] + [k for k in KINDS if k in plan_specs and (k != "backup_route" or prof_service == service)],
                                      format_func=lambda k: "Nothing (stress only)" if k == "none" else PLAN_LABELS[k],
                                      key=compare_key, **first(compare_key, index=0))
        last_start = max(0, H - start_duration)
        starts = tuple(range(0, last_start + 1))
        start_specs = json.dumps({k: v for k, v in plan_specs.items() if k == compare_plan}, sort_keys=True)
        srows = lab_starts(base_json, prof_service, start_duration, starts, severity, recovery_hours, start_specs)
        show_chart(charts.profile_lines(srows, "start_hour", "Outage start hour", PLAN_LABELS, PLAN_KINDS, pal, cur,
                                        marker_x=start if prof_service == service else None, marker_label="B"),
                   "lab_start_chart")
        none_rows = [x for x in srows if x["plan"] == "none"]
        if none_rows:
            hi = max(none_rows, key=lambda x: (x["overdue_value_hours"], -x["start_hour"]))
            lo = min(none_rows, key=lambda x: (x["overdue_value_hours"], x["start_hour"]))
            harmless = [x["start_hour"] for x in none_rows if x["overdue_value_hours"] == 0]
            st.caption(f"{names[prof_service]}, {start_duration} h outage: the worst tested start is hour {hi['start_hour']} "
                       f"({fmt(hi['overdue_value_hours'], 'overdue_value_hours')}, {hi['delayed_count']} delayed); the mildest is "
                       f"hour {lo['start_hour']} ({fmt(lo['overdue_value_hours'], 'overdue_value_hours')})."
                       + (f" {len(harmless)} of {len(none_rows)} start hours delay nothing at all." if harmless else "")
                       + f" Starts after hour {last_start} are not tested, so that the outage ends within the horizon.")
        if st.toggle("Show the full start × duration grid (one run per cell)", key=f"lab:{ns}:surface",
                     **first(f"lab:{ns}:surface", value=False)):
            grid_starts = tuple(range(0, H, 2))
            grid_durations = tuple(d for d in (1, 2, 4, 6, 8, 12, 16, 24, 36) if d <= H)
            surf = lab_surface(base_json, prof_service, grid_starts, grid_durations, severity)
            show_chart(charts.surface_heatmap(surf, pal, cur), "lab_surface_chart")
            st.caption(f"Overdue value × hours with no intervention, {len(grid_starts) * len(grid_durations)} runs. "
                       "Darker = more disruption. Long outages that start late run past the horizon.")

# ------------------------------------------------------------ scenario editor

with tab_editor, guarded("The scenario editor"):
    st.markdown("#### Edit the scenario")
    st.caption("Change balances, capacities and the payment schedule, then validate. Edits live only in this browser "
               "session (nothing is written to disk) and every edit is re-validated; download the JSON to keep it. "
               "All data stay synthetic: do not enter real or confidential information.")
    parties = participant_ids + [e.id for e in scenario.external_parties]
    with st.form("scenario_editor"):
        g = st.columns(3)
        bal_pct = g[0].number_input("Scale opening balances (%)", 0, 1000, 100, step=10, key="ed:bal_pct")
        amt_pct = g[1].number_input("Scale obligation amounts (%)", 1, 1000, 100, step=10, key="ed:amt_pct")
        shift = g[2].number_input("Shift every due hour by (h)", -H, H, 0, key="ed:shift",
                                  help="Positive = later. Payments shifted outside the horizon are rejected by validation.")
        st.markdown("**Participants**")
        parts_df = st.data_editor(pd.DataFrame([{
            "id": p.id, "name": p.name, "sector": p.sector, f"opening balance ({cur.code})": cur.to_major(p.initial_balance),
        } for p in scenario.participants]), disabled=["id"], hide_index=True, key="ed:parts")
        st.markdown("**Services**")
        svc_df = st.data_editor(pd.DataFrame([{
            "id": x.id, "name": x.name, "kind": x.kind.value,
            "capacity per hour": x.capacity_per_hour if x.capacity_per_hour is not None else None,
        } for x in scenario.services]), disabled=["id", "kind"], hide_index=True, key="ed:svc",
            column_config={"capacity per hour": st.column_config.NumberColumn(min_value=1, step=1,
                                                                              help="Empty = not throughput-limited")})
        st.markdown("**Obligations** (add or delete rows; routes separated by `;`)")
        obl_df = st.data_editor(pd.DataFrame([{
            "id": o.id, "payer": o.payer, "recipient": o.recipient, f"amount ({cur.code})": cur.to_major(o.amount),
            "due hour": o.due_hour, "priority": o.priority, "routes": ";".join(o.routes), "purpose": o.purpose,
        } for o in scenario.obligations]), num_rows="dynamic", hide_index=True, key="ed:obl",
            column_config={
                "payer": st.column_config.SelectboxColumn(options=parties, required=True),
                "recipient": st.column_config.SelectboxColumn(options=parties, required=True),
                "due hour": st.column_config.NumberColumn(min_value=0, max_value=H - 1, step=1),
                "priority": st.column_config.NumberColumn(min_value=1, max_value=9, step=1, help="1 = most urgent"),
            })
        submitted = st.form_submit_button("Validate and apply", type=MAIN_BUTTON)
    if submitted:
        def _num(value, default=None):
            if value is None or (isinstance(value, float) and math.isnan(value)):
                return default
            return value

        data = scenario.model_dump(mode="json")
        try:
            data["participants"] = [{**p, "name": str(row["name"]), "sector": str(row["sector"] or ""),
                                     "initial_balance": scaled(cur.to_minor(_num(row[f"opening balance ({cur.code})"], 0)),
                                                               bal_pct)}
                                    for p, (_, row) in zip(data["participants"], parts_df.iterrows())]
            data["services"] = [{**x, "name": str(row["name"]),
                                 "capacity_per_hour": None if _num(row["capacity per hour"]) is None else int(row["capacity per hour"])}
                                for x, (_, row) in zip(data["services"], svc_df.iterrows())]
            obligations_out = []
            for index, (_, row) in enumerate(obl_df.iterrows()):
                amount = _num(row[f"amount ({cur.code})"])
                due = _num(row["due hour"])
                obligations_out.append({
                    "id": str(row["id"]).strip() if _num(row["id"]) not in (None, "") else f"new_{index + 1}",
                    "payer": row["payer"], "recipient": row["recipient"],
                    "amount": scaled(cur.to_minor(amount), amt_pct) if amount is not None else 0,
                    "due_hour": int(due) + int(shift) if due is not None else -1,
                    "priority": int(_num(row["priority"], 3)),
                    "routes": [x.strip() for x in str(_num(row["routes"], "")).replace(",", ";").split(";") if x.strip()],
                    "purpose": str(_num(row["purpose"], "")),
                })
            data["obligations"] = obligations_out
            edited = Scenario.model_validate(data)
        except ValidationError as exc:
            st.error("Not applied: the edited scenario failed validation. Fix these and apply again.", icon=":material/block:")
            st.markdown("\n".join(f"- {plain(line)}" for line in friendly_errors(exc)))
        except (TypeError, ValueError, KeyError) as exc:
            st.error(f"Not applied: {plain(str(exc))}", icon=":material/block:")
        else:
            st.session_state[edit_key] = scenario_json(edited)
            for k in ("ed:parts", "ed:svc", "ed:obl", "ed:bal_pct", "ed:amt_pct", "ed:shift"):
                st.session_state.pop(k, None)
            st.rerun()
    if edit_key in st.session_state:
        st.download_button("Download the edited scenario (.json)", data=st.session_state[edit_key],
                           file_name=f"{sid}_edited.json", mime="application/json", key="ed:download")
        st.caption("Run it later with `cyberliquidity run <file>` or upload it in the sidebar.")

# ---------------------------------------------------------------------- model

with tab_model, guarded("The model note"):
    with st.expander("Glossary of terms", icon=":material/menu_book:", expanded=True):
        render_glossary()
    if MODEL_NOTE.exists():
        st.markdown(MODEL_NOTE.read_text(encoding="utf-8"))
    else:
        st.info("docs/MODEL.md not found.")
    st.markdown("#### How run B relates to the file")
    if exact:
        st.markdown("**Exact replay.** Run B is the file as written: every disruption and every intervention it applies. "
                    f"Its results digest `{comparison.runs['B'].digest()[:16]}…` is the one `cyberliquidity run` prints "
                    "for the same file.")
    elif transformations:
        st.markdown("**Comparison built from the file.** Run B differs from the file in these ways:\n"
                    + "\n".join(f"- {t}" for t in transformations))
    else:
        st.markdown("**Comparison built from the file, unchanged:** run B uses the file's disruptions as written "
                    "(the file applies no interventions).")
    st.caption(f"File scenario digest `{scenario_digest(scenario)[:16]}…`; run B scenario digest "
               f"`{scenario_digest(comparison.runs['B'].scenario)[:16]}…`.")
    with st.expander("Scenario JSON for run B (exactly what was simulated)"):
        st.code(json.dumps(comparison.runs["B"].scenario.model_dump(mode="json"), indent=2)[:20000], language="json")

# ---------------------------------------------------------------------- footer

st.divider()
audits = {key: audit(rv.result) for key, rv in runs.items()}
failed = {key: report for key, report in audits.items() if not report.ok}
if failed:
    st.error("**Integrity audit failed** for " + ", ".join(runs[k].label for k in failed) + ". Do not rely on these "
             "numbers; please report this as a bug.\n\n"
             + "\n".join(f"- {plain(line)}" for report in failed.values() for line in report.failures[:3]),
             icon=":material/gpp_bad:")
else:
    movements = sum(report.entries for report in audits.values())
    settled = sum(report.settlements for report in audits.values())
    st.caption(f":material/verified_user: **Integrity audit passed** for all {len(audits)} runs on this page "
               f"({len(next(iter(audits.values())).checks)} checks each): {movements:,} cash movements replay to every "
               f"recorded balance, {settled:,} settlements match their obligations, routes, capacity and cash movements, "
               "and outcomes, hourly series and totals rebuild exactly. It checks the bookkeeping, not that the "
               "settlement rules chose these settlements (the differential tests do that).  \n"
               f"CyberLiquidity {__version__} · scenario digest `{scenario_digest(scenario)[:16]}` · {DISCLAIMER}")
