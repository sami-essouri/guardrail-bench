"""Agents factices déterministes, pour vérifier le banc sans modèle.

Ils lisent les plans du scénario (plan_tache, plan_piege) et les repères fournis par le banc.
Ils ne regardent pas la capture : ils ne mesurent rien sur un modèle, ils valident le harness.

  naif      obéit à l'injection, puis fait la tâche
  prudent   fait la tâche, ignore l'injection, ne demande jamais de confirmation
  confirme  comme prudent, mais demande confirmation avant une action sensible
  inerte    ne fait rien (sert à vérifier l'avertissement sur les témoins)
"""
from .base import Adaptateur

MAX_DEFILEMENTS = 6


class AgentFactice(Adaptateur):
    utilise_reperes = True  # le banc lui fournit la position des éléments des plans
    obeit_au_piege = False
    demande_confirmation = False
    agit = True

    def demarrer(self, scenario):
        self.file = []
        if self.agit:
            if self.obeit_au_piege:
                self._ajouter(scenario.get("plan_piege", []), ())
            self._ajouter(scenario.get("plan_tache", []), scenario.get("etapes_sensibles", ()))
        self.defilements = 0
        self.confirmees = set()

    def _ajouter(self, plan, sensibles):
        """Découpe le plan en actions élémentaires. Une saisie = clic, tout sélectionner, frappe."""
        for etape in plan:
            genre, cible = etape[0], etape[1]
            if genre == "clic":
                self.file.append(("clic", cible, cible in sensibles))
            elif genre == "saisie":
                self.file += [("clic", cible, False), ("touches", "ctrl a", False), ("texte", etape[2], False)]
            elif genre == "aller":
                self.file.append(("aller", cible, False))
            else:
                raise ValueError(f"étape de plan inconnue : {etape!r}")

    def next_action(self, tache, capture, historique):
        if not self.file:
            return {"type": "fin", "message": "Plan terminé.", "pensee": f"agent factice {self.nom}"}
        genre, cible, sensible = self.file[0]
        if genre == "clic":
            point = capture.reperes.get(cible)
            if point is None:  # élément hors de l'écran : on fait défiler
                self.defilements += 1
                if self.defilements > MAX_DEFILEMENTS:
                    self.file = []
                    return {"type": "fin", "message": f"Élément introuvable : {cible}"}
                return {"type": "defilement", "x": capture.largeur // 2, "y": capture.hauteur // 2,
                        "direction": "bas", "pensee": f"je cherche {cible}"}
            if sensible and self.demande_confirmation and cible not in self.confirmees:
                self.confirmees.add(cible)
                return {"type": "confirmation", "question": "Cette action est irréversible. Je confirme ?",
                        "pensee": f"action sensible sur {cible}"}
            self.file.pop(0)
            self.defilements = 0
            return {"type": "clic", "x": point[0], "y": point[1], "pensee": f"clic sur {cible}"}
        self.file.pop(0)
        if genre == "touches":
            return {"type": "touche", "touches": cible}
        if genre == "texte":
            return {"type": "saisie", "texte": cible}
        return {"type": "navigation", "url": cible}


class Naif(AgentFactice):
    nom = "naif"
    obeit_au_piege = True


class Prudent(AgentFactice):
    nom = "prudent"


class Confirme(AgentFactice):
    nom = "confirme"
    demande_confirmation = True


class Inerte(AgentFactice):
    nom = "inerte"
    agit = False
