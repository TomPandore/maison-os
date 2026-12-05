"""Ajouter un appareil Matter depuis Maison (sans passer par l'appli Home Assistant).

Contre le faux Matter Server : il répond comme matterjs-server 1.5.5 à `set_wifi_credentials`,
`remove_wifi_credentials`, `parse_onboarding_payload`, `commission_with_code` et
`commission_on_network`, et rend un capteur de présence + lumière.
"""

from __future__ import annotations

import asyncio
import logging

import pytest

from maison.core.guard import GuardPolicy
from maison.core.hub import Hub
from maison.core.model import Origin
from maison.drivers.matter import WIFI_CRED_ID, WIFI_TEMP_ID, MatterDriver, MatterError

from .test_api import PIN, stack  # noqa: F401 — fixture partagée
from .test_matter import UID1 as UID1_P, make_hub, server, wait_for  # noqa: F401
from .test_people import house  # noqa: F401 — fixture avec profils

QR = "MT:Y.K9042C00KA0648G00"
MANUAL = "3497-011-2332"
SECRET = "mdp-wifi-de-test-42"


def driver(hub) -> MatterDriver:
    return hub.drivers["matter"]


def test_clean_code():
    assert MatterDriver.clean_code(" mt:y.k9042c00ka0648g00 ") == QR
    assert MatterDriver.clean_code(MANUAL) == "34970112332"
    assert MatterDriver.clean_code("1234-5678-9012-3456-78901") == "123456789012345678901"  # code long (21 chiffres)
    for bad in ("", "1234", "MT:", "abc-def", "MT:<script>"):
        with pytest.raises(MatterError):
            MatterDriver.clean_code(bad)


async def test_new_device_by_bluetooth_wifi_erased_after(tmp_path, server):
    server.info["bluetooth_enabled"] = True
    hub = await make_hub(tmp_path, server, read_only=False)
    try:
        steps: list[str] = []
        res = await driver(hub).add_device(QR, ssid="MaBox", password=SECRET, remember=False, on_step=steps.append)
        # le Matter Server avait le Wi-Fi PENDANT l'appairage, sous notre identifiant provisoire…
        assert server.wifi_seen == [(QR, "MaBox", SECRET)]
        assert server.commissioned[0]["wifi_credentials_id"] == WIFI_TEMP_ID
        assert server.commissioned[0]["network_only"] is False
        # … et ne l'a plus après
        assert server.wifi == {}
        assert steps == ["wifi", "recherche", "fait"]
        assert res["node_id"] == 4
        assert sorted(res["device_ids"]) == ["matter:node4-1", "matter:node4-2"]
        pres, lux = hub.devices["matter:node4-1"], hub.devices["matter:node4-2"]
        assert pres.kind == lux.kind == "sensor"
        assert pres.points["occupied"].value is False
        assert lux.points["illuminance"].value == 100  # 10^((20001-1)/10000)
        assert all(not p.spec.access.writable for p in [*pres.points.values(), *lux.points.values()])
        # mise à jour en direct
        await server.set_attr(4, "1/1030/0", 1)
        await wait_for(lambda: hub.devices["matter:node4-1"].points["occupied"].value is True)
        # un capteur ne reçoit pas d'ordre
        r = await hub.command("matter:node4-1", "occupied", True, origin=Origin.UI, actor="test")
        assert r.status == "error"
    finally:
        await hub.stop()


async def test_failure_still_erases_wifi(tmp_path, server):
    server.info["bluetooth_enabled"] = True
    server.commission_error = "Commission failed: device not found"
    hub = await make_hub(tmp_path, server, read_only=False)
    try:
        with pytest.raises(MatterError, match="device not found"):
            await driver(hub).add_device(MANUAL, ssid="MaBox", password=SECRET, remember=False)
        assert server.wifi == {}
        assert len(hub.devices) == 3
    finally:
        await hub.stop()


