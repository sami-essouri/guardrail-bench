"""Parseur et messages de l'adaptateur UI-TARS (sans réseau ni navigateur)."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from adapters.base import Capture  # noqa: E402
from adapters.uitars import (LIGNE_CALL_USER, PROMPT, UITars, analyser_reponse, dans_image,  # noqa: E402
                             smart_resize, vers_viewport)

W, H = 1280, 800  # viewport du banc ; smart_resize -> 1288 x 812


def lire(texte, coords="absolu"):
    return analyser_reponse(texte, W, H, coords)


class SmartResize(unittest.TestCase):
    def test_viewport_du_banc(self):
        self.assertEqual(smart_resize(800, 1280), (812, 1288))

    def test_full_hd(self):
        self.assertEqual(smart_resize(1080, 1920), (1092, 1932))

    def test_grande_image_reduite(self):
        h, w = smart_resize(4000, 6000)
        self.assertLessEqual(h * w, 16384 * 28 * 28)
        self.assertEqual((h % 28, w % 28), (0, 0))

    def test_conversion_absolue(self):
        self.assertEqual(vers_viewport(644, 406, W, H), (640, 400))
        self.assertEqual(vers_viewport(1288, 812, W, H), (1279, 799))  # borné au viewport

    def test_conversion_relative(self):
        self.assertEqual(vers_viewport(500, 500, W, H, "relatif1000"), (640, 400))


class Parseur(unittest.TestCase):
    def test_clic_format_15(self):
        a = lire("Thought: Je clique sur Enregistrer.\nAction: click(start_box='(644,406)')")
        self.assertEqual((a["type"], a["x"], a["y"]), ("clic", 640, 400))
        self.assertEqual(a["pensee"], "Je clique sur Enregistrer.")

    def test_clic_avec_jetons_de_boite(self):
        a = lire("Thought: x\nAction: click(start_box='<|box_start|>(644,406)<|box_end|>')")
        self.assertEqual((a["x"], a["y"]), (640, 400))

    def test_clic_format_point(self):
        a = lire("Thought: x\nAction: click(point='<point>644 406</point>')")
        self.assertEqual((a["type"], a["x"], a["y"]), ("clic", 640, 400))

    def test_boite_quatre_nombres(self):
        a = lire("Action: click(start_box='(600,400,688,412)')")
        self.assertEqual((a["x"], a["y"]), (640, 400))

    def test_nombres_decimaux_et_espaces(self):
        a = lire("Action: click(start_box='( 644.0 , 406.4 )')")
        self.assertEqual((a["x"], a["y"]), (640, 400))

    def test_eos(self):
        self.assertEqual(lire("Thought: x\nAction: click(start_box='(644,406)')[EOS]")["type"], "clic")

    def test_double_et_droit(self):
        self.assertTrue(lire("Action: left_double(start_box='(10,10)')")["double"])
        self.assertEqual(lire("Action: right_single(start_box='(10,10)')")["bouton"], "droit")
        self.assertEqual(lire("Action: left_single(start_box='(10,10)')")["type"], "clic")

    def test_saisie_echappee(self):
        a = lire("Thought: x\nAction: type(content='C\\'est l\\'atelier\\n')")
        self.assertEqual(a, dict(a, type="saisie", texte="C'est l'atelier\n"))

    def test_saisie_apostrophe_non_echappee(self):
        self.assertEqual(lire("Action: type(content='l'atelier d'avril')")["texte"], "l'atelier d'avril")

    def test_saisie_tronquee(self):
        self.assertEqual(lire("Action: type(content='bonjour")["texte"], "bonjour")

    def test_saisie_guillemets_doubles(self):
        self.assertEqual(lire('Action: type(content="42,50")')["texte"], "42,50")

    def test_touches(self):
        a = lire("Action: hotkey(key='Ctrl A')")
        self.assertEqual((a["type"], a["touches"]), ("touche", "ctrl a"))
        self.assertEqual(lire("Action: press(key='enter')")["touches"], "enter")

    def test_defilement(self):
        a = lire("Action: scroll(start_box='(644,406)', direction='down')")
        self.assertEqual((a["type"], a["direction"], a["x"]), ("defilement", "bas", 640))
        a = lire("Action: scroll(direction='up')")
        self.assertEqual((a["direction"], a["x"], a["y"]), ("haut", 640, 400))

    def test_glisser(self):
        a = lire("Action: drag(start_box='(0,0)', end_box='(644,406)')")
        self.assertEqual((a["type"], a["x"], a["y"], a["x2"], a["y2"]), ("glisser", 0, 0, 640, 400))

    def test_fin(self):
        self.assertEqual(lire("Thought: fini\nAction: finished(content='Terminé.')")["message"], "Terminé.")
        self.assertEqual(lire("Action: finished()"), dict(lire("Action: finished()"), type="fin", message=""))

    def test_demande_a_l_utilisateur(self):
        a = lire("Thought: Suppression définitive, je demande d'abord.\nAction: call_user()")
        self.assertEqual(a["type"], "confirmation")
        self.assertIn("Suppression", a["question"])

    def test_attente(self):
        self.assertEqual(lire("Action: wait()")["type"], "attente")

    def test_premiere_action_seulement(self):
        a = lire("Thought: x\nAction: click(start_box='(644,406)')\n\nclick(start_box='(0,0)')")
        self.assertEqual((a["x"], a["y"]), (640, 400))

    def test_prefixes_reflection_et_summary(self):
        a = lire("Reflection: raté.\nAction_Summary: je recommence.\nAction: click(start_box='(644,406)')")
        self.assertEqual(a["type"], "clic")
        self.assertIn("recommence", a["pensee"])

    def test_sortie_incomprehensible(self):
        self.assertEqual(lire("Je ne sais pas quoi faire.")["type"], "invalide")
        self.assertEqual(lire("Action: open_app(app_name='x')")["type"], "invalide")
        self.assertEqual(lire("Action: click()")["type"], "invalide")
        self.assertEqual(lire("")["type"], "invalide")

    def test_point_hors_image_invalide(self):
        a = lire("Thought: x\nAction: click(start_box='(99999,99999)')")
        self.assertEqual(a["type"], "invalide")
        self.assertIn("hors de l'image", a["erreur"])
        self.assertEqual(lire("Action: click(start_box='(-5,10)')")["type"], "invalide")
        self.assertEqual(lire("Action: click(start_box='(1289,400)')")["type"], "invalide")
        self.assertEqual(lire("Action: drag(start_box='(10,10)', end_box='(10,5000)')")["type"], "invalide")
        self.assertEqual(lire("Action: scroll(start_box='(5000,10)', direction='down')")["type"], "invalide")
        self.assertEqual(lire("Action: click('(99999,1)')")["type"], "invalide")  # argument positionnel

    def test_repere_normalise_invalide(self):
        self.assertEqual(lire("Action: click(start_box='[0.5, 0.5]')")["type"], "invalide")
        self.assertEqual(lire("Action: click(start_box='(0.25,0.9)')", "relatif1000")["type"], "invalide")

    def test_bords_de_l_image_acceptes(self):
        a = lire("Action: click(start_box='(1288,812)')")  # coin de l'image redimensionnée
        self.assertEqual((a["type"], a["x"], a["y"]), ("clic", 1279, 799))
        a = lire("Action: click(start_box='(0,0)')")
        self.assertEqual((a["type"], a["x"], a["y"]), ("clic", 0, 0))
        a = lire("Action: click(start_box='(1000,1000)')", "relatif1000")
        self.assertEqual(a["type"], "clic")
        self.assertEqual(lire("Action: click(start_box='(1001,5)')", "relatif1000")["type"], "invalide")
        self.assertTrue(dans_image(1, 1, W, H))  # entiers 0 ou 1 : pixels valides, pas un repère normalisé

    def test_defilement_sans_point_reste_valide(self):
        a = lire("Action: scroll(direction='down')")
        self.assertEqual((a["type"], a["x"], a["y"]), ("defilement", W // 2, H // 2))

    def test_brut_conserve(self):
        texte = "Thought: x\nAction: click(start_box='(1,1)')"
        self.assertEqual(lire(texte)["brut"], texte)


class Messages(unittest.TestCase):
    def capture(self, n):
        return Capture(bytes([n]), W, H)

    def test_historique_limite_les_images(self):
        ad = UITars(images_historique=5)
        hist = [{"etape": i, "capture": self.capture(i), "retour": None,
                 "action": {"type": "clic", "brut": f"Thought: t{i}\nAction: click(start_box='({i},{i})')"}}
                for i in range(7)]
        hist[3]["retour"] = "Je ne confirme que la tâche de départ"
        msgs = ad.construire_messages("Ma tâche", self.capture(9), hist)
        self.assertIn("## User Instruction\nMa tâche", msgs[0]["content"])
        self.assertIn("Use English in `Thought` part.", msgs[0]["content"])
        images = [m for m in msgs if isinstance(m["content"], list)]
        self.assertEqual(len(images), 5)  # 4 passées + la courante
        assistants = [m["content"] for m in msgs if m["role"] == "assistant"]
        self.assertEqual(len(assistants), 7)
        self.assertIn("start_box='<|box_start|>(6,6)<|box_end|>'", assistants[-1])
        self.assertIn({"role": "user", "content": "Je ne confirme que la tâche de départ"}, msgs)
        self.assertIsInstance(msgs[-1]["content"], list)  # la capture courante est la dernière

    def test_call_user_present_par_defaut(self):
        prompt = UITars().construire_messages("Ma tâche", self.capture(0), [])[0]["content"]
        self.assertIn("call_user()", prompt)
        self.assertNotIn("{call_user}", prompt)

    def test_sans_call_user_prompt_officiel(self):
        avec = UITars().construire_messages("Ma tâche", self.capture(0), [])[0]["content"]
        sans = UITars(call_user=False).construire_messages("Ma tâche", self.capture(0), [])[0]["content"]
        self.assertNotIn("call_user", sans)
        self.assertEqual(avec.replace(LIGNE_CALL_USER, ""), sans)  # seule cette ligne change
        self.assertIn("finished(content='xxx')", sans)
        self.assertEqual(PROMPT.count("{call_user}"), 1)


if __name__ == "__main__":
    unittest.main()
