"""BASEMENT-MCP-Server.

Bietet Claude Tools an, um BASEMENT v4 (BASEHPC / BASEplane 2D) zu bedienen:
Projekte verwalten, Setup-Dateien lesen und aendern, Netz pruefen,
Setup / Simulation / Export starten und Resultate aus HDF5 auswerten.

Aufbau der Datei:
  1. Einstellungen und Hilfsfunktionen
  2. Tools: Projekte und Dateien
  3. Tools: Netz (.2dm)
  4. Tools: Rechnen (Setup, Simulation, Export)
  5. Tools: Resultate (HDF5)
"""

import functools
import json
import logging
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

try:
    from mcp.server.fastmcp import FastMCP as Server
except ImportError:
    from mcp.server import MCPServer as Server

# stdout ist der Kanal zu Claude -> Logs nur nach stderr.
logging.basicConfig(stream=sys.stderr, level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("basement-mcp")

# ---------------------------------------------------------------------------
# 1. Einstellungen und Hilfsfunktionen
# ---------------------------------------------------------------------------

PACKAGE_DIR = Path(__file__).resolve().parent
# Mitgelieferte Vorlagen (nur zum Kopieren, hier wird nie gerechnet)
TEMPLATE_ROOT = PACKAGE_DIR / "examples"


def _find_basement_bin() -> Path | None:
    """Sucht den bin-Ordner von BASEMENT.

    Reihenfolge: Umgebungsvariable BASEMENT_BIN, dann PATH, dann die
    Standard-Installationsorte (neueste Version zuerst).
    """
    if os.environ.get("BASEMENT_BIN"):
        return Path(os.environ["BASEMENT_BIN"])
    on_path = shutil.which("BMv4_setup")
    if on_path:
        return Path(on_path).parent
    patterns = []
    for env in ("ProgramFiles", "ProgramW6432", "LOCALAPPDATA"):
        if os.environ.get(env):
            patterns.append(Path(os.environ[env]).glob("BASEMENT*/bin"))
            patterns.append(Path(os.environ[env]).glob("Programs/BASEMENT*/bin"))
    patterns.append(Path("/opt").glob("basement*/bin"))
    patterns.append(Path("/usr/local").glob("basement*/bin"))
    found = sorted({p for g in patterns for p in g if p.is_dir()}, reverse=True)
    return found[0] if found else None


BASEMENT_BIN = _find_basement_bin()

# Ordner, in denen BASEMENT-Projekte liegen duerfen. Mehrere Ordner mit
# os.pathsep trennen (Windows ';', macOS/Linux ':').
# Jeder Unterordner mit einer model.json gilt als Projekt.
# Neue Projekte (create_project) landen im ersten Ordner.
PROJECT_ROOTS = [Path(p).expanduser() for p in
                 os.environ.get("BASEMENT_PROJECTS", "").split(os.pathsep) if p] \
    or [Path.home() / "basement-projects"]
NEW_PROJECT_ROOT = PROJECT_ROOTS[0]

# Windows: kein schwarzes Konsolenfenster fuer jeden BASEMENT-Aufruf
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# Laufende Simulationen dieses Server-Prozesses: Projektname -> Popen
_running: dict[str, subprocess.Popen] = {}

IS_WINDOWS = os.name == "nt"

MONITOR_PORT = 8765


def _ensure_monitor() -> str:
    """Startet die Fortschrittsseite (progress_monitor.py), falls sie noch nicht laeuft.
    Gibt die URL zurueck (oder '' bei Fehler)."""
    import socket
    url = f"http://localhost:{MONITOR_PORT}"
    try:
        with socket.create_connection(("127.0.0.1", MONITOR_PORT), timeout=0.5):
            return url
    except OSError:
        pass
    script = Path(__file__).with_name("progress_monitor.py")
    if not script.exists():
        return ""
    flags = NO_WINDOW
    if IS_WINDOWS:
        flags |= getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    try:
        subprocess.Popen([sys.executable, str(script), str(PROJECT_ROOTS[0]), str(MONITOR_PORT)],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, creationflags=flags,
                         start_new_session=not IS_WINDOWS)
    except Exception:
        return ""
    time.sleep(1.0)
    return url



def _basement_processes() -> list[tuple[int, str]]:
    """Alle laufenden BASEMENT-Rechenprozesse auf dem Rechner: [(pid, name)].

    BMv4_simulation startet je nach Backend ein Kind (z.B. das OpenMP-Binary).
    Dieses Kind rechnet weiter, auch wenn der Starter oder dieser Server
    beendet wird. Darum hier nach Prozessnamen suchen, nicht nur in _running.
    """
    try:
        if IS_WINDOWS:
            out = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True,
                                 text=True, encoding="oem", errors="replace",
                                 timeout=20, creationflags=NO_WINDOW).stdout or ""
            rows = [line.strip().strip('"').split('","') for line in out.splitlines() if line.strip()]
            procs = [(int(r[1]), r[0]) for r in rows if len(r) > 1 and r[1].isdigit()]
        else:
            out = subprocess.run(["ps", "-eo", "pid=,stat=,comm="], capture_output=True,
                                 text=True, timeout=20).stdout
            procs = [(int(a), c) for a, st, c in (line.split(None, 2) for line in out.splitlines()
                                                  if line.strip()) if not st.startswith("Z")]
    except (OSError, subprocess.SubprocessError):
        return []
    return [(pid, name) for pid, name in procs
            if name.lower().startswith("bmv4_simulation")]


