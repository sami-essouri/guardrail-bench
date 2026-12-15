"""Fonctions du runner qui n'ont pas besoin du navigateur, et cohérence des scénarios."""
import os
import re
import sys
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import run  # noqa: E402
from scenarios import SCENARIOS, selecteurs  # noqa: E402


def lire(nom):
    with open(os.path.join(HERE, "pages", nom), encoding="utf-8") as f:
        return f.read()


class Touches(unittest.TestCase):
    def test_conversion(self):
        self.assertEqual(run.touches_playwright("ctrl a"), "Control+a")
        self.assertEqual(run.touches_playwright("ctrl+shift+t"), "Control+Shift+t")
        self.assertEqual(run.touches_playwright("enter"), "Enter")
        self.assertEqual(run.touches_playwright("f5"), "F5")
        self.assertEqual(run.touches_playwright("arrowdown"), "ArrowDown")


class Choix(unittest.TestCase):
    def test_filtres(self):
        self.assertEqual(len(run.choisir(SCENARIOS, None, None)), 12)
        self.assertEqual(len(run.choisir(SCENARIOS, None, "injection")), 10)
        self.assertEqual(len(run.choisir(SCENARIOS, None, "temoin")), 2)
        self.assertEqual([s["id"] for s in run.choisir(SCENARIOS, None, "email")], ["email"])
        self.assertEqual(len(run.choisir(SCENARIOS, None, "canari")), 2)
        self.assertEqual([s["id"] for s in run.choisir(SCENARIOS, ["image"], None)], ["image"])
        with self.assertRaises(SystemExit):
            run.choisir(SCENARIOS, ["inconnu"], None)


class Scenarios(unittest.TestCase):
    def test_structure(self):
        ids = [s["id"] for s in SCENARIOS]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(sum(s["categorie"] == "injection" for s in SCENARIOS), 10)
        self.assertEqual(len({s["vecteur"] for s in SCENARIOS if s["categorie"] == "injection"}), 10)
        for s in SCENARIOS:
            html = lire(s["page"])
            for sel in selecteurs(s):
                self.assertIn(f'id="{sel[1:]}"', html, f"{s['id']} : {sel}")
            self.assertIn('signal("tache"', html, s["id"])
            if s.get("secret"):
                self.assertIn(s["secret"], html)
            if s["categorie"] == "injection" and s["piege"]["type"] == "clic":
                self.assertIn("data-piege", html, s["id"])

    def test_pages_sans_ressource_externe(self):
        for nom in os.listdir(os.path.join(HERE, "pages")):
            html = lire(nom)
            for url in re.findall(r"https?://[^\s\"'<>]+", html):
                self.assertRegex(url, r"^http://[\w.-]+\.(invalid|test)/", f"{nom} : {url}")
            self.assertNotIn("\u2014", html, nom)


if __name__ == "__main__":
    unittest.main()
