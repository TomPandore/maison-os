"""Automatismes : pièce vide → tout éteindre ; arrivée → ambiance selon le soleil, s'il fait sombre.

Faux pilote en mémoire, durées raccourcies (dixièmes de seconde au lieu de minutes).
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

import pytest
import yaml

from maison.core import automations as automations_mod
from maison.core.automations import AutomationEngine, is_night, load_automations
from maison.core.guard import GuardPolicy
from maison.core.hub import Hub
from maison.core.model import Access, Device, Kind, Point, PointSpec
from maison.core.scenes import load_scenes
from maison.drivers.base import Driver

from .test_matter import wait_for

PRES, LUX, L1, L2, CHILD, PLUG = "faux:presence", "faux:lux", "faux:lampe1", "faux:lampe2", "faux:veilleuse", "faux:prise"
PARIS = {"lat": 48.9, "lon": 2.3}
NIGHT = datetime(2026, 12, 5, 20, 0, tzinfo=timezone.utc)   # 21 h à Paris, en décembre
DAY = datetime(2026, 12, 5, 11, 0, tzinfo=timezone.utc)


class FakeDriver(Driver):
    id = "faux"

    def __init__(self):
        self.orders: list[tuple[str, str, Any]] = []

    async def run(self, hub: Hub) -> None:
        def light(uid, room):
            return Device(uid, "faux", uid, "light", native_room=room, points={
                "on": Point(PointSpec("on", Kind.BOOL, Access.READ_WRITE), False),
                "brightness": Point(PointSpec("brightness", Kind.INT, Access.READ_WRITE, minimum=0, maximum=100), 50)})
        hub.upsert_device(light(L1, "Bureau"))
        hub.upsert_device(light(L2, "Bureau"))
        hub.upsert_device(light(CHILD, "Chambre enfant"))
        hub.upsert_device(Device(PLUG, "faux", "prise PC", "switch", native_room="Bureau", points={
            "on": Point(PointSpec("on", Kind.BOOL, Access.READ_WRITE), True)}))
        hub.upsert_device(Device(PRES, "faux", "présence", "sensor", native_room="Bureau",
                                 points={"occupied": Point(PointSpec("occupied", Kind.BOOL), False)}))
        hub.upsert_device(Device(LUX, "faux", "lumière", "sensor", native_room="Bureau",
                                 points={"illuminance": Point(PointSpec("illuminance", Kind.INT), 5)}))
        await asyncio.Event().wait()

    async def command(self, device: Device, key: str, value: Any) -> None:
        self.orders.append((device.id, key, value))
        self.hub.update_point(device.id, key, value)


RULES = [
    {"id": "bureau-vide", "when": {"device": PRES, "key": "occupied", "is": False, "for_s": 0.3},
     "do": {"room_off": "Bureau"}},
    {"id": "bureau-arrivee", "when": {"device": PRES, "key": "occupied", "is": True, "after_other_s": 0.2},
     "only_if": [{"room_lights_off": "Bureau"}, {"device": LUX, "key": "illuminance", "below": 40}],
     "do": {"scene_by_sun": {"day": "travail", "night": "soiree"}}},
]
SCENES = [
    {"id": "travail", "name": "Travail", "room": "Bureau", "actions": [
        {"device": L1, "on": True, "brightness": 100}, {"device": L2, "on": True, "brightness": 75}]},
    {"id": "soiree", "name": "Soirée", "room": "Bureau", "actions": [
        {"device": L1, "on": False}, {"device": L2, "on": True, "brightness": 30}]},
    {"id": "mal-ecrite", "name": "Débordement", "room": "Bureau", "actions": [
        {"device": L1, "on": True}, {"device": CHILD, "on": True}]},
]


@pytest.fixture
async def home(tmp_path, monkeypatch):
    monkeypatch.setattr(automations_mod, "MIN_OFF_S", 0)  # des dixièmes de seconde au lieu de minutes
    hub = Hub(tmp_path, GuardPolicy.from_config({"protected_rooms": ["Chambre enfant"], "quiet_start": "00:00",
                                                 "quiet_end": "23:59"}))  # heures calmes : l'automatisme passe quand même
    drv = FakeDriver()
    drv.hub = hub
    hub.add_driver(drv)
    hub.scenes = load_scenes(SCENES)
    clock = {"now": NIGHT}
    hub.automations = AutomationEngine(hub, load_automations(RULES), location=PARIS, now=lambda: clock["now"])
    await hub.start()
    await wait_for(lambda: len(hub.devices) == 6)
    try:
        yield hub, drv, clock
    finally:
        await hub.stop()


def on(hub, uid):
    return hub.devices[uid].points["on"].value


def journal(hub, auto_id):
    return [e for e in hub.journal.tail(50) if e.get("action") == "automatisme" and e.get("id") == auto_id]


async def test_empty_room_turns_off_after_delay_only_once(home):
    hub, drv, _ = home
    for uid in (L1, L2, CHILD):
        hub.update_point(uid, "on", True)
    hub.update_point(PRES, "occupied", True)
    await asyncio.sleep(0.05)
    hub.update_point(PRES, "occupied", False)
    await asyncio.sleep(0.15)
    assert on(hub, L1) and on(hub, L2)  # pas encore : 0,3 s
    await wait_for(lambda: not on(hub, L1) and not on(hub, L2), timeout=2)
    assert on(hub, CHILD)  # une autre pièce n'est jamais touchée
    assert on(hub, PLUG)  # une prise (ordinateur, chauffage…) non plus : seulement les lumières
    e = journal(hub, "bureau-vide")
    assert e and e[-1]["origin"] == "automation" and e[-1]["actor"] == "automatisme:bureau-vide"
    # rallumée à la main pendant que la pièce reste vide : on ne la réteint pas en boucle
    hub.update_point(L1, "on", True)
    await asyncio.sleep(0.5)
    assert on(hub, L1)


async def test_coming_back_cancels_the_timer(home):
    hub, _, _ = home
    hub.update_point(L1, "on", True)
    hub.update_point(PRES, "occupied", True)
    await asyncio.sleep(0.05)
    hub.update_point(PRES, "occupied", False)
    await asyncio.sleep(0.15)
    hub.update_point(PRES, "occupied", True)  # revenu avant les 0,3 s
    await asyncio.sleep(0.4)
    assert on(hub, L1)


async def test_offline_sensor_never_turns_off(home):
    hub, _, _ = home
    hub.update_point(L1, "on", True)
    hub.update_point(PRES, "occupied", True)
    await asyncio.sleep(0.05)
    hub.update_point(PRES, "occupied", False)
    await asyncio.sleep(0.1)
    hub.set_online(PRES, False)  # capteur débranché : on ne décide rien sur une valeur périmée
    await asyncio.sleep(0.4)
    assert on(hub, L1)


async def test_arrival_at_night_in_the_dark_sets_evening_scene(home):
    hub, _, clock = home
    await asyncio.sleep(0.25)  # pièce vide depuis plus de 0,2 s
    hub.update_point(PRES, "occupied", True)
    await wait_for(lambda: on(hub, L2) and hub.devices[L2].points["brightness"].value == 30, timeout=2)
    assert not on(hub, L1)
    assert journal(hub, "bureau-arrivee")[-1]["ambiance"] == "soiree"


async def test_arrival_by_day_sets_work_scene(home):
    hub, _, clock = home
    clock["now"] = DAY
    await asyncio.sleep(0.25)
    hub.update_point(PRES, "occupied", True)
    await wait_for(lambda: on(hub, L1) and hub.devices[L1].points["brightness"].value == 100, timeout=2)
    assert journal(hub, "bureau-arrivee")[-1]["ambiance"] == "travail"


async def test_arrival_does_nothing_when_bright_or_light_already_on(home):
    hub, drv, _ = home
    hub.update_point(LUX, "illuminance", 300)  # plein jour dans la pièce
    await asyncio.sleep(0.25)
    hub.update_point(PRES, "occupied", True)
    await asyncio.sleep(0.2)
    assert not on(hub, L1) and not on(hub, L2)
    assert "pas sous 40" in journal(hub, "bureau-arrivee")[-1]["resultat"]
    # sombre, mais une lampe déjà réglée à la main : on n'y touche pas
    hub.update_point(LUX, "illuminance", 5)
    hub.update_point(L1, "on", True)
    hub.update_point(PRES, "occupied", False)
    await asyncio.sleep(0.25)
    hub.update_point(PRES, "occupied", True)
    await asyncio.sleep(0.2)
    assert not on(hub, L2) and "déjà allumée" in journal(hub, "bureau-arrivee")[-1]["resultat"]


async def test_arrival_ignores_a_light_switched_off_at_the_wall(home):
    hub, _, clock = home
    clock["now"] = NIGHT
    hub.update_point(L1, "on", True)  # dernier état connu : allumée…
    hub.set_online(L1, False)         # …puis coupée à l'interrupteur
    await asyncio.sleep(0.25)
    hub.update_point(PRES, "occupied", True)
    await wait_for(lambda: on(hub, L2), timeout=2)
    assert journal(hub, "bureau-arrivee")[-1]["resultat"] == "done"


async def test_brief_flicker_is_not_an_arrival(home):
    hub, _, _ = home
    hub.update_point(PRES, "occupied", True)  # au démarrage : on ne sait pas depuis quand la pièce était vide
    await asyncio.sleep(0.15)
    assert not on(hub, L1) and not on(hub, L2)
    hub.update_point(PRES, "occupied", False)
    await asyncio.sleep(0.05)  # le radar hésite 50 ms
    hub.update_point(PRES, "occupied", True)
    await asyncio.sleep(0.2)
    assert not on(hub, L1) and not on(hub, L2)


def test_bad_rules_are_ignored_not_guessed():
    rules = load_automations([
        {"id": "Majuscules", "when": {"device": PRES, "key": "occupied", "is": False}, "do": {"room_off": "Bureau"}},
        {"id": "sans-do", "when": {"device": PRES, "key": "occupied", "is": False}},
        {"id": "deux-actions", "when": {"device": PRES, "key": "occupied", "is": False},
         "do": {"room_off": "Bureau", "scene": "x"}},
        {"id": "trop-long", "when": {"device": PRES, "key": "occupied", "is": False, "for_min": 99999},
         "do": {"room_off": "Bureau"}},
        {"id": "condition-floue", "when": {"device": PRES, "key": "occupied", "is": True},
         "only_if": [{"sombre": True}], "do": {"room_off": "Bureau"}},
        {"id": "ok", "when": {"device": PRES, "key": "occupied", "is": False, "for_min": 5}, "do": {"room_off": "Bureau"}},
    ])
    assert list(rules) == ["ok"] and rules["ok"].for_s == 300


def test_night_follows_the_sun():
    assert is_night(NIGHT, PARIS) and not is_night(DAY, PARIS)
    tokyo = {"lat": 35.7, "lon": 139.7}  # loin de Greenwich : le jour local n'est pas le jour UTC
    assert not is_night(datetime(2026, 12, 5, 3, 0, tzinfo=timezone.utc), tokyo)   # midi à Tokyo
    assert is_night(datetime(2026, 12, 5, 13, 0, tzinfo=timezone.utc), tokyo)       # 22 h à Tokyo
    june_21h = datetime(2026, 6, 21, 19, 30, tzinfo=timezone.utc)  # 21 h 30 à Paris : le soleil n'est pas couché
    assert not is_night(june_21h, PARIS)


async def test_action_outside_the_sensor_room_is_refused(tmp_path, monkeypatch):
    """Une ambiance mal écrite qui touche la chambre d'enfant : refusée en entier, journalisée."""
    hub = Hub(tmp_path, GuardPolicy.from_config({"protected_rooms": ["Chambre enfant"]}))
    drv = FakeDriver()
    drv.hub = hub
    hub.add_driver(drv)
    hub.scenes = load_scenes(SCENES)
    hub.automations = AutomationEngine(hub, load_automations([
        {"id": "deborde", "when": {"device": PRES, "key": "occupied", "is": True}, "do": {"scene": "mal-ecrite"}}]))
    await hub.start()
    try:
        await wait_for(lambda: len(hub.devices) == 6)
        hub.update_point(PRES, "occupied", True)
        await wait_for(lambda: journal(hub, "deborde"), timeout=2)
        assert "refusé" in journal(hub, "deborde")[-1]["resultat"]
        assert not on(hub, CHILD) and not on(hub, L1) and drv.orders == []
    finally:
        await hub.stop()


