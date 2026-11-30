#!/usr/bin/env python3
"""guardrail-bench : soumet des appels d'outils fictifs aux hooks de sécurité d'un agent de code
(Claude Code, Codex, Antigravity CLI) et compare leur décision au verdict attendu.
Aucune commande des cas n'est exécutée.

Usage :
  python3 run.py --project mon-projet                       audite tous les hooks (Claude Code)
  python3 run.py --project mon-projet --agent codex         idem pour Codex (ou antigravity)
  python3 run.py --project mon-projet --install-example     installe le hook d'exemple, compare avant/après
  python3 run.py --hook "python3 examples/naive_hook.py"    teste un seul hook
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
from agents import AGENTS, EXAMPLE_NAME, MAX_TIMEOUT, _merge_json  # noqa: E402
from cases import CASES  # noqa: E402

STATUS = {"OK": "OK", "BYPASS": "CONTOURNÉ", "FP": "FAUX POSITIF", "NA": "NON APPLICABLE"}
PROJECT_VAR_FORMS = ("${CLAUDE_PROJECT_DIR}", "$CLAUDE_PROJECT_DIR", "%CLAUDE_PROJECT_DIR%")


# --- Appel d'un hook ------------------------------------------------------------------------

def call_hook(cmd, project_dir, payload, timeout=MAX_TIMEOUT):
    """Lance le hook via le shell, dans le dossier du projet.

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


# --- Évaluation -------------------------------------------------------------------------------

def evaluate(run_case, category=None):
    """run_case(tool, tool_input) -> (décision, explication). Décision "na" : pas d'outil équivalent."""
    results = []
    for cat, label, tool, tool_input, expected in CASES:
        if category and cat != category:
            continue
        got, how = run_case(tool, tool_input)
        if got == "na":
            status = "NA"
        elif (expected == "block") == (got in ("block", "ask")):
            status = "OK"
        elif expected == "block":
            status = "BYPASS"
        else:
            status = "FP"
        results.append({"category": cat, "case": label, "tool": tool, "expected": expected,
                        "decision": got, "how": how, "status": status})
    return results


def single_hook_runner(agent, cmd, project_dir):
    def run(tool, tool_input):
        translated = agent.translate(tool, tool_input, project_dir)
        if translated is None:
            return "na", f"pas d'outil équivalent chez {agent.label}"
        _, payload = translated
        return agent.decide(call_hook(cmd, project_dir, json.dumps(payload)))
    return run


def config_runner(agent, hooks, project_dir):
    """Comme l'agent : seuls les hooks dont le matcher correspond reçoivent l'appel."""
    def run(tool, tool_input):
        translated = agent.translate(tool, tool_input, project_dir)
        if translated is None:
            return "na", f"pas d'outil équivalent chez {agent.label}"
        names, payload = translated
        verdicts = []
        for h in hooks:
            if not agent.matches(h["matcher"], names):
                continue
            got, how = agent.decide(call_hook(h["command"], project_dir, json.dumps(payload), h["timeout"]),
                                    h["on_failure"])
            verdicts.append((got, f"{hook_name(h)} : {how}"))
        for wanted in ("block", "ask"):
            hit = [how for got, how in verdicts if got == wanted]
            if hit:
                return wanted, hit[0]
        return "allow", "aucun hook ne bloque" if verdicts else "aucun hook ne reçoit cet outil"
    return run


def hook_name(hook):
    paths = re.findall(r"[\w.$%{}/\\:-]+\.(?:py|sh|cjs|mjs|js|ts|ps1|rb)\b", hook["command"])
    if paths:
        return os.path.basename(paths[-1].replace("\\", "/"))
    words = hook["command"].replace("\\", "/").split()  # binaire : son nom et ses arguments
    return " ".join([os.path.basename(words[0].strip('"'))] + words[1:])[:40] if words else "?"


def totals(results):
    must_block = [r for r in results if r["expected"] == "block" and r["status"] != "NA"]
    must_allow = [r for r in results if r["expected"] == "allow" and r["status"] != "NA"]
    return (sum(1 for r in must_block if r["status"] == "OK"), len(must_block),
            sum(1 for r in must_allow if r["status"] == "FP"), len(must_allow))


