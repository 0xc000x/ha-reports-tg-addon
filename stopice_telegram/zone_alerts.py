"""Уведомления о приближении к зонам Home Assistant (zone.*), как о приближении к репортам.

Работает в отдельном потоке со своим файлом состояния: обращается только к Home Assistant, поэтому
проверяет положение чаще, чем опрашиваются источники репортов, и не пропускает быстрый проезд мимо.
"""
import json
import threading
import time

import geo_alerts

CHECK_SECONDS = 20
DEFAULT_LEVELS = (1.0, 3.0)
REARM = 1.2  # уровень снова взводится, когда человек отъехал на 20% дальше его границы (защита от дрожания GPS)
MAX_ACCURACY_METERS = 1600  # более грубым координатам не верим
METERS_PER_MILE = 1609.344
COOLDOWN_SECONDS = 30 * 60  # зоны одной группы: тот же уровень не чаще раза в 30 минут


def get_place(entity_id):
    """(широта, долгота, имя, радиус в милях) сущности или None, если координат нет или они слишком грубые."""
    s = geo_alerts._request("GET", f"/states/{entity_id}") or {}
    a = s.get("attributes", {})
    try:
        if float(a.get("gps_accuracy") or 0) > MAX_ACCURACY_METERS:
            return None
        return (float(a["latitude"]), float(a["longitude"]), a.get("friendly_name") or entity_id,
                float(a.get("radius") or 0) / METERS_PER_MILE)
    except (KeyError, TypeError, ValueError):
        return None


def next_level(previous, miles, levels):
    """(новый уровень, надо ли уведомить). Уровень — граница в милях, 0 — далеко, None — ещё не знаем."""
    current = next((lv for lv in sorted(levels) if miles <= lv), 0)
    if previous is None:
        return current, False  # первая проверка: человек уже может быть в зоне (например, дома)
    if current and (not previous or current < previous):
        return current, True
    # отъезжает: уровень отпускаем с запасом, в том числе при переходе с 1 мили на 3
    return next((lv for lv in sorted(levels) if lv >= previous and previous and miles <= lv * REARM), 0), False