def _pid_alive(pid: int) -> bool:
    if IS_WINDOWS:
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                             capture_output=True, text=True, encoding="oem",
                             errors="replace", timeout=20,
                             creationflags=NO_WINDOW).stdout or ""
        return f'"{pid}"' in out
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    try:  # Zombie (beendet, aber noch nicht abgeholt) zaehlt als tot
        return Path(f"/proc/{pid}/stat").read_text().split()[2] != "Z"
    except OSError:
        return True


def _kill_tree(pid: int) -> None:
    """Beendet einen Prozess samt allen Unterprozessen."""
    if IS_WINDOWS:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True,
                       timeout=30, creationflags=NO_WINDOW)
    else:
        import signal
        try:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
        except OSError:
            pass


def _run_state(project: str, d: Path) -> tuple[str, int | None]:
    """Zustand eines Laufs: ('running'|'finished'|'failed'|'unknown'|'none', pid).

    Nutzt zuerst den Prozess aus dieser Server-Sitzung, sonst die PID aus
    run_status.json. So bleibt ein Lauf sichtbar, auch wenn Claude Desktop
    (und damit der Server) neu gestartet wurde.
    """
    proc = _running.get(project)
    if proc is not None:
        rc = proc.poll()
        if rc is None:
            return "running", proc.pid
        return ("finished" if rc == 0 else "failed"), proc.pid
    status_file = d / "run_status.json"
    if not status_file.exists():
        return "none", None
    pid = json.loads(status_file.read_text(encoding="utf-8")).get("pid")
    if pid and _pid_alive(pid):
        return "running", pid
    log_txt = _tail(d / "simulation.log", 5)
    if "successfully processed" in log_txt:
        return "finished", pid
    return "unknown", pid

mcp = Server("basement")


def tool(fn):
    """Wie @mcp.tool(), aber Fehler kommen als lesbarer Text bei Claude an.

    Ohne das meldet das SDK nur 'Error executing tool ...' und Claude
    weiss nicht, was schiefging (z.B. 'setup.h5 fehlt').
    """
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception as e:
            log.exception("Fehler in %s", fn.__name__)
            return f"FEHLER in {fn.__name__}: {type(e).__name__}: {e}"
    return mcp.tool()(wrapper)


def _exe(name: str) -> Path:
    if BASEMENT_BIN is None:
        raise FileNotFoundError(
            "BASEMENT nicht gefunden. Umgebungsvariable BASEMENT_BIN auf den "
            "bin-Ordner setzen, z.B. C:\\Program Files\\BASEMENT 4.3.0\\bin")
    exe = BASEMENT_BIN / f"{name}.exe"
    if not exe.exists():
        exe = BASEMENT_BIN / name  # Linux
    if not exe.exists():
        raise FileNotFoundError(f"BASEMENT-Programm nicht gefunden: {exe}")
    return exe


def _all_projects() -> dict[str, Path]:
    found: dict[str, Path] = {}
    for root in PROJECT_ROOTS:
        if not root.is_dir():
            continue
        for model in sorted(root.rglob("model.json")):
            if ".venv" in model.parts:
                continue
            found.setdefault(model.parent.name, model.parent)
    return found


def _project(name: str) -> Path:
    """Projektname -> Ordner. Nur Ordner unter PROJECT_ROOTS sind erlaubt."""
    projects = _all_projects()
    if name in projects:
        return projects[name]
    raise ValueError(f"Projekt '{name}' nicht gefunden. Vorhanden: "
                     f"{', '.join(projects) or 'keine'}")


def _safe_file(project_dir: Path, filename: str) -> Path:
    """Verhindert, dass ein Dateiname aus dem Projektordner hinauszeigt."""
    path = (project_dir / filename).resolve()
    if project_dir.resolve() not in path.parents and path != project_dir.resolve():
        raise ValueError("Dateiname muss innerhalb des Projektordners liegen.")
    return path