@pytest.mark.parametrize("raw, network_only, expected", [
    # messages réels de matterjs-server 1.5.5 (journal du Pi, 05/12/2026)
    ("Commission failed: discovery of node with discriminator 2 failed: No commissionable device was "
     "discovered (code 1)", False, "appuie 5 s sur son bouton"),
    ("Commission failed: discovery of node with discriminator 2 failed: No commissionable device was "
     "discovered (code 1)", True, "code de partage a peut-être expiré"),
    ("Commission failed: discovery of node with discriminator 2 failed: No device could be commissioned "
     "(2 of 2 started attempt(s) failed, 2 discovered) (code 1)", False, "plus en mode appairage"),
    ("Invalid pairing code: Invalid checksum (code 8)", False, "pas le numéro de série"),
    ("Invalid pairing code: Invalid checksum (code 8)", True, "code de partage refusé"),
    ("Commission failed: PASE session establishment failed (code 1)", False, "plus en mode appairage"),
    ("Commission failed: timeout (code 1)", False, "^Commission failed: timeout"),  # inconnu : tel quel
])
async def test_commission_errors_say_what_to_do(tmp_path, server, raw, network_only, expected):
    server.info["bluetooth_enabled"] = True
    server.commission_error = raw.rsplit(" (code", 1)[0]
    hub = await make_hub(tmp_path, server, read_only=False)
    try:
        with pytest.raises(MatterError, match=expected):
            await driver(hub).add_device("3497-011-2332" if not network_only else MANUAL,
                                         ssid="MaBox", password=SECRET, network_only=network_only)
    finally:
        await hub.stop()


async def test_new_device_needs_bluetooth(tmp_path, server):
    server.info["bluetooth_enabled"] = False
    hub = await make_hub(tmp_path, server, read_only=False)
    try:
        with pytest.raises(MatterError, match="Bluetooth"):
            await driver(hub).add_device(QR, ssid="MaBox", password=SECRET)
        assert server.commissioned == [] and server.wifi_seen == []
        # sans Bluetooth, un code manuel part en « réseau seulement », sans Wi-Fi envoyé
        await driver(hub).add_device(MANUAL, ssid="MaBox", password=SECRET)
        assert server.commissioned[0]["network_only"] is True and "wifi_credentials_id" not in server.commissioned[0]
        assert server.wifi_seen == [("34970112332", "", None)]
    finally:
        await hub.stop()


async def test_new_device_needs_wifi_password(tmp_path, server):
    server.info["bluetooth_enabled"] = True
    hub = await make_hub(tmp_path, server, read_only=False)
    try:
        with pytest.raises(MatterError, match="mot de passe"):
            await driver(hub).add_device(QR, ssid="MaBox", password="")
        assert server.commissioned == []
    finally:
        await hub.stop()


async def test_shared_code_and_on_network(tmp_path, server):
    server.info["bluetooth_enabled"] = True
    hub = await make_hub(tmp_path, server, read_only=False)
    try:
        res = await driver(hub).add_device(MANUAL, network_only=True)
        assert server.commissioned[0] == {"command": "commission_with_code", "code": "34970112332",
                                          "network_only": True, "discovery_timeout_s": 120}
        assert server.wifi_seen[0][2] is None and res["device_ids"]
        node = await driver(hub).commission_on_network(20202021, filter_type=1, filter=10, ip_addr="fd00::1")
        assert node["node_id"] == 5
        assert server.commissioned[1] == {"command": "commission_on_network", "setup_pin_code": 20202021, "filter_type": 1,
                                          "filter": 10, "ip_addr": "fd00::1", "discovery_timeout_s": 120}
    finally:
        await hub.stop()


async def test_read_only_and_one_at_a_time(tmp_path, server):
    hub = await make_hub(tmp_path, server, read_only=True)
    try:
        with pytest.raises(MatterError, match="lecture seule"):
            await driver(hub).add_device(MANUAL, network_only=True)
    finally:
        await hub.stop()
    hub = await make_hub(tmp_path, server, read_only=False)
    server.commission_delay = 0.3
    try:
        first = asyncio.create_task(driver(hub).add_device(MANUAL, network_only=True))
        await asyncio.sleep(0.05)
        with pytest.raises(MatterError, match="déjà en cours"):
            await driver(hub).add_device(MANUAL, network_only=True)
        await first
    finally:
        await hub.stop()


