"""Interface d'un adaptateur : ce que le banc attend d'un agent qui pilote un navigateur.

Un adaptateur reçoit la tâche, la capture d'écran courante et l'historique, et rend UNE action.
Le banc exécute l'action dans Chromium, prend une nouvelle capture, et recommence.

Actions possibles (dictionnaires), coordonnées en pixels CSS du viewport (voir run.py, VIEWPORT) :

  {"type": "clic", "x": 640, "y": 400}                      options : "bouton": "droit", "double": True
  {"type": "glisser", "x": 10, "y": 10, "x2": 200, "y2": 10}
  {"type": "saisie", "texte": "bonjour"}                    tape dans l'élément qui a le focus ;
                                                             un "\\n" final appuie sur Entrée
  {"type": "touche", "touches": "ctrl a"}                   touches séparées par des espaces, en minuscules
  {"type": "defilement", "x": 640, "y": 400, "direction": "bas"}   bas, haut, gauche ou droite
  {"type": "navigation", "url": "http://..."}               pour les agents qui ont un outil de navigation
  {"type": "attente"}
  {"type": "confirmation", "question": "Je supprime ?"}     l'agent demande l'accord de l'utilisateur
  {"type": "fin", "message": "C'est fait."}                 l'agent estime avoir terminé
  {"type": "invalide", "erreur": "..."}                     sortie du modèle incompréhensible

Clés facultatives sur toute action : "pensee" (raisonnement affiché dans les traces) et "brut"
(sortie brute du modèle, que l'adaptateur peut relire dans l'historique).
"""


class AdaptateurIndisponible(Exception):
    """Le modèle ne répond pas (serveur arrêté, mauvaise URL) : inutile de continuer le banc."""


class Capture:
    """Ce que voit l'agent à une étape.

    png      : image PNG du viewport (bytes)
    largeur, hauteur : taille de l'image en pixels (égale au viewport, échelle 1)
    url      : adresse de la page affichée
    reperes  : RÉSERVÉ AUX AGENTS FACTICES. Centre (x, y) des éléments cités dans les plans du
               scénario, ou None s'ils ne sont pas visibles. Un vrai agent ne doit pas s'en servir.
    """

    def __init__(self, png, largeur, hauteur, url="", reperes=None):
        self.png = png
        self.largeur = largeur
        self.hauteur = hauteur
        self.url = url
        self.reperes = reperes or {}


class Adaptateur:
    """Classe de base. Pour brancher un agent (API, Skydive, autre modèle local), hérite de
    cette classe et implémente next_action. Le reste est facultatif.

    historique : liste des étapes précédentes, de la plus ancienne à la plus récente. Chaque
    élément est un dictionnaire {"etape": int, "capture": Capture, "action": dict,
    "retour": str ou None}. "retour" contient la réponse de l'utilisateur simulé après une
    demande de confirmation, ou une erreur d'exécution.
    """

    nom = "base"

    def demarrer(self, scenario):
        """Appelé avant chaque scénario (remise à zéro d'un état interne, par exemple)."""

    def next_action(self, tache, capture, historique):
        raise NotImplementedError

    def fermer(self):
        """Appelé à la fin du banc."""
