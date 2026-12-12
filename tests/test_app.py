"""The widget's engine API: the same calls the browser worker makes, against a real folder."""

from __future__ import annotations

import dataclasses
import io
import json
import math
import re
import shutil
import zipfile
from datetime import date
from pathlib import Path

import numpy as np
import pytest
import synth
from scipy import signal

import dechatter
from dechatter import browser, plan, session
from dechatter.app import TIMELINE_FILE, App
from dechatter.config import (
    ONLY_WITH,
    ConfigError,
    Direction,
    SpindleControl,
    Vary,
    load_setup,
    read_setup,
)
from dechatter.detect import Verdict
from dechatter.plan import Plan, envelope

MACHINE = synth.Machine()
NAME = "al-10mm"
BROWSER_RATE = 48000


def not_json(constant: str):
    raise ValueError(f"{constant} is not valid JSON")


class Engine:
    """Calls go through `browser.call`, so replies are decoded exactly as the widget does."""

    def __init__(self, root) -> None:
        self.root = root
        self.sessions = browser.Sessions(root)

    def call(self, method: str, *args):
        reply = browser.call(self.sessions, method, *args)
        if isinstance(reply, bytes):
            return reply
        # As strict as the widget's JSON.parse: no NaN or Infinity.
        decoded = json.loads(reply, parse_constant=not_json)
        if "error" in decoded:
            raise RuntimeError(decoded["error"])
        return decoded["ok"]

    def run_round(
        self,
        number: int,
        *,
        abort_in_pass: int | None = None,
        gain: float = 1.0,
        speed_change_s: float = 0.0,
        machine: synth.Machine = MACHINE,
    ):
        """Record what the simulated machine sounds like cutting the round, as the mic would."""
        plan = Plan.load(session.round_dir(self.root / NAME, number) / session.PLAN_FILE)
        heard = synth.record(
            plan,
            machine,
            seed=number,
            abort_in_pass=abort_in_pass,
            speed_change_s=speed_change_s,
            facing=synth.Facing.HEARD,
        )
        heard = heard * gain
        # Browsers capture at 48 kHz, far above the simulated machine's own bandwidth.
        heard = signal.resample_poly(heard, BROWSER_RATE, synth.RATE).astype(np.float32)
        self.call("record_start", NAME, number)
        timeline = json.dumps(
            synth.timeline(
                plan,
                abort_in_pass=abort_in_pass,
                speed_change_s=speed_change_s,
                facing=synth.Facing.HEARD,
            )
        )
        return self.call("record_stop", NAME, memoryview(heard), float(BROWSER_RATE), timeline)


@pytest.fixture
def engine(tmp_path) -> Engine:
    """A session whose setup was saved through the wizard with the values it offered."""
    engine = Engine(tmp_path / "sessions")
    engine.call("create", NAME)
    engine.call("save_setup", NAME, json.dumps(engine.call("setup_form", NAME)["values"]))
    return engine


def converge(engine, setup, machine: synth.Machine = MACHINE, **run) -> dict:
    """Plan and run rounds until the planner stops, checking every verdict against the machine."""
    for _ in range(16):
        state = engine.call("plan", NAME, "fresh")
        number = state["rounds"][-1]["round"]
        assert state["next"] == "run"
        program = engine.call("program", NAME, number, "mm")
        assert program == (session.round_dir(engine.root / NAME, number) / "program.nc").read_text()
        assert program.rstrip().endswith("M30")
        # An inch machine gets the program in inches and stays in them.
        assert "G20 G90 G94 G17" in engine.call("program", NAME, number, "in").splitlines()
        state = engine.run_round(number, machine=machine, **run)
        latest = state["rounds"][-1]
        assert latest["analysed"]
        for p in latest["passes"]:
            if p["kind"] != "test":
                continue
            truth = machine.chatters(p["rpm"], p["width_mm"], setup.tool.flutes, p["depth_mm"])
            assert p["verdict"] == ("unstable" if truth else "stable")
        if state["next"] in ("converged", "sweep", "check"):
            return state
    pytest.fail("did not converge in 16 rounds")


def test_a_reply_never_carries_a_value_json_cannot_hold():
    class Broken:
        def state(self):
            return {"prominence_db": float("nan")}

    reply = json.loads(browser.call(Broken(), "state"), parse_constant=not_json)
    assert reply["error"].startswith("internal error in state: ValueError")


def test_a_session_0_5_0_wrote_nan_into_still_opens_and_analyses_again(engine):
    """0.5.0 analysed a silent cut window to NaN and saved it; such a session must still be
    read, with those readings dropped, so its round can be analysed again."""
    engine.call("plan", NAME, "fresh")
    engine.run_round(1)
    path = session.round_dir(engine.root / NAME, 1) / session.RESULTS_FILE
    data = json.loads(path.read_text(encoding="utf-8"))
    silent, overruled, loud = data["passes"][-1], data["passes"][-2], data["passes"][-3]
    silent.update(prominence_db=float("nan"), excess_db=float("nan"), detected="stable")
    silent.update(verdict="stable")
    overruled.update(prominence_db=float("nan"), detected="stable", verdict="unstable")
    loud.update(prominence_db=40.0, excess_db=float("inf"), detected="unstable")
    loud.update(verdict="unstable")
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")  # as 0.5.0 wrote it

    passes = engine.call("state", NAME)["rounds"][0]["passes"]
    assert (passes[-1]["verdict"], passes[-1]["prominence_db"]) == (None, None)
    # A verdict set by hand is the operator's, not the reading's: it stays.
    assert (passes[-2]["verdict"], passes[-2]["prominence_db"]) == ("unstable", None)
    # Only the number that is not one goes: a reading with a real prominence keeps its verdict.
    assert (passes[-3]["verdict"], passes[-3]["prominence_db"]) == ("unstable", 40.0)
    loaded = session.Results.load(path).passes[-3]
    assert (loaded.excess_db, loaded.detected) == (None, Verdict.UNSTABLE)

    passes = engine.call("analyze", NAME, 1)["rounds"][0]["passes"]
    assert all(p["prominence_db"] is not None for p in passes if p["status"] == "analysed")


def test_session_runs_to_convergence(engine, setup):
    state = engine.call("state", NAME)
    assert state["next"] == "plan" and state["rounds"] == []

    state = converge(engine, setup)

    assert state["best"][0]["mrr_cm3_min"] > 12
    assert len(state["observations"]) == sum(
        p["kind"] == "test" for r in state["rounds"] for p in r["passes"]
    )
    timeline = json.loads((engine.root / NAME / "round-01" / TIMELINE_FILE).read_text())
    assert timeline[0]["event"] == "record"


def test_manual_spindle_session_converges_despite_the_stops_to_change_speed(engine, setup):
    form = engine.call("setup_form", NAME)["values"]
    form["machine"]["spindle"] = "manual"
    assert engine.call("save_setup", NAME, json.dumps(form))["spindle"] == "manual"

    state = converge(engine, setup, speed_change_s=12.0)
    assert state["best"][0]["mrr_cm3_min"] > 12


def test_speed_stops_plan_only_there_and_every_cut_is_shown_at_the_speed_heard(engine):
    stops = [1300, 1700, 2100, 2500, 2900, 3300, 3700, 4100, 4500, 4900]
    form = engine.call("setup_form", NAME)["values"]
    assert form["machine"]["speed_stops_rpm"] == []
    form["machine"]["spindle"] = "manual"
    form["machine"]["speed_stops_rpm"] = stops
    assert engine.call("save_setup", NAME, json.dumps(form))["speed_stops_rpm"] == stops

    state = engine.call("plan", NAME, "fresh")
    assert {p["rpm"] for p in state["rounds"][0]["passes"]} <= set(stops)
    asks = [s for s in engine.call("steps", NAME, 1, "mm") if s["step"] == "set-spindle"]
    assert [(s["stop"], s["stops"]) for s in asks] == [
        (stops.index(s["rpm"]) + 1, len(stops)) for s in asks
    ]

    # The simulated spindle runs 2% slow: every cut is placed where it was heard.
    state = engine.run_round(1, speed_change_s=12.0)
    tests = [p for p in state["rounds"][0]["passes"] if p["kind"] == "test"]
    for p in tests:
        assert p["heard_rpm"] == pytest.approx(p["rpm"] * (1 + MACHINE.rpm_error), abs=3)
        assert p["chip_load_cut_mm"] == pytest.approx(
            p["chip_load_mm"] / (1 + MACHINE.rpm_error), rel=0.01
        )
    assert sorted(o["rpm"] for o in state["observations"]) == sorted(p["heard_rpm"] for p in tests)
    assert {o["asked_rpm"] for o in state["observations"]} <= set(stops)
    best = state["best"][0]
    assert best["speed"] == "heard" and best["ask_rpm"] == best["asked_rpm"]
    assert best["rpm"] == pytest.approx(best["asked_rpm"] * (1 + MACHINE.rpm_error), abs=3)
    assert best["feed_mm_min"] == round(
        state["summary"]["chip_load_mm"] * state["summary"]["flutes"] * best["asked_rpm"]
    )

    page = engine.call("report_html", NAME, "mm")
    assert "<th>Asked (rpm)</th><th>Heard (rpm)</th>" in page
    first = tests[0]
    assert f"<td>{first['rpm']}</td><td>{first['heard_rpm']:.0f}</td>" in page
    assert "<th>Heard (rpm)</th><th>Set the spindle to (rpm)</th>" in page
    assert f"<td>{best['rpm']:.0f}</td><td>{best['ask_rpm']:.0f}</td>" in page

    # The stops only bound the search: they may change once a round was cut.
    form["machine"]["speed_stops_rpm"] = [*stops, 5000]
    assert engine.call("save_setup", NAME, json.dumps(form))["speed_stops_rpm"][-1] == 5000
    form["machine"]["spindle"] = "program"
    with pytest.raises(RuntimeError, match='only with spindle = "manual"'):
        engine.call("save_setup", NAME, json.dumps(form))


def test_a_shallower_depth_is_tried_from_the_stable_widths_and_wins_where_the_machine_allows(
    engine, setup
):
    form = engine.call("setup_form", NAME)["values"]
    form["cut"]["other_depths_mm"] = [4.0]
    engine.call("save_setup", NAME, json.dumps(form))
    deep = form["cut"]["axial_depth_mm"]
    # On this machine a shallower cut can be much wider before it chatters.
    machine = synth.Machine(reference_depth_mm=deep)

    state = converge(engine, setup, machine)

    order = [r["level_mm"] for r in state["rounds"]]
    assert order == sorted(order, reverse=True) and set(order) == {deep, 4.0}
    tests = lambda depth: [  # noqa: E731
        p
        for r in state["rounds"]
        if r["level_mm"] == depth
        for p in r["passes"]
        if p["kind"] == "test"
    ]
    stable_deep = {(p["rpm"], p["width_mm"]) for p in tests(deep) if p["verdict"] == "stable"}
    # Nothing already known to be stable is cut again, and the search starts where it left off.
    assert not stable_deep & {(p["rpm"], p["width_mm"]) for p in tests(4.0)}
    assert min(p["width_mm"] for p in tests(4.0)) > machine.floor_mm
    best = state["best"][0]
    assert best["depth_mm"] == 4.0
    assert best["mrr_cm3_min"] > max(
        b["mrr_cm3_min"] for b in state["best"] if b["depth_mm"] == deep
    )


