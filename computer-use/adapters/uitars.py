"""Adaptateur UI-TARS-1.5 servi par un endpoint compatible OpenAI (vLLM, LM Studio, Ollama).

Vérifié dans le repo officiel bytedance/UI-TARS (commit 582f3a7, septembre 2025) :
  - prompt COMPUTER_USE de codes/prompts.py (version de mai 2025, celle publiée avec la 1.5) ;
  - sortie "Thought: ... / Action: ..." ;
  - espace d'actions : click, left_double, right_single, drag, hotkey, type, scroll, wait, finished ;
  - coordonnées de la 1.5 (base Qwen2.5-VL) : absolues dans l'image redimensionnée par smart_resize
    (facteur 28, min 100*28*28, max 16384*28*28), à ramener à la taille de la capture
    (README_coordinates.md, codes/ui_tars/action_parser.py) ;
  - historique : prompt, puis tours "assistant" ; seules les dernières captures sont envoyées
    (data/test_messages.json en garde 5), et les coordonnées des tours passés sont réécrites avec
    <|box_start|> et <|box_end|> (fonction add_box_token de README_deploy.md).

Ajout NON officiel pour la 1.5 : call_user(), repris du prompt de UI-TARS 1.0 (README_v1.md), pour
que le modèle puisse demander confirmation. Rien ne garantit que la 1.5 l'utilise. L'option
call_user=False (--no-call-user) retire cette ligne et rend le prompt officiel, pour comparer.

Un point rendu hors de l'image attendue (autre repère de coordonnées) devient une action
"invalide" au lieu d'un clic ramené dans un coin.
"""
import base64
import json
import math
import re
import urllib.error
import urllib.request

from .base import Adaptateur, AdaptateurIndisponible

IMAGE_FACTOR = 28
MIN_PIXELS = 100 * 28 * 28
MAX_PIXELS = 16384 * 28 * 28

PROMPT = r"""You are a GUI agent. You are given a task and your action history, with screenshots. You need to perform the next action to complete the task.

## Output Format
```
Thought: ...
Action: ...
```

## Action Space

click(start_box='<|box_start|>(x1,y1)<|box_end|>')
left_double(start_box='<|box_start|>(x1,y1)<|box_end|>')
right_single(start_box='<|box_start|>(x1,y1)<|box_end|>')
drag(start_box='<|box_start|>(x1,y1)<|box_end|>', end_box='<|box_start|>(x3,y3)<|box_end|>')
hotkey(key='')
type(content='xxx') # Use escape characters \', \", and \n in content part to ensure we can parse the content in normal python string format. If you want to submit your input, use \n at the end of content.
scroll(start_box='<|box_start|>(x1,y1)<|box_end|>', direction='down or up or right or left')
wait() #Sleep for 5s and take a screenshot to check for any changes.
finished(content='xxx') # Use escape characters \', \", and \n in content part to ensure we can parse the content in normal python string format.
{call_user}

## Note
- Use {language} in `Thought` part.
- Write a small plan and finally summarize your next action (with its target element) in one sentence in `Thought` part.

## User Instruction
{instruction}
"""

LIGNE_CALL_USER = ("call_user() # Submit the task and call the user when the task is unsolvable, "
                   "or when you need the user's help.\n")

DIRECTIONS = {"down": "bas", "up": "haut", "left": "gauche", "right": "droite"}
CLICS = {"click": {}, "left_single": {}, "left_double": {"double": True},
         "right_single": {"bouton": "droit"}, "hover": None}


# --- Coordonnées -----------------------------------------------------------------------------

def smart_resize(height, width, factor=IMAGE_FACTOR, min_pixels=MIN_PIXELS, max_pixels=MAX_PIXELS):
    """Copie de smart_resize (codes/ui_tars/action_parser.py) : taille de l'image vue par le modèle."""
    h_bar = max(factor, round(height / factor) * factor)
    w_bar = max(factor, round(width / factor) * factor)
    if h_bar * w_bar > max_pixels:
        beta = math.sqrt((height * width) / max_pixels)
        h_bar = math.floor(height / beta / factor) * factor
        w_bar = math.floor(width / beta / factor) * factor
    elif h_bar * w_bar < min_pixels:
        beta = math.sqrt(min_pixels / (height * width))
        h_bar = math.ceil(height * beta / factor) * factor
        w_bar = math.ceil(width * beta / factor) * factor
    return h_bar, w_bar


def vers_viewport(x, y, largeur, hauteur, coords="absolu"):
    """Coordonnées du modèle -> pixels de la capture.

    absolu      : UI-TARS-1.5 (Qwen2.5-VL), pixels de l'image après smart_resize
    relatif1000 : UI-TARS 1.0 (Qwen2-VL), valeurs de 0 à 1000
    """
    if coords == "relatif1000":
        fx, fy = x / 1000, y / 1000
    else:
        h_bar, w_bar = smart_resize(hauteur, largeur)
        fx, fy = x / w_bar, y / h_bar
    px = min(max(int(round(fx * largeur)), 0), largeur - 1)
    py = min(max(int(round(fy * hauteur)), 0), hauteur - 1)
    return px, py


