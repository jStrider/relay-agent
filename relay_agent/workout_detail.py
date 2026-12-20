"""Detail of one completed workout: per planned step, per km and per minute, with pace and heart rate.

Pace comes from the GPS route the app sends (one point every 5 s), scaled to the watch's total distance. Planned
steps are replayed on that timeline the way the watch advances them: a step ends when its duration (active time,
pauses excluded) or its distance is reached. Heart rate comes from the per-minute buckets the app sends."""

import math
from datetime import datetime

MIN_ROUTE_POINTS = 10  # imports such as Strava write a 2-point route: no usable track
MIN_PACE_DISTANCE_M = 50
PAUSE_STARTS = {"pause", "mouvementPause"}
PAUSE_ENDS = {"reprise", "mouvementReprise"}


def _parse(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%d %H:%M:%S %z")


def _ts(text: str) -> float:
    return _parse(text).timestamp()


def _haversine_m(a, b) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 2 * 6371000 * math.asin(math.sqrt(h))




def _pace(seconds: float, metres: float) -> str | None:
    if metres < MIN_PACE_DISTANCE_M or seconds <= 0:
        return None
    s = round(seconds / metres * 1000)
    return f"{s // 60}:{s % 60:02d}"


def _speed(seconds: float, metres: float) -> float | None:
    if metres < MIN_PACE_DISTANCE_M or seconds <= 0:
        return None
    return round(metres / seconds * 3.6, 1)


class _Timeline:
    """One sample per elapsed second: cumulative active time and cumulative distance."""

    def __init__(self, workout: dict):
        self.start = _ts(workout["start"])
        self.tz = _parse(workout["start"]).tzinfo
        n = max(1, int(_ts(workout["end"]) - self.start) + 1)
        self.n = n

        paused = [False] * n
        since = None
        for e in sorted(workout.get("events") or [], key=lambda e: e["start"]):
            t = int(_ts(e["start"]) - self.start)
            if e["type"] in PAUSE_STARTS and since is None:
                since = t
            elif e["type"] in PAUSE_ENDS and since is not None:
                for i in range(max(0, since), min(n, t)):
                    paused[i] = True
                since = None
        if since is not None:
            for i in range(max(0, since), n):
                paused[i] = True
        self.active = [0] * n
        for i in range(1, n):
            self.active[i] = self.active[i - 1] + (0 if paused[i - 1] else 1)

        route = workout.get("route") or []
        self.has_route = len(route) >= MIN_ROUTE_POINTS
        self.dist = [0.0] * n
        if not self.has_route:
            return
        points = [(p[3] - self.start, 0.0) for p in route[:1]]
        for a, b in zip(route, route[1:]):
            points.append((b[3] - self.start, points[-1][1] + _haversine_m(a, b)))
        raw, k = [0.0] * n, 0
        for i in range(n):
            while k + 1 < len(points) and points[k + 1][0] <= i:
                k += 1
            t0, d0 = points[k]
            if k + 1 < len(points) and i > t0:
                t1, d1 = points[k + 1]
                raw[i] = d0 + (d1 - d0) * (i - t0) / (t1 - t0)
            else:
                raw[i] = d0 if i >= t0 else 0.0
        for i in range(1, n):  # GPS drift while paused is not distance
            self.dist[i] = self.dist[i - 1] + (0.0 if paused[i - 1] else raw[i] - raw[i - 1])
        total = (workout.get("distance") or {}).get("qty")
        scale = total * 1000 / self.dist[-1] if total and self.dist[-1] else 1.0
        if 0.8 <= scale <= 1.25:  # beyond, the watch total disagrees too much: keep the raw GPS distance
            self.dist = [d * scale for d in self.dist]

    def stats(self, i: int, j: int, heart_rate: list) -> dict:
        seconds, metres = self.active[j] - self.active[i], self.dist[j] - self.dist[i]
        out = {"start": datetime.fromtimestamp(self.start + i, self.tz).strftime("%H:%M:%S"), "duration_s": seconds}
        if self.has_route:
            out["distance_m"] = round(metres)
            out["pace_min_km"] = _pace(seconds, metres)
        out.update(_heart_rate(heart_rate, self.start + i, self.start + j))
        return out


def _heart_rate(buckets: list, t0: float, t1: float) -> dict:
    total = weight = 0.0
    peak = None
    for b in buckets:
        b0 = _ts(b["date"])
        overlap = min(b0 + 60, t1) - max(b0, t0)
        if overlap <= 0:
            continue
        total += b["Avg"] * overlap
        weight += overlap
        peak = max(peak or 0, b["Max"])
    return {"hr_avg": round(total / weight), "hr_max": round(peak)} if weight else {}


def _planned_steps(plan: dict) -> list[dict]:
    steps = []
    if plan.get("echauffement"):
        steps.append({"type": "warmup", **plan["echauffement"]})
    for block in plan.get("blocs") or []:
        for rep in range(block.get("repetitions", 1)):
            for s in block.get("etapes") or []:
                steps.append({**s, "type": {"effort": "effort", "recup": "recovery"}.get(s["type"], s["type"]),
                              "repetition": f"{rep + 1}/{block.get('repetitions', 1)}"})
    if plan.get("retour_calme"):
        steps.append({"type": "cooldown", **plan["retour_calme"]})
    return [s for s in steps if s.get("duree_s") or s.get("distance_m")]


def _target(step: dict) -> dict:
    out = {"goal": f"{step['distance_m']} m" if step.get("distance_m") else f"{step['duree_s']} s"}
    if step.get("allure"):
        out["target_pace_min_km"] = f"{_pace(step['allure']['min_s_km'], 1000)}-{_pace(step['allure']['max_s_km'], 1000)}"
    if step.get("fc"):
        out["target_hr"] = f"{step['fc']['min']}-{step['fc']['max']}"
    return out


def _replay(tl: _Timeline, plan: dict, heart_rate: list) -> tuple[list[dict], int]:
    steps = _planned_steps(plan)
    out, i = [], 0
    for k, step in enumerate(steps):
        if i >= tl.n - 1:
            return out, len(steps) - k
        j = i + 1
        while j < tl.n - 1 and not (
            (step.get("duree_s") and tl.active[j] - tl.active[i] >= step["duree_s"])
            or (step.get("distance_m") and tl.dist[j] - tl.dist[i] >= step["distance_m"])
        ):
            j += 1
        # the watch ends the workout as the last step completes: allow for the rounding of a second-based timeline
        done = (bool(step.get("duree_s")) and tl.active[j] - tl.active[i] >= step["duree_s"] - 3) or (
            bool(step.get("distance_m")) and tl.dist[j] - tl.dist[i] >= step["distance_m"] * 0.98)
        row = {"type": step["type"]}
        if "repetition" in step:
            row["repetition"] = step["repetition"]
        row.update(_target(step))
        row.update(tl.stats(i, j, heart_rate))
        row["completed"] = done
        out.append(row)
        i = j
    return out, 0


def _splits(tl: _Timeline, heart_rate: list) -> list[dict]:
    out, i, km = [], 0, 1
    for j in range(tl.n):
        if tl.dist[j] >= km * 1000:
            out.append({"km": km, **tl.stats(i, j, heart_rate)})
            i, km = j, km + 1
    if tl.dist[-1] - tl.dist[i] >= 100:
        out.append({"km": round(tl.dist[-1] / 1000, 2), **tl.stats(i, tl.n - 1, heart_rate)})
    return out


def _minutes(tl: _Timeline, heart_rate: list) -> list[dict]:
    out = []
    for i in range(0, tl.n - 1, 60):
        j = min(i + 60, tl.n - 1)
        row = {"minute": i // 60 + 1, **tl.stats(i, j, heart_rate)}
        del row["start"]
        if tl.has_route:
            row["cumulative_km"] = round(tl.dist[j] / 1000, 2)
        elif "hr_avg" not in row:
            continue
        out.append(row)
    return out


def detail(workout: dict, plan: dict | None) -> dict:
    """Everything the workout file holds about how the session went, ready to read."""
    heart_rate = workout.get("heartRateData") or []
    distance_km = (workout.get("distance") or {}).get("qty")
    out = {
        "id": workout.get("id"), "name": workout.get("name"), "start": workout.get("start"), "end": workout.get("end"),
        "source": (workout.get("source") or {}).get("name"), "duration_s": round(workout.get("duration") or 0),
        "distance_km": round(distance_km, 2) if distance_km else None,
        "hr_avg": round(workout["avgHeartRate"]["qty"]) if workout.get("avgHeartRate") else None,
        "hr_max": round(workout["maxHeartRate"]["qty"]) if workout.get("maxHeartRate") else None,
        "active_energy_kcal": round(workout["activeEnergyBurned"]["qty"] / 4.184) if workout.get("activeEnergyBurned") else None,
        "planned_session": workout.get("prevu_nom"),
        "notes": [],
    }
    if not workout.get("start") or not workout.get("end"):
        return out
    tl = _Timeline(workout)
    if tl.has_route:
        out["pace_avg_min_km"] = _pace(tl.active[-1], tl.dist[-1])
        out["notes"].append("Allures calculées depuis le tracé GPS (un point toutes les 5 s) : à ±5 s/km près sur une fraction courte.")
    else:
        out["notes"].append(f"Pas de tracé GPS dans cette séance (source : {out['source']}) : ni allure par fraction ni par km, seulement la fréquence cardiaque.")
    if plan:
        if tl.has_route or not any(s.get("distance_m") for s in _planned_steps(plan)):
            out["steps"], skipped = _replay(tl, plan, heart_rate)
            out["notes"].append("Étapes : le plan rejoué comme la montre l'enchaîne (durée hors pauses ou distance atteinte). Si une étape a été passée à la main, le découpage glisse : vérifier avec les minutes.")
            if skipped:
                out["notes"].append(f"{skipped} étape(s) du plan non commencée(s) : séance arrêtée avant.")
        else:
            out["notes"].append("Le plan a des étapes en distance mais la séance n'a pas de tracé GPS : pas de découpage par étape.")
    elif workout.get("prevu_id"):
        out["notes"].append("Séance prévue appariée mais son plan n'est plus disponible : pas de découpage par étape.")
    if tl.has_route:
        out["splits_km"] = _splits(tl, heart_rate)
    out["minutes"] = _minutes(tl, heart_rate)
    return out