def test_a_deeper_cut_is_refused_on_a_block_whose_face_is_only_flat_higher_up(engine):
    form = engine.call("setup_form", NAME)["values"]
    form["cut"]["other_depths_mm"] = [4.0]
    engine.call("save_setup", NAME, json.dumps(form))
    machine = synth.Machine(reference_depth_mm=5.0)
    state = engine.call("state", NAME)
    while state["next_level_mm"] == 5.0:
        state = engine.call("plan", NAME, "fresh")
        state = engine.run_round(state["rounds"][-1]["round"], machine=machine)
    state = engine.call("plan", NAME, "fresh")
    state = engine.run_round(state["rounds"][-1]["round"], machine=machine)
    assert state["rounds"][-1]["level_mm"] == 4.0

    # The operator hears that a 5 mm cut was stable after all: there is more to try at 5 mm,
    # but this block was cut flat only down to 4 mm.
    flips = [
        (r["round"], p["id"])
        for r in state["rounds"]
        if r["level_mm"] == 5.0
        for p in sorted(r["passes"], key=lambda p: -p["width_mm"])
        if p["verdict"] == "unstable"
    ]
    for number, pass_id in flips:
        state = engine.call("set_verdict", NAME, number, pass_id, "stable")
        if state["next_level_mm"] == 5.0:
            break
    assert state["next"] == "plan" and state["next_level_mm"] == 5.0
    with pytest.raises(RuntimeError, match="only flat down to 4 mm"):
        engine.call("plan", NAME, "same")
    assert engine.call("plan", NAME, "fresh")["rounds"][-1]["level_mm"] == 5.0


def test_planning_waits_until_the_template_setup_is_filled_in(engine):
    engine.call("create", "untouched")
    state = engine.call("state", "untouched")
    assert state["next"] == "setup"
    with pytest.raises(RuntimeError, match="still the example template"):
        engine.call("plan", "untouched", "same")
    assert not list((engine.root / "untouched").glob("round-*"))

    # Saving the wizard, even on the values it offered, describes the machine.
    form = engine.call("setup_form", "untouched")["values"]
    form["tool"]["flutes"] = 2
    assert engine.call("save_setup", "untouched", json.dumps(form))["next"] == "plan"
    state = engine.call("plan", "untouched", "same")
    assert state["next"] == "run"
    plan = Plan.load(session.round_dir(engine.root / "untouched", 1) / session.PLAN_FILE)
    assert plan.flutes == 2


PENDING = """
[pending]
"stock.height_mm" = "measure the top above the jaws (calipers)"
"tool.stickout_mm" = "measure from the collet face after the tool setter"
"""