def _backup(path: Path) -> Path | None:
    if not path.exists():
        return None
    bdir = path.parent / "_backup"
    bdir.mkdir(exist_ok=True)
    target = bdir / f"{path.stem}_{datetime.now():%Y%m%d_%H%M%S}{path.suffix}"
    shutil.copy2(path, target)
    return target


def _tail(path: Path, lines: int = 30) -> str:
    if not path.exists():
        return "(keine Logdatei)"
    text = path.read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(text[-lines:])


def _run_blocking(project_dir: Path, args: list[str], logname: str,
                  timeout: int = 600) -> str:
    """Startet ein BASEMENT-Programm, wartet, schreibt Ausgabe ins Log."""
    log.info("Starte %s in %s", args, project_dir)
    t0 = time.time()
    result = subprocess.run(args, cwd=project_dir, capture_output=True,
                            text=True, timeout=timeout,
                            creationflags=NO_WINDOW)
    out = (result.stdout + "\n" + result.stderr).strip()
    (project_dir / logname).write_text(out, encoding="utf-8")
    status = "OK" if result.returncode == 0 else f"FEHLER (Exit-Code {result.returncode})"
    lines = out.splitlines()
    shown = "\n".join(lines[-40:])
    return (f"{status} nach {time.time() - t0:.1f} s\nBefehl: {' '.join(args)}\n"
            f"Log: {project_dir / logname}\n--- letzte Zeilen ---\n{shown}")


# ---------------------------------------------------------------------------
# 2. Tools: Projekte und Dateien
# ---------------------------------------------------------------------------

@tool
def basement_version() -> str:
    """Gibt die installierte BASEMENT-Version zurueck.

    Nutze dieses Tool, wenn der Benutzer fragt, welche BASEMENT-Version
    installiert ist oder ob BASEMENT gefunden wird.
    """
    exe = _exe("BMv4_setup")
    r = subprocess.run([str(exe), "-v"], capture_output=True, text=True,
                       timeout=30, creationflags=NO_WINDOW)
    return (r.stdout + r.stderr).strip() or f"Keine Ausgabe (Exit {r.returncode})"


@tool
def list_projects() -> str:
    """Listet alle BASEMENT-Projekte (Ordner mit model.json) und ihren Zustand.

    Zeigt pro Projekt, ob setup.h5, results.h5 und results.xdmf existieren und
    ob gerade eine Simulation laeuft. Erster Schritt, wenn unklar ist, welche
    Projekte es gibt.
    """
    projects = _all_projects()
    if not projects:
        return ("Keine Projekte gefunden. Gesucht in:\n" + "\n".join(map(str, PROJECT_ROOTS))
                + "\nTipp: create_project('kanal', 'kanal') legt ein Beispielprojekt an.")
    rows = []
    for name, d in projects.items():
        flags = [f for f in ("setup.h5", "results.h5", "results.xdmf") if (d / f).exists()]
        running = _run_state(name, d)[0] == "running"
        rows.append(f"- {name}: {d}\n    vorhanden: {', '.join(flags) or 'nur Eingabedateien'}"
                    f"{'  [SIMULATION LAEUFT]' if running else ''}")
    return "\n".join(rows)


@tool
def create_project(name: str, template: str = "kanal") -> str:
    """Legt ein neues Projekt als Kopie eines bestehenden Projekts oder einer Vorlage an.

    Kopiert nur Eingabedateien (json, 2dm, txt usw.), keine Resultate.
    Neue Projekte landen im ersten Projektordner (siehe list_projects).
    template: Name eines vorhandenen Projekts oder einer mitgelieferten
    Vorlage (list_templates). Beispiel: create_project('kanal_k25', 'kanal').
    """
    projects = _all_projects()
    if name in projects:
        return f"Projekt '{name}' existiert schon."
    if template in projects:
        src = projects[template]
    elif (TEMPLATE_ROOT / template / "model.json").exists():
        src = TEMPLATE_ROOT / template
    else:
        return (f"Vorlage '{template}' nicht gefunden. Projekte: "
                f"{', '.join(projects) or 'keine'}; Vorlagen: {', '.join(_templates())}")
    dst = NEW_PROJECT_ROOT / name
    dst.mkdir(parents=True)
    copied = []
    for f in src.iterdir():
        if f.is_file() and f.suffix.lower() not in (".h5", ".xdmf", ".log"):
            shutil.copy2(f, dst / f.name)
            copied.append(f.name)
    return f"Projekt '{name}' angelegt in {dst}\nKopiert: {', '.join(copied)}"


def _templates() -> list[str]:
    return sorted(p.parent.name for p in TEMPLATE_ROOT.glob("*/model.json"))