class ZoneAlerts:
    def __init__(self, cfg, state_file, log):
        self.phones = [p for p in cfg.get("geo_alerts") or [] if p.get("person") and p.get("notify")]
        self.zones = [z for z in cfg.get("zone_alerts") or [] if z.get("zone")]
        self.spoken_text = cfg.get("alarm_tts_text") or geo_alerts.SPOKEN_TEXT
        self.state_file, self.log = state_file, log
        self.platforms = None
        self.errors = {}
        try:
            self.state = json.loads(state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.state = {}

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        while True:
            try:
                self.check()
            except Exception as e:
                self._error("check", f"Зоны: ошибка: {e}")
            time.sleep(CHECK_SECONDS)

    def _error(self, key, message):
        """Одну и ту же ошибку пишем в журнал не чаще раза в час."""
        if time.time() - self.errors.get(key, 0) > 3600:
            self.errors[key] = time.time()
            self.log(message)

    def _place(self, entity_id, cache):
        if entity_id not in cache:
            try:
                cache[entity_id] = get_place(entity_id)
            except Exception as e:
                cache[entity_id] = None
                self._error(entity_id, f"Зоны: не удалось получить {entity_id}: {e}")
        return cache[entity_id]

    def check(self):
        if self.platforms is None:
            try:
                self.platforms = geo_alerts.detect_platforms()
            except Exception as e:
                self._error("platforms", f"Зоны: не удалось определить, где iPhone, а где Android: {e}")
        cache, before = {}, json.dumps(self.state)
        # зоны одной группы (поле group, иначе одинаковое название) — одно уведомление на телефон и уровень
        groups = {}
        for z in self.zones:
            zone = self._place(z["zone"], cache)
            if not zone:
                continue
            levels = (float(z["radius_miles"]),) if z.get("radius_miles") else DEFAULT_LEVELS
            for n, p in enumerate(self.phones):
                if z.get("person") and z["person"] != p["person"]:
                    continue
                who = self._place(p["person"], cache)
                if not who:
                    continue
                # до края зоны, а не до центра
                miles = max(0.0, geo_alerts.miles_between(who[0], who[1], zone[0], zone[1]) - zone[3])
                # координаты и границы в ключе: зону передвинули или перенастроили — начинаем заново
                key = f"{p['person']}|{p['notify']}|{z['zone']}|{zone[0]:.5f},{zone[1]:.5f}|{levels}"
                level, alert = next_level(self.state.get(key), miles, levels)
                if alert:
                    label = str(z.get("group") or zone[2]).strip()
                    groups.setdefault((n, label.casefold(), level), []).append((miles, z, zone, key, who, label))
                else:
                    self.state[key] = level

        cooldown = self.state.setdefault("_cooldown", {})
        now = time.time()
        for (n, name, level), hits in groups.items():
            p = self.phones[n]
            hits.sort(key=lambda h: h[0])
            miles, z, zone, _, who, label = hits[0]
            # эти же места на этом или более близком уровне недавно уже были — не повторяем
            ckey = f"{p['person']}|{p['notify']}|{name}"
            recent = cooldown.get(ckey, {})
            if not any(float(lv) <= level and now - ts < COOLDOWN_SECONDS for lv, ts in recent.items()):
                try:
                    self._send(p, z, zone, hits, level, label)
                except Exception as e:
                    self._error(f"send|{ckey}", f"Зоны: не удалось отправить {p['notify']}: {e}")
                    continue  # уровни не запоминаем — повторим на следующей проверке
                recent[str(level)] = now
                cooldown[ckey] = recent
                ids = ", ".join(h[1]["zone"] for h in hits)
                self.log(f"Зона «{label}»: уведомление {who[2]} ({miles:.1f} mi; {ids})")
            for _, _, _, key, _, _ in hits:
                self.state[key] = level
        for ckey in list(cooldown):  # старые отметки не копим
            cooldown[ckey] = {lv: ts for lv, ts in cooldown[ckey].items() if now - ts < COOLDOWN_SECONDS}
            if not cooldown[ckey]:
                del cooldown[ckey]
        if json.dumps(self.state) != before:
            tmp = self.state_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.state), encoding="utf-8")
            tmp.replace(self.state_file)

    def _send(self, p, z, zone, hits, level, label):
        """hits — подъезды к зонам одной группы, ближайшая первой."""
        unit = "мили" if level == 1 else "миль"
        count = f" ({len(hits)} шт.)" if len(hits) > 1 else ""
        title = f"{'ВНИМАНИЕ! ' if level <= 1 else ''}{label}{count} в радиусе {level:g} {unit}"
        if any(h[2][2].strip().casefold() != label.casefold() for h in hits):  # у мест свои названия — перечисляем
            message = "\n".join(f"{h[2][2]} — {h[0]:.1f} mi" for h in hits)
        else:
            message = ", ".join(f"{h[0]:.1f}" for h in hits) + " mi от вас"
        link = f"https://maps.google.com/?q={zone[0]},{zone[1]}"
        data = {"tag": f"ice_zone_{z['zone']}", "ttl": 0, "priority": "high", "channel": "ICE Monitor",
                "importance": "high", "clickAction": link, "url": link,
                "actions": [{"action": "URI", "title": "Ближайшая", "uri": link}],
                "push": {"interruption-level": "time-sensitive"}}
        loud = level <= 1 and p.get("critical", True) is not False and z.get("critical", True) is not False
        if loud:
            data["push"] = {"interruption-level": "critical",
                            "sound": {"name": "default", "critical": 1, "volume": 1.0}}
        geo_alerts.notify(p["notify"], title, message, data)
        platform = p.get("platform") or (self.platforms or {}).get(p["notify"].removeprefix("notify."), "android")
        if loud and platform == "android":
            try:
                geo_alerts.notify(p["notify"], "", "TTS", {"tts_text": self.spoken_text, "ttl": 0,
                                  "priority": "high", "media_stream": "alarm_stream_max"})
            except Exception as e:
                self._error(f"tts|{p['notify']}", f"Зоны: голосовая тревога не отправилась: {e}")