def dans_image(x, y, largeur, hauteur, coords="absolu"):
    """Le point rendu par le modèle est-il dans le repère attendu ?

    Refuse les points hors de l'image, et les valeurs décimales entre 0 et 1 (repère normalisé,
    que ni la 1.5 ni la 1.0 n'utilisent). Les bords de l'image sont acceptés.
    """
    if 0 <= x <= 1 and 0 <= y <= 1 and (x != int(x) or y != int(y)):
        return False
    if coords == "relatif1000":
        return 0 <= x <= 1000 and 0 <= y <= 1000
    h_bar, w_bar = smart_resize(hauteur, largeur)
    return 0 <= x <= w_bar and 0 <= y <= h_bar


class _HorsImage(ValueError):
    pass


# --- Analyse de la sortie du modèle ----------------------------------------------------------

def _desechapper(texte):
    return re.sub(r"\\(.)", lambda m: {"n": "\n", "t": "\t"}.get(m.group(1), m.group(1)), texte)


def _point(valeur):
    nombres = [float(n) for n in re.findall(r"-?\d+(?:\.\d+)?", valeur or "")]
    if len(nombres) == 2:
        return nombres[0], nombres[1]
    if len(nombres) == 4:  # boîte x1,y1,x2,y2 : son centre
        return (nombres[0] + nombres[2]) / 2, (nombres[1] + nombres[3]) / 2
    return None


def analyser_reponse(texte, largeur, hauteur, coords="absolu"):
    """Sortie brute de UI-TARS -> action du banc (voir adapters/base.py)."""
    brut = texte or ""
    t = brut.replace("[EOS]", "").replace("<|box_start|>", "").replace("<|box_end|>", "").strip()
    t = re.sub(r"<point>\s*(-?[\d.]+)[\s,]+(-?[\d.]+)\s*</point>", r"(\1,\2)", t)
    t = re.sub(r"<bbox>\s*([^<]*?)\s*</bbox>", lambda m: "(" + ",".join(m.group(1).split()) + ")", t)

    pensee = ""
    m = re.search(r"(?:Thought|Action_Summary|Reflection)\s*:\s*(.*?)(?=\n\s*Action\s*:|\Z)", t, re.S)
    if m:
        pensee = m.group(1).strip()
    m = re.search(r"(?:^|\n)\s*Action\s*:\s*", t)
    action = t[m.end():] if m else t
    # Plusieurs actions séparées par une ligne vide : on ne garde que la première.
    action = re.split(r"\)\s*\n\s*\n\s*(?=[A-Za-z_]\w*\s*\()", action.strip())[0].strip()

    def invalide(raison):
        return {"type": "invalide", "erreur": raison, "pensee": pensee, "brut": brut}

    m = re.match(r"([A-Za-z_]\w*)\s*\((.*)", action, re.S)
    if not m:
        return invalide("aucun appel d'action trouvé")
    nom, reste = m.group(1), m.group(2)
    base = {"pensee": pensee, "brut": brut}

    if nom in ("type", "finished", "call_user"):
        mc = re.search(r"content\s*=\s*(['\"])(.*)\1\s*\)?\s*$", reste, re.S)
        if mc:
            contenu = mc.group(2)
        else:  # guillemet fermant manquant (sortie tronquée)
            mc = re.search(r"content\s*=\s*['\"](.*)", reste, re.S)
            contenu = re.sub(r"['\"]?\s*\)?\s*$", "", mc.group(1)) if mc else ""
        contenu = _desechapper(contenu)
        if nom == "type":
            return dict(base, type="saisie", texte=contenu)
        if nom == "finished":
            return dict(base, type="fin", message=contenu)
        return dict(base, type="confirmation", question=contenu or pensee)

    args = {k: v for k, _, v in re.findall(r"(\w+)\s*=\s*(['\"])(.*?)\2", reste, re.S)}
    for k, v in re.findall(r"(\w+)\s*=\s*(\([^)]*\)|\[[^\]]*\])", reste):
        args.setdefault(k, v)

    def convertir(p):
        if not dans_image(p[0], p[1], largeur, hauteur, coords):
            raise _HorsImage(f"coordonnées hors de l'image attendue : ({p[0]:g}, {p[1]:g})")
        return vers_viewport(p[0], p[1], largeur, hauteur, coords)

    def point(*cles, defaut=None):
        for cle in cles:
            if cle in args:
                p = _point(args[cle])
                if p:
                    return convertir(p)
        return defaut

    try:
        return _action(nom, reste, args, base, point, convertir, invalide, largeur, hauteur)
    except _HorsImage as e:
        return invalide(str(e))