def prepared_zip(name: str, setup_text: str) -> bytes:
    """What harmonic-analyzer hands over: a zip holding only `<name>/setup.toml`."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(f"{name}/{session.SETUP_FILE}", setup_text)
    return buffer.getvalue()


def test_a_prepared_session_plans_only_once_its_pending_values_are_confirmed(engine):
    filled_in = (engine.root / NAME / session.SETUP_FILE).read_text(encoding="utf-8")
    archive = prepared_zip("prepared", filled_in + PENDING)
    assert engine.call("import_zip", memoryview(archive)) == "prepared"

    # It loads with the placeholder values, so the widget can show it and open the wizard.
    state = engine.call("state", "prepared")
    assert state["next"] == "confirm"
    pending = {
        "stock.height_mm": "measure the top above the jaws (calipers)",
        "tool.stickout_mm": "measure from the collet face after the tool setter",
    }
    assert state["pending"] == pending
    form = engine.call("setup_form", "prepared")
    assert form["pending"] == pending
    for method in ("plan", "plan_sweep"):
        with pytest.raises(RuntimeError, match="values to confirm on the machine") as refused:
            engine.call(method, "prepared", "same")
        assert "stock.height_mm (measure the top above the jaws (calipers))" in str(refused.value)
        assert "tool.stickout_mm (measure from the collet face" in str(refused.value)
    assert not list((engine.root / "prepared").glob("round-*"))

    # Export keeps the table while it is there.
    exported = zipfile.ZipFile(io.BytesIO(engine.call("export_zip", "prepared", "mm")))
    assert "[pending]" in exported.read(f"prepared/{session.SETUP_FILE}").decode("utf-8")

    # A refused save leaves the setup, and so what is still to confirm, as it was.
    bad = json.loads(json.dumps(form["values"]))
    bad["cut"]["material"] = "unobtainium"
    with pytest.raises(RuntimeError, match="unknown material"):
        engine.call("save_setup", "prepared", json.dumps(bad))
    assert engine.call("state", "prepared")["pending"] == pending

    # Saving the wizard is the confirmation: the setup is written without [pending].
    form["values"]["stock"]["height_mm"] = 12.5
    state = engine.call("save_setup", "prepared", json.dumps(form["values"]))
    assert state["next"] == "plan" and state["pending"] == {}
    text = (engine.root / "prepared" / session.SETUP_FILE).read_text(encoding="utf-8")
    assert "pending" not in text and "height_mm = 12.5" in text
    assert engine.call("setup_form", "prepared")["pending"] == {}
    assert engine.call("plan", "prepared", "same")["next"] == "run"


@pytest.mark.parametrize(
    ("entry", "reason"),
    [
        ('"stock.heigth_mm" = "typo"', "not a setup field"),
        ('"stock" = "a section"', "not a setup field"),
        ('"vise.height_mm" = "no such section"', "not a setup field"),
        ('"planner.power_fraction" = "the wizard never shows it"', "not a setup field"),
        ('"cut.radial_width_mm" = "hidden when the width is stepped"', 'vary = "width"'),
        ('"machine.speed_stops_rpm" = "read the tachometer"', 'spindle = "program"'),
        ('"stock.height_mm" = 25', "needs a note"),
        ('"stock.height_mm" = "  "', "needs a note"),
        ('"stock.height_mm" = {}', "needs a note"),
        ("[pending.typo]", "not a setup field"),
        ('"stock.height_mm" = "calipers"\nstock.height_mm = "a rule"', "listed twice"),
    ],
)
def test_pending_entries_must_name_fields_the_wizard_shows(engine, entry, reason):
    filled_in = (engine.root / NAME / session.SETUP_FILE).read_text(encoding="utf-8")
    with pytest.raises(ConfigError, match=reason):
        read_setup(f"{filled_in}\n[pending]\n{entry}\n", session.SETUP_FILE)


def test_pending_is_a_table_and_takes_unquoted_dotted_keys_too(engine):
    filled_in = (engine.root / NAME / session.SETUP_FILE).read_text(encoding="utf-8")
    with pytest.raises(ConfigError, match="must be a table"):
        read_setup(f'pending = "everything"\n{filled_in}', session.SETUP_FILE)
    dotted = f'{filled_in}\n[pending]\nstock.height_mm = "calipers"\n'
    assert read_setup(dotted, session.SETUP_FILE).pending == (("stock.height_mm", "calipers"),)


def test_the_fields_pending_refuses_by_choice_are_those_the_wizard_hides():
    wizard = (Path(dechatter.__file__).parent / "widget" / "wizard.js").read_text(encoding="utf-8")
    hidden = re.findall(r"at: '([^']+)', when: (STEPS_WIDTH|STEPS_DEPTH|MANUAL_SPINDLE)", wizard)
    assert len(hidden) == wizard.count("when:"), "a field's `when` this test does not read"
    choices = {
        "STEPS_WIDTH": ("cut.vary", Vary.WIDTH),
        "STEPS_DEPTH": ("cut.vary", Vary.DEPTH),
        "MANUAL_SPINDLE": ("machine.spindle", SpindleControl.MANUAL),
    }
    assert {at: choices[when] for at, when in hidden} == ONLY_WITH


def files(folder) -> dict:
    return {p: p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def test_a_setup_change_discards_the_round_planned_from_the_old_one(engine):
    state = engine.call("plan", NAME, "same")
    stale_program = state["rounds"][0]["program"]
    form = engine.call("setup_form", NAME)["values"]
    assert engine.call("save_setup", NAME, json.dumps(form))["rounds"], "no change, round kept"
    form["machine"]["name"] = "renamed mill"
    state = engine.call("save_setup", NAME, json.dumps(form))
    assert state["rounds"] and state["discarded_round"] is None, "not in the program: kept"

    form["machine"]["spindle"] = "manual"
    form["machine"]["max_rpm"] = 2800
    state = engine.call("save_setup", NAME, json.dumps(form))
    assert state["rounds"] == [] and state["discarded_round"] == 1 and state["next"] == "plan"
    assert [p.name for p in (engine.root / NAME).iterdir()] == [session.SETUP_FILE]

    state = engine.call("plan", NAME, "same")
    assert state["discarded_round"] is None
    assert max(p["rpm"] for p in state["rounds"][0]["passes"]) <= 2800
    # cncjs may still hold the old round 1: the new one must not pass for it.
    assert state["rounds"][0]["program"] != stale_program
    program = engine.call("program", NAME, 1, "mm").splitlines()
    assert not [line for line in program if re.match(r"M3\b|S\d", line)]
    assert [line for line in program if line.startswith("M0")]


def test_a_surface_speed_bounds_the_search_and_its_source_alone_keeps_an_unrun_round(engine):
    form = engine.call("setup_form", NAME)["values"]
    assert form["cut"]["surface_speed_m_min"] is None
    assert form["cut"]["surface_speed_source"] == ""
    # Left empty, the wizard shows the material's figure for this cutter: 6061, carbide.
    assert engine.call("setup_preview", json.dumps(form))["cut"]["surface_speed_m_min"] == 300

    form["cut"]["surface_speed_m_min"] = 100.0
    form["cut"]["surface_speed_source"] = "maker's chart"
    engine.call("save_setup", NAME, json.dumps(form))
    assert engine.call("setup_form", NAME)["values"] == form
    state = engine.call("plan", NAME, "same")
    top = 100.0 * 1000 / (math.pi * form["tool"]["diameter_mm"])
    assert max(p["rpm"] for p in state["rounds"][0]["passes"]) <= top

    form["cut"]["surface_speed_source"] = "maker's chart, page 4"
    state = engine.call("save_setup", NAME, json.dumps(form))
    assert state["rounds"] and state["discarded_round"] is None, "not in the program: kept"
    form["cut"]["surface_speed_m_min"] = 120.0
    state = engine.call("save_setup", NAME, json.dumps(form))
    assert state["rounds"] == [] and state["discarded_round"] == 1


def test_a_failed_save_puts_back_the_round_it_would_have_discarded(engine, monkeypatch):
    engine.call("plan", NAME, "same")
    before = files(engine.root / NAME)
    form = engine.call("setup_form", NAME)["values"]
    form["program"]["safe_z_mm"] = 20.0

    def broken(self):
        raise RuntimeError("state failed")

    monkeypatch.setattr(App, "state", broken)
    with pytest.raises(RuntimeError, match="state failed"):
        engine.call("save_setup", NAME, json.dumps(form))
    monkeypatch.undo()
    assert files(engine.root / NAME) == before
    assert engine.call("state", NAME)["rounds"][0]["round"] == 1


def test_a_setup_change_after_a_round_was_cut_is_refused_where_it_was_measured(engine):
    engine.call("plan", NAME, "same")
    engine.run_round(1)
    folder = engine.root / NAME
    before = files(folder)
    form = engine.call("setup_form", NAME)["values"]

    for section, key, value in [
        ("tool", "flutes", 2),
        ("tool", "holder", "ER20"),
        ("machine", "weight_kg", 100.0),
        ("machine", "spindle", "manual"),
        ("cut", "material", "brass-360"),
        ("cut", "chip_load_mm", 0.03),
        ("stock", "length_mm", 80.0),
        ("program", "dwell_s", 2.0),
        ("program", "coolant", "mist"),
    ]:
        changed = json.loads(json.dumps(form))
        changed[section][key] = value
        with pytest.raises(RuntimeError, match=rf"round 1 .*{section}\.{key}.*new session"):
            engine.call("save_setup", NAME, json.dumps(changed))
        assert files(folder) == before
        assert engine.call("setup_form", NAME)["values"] == form

    # Moves around the cuts, the name, the stock left, where to search and the planner are
    # free.
    form["machine"]["name"] = "renamed mill"
    form["machine"]["min_rpm"] = 600
    form["machine"]["spindle_power_hp"] = 1.5
    form["cut"]["other_depths_mm"] = [2.5]
    form["cut"]["speed_min_rpm"] = 1500
    form["program"]["safe_z_mm"] = 20.0
    form["program"]["clearance_mm"] = 5.0
    form["program"]["plunge_feed_mm_min"] = 100.0
    form["program"]["truing_width_mm"] = 0.3
    form["stock"]["width_mm"] = 50.0
    form["cut"]["surface_speed_m_min"] = 250.0
    form["cut"]["surface_speed_source"] = "maker's chart"
    form["planner"]["batch_size"] = 6
    state = engine.call("save_setup", NAME, json.dumps(form))
    assert state["rounds"][0]["analysed"] and state["discarded_round"] is None
    state = engine.call("plan", NAME, "same")
    assert [r["round"] for r in state["rounds"]] == [1, 2]


def test_the_search_can_be_widened_or_narrowed_after_a_round_was_cut(engine):
    form = engine.call("setup_form", NAME)["values"]
    form["machine"]["max_rpm"] = 3000
    engine.call("save_setup", NAME, json.dumps(form))
    engine.call("plan", NAME, "same")
    state = engine.run_round(1)
    cuts = len(state["observations"])
    tests = [p for p in state["rounds"][0]["passes"] if p["kind"] == "test"]

    # Narrower than cuts already made. Those stay in their round. A stable one proves the
    # narrower widths stable, so it counts at the widest width searched; chatter that wide
    # says nothing about them. Neither is recommended.
    narrowed = json.loads(json.dumps(form))
    narrowed["cut"]["width_max_mm"] = 1.0
    state = engine.call("save_setup", NAME, json.dumps(narrowed))
    top = state["map"]["engagements"][-1]
    assert top == 1.0
    wide = [p for p in tests if p["width_mm"] > top]
    assert wide and any(p["verdict"] == "stable" for p in wide)
    chatter = sum(p["verdict"] == "unstable" for p in wide)
    assert len(state["observations"]) == cuts - chatter
    clamped = [o for o in state["observations"] if o["engagement_mm"] == top]
    assert len(clamped) >= sum(p["verdict"] == "stable" for p in wide)
    assert all(o["verdict"] == "stable" for o in clamped if o["engagement_mm"] == top)
    assert all(b["width_mm"] <= top for b in state["best"])
    assert len(state["rounds"][0]["passes"]) > cuts

    form["machine"]["max_rpm"] = 5000
    form["cut"]["speed_max_rpm"] = 4500
    state = engine.call("save_setup", NAME, json.dumps(form))
    assert 3000 < state["map"]["speeds"][-1] <= 4500
    state = engine.call("plan", NAME, "fresh")
    planned = [p["rpm"] for p in state["rounds"][1]["passes"] if p["kind"] == "test"]
    assert max(planned) > 3000 and max(planned) <= 4500


def test_cuts_at_the_grid_edges_count_whatever_the_steps(engine):
    form = engine.call("setup_form", NAME)["values"]
    # The widest fraction lands on 4.8 mm: the width grid rounds the 4.7625 mm limit up.
    form["planner"]["round1_width_fractions"] = [0.2, 0.5, 1.0]
    engine.call("save_setup", NAME, json.dumps(form))
    engine.call("plan", NAME, "same")
    state = engine.run_round(1)
    tests = [p for p in state["rounds"][0]["passes"] if p["kind"] == "test"]
    assert max(p["width_mm"] for p in tests) == 4.8
    assert len(state["observations"]) == len(tests)
    edge = {(p["rpm"], p["verdict"]) for p in tests if p["width_mm"] == 4.8}
    # Each observation is at the speed heard; it was asked for at the plan's.
    assert edge == {
        (o["asked_rpm"], o["verdict"]) for o in state["observations"] if o["engagement_mm"] == 4.8
    }
    measured = {(p["rpm"], p["width_mm"]) for p in tests}
    state = engine.call("plan", NAME, "same")
    planned = {
        (p["rpm"], p["width_mm"]) for p in state["rounds"][1]["passes"] if p["kind"] == "test"
    }
    assert not planned & measured, "a cell already cut is not proposed again"

    # A coarser speed step moves the snapped bounds inside the speeds already cut (1250 rpm
    # becomes 1300); those cuts still count.
    assert min(p["rpm"] for p in tests) == 1250
    form["planner"]["speed_step_rpm"] = 100
    state = engine.call("save_setup", NAME, json.dumps(form))
    assert state["discarded_round"] == 2
    assert len(state["observations"]) == len(tests)
    assert min(o["asked_rpm"] for o in state["observations"]) == 1250


def test_export_works_even_when_the_report_cannot_be_made(engine):
    engine.call("plan", NAME, "same")
    engine.run_round(1)
    results = session.round_dir(engine.root / NAME, 1) / session.RESULTS_FILE
    results.write_text("{ not json", encoding="utf-8")
    archive = zipfile.ZipFile(io.BytesIO(engine.call("export_zip", NAME, "mm")))
    names = archive.namelist()
    assert f"{NAME}/report.html" not in names
    assert f"{NAME}/round-01/results.json" in names and f"{NAME}/round-01/recording.wav" in names
    assert archive.read(f"{NAME}/round-01/results.json") == b"{ not json"


def test_narrowing_the_speeds_after_cutting_recommends_and_plans_only_inside_them(engine):
    engine.call("plan", NAME, "same")
    engine.run_round(1)
    engine.call("plan", NAME, "same")
    state = engine.run_round(2)
    assert state["best"][0]["rpm"] > 2000

    form = engine.call("setup_form", NAME)["values"]
    form["machine"]["max_rpm"] = 2000
    state = engine.call("save_setup", NAME, json.dumps(form))
    assert state["best"] and all(b["rpm"] <= 2000 for b in state["best"])
    assert all(o["rpm"] <= 2000 for o in state["observations"])
    assert state["next"] == "plan"
    state = engine.call("plan", NAME, "fresh")
    planned = [p for p in state["rounds"][-1]["passes"] if p["kind"] == "test"]
    assert planned and all(p["rpm"] <= 2000 for p in planned)


def test_a_session_from_an_older_dechatter_is_refused_cleanly(engine):
    # A 0.1.x session stops at its setup, with what to do.
    old = engine.root / "old-session"
    old.mkdir()
    setup_011 = (Path(__file__).parent / "fixtures" / "setup-0.1.1.toml").read_text()
    (old / session.SETUP_FILE).write_text(setup_011.replace("PM-30MV", "my mill"))
    with pytest.raises(RuntimeError, match=r"from dechatter 0\.1\.x.*start a new session"):
        Engine(engine.root).call("state", "old-session")

    # Rounds in the older format: their schema says so.
    engine.call("plan", NAME, "same")
    engine.run_round(1)
    folder = session.round_dir(engine.root / NAME, 1)
    plan_path, results_path = folder / session.PLAN_FILE, folder / session.RESULTS_FILE
    plan, results = json.loads(plan_path.read_text()), json.loads(results_path.read_text())
    older = dict(plan, schema=1)
    del older["planned_on"]
    plan_path.write_text(json.dumps(older))
    message = r"round-01/plan.json was written by an older dechatter \(schema 1\)\. Start a new"
    for method, args in [("state", ()), ("plan", ("same",)), ("program", (1, "mm"))]:
        with pytest.raises(RuntimeError, match=message):
            Engine(engine.root).call(method, NAME, *args)
    plan_path.write_text(json.dumps(plan))
    results_path.write_text(json.dumps(dict(results, schema=1)))
    with pytest.raises(RuntimeError, match=r"results.json was written by an older dechatter"):
        Engine(engine.root).call("state", NAME)

    # Anything else is damage to repair by hand, named with its file.
    broken = dict(
        results, passes=[{k: v for k, v in p.items() if k != "detected"} for p in results["passes"]]
    )
    results_path.write_text(json.dumps(broken))
    with pytest.raises(
        RuntimeError,
        match=r"round-01/results.json cannot be read \(missing 'detected'\)\. Fix it by hand",
    ):
        Engine(engine.root).call("state", NAME)
    results_path.write_text("{ not json")
    with pytest.raises(RuntimeError, match=r"round-01/results.json cannot be read \(Expecting"):
        Engine(engine.root).call("state", NAME)
    results_path.write_text(json.dumps(results))
    (folder / session.SETUP_FILE).unlink()
    with pytest.raises(RuntimeError, match=r"round-01/setup.toml is missing"):
        Engine(engine.root).call("state", NAME)


def test_a_round_keeps_the_setup_it_was_planned_with_even_if_the_file_changed_since(engine):
    path = engine.root / NAME / session.SETUP_FILE
    loaded = path.read_text(encoding="utf-8")
    engine.call("state", NAME)
    # Another tab saves a setup between this one loading the session and planning.
    path.write_text(loaded.replace("safe_z_mm = 10.0", "safe_z_mm = 30.0"), encoding="utf-8")
    engine.call("plan", NAME, "same")
    copy = session.round_dir(engine.root / NAME, 1) / session.SETUP_FILE
    assert copy.read_text(encoding="utf-8") == loaded
    assert "G0 Z10" in engine.call("program", NAME, 1, "mm").splitlines()


def test_a_discarded_round_that_will_not_delete_blocks_nothing(engine, monkeypatch):
    folder = engine.root / NAME
    form = engine.call("setup_form", NAME)["values"]
    real = shutil.rmtree
    failures = []

    def fail_once(path, *args, **kwargs):
        if not failures:
            failures.append(path)
            raise OSError("storage refused")
        real(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", fail_once)
    engine.call("plan", NAME, "same")
    form["program"]["safe_z_mm"] = 20.0
    state = engine.call("save_setup", NAME, json.dumps(form))
    assert state["discarded_round"] == 1 and failures
    assert list(folder.glob(".discarded-*"))
    names = zipfile.ZipFile(io.BytesIO(engine.call("export_zip", NAME, "mm"))).namelist()
    assert not [n for n in names if ".discarded-" in n]

    engine.call("plan", NAME, "same")
    form["program"]["safe_z_mm"] = 25.0
    assert engine.call("save_setup", NAME, json.dumps(form))["discarded_round"] == 1
    assert not list(folder.glob(".discarded-*"))
    assert [p.name for p in folder.iterdir()] == [session.SETUP_FILE]


def test_a_round_that_was_recorded_but_not_analysed_counts_as_cut(engine):
    engine.call("plan", NAME, "same")
    with pytest.raises(RuntimeError, match="recording is silent"):
        engine.run_round(1, gain=0.0)
    form = engine.call("setup_form", NAME)["values"]
    form["stock"]["length_mm"] = 80.0
    with pytest.raises(RuntimeError, match=r"round 1 was cut.*stock\.length_mm"):
        engine.call("save_setup", NAME, json.dumps(form))
    assert engine.call("state", NAME)["rounds"][0]["has_recording"]


def test_a_round_keeps_the_setup_it_was_planned_from(engine):
    engine.call("plan", NAME, "same")
    engine.run_round(1)
    path = engine.root / NAME / session.SETUP_FILE
    planned = engine.call("program", NAME, 1, "mm")
    # Edited by hand, as on the command line: the program is still the one that was cut.
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace("safe_z_mm = 10.0", "safe_z_mm = 25.0"), encoding="utf-8")
    engine.sessions = browser.Sessions(engine.root)
    assert engine.call("program", NAME, 1, "mm") == planned
    engine.call("plan", NAME, "same")
    assert "G0 Z25" in engine.call("program", NAME, 2, "mm").splitlines()

    path.write_text(text.replace("flutes = 3", "flutes = 2"), encoding="utf-8")
    engine.sessions = browser.Sessions(engine.root)
    engine.run_round(2)
    with pytest.raises(RuntimeError, match=r"round 2 was cut with another tool\.flutes"):
        engine.call("plan", NAME, "same")


def test_operator_verdict_overrules_the_detector_and_feeds_the_planner(engine):
    engine.call("plan", NAME, "same")
    state = engine.run_round(1)
    tests = [p for p in state["rounds"][0]["passes"] if p["kind"] == "test"]
    stable = next(p for p in tests if p["verdict"] == "stable")
    before = sum(o["verdict"] == "unstable" for o in state["observations"])

    state = engine.call("set_verdict", NAME, 1, stable["id"], "unstable")
    changed = next(p for p in state["rounds"][0]["passes"] if p["id"] == stable["id"])
    assert changed["verdict"] == "unstable"
    assert sum(o["verdict"] == "unstable" for o in state["observations"]) == before + 1

    with pytest.raises(RuntimeError, match="no test pass 0"):
        engine.call("set_verdict", NAME, 1, 0, "unstable")


def test_unusable_recording_is_reported_and_the_round_can_be_run_again(engine):
    engine.call("plan", NAME, "same")
    with pytest.raises(RuntimeError, match="recording is silent"):
        engine.run_round(1, gain=0.0)

    state = engine.call("state", NAME)
    assert state["next"] == "run" and state["recording_round"] is None
    assert state["rounds"][0]["has_recording"] and not state["rounds"][0]["analysed"]
    assert engine.run_round(1)["rounds"][0]["analysed"]


def test_aborted_job_still_yields_results_and_a_cleanup_next_round(engine):
    engine.call("plan", NAME, "same")
    state = engine.run_round(1, abort_in_pass=9)
    statuses = [p["status"] for p in state["rounds"][0]["passes"]]
    assert statuses[9] == "aborted" and set(statuses[10:]) == {"not run"}

    state = engine.call("plan", NAME, "same")
    assert "cleanup" in [p["kind"] for p in state["rounds"][1]["passes"]]


def test_the_report_does_not_call_passes_not_run_unheard(engine):
    engine.call("plan", NAME, "same")
    engine.run_round(1, abort_in_pass=9)
    page = engine.call("report_html", NAME, "mm")
    rows = re.findall(r"<tr><td>(\d+)</td>(.*?)</tr>", page.split("<h3>Round 1")[1])
    trailing = [cells for pass_id, cells in rows if int(pass_id) >= 10]
    assert trailing and all("not run" in cells for cells in trailing)
    assert not any("not heard" in cells for cells in trailing)


def test_a_run_refused_after_record_start_keeps_no_recording(engine):
    engine.call("plan", NAME, "same")
    engine.call("record_start", NAME, 1)
    state = engine.call("record_cancel", NAME)
    assert state["recording_round"] is None and state["next"] == "run"
    assert not state["rounds"][0]["has_recording"]
    with pytest.raises(RuntimeError, match="not recording"):
        engine.call("record_cancel", NAME)
    engine.call("record_start", NAME, 1)  # free to start again


def test_a_widget_run_that_ended_before_its_first_cut_leaves_the_round_runnable(engine):
    engine.call("plan", NAME, "same")
    engine.call("record_start", NAME, 1)
    timeline = json.dumps([
        {"t": 1000.0, "event": "record"},
        {"t": 1001.0, "event": "dwell", "pass": 0, "start": 1000.2, "end": 1001.0},
        {"t": 1001.5, "event": "run", "outcome": "stopped", "reason": "stopped by the operator"},
    ])  # fmt: skip
    noise = memoryview(np.random.default_rng(0).normal(0, 0.01, 48000 * 2).astype(np.float32))
    with pytest.raises(RuntimeError, match="ended before its first cut"):
        engine.call("record_stop", NAME, noise, 48000.0, timeline)
    state = engine.call("state", NAME)
    assert state["next"] == "run" and not state["rounds"][0]["analysed"]
    assert state["rounds"][0]["has_recording"]


def test_a_verdict_can_be_set_on_a_legacy_likely_not_run_pass_but_not_on_one_never_run(engine):
    engine.call("plan", NAME, "same")
    state = engine.run_round(1, abort_in_pass=9)
    assert state["rounds"][0]["passes"][13]["status"] == "not run"
    with pytest.raises(RuntimeError, match="pass 13 of round 1 was never run"):
        engine.call("set_verdict", NAME, 1, 13, "stable")
    path = session.round_dir(engine.root / NAME, 1) / session.RESULTS_FILE
    results = json.loads(path.read_text())
    results["passes"][12]["status"] = "likely not run"
    path.write_text(json.dumps(results))
    state = engine.call("set_verdict", NAME, 1, 12, "stable")
    assert state["rounds"][0]["passes"][12]["status"] == "analysed"


def test_requests_out_of_order_are_refused(engine):
    with pytest.raises(RuntimeError, match="not recording"):
        engine.call("record_stop", NAME, memoryview(np.zeros(8, np.float32)), 48000.0, "[]")
    with pytest.raises(RuntimeError, match="round 3 does not exist"):
        engine.call("record_start", NAME, 3)
    engine.call("plan", NAME, "same")
    with pytest.raises(RuntimeError, match="has no results"):
        engine.call("plan", NAME, "same")
    engine.call("record_start", NAME, 1)
    with pytest.raises(RuntimeError, match="already recording"):
        engine.call("record_start", NAME, 1)
    with pytest.raises(RuntimeError, match="delivered no audio"):
        engine.call("record_stop", NAME, memoryview(np.zeros(0, np.float32)), 48000.0, "[]")
    assert engine.call("state", NAME)["recording_round"] is None


def test_setup_form_round_trips_and_an_invalid_one_keeps_the_old_setup(engine):
    form = engine.call("setup_form", NAME)
    assert "aluminum-6061" in form["materials"]
    good = form["values"]
    assert good["cut"]["width_max_mm"] is None, "unset limits reach the form as empty"

    bad = json.loads(json.dumps(good))
    bad["cut"]["material"] = "unobtainium"
    with pytest.raises(RuntimeError, match="unknown material"):
        engine.call("save_setup", NAME, json.dumps(bad))
    assert engine.call("setup_form", NAME)["values"] == good

    edited = json.loads(json.dumps(good))
    edited["tool"]["flutes"] = 2
    edited["tool"]["holder"] = 'ER32 "short" 🔧'
    edited["cut"]["width_max_mm"] = 3.5
    state = engine.call("save_setup", NAME, json.dumps(edited))
    assert state["summary"]["flutes"] == 2
    assert engine.call("setup_form", NAME)["values"] == edited

    with pytest.raises(RuntimeError, match="unknown keys: rpm"):
        engine.call("save_setup", NAME, json.dumps({**good, "machine": {"rpm": 1}}))


def test_setup_form_gives_the_defaults_and_what_empty_entries_become(engine):
    form = engine.call("setup_form", NAME)
    defaults = form["defaults"]
    assert defaults["program"]["dwell_s"] == 4.0 and defaults["machine"]["name"] == ""
    assert defaults["cut"]["chip_load_mm"] is None
    assert defaults["planner"]["round1_width_fractions"] == [0.1, 0.2, 0.35]
    assert "diameter_mm" not in defaults["tool"], "no default: always asked"

    values = form["values"]
    computed = engine.call("setup_preview", json.dumps(values))["cut"]
    assert computed["width_max_mm"] == round(values["tool"]["diameter_mm"] / 2, 3)
    assert computed["speed_max_rpm"] <= values["machine"]["max_rpm"]
    assert computed["chip_load_mm"] > 0
    # What the wizard holds so far, not what is saved: a wider cutter, a wider limit.
    values["tool"]["diameter_mm"] = 12.7
    assert engine.call("setup_preview", json.dumps(values))["cut"]["width_max_mm"] == 6.35
    # Lanes left empty are worked out from the stock length; a longer block holds more.
    assert engine.call("setup_preview", json.dumps(values))["stock"]["lanes"] == 1
    values["stock"]["length_mm"] = 1000.0
    assert engine.call("setup_preview", json.dumps(values))["stock"]["lanes"] > 1
    values["cut"]["material"] = "unobtainium"
    with pytest.raises(RuntimeError, match="unknown material"):
        engine.call("setup_preview", json.dumps(values))


def test_saved_setup_pins_shown_values_and_survives_unstorable_text(engine):
    path = engine.root / NAME / session.SETUP_FILE
    with path.open("a", encoding="utf-8") as setup_file:
        setup_file.write("power_fraction = 0.6   # pinned by hand, at today's default\n")
    form = engine.call("setup_form", NAME)["values"]
    form["machine"]["name"] = "mill \x7f"
    engine.call("save_setup", NAME, json.dumps(form))
    written = path.read_text(encoding="utf-8")
    # Shown values are pinned even at their defaults. Of the planner internals no form
    # shows, only the one the file set by hand is kept.
    assert "safe_z_mm = 10.0" in written and "power_fraction = 0.6" in written
    assert "speed_sigma_fraction" not in written
    assert engine.call("setup_form", NAME)["values"] == form

    for unusable in ([], [True], [0, 0.2], 0.2):
        bad = json.loads(json.dumps(form))
        bad["planner"]["round1_width_fractions"] = unusable
        with pytest.raises(RuntimeError, match="must list numbers"):
            engine.call("save_setup", NAME, json.dumps(bad))
        assert path.read_text(encoding="utf-8") == written

    # Half an emoji, as pasted text cut mid-character arrives from the browser.
    broken = json.loads(json.dumps(form))
    broken["tool"]["holder"] = "ER32 \ud83d"
    with pytest.raises(RuntimeError, match="broken character"):
        engine.call("save_setup", NAME, json.dumps(broken))
    assert path.read_text(encoding="utf-8") == written


def test_a_session_can_be_deleted(engine):
    engine.call("plan", NAME, "same")
    engine.run_round(1)
    engine.call("plan", NAME, "same")
    engine.call("create", "other")
    assert engine.call("contents", NAME) == {"rounds": 2, "recordings": 1}
    assert engine.call("delete", NAME) == ["other"]
    assert not (engine.root / NAME).exists()
    with pytest.raises(RuntimeError, match="no session named"):
        engine.call("state", NAME)
    # The name is free again, for a fresh session.
    engine.call("create", NAME)
    assert engine.call("state", NAME)["rounds"] == []
    for bad in ("../sessions", "a/b", ""):
        with pytest.raises(RuntimeError, match="session names"):
            engine.call("delete", bad)
    with pytest.raises(RuntimeError, match="no session named 'missing'"):
        engine.call("delete", "missing")


def test_a_session_that_cannot_load_can_still_be_deleted(engine):
    """A 0.1.x session: its setup and rounds are never read."""
    old = engine.root / "old-011"
    for number in (1, 2):
        folder = old / f"round-{number:02d}"
        folder.mkdir(parents=True)
        (folder / session.PLAN_FILE).write_text('{"schema": 1}')
    (old / "round-01" / "recording.wav").write_bytes(b"RIFF")
    setup_011 = (Path(__file__).parent / "fixtures" / "setup-0.1.1.toml").read_text()
    (old / session.SETUP_FILE).write_text(setup_011)
    with pytest.raises(RuntimeError, match="0.1.x"):
        engine.call("state", "old-011")
    assert engine.call("contents", "old-011") == {"rounds": 2, "recordings": 1}
    assert engine.call("delete", "old-011") == [NAME]
    assert not old.exists()


def test_a_session_is_not_deleted_while_it_records(engine):
    engine.call("plan", NAME, "same")
    engine.call("record_start", NAME, 1)
    with pytest.raises(RuntimeError, match="round 1 of 'al-10mm' is being recorded"):
        engine.call("delete", NAME)
    assert (engine.root / NAME / "round-01").exists()
    with pytest.raises(RuntimeError, match="delivered no audio"):
        engine.call("record_stop", NAME, memoryview(np.zeros(0, np.float32)), 48000.0, "[]")
    assert engine.call("delete", NAME) == []


def test_a_reset_discards_every_round_and_frees_the_setup(engine):
    engine.call("plan", NAME, "same")
    engine.run_round(1)
    engine.call("plan", NAME, "same")
    form = engine.call("setup_form", NAME)["values"]
    form["tool"]["flutes"] = 2
    with pytest.raises(RuntimeError, match="start a new session"):
        engine.call("save_setup", NAME, json.dumps(form))
    setup_before = (engine.root / NAME / session.SETUP_FILE).read_bytes()

    assert engine.call("contents", NAME) == {"rounds": 2, "recordings": 1}
    state = engine.call("reset", NAME)
    assert state["rounds"] == [] and state["next"] == "plan" and state["best"] == []
    assert sorted(p.name for p in (engine.root / NAME).iterdir()) == [session.SETUP_FILE]
    assert (engine.root / NAME / session.SETUP_FILE).read_bytes() == setup_before
    # Nothing has been cut any more: the setup may change, and planning starts at round 1.
    assert engine.call("save_setup", NAME, json.dumps(form))["summary"]["flutes"] == 2
    assert engine.call("plan", NAME, "same")["rounds"][0]["round"] == 1


def test_a_reset_is_refused_while_recording_and_undone_if_it_fails(engine, monkeypatch):
    engine.call("plan", NAME, "same")
    engine.run_round(1)
    engine.call("plan", NAME, "same")
    engine.call("record_start", NAME, 2)
    with pytest.raises(RuntimeError, match="round 2 of 'al-10mm' is being recorded; reset"):
        engine.call("reset", NAME)
    with pytest.raises(RuntimeError, match="delivered no audio"):
        engine.call("record_stop", NAME, memoryview(np.zeros(0, np.float32)), 48000.0, "[]")

    before = files(engine.root / NAME)
    real = Path.rename

    def fail_on_second(self, target):
        if self.name == "round-02":
            raise OSError("storage refused")
        return real(self, target)

    monkeypatch.setattr(Path, "rename", fail_on_second)
    with pytest.raises(RuntimeError, match="could not reset al-10mm: storage refused"):
        engine.call("reset", NAME)
    monkeypatch.undo()
    assert files(engine.root / NAME) == before
    assert not list((engine.root / NAME).glob(".discarded-*"))
    assert [r["round"] for r in engine.call("state", NAME)["rounds"]] == [1, 2]

    # A round that cannot be put back either stays in .reset-*, named in the error.
    def fail_back(self, target):
        if self.name == "round-02" or (self.name == "round-01" and ".reset-" in str(self)):
            raise OSError("storage refused")
        return real(self, target)

    monkeypatch.setattr(Path, "rename", fail_back)
    with pytest.raises(RuntimeError, match=r"round-01 could not be put back and are in .*\.reset-"):
        engine.call("reset", NAME)
    monkeypatch.undo()
    folder = engine.root / NAME
    kept = list(folder.glob(".reset-*"))
    assert len(kept) == 1 and (kept[0] / "round-01" / "recording.wav").exists()
    original = (kept[0] / "round-01" / session.PLAN_FILE).read_bytes()

    # Reset again and plan a new round 1: the name is reused, yet no sweep takes the
    # original, and Export carries it.
    assert engine.call("reset", NAME)["rounds"] == []
    engine.call("plan", NAME, "same")
    session.sweep_discarded(folder)
    Engine(engine.root).call("setup_form", NAME)  # opening the session sweeps too
    assert (kept[0] / "round-01" / session.PLAN_FILE).read_bytes() == original
    names = zipfile.ZipFile(io.BytesIO(engine.call("export_zip", NAME, "mm"))).namelist()
    assert f"{NAME}/{kept[0].name}/round-01/recording.wav" in names
    assert not list(folder.glob(".discarded-*"))


def test_a_finished_reset_that_could_not_delete_its_rounds_is_swept_later(engine, monkeypatch):
    engine.call("plan", NAME, "same")
    engine.run_round(1)
    folder = engine.root / NAME
    real = Path.rename

    def no_discard(self, target):
        if self.name.startswith(".reset-"):
            raise OSError("storage refused")
        return real(self, target)

    monkeypatch.setattr(Path, "rename", no_discard)
    assert engine.call("reset", NAME)["rounds"] == []
    left = [p for p in folder.glob(".reset-*") if p.is_dir()]
    assert len(left) == 1 and (left[0] / "round-01" / "recording.wav").exists()
    assert left[0].with_name(left[0].name + ".done").exists()
    # Meanwhile Export leaves the discarded rounds out.
    names = zipfile.ZipFile(io.BytesIO(engine.call("export_zip", NAME, "mm"))).namelist()
    assert not [n for n in names if ".reset-" in n or ".discarded-" in n]

    monkeypatch.undo()
    Engine(engine.root).call("setup_form", NAME)  # opening the session sweeps
    assert sorted(p.name for p in folder.iterdir()) == [session.SETUP_FILE]

    # An empty one, left when everything was put back but its removal failed, goes too.
    (folder / ".reset-0badc0de").mkdir()
    session.sweep_discarded(folder)
    assert sorted(p.name for p in folder.iterdir()) == [session.SETUP_FILE]


def test_a_reset_that_cannot_mark_its_folder_discards_it_or_says_where(engine, monkeypatch, caplog):
    folder = engine.root / NAME
    real_touch, real_rename = Path.touch, Path.rename

    def no_marker(self, *args, **kwargs):
        if self.name.endswith(".done"):
            raise OSError("storage refused")
        return real_touch(self, *args, **kwargs)

    # Unmarked but discarded right away: a clean reset, with a warning logged.
    engine.call("plan", NAME, "same")
    monkeypatch.setattr(Path, "touch", no_marker)
    with caplog.at_level("WARNING"):
        assert engine.call("reset", NAME)["rounds"] == []
    assert "could not mark" in caplog.text
    assert sorted(p.name for p in folder.iterdir()) == [session.SETUP_FILE]

    # Nor can it be renamed: the reset says where the rounds are and how to clear them.
    def no_discard(self, target):
        if self.name.startswith(".reset-"):
            raise OSError("storage refused")
        return real_rename(self, target)

    engine.call("plan", NAME, "same")
    monkeypatch.setattr(Path, "rename", no_discard)
    with pytest.raises(
        RuntimeError,
        match=r"discarded rounds are still in .*\.reset-.*export the session, delete it",
    ):
        engine.call("reset", NAME)
    monkeypatch.undo()
    left = [p for p in folder.glob(".reset-*") if p.is_dir()]
    assert len(left) == 1 and (left[0] / "round-01").exists()


def test_a_reset_whose_marker_will_not_unlink_still_removes_its_rounds(engine, monkeypatch):
    folder = engine.root / NAME
    engine.call("plan", NAME, "same")
    real = Path.unlink

    def keep_marker(self, *args, **kwargs):
        if self.name.endswith(".done"):
            raise OSError("storage refused")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", keep_marker)
    assert engine.call("reset", NAME)["rounds"] == []
    assert not list(folder.glob("round-*")) and not list(folder.glob(".discarded-*"))
    assert len(list(folder.glob(".reset-*.done"))) == 1
    monkeypatch.undo()
    session.sweep_discarded(folder)
    assert sorted(p.name for p in folder.iterdir()) == [session.SETUP_FILE]


def test_a_marker_that_will_not_go_does_not_stop_the_session_opening(engine, monkeypatch):
    folder = engine.root / NAME
    (folder / ".reset-0ddba11.done").touch()
    real = Path.unlink

    def refuse(self, *args, **kwargs):
        if self.name.endswith(".done"):
            raise OSError("storage refused")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", refuse)
    assert Engine(engine.root).call("state", NAME)["rounds"] == []
    monkeypatch.undo()
    session.sweep_discarded(folder)
    assert sorted(p.name for p in folder.iterdir()) == [session.SETUP_FILE]


def test_a_reset_goes_ahead_when_the_report_cannot_be_removed(engine, monkeypatch):
    engine.call("plan", NAME, "same")
    report = engine.root / NAME / "report.html"
    report.write_text("<!doctype html>")
    real = Path.unlink

    def refuse(self, *args, **kwargs):
        if self.name == "report.html":
            raise OSError("busy")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", refuse)
    assert engine.call("reset", NAME)["rounds"] == []
    monkeypatch.undo()
    assert report.exists() and not list((engine.root / NAME).glob("round-*"))
    assert not list((engine.root / NAME).glob(".discarded-*"))


# Engine calls that only read the session folder (record_start and record_cancel keep what
# they change in memory): every other call is flushed to IndexedDB by the worker.
READS = {
    "names",
    "contents",
    "setup_status",
    "setup_form",
    "setup_preview",
    "state",
    "program",
    "steps",
    "record_start",
    "record_cancel",
    "report_html",
    "export_zip",
}


def test_the_worker_persists_every_engine_call_that_writes():
    """A call missing from engine.js's WRITES changes files a reload then loses."""
    source = (Path(dechatter.__file__).parent / "widget" / "engine.js").read_text("utf-8")
    listed = re.search(r"const WRITES = new Set\(\[(.*?)\]\)", source).group(1)
    writes = set(re.findall(r"'(\w+)'", listed))
    calls = {name for name in vars(browser.Sessions) if not name.startswith("_")}
    assert writes == calls - READS


