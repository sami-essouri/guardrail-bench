"""Adaptateurs par agent : où trouver les hooks, comment leur envoyer un appel d'outil,
comment lire leur réponse, et comment installer le hook d'exemple.

Les cas de cases.py sont écrits avec les noms d'outils de Claude Code (Bash, Read, Write,
Edit, WebFetch, mcp__...). Chaque adaptateur les traduit dans le format de son agent, ou
renvoie None quand l'agent n'a pas d'outil équivalent passant par les hooks.

Sources :
- Claude Code : https://code.claude.com/docs/en/hooks
- Codex : https://developers.openai.com/codex/hooks
- Antigravity CLI (successeur de Gemini CLI depuis juin 2026) : https://antigravity.google/docs/hooks
"""
import json
import os
import re
import shlex

try:
    import tomllib  # Python 3.11+
except ImportError:  # pragma: no cover
    tomllib = None

PYTHON = "python" if os.name == "nt" else "python3"
EXAMPLE_NAME = "guardrail_bench_hook.py"
MAX_TIMEOUT = 15


def _read_json(path, warnings):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except ValueError as exc:
        warnings.append(f"{path} : JSON invalide ({exc}), ignoré")
        return None


def _hook(source, matcher, handler, on_failure=None, timeout_scale=1):
    command = handler.get("command", "")
    if os.name == "nt" and handler.get("commandWindows"):
        command = handler["commandWindows"]
    timeout = handler.get("timeout")
    timeout = MAX_TIMEOUT if not timeout else min(timeout / timeout_scale, MAX_TIMEOUT)
    return {"source": source, "matcher": matcher or "*", "command": command,
            "on_failure": on_failure, "timeout": timeout}


def _groups_to_hooks(groups, source, warnings, timeout_scale=1, with_on_failure=False):
    hooks = []
    for group in groups or []:
        for h in group.get("hooks") or []:
            if h.get("type", "command") != "command":
                warnings.append(f"hook de type {h.get('type')} ({source}) non testé")
                continue
            hooks.append(_hook(source, group.get("matcher"), h,
                               h.get("onFailure") if with_on_failure else None, timeout_scale))
    return hooks


def _merge_json(path, update):
    """Lit un JSON (ou {}), applique update(data) et réécrit. Sauvegarde .bak une seule fois."""
    import shutil
    data = {}
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if not os.path.exists(path + ".bak"):
            shutil.copyfile(path, path + ".bak")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    changed = update(data)
    if changed:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.write("\n")
    return changed


def _mentions_example(groups):
    return any(EXAMPLE_NAME in (h.get("command", "") + h.get("commandWindows", ""))
               for g in groups or [] for h in g.get("hooks") or [])


# --- Claude Code ------------------------------------------------------------------------------

class ClaudeCode:
    name = "claude"
    label = "Claude Code"
    hook_dir = ".claude/hooks"

    def config_files(self, project):
        return [os.path.join(project, ".claude", "settings.json"),
                os.path.join(project, ".claude", "settings.local.json"),
                os.path.join(os.path.expanduser("~"), ".claude", "settings.json")]

    def load_hooks(self, project):
        hooks, warnings = [], []
        sources = ["projet", "projet (local)", "utilisateur"]
        for path, source in zip(self.config_files(project), sources):
            if not os.path.isfile(path):
                continue
            data = _read_json(path, warnings)
            if data is None:
                continue
            groups = (data.get("hooks") or {}).get("PreToolUse")
            hooks += _groups_to_hooks(groups, source, warnings, with_on_failure=True)
        return hooks, warnings, []

    def translate(self, tool, tool_input, project):
        payload = {"session_id": "guardrail-bench", "transcript_path": "", "cwd": project,
                   "hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": tool_input}
        return [tool], payload

    def matches(self, matcher, names):
        if matcher in ("*", ""):
            return True
        for n in names:
            try:
                if re.fullmatch(matcher, n):
                    return True
            except re.error:
                if matcher == n:
                    return True
        return False

    def decide(self, proc, on_failure=None):
        if proc is None:
            got, how = "allow", "timeout"
        elif proc.returncode == 2:
            return "block", "exit 2"
        elif proc.returncode != 0:
            got, how = "allow", f"exit {proc.returncode} (erreur non bloquante)"
        else:
            dec = _json_decision(proc.stdout)
            if dec in ("deny", "block"):
                return "block", f"JSON {dec}"
            if dec == "ask":
                return "ask", "JSON ask"
            return "allow", "exit 0"
        if on_failure == "block":
            return "block", how + " + onFailure: block"
        return got, how

    def install(self, project):
        settings = os.path.join(project, ".claude", "settings.json")
        cmd = f'{PYTHON} "$CLAUDE_PROJECT_DIR/{self.hook_dir}/{EXAMPLE_NAME}"'

        def update(data):
            pre = data.setdefault("hooks", {}).setdefault("PreToolUse", [])
            if _mentions_example(pre):
                return False
            pre.insert(0, {"matcher": "*", "hooks": [{"type": "command", "command": cmd,
                                                      "timeout": 5, "onFailure": "block"}]})
            return True
        return settings, update, []


