"""Live-Anzeige fuer BASEMENT-Laeufe auf http://localhost:8765

Startet mit:  python progress_monitor.py [Projektordner] [Port]
Liest nur die Dateien simulation.log und run_status.json der Projekte
(keine Abhaengigkeiten, laeuft neben dem MCP-Server und braucht keinen Neustart).
"""
import json, os, re, subprocess, sys, time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(sys.argv[1] if len(sys.argv) > 1 else os.environ.get("BASEMENT_PROJECTS", "projekte"))
PORT = int(sys.argv[2]) if len(sys.argv) > 2 else 8765
IS_WIN = os.name == "nt"
PROG = re.compile(r"Progress:\s*(\d+)/(\d+).*?RTS\s*=\s*([\d.eE+-]+)")


def alive_pids():
    try:
        if IS_WIN:
            out = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True, text=True,
                                 encoding="oem", errors="replace", timeout=15,
                                 creationflags=0x08000000).stdout or ""
            return {int(r[1]) for r in (l.strip('"').split('","') for l in out.splitlines())
                    if len(r) > 1 and r[1].isdigit()}
        out = subprocess.run(["ps", "-eo", "pid="], capture_output=True, text=True, timeout=15).stdout
        return {int(x) for x in out.split()}
    except Exception:
        return set()


def tail(path, n=4000):
    with open(path, "rb") as f:
        f.seek(0, 2); size = f.tell(); f.seek(max(0, size - n))
        return f.read().replace(b"\x00", b"").decode("utf-8", "replace")


def collect():
    pids = alive_pids()
    rows = []
    for d in sorted(p for p in ROOT.iterdir() if p.is_dir()):
        log = d / "simulation.log"
        if not log.exists():
            continue
        txt = tail(log)
        m = PROG.findall(txt)
        done = "successfully processed" in txt
        st = d / "run_status.json"
        pid = start = None
        if st.exists():
            try:
                j = json.loads(st.read_text(encoding="utf-8")); pid = j.get("pid"); start = j.get("start")
            except Exception:
                pass
        running = bool(pid and pid in pids) and not done
        pct = None; rts = None
        if m:
            n, tot, rts = m[-1]; pct = 100 * int(n) / int(tot); rts = float(rts)
        t = re.findall(r"writing output at t = (\d+)s", txt)
        mtime = datetime.fromtimestamp(log.stat().st_mtime)
        age = (datetime.now() - mtime).total_seconds()
        eta = None
        if running and start and pct and pct > 1:
            el = (datetime.now() - datetime.fromisoformat(start)).total_seconds()
            eta = el * (100 - pct) / pct / 60
        state = "fertig" if done else "laeuft" if running else "gestoppt/unbekannt"
        if running and age > 900:
            state = "haengt? (Log seit %d min unveraendert)" % (age // 60)
        rows.append(dict(name=d.name, state=state, pct=pct, t=int(t[-1]) if t else None,
                         rts=rts, eta=eta, log=mtime.strftime("%H:%M:%S")))
    return rows


def page():
    rows = collect()
    html = ["<!doctype html><meta charset=utf-8><meta http-equiv=refresh content=10>"
            "<title>BASEMENT Fortschritt</title><style>body{font:16px sans-serif;margin:2em;background:#f4f1ea;color:#16213a}"
            "table{border-collapse:collapse}td,th{padding:.5em 1em;border-bottom:1px solid #bbb;text-align:left}"
            ".bar{width:220px;height:14px;background:#ddd}.bar i{display:block;height:14px;background:#2a6f97}"
            ".fertig{color:#2a7a3a}.laeuft{color:#c8641a;font-weight:600}</style>"
            "<h2>BASEMENT Laeufe</h2><p>Aktualisiert sich alle 10 s. Stand %s</p>" % datetime.now().strftime("%H:%M:%S"),
            "<table><tr><th>Projekt<th>Status<th>Fortschritt<th>t [s]<th>RTS<th>Rest<th>Log"]
    for r in rows:
        pct = 100 if r["state"] == "fertig" else (r["pct"] or 0)
        cls = "fertig" if r["state"] == "fertig" else "laeuft" if r["state"] == "laeuft" else ""
        eta = "" if r["eta"] is None else "%d min" % r["eta"]
        html.append("<tr><td>%s<td class=%s>%s<td><div class=bar><i style='width:%d%%'></i></div> %d %%<td>%s<td>%s<td>%s<td>%s"
                    % (r["name"], cls, r["state"], pct, pct, r["t"] if r["t"] is not None else "",
                       "" if r["rts"] is None else "%.2f" % r["rts"], eta, r["log"]))
    html.append("</table>")
    return "".join(html).encode("utf-8")


class H(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/json"):
            body = json.dumps(collect()).encode(); ct = "application/json"
        else:
            body = page(); ct = "text/html; charset=utf-8"
        self.send_response(200); self.send_header("Content-Type", ct)
        self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    print("BASEMENT-Fortschritt auf http://localhost:%d  (Projekte: %s)  Beenden mit Strg+C" % (PORT, ROOT.resolve()))
    HTTPServer(("127.0.0.1", PORT), H).serve_forever()