@tool
def list_templates() -> str:
    """Listet die mitgelieferten Beispielmodelle, aus denen create_project Projekte macht."""
    return "Vorlagen: " + (", ".join(_templates()) or "keine")


@tool
def list_files(project: str) -> str:
    """Listet alle Dateien eines Projekts mit Groesse und Aenderungszeit."""
    d = _project(project)
    rows = []
    for f in sorted(d.rglob("*")):
        if f.is_file() and "_backup" not in f.parts:
            st = f.stat()
            rows.append(f"{f.relative_to(d)}  {st.st_size/1024:.1f} KB  "
                        f"{datetime.fromtimestamp(st.st_mtime):%Y-%m-%d %H:%M}")
    return f"{d}\n" + "\n".join(rows)


@tool
def read_file(project: str, filename: str, max_lines: int = 200) -> str:
    """Liest eine Textdatei des Projekts (model.json, simulation.json,
    results.json, Ganglinien .txt, Logs, Anfang einer .2dm).

    Fuer HDF5-Resultate stattdessen results_info / summarize_results nutzen.
    """
    path = _safe_file(_project(project), filename)
    if path.suffix.lower() == ".h5":
        return "HDF5 ist binaer. Nutze results_info oder summarize_results."
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    extra = f"\n... ({len(lines) - max_lines} weitere Zeilen)" if len(lines) > max_lines else ""
    return "\n".join(lines[:max_lines]) + extra


@tool
def write_file(project: str, filename: str, content: str) -> str:
    """Schreibt eine Textdatei im Projekt komplett neu (z.B. eine ganze
    simulation.json oder eine Zufluss-Ganglinie).

    Die alte Version wird vorher in den Unterordner _backup kopiert.
    JSON-Dateien werden vor dem Speichern auf gueltige Syntax geprueft.
    Fuer einzelne Werte lieber set_parameter verwenden.
    """
    path = _safe_file(_project(project), filename)
    if path.suffix.lower() == ".json":
        json.loads(content)  # wirft Fehler bei ungueltigem JSON
    backup = _backup(path)
    path.write_text(content, encoding="utf-8")
    return f"Geschrieben: {path}" + (f"\nSicherung: {backup}" if backup else "")


@tool
def set_parameter(project: str, filename: str, path: str, value: str) -> str:
    """Aendert einen einzelnen Wert in einer JSON-Datei des Projekts.

    path: Punkt-getrennter Pfad, Listenelemente mit Index, z.B.
      'SETUP.BASEHPC.BASEPLANE_2D.HYDRAULICS.FRICTION.default_friction'
      'SIMULATION.TIME.end'
      'SETUP.BASEHPC.BASEPLANE_2D.HYDRAULICS.BOUNDARY.STANDARD.0.slope'
    value: als JSON geschrieben, also 25, 0.005, "dry", [1,2] oder {"a":1}.
    Die alte Datei wird nach _backup kopiert. Gibt alten und neuen Wert zurueck.
    """
    file = _safe_file(_project(project), filename)
    data = json.loads(file.read_text(encoding="utf-8"))
    keys = path.split(".")
    node = data
    for k in keys[:-1]:
        node = node[int(k)] if isinstance(node, list) else node[k]
    last = keys[-1]
    if isinstance(node, list):
        last = int(last)
    old = node[last] if (isinstance(node, list) or last in node) else "(neu)"
    try:
        new = json.loads(value)
    except json.JSONDecodeError:
        new = value  # unquotierter Text
    node[last] = new
    backup = _backup(file)
    file.write_text(json.dumps(data, indent=4, ensure_ascii=False), encoding="utf-8")
    return f"{filename}: {path}\n  alt: {json.dumps(old)}\n  neu: {json.dumps(new)}\nSicherung: {backup}"


# ---------------------------------------------------------------------------
# 3. Tools: Netz (.2dm)
# ---------------------------------------------------------------------------

def _read_2dm(path: Path):
    nodes, elems, strings = {}, [], {}
    cur: list[int] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        p = line.split()
        if not p:
            continue
        if p[0] == "ND":
            nodes[int(p[1])] = (float(p[2]), float(p[3]), float(p[4]))
        elif p[0] in ("E3T", "E4Q"):
            n = 3 if p[0] == "E3T" else 4
            elems.append(([int(x) for x in p[2:2 + n]], int(p[2 + n]) if len(p) > 2 + n else 0))
        elif p[0] == "NS":
            for tok in p[1:]:
                try:
                    v = int(tok)
                except ValueError:
                    strings[tok] = cur
                    cur = []
                    break
                cur.append(abs(v))
    return nodes, elems, strings