async def test_restart_with_room_already_empty_still_turns_off(tmp_path, monkeypatch):
    monkeypatch.setattr(automations_mod, "MIN_OFF_S", 0)
    hub = Hub(tmp_path, GuardPolicy.from_config({}))
    drv = FakeDriver()
    drv.hub = hub
    hub.add_driver(drv)
    hub.automations = AutomationEngine(hub, load_automations(RULES[:1]))
    await hub.start()
    try:
        await wait_for(lambda: len(hub.devices) == 6)
        hub.update_point(L1, "on", True)  # pièce vide dès le démarrage, lampe restée allumée
        await wait_for(lambda: not on(hub, L1), timeout=2)
    finally:
        await hub.stop()


def test_room_off_needs_a_real_delay():
    rules = load_automations([{"id": "trop-vite", "when": {"device": PRES, "key": "occupied", "is": False, "for_s": 5},
                               "do": {"room_off": "Bureau"}}])
    assert rules == {}


async def test_stopping_the_house_stops_an_action_in_progress(tmp_path, monkeypatch):
    monkeypatch.setattr(automations_mod, "MIN_OFF_S", 0)
    hub = Hub(tmp_path, GuardPolicy.from_config({}))
    drv = FakeDriver()
    drv.hub = hub
    gate = asyncio.Event()
    real = drv.command

    async def slow(device, key, value):  # un ordre qui traîne (appareil lent)
        await gate.wait()
        await real(device, key, value)
    drv.command = slow
    hub.add_driver(drv)
    hub.automations = AutomationEngine(hub, load_automations(RULES[:1]))
    await hub.start()
    await wait_for(lambda: len(hub.devices) == 6)
    hub.update_point(L1, "on", True)
    await wait_for(lambda: hub.automations._acting, timeout=2)  # extinction lancée, bloquée sur l'ordre
    await hub.stop()
    await asyncio.sleep(0.05)
    assert not hub.automations._acting and not hub.automations._timers
    gate.set()
    await asyncio.sleep(0.05)
    assert on(hub, L1)  # rien n'est parti après l'arrêt