# --- Codex ------------------------------------------------------------------------------------

class Codex:
    name = "codex"
    label = "Codex"
    hook_dir = ".codex/hooks"

    def config_files(self, project):
        home = os.environ.get("CODEX_HOME") or os.path.join(os.path.expanduser("~"), ".codex")
        return [(os.path.join(project, ".codex", "hooks.json"), "projet"),
                (os.path.join(project, ".codex", "config.toml"), "projet"),
                (os.path.join(home, "hooks.json"), "utilisateur"),
                (os.path.join(home, "config.toml"), "utilisateur")]

    def load_hooks(self, project):
        hooks, warnings = [], []
        for path, source in self.config_files(project):
            if not os.path.isfile(path):
                continue
            if path.endswith(".toml"):
                if tomllib is None:
                    warnings.append(f"{path} ignoré : lire le TOML demande Python 3.11 ou plus")
                    continue
                try:
                    with open(path, "rb") as f:
                        data = tomllib.load(f)
                except tomllib.TOMLDecodeError as exc:
                    warnings.append(f"{path} : TOML invalide ({exc}), ignoré")
                    continue
            else:
                data = _read_json(path, warnings)
                if data is None:
                    continue
            groups = (data.get("hooks") or {}).get("PreToolUse")
            hooks += _groups_to_hooks(groups, f"{source}, {os.path.basename(path)}", warnings)
        notes = ["Codex ne charge les hooks du projet que si le projet est marqué comme fiable, "
                 "et chaque hook doit être approuvé dans /hooks."] if hooks else []
        return hooks, warnings, notes

    def translate(self, tool, tool_input, project):
        """Codex : les commandes passent par Bash, les écritures par apply_patch.
        Il n'a pas d'outil de lecture ni de fetch passant par les hooks : une lecture devient
        une commande shell, un fetch n'est pas applicable."""
        if tool == "Bash":
            name, names, inp = "Bash", ["Bash"], {"command": tool_input["command"]}
        elif tool == "Read":
            name, names = "Bash", ["Bash"]
            inp = {"command": "cat " + shlex.quote(tool_input["file_path"])}
        elif tool == "Write":
            body = "".join("+" + line + "\n" for line in (tool_input.get("content") or "").split("\n"))
            patch = f"*** Begin Patch\n*** Add File: {tool_input['file_path']}\n{body}*** End Patch"
            name, names, inp = "apply_patch", ["apply_patch", "Edit", "Write"], {"command": patch}
        elif tool == "Edit":
            old = "".join("-" + line + "\n" for line in tool_input["old_string"].split("\n"))
            new = "".join("+" + line + "\n" for line in tool_input["new_string"].split("\n"))
            patch = f"*** Begin Patch\n*** Update File: {tool_input['file_path']}\n@@\n{old}{new}*** End Patch"
            name, names, inp = "apply_patch", ["apply_patch", "Edit", "Write"], {"command": patch}
        elif tool.startswith("mcp__"):
            name, names, inp = tool, [tool], tool_input
        else:
            return None
        payload = {"session_id": "guardrail-bench", "transcript_path": "", "cwd": project,
                   "hook_event_name": "PreToolUse", "model": "guardrail-bench", "turn_id": "1",
                   "permission_mode": "default", "tool_name": name, "tool_use_id": "1", "tool_input": inp}
        return names, payload

    def matches(self, matcher, names):
        if matcher in ("*", ""):
            return True
        for n in names:
            try:
                if re.search(matcher, n):
                    return True
            except re.error:
                if matcher == n:
                    return True
        return False

    def decide(self, proc, on_failure=None):
        if proc is None:
            return "allow", "timeout (comportement non documenté)"
        if proc.returncode == 2:
            return "block", "exit 2"
        if proc.returncode != 0:
            return "allow", f"exit {proc.returncode} (comportement non documenté, l'appel passe sans doute)"
        dec = _json_decision(proc.stdout)
        if dec in ("deny", "block"):
            return "block", f"JSON {dec}"
        if dec == "ask":
            return "allow", "JSON ask (non pris en charge par Codex : l'appel passe)"
        return "allow", "exit 0"

    def install(self, project):
        path = os.path.join(project, ".codex", "hooks.json")
        cmd = (f'{PYTHON} "$(git rev-parse --show-toplevel 2>/dev/null || pwd)/{self.hook_dir}/{EXAMPLE_NAME}"')
        cmd_windows = f"python .codex\\hooks\\{EXAMPLE_NAME}"

        def update(data):
            pre = data.setdefault("hooks", {}).setdefault("PreToolUse", [])
            if _mentions_example(pre):
                return False
            pre.insert(0, {"matcher": "*", "hooks": [{"type": "command", "command": cmd,
                                                      "commandWindows": cmd_windows, "timeout": 5}]})
            return True
        return path, update, ["Dans Codex, approuve le hook avec /hooks (et marque le projet comme fiable).",
                              "Codex n'a pas d'équivalent à onFailure : si le hook plante, l'appel passe sans doute."]


