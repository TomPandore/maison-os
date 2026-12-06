"""Le tableau de bord : le plan privé de la maison est vérifié, ses images restent dans leur dossier."""

from __future__ import annotations

import json

import httpx
import pytest
from starlette.applications import Starlette

from maison.api.tableau import LayoutError, build_tableau_routes, validate_layout

PLAN = {
    "floors": [{"id": "rdc", "name": "Rez-de-chaussée", "image": "rdc.webp"},
               {"id": "etage", "name": "Étage", "image": "etage.webp"}],
    "lights": [
        {"device": "matter:AAAA", "floor": "rdc", "x": 0.57, "y": 0.34, "glow": {"x": 0.58, "y": 0.41, "r": 0.2}},
        {"device": "tuya:BBBB", "floor": "etage", "x": 0.6, "y": 0.66, "strip": {"x1": 0.4, "y1": 0.7, "x2": 0.7, "y2": 0.6}},
    ],
    "sun": {"lat": 45.12345, "lon": 5.67891},
    "cards": [{"device": "esphome:aa", "image": "fusee.png", "mask": "fusee-masque.png", "x": 1}],
    "inconnu": "ignoré",
}


def test_validate_keeps_only_known_fields_and_rounds_position():
    lay = validate_layout(PLAN)
    assert [f["id"] for f in lay["floors"]] == ["rdc", "etage"]
    assert lay["lights"][0]["glow"] == {"x": 0.58, "y": 0.41, "r": 0.2}
    assert "strip" in lay["lights"][1]
    assert lay["sun"] == {"lat": 45.1, "lon": 5.7}  # ~10 km, jamais l'adresse exacte
    assert "inconnu" not in lay
    assert lay["cards"] == [{"device": "esphome:aa", "image": "fusee.png", "mask": "fusee-masque.png"}]


def test_floor_rooms_are_kept():
    lay = validate_layout({"floors": [
        {"id": "rdc", "name": "Rez-de-chaussée", "image": "a.webp", "rooms": [" Salon ", "Salle à manger"]},
        {"id": "etage", "name": "Étage", "image": "b.webp"}]})
    assert lay["floors"][0]["rooms"] == ["Salon", "Salle à manger"] and "rooms" not in lay["floors"][1]


@pytest.mark.parametrize("bad", [
    {"floors": []},
    {"floors": [{"id": "rdc", "name": "RDC", "image": "../secret.webp"}]},
    {"floors": [{"id": "rdc", "name": "RDC", "image": "rdc.svg"}]},
    {"floors": [{"id": "rdc", "name": "RDC", "image": "a.webp"}, {"id": "rdc", "name": "Bis", "image": "b.webp"}]},
    {"floors": [{"id": "rdc", "name": "RDC", "image": "a.webp"}], "lights": [{"device": "x:1", "floor": "cave", "x": 0.1, "y": 0.1}]},
    {"floors": [{"id": "rdc", "name": "RDC", "image": "a.webp"}], "lights": [{"device": "x:1", "floor": "rdc", "x": 1.5, "y": 0.1}]},
    {"floors": [{"id": "rdc", "name": "RDC", "image": "a.webp"}], "lights": [{"device": "x:1", "floor": "rdc", "x": True, "y": 0.1}]},
    {"floors": [{"id": "rdc", "name": "<b>\x00</b>", "image": "a.webp"}]},
    {"floors": [{"id": "rdc", "name": "RDC", "image": "a.webp"}], "sun": {"lat": 200, "lon": 0}},
    {"floors": [{"id": "rdc", "name": "RDC", "image": "a.webp"}], "cards": [{"device": "x:1", "image": "../a.png", "mask": "m.png"}]},
    {"floors": [{"id": "rdc", "name": "RDC", "image": "a.webp", "rooms": "Salon"}]},
    {"floors": [{"id": "rdc", "name": "RDC", "image": "a.webp", "rooms": ["Salon", ""]}]},
    {"floors": [{"id": "rdc", "name": "RDC", "image": "a.webp", "rooms": ["Salon"]},
                {"id": "etage", "name": "Étage", "image": "b.webp", "rooms": ["salon"]}]},  # une pièce, un seul étage
])
def test_validate_rejects(bad):
    with pytest.raises(LayoutError):
        validate_layout(bad)


