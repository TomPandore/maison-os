"""Les automatismes : « quand un capteur reste dans un état assez longtemps, fais ceci ».

Dans `maison.yaml` (écrit ou validé par une personne : origine `automation`) :

    location: {lat: 48.9, lon: 2.3}     # pour le coucher du soleil (0,1° suffit)
    timezone: Europe/Paris              # pour les heures (between) ; sinon le fuseau du système
    automations:
      - id: bureau-vide
        name: Bureau vide → lumières éteintes
        when: {device: matter:node7-1, key: occupied, is: false, for_min: 5}
        do: {room_off: Bureau}
      - id: bureau-arrivee
        name: Arrivée dans le Bureau → lumière
        when: {device: matter:node7-1, key: occupied, is: true, after_other_min: 1}
        only_if:
          - {room_lights_off: Bureau}                             # ne touche pas une lumière déjà réglée
          - {device: matter:node7-2, key: illuminance, below: 40}  # seulement s'il fait sombre
          - {between: ["09:00", "21:30"]}                         # heure de la maison (passe minuit si besoin)
        do: {scene_by_sun: {day: bureau-travail, night: bureau-soiree}}

Déterministe, sans IA : le minuteur part quand le point prend la valeur voulue, s'annule dès
qu'il en sort (ou que le capteur passe hors ligne), et l'action part une seule fois par
passage dans l'état. `after_other_min` : le point doit avoir été dans un autre état au moins
ce temps-là juste avant (une arrivée, pas un capteur qui hésite une seconde). Chaque
déclenchement est journalisé ; les ordres passent par la garde.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import tzinfo, datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Callable

from astral import LocationInfo
from astral.sun import sun

from .model import Origin
from .scenes import room_off, run_scene

if TYPE_CHECKING:
    from .hub import Hub

log = logging.getLogger("maison.automatismes")
AUTO_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")
MAX_S = 24 * 3600
MIN_OFF_S = 60  # éteindre une pièce « vide » : jamais sur un instant d'absence
RECHECK_S = 30  # réévaluation régulière (au cas où un événement se perdrait)


def _duration(d: dict, base: str) -> float:
    s = float(d.get(f"{base}_s", 0) or 0) + 60 * float(d.get(f"{base}_min", 0) or 0)
    if not 0 <= s <= MAX_S:
        raise ValueError(f"{base} : durée hors bornes")
    return s


@dataclass
class Automation:
    id: str
    name: str
    device: str
    key: str
    value: Any
    for_s: float = 0
    after_other_s: float = 0
    only_if: list[dict[str, Any]] = field(default_factory=list)
    do: dict[str, Any] = field(default_factory=dict)
    enabled: bool = True

    def to_json(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "enabled": self.enabled,
                "when": {"device": self.device, "key": self.key, "is": self.value,
                         "for_s": self.for_s, "after_other_s": self.after_other_s},
                "only_if": self.only_if, "do": self.do}


def _hhmm(v: Any) -> int:
    """« 21:30 » → minutes depuis minuit."""
    if isinstance(v, int):  # YAML lit 21:30 sans guillemets comme un nombre (1290)
        raise ValueError(f"heure {v!r} : mets-la entre guillemets, ex. \"21:30\"")
    m = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", str(v).strip())
    if not m:
        raise ValueError(f"heure invalide : {v!r} (attendu HH:MM)")
    return int(m[1]) * 60 + int(m[2])


def _load_condition(c: Any) -> dict[str, Any]:
    if not isinstance(c, dict):
        raise ValueError("condition : objet attendu")
    if "between" in c:
        b = c["between"]
        if not isinstance(b, (list, tuple)) or len(b) != 2:
            raise ValueError("between : deux heures attendues, ex. [\"09:00\", \"21:30\"]")
        start, end = _hhmm(b[0]), _hhmm(b[1])
        if start == end:
            raise ValueError("between : début et fin identiques")
        return {"between": [start, end]}
    if "room_lights_off" in c:
        return {"room_lights_off": str(c["room_lights_off"]).strip()}
    if "device" in c and "key" in c and ("below" in c or "above" in c):
        out = {"device": str(c["device"]), "key": str(c["key"])}
        for k in ("below", "above"):
            if k in c:
                out[k] = float(c[k])
        return out
    raise ValueError(f"condition inconnue : {sorted(c)}")


def _load_do(do: Any) -> dict[str, Any]:
    if not isinstance(do, dict) or len(do) != 1:
        raise ValueError("do : une seule action (room_off, scene ou scene_by_sun)")
    if "room_off" in do:
        return {"room_off": str(do["room_off"]).strip()}
    if "scene" in do:
        return {"scene": str(do["scene"])}
    if "scene_by_sun" in do and isinstance(do["scene_by_sun"], dict):
        s = do["scene_by_sun"]
        return {"scene_by_sun": {"day": str(s["day"]), "night": str(s["night"])}}
    raise ValueError("do : room_off, scene ou scene_by_sun attendu")


def load_automations(raw: Any) -> dict[str, Automation]:
    """Lit la liste ; une entrée mal formée est ignorée (avec un message), jamais devinée."""
    out: dict[str, Automation] = {}
    for a in raw or []:
        try:
            when = a["when"]
            aid = str(a["id"])
            if not AUTO_ID.match(aid) or not isinstance(when, dict):
                raise ValueError("id ou when invalide")
            conds = a.get("only_if") or []
            if "room_off" in a["do"] and _duration(when, "for") < MIN_OFF_S:
                raise ValueError(f"room_off : attendre au moins {MIN_OFF_S} s (for_s / for_min)")
            out[aid] = Automation(
                aid, str(a.get("name") or aid).strip()[:60], str(when["device"]), str(when["key"]), when["is"],
                _duration(when, "for"), _duration(when, "after_other"),
                [_load_condition(c) for c in (conds if isinstance(conds, list) else [conds])],
                _load_do(a["do"]), bool(a.get("enabled", True)))
        except (KeyError, TypeError, ValueError) as e:
            log.warning("automatisme ignoré (%s) : %r", e, a)
    return out


def is_night(now: datetime, location: dict[str, float] | None) -> bool:
    """Après le coucher du soleil ou avant son lever (astral). Sans position : 19 h – 7 h."""
    if location:
        try:
            obs = LocationInfo(latitude=location["lat"], longitude=location["lon"]).observer
            # fuseau solaire local (≈ longitude / 15 h) : lever et coucher du même jour local, partout
            tz = timezone(timedelta(minutes=round(location["lon"] * 4)))
            local = now.astimezone(tz)
            s = sun(obs, date=local.date(), tzinfo=tz)
            return not (s["sunrise"] <= local <= s["sunset"])
        except ValueError:  # pas de lever ou de coucher ce jour-là (grand nord)
            pass
    h = now.astimezone().hour
    return h >= 19 or h < 7


class AutomationEngine:
    def __init__(self, hub: Hub, automations: dict[str, Automation], *,
                 location: dict[str, float] | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                 tz: tzinfo | None = None):
        self.hub = hub
        self.automations = automations
        self.location = location
        self._clock, self._now = clock, now
        self.tz = tz  # fuseau de la maison (`timezone:` du maison.yaml) ; None : celui du système
        self._timers: dict[str, asyncio.Task] = {}
        self._acting: dict[str, asyncio.Task] = {}  # actions en cours (protégées d'un retour, pas de l'arrêt)
        self._fired: set[str] = set()  # déjà déclenché pendant ce passage dans l'état
        self._other_since: dict[str, float] = {}  # depuis quand le point est dans un AUTRE état (en ligne)

    def _point(self, device_id: str, key: str) -> Any:
        dev = self.hub.devices.get(device_id)
        if dev is None or not dev.online or key not in dev.points:
            return None  # absent ou hors ligne : on ne décide rien sur une valeur périmée
        return dev.points[key].value

    def _state(self, a: Automation) -> bool | None:
        """True : dans l'état voulu ; False : dans un autre ; None : inconnu (hors ligne)."""
        v = self._point(a.device, a.key)
        return None if v is None else v == a.value

    def _conditions_ok(self, a: Automation) -> tuple[bool, str]:
        for c in a.only_if:
            if "between" in c:
                start, end = c["between"]
                t = self._now().astimezone(self.tz)  # heure de la maison, changement d'heure compris
                m = t.hour * 60 + t.minute
                ok = start <= m < end if start < end else (m >= start or m < end)
                if not ok:
                    return False, f"hors des heures ({start // 60}:{start % 60:02d}–{end // 60}:{end % 60:02d})"
            elif "room_lights_off" in c:
                lights = room_off(self.hub, c["room_lights_off"], lights_only=True)
                if lights is None:
                    return False, f"aucune lumière dans {c['room_lights_off']}"
                # une lampe hors ligne (coupée à l'interrupteur) garde son dernier état « allumée » :
                # elle n'éclaire pas, elle ne doit pas bloquer l'arrivée
                lit = [x for x in lights.actions
                       if (d := self.hub.devices.get(x["device"])) is not None and d.online]
                if lit:
                    return False, "une lumière est déjà allumée"
            else:
                v = self._point(c["device"], c["key"])
                if not isinstance(v, (int, float)) or isinstance(v, bool):
                    return False, f"{c['key']} inconnu"
                if "below" in c and not v < c["below"]:
                    return False, f"{c['key']} = {v} (pas sous {c['below']:g})"
                if "above" in c and not v > c["above"]:
                    return False, f"{c['key']} = {v} (pas au-dessus de {c['above']:g})"
        return True, ""

    def evaluate(self, a: Automation) -> None:
        if not a.enabled:
            return
        st = self._state(a)
        if st:
            if a.id in self._timers or a.id in self._fired or a.id in self._acting:
                return
            since = self._other_since.pop(a.id, None)
            if a.after_other_s and (since is None or self._clock() - since < a.after_other_s):
                self._fired.add(a.id)  # pas une vraie arrivée : on attend le prochain passage
                return
            self._timers[a.id] = asyncio.create_task(self._wait_then_act(a), name=f"auto:{a.id}")
            return
        # autre état, ou inconnu : on désarme
        self._fired.discard(a.id)
        t = self._timers.pop(a.id, None)
        if t:
            t.cancel()
        if st is False:
            self._other_since.setdefault(a.id, self._clock())
        else:
            self._other_since.pop(a.id, None)  # hors ligne : on ne sait plus depuis quand

    async def _wait_then_act(self, a: Automation) -> None:
        try:
            if a.for_s:
                await asyncio.sleep(a.for_s)
            if not self._state(a):
                return
            self._fired.add(a.id)
            # une fois lancée, l'action va au bout (pas d'ambiance coupée en deux si on revient pile à ce moment)
            act = self._acting[a.id] = asyncio.ensure_future(self._act_logged(a))
            act.add_done_callback(lambda _t, i=a.id: self._acting.pop(i, None))
            await asyncio.shield(act)
        finally:
            if self._timers.get(a.id) is asyncio.current_task():
                self._timers.pop(a.id, None)

    def _scene(self, a: Automation):
        do = a.do
        if "room_off" in do:
            return room_off(self.hub, do["room_off"], lights_only=True)
        if "scene" in do:
            return self.hub.scenes.get(do["scene"])
        pick = do["scene_by_sun"]["night" if is_night(self._now(), self.location) else "day"]
        return self.hub.scenes.get(pick)

    async def _act_logged(self, a: Automation) -> None:
        try:
            await self._act(a)
        except Exception as e:  # noqa: BLE001 — un automatisme qui plante ne fait pas tomber les autres
            log.exception("automatisme %s", a.id)
            self.hub.journal.write("automatisme", id=a.id, actor=f"automatisme:{a.id}", origin=Origin.AUTOMATION.value,
                                   resultat=f"erreur : {type(e).__name__}"[:120])

    def _outside(self, a: Automation, scene) -> list[str]:
        """Appareils de l'action hors de la pièce du capteur, ou dans une pièce protégée : refusés."""
        sensor = self.hub.devices.get(a.device)
        home = (sensor.effective_room or "").strip().lower() if sensor else ""
        bad = []
        for act in scene.actions:
            d = self.hub.devices.get(act["device"])
            room = (d.effective_room or "") if d else ""
            if d and (not home or room.strip().lower() != home or self.hub.guard.is_protected(room)):
                bad.append(d.display_name)
        return bad

    async def _act(self, a: Automation) -> None:
        actor, origin = f"automatisme:{a.id}", Origin.AUTOMATION.value
        ok, why = self._conditions_ok(a)
        if not ok:
            self.hub.journal.write("automatisme", id=a.id, actor=actor, origin=origin, resultat=f"pas lancé : {why}")
            return
        scene = self._scene(a)
        if scene is None:
            self.hub.journal.write("automatisme", id=a.id, actor=actor, origin=origin, resultat="ambiance ou pièce introuvable")
            return
        bad = self._outside(a, scene)
        if bad:  # un automatisme n'agit que dans la pièce de son capteur, jamais dans une pièce protégée
            self.hub.journal.write("automatisme", id=a.id, actor=actor, origin=origin,
                                   resultat=f"refusé : hors de la pièce du capteur ({', '.join(bad)[:120]})")
            return
        if not scene.actions:
            self.hub.journal.write("automatisme", id=a.id, actor=actor, origin=origin, resultat="rien à faire")
            return
        r = await run_scene(self.hub, scene, origin=Origin.AUTOMATION, actor=actor)
        status = "retenu par la garde" if r["held"] and r["status"] == "done" and not r["errors"] else r["status"]
        self.hub.journal.write("automatisme", id=a.id, actor=actor, origin=origin, resultat=status,
                               ambiance=scene.id, appareils=len(scene.actions), retenus=len(r["held"]),
                               erreurs=len(r["errors"]))
        log.info("automatisme %s : %s (%s)", a.id, status, scene.id)
        self.hub.publish({"type": "automation", "id": a.id, "status": status, "scene": scene.id})

    async def run(self) -> None:
        events = self.hub.subscribe()
        nxt = asyncio.ensure_future(events.__anext__())  # abonné AVANT de lire l'état présent
        await asyncio.sleep(0)
        for a in self.automations.values():
            self.evaluate(a)
        try:
            while True:
                done, _ = await asyncio.wait({nxt}, timeout=RECHECK_S)
                if not done:  # rien depuis 30 s : on relit tout (un événement perdu ne laisse pas un état faux)
                    for a in self.automations.values():
                        self.evaluate(a)
                    continue
                ev = nxt.result()
                nxt = asyncio.ensure_future(events.__anext__())
                dev_id = ev.get("device_id") or (ev.get("device") or {}).get("id")
                for a in self.automations.values():
                    if a.device == dev_id:
                        self.evaluate(a)
        finally:
            nxt.cancel()
            tasks = [*self._timers.values(), *self._acting.values()]
            for t in tasks:  # arrêt de la maison : tout s'arrête, et on attend que ce soit fait
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self._timers.clear()
            self._acting.clear()
            await events.aclose()
