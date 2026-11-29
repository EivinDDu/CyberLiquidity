"""Headless smoke tests of the Streamlit interface (runs the real script; no browser)."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

pytest.importorskip("streamlit")
from streamlit.testing.v1 import AppTest  # noqa: E402

from cyberliquidity import DISCLAIMER  # noqa: E402

APP = str(Path(__file__).resolve().parents[1] / "app" / "streamlit_app.py")
TABS = ["Overview", "Contagion", "Network", "Timeline", "Interventions & evidence", "Stress lab", "Scenario editor",
        "Model & assumptions"]


def _run(at: AppTest, errors_ok: bool = False) -> AppTest:
    """Run the script; fail on an uncaught exception, and also on an error box (a tab's error boundary turns a
    failure into ``st.error``, which a test must not mistake for success) or a reported internal inconsistency."""
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    if not errors_ok:
        assert not at.error, [e.value for e in at.error]
    assert not [w.value for w in at.warning if "report this as a bug" in w.value]
    # no Python list or dict printed where a reader expects words or a number (a count shown as "['a', 'b']")
    shown = [*_texts(at), *(str(m.value) for m in at.metric), *(str(m.delta) for m in at.metric if m.delta)]
    assert not [t for t in shown if "['" in t or "{'" in t], [t for t in shown if "['" in t or "{'" in t][:3]
    return at


def _texts(at: AppTest) -> list[str]:
    return [e.value for kind in (at.markdown, at.caption, at.subheader, at.info, at.warning, at.success) for e in kind]


def _app(tab: str | None = None) -> AppTest:
    at = AppTest.from_file(APP, default_timeout=180)
    if tab:
        at.session_state["tab"] = tab
    return _run(at)


def _upload(data: dict, tab: str | None = None, name: str = "scenario.json") -> AppTest:
    at = _app(tab)
    at.sidebar.selectbox[0].set_value("Upload your own scenario…")
    _run(at)
    at.sidebar.file_uploader[0].set_value((name, json.dumps(data).encode(), "application/json"))
    return _run(at)


def _mode(at: AppTest, value: str) -> AppTest:
    next(r for r in at.sidebar.radio if r.label == "Use this file to").set_value(value)
    return _run(at)


ESSENTIAL = {  # one line each tab must show, so a tab that silently renders nothing fails
    "Overview": "#### The answer",
    "Contagion": "#### How far does the disruption travel?",
    "Network": "**Services in hour",
    "Timeline": "**Overdue value (backlog) over time**",
    "Interventions & evidence": "#### How robust is the ranking?",
    "Stress lab": "#### 1 · Which service matters most?",
    "Scenario editor": "#### Edit the scenario",
    "Model & assumptions": "#### How run B relates to the file",
}


def _text(at: AppTest) -> str:
    return "\n".join(_texts(at))


def _tile(at: AppTest, label: str) -> tuple[str, str]:
    """(value, note) of an Overview decision tile: a caption label, a subheader value and a caption note."""
    captions = [c.value for c in at.caption]
    i = captions.index(label)
    position = sum(1 for c in captions[:i + 1] if c in DECISION_TILES) - 1  # the tiles are the page's first subheaders
    return at.subheader[position].value, captions[i + 1]


DECISION_TILES = ("Payments delayed", "Participants short of cash", "Best tested response", "What changes the answer")


def test_default_scenario_renders_with_disclaimer_and_the_answer():
    at = _app()
    assert _tile(at, "Payments delayed") == ("20 of 138", "20 later than without the disruption")
    assert _tile(at, "Participants short of cash") == ("4", "4 only with the disruption")
    assert _tile(at, "Best tested response") == ("Backup payment provider",
                                                 "Overdue value × hours: −88% against run B")
    assert _tile(at, "What changes the answer") == ("Outage duration, response delivery",
                                                       "Of 12 variants tested; see Interventions & evidence")
    assert any(DISCLAIMER in i.value for i in at.info)  # the synthetic-data notice is always on the page
    text = _text(at)
    assert "#### The answer" in text and "payments are delayed" in text and "run short of cash" in text
    assert "Baseline vs stress vs intervention" in text
    assert ":orange-badge[:material/science: Synthetic data]" in text
    assert len(at.dataframe) >= 4


def test_footer_reports_the_integrity_audit_of_every_run():
    at = _app()
    footer = next(c.value for c in at.caption if "Integrity audit" in c.value)
    runs = int(re.search(r"for all (\d+) runs on this page", footer).group(1))
    assert runs >= 8 and "**Integrity audit passed**" in footer  # A, B, the six responses and the pairs
    assert "(12 checks each)" in footer and "settlements match their obligations" in footer
    assert "not that the settlement rules chose these settlements" in footer  # says what it does not check
    assert DISCLAIMER in footer and "scenario digest" in footer


def test_guide_and_export_menus():
    at = _app()
    text = _text(at)
    assert "1 · Pick a scenario" in text and "4 · Read the answer" in text  # quick start (Overview and Guide menu)
    assert "**Gridlock**" in text  # glossary
    labels = [b.proto.label for b in at.get("download_button")]
    assert labels == ["Download briefing report (.html)", "Download all runs (.zip)", "Download stressed scenario (B) JSON"]


def test_a_scenario_that_fails_the_checks_is_explained_not_simulated():
    at = AppTest.from_file(APP, default_timeout=120)
    at.session_state["edited:default_72h.json"] = '{"id": "x", "participants": "<b>not a list</b>"}'
    _run(at, errors_ok=True)
    assert [e.value for e in at.error] == ["**The edited scenario is not a valid scenario.** Nothing was simulated."]
    problems = next(m.value for m in at.markdown if m.value.startswith("- "))
    assert "participants\\: Input should be a valid array" in problems and "<b>" not in problems  # escaped Markdown
    assert not at.tabs  # stopped before anything was simulated


def test_error_boundary_contains_a_failure_to_its_section():
    def page():
        import streamlit as st

        from ui.layout import guarded

        with guarded("The first section"):
            raise ValueError("boom")
        st.markdown("after the first section")
        with guarded("The second section"):
            st.stop()  # Streamlit's own control flow passes through
        st.markdown("never shown")

    at = AppTest.from_function(page)
    at.run()
    assert not at.exception
    assert at.error[0].value.startswith("**The first section could not be shown.**")
    assert [m.value for m in at.markdown] == ["after the first section"]
    assert at.caption[0].value == "Error type: `ValueError`"


@pytest.mark.parametrize("tab", TABS)
def test_every_tab_renders(tab):
    at = _app(tab)
    assert ESSENTIAL[tab] in _text(at)
    if tab == "Stress lab":
        text = _text(at)
        assert "1 · Which service matters most?" in text and "3 · When is the worst time for it to start?" in text
        assert "Longest outage with the outcome intact" in str([df.value.columns.tolist() for df in at.dataframe])


@pytest.mark.parametrize("kind", ["backup_route", "liquidity_buffer", "credit_line", "faster_recovery", "offsetting",
                                  "priority_reserve"])
def test_each_intervention_can_be_selected(kind):
    at = _app()
    at.sidebar.radio(key="default-72h:kind").set_value(kind)
    _run(at)


def test_the_answer_and_the_evidence_include_the_robustness_check():
    at = _app("Interventions & evidence")
    text = _text(at)
    assert "How robust is the ranking?" in text and "How robust is this ranking?" in text
    assert "minimax" in text
    columns = [df.value.columns.tolist() for df in at.dataframe]
    assert ["Option", "Best (or within 1%)", "Largest shortfall against the best", "In variant", "Reduction range",
            "Makes it worse in"] in columns
    table = next(df.value for df in at.dataframe if df.value.columns[0] == "Option")
    assert "No intervention" in table["Option"].tolist()  # doing nothing is one of the options
    assert any("Check: the configured case reproduces the comparison above" in c.value for c in at.caption)


def test_the_combined_robustness_check_runs_on_demand():
    at = _app("Interventions & evidence")
    at.toggle(key="default-72h:joint").set_value(True)
    _run(at)
    text = _text(at)
    assert "plus combinations of adverse changes" in text and "of the 18 assumption variants" in text
    assert any("Check: the configured case reproduces the comparison above" in c.value for c in at.caption)


def test_a_count_metric_is_shown_as_a_count():
    at = _app("Interventions & evidence")
    at.sidebar.selectbox(key="rank_metric").set_value("delayed_count")
    _run(at)
    table = next(df.value for df in at.dataframe if df.value.columns[0] == "Option")
    shortfalls = table["Largest shortfall against the best"].tolist()
    assert all(x.split(" (")[0].endswith("payments") for x in shortfalls), shortfalls
    assert not any("·h" in x for x in shortfalls)


def test_the_observation_window_check_reuses_the_same_payments():
    at = _app("Interventions & evidence")
    at.toggle(key="default-72h:window_run").set_value(True)
    _run(at)
    table = next(df.value for df in at.dataframe if df.value.columns[0] == "Run")
    assert table.columns[1] == "Unsettled at hour 71" and "Still unsettled at hour 95" in table.columns
    assert any("ranking of the responses is the same with the longer window" in c.value for c in at.caption)


def test_the_cluster_scenario_shows_offsetting_and_the_reserve_trade_off():
    at = _app()
    at.sidebar.selectbox[0].set_value("cluster_gridlock_48h.json")
    _run(at)
    answer = next(m.value for m in at.markdown if m.value.startswith("**Most effective"))
    assert "Multilateral offsetting" in answer and "gridlock" in answer
    assert "Payroll-protection reserve (**" in answer and "higher**" in answer
    # a narrower reserve rule (one firm, short look-ahead) is configurable and still renders
    at.sidebar.multiselect(key="cluster-gridlock-48h:reserve_parts").set_value(["birch"])
    at.sidebar.slider(key="cluster-gridlock-48h:reserve_lookahead").set_value(4)
    _run(at)


@pytest.mark.parametrize("layer", ["Operational dependencies", "Financial obligations", "Payment routing (coupling)"])
def test_network_layers_render(layer):
    at = _app("Network")
    at.radio(key="net_layer").set_value(layer)
    _run(at)


def test_other_scenario_and_disruption_controls():
    at = _app()
    at.sidebar.selectbox[0].set_value("three_participant.json")
    _run(at)
    at = _app()
    at.sidebar.selectbox(key="default-72h:service").set_value("idp_keygate")
    _run(at)
    assert any("Not independent" in w.value for w in at.sidebar.warning)


def test_concurrent_disruption_reaches_the_briefing():
    at = _app()
    at.sidebar.number_input(key="default-72h:n_extra").set_value(1)
    _run(at)
    assert "Concurrently:" in _text(at)
    assert " and " in next(m.value for m in at.markdown if m.value.startswith("**If**"))


def test_scenario_editor_applies_validated_edits_and_rejects_invalid_ones():
    at = _app("Scenario editor")
    at.number_input(key="ed:shift").set_value(72)  # pushes every payment outside the 72 h horizon
    next(b for b in at.button if b.label == "Validate and apply").click()
    _run(at, errors_ok=True)
    assert any("failed validation" in e.value for e in at.error)
    assert "edited:default_72h.json" not in at.session_state

    at = _app("Scenario editor")
    at.number_input(key="ed:bal_pct").set_value(300)  # triple every opening balance
    next(b for b in at.button if b.label == "Validate and apply").click()
    _run(at)
    assert "edited:default_72h.json" in at.session_state
    assert any("edited" in i.value for i in at.sidebar.info)


# ------------------------------------------------------------- files: replay, comparison, uploads


def _file_with_more() -> dict:
    """Two disruptions and applied interventions: the v0.4 app kept only the first disruption and dropped the rest."""
    three = json.loads((Path(APP).parents[1] / "scenarios" / "three_participant.json").read_text())
    three["id"] = "probe-two"
    three["disruptions"] = three["disruptions"] + [
        {"id": "D2", "service": "provider_b", "start_hour": 2, "duration_hours": 4, "severity_pct": 100,
         "recovery_hours": 2, "recovery_capacity_pct": 35, "description": "Second provider down"}]
    three["interventions"] = [dict(three["candidate_interventions"][0], id="file_buffer"),
                              {"type": "offsetting", "id": "file_offsetting", "active_from_hour": 0}]
    return three


def test_an_uploaded_file_is_replayed_exactly_by_default():
    from cyberliquidity import Scenario, simulate

    data = _file_with_more()
    at = _upload(data, "Model & assumptions")
    text = _text(at)
    assert ":blue-badge[:material/replay: Exact replay of the file]" in text
    assert simulate(Scenario.model_validate(data)).digest()[:16] in text  # what `cyberliquidity run` prints
    assert "**Exact replay.**" in text
    # a response that cannot be combined with the file's own interventions is not compared, and says why
    at = _upload(data, "Interventions & evidence")
    assert any(c.value.startswith("Multilateral offsetting is not compared") for c in at.caption)


def test_a_comparison_built_from_a_file_lists_every_change():
    from cyberliquidity import Scenario
    from cyberliquidity.export import scenario_digest
    from cyberliquidity.variants import stress

    data = _file_with_more()
    at = _mode(_upload(data, "Model & assumptions"), "compare")
    text = _text(at)
    assert "Removed the 2 intervention(s) the file applies (`file_buffer`, `file_offsetting`)" in text
    assert "Concurrently:" in text  # D2 from the file is kept and editable
    assert scenario_digest(stress(Scenario.model_validate(data)))[:16] in text  # B = the file's disruptions, no interventions
    next(x for x in at.sidebar.slider if x.label == "Outage start (hour)").set_value(5)
    _run(at)
    assert "Changed disruption D1" in _text(at)


def test_two_uploads_do_not_share_edits_or_settings():
    first = _file_with_more()
    second = dict(first, name="Another upload")
    at = _upload(first, "Scenario editor", "first.json")
    at.number_input(key="ed:bal_pct").set_value(200)
    next(b for b in at.button if b.label == "Validate and apply").click()
    _run(at)
    assert any("edited" in i.value for i in at.sidebar.info)
    at.sidebar.file_uploader[0].set_value(("second.json", json.dumps(second).encode(), "application/json"))
    _run(at)
    assert not any("edited" in i.value for i in at.sidebar.info)  # the edit belonged to the first file
    assert len([k for k in at.session_state if str(k).startswith("edited:upload-")]) == 1


ONE_HOUR = {
    "schema_version": "1.0", "id": "one-hour", "name": "One hour", "synthetic": True,
    "currency": {"code": "XTS", "minor_units": 0}, "horizon_hours": 1,
    "services": [{"id": "S", "name": "Provider", "kind": "payment_provider", "capacity_per_hour": 2},
                 {"id": "T", "name": "Backup", "kind": "payment_provider"}],
    "routes": [{"id": "r", "name": "Route", "path": ["S"]}, {"id": "t", "name": "Backup route", "path": ["T"]}],
    "participants": [{"id": "A", "name": "A", "initial_balance": 50}, {"id": "B", "name": "B", "initial_balance": 0}],
    "external_parties": [],
    "obligations": [{"id": "O1", "payer": "A", "recipient": "B", "amount": 100, "due_hour": 0, "routes": ["r"]},
                    {"id": "O2", "payer": "B", "recipient": "A", "amount": 30, "due_hour": 0, "routes": ["r"]}],
    "disruptions": [{"id": "D1", "service": "S", "start_hour": 0, "duration_hours": 1}],
    "interventions": [], "candidate_interventions": [],
}


@pytest.mark.parametrize("mode", ["replay", "compare"])
@pytest.mark.parametrize("tab", TABS)
def test_a_one_hour_scenario_renders_everywhere(tab, mode):
    at = _upload(ONE_HOUR, tab)
    if mode == "compare":
        at = _mode(at, mode)
        assert any("the only possible value in this scenario" in c.value for c in at.sidebar.caption)
    assert ESSENTIAL[tab] in _text(at)