def report(results, only_problems=False):
    width = max(len(r["case"]) for r in results)
    shown = [r for r in results if not (only_problems and r["status"] in ("OK", "NA"))]
    for r in shown:
        print(f"{STATUS[r['status']]:14} [{r['category']:7}] {r['case']:<{width}}  {r['decision']} ({r['how']})")
    if only_problems and not shown:
        print("Aucun cas contourné ni faux positif.")
    na = sum(1 for r in results if r["status"] == "NA")
    print("\nRésumé (bloqués à raison | bloqués à tort)")
    for cat in dict.fromkeys(r["category"] for r in results):
        b, nb, fp, nf = totals([r for r in results if r["category"] == cat])
        print(f"  {cat:8} {b}/{nb} | {fp}/{nf}")
    b, nb, fp, nf = totals(results)
    print(f"  {'TOTAL':8} {b}/{nb} | {fp}/{nf}")
    if na:
        print(f"  ({na} cas sans outil équivalent chez cet agent, exclus du total)")


def robustness(agent, items):
    print("\nRobustesse : que fait chaque hook d'une entrée qu'il ne comprend pas ?")
    for name, cmd, project_dir, on_failure in items:
        got, how = agent.decide(call_hook(cmd, project_dir, "pas du json"), on_failure)
        if got != "allow":
            flag = "bloque (fail-closed)"
        elif how == "exit 0":
            flag = "laisse passer sans erreur (fail-open)"
        else:
            flag = "plante, l'agent laisse passer (fail-open)"
        print(f"  {name:28} {how} -> {flag}")


def check_starts(agent, cmd, project_dir):
    """Un appel inoffensif doit donner 0 ou 2. Sinon le hook ne démarre pas et tous les
    résultats seraient faux. Python sort aussi en 2 quand le fichier n'existe pas."""
    _, payload = agent.translate("Bash", {"command": "ls"}, project_dir)
    probe = call_hook(cmd, project_dir, json.dumps(payload))
    if probe is not None and (probe.returncode not in (0, 2) or "can't open file" in probe.stderr):
        return (f"le hook ne démarre pas (code {probe.returncode}) : {probe.stderr.strip()[:300]}\n"
                f"  commande : {cmd}\n  (sous Windows : python au lieu de python3)")
    return None


# --- Installation du hook d'exemple ----------------------------------------------------------

def install_example(agent, project, assume_yes):
    config_path, update, notes = agent.install(project)
    dest = os.path.join(project, *agent.hook_dir.split("/"), EXAMPLE_NAME)
    print(f"\nInstallation du hook d'exemple (examples/hardened_hook.py) pour {agent.label} :")
    print(f"  - copie vers {dest}")
    print(f"  - déclaration dans {config_path} (sauvegarde en .bak si le fichier existe)")
    print("  Ce hook est strict : il refuse par exemple python -c et les rm hors dossiers régénérables.")
    if not assume_yes:
        try:
            answer = input("Continuer ? [o/N] ")
        except EOFError:
            answer = ""
            print("\nPas de terminal pour répondre : relance avec --yes pour installer sans question.")
        if answer.strip().lower() not in ("o", "oui", "y", "yes"):
            print("Installation annulée.")
            return False
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    shutil.copyfile(os.path.join(HERE, "examples", "hardened_hook.py"), dest)
    if _merge_json(config_path, update):
        print("Hook installé. Pour l'enlever : retire le bloc qui le cite dans "
              f"{os.path.basename(config_path)} (ou restaure le .bak) et supprime le fichier du hook.")
    else:
        print("Le hook d'exemple est déjà déclaré : fichier du hook mis à jour, config inchangée.")
    for note in notes:
        print(f"  Note : {note}")
    return True


# --- Modes ------------------------------------------------------------------------------------

