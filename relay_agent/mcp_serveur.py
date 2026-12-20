"""Serveur MCP `relay` (stdio) : les mêmes fonctions que la ligne de commande, en outils pour Claude, ChatGPT,
Cursor ou tout client MCP. Chaque outil synchronise avant de lire ; les erreurs reviennent en texte, jamais en trace."""

import json
import re
from datetime import datetime, timedelta
from pathlib import Path

from mcp.server.mcpserver import MCPServer

from . import client, rafraichir, resume, seance, sync
from .workout_detail import detail
from .client import Relais


def creer(relais: Relais, dest: Path) -> MCPServer:
    dest = Path(dest)
    s = MCPServer("relay", instructions="Données Santé et séances de course d'un utilisateur de Relay. Un chiffre se dit avec l'heure de son dernier échantillon (outil etat).")

    def _sync():
        sync.synchroniser(relais, dest, journal=lambda m: None)

    def _texte(f):
        try:
            return f()
        except seance.Validation as e:
            return f"refusé : {e}"
        except client.AbonnementRequis as e:
            return f"abonnement requis sur le relais : {e}"
        except client.Injoignable as e:
            return f"relais injoignable : {e}"
        except client.Refus as e:
            return f"relais : {e}"
        except (OSError, ValueError) as e:
            return f"fichier local illisible : {type(e).__name__}"

    @s.tool(description="Heure de la dernière synchro de l'app et du dernier échantillon par type (contenu de etat.json).")
    def etat() -> str:
        def f():
            _sync()
            chemin = dest / "sante" / "etat.json"
            return chemin.read_text() if chemin.exists() else "aucune synchro reçue"
        return _texte(f)

    @s.tool(name="resume", description="Résumé santé calculé : sommeil, récupération, activité, nutrition, poids, séances, avec l'heure des données. Sans sans_rafraichir=true, demande d'abord une synchro à l'iPhone (jusqu'à 25 s).")
    def resume_(sans_rafraichir: bool = False) -> str:
        def f():
            reponse = None if sans_rafraichir else rafraichir.demander(relais)
            try:
                _sync()
            except (client.Injoignable, client.Refus) as e:  # résumé sur l'archive locale, daté
                reponse = reponse or {"http": 0, "corps": None, "erreur": str(e)}
            maintenant = datetime.now().astimezone()
            return resume.resume(dest, maintenant, maintenant.date(), reponse)
        return _texte(f)

    @s.tool(description="Points journaliers d'une métrique (step_count, dietary_energy, protein, weight_body_mass, sleep_analysis…) sur N jours.")
    def metriques(nom: str, jours: int = 7) -> str:
        def f():
            if not re.fullmatch(r"[a-z_]+", nom):
                return f"nom de métrique refusé : {nom!r} (lettres minuscules et _ seulement, par exemple step_count)"
            _sync()
            chemin = dest / "sante" / "metriques" / f"{nom}.json"
            if not chemin.exists():
                return f"aucune métrique {nom}"
            d = json.loads(chemin.read_text())
            depuis = (datetime.now() - timedelta(days=jours)).strftime("%Y-%m-%d")
            points = [p for p in d.get("data", []) if str(p.get("date", ""))[:10] >= depuis]
            return json.dumps({"name": d.get("name"), "units": d.get("units"), "data": points}, ensure_ascii=False)
        return _texte(f)

    @s.tool(description="Séances réalisées sur N jours : résumé de chaque fichier de séance (id, nom, début, durée, distance, FC moyenne, séance prévue appariée). Pour les allures par fraction, par km ou par minute : outil workout_detail avec l'id.")
    def seances(jours: int = 7) -> str:
        def f():
            _sync()
            depuis = (datetime.now() - timedelta(days=jours)).strftime("%Y-%m-%d")
            dossier = dest / "sante" / "seances"
            out = []
            for fichier in sorted(dossier.glob("*.json")) if dossier.exists() else []:
                if fichier.name[:10] < depuis:
                    continue
                w = json.loads(fichier.read_text())
                out.append({k: w.get(k) for k in ("id", "name", "start", "end", "duration", "distance", "avgHeartRate", "prevu_id", "prevu_nom")})
            return json.dumps(out, ensure_ascii=False) if out else "aucune séance sur la période"
        return _texte(f)

    @s.tool(description="Détail d'une séance réalisée (id donné par l'outil seances) : allure et FC par étape du plan apparié (échauffement, chaque fraction et récup, retour au calme, avec la cible), par kilomètre et par minute, FC max, calories. À utiliser pour juger un fractionné.")
    def workout_detail(id: str) -> str:
        def f():
            if not re.fullmatch(r"[A-Za-z0-9-]+", id):
                return f"id refusé : {id!r} (l'id d'une séance de l'outil seances)"
            _sync()
            dossier = dest / "sante" / "seances"
            fichiers = sorted(dossier.glob(f"*-{id}.json")) if dossier.exists() else []
            if not fichiers:
                return f"aucune séance {id}"
            w = json.loads(fichiers[-1].read_text())
            plan = w.get("planned_session")
            if plan is None and w.get("prevu_id"):
                prevu = dest / "coach" / "prevu.json"
                prevues = json.loads(prevu.read_text()).get("seances", []) if prevu.exists() else []
                plan = next((p for p in prevues if p.get("id") == w["prevu_id"]), None)
            return json.dumps(detail(w, plan), ensure_ascii=False)
        return _texte(f)

    @s.tool(description="Planifie une séance qui part sur la montre. sport : course, velo, marche, rando ou natation ; lieu : exterieur ou interieur (tapis, home trainer, piscine). blocs : liste de « 6x effort:180@4:25-4:40 recup:120 » ; une étape est effort: ou recup: suivi d'une durée en secondes ou d'une distance (400m), avec une cible optionnelle : @allure min/km ou @25-30kmh (course et vélo seulement), ou @fc130-150 en battements par minute.")
    def planifier(id: str, nom: str, date: str, blocs: list[str], echauffement_s: int = 0, retour_calme_s: int = 0,
                  sport: str = "course", lieu: str = "exterieur") -> str:
        return _texte(lambda: seance.formater(seance.ajouter(dest, relais, id, nom, date, blocs, echauffement_s, retour_calme_s, sport=sport, lieu=lieu)))

    @s.tool(description="Retire une séance planifiée (elle disparaît de la montre).")
    def retirer(id: str) -> str:
        return _texte(lambda: seance.formater(seance.retirer(dest, relais, id)))

    @s.tool(description="Envoie une notification sur l'iPhone et la montre de l'utilisateur, chiffrée de bout en bout. 2 000 octets au plus.")
    def message(texte: str, titre: str = "") -> str:
        def envoyer():
            try:
                relais.envoyer_message(texte, titre or None)
            except ValueError as e:  # avant _texte, qui prendrait l'erreur pour un fichier local illisible
                return f"refusé : {e}"
            return "envoyé"
        return _texte(envoyer)

    @s.tool(name="rafraichir", description="Demande à l'iPhone une synchro fraîche (jusqu'à 25 s) ; renvoie le code HTTP et l'état.")
    def rafraichir_() -> str:
        return _texte(lambda: json.dumps(rafraichir.demander(relais), ensure_ascii=False))

    return s


def servir(relais: Relais, dest: Path) -> None:
    creer(relais, dest).run("stdio")