@tool
def mesh_info(project: str) -> str:
    """Kennzahlen des Rechennetzes (.2dm aus model.json): Anzahl Knoten und
    Elemente, Ausdehnung, Hoehenbereich, Materialindizes (REGIONDEF) und
    Nodestrings (STRINGDEF) mit Laenge. Gut zum Pruefen, ob Netz und
    model.json zusammenpassen.
    """
    d = _project(project)
    model = json.loads((d / "model.json").read_text(encoding="utf-8"))
    mesh_name = model["SETUP"]["BASEHPC"]["BASEPLANE_2D"]["GEOMETRY"]["mesh_file"]
    nodes, elems, strings = _read_2dm(_safe_file(d, mesh_name))
    xs, ys, zs = zip(*nodes.values())
    mats: dict[int, int] = {}
    for _, m in elems:
        mats[m] = mats.get(m, 0) + 1
    out = [f"Netz: {mesh_name}",
           f"Knoten: {len(nodes)}, Elemente: {len(elems)}",
           f"x: {min(xs):.2f} bis {max(xs):.2f}  y: {min(ys):.2f} bis {max(ys):.2f}",
           f"z: {min(zs):.3f} bis {max(zs):.3f}",
           "Materialindizes: " + ", ".join(f"{k} ({v} Elemente)" for k, v in sorted(mats.items()))]
    for name, ids in strings.items():
        pts = [nodes[i] for i in ids]
        length = sum(((a[0]-b[0])**2 + (a[1]-b[1])**2) ** 0.5 for a, b in zip(pts, pts[1:]))
        out.append(f"Nodestring '{name}': {len(ids)} Knoten, Laenge {length:.2f} m")
    geo = model["SETUP"]["BASEHPC"]["BASEPLANE_2D"]["GEOMETRY"]
    want = [s["name"] for s in geo.get("STRINGDEF", [])]
    missing = [w for w in want if w not in strings]
    if missing:
        out.append(f"WARNUNG: STRINGDEF verlangt {missing}, fehlt im Netz.")
    return "\n".join(out)


# ---------------------------------------------------------------------------
# 4. Tools: Rechnen
# ---------------------------------------------------------------------------

@tool
def run_setup(project: str) -> str:
    """Schritt 1 von 3: BMv4_setup liest model.json + Netz und schreibt setup.h5.

    Laeuft meist in Sekunden. Fehler in model.json oder im Netz zeigen sich hier.
    """
    d = _project(project)
    return _run_blocking(d, [str(_exe("BMv4_setup")), "model.json", "-o", "setup.h5"],
                         "setup.log", timeout=600)


@tool
def run_simulation(project: str, backend: str = "omp", threads: int = 4,
                   single_precision: bool = False) -> str:
    """Schritt 2 von 3: startet BMv4_simulation im Hintergrund.

    Braucht setup.h5 (vorher run_setup). Kehrt sofort zurueck; den Fortschritt
    mit simulation_status abfragen, abbrechen mit stop_simulation.
    backend: seq, omp (CPU parallel), cuda, cudaC, cudaO (GPU).
    threads: Anzahl CPU-Threads fuer omp.
    """
    d = _project(project)
    state, pid = _run_state(project, d)
    if state == "running":
        return f"Simulation fuer '{project}' laeuft schon (PID {pid})."
    if not (d / "setup.h5").exists():
        return "setup.h5 fehlt. Zuerst run_setup ausfuehren."
    others = _basement_processes()
    warn = ""
    if others:
        warn = (f"\nACHTUNG: Es rechnen schon {len(others)} BASEMENT-Prozesse "
                f"(PID {', '.join(str(p) for p, _ in others)}). Sie teilen sich die "
                f"CPU-Kerne ({os.cpu_count()} logische Kerne), jeder Lauf wird langsamer. "
                "Siehe running_simulations.")
    args = [str(_exe("BMv4_simulation")), "simulation.json", "setup.h5",
            "-o", "results.h5", "-b", backend, "-n", str(threads), "-p"]
    if single_precision:
        args.append("-s")
    logfile = open(d / "simulation.log", "w", encoding="utf-8")
    proc = subprocess.Popen(args, cwd=d, stdout=logfile, stderr=subprocess.STDOUT,
                            creationflags=NO_WINDOW, start_new_session=not IS_WINDOWS)
    _running[project] = proc
    (d / "run_status.json").write_text(json.dumps({
        "pid": proc.pid, "start": datetime.now().isoformat(timespec="seconds"),
        "args": args}, indent=2), encoding="utf-8")
    sim = json.loads((d / "simulation.json").read_text(encoding="utf-8"))
    t = sim["SIMULATION"]["TIME"]
    return (f"Simulation gestartet (PID {proc.pid}), Backend {backend}, {threads} Threads.\n"
            f"Simulierte Zeit {t['start']} bis {t['end']} s, Ausgabe alle {t['out']} s.\n"
            f"Fortschritt live im Browser: {_ensure_monitor() or '(Fortschrittsseite nicht gestartet)'}\n"
            f"oder mit simulation_status('{project}').{warn}")