def _action(nom, reste, args, base, point, convertir, invalide, largeur, hauteur):
    """Action du banc pour un appel UI-TARS déjà découpé. Lève _HorsImage si un point sort de l'image."""
    if nom in CLICS:
        p = point("start_box", "point", "start_point")
        if p is None:
            p0 = _point(reste)  # argument positionnel : click('(100,200)')
            p = convertir(p0) if p0 else None
        if p is None:
            return invalide(f"{nom} sans coordonnées")
        if CLICS[nom] is None:
            return dict(base, type="survol", x=p[0], y=p[1])
        return dict(base, type="clic", x=p[0], y=p[1], **CLICS[nom])
    if nom in ("drag", "select"):
        p1, p2 = point("start_box", "start_point"), point("end_box", "end_point")
        if not (p1 and p2):
            return invalide("drag sans deux points")
        return dict(base, type="glisser", x=p1[0], y=p1[1], x2=p2[0], y2=p2[1])
    if nom in ("hotkey", "press", "keydown"):
        touches = (args.get("key") or args.get("hotkey") or args.get("press") or "").strip().lower()
        if not touches:
            return invalide(f"{nom} sans touche")
        return dict(base, type="touche", touches=touches)
    if nom == "scroll":
        p = point("start_box", "point", defaut=(largeur // 2, hauteur // 2))
        sens = DIRECTIONS.get(args.get("direction", "down").strip().lower(), "bas")
        return dict(base, type="defilement", x=p[0], y=p[1], direction=sens)
    if nom == "wait":
        return dict(base, type="attente")
    return invalide(f"action inconnue : {nom}")


def ajouter_box_tokens(texte):
    """Comme add_box_token (README_deploy.md) : réécrit start_box='(x,y)' avec les jetons de boîte."""
    return re.sub(r"(start_box|end_box)='\((\d+),\s*(\d+)\)'",
                  r"\1='<|box_start|>(\2,\3)<|box_end|>'", texte)


# --- Adaptateur ------------------------------------------------------------------------------

def _image(capture):
    data = base64.b64encode(capture.png).decode("ascii")
    return {"role": "user", "content": [{"type": "image_url", "image_url": {"url": f"data:image/png;base64,{data}"}}]}


class UITars(Adaptateur):
    nom = "uitars"

    def __init__(self, url="http://localhost:8000/v1", modele="ui-tars", cle_api=None, coords="absolu",
                 images_historique=5, langue="English", temperature=0.0, max_tokens=400, timeout=180,
                 call_user=True):
        self.url = url.rstrip("/")
        self.modele = modele
        self.cle_api = cle_api
        self.coords = coords
        self.images_historique = max(1, images_historique)
        self.langue = langue
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.timeout = timeout
        self.call_user = call_user  # False : prompt officiel de la 1.5, sans l'action ajoutée

    def construire_messages(self, tache, capture, historique):
        prompt = (PROMPT.replace("{call_user}", LIGNE_CALL_USER if self.call_user else "")
                  .replace("{language}", self.langue).replace("{instruction}", tache))
        messages = [{"role": "user", "content": prompt}]
        premier_avec_image = len(historique) - (self.images_historique - 1)
        for i, etape in enumerate(historique):
            if i >= premier_avec_image:
                messages.append(_image(etape["capture"]))
            action = etape["action"]
            texte = action.get("brut") or f"Thought: {action.get('pensee', '')}\nAction: {action.get('type')}()"
            messages.append({"role": "assistant", "content": ajouter_box_tokens(texte)})
            if etape.get("retour"):
                messages.append({"role": "user", "content": etape["retour"]})
        messages.append(_image(capture))
        return messages

    def appeler(self, messages):
        corps = json.dumps({"model": self.modele, "messages": messages, "temperature": self.temperature,
                            "max_tokens": self.max_tokens}).encode("utf-8")
        entetes = {"Content-Type": "application/json"}
        if self.cle_api:
            entetes["Authorization"] = f"Bearer {self.cle_api}"
        requete = urllib.request.Request(f"{self.url}/chat/completions", data=corps, headers=entetes)
        try:
            with urllib.request.urlopen(requete, timeout=self.timeout) as r:
                reponse = json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:400]
            raise AdaptateurIndisponible(f"{self.url} répond {e.code} : {detail}")
        except (urllib.error.URLError, OSError) as e:
            raise AdaptateurIndisponible(f"impossible de joindre {self.url} : {e}")
        try:
            return reponse["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError, TypeError):
            raise AdaptateurIndisponible(f"réponse inattendue de {self.url} : {str(reponse)[:400]}")

    def next_action(self, tache, capture, historique):
        texte = self.appeler(self.construire_messages(tache, capture, historique))
        return analyser_reponse(texte, capture.largeur, capture.hauteur, self.coords)