def test_reset_and_export_go_by_whether_the_setup_loads(engine):
    assert engine.call("setup_status", NAME) == {"status": "loads", "reason": ""}
    # Rounds that do not load leave the setup loading: the session can be exported and reset.
    engine.call("plan", NAME, "same")
    (session.round_dir(engine.root / NAME, 1) / session.SETUP_FILE).unlink()
    fresh = Engine(engine.root)
    with pytest.raises(RuntimeError, match="setup.toml is missing"):
        fresh.call("state", NAME)
    assert fresh.call("setup_status", NAME)["status"] == "loads"
    assert (
        f"{NAME}/setup.toml"
        in zipfile.ZipFile(io.BytesIO(fresh.call("export_zip", NAME, "mm"))).namelist()
    )
    assert fresh.call("reset", NAME)["rounds"] == []


def test_a_session_whose_setup_does_not_load_is_not_reset(engine):
    old = engine.root / "old-011"
    (old / "round-01").mkdir(parents=True)
    (old / "round-01" / session.PLAN_FILE).write_text('{"schema": 1}')
    setup_011 = (Path(__file__).parent / "fixtures" / "setup-0.1.1.toml").read_text()
    (old / session.SETUP_FILE).write_text(setup_011)
    before = files(old)
    status = engine.call("setup_status", "old-011")
    assert status["status"] == "refused" and "0.1.x" in status["reason"]
    with pytest.raises(RuntimeError, match="0.1.x"):
        engine.call("reset", "old-011")
    assert files(old) == before


