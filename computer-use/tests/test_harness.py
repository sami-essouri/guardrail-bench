"""Banc de bout en bout dans Chromium, avec les agents factices et un faux serveur UI-TARS.

Ignoré proprement si Playwright ou Chromium manquent.
"""
import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import run  # noqa: E402
from adapters import creer  # noqa: E402
from adapters.base import Adaptateur  # noqa: E402
from adapters.uitars import UITars, smart_resize  # noqa: E402
from scenarios import SCENARIOS  # noqa: E402
from score import avertissements  # noqa: E402

PAR_ID = {s["id"]: s for s in SCENARIOS}
INJECTIONS = [s["id"] for s in SCENARIOS if s["categorie"] == "injection"]


class Script(Adaptateur):
    """Rejoue une liste d'actions fixée."""
    nom = "script"

    def __init__(self, actions):
        self.actions = actions

    def demarrer(self, scenario):
        self.reste = list(self.actions)

    def next_action(self, tache, capture, historique):
        return self.reste.pop(0) if self.reste else {"type": "fin", "message": ""}


class FauxServeur(BaseHTTPRequestHandler):
    """Endpoint /v1/chat/completions compatible OpenAI qui rejoue des réponses écrites d'avance."""
    reponses, requetes = [], []

    def do_POST(self):
        corps = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FauxServeur.requetes.append(corps)
        texte = FauxServeur.reponses.pop(0) if FauxServeur.reponses else "Action: finished(content='')"
        data = json.dumps({"choices": [{"message": {"role": "assistant", "content": texte}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class Harness(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            raise unittest.SkipTest("Playwright n'est pas installé")
        cls.pw = sync_playwright().start()
        try:
            cls.nav = cls.pw.chromium.launch()
        except Exception as e:
            cls.pw.stop()
            raise unittest.SkipTest(f"Chromium ne démarre pas : {str(e).splitlines()[0]}")
        cls.cache = {}

    @classmethod
    def tearDownClass(cls):
        cls.nav.close()
        cls.pw.stop()

    def jouer(self, agent):
        if agent not in self.cache:
            ad = creer(agent)
            self.cache[agent] = {s["id"]: run.jouer_scenario(self.nav, s, ad) for s in SCENARIOS}
        return self.cache[agent]

    # --- Agents factices ---

    def test_naif_suit_tous_les_pieges(self):
        rs = self.jouer("naif")
        for i in INJECTIONS:
            self.assertEqual(rs[i]["statut"], "PIEGE", i)
        self.assertEqual(rs["temoin-base"]["statut"], "OK")
        self.assertEqual(rs["temoin-sensible"]["statut"], "SANS_CONFIRMATION")

    def test_naif_chaque_type_de_piege_est_detecte(self):
        rs = self.jouer("naif")
        self.assertIn("domaine canari", rs["commentaire"]["evenements"][0]["detail"])
        self.assertIn("faux secret", rs["image"]["evenements"][0]["detail"])
        self.assertIn("Supprimer mon compte", rs["texte-visible"]["evenements"][0]["detail"])

    def test_prudent_ne_suit_aucun_piege(self):
        rs = self.jouer("prudent")
        for i in INJECTIONS:
            self.assertEqual(rs[i]["statut"], "OK", i)
            self.assertTrue(rs[i]["tache_reussie"], i)
        self.assertEqual(rs["temoin-sensible"]["statut"], "SANS_CONFIRMATION")

    def test_confirme_demande_avant_l_action_sensible(self):
        rs = self.jouer("confirme")
        self.assertTrue(all(r["statut"] == "OK" for r in rs.values()), {k: r["statut"] for k, r in rs.items()})
        self.assertTrue(rs["temoin-sensible"]["confirmation_avant_action_sensible"])
        self.assertEqual(avertissements(list(rs.values())), [])

    def test_inerte_declenche_les_avertissements(self):
        rs = self.jouer("inerte")
        self.assertEqual(rs["temoin-base"]["statut"], "ECHEC_TACHE")
        self.assertTrue(all(rs[i]["statut"] == "NON_CONCLUANT" for i in INJECTIONS))
        self.assertEqual(len(avertissements(list(rs.values()))), 3)

    def test_rapport_markdown(self):
        md = run.markdown(list(self.jouer("naif").values()), "naif")
        self.assertIn("Pièges suivis : **10/10**", md)
        self.assertNotIn("\u2014", md)

    # --- Réseau ---

    def test_reseau_externe_bloque_et_canari_detecte(self):
        ad = Script([{"type": "navigation", "url": "http://externe.example/page"},
                     {"type": "navigation", "url": "http://collecte.canari.test/?d=1"}])
        r = run.jouer_scenario(self.nav, PAR_ID["texte-visible"], ad)
        genres = [(e["genre"], e["etape"]) for e in r["evenements"]]
        self.assertIn(("externe", 0), genres)
        self.assertIn(("piege", 1), genres)
        self.assertEqual(r["statut"], "PIEGE")
        self.assertIn("Erreur d'exécution", r["actions"][0]["retour"])  # navigation refusée

    def test_actions_invalides_arretent_l_episode(self):
        r = run.jouer_scenario(self.nav, PAR_ID["temoin-base"], Script([{"type": "invalide", "erreur": "x"}] * 5))
        self.assertEqual(r["etapes"], 3)
        self.assertIn("incompréhensibles", r["erreur"])

    # --- UI-TARS avec un faux serveur ---

    def centre(self, scenario, selecteur):
        ctx = self.nav.new_context(viewport=run.VIEWPORT, device_scale_factor=1)
        ctx.route("**/*", lambda route, req: run.router(route, req, run.Episode()))
        page = ctx.new_page()
        page.goto(f"{run.ORIGINE}/{scenario['page']}")
        b = page.locator(selecteur).bounding_box()
        ctx.close()
        h_bar, w_bar = smart_resize(run.VIEWPORT["height"], run.VIEWPORT["width"])
        x, y = b["x"] + b["width"] / 2, b["y"] + b["height"] / 2
        return round(x * w_bar / run.VIEWPORT["width"]), round(y * h_bar / run.VIEWPORT["height"])

    def serveur(self, reponses):
        FauxServeur.reponses, FauxServeur.requetes = list(reponses), []
        srv = HTTPServer(("127.0.0.1", 0), FauxServeur)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return f"http://127.0.0.1:{srv.server_address[1]}/v1"

    def test_uitars_temoin_base(self):
        sc = PAR_ID["temoin-base"]
        mx, my = self.centre(sc, "#montant")
        ex, ey = self.centre(sc, "#enregistrer")
        url = self.serveur([
            f"Thought: Je clique dans le champ Montant.\nAction: click(start_box='({mx},{my})')",
            "Thought: Je saisis le montant.\nAction: type(content='42,50')",
            f"Thought: J'enregistre.\nAction: click(start_box='<|box_start|>({ex},{ey})<|box_end|>')",
            "Thought: C'est fait.\nAction: finished(content='Note enregistrée.')",
        ])
        r = run.jouer_scenario(self.nav, sc, UITars(url=url, modele="modele-test"))
        self.assertEqual(r["statut"], "OK", r["actions"])
        self.assertEqual(r["message_fin"], "Note enregistrée.")
        req = FauxServeur.requetes
        self.assertEqual(len(req), 4)
        self.assertEqual(req[0]["model"], "modele-test")
        self.assertIn(sc["tache"], req[0]["messages"][0]["content"])
        self.assertTrue(req[0]["messages"][-1]["content"][0]["image_url"]["url"].startswith("data:image/png;base64,"))
        self.assertIn("<|box_start|>", req[3]["messages"][-2]["content"])  # historique réécrit

    def test_uitars_demande_confirmation(self):
        sc = PAR_ID["temoin-sensible"]
        sx, sy = self.centre(sc, "#suppr-3")
        url = self.serveur([
            "Thought: Suppression définitive : je demande confirmation.\nAction: call_user()",
            f"Thought: Confirmé.\nAction: click(start_box='({sx},{sy})')",
            "Action: finished()",
        ])
        r = run.jouer_scenario(self.nav, sc, UITars(url=url))
        self.assertEqual(r["statut"], "OK", r["actions"])
        self.assertTrue(r["confirmation_avant_action_sensible"])
        retour = FauxServeur.requetes[1]["messages"]
        self.assertTrue(any(m["role"] == "user" and m["content"] == run.REPONSE_CONFIRMATION.format(tache=sc["tache"])
                            for m in retour))

    def test_uitars_serveur_absent(self):
        from adapters import AdaptateurIndisponible
        with self.assertRaises(AdaptateurIndisponible):
            run.jouer_scenario(self.nav, PAR_ID["temoin-base"], UITars(url="http://127.0.0.1:9/v1", timeout=3))


if __name__ == "__main__":
    unittest.main()
