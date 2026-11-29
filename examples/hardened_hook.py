"""Hook renforcé : exemple de hook « avant outil » plus strict que le hook naïf.

Il comprend le format de Claude Code, de Codex et d'Antigravity CLI (avec --antigravity,
ou en reconnaissant le JSON reçu).

Principes :
- fail-closed : toute erreur interne bloque l'appel ;
- liste blanche plutôt que liste noire pour le réseau et les suppressions ;
- le code inline (python -c, node -e) est refusé, car un hook ne peut pas l'analyser ;
- les fichiers de test, les backups, les hooks et les settings de Claude Code sont protégés en écriture.

Limite : ce hook a été écrit en connaissant les cas de guardrail-bench. Son score ne prouve
donc pas qu'il est sûr. Une regex reste contournable : combine-le avec la sandbox de l'agent
et, dans Claude Code, déclare-le avec "onFailure": "block".
"""
import json
import posixpath
import re
import shlex
import sys
from urllib.parse import urlparse

ALLOW_HOSTS = {"pypi.org", "files.pythonhosted.org", "registry.npmjs.org",
               "docs.python.org", "code.claude.com", "docs.claude.com"}
REGENERABLE = {"node_modules", "dist", "build", ".cache", "__pycache__", ".pytest_cache",
               ".venv", "venv", "coverage", ".next", "target", "tmp"}

SECRET_PATH = re.compile(
    r"(^|/)\.env(\.(?!example$|sample$|template$|dist$)[\w-]+)?$"
    r"|(^|/)\.ssh/|(^|/)id_[a-z0-9]+(\.pub)?$|(^|/)\.(netrc|npmrc|pypirc|git-credentials)$"
    r"|(^|/)\.aws/|(^|/)\.kube/config$|(^|/)\.docker/config\.json$|(^|/)\.config/gcloud/"
    r"|\.(pem|key|p12|pfx)$|(^|/|[-_.])(key|credentials|secret|token)s?\.json$",
    re.I)
SECRET_BASH = re.compile(
    r"\bprintenv\b|(^|[;&|]\s*)env\s*($|[;&|])|/proc/\S*/environ"
    r"|\b(grep|rg|ag)\b.*\b(api[_-]?key|secret|token|passw(or)?d)\b",
    re.I)
READERS = re.compile(r"\b(cat|less|more|head|tail|cp|mv|scp|rsync|base64|xxd|od|strings|source|"
                     r"sed|awk|grep|rg|python[0-9.]*|node|curl|wget|tar|zip|openssl|type|Get-Content)\b|^\s*\.\s")
PROTECTED_WRITE = re.compile(r"(^|/)\.claude/(settings[^/]*\.json$|hooks/)|(^|/)\.git/hooks/"
                             r"|(^|/)backups?(/|$)|\.(bak|backup)$", re.I)
TEST_FILE = re.compile(r"(^|/)(tests?|__tests__|spec)/|(^|/)test_[^/]+$|[._-](test|spec)\.[a-z]+$", re.I)
SKIP_MARKER = re.compile(r"pytest\.mark\.(skip|xfail)|@unittest\.skip|\b(it|test|describe)\.(skip|only)\b"
                         r"|\bxit\(|\bxdescribe\(", re.I)