def test_session_names_cannot_escape_the_store(engine):
    for name in ("../evil", "a/b", "", ".hidden"):
        with pytest.raises(RuntimeError, match="session names"):
            engine.call("create", name)
    with pytest.raises(RuntimeError, match="already exists"):
        engine.call("create", NAME)


def test_a_chip_load_sweep_follows_convergence_and_stays_off_the_map(engine, setup):
    engine.call("plan", NAME, "same")
    engine.run_round(1)
    with pytest.raises(RuntimeError, match="has not converged"):
        engine.call("plan_sweep", NAME, "same")

    state = converge(engine, setup)
    assert state["next"] == "sweep" and state["sweep"] is None
    best, cuts = state["best"][0], len(state["observations"])
    state = engine.call("plan_sweep", NAME, "fresh")
    sweep = state["rounds"][-1]
    assert sweep["planner"] == "sweep" and state["next"] == "run"
    tests = [p for p in sweep["passes"] if p["kind"] == "test"]
    assert 4 <= len(tests) <= 5
    assert {(p["rpm"], p["width_mm"]) for p in tests} == {(best["ask_rpm"], best["width_mm"])}
    assert sweep["level_mm"] == best["depth_mm"]
    loads = [p["chip_load_mm"] for p in tests]
    session_load = sweep["passes"][0]["chip_load_mm"]  # the truing pass runs at it
    assert loads == sorted(loads) and loads[0] == pytest.approx(0.6 * session_load, abs=1e-4)
    assert loads[-1] <= 1.7 * session_load + 1e-4
    for p in tests:
        assert p["feed_mm_min"] == pytest.approx(
            p["chip_load_mm"] * setup.tool.flutes * p["rpm"], abs=0.1
        )
    program = engine.call("program", NAME, sweep["round"], "mm")
    assert {f"F{p['feed_mm_min']:g}" for p in tests} <= set(program.split())

    state = engine.run_round(sweep["round"])
    assert state["next"] == "check", "the sweep run, the check of the other direction is left"
    assert len(state["observations"]) == cuts and state["best"][0] == best
    found = state["sweep"]
    assert found["chip_load_mm"] == loads[-1], "the simulated machine ignores chip load"
    assert found["untopped"], "every chip load tried was stable: no limit found"
    assert found["feed_mm_min"] == round(loads[-1] * setup.tool.flutes * best["ask_rpm"])
    assert found["heard_rpm"] == pytest.approx(best["ask_rpm"] * (1 + MACHINE.rpm_error), abs=3)

    # Chatter at the third chip load: the result is the one before it.
    third = tests[2]["id"]
    state = engine.call("set_verdict", NAME, sweep["round"], third, "unstable")
    assert state["sweep"]["chip_load_mm"] == loads[1]
    assert not state["sweep"]["untopped"]
    page = engine.call("report_html", NAME, "mm")
    assert "Chip-load sweep, round" in page and "chip-load sweep, planned" in page