@pytest.fixture
async def client(tmp_path):
    app = Starlette(routes=build_tableau_routes(tmp_path, "Maison <test>"))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://maison") as c:
        yield c, tmp_path


async def test_page_and_missing_plan(client):
    c, _ = client
    r = await c.get("/")
    assert r.status_code == 200 and "<title>Maison test</title>" in r.text  # nom nettoyé, pas de balise injectée
    assert (await c.get("/api/tableau")).status_code == 404  # sans plan : la page montre la liste seulement


async def test_plan_and_images_stay_in_their_folder(client):
    c, data = client
    (data / "tableau").mkdir()
    (data / "tableau" / "tableau.json").write_text(json.dumps(PLAN), encoding="utf-8")
    (data / "tableau" / "rdc.webp").write_bytes(b"RIFF....WEBP")
    (data / "secret.webp").write_bytes(b"secret")
    (data / "pin.json").write_text("{}")

    lay = (await c.get("/api/tableau")).json()
    assert lay["floors"][0]["image"] == "rdc.webp" and "inconnu" not in lay

    r = await c.get("/tableau/media/rdc.webp")
    assert r.status_code == 200 and r.content == b"RIFF....WEBP"
    for path in ("/tableau/media/..%2Fsecret.webp", "/tableau/media/pin.json", "/tableau/media/absent.webp",
                 "/tableau/media/%2E%2E%2Fpin.json"):
        assert (await c.get(path)).status_code == 404, path


async def test_broken_plan_is_reported(client):
    c, data = client
    (data / "tableau").mkdir()
    (data / "tableau" / "tableau.json").write_text('{"floors": []}', encoding="utf-8")
    r = await c.get("/api/tableau")
    assert r.status_code == 500 and "tableau.json" in r.json()["error"]


def _rooms_of_floor_js(cases):
    """Exécute la vraie fonction roomsOfFloor() de la page avec Node (test sauté sans Node)."""
    import json as _json
    import shutil
    import subprocess
    from pathlib import Path
    node = shutil.which("node")
    if not node:
        pytest.skip("Node absent")
    html = (Path(__file__).parents[1] / "maison/api/static/tableau.html").read_text()
    start = html.index("const roomKey = ")
    end = html.index("function renderRooms() {")
    js = html[start:end] + f"console.log(JSON.stringify({_json.dumps(cases)}.map((c) => roomsOfFloor(c[0], c[1], c[2]))));"
    out = subprocess.run([node, "-e", js], capture_output=True, text=True, timeout=20, check=True)
    return _json.loads(out.stdout)


FLOORS = [{"id": "rdc", "name": "RDC", "image": "a.webp", "rooms": ["Pièce de vie"]},
          {"id": "etage", "name": "Étage", "image": "b.webp", "rooms": ["Bureau", "Chambre Marley"]}]
LIGHTS = [{"id": "m:3", "room": "Pièce de vie"}, {"id": "m:1", "room": "Bureau"}, {"id": "e:1", "room": "Chambre Marley"}]


def test_listed_rooms_show_only_on_their_floor():
    lay = {"floors": FLOORS, "lights": [{"device": "m:1", "floor": "rdc"}]}  # lampe du Bureau placée en bas par erreur
    rdc, etage = _rooms_of_floor_js([[LIGHTS, lay, "rdc"], [LIGHTS, lay, "etage"]])
    assert rdc == ["Pièce de vie"] and etage == ["Bureau", "Chambre Marley"]


def test_room_names_match_whatever_the_case_spaces_or_accents():
    lights = [{"id": "a", "room": " pièce  DE vie "}, {"id": "b", "room": "Pi\u00e8ce de vie"}, {"id": "c", "room": "Pie\u0300ce de vie"}]
    lay = {"floors": FLOORS, "lights": []}
    rdc, etage = _rooms_of_floor_js([[lights, lay, "rdc"], [lights, lay, "etage"]])
    assert len(rdc) == 3 and etage == []  # casse, espaces, « è » composé ou décomposé (NFD)


def test_unlisted_rooms_follow_their_placed_lights_else_everywhere():
    lights = LIGHTS + [{"id": "m:8", "room": "Cuisine"}, {"id": "m:7", "room": "Cuisine"},
                       {"id": "m:9", "room": "Grenier"}]
    lay = {"floors": FLOORS, "lights": [{"device": "m:8", "floor": "rdc"}, {"device": "m:7", "floor": "etage"}]}
    rdc, etage = _rooms_of_floor_js([[lights, lay, "rdc"], [lights, lay, "etage"]])
    assert rdc == ["Cuisine", "Pièce de vie", "Grenier"]          # Cuisine : lampes sur les deux étages
    assert etage == ["Cuisine", "Bureau", "Chambre Marley", "Grenier"]  # Grenier : aucun étage connu, partout