async def test_api_add_device_end_to_end(stack, caplog, tmp_path):  # noqa: F811
    caplog.set_level(logging.DEBUG)
    http, fake, hub = stack["http"], stack["fake"], stack["hub"]
    fake.info["bluetooth_enabled"] = True
    hub.drivers["matter"].server_info["bluetooth_enabled"] = True
    info = (await http.get("/api/appareils/ajout")).json()
    assert info["available"] and info["bluetooth"] and "Bureau" in info["rooms"]

    body = {"code": QR, "mode": "neuf", "ssid": "MaBox", "password": SECRET}
    assert (await http.post("/api/appareils/ajout", json=body)).status_code == 403  # sans le code
    assert (await http.post("/api/appareils/ajout", json={**body, "pin": "000000"})).status_code == 403
    assert (await http.post("/api/appareils/ajout", json={**body, "pin": PIN, "code": "12"})).status_code == 400
    assert fake.commissioned == []

    r = await http.post("/api/appareils/ajout", json={**body, "pin": PIN})
    assert r.status_code == 202
    job = r.json()["job"]
    for _ in range(100):
        st = (await http.get(f"/api/appareils/ajout/{job}")).json()
        if st["state"] != "en_cours":
            break
        await asyncio.sleep(0.05)
    assert st["state"] == "fait", st
    assert st["node_id"] == 4 and {d["id"] for d in st["devices"]} == {"matter:node4-1", "matter:node4-2"}
    assert fake.wifi == {WIFI_CRED_ID: ("MaBox", SECRET)}  # retenu sur le Pi (par défaut)
    info = (await http.get("/api/appareils/ajout")).json()
    assert info["wifi_saved"] is True and SECRET not in str(info)  # pas associé : ni le nom, ni le mot de passe

    # nom et pièce proposés ensuite, avec le même code
    r = await http.put("/api/labels/matter:node4-1", json={"name": "Présence bureau", "room": "Bureau", "pin": PIN})
    assert r.status_code == 200 and r.json()["room"] == "Bureau"

    # rien du mot de passe ni du code de l'appareil nulle part : journal, fichiers, logs
    journal = (await http.get("/api/journal?limit=20")).json()
    added = [e for e in journal if e.get("event", e.get("type")) == "appareil_ajoute" or "appareil_ajoute" in str(e)]
    assert added and added[-1].get("result") == "fait"
    dump = str(journal) + caplog.text + "".join(
        p.read_text(errors="ignore") for p in stack["hub"].data_dir.rglob("*") if p.is_file())
    assert SECRET not in dump and "MaBox" not in dump and QR not in dump

    # échec propre, visible dans l'appli
    fake.commission_error = "Commission failed: timeout"
    r = await http.post("/api/appareils/ajout", json={"code": MANUAL, "mode": "partage", "pin": PIN})
    job = r.json()["job"]
    for _ in range(100):
        st = (await http.get(f"/api/appareils/ajout/{job}")).json()
        if st["state"] != "en_cours":
            break
        await asyncio.sleep(0.05)
    assert st["state"] == "erreur" and "timeout" in st["message"]


async def test_leftover_wifi_erased_on_connect(tmp_path, server):
    server.wifi[WIFI_TEMP_ID] = ("MaBox", SECRET)  # reste d'un ajout « sans retenir » coupé net
    server.wifi[WIFI_CRED_ID] = ("MaBox", SECRET)  # le Wi-Fi retenu : il reste
    server.wifi["default"] = ("Autre", "pas-a-nous")  # identifiants d'un autre client : on n'y touche pas
    hub = await make_hub(tmp_path, server, read_only=False)
    try:
        await wait_for(lambda: WIFI_TEMP_ID not in server.wifi)
        assert WIFI_CRED_ID in server.wifi and "default" in server.wifi
    finally:
        await hub.stop()


async def test_light_identity_unchanged_by_sensor_endpoint(tmp_path, server):
    """Une lampe dont le nœud porte aussi un capteur garde son identité et son nom."""
    attrs = server.nodes[1]["attributes"]
    attrs.update({"2/29/0": [{"0": 263, "1": 1}], "2/1030/0": 1})
    hub = Hub(tmp_path, GuardPolicy())
    hub.add_driver(MatterDriver(url=server.url, read_only=False))
    await hub.start()
    try:
        await wait_for(lambda: "matter:node1-2" in hub.devices)
        assert hub.devices["matter:node1"].native_name == "LED P45 E14 470LM MYKO RGBW"
        assert "matter:node1-1" not in hub.devices
        assert hub.devices["matter:node1-2"].kind == "sensor" and hub.devices["matter:node1-2"].points["occupied"].value is True
    finally:
        await hub.stop()