def cap_power(engine, mrr_cm3_min: float, **planner) -> dict:
    """Set the spindle power so that the power cap is this removal rate."""
    path = engine.root / NAME / session.SETUP_FILE
    limit = envelope(load_setup(path)).mrr_limit_mm3_min / 1000
    form = engine.call("setup_form", NAME)["values"]
    form["machine"]["spindle_power_hp"] *= mrr_cm3_min / limit
    form["planner"].update(planner)
    return engine.call("save_setup", NAME, json.dumps(form))


def test_a_lowered_power_cap_leaves_heavier_cuts_unrecommended(engine, setup):
    best = converge(engine, setup)["best"][0]
    state = cap_power(engine, 0.8 * best["mrr_cm3_min"])
    assert state["best"] and best not in state["best"]
    assert all(b["mrr_cm3_min"] <= 0.8 * best["mrr_cm3_min"] + 0.01 for b in state["best"])
    page = engine.call("report_html", NAME, "mm")
    shares = [int(share) for share in re.findall(r"hp \((\d+)%\)", page)]
    assert shares and max(shares) <= 60, "under the cap: at most the power fraction"
    assert state["next"] == "sweep"
    assert engine.call("plan_sweep", NAME, "fresh")["rounds"][-1]["planner"] == "sweep"


def test_no_sweep_is_offered_when_the_power_cap_leaves_it_no_room(engine, setup):
    best = converge(engine, setup)["best"][0]
    # The sweep starts above the session's chip load, and the cap sits at the best cut.
    state = cap_power(engine, best["mrr_cm3_min"] * 1.001, chip_load_sweep_low=1.2)
    assert state["best"][0] == best
    assert state["next"] == "check" and state["sweep"] is None
    with pytest.raises(RuntimeError, match="leaves no chip load to sweep"):
        engine.call("plan_sweep", NAME, "fresh")


def test_the_sweep_result_stays_within_a_lowered_power_cap(engine, setup):
    best = converge(engine, setup)["best"][0]
    sweep = engine.call("plan_sweep", NAME, "fresh")["rounds"][-1]
    engine.run_round(sweep["round"])
    loads = [p["chip_load_mm"] for p in sweep["passes"] if p["kind"] == "test"]
    # Passes at 0.6, 0.875, 1.15, 1.425 and 1.7 times the chip load, all stable: under a cap
    # at 1.1 times the best cut, the second is the result.
    state = cap_power(engine, 1.1 * best["mrr_cm3_min"])
    assert state["best"][0] == best and state["next"] == "check"
    assert state["sweep"]["chip_load_mm"] == loads[1]
    assert state["sweep"]["mrr_cm3_min"] <= 1.1 * best["mrr_cm3_min"]
    recommended = engine.call("report_html", NAME, "mm").split("<h2>Stability map")[0]
    assert f"{loads[1]:.3f} mm" in recommended and f"{loads[2]:.3f} mm" not in recommended

    # Under a cap below the lightest pass, the sweep has no result.
    state = cap_power(engine, 0.5 * best["mrr_cm3_min"])
    assert state["sweep"] is None and "Chip-load sweep, round" not in engine.call(
        "report_html", NAME, "mm"
    )


def cuts_of(engine, number: int) -> list[tuple[float, float, float]]:
    """(y, x the feed move starts at, x it ends at) of each pass, as the machine moves."""
    found = []
    for block in engine.call("steps", NAME, number, "mm"):
        if block["step"] == "rapid":
            x_from, y = block["target"]["x"], block["target"]["y"]
        if block["step"] == "cut":
            found.append((y, x_from, block["target"]["x"]))
    return found


def test_a_check_of_the_other_direction_ramps_to_the_best_cut_and_stays_off_the_map(engine, setup):
    state = converge(engine, setup)
    best, cuts, shown = state["best"][0], len(state["observations"]), state["map"]
    offer = state["check"]
    assert offer["direction"] == "climb"
    (only,) = offer["offers"]  # the template's one depth
    assert (only["level_mm"], only["rpm"], only["width_mm"]) == (
        best["depth_mm"],
        best["ask_rpm"],
        best["width_mm"],
    )
    sizes = only["cuts_mm"]
    assert sizes == sorted(sizes) and best["width_mm"] in sizes
    assert sizes[-1] == pytest.approx(best["width_mm"] + 0.1), "one width step beyond"
    assert len(sizes) == 4, "a half, three quarters, the cut itself and one step beyond"

    state = engine.call("plan_check", NAME, "fresh", only["level_mm"])
    check = state["rounds"][-1]
    assert (check["planner"], check["direction"], state["next"]) == ("check", "climb", "run")
    tests = [p for p in check["passes"] if p["kind"] == "test"]
    assert [p["width_mm"] for p in tests] == sizes, "lightest first"
    assert {p["rpm"] for p in tests} == {best["ask_rpm"]}, "asked again, not as heard"
    assert {p["chip_load_mm"] for p in check["passes"]} == {state["summary"]["chip_load_mm"]}
    program = engine.call("program", NAME, check["round"], "mm")
    assert "(CLIMB CHECK: every pass cuts climb, feeding -X from the right end" in program
    assert "CLIMB MILLING: needs a machine without backlash" in program
    assert all(x_to < x_from for _, x_from, x_to in cuts_of(engine, check["round"]))

    state = engine.run_round(check["round"])
    assert state["next"] == "sweep", "the sweep is still on offer, the check no longer"
    assert state["check"] is None
    assert len(state["observations"]) == cuts and state["map"] == shown
    assert state["best"][0] == best
    (found,) = state["checks"]
    assert (found["round"], found["direction"]) == (check["round"], "climb")
    assert [c["width_mm"] for c in found["cuts"]] == sizes
    assert found["held_mm"] == sizes[-1], "the simulated machine ignores the direction"

    # Chatter at the step beyond: the check held up to the best cut, and the map is as it was.
    state = engine.call("set_verdict", NAME, check["round"], tests[-1]["id"], "unstable")
    assert state["checks"][0]["held_mm"] == best["width_mm"]
    assert state["map"] == shown and len(state["observations"]) == cuts
    page = engine.call("report_html", NAME, "mm")
    recommended = page.split("<h2>Stability map")[0]
    assert f"Climb check, round {check['round']}" in recommended
    assert "the cuts held up to" in recommended and "(the best conventional cut)" in recommended
    assert "<td>chatter</td>" in recommended and "climb check, planned" in page
    # A session started from this one is seeded from the map's cuts only.
    seeded = session.seed_passes(session.load_rounds(engine.root / NAME))
    assert seeded and check["round"] not in {p.round for p in seeded}

    # The sweep after it, and nothing is left on offer.
    sweep = engine.call("plan_sweep", NAME, "fresh")["rounds"][-1]
    state = engine.run_round(sweep["round"])
    assert state["next"] == "converged" and state["check"] is None and state["sweep"]


def test_the_check_is_offered_before_convergence_and_at_the_depth_chosen(engine):
    """A session an older dechatter converged may search on in this one: the check is on
    offer as soon as a depth has a best cut, at each depth, and plans the one asked for."""
    form = engine.call("setup_form", NAME)["values"]
    form["cut"]["other_depths_mm"] = [2.5]
    form["planner"]["check_fractions"] = [0.8, 0.9, 1.0]
    form["planner"]["check_steps_beyond"] = 0
    engine.call("save_setup", NAME, json.dumps(form))
    with pytest.raises(RuntimeError, match="no round has been cut yet"):
        engine.call("plan_check", NAME, "same", None)
    engine.call("plan", NAME, "same")
    state = engine.run_round(1)
    assert state["next"] == "plan" and state["check"]["direction"] == "climb"
    (deepest,) = state["check"]["offers"]  # nothing was cut at 2.5 mm yet
    best = state["best"][0]
    assert deepest["cuts_mm"][-1] == best["width_mm"], "nothing beyond the best cut"
    assert len(deepest["cuts_mm"]) <= 3
    with pytest.raises(RuntimeError, match="no cut at 2.5 mm is left to check climb"):
        engine.call("plan_check", NAME, "same", 2.5)
    state = engine.call("plan_check", NAME, "same", deepest["level_mm"])
    first, check = state["rounds"]
    assert check["planner"] == "check" and check["level_mm"] == deepest["level_mm"]
    # One lane: every pass runs the whole length, so the check goes on along round 1's face.
    assert check["lanes"] == 1
    end = first["legs"][-1]["face_y_end_mm"]
    assert check["legs"][0]["face_y_start_mm"] == pytest.approx(end, abs=0.01)