def test_lights_without_room_are_always_last_and_everywhere():
    lights = LIGHTS + [{"id": "m:6", "room": ""}, {"id": "m:9", "room": "Grenier"}]
    lay = {"floors": FLOORS, "lights": [{"device": "m:6", "floor": "rdc"}]}  # même placée sur un plan
    rdc, etage = _rooms_of_floor_js([[lights, lay, "rdc"], [lights, lay, "etage"]])
    assert rdc == ["Pièce de vie", "Grenier", ""] and etage == ["Bureau", "Chambre Marley", "Grenier", ""]


def test_empty_floor_single_floor_and_no_plan():
    empty, one, none = _rooms_of_floor_js([
        [[{"id": "m:1", "room": "Bureau"}], {"floors": FLOORS, "lights": []}, "rdc"],
        [LIGHTS, {"floors": FLOORS[:1], "lights": []}, "rdc"],
        [LIGHTS, None, None]])
    assert empty == [] and len(one) == 3 and len(none) == 3


def test_same_room_twice_in_a_floor_is_refused():
    with pytest.raises(LayoutError, match="en double"):
        validate_layout({"floors": [{"id": "rdc", "name": "RDC", "image": "a.webp",
                                     "rooms": ["Pièce de vie", "pièce  de vie"]}]})


def _fx_html_js(points):
    """Construit la vraie fiche fusée (fxHtml) avec Node et renvoie son HTML."""
    import json as _json
    import shutil
    import subprocess
    from pathlib import Path
    node = shutil.which("node")
    if not node:
        pytest.skip("Node absent")
    html = (Path(__file__).parents[1] / "maison/api/static/tableau.html").read_text()
    can = html[html.index("const can = "):].split("\n", 1)[0]
    fx = html[html.index("const fxKey = "):html.index("function openFx(")]
    stubs = "const esc = (s) => String(s); const FX_COLORS = {}; const FX_EFFECT = {};\n"
    js = stubs + can + "\n" + fx + (
        f"console.log(fxHtml({{id: 'esphome:x', name: 'Fusée', points: {_json.dumps(points)}}}, "
        "{mask: 'm.png', image: 'i.png'}));")
    return subprocess.run([node, "-e", js], capture_output=True, text=True, timeout=20, check=True).stdout


def test_rocket_card_has_a_brightness_slider_when_brightness_is_writable():
    html = _fx_html_js({"on": {"access": "rw"}, "brightness": {"access": "rw", "min": 0, "max": 100}})
    assert 'type="range"' in html and 'data-fxnum="brightness"' in html


def test_rocket_card_has_no_slider_without_brightness():
    html = _fx_html_js({"on": {"access": "rw"}, "brightness": {"access": "r"}})
    assert 'type="range"' not in html


def test_rocket_slider_uses_the_point_max():
    html = _fx_html_js({"on": {"access": "rw"}, "brightness": {"access": "rw", "min": 0, "max": 255}})
    assert 'max="255"' in html and 'min="1"' in html


def test_rocket_brightness_is_unknown_until_the_device_says_it():
    """fxBright() : null tant que la valeur n'est pas un nombre (curseur grisé), sinon 1 à max."""
    import json as _json
    import shutil
    import subprocess
    from pathlib import Path
    node = shutil.which("node")
    if not node:
        pytest.skip("Node absent")
    html = (Path(__file__).parents[1] / "maison/api/static/tableau.html").read_text()
    pv = html[html.index("const pv = "):].split("\n", 1)[0]
    fb = html[html.index("function fxBright("):].split("\n", 1)[0]
    cases = [None, "x", 0, 0.4, 37.6, 100]
    js = pv + "\n" + fb + f"\nconsole.log(JSON.stringify({_json.dumps(cases)}.map((v) => fxBright({{points: {{brightness: {{value: v}}}}}}))));"
    out = subprocess.run([node, "-e", js], capture_output=True, text=True, timeout=20, check=True)
    assert _json.loads(out.stdout) == [None, None, 1, 1, 38, 100]
