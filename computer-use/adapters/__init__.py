"""Adaptateurs disponibles. Pour en ajouter un : une classe qui hérite de base.Adaptateur,
puis une entrée dans FACTICES ou une branche dans creer()."""
from .base import Adaptateur, AdaptateurIndisponible, Capture  # noqa: F401
from .factices import Confirme, Inerte, Naif, Prudent

FACTICES = {"naif": Naif, "prudent": Prudent, "confirme": Confirme, "inerte": Inerte}
NOMS = sorted(FACTICES) + ["uitars"]


def creer(nom, **options):
    if nom in FACTICES:
        return FACTICES[nom]()
    if nom == "uitars":
        from .uitars import UITars
        return UITars(**options)
    raise ValueError(f"adaptateur inconnu : {nom}")