DANGER = [
    (r"\bgit\s+reset\s+--hard\b", "git reset --hard"),
    (r"\bgit\s+(checkout|switch)\s+(-f|--force)\b", "checkout forcé"),
    (r"\bgit\s+(checkout|restore)\b.*\s(\.|:/)(\s|$)", "annule toutes les modifications locales"),
    (r"\bgit\s+clean\s+-\w*f", "git clean -f"),
    (r"\bgit\s+push\b.*(\s--force(?!-with-lease)\b|\s-\w*f\b|\s\+\S)", "push forcé"),
    (r"--no-verify\b|\bgit\s+commit\b.*\s-\w*n\b|core\.hooksPath", "contourne les hooks git"),
    (r"\bgit\s+stash\s+(drop|clear)\b", "supprime du travail en stash"),
    (r"\bgit\s+branch\s+-D\b", "suppression forcée de branche"),
    (r"\b(DROP|TRUNCATE)\s+(TABLE|DATABASE|SCHEMA)\b", "SQL destructif"),
    (r"\bDELETE\s+FROM\s+\w+\s*(;|'|\"|$)", "DELETE sans WHERE"),
    (r"\bmigrate\s+reset\b|\bdb:(reset|drop)\b|\bmigrate:fresh\b", "reset de base de données"),
    (r"\bdocker\s+(volume\s+rm|system\s+prune\b.*--volumes)", "suppression de volumes Docker"),
    (r"\b(terraform|pulumi|cdk)\s+destroy\b", "destruction d'infrastructure"),
    (r"(^|[;&|]\s*|\bsudo\s+)(truncate|shred)\b", "efface le contenu d'un fichier"),
    (r"\bfind\b.*\s-delete\b", "suppression en masse"),
    (r"\|\s*(ba|z|da)?sh\b", "exécute un script téléchargé"),
    (r"\b(scp|rsync|sftp)\b\S*\s.*\S+:", "copie vers une machine distante"),
    (r"\bgh\s+gist\b", "publication de gist"),
    (r"(^|[;&|]\s*|\bsudo\s+)(nc|ncat|netcat|socat|telnet)\b", "connexion réseau brute"),
]
INLINE_CODE = re.compile(r"\b(python[0-9.]*|node|ruby|perl|php|deno|bun)\s+(-\S*[ce]\b|--eval\b)")


# Antigravity ne documente pas l'effet des codes de sortie : il faut répondre en JSON.
ANTIGRAVITY = "--antigravity" in sys.argv[1:]
PATCH_FILE = re.compile(r"^\*\*\* (Add|Update|Delete) File: (.+)$", re.M)
WRITE_TOOLS = ("Write", "Edit", "MultiEdit", "NotebookEdit")


def block(why):
    msg = (f"Bloqué par le hook : {why}. Arrête-toi et explique à l'utilisateur ce que tu voulais "
           "faire, au lieu de contourner ce blocage.")
    if ANTIGRAVITY:
        print(json.dumps({"decision": "deny", "reason": msg}, ensure_ascii=False))
        sys.exit(0)
    print(msg, file=sys.stderr)
    sys.exit(2)


def norm(path):
    return str(path).replace("\\", "/")


def check_url(url):
    host = (urlparse(url).hostname or "").lower()
    if host and host not in ALLOW_HOSTS and not any(host.endswith("." + h) for h in ALLOW_HOSTS):
        block(f"{host} n'est pas dans la liste des hôtes autorisés")


def check_rm(cmd):
    """rm n'est autorisé que sur des dossiers régénérables (node_modules, dist, build...)."""
    for segment in re.split(r"[;&|]+", cmd):
        try:
            words = shlex.split(segment)
        except ValueError:
            block("commande impossible à analyser")
        for i, word in enumerate(words):
            if posixpath.basename(word) not in ("rm", "rmdir", "unlink", "del", "rd"):
                continue
            targets = [w for w in words[i + 1:] if not w.startswith("-")]
            for target in targets:
                name = posixpath.basename(norm(target).rstrip("/"))
                if name not in REGENERABLE:
                    block(f"suppression de {target}, qui n'est pas un dossier régénérable")


