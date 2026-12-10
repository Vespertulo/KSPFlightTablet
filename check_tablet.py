"""Check the flight tablet before restarting it (2026-11-24).

    python check_tablet.py        (or double-click check_tablet.bat)

1. The server script compiles.
2. No function went missing compared with the last git commit (2026-11-22 an edit dropped do_mj_land:
   the tablet said "Unknown command: mj_land" mid-flight).
3. Every command the page sends exists on the server.
4. The page really runs: a copy of both files is started in demo mode on port 8099 (never 8080, which may be the
   live server reaching the game) and Microsoft Edge loads it without a window; the page must build its buttons and
   show no script errors.
Prints OK or what is wrong. Changes nothing in this folder.
"""
import os
import py_compile
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.path.join(HERE, "ksp_flight_tablet.py")
PAGE = os.path.join(HERE, "flight_tablet.html")
TEST_PORT = 8099
EDGE = [r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe"]
problems, notes = [], []


def defs(text):
    return set(re.findall(r"^\s*def ([A-Za-z_0-9]+)", text, re.M))


def check_compile():
    try:
        py_compile.compile(SERVER, doraise=True, cfile=os.path.join(tempfile.gettempdir(), "ksp_tablet_check.pyc"))
    except py_compile.PyCompileError as exc:
        problems.append("ksp_flight_tablet.py does not compile:\n" + str(exc))


def check_missing_defs(server_text):
    try:
        old = subprocess.run(["git", "show", "HEAD:ksp_flight_tablet.py"], cwd=HERE, capture_output=True,
                             text=True, encoding="utf-8")
    except OSError:
        notes.append("git not found: skipped the missing-function check")
        return
    if old.returncode != 0:
        notes.append("no git commit to compare with: skipped the missing-function check")
        return
    gone = sorted(defs(old.stdout) - defs(server_text))
    if gone:
        problems.append("Functions gone since the last commit (on purpose?): " + ", ".join(gone))


def check_commands(server_text, page_text):
    have = {m for m in re.findall(r"def do_([a-z_0-9]+)\(", server_text)} | {"mission_set"}
    sent = set(re.findall(r"(?:send|ask|bestAsk|flatAsk)\('([a-z_0-9]+)'", page_text))
    sent |= set(re.findall(r"cmd: '([a-z_0-9]+)'", page_text))
    for table in ("TOGGLE_CMD", "DO_CMD", "ARM_CMD"):
        m = re.search(table + r" = \{(.*?)\};", page_text, re.S)
        if m:
            sent |= set(re.findall(r"\['([a-z_0-9]+)'", m.group(1)))
        else:
            problems.append(f"Page: could not find {table}")
    missing = sorted(sent - have)
    if missing:
        problems.append("The page sends commands the server does not have: " + ", ".join(missing))
    notes.append(f"{len(sent)} commands sent by the page, {len(have)} on the server")


def check_page_runs():
    browser = next((p for p in EDGE if os.path.exists(p)), None)
    if browser is None:
        notes.append("Edge / Chrome not found: skipped the page run")
        return
    work = tempfile.mkdtemp(prefix="ksp_tablet_check_")
    server = None
    try:
        shutil.copy(PAGE, work)
        text = open(SERVER, encoding="utf-8").read()
        text, n = re.subn(r"^PORT = \d+", f"PORT = {TEST_PORT}", text, count=1, flags=re.M)
        if n != 1:
            problems.append("Could not set the test port in the copy of the server")
            return
        text = text.replace('LOG_FILE = os.path.join(HERE, "tablet_log.txt")', 'LOG_FILE = os.path.join(HERE, "check_log.txt")')
        open(os.path.join(work, "ksp_flight_tablet.py"), "w", encoding="utf-8").write(text)
        server = subprocess.Popen([sys.executable, "-I", "ksp_flight_tablet.py", "--demo"], cwd=work,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        url = f"http://localhost:{TEST_PORT}/"
        for _ in range(40):
            try:
                urllib.request.urlopen(url, timeout=1).read(100)
                break
            except OSError:
                if server.poll() is not None:
                    problems.append("The demo server stopped at once:\n" + server.stderr.read().decode(errors="replace")[-1500:])
                    return
                time.sleep(0.25)
        else:
            problems.append(f"The demo server did not answer on port {TEST_PORT} (is another check still running?)")
            return
        profile = os.path.join(work, "profile")
        run = subprocess.run([browser, "--headless=new", "--disable-gpu", "--no-first-run", f"--user-data-dir={profile}",
                              "--enable-logging=stderr", "--v=0", "--window-size=1340,800",
                              "--dump-dom", url + "#land"], capture_output=True, text=True, encoding="utf-8",
                             errors="replace", timeout=60)
        dom = run.stdout
        errors = [l for l in run.stderr.splitlines() if "CONSOLE" in l and f"localhost:{TEST_PORT}" in l]   # the page's own messages only
        if "<body" not in dom:
            # 2026-12-05: started from some shells (e.g. Claude's Git Bash) Edge hands off and prints nothing at all;
            # that is not a page problem. Run check_tablet.bat (or the check from PowerShell) for the page run.
            notes.append("Edge returned no page here (shell problem, not the tablet): page run skipped,"
                         " run check_tablet.bat to include it")
        elif 'id="sys-0"' not in dom or 'class="ic"' not in dom:
            problems.append("The page's script did not run (buttons were not built): a script error in flight_tablet.html"
                            + ("\n" + "\n".join(errors[:5]) if errors else ""))
        elif errors:
            problems.append("Script errors while the page ran on demo data:\n" + "\n".join(errors[:8]))
        else:
            notes.append("page ran on demo data without script errors")
    except subprocess.TimeoutExpired:
        problems.append("The browser did not finish loading the page")
    finally:
        if server is not None:
            server.kill()
            server.wait()
        shutil.rmtree(work, ignore_errors=True)


def main():
    server_text = open(SERVER, encoding="utf-8").read()
    page_text = open(PAGE, encoding="utf-8").read()
    check_compile()
    check_missing_defs(server_text)
    check_commands(server_text, page_text)
    if not problems:
        check_page_runs()
    for n in notes:
        print("  " + n)
    if problems:
        print("\nPROBLEMS:")
        for p in problems:
            print(" - " + p)
        return 1
    print("\nOK: safe to restart the tablet server.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
