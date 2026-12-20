import json
from datetime import datetime, timedelta

from relay_agent import client, mcp_serveur, sync
from relay_agent.workout_detail import detail
from tests.faux_relais import FauxRelais
from tests.test_mcp import IDENTITE, appeler

DEBUT = datetime.fromisoformat("2026-12-19T12:00:00+01:00")
DEG_PAR_M = 1 / 111195  # le long d'un méridien


def heure(s: float) -> str:
    return (DEBUT + timedelta(seconds=s)).strftime("%Y-%m-%d %H:%M:%S %z")


def seance(phases, pauses=(), fc=150, derive_m_s=0.0):
    """phases : (secondes, allure s/km). Une course en ligne droite vers le nord, un point GPS toutes les 5 s ;
    pendant une pause (début, fin), le GPS dérive de derive_m_s."""
    vitesses = [1000 / allure for duree, allure in phases for _ in range(duree)]
    total = len(vitesses)
    en_pause = lambda t: any(a <= t < b for a, b in pauses)
    d = derive = 0.0
    route = []
    for t in range(total + 1):
        if t % 5 == 0 or t == total:
            route.append([45 + (d + derive) * DEG_PAR_M, 3.0, 0, DEBUT.timestamp() + t])
        if t < total:
            if en_pause(t):
                derive += derive_m_s
            else:
                d += vitesses[t]
    evenements = []
    for a, b in pauses:
        evenements += [{"type": "pause", "start": heure(a), "end": heure(a)}, {"type": "reprise", "start": heure(b), "end": heure(b)}]
    return {
        "id": "W1", "name": "Course", "start": heure(0), "end": heure(total), "duration": total,
        "source": {"name": "Apple Watch"}, "distance": {"qty": d / 1000, "units": "km"},
        "avgHeartRate": {"qty": fc}, "maxHeartRate": {"qty": fc + 10},
        "heartRateData": [{"date": heure(m * 60), "Avg": fc, "Min": fc, "Max": fc + 10} for m in range(total // 60 + 1)],
        "events": evenements, "route": route,
    }


PLAN = {"id": "2026-12-19-frac", "nom": "Frac 2 × 1000 m", "date": "2026-12-19T12:00:00+01:00",
        "echauffement": {"duree_s": 300},
        "blocs": [{"repetitions": 2, "etapes": [{"type": "effort", "distance_m": 1000, "allure": {"min_s_km": 240, "max_s_km": 250}},
                                                 {"type": "recup", "duree_s": 120}]}],
        "retour_calme": {"duree_s": 300}}
# échauffement 300 s à 6:00, 1000 m à 4:00 (240 s), récup 120 s à 7:00, 1000 m à 4:30 (270 s), récup, retour au calme
FAITE = [(300, 360), (240, 240), (120, 420), (270, 270), (120, 420), (300, 360)]


def secondes(allure: str) -> int:
    m, s = allure.split(":")
    return int(m) * 60 + int(s)


def test_chaque_etape_du_plan_a_son_allure_et_sa_cible():
    d = detail(seance(FAITE), PLAN)
    types = [(e["type"], e.get("repetition")) for e in d["steps"]]
    assert types == [("warmup", None), ("effort", "1/2"), ("recovery", "1/2"), ("effort", "2/2"), ("recovery", "2/2"), ("cooldown", None)]
    effort1, effort2 = d["steps"][1], d["steps"][3]
    assert abs(secondes(effort1["pace_min_km"]) - 240) <= 2 and abs(secondes(effort2["pace_min_km"]) - 270) <= 2
    assert effort1["target_pace_min_km"] == "4:00-4:10" and effort1["goal"] == "1000 m"
    assert abs(effort1["duration_s"] - 240) <= 2 and effort1["start"] == "12:05:00"
    assert all(e["completed"] for e in d["steps"]) and d["steps"][0]["hr_avg"] == 150


def test_seance_arretee_avant_la_fin():
    d = detail(seance(FAITE[:3]), PLAN)  # arrêtée après la première récup
    assert [e["completed"] for e in d["steps"]][:2] == [True, True]
    assert any("non commencée" in n for n in d["notes"])


def test_pause_exclue_du_temps_et_de_la_distance():
    # échauffement de 300 s actives coupé par 60 s de pause où le GPS dérive de 2 m/s
    w = seance([(150, 360), (60, 360), (150, 360)] + FAITE[1:], pauses=[(150, 210)], derive_m_s=2.0)
    d = detail(w, PLAN)
    echauffement = d["steps"][0]
    assert echauffement["duration_s"] == 300
    assert abs(echauffement["distance_m"] - 833) <= 10  # 300 s à 6:00, sans les 120 m de dérive


def test_kilometres_et_minutes():
    d = detail(seance(FAITE), None)
    assert [k["km"] for k in d["splits_km"]] == [1, 2, 3, 4, 4.24]  # 4238 m
    assert d["minutes"][0]["minute"] == 1 and "cumulative_km" in d["minutes"][0]
    assert "steps" not in d and d["hr_max"] == 160


def test_sans_trace_gps():
    w = seance(FAITE)
    w["route"] = w["route"][:2]  # ce qu'écrit une séance importée de Strava
    d = detail(w, PLAN)
    assert "splits_km" not in d and "steps" not in d
    assert any("Pas de tracé GPS" in n for n in d["notes"])
    assert all("pace_min_km" not in m and "hr_avg" in m for m in d["minutes"])


def test_outil_mcp_retrouve_le_plan_purge(tmp_path):
    f = FauxRelais()
    try:
        r = client.Relais(f.url, IDENTITE)
        r.deposer("prevu.json", json.dumps({"seances": [PLAN]}).encode())
        r.deposer("seances/2026-12-19-W1.json", json.dumps(seance(FAITE)).encode())
        sync.synchroniser(r, tmp_path, journal=lambda m: None)
        r.deposer("prevu.json", json.dumps({"seances": []}).encode())  # plan purgé après la séance
        s = mcp_serveur.creer(r, tmp_path)
        d = json.loads(appeler(s, "workout_detail", id="W1"))
        assert len(d["steps"]) == 6 and d["planned_session"] == "Frac 2 × 1000 m"
        assert appeler(s, "workout_detail", id="W2") == "aucune séance W2"
        assert "refusé" in appeler(s, "workout_detail", id="../etat")
    finally:
        f.arreter()