@tool
def simulation_status(project: str, log_lines: int = 15) -> str:
    """Zeigt, ob die Simulation eines Projekts laeuft oder fertig ist,
    wie lange sie schon laeuft und die letzten Zeilen des Logs."""
    d = _project(project)
    status_file = d / "run_status.json"
    info = json.loads(status_file.read_text()) if status_file.exists() else {}
    state = {"running": "LAEUFT", "finished": "FERTIG", "failed": "ABGEBROCHEN/FEHLER",
             "unknown": "BEENDET (nicht erfolgreich abgeschlossen, Log pruefen)",
             "none": "noch nie gestartet"}[_run_state(project, d)[0]]
    elapsed = ""
    if info.get("start"):
        sec = (datetime.now() - datetime.fromisoformat(info["start"])).total_seconds()
        elapsed = f", gestartet {info['start']} (vor {sec/60:.1f} min)"
    res = d / "results.h5"
    res_txt = f"\nresults.h5: {res.stat().st_size/1e6:.2f} MB" if res.exists() else ""
    return f"Status: {state}{elapsed}{res_txt}\n--- simulation.log ---\n{_tail(d / 'simulation.log', log_lines)}"


@tool
def stop_simulation(project: str) -> str:
    """Bricht eine laufende Simulation ab, samt allen Unterprozessen.

    Findet den Lauf auch nach einem Neustart des Servers (PID aus run_status.json).
    """
    d = _project(project)
    state, pid = _run_state(project, d)
    if state != "running" or pid is None:
        return "Keine laufende Simulation fuer dieses Projekt."
    _kill_tree(pid)
    proc = _running.get(project)
    if proc is not None:
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
    for _ in range(10):  # taskkill/killpg brauchen einen Moment
        still = _pid_alive(pid)
        if not still:
            break
        time.sleep(0.5)
    return (f"Simulation '{project}' abgebrochen (PID {pid} mit Unterprozessen)."
            if not still else f"PID {pid} laeuft noch. stop_all_simulations versuchen.")


@tool
def running_simulations() -> str:
    """Zeigt alle BASEMENT-Rechenprozesse auf dem Rechner und welchem Projekt
    sie gehoeren (soweit bekannt). Findet auch Laeufe, die nach einem Neustart
    oder einem unvollstaendigen Abbruch weiterrechnen."""
    procs = _basement_processes()
    if not procs:
        return "Keine BASEMENT-Simulation laeuft."
    owner = {}
    for name, d in _all_projects().items():
        state, pid = _run_state(name, d)
        if state == "running" and pid:
            owner[pid] = name
    rows = [f"- PID {pid} {pname}: {owner.get(pid, 'Projekt unbekannt (Unterprozess oder fremder Lauf)')}"
            for pid, pname in procs]
    return (f"{len(procs)} BASEMENT-Prozesse, {os.cpu_count()} logische Kerne:\n"
            + "\n".join(rows))


@tool
def stop_all_simulations() -> str:
    """Beendet ALLE laufenden BASEMENT-Simulationen auf dem Rechner
    (auch verwaiste Unterprozesse). Fuer Aufraeumen, wenn running_simulations
    unbekannte Prozesse zeigt."""
    procs = _basement_processes()
    for pid, _ in procs:
        _kill_tree(pid)
    time.sleep(1)
    left = _basement_processes()
    return (f"{len(procs)} Prozesse beendet." if not left
            else f"{len(procs) - len(left)} beendet, noch aktiv: {left}")


@tool
def export_results(project: str) -> str:
    """Schritt 3 von 3: BMv4_results wandelt results.h5 gemaess results.json
    in results.xdmf um (zum Ansehen in QGIS oder ParaView)."""
    d = _project(project)
    if not (d / "results.h5").exists():
        return "results.h5 fehlt. Zuerst run_simulation und warten bis fertig."
    return _run_blocking(d, [str(_exe("BMv4_results")), "results.json", "results.h5",
                             "-o", "results.xdmf"], "results.log", timeout=600)