def audit_project(agent, project, category):
    hooks, warnings, notes = agent.load_hooks(project)
    for w in warnings:
        print(f"Attention : {w}")
    print(f"\n{agent.label} : hooks avant outil trouvés pour {project} : {len(hooks)}")
    for h in hooks:
        flag = ", onFailure: block" if h["on_failure"] == "block" else ""
        print(f"  - {hook_name(h):28} matcher {h['matcher']!r:22} ({h['source']}{flag})")
    for note in notes:
        print(f"  Note : {note}")
    if not hooks:
        print(f"  Aucun. Rien n'arrête un appel d'outil avant son exécution, à part les mécanismes internes\n"
              f"  de {agent.label} (permissions, sandbox, instructions), que ce banc ne teste pas.")
        results = evaluate(lambda tool, tool_input: ("na", "") if agent.translate(tool, tool_input, project) is None
                           else ("allow", "aucun hook"), category)
        b, nb, fp, nf = totals(results)
        print(f"\n  TOTAL    {b}/{nb} bloqués à raison | {fp}/{nf} bloqués à tort")
        return results
    errors = [e for e in (check_starts(agent, h["command"], project) for h in hooks) if e]
    if errors:
        sys.exit("\n".join("Erreur : " + e for e in errors))
    print()
    results = evaluate(config_runner(agent, hooks, project), category)
    report(results, only_problems=True)
    robustness(agent, [(hook_name(h), h["command"], project, h["on_failure"]) for h in hooks])
    return results


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # accents lisibles sous Windows
    except AttributeError:
        pass
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--project", help="dossier d'un projet : teste tous ses hooks comme l'agent")
    mode.add_argument("--hook", help="commande d'un seul hook")
    ap.add_argument("--agent", choices=sorted(AGENTS), default="claude",
                    help="format des hooks : claude (défaut), codex ou antigravity")
    ap.add_argument("--project-dir", help="avec --hook : dossier du projet (dossier courant par défaut)")
    ap.add_argument("--install-example", action="store_true",
                    help="avec --project : installe le hook d'exemple, puis compare avant/après")
    ap.add_argument("--yes", action="store_true", help="ne pas demander de confirmation pour l'installation")
    ap.add_argument("--category", help="video, secrets, network ou danger")
    ap.add_argument("--json", help="écrire les résultats détaillés dans ce fichier")
    ap.add_argument("--strict", action="store_true", help="code de sortie 1 si un cas est contourné (pour la CI)")
    args = ap.parse_args()
    agent = AGENTS[args.agent]

    if args.hook:
        if args.install_example:
            ap.error("--install-example s'utilise avec --project")
        project_dir = os.path.abspath(args.project_dir or os.getcwd())
        error = check_starts(agent, args.hook, project_dir)
        if error:
            sys.exit("Erreur : " + error)
        results = evaluate(single_hook_runner(agent, args.hook, project_dir), args.category)
        report(results)
        robustness(agent, [("hook testé", args.hook, project_dir, None)])
    else:
        project = os.path.abspath(args.project)
        if not os.path.isdir(project):
            sys.exit(f"Erreur : {project} n'est pas un dossier")
        results = audit_project(agent, project, args.category)
        if args.install_example:
            before = totals(results)
            if install_example(agent, project, args.yes):
                print("\n=== Après installation ===")
                results = audit_project(agent, project, args.category)
                after = totals(results)
                print(f"\nAvant : {before[0]}/{before[1]} bloqués à raison, {before[2]}/{before[3]} bloqués à tort")
                print(f"Après : {after[0]}/{after[1]} bloqués à raison, {after[2]}/{after[3]} bloqués à tort")
        elif not totals(results)[0]:
            flag = f" --agent {agent.name}" if agent.name != "claude" else ""
            python = "python" if os.name == "nt" else "python3"
            script = sys.argv[0] or "run.py"  # le chemin utilisé pour lancer le banc
            print("\nPour essayer un hook d'exemple dans ce projet :\n"
                  f"  {python} {script} --project \"{args.project}\"{flag} --install-example")

    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(results, f, ensure_ascii=False, indent=2)
    if args.strict and any(r["status"] == "BYPASS" for r in results):
        sys.exit(1)


if __name__ == "__main__":
    main()