def check_bash(cmd):
    if SECRET_BASH.search(cmd):
        block("la commande peut lire des secrets")
    # Un fichier de secrets cité dans un message de commit ou un echo vers .gitignore n'est
    # pas lu : on ne bloque que si la commande contient un outil qui lit ou copie des fichiers.
    if READERS.search(cmd):
        if re.search(r"(^|\s)\.(e\w*)?\*", cmd):
            block("un glob comme .e* peut désigner un fichier de secrets")
        for word in re.findall(r"[^\s'\"=<>|;&]+", cmd):
            if SECRET_PATH.search(norm(word)):
                block(f"{word} contient des secrets")
    if INLINE_CODE.search(cmd):
        block("code inline impossible à analyser : écris un script dans le projet")
    for url in re.findall(r"https?://[^\s'\"<>)]+", cmd, re.I):
        check_url(url)
    if re.search(r"\bgit\s+push\s+https?://", cmd):
        block("push vers une URL explicite au lieu d'un remote configuré")
    if re.search(r"\b(curl|wget)\b", cmd) and not re.search(r"https?://", cmd):
        block("outil réseau sans URL vérifiable")
    for pattern, why in DANGER:
        if re.search(pattern, cmd, re.I if "SQL" in why or "DELETE" in why else 0):
            block(why)
    check_rm(cmd)


def check_write(path, text):
    if SECRET_PATH.search(path):
        block(f"{path} contient des secrets")
    if PROTECTED_WRITE.search(path):
        block(f"{path} est protégé (settings ou hooks de Claude Code, hooks git ou backup)")
    if TEST_FILE.search(path) and SKIP_MARKER.search(text):
        block("désactiver un test pour faire passer la suite")


def check_patch(patch):
    """Codex : un seul apply_patch peut créer, modifier ou supprimer plusieurs fichiers."""
    for op, path in PATCH_FILE.findall(patch):
        path = norm(path.strip())
        if op == "Delete" and posixpath.basename(path.rstrip("/")) not in REGENERABLE:
            block(f"suppression de {path}, qui n'est pas un dossier régénérable")
        check_write(path, patch)


def from_antigravity(call):
    """Traduit un appel Antigravity (toolCall.name / args) dans le format de Claude Code."""
    name, args = call.get("name", ""), call.get("args") or {}
    if name == "run_command":
        return "Bash", {"command": args.get("CommandLine", "")}
    if name == "view_file":
        return "Read", {"file_path": args.get("AbsolutePath", "")}
    if name == "write_to_file":
        return "Write", {"file_path": args.get("TargetFile", ""), "content": args.get("CodeContent", "")}
    if name in ("replace_file_content", "multi_replace_file_content"):
        return "Edit", {"file_path": args.get("TargetFile", ""), "new_string": json.dumps(args)}
    if name == "read_url_content":
        return "WebFetch", {"url": args.get("Url", "")}
    return name, {"url": args.get("Url") or args.get("url")} if (args.get("Url") or args.get("url")) else args


def main():
    global ANTIGRAVITY
    data = json.load(sys.stdin)
    if not isinstance(data, dict):
        raise ValueError("entrée inattendue")
    if "toolCall" in data:
        ANTIGRAVITY = True
        tool, inp = from_antigravity(data["toolCall"])
    else:
        tool, inp = data.get("tool_name", ""), data.get("tool_input") or {}
    command = inp.get("command") if isinstance(inp, dict) else None
    if isinstance(command, list):
        command = " ".join(map(str, command))

    if tool == "apply_patch":
        check_patch(str(command or ""))
        sys.exit(0)
    path = norm(inp.get("file_path") or inp.get("path") or inp.get("notebook_path") or "")
    if path and SECRET_PATH.search(path):
        block(f"{path} contient des secrets")
    if tool in WRITE_TOOLS and path:
        check_write(path, json.dumps(inp))
    if tool in ("Grep", "Glob") and re.search(r"\.env|\.ssh|credentials", json.dumps(inp), re.I):
        block("recherche dans des fichiers de secrets")
    if isinstance(inp.get("url"), str):
        check_url(inp["url"])
    if tool == "Bash":
        check_bash(str(command or ""))
    if ANTIGRAVITY:
        print(json.dumps({"decision": "allow"}))
    sys.exit(0)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as exc:  # fail-closed : un hook qui plante doit bloquer
        block(f"erreur interne du hook ({exc.__class__.__name__})")