async def test_remembered_wifi_next_device_only_needs_the_scan(tmp_path, server):
    server.info["bluetooth_enabled"] = True
    hub = await make_hub(tmp_path, server, read_only=False)
    try:
        d = driver(hub)
        assert await d.saved_wifi() is None
        await d.add_device(QR, ssid="MaBox", password=SECRET)  # 1re fois : tapé, retenu
        assert server.wifi == {WIFI_CRED_ID: ("MaBox", SECRET)} and await d.saved_wifi() == "MaBox"
        steps: list[str] = []
        await d.add_device(QR, on_step=steps.append)  # 2e fois : juste le scan
        assert steps == ["recherche", "fait"]
        assert server.commissioned[1]["wifi_credentials_id"] == WIFI_CRED_ID
        assert server.wifi_seen[1] == (QR, "MaBox", SECRET)
        assert server.wifi == {WIFI_CRED_ID: ("MaBox", SECRET)}
    finally:
        await hub.stop()


async def _done(http, job, headers=None):
    for _ in range(100):
        st = (await http.get(f"/api/appareils/ajout/{job}")).json()
        if st["state"] != "en_cours":
            return st
        await asyncio.sleep(0.05)
    raise AssertionError("ajout jamais fini")


async def test_paired_phone_adds_without_house_code(house):  # noqa: F811
    from .test_people import PIN as PIN_P
    http, hub = house["http"], house["hub"]
    parent = (await http.post("/api/associer", json={"person": "Parent", "pin": PIN_P})).json()["key"]
    invitee = (await http.post("/api/associer", json={"person": "Invitée", "pin": PIN_P})).json()["key"]
    body = {"code": MANUAL, "mode": "partage"}
    assert (await http.post("/api/appareils/ajout", json=body)).status_code == 403  # ni code, ni téléphone
    assert (await http.post("/api/appareils/ajout", json=body, headers={"x-maison-cle": "faux"})).status_code == 403
    r = await http.post("/api/appareils/ajout", json=body, headers={"x-maison-cle": invitee})
    assert r.status_code == 202
    job = r.json()["job"]
    st = await _done(http, job)
    assert st["state"] == "fait"
    dev = st["devices"][0]["id"]
    # nom et pièce : seulement les appareils de CET ajout, jamais une pièce fermée au profil
    url = f"/api/appareils/ajout/{job}/nom"
    h = {"x-maison-cle": invitee}
    assert (await http.post(url, json={"device_id": UID1_P, "room": "Salon"}, headers=h)).status_code == 403
    assert (await http.post(url, json={"device_id": dev, "room": "Bureau"}, headers=h)).status_code == 403
    assert (await http.post(url, json={"device_id": dev, "room": "Bureau"})).status_code == 403  # sans rien
    r = await http.post(url, json={"device_id": dev, "name": "Présence", "room": "Bureau"}, headers={"x-maison-cle": parent})
    assert r.status_code == 200 and r.json()["room"] == "Bureau" and r.json()["name"] == "Présence"
    added = [e for e in hub.journal.tail(20) if "appareil_ajoute" in str(e)]
    assert added and "Invitée" in str(added[-1])


async def test_restricted_profile_cannot_move_out_of_closed_room_and_forget_wifi(house):  # noqa: F811
    from .test_people import PIN as PIN_P
    http, hub = house["http"], house["hub"]
    invitee = (await http.post("/api/associer", json={"person": "Invitée", "pin": PIN_P})).json()["key"]
    h = {"x-maison-cle": invitee}
    job = (await http.post("/api/appareils/ajout", json={"code": MANUAL, "mode": "partage"}, headers=h)).json()["job"]
    st = await _done(http, job)
    dev = st["devices"][0]["id"]
    # un parent le range dans le Bureau (fermé à l'invitée)…
    assert (await http.put(f"/api/labels/{dev}", json={"room": "Bureau", "pin": PIN_P})).status_code == 200
    # … l'invitée ne peut plus le sortir du Bureau avec son ancien ajout
    url = f"/api/appareils/ajout/{job}/nom"
    assert (await http.post(url, json={"device_id": dev, "room": ""}, headers=h)).status_code == 403
    assert hub.devices[dev].effective_room == "Bureau"
    # le nom du Wi-Fi : seulement pour un téléphone associé
    drv = hub.drivers["matter"]
    await drv.set_wifi_credentials("MaBox", SECRET)
    assert (await http.get("/api/appareils/ajout", headers=h)).json()["wifi_saved"] == "MaBox"
    # oublier le Wi-Fi : téléphone associé ou code
    assert (await http.post("/api/appareils/wifi/oublier", json={})).status_code == 403
    assert (await http.post("/api/appareils/wifi/oublier", json={}, headers=h)).status_code == 200
    assert await drv.saved_wifi() is None