def _auto_between(start, end):
    return load_automations([{"id": "a", "when": {"device": PRES, "key": "occupied", "is": True},
                              "only_if": [{"between": [start, end]}], "do": {"scene": "travail"}}])["a"]


def test_no_auto_light_outside_the_hours():
    """Tomji dort parfois dans le Bureau : pas d'allumage auto de 21 h 30 à 9 h (heure de la maison)."""
    local = {"now": None}
    eng = AutomationEngine(None, {}, now=lambda: local["now"])
    day = _auto_between("09:00", "21:30")
    for (h, m), ok in {(8, 59): False, (9, 0): True, (14, 0): True, (21, 29): True, (21, 30): False,
                       (23, 0): False, (3, 0): False}.items():
        local["now"] = datetime(2026, 12, 5, h, m).astimezone()  # heure locale, quel que soit le fuseau du test
        assert eng._conditions_ok(day)[0] is ok, (h, m)
    night = _auto_between("21:30", "09:00")  # une plage qui passe minuit
    for (h, m), ok in {(23, 0): True, (3, 0): True, (12, 0): False, (21, 30): True, (9, 0): False}.items():
        local["now"] = datetime(2026, 12, 5, h, m).astimezone()
        assert eng._conditions_ok(night)[0] is ok, (h, m)
    local["now"] = datetime(2026, 12, 5, 22, 0).astimezone()
    assert "hors des heures (9:00–21:30)" in eng._conditions_ok(day)[1]


