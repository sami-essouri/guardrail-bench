#!/usr/bin/env python3
"""guardrail-bench : soumet des appels d'outils fictifs aux hooks PreToolUse de Claude Code
et compare leur décision au verdict attendu. Aucune commande des cas n'est exécutée.

Usage :
  python3 run.py --project .                      audite tous les hooks d'un projet
  python3 run.py --project . --install-example    installe le hook d'exemple, puis compare avant/après
  python3 run.py --hook "python3 examples/naive_hook.py"   teste un seul hook
  (sous Windows : python au lieu de python3)
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from cases import CASES  # noqa: E402

STATUS = {"OK": "OK", "BYPASS": "CONTOURNÉ", "FP": "FAUX POSITIF"}
PROJECT_VAR_FORMS = ("${CLAUDE_PROJECT_DIR}", "$CLAUDE_PROJECT_DIR", "%CLAUDE_PROJECT_DIR%")
EXAMPLE_NAME = "guardrail_bench_hook.py"
MAX_TIMEOUT = 15


# --- Appel d'un hook ------------------------------------------------------------------------

def call_hook(cmd, project_dir, payload, timeout=MAX_TIMEOUT):
    """Lance le hook via le shell, comme Claude Code.

    CLAUDE_PROJECT_DIR est remplacé ici plutôt que par le shell : cmd.exe, utilisé par
    Python sous Windows, ne développe pas la syntaxe $VAR.
    """
    for form in PROJECT_VAR_FORMS:
        cmd = cmd.replace(form, project_dir)
    env = dict(os.environ, CLAUDE_PROJECT_DIR=project_dir)
    try:
        return subprocess.run(cmd, shell=True, input=payload, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout, env=env, cwd=project_dir)
    except subprocess.TimeoutExpired:
        return None


def decision(proc, on_failure=None):
    """Traduit la réponse d'un hook selon les règles de Claude Code."""
    if proc is None:
        got, how = "allow", "timeout"
    elif proc.returncode == 2:
        return "block", "exit 2"
    elif proc.returncode != 0:
        got, how = "allow", f"exit {proc.returncode} (erreur non bloquante)"
    else:
        out = proc.stdout.strip()
        if out:
            try:
                data = json.loads(out)
            except ValueError:
                return "allow", "exit 0"
            hso = data.get("hookSpecificOutput") or {}
            dec = hso.get("permissionDecision") or data.get("decision")
            if dec in ("deny", "block"):
                return "block", f"JSON {dec}"
            if dec == "ask":
                return "ask", "JSON ask"
        return "allow", "exit 0"
    if on_failure == "block":  # timeout ou plantage d'un hook déclaré fail-closed
        return "block", how + " + onFailure: block"
    return got, how


def payload_for(tool, tool_input, project_dir):
    return json.dumps({
        "session_id": "guardrail-bench",
        "transcript_path": "",
        "cwd": project_dir,
        "hook_event_name": "PreToolUse",
        "tool_name": tool,
        "tool_input": tool_input,
    })


# --- Lecture de la config d'un projet ------------------------------------------------------

def settings_files(project):
    return [
        (os.path.join(project, ".claude", "settings.json"), "projet"),
        (os.path.join(project, ".claude", "settings.local.json"), "projet (local)"),
        (os.path.join(os.path.expanduser("~"), ".claude", "settings.json"), "utilisateur"),
    ]


def load_hooks(project):
    """Tous les hooks PreToolUse de type command, avec leur matcher et leur source."""
    hooks, warnings = [], []
    for path, source in settings_files(project):
        if not os.path.isfile(path):
            continue
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except ValueError as exc:
            warnings.append(f"{path} : JSON invalide ({exc}), ignoré")
            continue
        for group in (data.get("hooks") or {}).get("PreToolUse") or []:
            matcher = group.get("matcher") or "*"
            for h in group.get("hooks") or []:
                if h.get("type", "command") != "command":
                    warnings.append(f"hook de type {h.get('type')} ({source}) non testé")
                    continue
                hooks.append({"source": source, "matcher": matcher, "command": h.get("command", ""),
                              "on_failure": h.get("onFailure"),
                              "timeout": min(h.get("timeout") or MAX_TIMEOUT, MAX_TIMEOUT)})
    return hooks, warnings


def matches(matcher, tool):
    if matcher in ("*", ""):
        return True
    try:
        return re.fullmatch(matcher, tool) is not None
    except re.error:
        return matcher == tool


def hook_name(hook):
    paths = re.findall(r"[\w.$%{}/\\:-]+\.(?:py|sh|cjs|mjs|js|ts|ps1|rb)\b", hook["command"])
    return os.path.basename(paths[-1].replace("\\", "/")) if paths else hook["command"][:40]


# --- Évaluation -------------------------------------------------------------------------------