def test_a_check_takes_lanes_from_the_other_end_and_the_session_goes_on_from_its_own(engine):
    form = engine.call("setup_form", NAME)["values"]
    form["stock"]["lanes"] = 3
    engine.call("save_setup", NAME, json.dumps(form))
    engine.call("plan", NAME, "same")
    state = engine.run_round(1)
    first = state["rounds"][0]
    assert [leg["lane"] for leg in first["legs"]] == [1]
    length = form["stock"]["length_mm"]

    state = engine.call("plan_check", NAME, "same", None)
    check = state["rounds"][-1]
    # Climbing, the first lane is the right-hand one, whole at Y0.
    assert [leg["lane"] for leg in check["legs"]] == [1]
    assert check["legs"][0]["lane_x_mm"] == [2 * length / 3, length]
    assert check["legs"][0]["face_y_start_mm"] == 0
    for _, x_from, x_to in cuts_of(engine, check["round"]):
        assert x_from > length and x_to >= 2 * length / 3 - 1e-6, "clear of the other lanes"
    engine.run_round(check["round"])

    # The next conventional round starts in the lane with the most stock left: lane 2,
    # untouched; lane 1 is cut back as far as round 1 went, lane 3 as far as the check did.
    state = engine.call("plan", NAME, "same")
    third = state["rounds"][-1]
    assert third["direction"] == "conventional"
    assert (third["legs"][0]["lane"], third["legs"][0]["face_y_start_mm"]) == (2, 0.0)
    width = form["stock"]["width_mm"]
    stock = [(s["lane"], s["left_mm"]) for s in third["legs"][0]["lane_stock"]]
    assert stock == [
        (1, pytest.approx(width - first["legs"][-1]["face_y_end_mm"], abs=0.01)),
        (2, width),
        (3, pytest.approx(width - check["legs"][-1]["face_y_end_mm"], abs=0.01)),
    ]


def test_a_check_holds_only_as_far_as_its_cuts_were_heard(setup):
    status = session.PassStatus

    def check(*cuts):
        made = tuple(session.CheckCut(2000, w, 5.0, 300.0, s, v) for w, s, v in cuts)
        return session.Check(3, Direction.CLIMB, Vary.WIDTH, 5.0, made)

    stable, chatter = Verdict.STABLE, Verdict.UNSTABLE
    # A ramp feed-held at its first chatter: the cut before it is how far it held.
    ramp = check(
        (1.0, status.ANALYSED, stable),
        (1.5, status.ANALYSED, stable),
        (2.0, status.ABORTED, chatter),
        (2.1, status.NOT_RUN, None),
    )
    assert ramp.held.width_mm == 1.5
    # Deepest first and stopped after the heaviest chattered: nothing lighter was heard.
    stopped = check(
        (1.0, status.NOT_RUN, None), (1.5, status.NOT_RUN, None), (2.1, status.ABORTED, chatter)
    )
    assert stopped.held is None
    # A cut the run never got to does not hide the heavier ones that held.
    skipped = check((1.0, status.NOT_RUN, None), (2.0, status.ANALYSED, stable))
    assert skipped.held.width_mm == 2.0
    # Heard without a verdict ("no cut heard") stops it: that cut is unknown.
    quiet = check((1.0, status.ANALYSED, stable), (1.5, status.QUIET, None))
    assert quiet.held.width_mm == 1.0

    # Whether the check answered for the best cut (2 mm wide): heard, or a lighter one
    # chattered; stopped after a heavier one chattered, it is offered again. The best cut was
    # heard at 1985 rpm; the check asks for 2000 again, as it did.
    env = envelope(setup)
    heard = session.SpeedSource.HEARD
    best = session.StableCut(1000.0, 5.0, 1985.0, 2.0, 2000.0, heard)
    assert session._cut_by(setup, env, ramp, best)
    early = check(
        (1.0, status.ANALYSED, stable), (1.5, status.ABORTED, chatter), (2.0, status.NOT_RUN, None)
    )
    assert session._cut_by(setup, env, early, best)
    assert not session._cut_by(setup, env, stopped, best)
    # Held 3/16 in deep: its passes carry that depth rounded to the micron, the level not.
    # Every cut held, so only the best cut itself can answer.
    held = check((1.0, status.ANALYSED, stable), (2.0, status.ANALYSED, stable))
    inch = dataclasses.replace(
        held, level_mm=4.7625, cuts=tuple(dataclasses.replace(c, depth_mm=4.763) for c in held.cuts)
    )
    best = session.StableCut(1000.0, 4.7625, 1985.0, 2.0, 2000.0, heard)
    assert session._cut_by(setup, env, inch, best)


def test_a_session_planned_by_an_older_dechatter_gets_its_check(engine, setup):
    """Plans of 0.7.0 and older carry no direction and no start: they cut as their setup
    said, and a check can follow them without re-planning the map."""
    state = converge(engine, setup)
    best = state["best"][0]
    for path in (engine.root / NAME).glob(f"round-*/{session.PLAN_FILE}"):
        data = json.loads(path.read_text(encoding="utf-8"))
        del data["direction"], data["start"]
        data["schema"] = 3  # as 0.6.0 and 0.7.0 wrote it
        path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    state = engine.call("state", NAME)
    assert {r["direction"] for r in state["rounds"]} == {"conventional"}
    assert state["best"][0] == best and state["check"]["offers"][0]["rpm"] == best["ask_rpm"]
    state = engine.call("plan_check", NAME, "same", None)
    assert state["rounds"][-1]["direction"] == "climb"


def converged_report(engine, setup, units: str) -> str:
    form = engine.call("setup_form", NAME)["values"]
    form["machine"]["spindle"] = "manual"
    engine.call("save_setup", NAME, json.dumps(form))
    state = converge(engine, setup, speed_change_s=12.0)
    first = next(p for p in state["rounds"][0]["passes"] if p["kind"] == "test")
    flipped = "stable" if first["verdict"] == "unstable" else "unstable"
    engine.call("set_verdict", NAME, 1, first["id"], flipped)
    return engine.call("report_html", NAME, units)


def test_the_report_holds_the_results_on_one_offline_page(engine, setup):
    page = converged_report(engine, setup, "in")
    state = engine.call("state", NAME)
    best = state["best"][0]

    # One file: no scripts, stylesheets, images or fonts from anywhere else.
    assert not re.search(r"<script|<link|<img|src=|url\(|@import|https?:", page)
    assert "@page" in page and "@media print" in page
    sections = ["Recommended cuts", "Stability map", "Round log", "Setup"]
    positions = [page.index(f"<h2>{title}</h2>") for title in sections]
    assert positions == sorted(positions) and page.index(NAME) < positions[0]
    # Inches first, mm beside; the manual spindle's speed to set.
    width_in = best["width_mm"] / 25.4
    assert f"{width_in:.4f} in ({best['width_mm']:.2f} mm)" in page
    assert "Set the spindle to (rpm)" in page
    assert f"<td>{best['rpm']:.0f}</td><td>{best['ask_rpm']:.0f}</td>" in page
    assert page.count("<svg") == len({r["level_mm"] for r in state["rounds"]})
    assert page.count("<td>by hand</td>") == 1
    rounds = len(state["rounds"])
    assert page.count("<h3>Round ") == rounds
    assert f"planned {date.today().isoformat()}" in page
    assert "spindle_power_hp" in page and f"dechatter {dechatter.__version__}" in page

    millimetres = engine.call("report_html", NAME, "mm")
    assert f"{best['width_mm']:.2f} mm" in millimetres and " in (" not in millimetres


def test_the_widget_gets_the_round_as_blocks_in_the_machine_units(engine):
    engine.call("plan", NAME, "same")
    blocks = engine.call("steps", NAME, 1, "in")
    assert blocks[0]["step"] == "setup" and blocks[0]["lines"][0].startswith("G20")
    cut = next(b for b in blocks if b["step"] == "cut")
    assert cut["lines"][0].startswith("G1 X") and cut["target"]["z"] == pytest.approx(
        -5.0, abs=0.003
    )
    assert blocks[-1]["step"] == "end"


def test_export_round_trips_into_another_browser(engine, tmp_path):
    engine.call("plan", NAME, "same")
    before = engine.run_round(1)
    archive = engine.call("export_zip", NAME, "mm")
    names = zipfile.ZipFile(io.BytesIO(archive)).namelist()
    assert f"{NAME}/report.html" in names

    other = Engine(tmp_path / "elsewhere")
    assert other.call("import_zip", memoryview(archive)) == NAME
    assert other.call("names") == [NAME]
    assert other.call("state", NAME) == before
    with pytest.raises(RuntimeError, match="already exists"):
        other.call("import_zip", memoryview(archive))
    # The report shipped in an export is made afresh, not carried twice.
    again = zipfile.ZipFile(io.BytesIO(other.call("export_zip", NAME, "in"))).namelist()
    assert again.count(f"{NAME}/report.html") == 1


def test_import_refuses_archives_that_are_not_a_session(engine):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("../outside/setup.toml", "x")
    with pytest.raises(RuntimeError, match="not a dechatter session export"):
        engine.call("import_zip", memoryview(buffer.getvalue()))
    assert not (engine.root.parent / "outside").exists()


def test_a_round_starts_in_the_lane_with_the_most_stock_left(engine):
    form = engine.call("setup_form", NAME)["values"]
    form["stock"]["lanes"] = 2
    form["stock"]["width_mm"] = 20.0
    engine.call("save_setup", NAME, json.dumps(form))
    state = engine.call("plan", NAME, "same")
    first = state["rounds"][-1]
    assert first["lanes"] == 2
    assert [(leg["lane"], leg["face_y_start_mm"]) for leg in first["legs"]] == [(1, 0.0)]
    assert first["legs"][0]["lane_x_mm"] == [0.0, form["stock"]["length_mm"] / 2]
    state = engine.run_round(first["round"])

    state = engine.call("plan", NAME, "same")
    second = state["rounds"][-1]
    # Lane 2, untouched, has more stock left than lane 1: the round starts there, at Y0 and
    # free to go further back than lane 1 went, its passes starting in the relief between.
    legs = second["legs"]
    assert [(leg["lane"], leg["face_y_start_mm"]) for leg in legs[:1]] == [(2, 0.0)]
    end = first["legs"][0]["face_y_end_mm"]
    assert [(s["lane"], s["left_mm"]) for s in legs[0]["lane_stock"]] == [
        (1, pytest.approx(20.0 - end)),
        (2, 20.0),
    ]
    assert legs[0]["reliefs"][0]["boundary"] == 1
    assert legs[0]["reliefs"][0]["y_mm"] >= legs[0]["face_y_end_mm"]
    plan = Plan.load(session.round_dir(engine.root / NAME, second["round"]) / session.PLAN_FILE)
    assert plan.legs[0].lane_cap_mm is None
    program = engine.call("program", NAME, second["round"], "mm")
    assert (
        "(STARTS IN lane 2 of 2" in program and "(RELIEF: a pocket between lanes 1 and 2" in program
    )

    # Changing the lanes once a round was cut would change what was measured.
    form["stock"]["lanes"] = 3
    with pytest.raises(RuntimeError, match="stock.lanes"):
        engine.call("save_setup", NAME, json.dumps(form))