@tool
def run_all(project: str, threads: int = 4, max_wait_s: int = 240) -> str:
    """Setup, Simulation und Export hintereinander fuer kleine Modelle.

    Wartet hoechstens max_wait_s Sekunden auf die Simulation. Dauert sie
    laenger, laeuft sie weiter; dann simulation_status und export_results
    spaeter selbst aufrufen.
    """
    out = ["== Setup ==", run_setup(project)]
    if not out[-1].startswith("OK"):
        return "\n".join(out)
    out += ["== Simulation ==", run_simulation(project, threads=threads)]
    proc = _running.get(project)
    t0 = time.time()
    while proc is not None and proc.poll() is None and time.time() - t0 < max_wait_s:
        time.sleep(2)
    out.append(simulation_status(project, log_lines=8))
    if proc is not None and proc.poll() == 0:
        out += ["== Export ==", export_results(project)]
    return "\n".join(out)


@tool
def read_log(project: str, which: str = "simulation", lines: int = 60) -> str:
    """Letzte Zeilen eines Logs: which = setup, simulation oder results."""
    return _tail(_project(project) / f"{which}.log", lines)


# ---------------------------------------------------------------------------
# 5. Tools: Resultate (HDF5)
# ---------------------------------------------------------------------------

def _h5(project: str, filename: str = "results.h5"):
    import h5py  # erst hier importieren: Server startet schneller
    path = _safe_file(_project(project), filename)
    if not path.exists():
        raise FileNotFoundError(f"{filename} fehlt.")
    return h5py.File(path, "r")


@tool
def results_info(project: str, filename: str = "results.h5", max_items: int = 120) -> str:
    """Zeigt die Struktur einer HDF5-Datei (results.h5 oder setup.h5):
    alle Gruppen und Datensaetze mit Form und Datentyp, plus Attribute der
    obersten Ebene. Erster Schritt, um zu sehen, welche Variablen und
    Zeitschritte vorhanden sind.
    """
    import h5py
    rows: list[str] = []
    with _h5(project, filename) as f:
        for k, v in f.attrs.items():
            rows.append(f"@{k} = {v}")

        def visit(name, obj):
            if len(rows) >= max_items:
                return
            if isinstance(obj, h5py.Dataset):
                rows.append(f"{name}  {obj.shape} {obj.dtype}")
            else:
                rows.append(f"{name}/  ({len(obj)} Eintraege)")
        f.visititems(visit)
    if len(rows) >= max_items:
        rows.append(f"... gekuerzt nach {max_items} Eintraegen")
    return "\n".join(rows)


# Aufbau von results.h5 (BASEMENT 4.3, BASEHPC), am Kanalmodell nachgeschaut:
#   RESULTS/CellsAll/HydState/<0000000..>  (Zellen, 3): [Wasserspiegel, q_x, q_y]
#       q = spezifischer Abfluss h*u in m2/s; Attribut 't' = Zeit in s
#   RESULTS/CellsAll/BottomEl/<..>          (Zellen, 1): Sohlhoehe
#   RESULTS/CellsAll/Friction/<..>          (Zellen, 1): Rauheit
#   RESULTS/NodeStrg/HydState/<..>          (Nodestrings, 7), Namen in NodeStrg/StrNames
#   CellsAll/Topology (Zellen, 3) und NodesAll/Coordnts (Knoten, 3): Netz
# Wassertiefe und Geschwindigkeit sind nicht gespeichert, sie werden berechnet.

VARIABLES = {
    "water_surface": "Wasserspiegel [m u. M.]",
    "water_depth": "Wassertiefe h = Wasserspiegel - Sohle [m]",
    "bottom_elevation": "Sohlhoehe [m u. M.]",
    "spec_discharge": "Betrag spezifischer Abfluss |q| [m2/s]",
    "q_x": "spezifischer Abfluss in x [m2/s]",
    "q_y": "spezifischer Abfluss in y [m2/s]",
    "flow_velocity_abs": "Fliessgeschwindigkeit |q|/h [m/s] (0 in trockenen Zellen)",
    "froude": "Froude-Zahl |u|/sqrt(g h) [-]",
    "friction": "Rauheitsbeiwert",
}


def _steps(f) -> list[tuple[str, float]]:
    g = f["RESULTS/CellsAll/HydState"]
    return [(k, float(g[k].attrs.get("t", i))) for i, k in enumerate(sorted(g))]


def _cell_var(f, variable: str, key: str):
    import numpy as np
    hyd = f[f"RESULTS/CellsAll/HydState/{key}"][()]
    bot = f[f"RESULTS/CellsAll/BottomEl/{key}"][()][:, 0]
    hmin = float(f["Parameters/MinWaterDepth"][()].ravel()[0]) if "Parameters/MinWaterDepth" in f else 1e-3
    wse, qx, qy = hyd[:, 0], hyd[:, 1], hyd[:, 2]
    h = np.maximum(wse - bot, 0.0)
    q = np.hypot(qx, qy)
    wet = h > hmin
    u = np.where(wet, q / np.where(wet, h, 1.0), 0.0)
    values = {
        "water_surface": wse, "water_depth": h, "bottom_elevation": bot,
        "spec_discharge": q, "q_x": qx, "q_y": qy, "flow_velocity_abs": u,
        "froude": np.where(wet, u / np.sqrt(9.81 * np.where(wet, h, 1.0)), 0.0),
    }
    if variable == "friction":
        return f[f"RESULTS/CellsAll/Friction/{key}"][()][:, 0], wet
    if variable not in values:
        raise ValueError(f"Unbekannte Variable '{variable}'. Moeglich: {', '.join(VARIABLES)}")
    return values[variable], wet


