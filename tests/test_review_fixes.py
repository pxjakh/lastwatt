"""One test per problem found in the adversarial review."""
import json
import logging
import mimetypes

import pytest

import lastwatt.api  # noqa: F401  registers the file types
from lastwatt import chaos, scenario
from lastwatt.checker import check
from lastwatt.contracts import BIGGEST, Block, ErrorCode, Load
from lastwatt.quote import quote
from conftest import publish, reading, refusal, send

GRACE = {k: v for k, v in scenario.GRACE.items() if k != "type"}


def test_huge_sequence_number_is_refused(engine):
    assert refusal(engine.submit, reading(1, 10**60, 70.0), "x") == ErrorCode.INVALID


def test_last_allowed_sequence_number_silences_one_plug_only(engine):
    publish(engine)
    send(engine, "advance", to=8)
    outlet = engine.powered()[0]
    engine.submit(reading(outlet, BIGGEST, 1.0), "x")
    before = engine.meters.accepted
    engine.plugs.tick()
    assert engine.meters.accepted == before + len(engine.powered()) - 1


@pytest.mark.parametrize("watts", ["290", True])
def test_numbers_must_be_numbers(engine, watts):
    assert refusal(engine.submit, {"idempotency_key": "strict-number", "expected_version": engine.state.version,
                                   "body": {**scenario.GRACE, "watts": watts}}, "x") == ErrorCode.INVALID


def test_quote_keeps_existing_promises(engine):
    """Two critical needs that cannot share the inverter: the earlier promise wins."""
    problem = engine.facts().problem
    kept = Load(id="kept", tier=1, watts=2000, arrive=0, depart=8, need=Block(slots=7), history=())
    new = kept.model_copy(update={"id": "new", "need": kept.need.model_copy(update={"slots": 5})})
    tight = problem.model_copy(update={"loads": (new, kept), "soc": 2000})
    answer = quote(tight, ("kept",))
    assert "kept" in answer["served"] and answer["beyond_help"] == ["new"]


def test_failed_recovery_does_not_look_like_a_failed_change(engine, monkeypatch, caplog):
    publish(engine)
    version = engine.state.version
    monkeypatch.setattr(engine, "propose", lambda *_: 1 / 0)
    with caplog.at_level(logging.CRITICAL):
        answer = send(engine, "change_battery", wh=-6000)
    assert answer["version"] == version + 1
    assert engine.view()["mode"] == "EMERGENCY"


def test_new_arrival_does_not_drop_a_waiting_recovery_plan(engine):
    publish(engine)
    send(engine, "change_battery", wh=-5000)
    assert engine.state.proposal
    send(engine, "add_request", **GRACE)
    assert engine.state.proposal and check(engine.facts().problem, engine.state.proposal.plan).safe


@pytest.mark.parametrize("name", ["Heartpump", "Ventilateur", "Ventilatör", "\uff36entilator", "Ventil ator",
                                  "Venti\u00adlator", "BiPAP", "Home dialysis machine",
                                  "LVAD", "L.V.A.D. charger", "Rosa LVAD", "ECMO",
                                  "LVADs", "LVAD2", "1LVAD", "myLVAD", "LVADcharger", "HeartMateLVAD", "LV AD", "LVAD\u2122",
                                  "ECMO2", "ECMOmachine", "vvECMO", "VAD", "BiVAD", "HeartMate 3", "BPAP", "ventillator",
                                  "Ventricular assist device", "Dialisis"])
def test_life_support_is_recognised_however_it_is_typed(name):
    assert scenario.is_life_support(name)


@pytest.mark.parametrize("name", [c["device"] for c in scenario.CATALOG] + [
    "NEC monitor", "Salvador's phone", "Silva diffuser", "Lava lamp", "Vaporizer", "Darth Vader lamp",
    "Web papers", "Lab paper shredder"])
def test_catalogue_devices_are_not_life_support(name):
    assert not scenario.is_life_support(name)


def test_time_cannot_pass_a_critical_arrival_without_an_answer(engine):
    publish(engine)
    send(engine, "advance", to=8)
    send(engine, "add_request", **GRACE)
    assert refusal(send, engine, "advance", to=12) == ErrorCode.INVALID
    send(engine, "advance", to=10)          # she has not arrived yet, so this is fine


def test_invisible_names_are_refused(engine):
    body = {**GRACE, "label": "\u200b"}
    assert refusal(send, engine, "add_request", **body) == ErrorCode.INVALID


@pytest.mark.parametrize("name", ["Maria Silva Dias", "Elva Davis", "Joao da Silva dos Santos", "Salvador", "Cmor",
                                  "Gabi Papp", "Abi Papadakis", "Debi Papp", "Bi Papadopoulos", "Lydia Lysis", "Claudia Lysis",
                                  "Vad Pumphrey", "L. Vad", "Elva D."])
def test_nobody_is_refused_for_their_name(engine, name):
    send(engine, "add_request", **{**GRACE, "label": name, "device": "Phone"})


@pytest.mark.parametrize("label", ["Rosa LVAD", "Rosa L.V.A.D.", "LVADs", "Ana, Bi-PAP", "Ventilators", "Rosa heart pump", "ECMO2",
                                   "Rosa L-VAD", "Hemodialysis", "AutoBiPAP", "Homeventilator", "VVECMO", "1LVAD"])
def test_life_support_named_only_in_the_label_is_refused(engine, label):
    assert refusal(send, engine, "add_request", **{**GRACE, "label": label}) == ErrorCode.NEEDS_HOSPITAL


def test_a_plan_that_refuses_someone_waiting_says_so(engine):
    vera = send(engine, "add_request", **{**GRACE, "label": "Vera", "watts": 2990})["result"]["id"]
    seen = []
    stop = engine.listen(lambda kind, data: seen.append(json.dumps(data)) if kind == "trace" else None)
    assert engine.propose("coordinator")["unheard"] == [vera]
    stop()
    assert any("would be refused, so a person must decide: Vera" in s for s in seen)
    verdict = chaos.run(engine, "corrupt_reading")       # a drill may not give her the bad news either
    assert "a person must publish it" in json.dumps(verdict)
    assert next(p for p in engine.view()["people"] if p["id"] == vera)["status"] == "waiting"


def test_recovery_never_refuses_a_waiting_critical_person_by_itself(engine):
    for person in list(engine.state.people.values()):
        if person.request.label != "Main hall":
            send(engine, "remove_request", request_id=person.id)
    send(engine, "change_battery", wh=4000)
    publish(engine)
    vera = send(engine, "add_request", **{**GRACE, "label": "Vera", "watts": 2990})["result"]["id"]
    send(engine, "read_battery", percent=60)
    assert next(p for p in engine.view()["people"] if p["id"] == vera)["status"] == "waiting"
    assert refusal(send, engine, "advance", to=12) in (ErrorCode.INVALID, ErrorCode.UNSAFE_PLAN)
    assert engine.view()["proposal"]["unheard"] == [vera]
    said = chaos.run(engine, "battery_failure")["response"]
    assert "0 must be told" not in said and ("would refuse Vera" in said or "Vera" not in said)


@pytest.mark.parametrize("file, kind", [("app.js", "text/javascript"), ("style.css", "text/css"), ("icon.svg", "image/svg+xml")])
def test_files_keep_their_type_whatever_the_system_says(file, kind):
    assert mimetypes.guess_type(file)[0] == kind