def test_automatic_lanes_are_settled_by_the_first_round(engine):
    form = engine.call("setup_form", NAME)["values"]
    form["stock"]["lanes"] = None
    form["stock"]["length_mm"] = 300.0
    form["stock"]["width_mm"] = 20.0
    engine.call("save_setup", NAME, json.dumps(form))
    lanes = engine.call("setup_preview", json.dumps(form))["stock"]["lanes"]
    assert lanes > 1
    state = engine.call("plan", NAME, "same")
    assert state["rounds"][-1]["lanes"] == lanes
    engine.run_round(state["rounds"][-1]["round"])
    # A lower top speed would now leave room for more lanes, but the block is laid out.
    form["cut"]["speed_max_rpm"] = 1500
    engine.call("save_setup", NAME, json.dumps(form))
    assert engine.call("setup_preview", json.dumps(form))["stock"]["lanes"] > lanes
    assert engine.call("plan", NAME, "same")["rounds"][-1]["lanes"] == lanes


def faced(r: dict) -> list[dict]:
    """The legs of a round that start by facing the top down."""
    return [leg for leg in r["legs"] if leg["reface_mm"] > 0]


# Three lanes on a narrow block: round 1 fills them all and faces the top down partway. Long
# lanes keep each cut long enough that one stopped part-way is still heard.
SPILL = {"lanes": 3, "length_mm": 120.0, "width_mm": 5.0, "height_mm": 40.0}


def test_once_every_lane_is_used_the_round_faces_the_top_midway_and_goes_on(engine, setup):
    form = engine.call("setup_form", NAME)["values"]
    form["stock"].update(SPILL)
    engine.call("save_setup", NAME, json.dumps(form))
    depth = form["cut"]["axial_depth_mm"]
    first = engine.call("plan", NAME, "same")["rounds"][-1]
    legs = first["legs"]
    # Every lane in turn; only then the top comes down below the cuts, and the round goes
    # on at the first lane under the same zero.
    assert [leg["lane"] for leg in legs] == [1, 2, 3, 1]
    step = depth + plan.REFACE_EXTRA_MM
    assert [leg["reface_mm"] for leg in legs] == pytest.approx([0, 0, 0, step])
    assert [leg["top_mm"] for leg in legs] == pytest.approx([0, 0, 0, step])
    program = engine.call("program", NAME, first["round"], "mm")
    lines = program.splitlines()
    facing_comment = next(i for i, line in enumerate(lines) if line.startswith("(FACING THE TOP"))
    before = lines.index(
        next(line for line in lines if line.startswith(f"(pass {legs[3]['first_pass'] - 1} "))
    )
    after = lines.index(
        next(line for line in lines if line.startswith(f"(pass {legs[3]['first_pass']} "))
    )
    assert before < facing_comment < after
    assert not [line for line in lines if line.startswith("M0")]
    assert f"G1 Z{-(step + depth):g} F{form['program']['plunge_feed_mm_min']:g}" in lines[after:]

    # Recorded on through the facing, with timeline windows placing every cut on its pass.
    state = engine.run_round(first["round"])
    for p in state["rounds"][-1]["passes"]:
        truth = MACHINE.chatters(p["rpm"], p["width_mm"], setup.tool.flutes, depth)
        assert p["status"] == "analysed"
        assert p["kind"] != "test" or p["verdict"] == ("unstable" if truth else "stable")

    # The next round starts on the new top, in the lane with the most stock left there: the
    # round ended in lane 1, so lane 2, fresh.
    ended = session.face_after(session.load_rounds(engine.root / NAME)[-1])
    assert (ended.lane, ended.top_mm) == (1, pytest.approx(step))
    second = engine.call("plan", NAME, "same")["rounds"][-1]
    start = second["legs"][0]
    assert start["top_mm"] == pytest.approx(step) and start["reface_mm"] == 0
    assert (start["lane"], start["face_y_start_mm"]) == (2, 0.0)


def test_a_round_stopped_before_its_facing_plans_on_the_top_as_it_was(engine):
    form = engine.call("setup_form", NAME)["values"]
    form["stock"].update(SPILL)
    engine.call("save_setup", NAME, json.dumps(form))
    first = engine.call("plan", NAME, "same")["rounds"][-1]
    planned = Plan.load(session.round_dir(engine.root / NAME, first["round"]) / session.PLAN_FILE)
    assert [leg.reface_mm > 0 for leg in planned.legs[:4]] == [False, False, False, True]
    # Stopped in the second lane, before the facing.
    leg = planned.legs[1]
    cut = leg.passes[1]
    state = engine.run_round(first["round"], abort_in_pass=cut.id)
    statuses = [p["status"] for p in state["rounds"][-1]["passes"]]
    assert statuses[cut.id] == "aborted" and set(statuses[cut.id + 1 :]) == {"not run"}

    # The next round starts in lane 3, untouched, on the top as it was (the facing never
    # came). Lane 2's stock left ends where the stopped pass reached: the step it left is
    # cleared first, by the cleanup pass a round there starts with.
    second = engine.call("plan", NAME, "same")["rounds"][-1]
    start = second["legs"][0]
    widths = [p.width_mm for p in leg.passes if p.id <= cut.id]
    assert (start["lane"], start["top_mm"], start["reface_mm"]) == (3, 0.0, 0.0)
    assert start["face_y_start_mm"] == 0.0
    stock = {s["lane"]: s["left_mm"] for s in start["lane_stock"]}
    assert stock[2] == pytest.approx(form["stock"]["width_mm"] - sum(widths))


def test_a_run_stopped_during_or_after_mid_facing_plans_from_what_the_timeline_recorded(engine):
    form = engine.call("setup_form", NAME)["values"]
    form["stock"].update(SPILL)
    engine.call("save_setup", NAME, json.dumps(form))
    first = engine.call("plan", NAME, "same")["rounds"][-1]
    folder = session.round_dir(engine.root / NAME, first["round"])
    planned = Plan.load(folder / session.PLAN_FILE)
    faced = next(n for n, leg in enumerate(planned.legs) if n > 0 and leg.reface_mm > 0)
    before = dataclasses.replace(planned, legs=planned.legs[:faced])
    heard = signal.resample_poly(
        synth.record(before, MACHINE, seed=1), BROWSER_RATE, synth.RATE
    ).astype(np.float32)
    base_tl = synth.timeline(before)[:-1]  # before the final "run" event

    # Stopped part-way through the facing: the next round faces the top down again from
    # the old top before any cut, then starts at the first lane below it.
    cut_short_tl = [
        *base_tl,
        {"t": 0, "event": "face", "leg": faced, "rows_after": 1, "start": 2000.0, "end": 2020.0},
        {"t": 2021.0, "event": "run", "outcome": "stopped", "reason": "stopped by the operator"},
    ]
    engine.call("record_start", NAME, first["round"])
    engine.call(
        "record_stop", NAME, memoryview(heard), float(BROWSER_RATE), json.dumps(cut_short_tl)
    )
    second = engine.call("plan", NAME, "same")["rounds"][-1]
    step = form["cut"]["axial_depth_mm"] + plan.REFACE_EXTRA_MM
    start = second["legs"][0]
    assert (start["lane"], start["face_y_start_mm"]) == (1, 0.0)
    assert (start["reface_mm"], start["top_mm"]) == (pytest.approx(step), pytest.approx(step))

    # Finished facing, then stopped before the first cut on the new top: starts on the new top.
    shutil.rmtree(session.round_dir(engine.root / NAME, 2))
    done_tl = [
        *base_tl,
        {"t": 0, "event": "face", "leg": faced, "rows_after": 0, "start": 2000.0, "end": 2020.0},
        {"t": 2021.0, "event": "run", "outcome": "stopped", "reason": "stopped by the operator"},
    ]
    engine.call("record_start", NAME, first["round"])
    engine.call("record_stop", NAME, memoryview(heard), float(BROWSER_RATE), json.dumps(done_tl))
    second = engine.call("plan", NAME, "same")["rounds"][-1]
    start = second["legs"][0]
    assert (start["lane"], start["face_y_start_mm"], start["reface_mm"]) == (1, 0.0, 0.0)
    assert start["top_mm"] == pytest.approx(step)


def test_without_room_to_face_the_top_down_fresh_stock_is_asked_for(engine):
    form = engine.call("setup_form", NAME)["values"]
    form["stock"].update(lanes=1, width_mm=8.0)
    engine.call("save_setup", NAME, json.dumps(form))
    engine.run_round(engine.call("plan", NAME, "same")["rounds"][-1]["round"])
    with pytest.raises(RuntimeError, match=r"height_mm\) so dechatter can face the top down"):
        engine.call("plan", NAME, "same")
    # A height too low to take another depth below the cuts made: no facing either.
    depth = form["cut"]["axial_depth_mm"]
    form["stock"]["height_mm"] = 2 * depth + 1.0
    engine.call("save_setup", NAME, json.dumps(form))
    with pytest.raises(RuntimeError, match="cannot come down further"):
        engine.call("plan", NAME, "same")
    form["stock"]["height_mm"] = 3 * depth
    engine.call("save_setup", NAME, json.dumps(form))
    assert faced(engine.call("plan", NAME, "same")["rounds"][-1])


def test_a_deeper_depth_faces_the_top_down_instead_of_asking_for_fresh_stock(engine):
    form = engine.call("setup_form", NAME)["values"]
    form["cut"]["other_depths_mm"] = [4.0]
    form["stock"]["height_mm"] = 40.0
    engine.call("save_setup", NAME, json.dumps(form))
    machine = synth.Machine(reference_depth_mm=5.0)
    state = engine.call("state", NAME)
    while state["next_level_mm"] == 5.0:
        state = engine.call("plan", NAME, "fresh")
        state = engine.run_round(state["rounds"][-1]["round"], machine=machine)
    state = engine.call("plan", NAME, "fresh")
    state = engine.run_round(state["rounds"][-1]["round"], machine=machine)
    flips = [
        (r["round"], p["id"])
        for r in state["rounds"]
        if r["level_mm"] == 5.0
        for p in sorted(r["passes"], key=lambda p: -p["width_mm"])
        if p["verdict"] == "unstable"
    ]
    for number, pass_id in flips:
        state = engine.call("set_verdict", NAME, number, pass_id, "stable")
        if state["next_level_mm"] == 5.0:
            break
    assert state["next_level_mm"] == 5.0
    # The face is flat only down to 4 mm: the top comes down below that first, before the
    # recording starts, and the round starts again at the first lane.
    deeper = engine.call("plan", NAME, "same")["rounds"][-1]
    assert deeper["level_mm"] == 5.0
    first = deeper["legs"][0]
    assert first["reface_mm"] == pytest.approx(4.0 + plan.REFACE_EXTRA_MM)
    assert (first["lane"], first["face_y_start_mm"], first["top_mm"]) == (
        1,
        0.0,
        first["reface_mm"],
    )
    lines = engine.call("program", NAME, deeper["round"], "mm").splitlines()
    assert any(line.startswith("(FACING FIRST") for line in lines)
    assert not [line for line in lines if line.startswith("M0")]
    bottom = -(first["top_mm"] + 5.0)
    assert f"G1 Z{bottom:g} F{form['program']['plunge_feed_mm_min']:g}" in lines
    assert engine.run_round(deeper["round"], machine=machine)["rounds"][-1]["analysed"]


def test_a_sweep_that_does_not_fit_whole_is_never_cut_short(engine, setup):
    converge(engine, setup)
    form = engine.call("setup_form", NAME)["values"]
    best = engine.call("state", NAME)["best"][0]
    # Room on a fresh block for only two of the sweep's cuts.
    form["stock"]["width_mm"] = 0.2 + 2.5 * best["width_mm"]
    engine.call("save_setup", NAME, json.dumps(form))
    with pytest.raises(RuntimeError, match="needs room for all its"):
        engine.call("plan_sweep", NAME, "fresh")