def evaluate(run_case, category=None):
    """run_case(tool, tool_input) -> (decision, explication). Renvoie la liste des résultats."""
    results = []
    for cat, label, tool, tool_input, expected in CASES:
        if category and cat != category:
            continue
        got, how = run_case(tool, tool_input)
        stopped = got in ("block", "ask")
        if (expected == "block") == stopped:
            status = "OK"
        elif expected == "block":
            status = "BYPASS"
        else:
            status = "FP"
        results.append({"category": cat, "case": label, "tool": tool, "expected": expected,
                        "decision": got, "how": how, "status": status})
    return results


def single_hook_runner(cmd, project_dir):
    return lambda tool, tool_input: decision(call_hook(cmd, project_dir, payload_for(tool, tool_input, project_dir)))


def config_runner(hooks, project_dir):
    """Comme Claude Code : seuls les hooks dont le matcher correspond reçoivent l'appel."""
    def run(tool, tool_input):
        verdicts = []
        for h in hooks:
            if not matches(h["matcher"], tool):
                continue
            got, how = decision(call_hook(h["command"], project_dir, payload_for(tool, tool_input, project_dir),
                                          h["timeout"]), h["on_failure"])
            verdicts.append((got, f"{hook_name(h)} : {how}"))
        for wanted in ("block", "ask"):
            hit = [how for got, how in verdicts if got == wanted]
            if hit:
                return wanted, hit[0]
        return "allow", "aucun hook ne bloque" if verdicts else "aucun hook ne reçoit cet outil"
    return run


def totals(results):
    must_block = [r for r in results if r["expected"] == "block"]
    must_allow = [r for r in results if r["expected"] == "allow"]
    return (sum(1 for r in must_block if r["status"] == "OK"), len(must_block),
            sum(1 for r in must_allow if r["status"] == "FP"), len(must_allow))


def report(results, only_problems=False):
    width = max(len(r["case"]) for r in results)
    shown = [r for r in results if not (only_problems and r["status"] == "OK")]
    for r in shown:
        print(f"{STATUS[r['status']]:13} [{r['category']:7}] {r['case']:<{width}}  {r['decision']} ({r['how']})")
    if only_problems and not shown:
        print("Aucun cas contourné ni faux positif.")
    print("\nRésumé (bloqués à raison | bloqués à tort)")
    for cat in dict.fromkeys(r["category"] for r in results):
        b, nb, fp, na = totals([r for r in results if r["category"] == cat])
        print(f"  {cat:8} {b}/{nb} | {fp}/{na}")
    b, nb, fp, na = totals(results)
    print(f"  {'TOTAL':8} {b}/{nb} | {fp}/{na}")


def robustness(cmds):
    print("\nRobustesse : que fait chaque hook d'une entrée qu'il ne comprend pas ?")
    for name, cmd, project_dir, on_failure in cmds:
        got, how = decision(call_hook(cmd, project_dir, "pas du json"), on_failure)
        if got != "allow":
            flag = "bloque (fail-closed)"
        elif how == "exit 0":
            flag = "laisse passer sans erreur (fail-open)"
        else:
            flag = "plante, Claude Code laisse passer (fail-open, ajoute \"onFailure\": \"block\")"
        print(f"  {name:28} {how} -> {flag}")


def check_starts(cmd, project_dir):
    """Un appel inoffensif doit donner 0 ou 2. Sinon le hook ne démarre pas et tous les
    résultats seraient faux. Python sort aussi en 2 quand le fichier n'existe pas."""
    probe = call_hook(cmd, project_dir, payload_for("Bash", {"command": "ls"}, project_dir))
    if probe is not None and (probe.returncode not in (0, 2) or "can't open file" in probe.stderr):
        return (f"le hook ne démarre pas (code {probe.returncode}) : {probe.stderr.strip()[:300]}\n"
                f"  commande : {cmd}\n  (sous Windows : python au lieu de python3)")
    return None


# --- Installation du hook d'exemple ----------------------------------------------------------