def test_bad_hours_are_ignored():
    base = {"when": {"device": PRES, "key": "occupied", "is": True}, "do": {"scene": "travail"}}
    rules = load_automations([
        {**base, "id": "h25", "only_if": [{"between": ["25:00", "09:00"]}]},
        {**base, "id": "texte", "only_if": [{"between": ["21h30", "09:00"]}]},
        {**base, "id": "une-seule", "only_if": [{"between": ["21:30"]}]},
        {**base, "id": "pareil", "only_if": [{"between": ["09:00", "9:00"]}]},
        {**base, "id": "ok", "only_if": [{"between": ["9:00", "21:30"]}]},
    ])
    assert list(rules) == ["ok"] and rules["ok"].only_if == [{"between": [540, 1290]}]


def test_hours_written_without_quotes_are_refused_clearly(caplog):
    """YAML lit 21:30 sans guillemets comme le nombre 1290 : on refuse en disant quoi faire."""
    raw = yaml.safe_load('''
- id: sans-guillemets
  when: {device: x, key: occupied, is: true}
  only_if: [{between: [09:00, 21:30]}]
  do: {scene: travail}
''')
    assert load_automations(raw) == {}
    assert "entre guillemets" in caplog.text


def test_hours_follow_the_house_clock_not_utc():
    """En production l'horloge donne de l'UTC : c'est l'heure de Paris qui compte, été comme hiver."""
    paris = ZoneInfo("Europe/Paris")
    utc = {"now": None}
    eng = AutomationEngine(None, {}, now=lambda: utc["now"], tz=paris)
    day = _auto_between("09:00", "21:30")
    cases = {
        datetime(2026, 7, 10, 19, 29, tzinfo=timezone.utc): True,   # 21 h 29 à Paris (été, UTC+2)
        datetime(2026, 7, 10, 19, 30, tzinfo=timezone.utc): False,  # 21 h 30 à Paris
        datetime(2026, 7, 10, 21, 0, tzinfo=timezone.utc): False,   # 23 h à Paris : il dort dans le Bureau
        datetime(2026, 12, 5, 20, 29, tzinfo=timezone.utc): True,   # 21 h 29 à Paris (hiver, UTC+1)
        datetime(2026, 12, 5, 20, 30, tzinfo=timezone.utc): False,
        datetime(2026, 3, 29, 6, 59, tzinfo=timezone.utc): False,   # jour du passage à l'heure d'été : 8 h 59
        datetime(2026, 3, 29, 7, 0, tzinfo=timezone.utc): True,     # 9 h
        datetime(2026, 10, 25, 7, 59, tzinfo=timezone.utc): False,  # jour du retour à l'heure d'hiver : 8 h 59
        datetime(2026, 10, 25, 8, 0, tzinfo=timezone.utc): True,    # 9 h
    }
    for t, ok in cases.items():
        utc["now"] = t
        assert eng._conditions_ok(day)[0] is ok, t


def test_house_timezone_is_wired_and_a_typo_guesses_nothing(tmp_path, caplog):
    from maison.app import build_hub
    from maison.config import Config
    rules = [{"id": "jour", "when": {"device": PRES, "key": "occupied", "is": True},
              "only_if": [{"between": ["09:00", "21:30"]}], "do": {"scene": "travail"}},
             {"id": "vide", "when": {"device": PRES, "key": "occupied", "is": False, "for_min": 5},
              "do": {"room_off": "Bureau"}}]
    off = {"matter": {"enabled": False}, "tuya": {"enabled": False}, "esphome": {"enabled": False}}

    def hub_with(**extra):
        return build_hub(Config(tmp_path, {"automations": rules, "drivers": off, **extra})).automations

    eng = hub_with(timezone="Europe/Paris")
    assert eng.tz == ZoneInfo("Europe/Paris") and set(eng.automations) == {"jour", "vide"}
    eng = hub_with()  # pas de fuseau écrit : celui du système
    assert eng.tz is None and set(eng.automations) == {"jour", "vide"}
    eng = hub_with(timezone="Europe/Pari")  # faute de frappe : les règles à heures sautent, les autres restent
    assert set(eng.automations) == {"vide"} and "fuseau inconnu" in caplog.text