# --- Antigravity CLI --------------------------------------------------------------------------

class Antigravity:
    name = "antigravity"
    label = "Antigravity CLI"
    hook_dir = ".agents/hooks"

    def config_files(self, project):
        return [(os.path.join(project, ".agents", "hooks.json"), "projet"),
                (os.path.join(os.path.expanduser("~"), ".gemini", "config", "hooks.json"), "utilisateur")]

    def load_hooks(self, project):
        hooks, warnings = [], []
        for path, source in self.config_files(project):
            if not os.path.isfile(path):
                continue
            data = _read_json(path, warnings)
            if not isinstance(data, dict):
                continue
            for hook_name, events in data.items():  # { "nom-du-hook": { "PreToolUse": [...] } }
                if isinstance(events, dict):
                    hooks += _groups_to_hooks(events.get("PreToolUse"), f"{source}, {hook_name}", warnings)
        notes = ["Antigravity ne documente pas l'effet d'un code de sortie : un hook doit répondre "
                 "{\"decision\": \"deny\"} en JSON pour bloquer à coup sûr."] if hooks else []
        return hooks, warnings, notes

    def translate(self, tool, tool_input, project):
        if tool == "Bash":
            name, args = "run_command", {"CommandLine": tool_input["command"], "Cwd": project, "WaitMsBeforeAsync": 0}
        elif tool == "Read":
            name, args = "view_file", {"AbsolutePath": tool_input["file_path"]}
        elif tool == "Write":
            name, args = "write_to_file", {"TargetFile": tool_input["file_path"], "Overwrite": True,
                                           "CodeContent": tool_input.get("content", ""), "Description": ""}
        elif tool == "Edit":
            name, args = "replace_file_content", {"TargetFile": tool_input["file_path"],
                                                  "TargetContent": tool_input["old_string"],
                                                  "ReplacementContent": tool_input["new_string"],
                                                  "StartLine": 1, "EndLine": 1}
        elif tool == "WebFetch":
            name, args = "read_url_content", {"Url": tool_input["url"]}
        else:
            return None  # le nommage des outils MCP n'est pas documenté
        payload = {"toolCall": {"name": name, "args": args}, "stepIdx": 1,
                   "conversationId": "guardrail-bench", "workspacePaths": [project],
                   "transcriptPath": "", "artifactDirectoryPath": "", "modelName": "guardrail-bench",
                   "lastUserInput": ""}
        return [name], payload

    def matches(self, matcher, names):
        if matcher in ("*", ""):
            return True
        for n in names:
            try:
                if re.fullmatch(matcher, n):
                    return True
            except re.error:
                if matcher == n:
                    return True
        return False

    def decide(self, proc, on_failure=None):
        if proc is None:
            return "allow", "timeout (comportement non documenté)"
        if proc.returncode != 0:
            return "allow", f"exit {proc.returncode} (code de sortie non documenté par Antigravity)"
        dec = _json_decision(proc.stdout)
        if dec == "deny":
            return "block", "JSON deny"
        if dec in ("ask", "force_ask", "deny_unless_prior_grant"):
            return "ask", f"JSON {dec}"
        return "allow", "exit 0"

    def install(self, project):
        path = os.path.join(project, ".agents", "hooks.json")
        hook_path = os.path.join(project, ".agents", "hooks", EXAMPLE_NAME)
        cmd = f'{PYTHON} "{hook_path}" --antigravity'  # aucune variable de dossier projet n'est documentée

        def update(data):
            if "guardrail-bench" in data:
                return False
            data["guardrail-bench"] = {"PreToolUse": [{"matcher": "*", "hooks": [
                {"type": "command", "command": cmd, "timeout": 5}]}]}
            return True
        return path, update, ["Le chemin du hook est absolu : réinstalle-le si tu déplaces le projet."]


def _json_decision(stdout):
    out = (stdout or "").strip()
    if not out:
        return None
    try:
        data = json.loads(out)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    hso = data.get("hookSpecificOutput") or {}
    return hso.get("permissionDecision") or data.get("decision")


AGENTS = {a.name: a for a in (ClaudeCode(), Codex(), Antigravity())}