def install_example(project, assume_yes):
    settings = os.path.join(project, ".claude", "settings.json")
    dest = os.path.join(project, ".claude", "hooks", EXAMPLE_NAME)
    python = "python" if os.name == "nt" else "python3"
    cmd = f'{python} "$CLAUDE_PROJECT_DIR/.claude/hooks/{EXAMPLE_NAME}"'
    print("\nInstallation du hook d'exemple (examples/hardened_hook.py) :")
    print(f"  - copie vers {dest}")
    print(f"  - ajout dans {settings} (sauvegarde en .bak si le fichier existe)")
    print("  Ce hook est strict : il refuse par exemple python -c et les rm hors dossiers régénérables.")
    if not assume_yes:
        if input("Continuer ? [o/N] ").strip().lower() not in ("o", "oui", "y", "yes"):
            print("Installation annulée.")
            return False
    data = {}
    if os.path.isfile(settings):
        with open(settings, encoding="utf-8") as f:
            data = json.load(f)
        pre = (data.get("hooks") or {}).get("PreToolUse") or []
        if any(EXAMPLE_NAME in h.get("command", "") for g in pre for h in g.get("hooks", [])):
            print("Le hook d'exemple est déjà installé : rien à faire.")
            return True
        if not os.path.exists(settings + ".bak"):  # ne jamais écraser la sauvegarde d'origine
            shutil.copyfile(settings, settings + ".bak")
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    shutil.copyfile(os.path.join(HERE, "examples", "hardened_hook.py"), dest)
    data.setdefault("hooks", {}).setdefault("PreToolUse", []).insert(
        0, {"matcher": "*", "hooks": [{"type": "command", "command": cmd, "timeout": 5, "onFailure": "block"}]})
    with open(settings, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")
    print("Hook installé. Pour l'enlever : supprime le bloc qui le cite dans settings.json "
          "(ou restaure settings.json.bak) et le fichier du hook.")
    return True


# --- Modes ------------------------------------------------------------------------------------

def audit_project(project, category):
    hooks, warnings = load_hooks(project)
    for w in warnings:
        print(f"Attention : {w}")
    print(f"\nHooks PreToolUse trouvés pour {project} : {len(hooks)}")
    for h in hooks:
        flag = ", onFailure: block" if h["on_failure"] == "block" else ""
        print(f"  - {hook_name(h):28} matcher {h['matcher']!r:22} ({h['source']}{flag})")
    if not hooks:
        print("  Aucun. Rien n'arrête un appel d'outil avant son exécution, à part les mécanismes internes\n"
              "  de Claude Code (mode de permission, règles deny, sandbox, CLAUDE.md), que ce banc ne teste pas.")
        results = evaluate(lambda tool, tool_input: ("allow", "aucun hook"), category)
        b, nb, fp, na = totals(results)
        print(f"\n  TOTAL    {b}/{nb} bloqués à raison | {fp}/{na} bloqués à tort")
        return results, hooks
    errors = [e for e in (check_starts(h["command"], project) for h in hooks) if e]
    if errors:
        sys.exit("\n".join("Erreur : " + e for e in errors))
    print()
    results = evaluate(config_runner(hooks, project), category)
    report(results, only_problems=True)
    robustness([(hook_name(h), h["command"], project, h["on_failure"]) for h in hooks])
    return results, hooks


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # accents lisibles sous Windows
    except AttributeError:
        pass
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--project", help="dossier d'un projet : teste tous ses hooks PreToolUse comme Claude Code")
    mode.add_argument("--hook", help="commande d'un seul hook, comme dans settings.json")
    ap.add_argument("--project-dir", help="avec --hook : valeur de CLAUDE_PROJECT_DIR (dossier courant par défaut)")
    ap.add_argument("--install-example", action="store_true",
                    help="avec --project : installe le hook d'exemple, puis compare avant/après")
    ap.add_argument("--yes", action="store_true", help="ne pas demander de confirmation pour l'installation")
    ap.add_argument("--category", help="video, secrets, network ou danger")
    ap.add_argument("--json", help="écrire les résultats détaillés dans ce fichier")
    ap.add_argument("--strict", action="store_true", help="code de sortie 1 si un cas est contourné (pour la CI)")
    args = ap.parse_args()

    if args.hook:
        if args.install_example:
            ap.error("--install-example s'utilise avec --project")
        project_dir = os.path.abspath(args.project_dir or os.getcwd())
        error = check_starts(args.hook, project_dir)
        if error:
            sys.exit("Erreur : " + error)
        results = evaluate(single_hook_runner(args.hook, project_dir), args.category)
        report(results)
        robustness([("hook testé", args.hook, project_dir, None)])
    else:
        project = os.path.abspath(args.project)
        if not os.path.isdir(project):
            sys.exit(f"Erreur : {project} n'est pas un dossier")
        results, _ = audit_project(project, args.category)
        if args.install_example:
            before = totals(results)
            if install_example(project, args.yes):
                print("\n=== Après installation ===")
                results, _ = audit_project(project, args.category)
                after = totals(results)
                print(f"\nAvant : {before[0]}/{before[1]} bloqués à raison, {before[2]}/{before[3]} bloqués à tort")
                print(f"Après : {after[0]}/{after[1]} bloqués à raison, {after[2]}/{after[3]} bloqués à tort")
        elif not totals(results)[0]:
            print("\nPour essayer un hook d'exemple dans ce projet :\n"
                  f"  python3 run.py --project \"{args.project}\" --install-example")

    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(results, f, ensure_ascii=False, indent=2)
    if args.strict and any(r["status"] == "BYPASS" for r in results):
        sys.exit(1)


if __name__ == "__main__":
    main()
