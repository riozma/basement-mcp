"""Traegt den BASEMENT-Server in die Config von Claude Desktop ein.

Aufruf (im geklonten Repo):   uv run basement-mcp install
Optionen:
  --config PFAD      claude_desktop_config.json, falls nicht automatisch gefunden
  --projects ORDNER  Projektordner (mehrere mit ; bzw. : trennen)
  --basement-bin ORDNER   bin-Ordner von BASEMENT, falls nicht automatisch gefunden
  --from-git URL     Server per uvx direkt von GitHub starten statt aus diesem Ordner

Die Config wird vorher als claude_desktop_config.backup.json gesichert.
Andere Server in der Config bleiben unveraendert.
"""

import argparse
import glob
import json
import os
import shutil
import sys
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parents[2]  # .../src/basement_mcp -> Repo


def config_candidates() -> list[Path]:
    c: list[str] = []
    if sys.platform == "win32":
        appdata, local = os.environ.get("APPDATA", ""), os.environ.get("LOCALAPPDATA", "")
        c.append(os.path.join(appdata, "Claude", "claude_desktop_config.json"))
        # Microsoft-Store-Version
        c += glob.glob(os.path.join(local, "Packages", "Claude_*", "LocalCache",
                                    "Roaming", "Claude", "claude_desktop_config.json"))
        # Neuere Versionen mit eigenem Datenordner pro Konto
        c += glob.glob(os.path.join(local, "Claude-Data", "*", "claude_desktop_config.json"))
    elif sys.platform == "darwin":
        c.append(os.path.expanduser(
            "~/Library/Application Support/Claude/claude_desktop_config.json"))
    else:
        c.append(os.path.expanduser("~/.config/Claude/claude_desktop_config.json"))
    return [Path(p) for p in c]


def find_config(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit)
    found = [p for p in config_candidates() if p.exists()]
    if len(found) == 1:
        return found[0]
    if not found:
        sys.exit("claude_desktop_config.json nicht gefunden. In Claude Desktop "
                 "Einstellungen > Entwickler > Config bearbeiten oeffnen, dann den "
                 "Pfad mit --config angeben.\nGesucht in:\n  "
                 + "\n  ".join(map(str, config_candidates())))
    # Mehrere: die zuletzt geaenderte ist meist die aktive
    found.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    print("Mehrere Configs gefunden, nehme die zuletzt geaenderte:")
    for p in found:
        print(f"  {'->' if p == found[0] else '  '} {p}")
    print("Falls das die falsche ist: mit --config PFAD die richtige angeben.\n")
    return found[0]


def build_entry(args) -> dict:
    if args.from_git:
        uvx = shutil.which("uvx") or "uvx"
        entry = {"command": uvx,
                 "args": ["--from", f"git+{args.from_git}", "basement-mcp"]}
    else:
        uv = shutil.which("uv")
        if uv is None:
            sys.exit("uv nicht im PATH gefunden. Installation: https://docs.astral.sh/uv/")
        entry = {"command": uv,
                 "args": ["--directory", str(REPO_DIR), "run", "basement-mcp"]}
    env = {}
    if args.projects:
        env["BASEMENT_PROJECTS"] = args.projects
    if args.basement_bin:
        env["BASEMENT_BIN"] = args.basement_bin
    if env:
        entry["env"] = env
    return entry


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="basement-mcp install", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config")
    ap.add_argument("--projects")
    ap.add_argument("--basement-bin")
    ap.add_argument("--from-git", metavar="URL")
    ap.add_argument("--name", default="basement", help="Name des Eintrags (Standard: basement)")
    args = ap.parse_args(argv)

    config_path = find_config(args.config)
    print(f"Config: {config_path}")
    text = config_path.read_text(encoding="utf-8") if config_path.exists() else "{}"
    config = json.loads(text or "{}")
    if config_path.exists():
        backup = config_path.with_name("claude_desktop_config.backup.json")
        shutil.copy2(config_path, backup)
        print(f"Sicherung: {backup}")

    entry = build_entry(args)
    config.setdefault("mcpServers", {})[args.name] = entry
    config_path.parent.mkdir(parents=True, exist_ok=True)
    # json.dumps verdoppelt Backslashes in Windows-Pfaden automatisch
    config_path.write_text(json.dumps(config, indent=2, ensure_ascii=False), encoding="utf-8")

    print("\nEingetragen:")
    print(json.dumps({args.name: entry}, indent=2))
    others = [k for k in config["mcpServers"] if k != args.name]
    print("\nAndere Server in der Config:", ", ".join(others) or "keine")
    print("\nJetzt Claude Desktop ganz beenden (auch im Tray) und neu starten.")


if __name__ == "__main__":
    main()