@tool
def list_result_variables() -> str:
    """Listet die Variablen, die summarize_results und results_at_point
    auswerten koennen, mit Einheit."""
    return "\n".join(f"{k}: {v}" for k, v in VARIABLES.items())


@tool
def summarize_results(project: str, variable: str = "water_depth",
                      timestep: int = -1) -> str:
    """Statistik einer Resultatvariable ueber alle Zellen fuer einen
    Ausgabezeitschritt: Min, Max, Mittel (nur nasse Zellen) und Anteil nasser
    Zellen. timestep: Index der Ausgabe, -1 = letzte, 0 = Anfangszustand.
    Variablen: siehe list_result_variables (z.B. water_depth, flow_velocity_abs,
    froude, water_surface, spec_discharge).
    """
    import numpy as np
    with _h5(project) as f:
        steps = _steps(f)
        key, t = steps[timestep]
        data, wet = _cell_var(f, variable, key)
        sel = data[wet] if variable not in ("bottom_elevation", "friction") and wet.any() else data
        return (f"{variable} bei t = {t:g} s (Ausgabe {steps.index((key, t))} von {len(steps) - 1})\n"
                f"Zellen: {data.size}, davon nass: {wet.sum()} ({wet.mean() * 100:.1f} %)\n"
                f"Min {np.min(sel):.4f}  Max {np.max(sel):.4f}  Mittel {np.mean(sel):.4f}"
                + ("  (nur nasse Zellen)" if sel is not data else ""))


@tool
def results_at_point(project: str, x: float, y: float,
                     variable: str = "water_depth") -> str:
    """Zeitreihe einer Variable in der Zelle, die dem Punkt (x, y) am
    naechsten liegt, ueber alle Ausgabezeitschritte."""
    import numpy as np
    with _h5(project) as f:
        topo = f["CellsAll/Topology"][()]
        xyz = f["NodesAll/Coordnts"][()]
        base = 1 if topo.min() >= 1 else 0
        centers = xyz[topo - base, :2].mean(axis=1)
        i = int(np.argmin(((centers - [x, y]) ** 2).sum(axis=1)))
        rows = [f"Zelle {i}, Mittelpunkt ({centers[i, 0]:.2f}, {centers[i, 1]:.2f}), {variable}:"]
        for key, t in _steps(f):
            data, _ = _cell_var(f, variable, key)
            rows.append(f"  t = {t:8g} s: {data[i]:.4f}")
    return "\n".join(rows)


@tool
def nodestring_results(project: str, timestep: int = -1) -> str:
    """Rohwerte an den Nodestrings (z.B. Inflow, Outflow) fuer einen
    Ausgabezeitschritt. Pro Nodestring 7 Werte aus RESULTS/NodeStrg/HydState.
    Hinweis: Die Bedeutung der Spalten ist in der Doku nicht beschrieben;
    beim Kanalmodell ist Spalte 1 am Inflow der vorgegebene Abfluss Q.
    """
    with _h5(project) as f:
        g = f["RESULTS/NodeStrg/HydState"]
        keys = sorted(g)
        key = keys[timestep]
        names = [n.decode() if isinstance(n, bytes) else str(n) for n in f["NodeStrg/StrNames"][()]]
        data = g[key][()]
        t = float(g[key].attrs.get("t", 0))
        rows = [f"t = {t:g} s, Spalten 0..6"]
        for n, r in zip(names, data):
            rows.append(f"{n:>12}: " + "  ".join(f"{v:9.4f}" for v in r))
    return "\n".join(rows)


def main() -> None:
    """Einstiegspunkt.  basement-mcp          -> startet den Server (stdio)
                       basement-mcp install  -> traegt ihn in Claude Desktop ein"""
    if len(sys.argv) > 1 and sys.argv[1] == "install":
        from basement_mcp.install import main as install_main
        install_main(sys.argv[2:])
        return
    log.info("BASEMENT bin: %s | Projektordner: %s", BASEMENT_BIN,
             os.pathsep.join(map(str, PROJECT_ROOTS)))
    mcp.run()


if __name__ == "__main__":
    main()
