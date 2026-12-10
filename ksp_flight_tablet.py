"""KSP flight tablet: live telemetry in a browser on your tablet (Windows, KSP1 + kRPC).

Requires:  pip install krpc      (0.8, with the MechJeb service built in)
Game:      KSP 1.x with the kRPC mod, server started (default port 50000).

How it works
  * This script reads telemetry from KSP through kRPC and serves a web page.
  * Open the address it prints in Chrome on the tablet (same Wi-Fi as this PC).
  * Every page (Launch, Orbit, Map, Maneuver, Rendezvous, Docking, Reentry,
    Landing, Controls) shows live data, and the buttons send commands to the game.
  * Choices that belong to the flight (landing spot, guided rendezvous step, chosen
    docking port, Auto science, the tablet's deorbit node) are kept in
    tablet_mission.json, so a page reload or a server restart keeps them.
  * The MechJeb buttons need kRPC 0.8 (its MechJeb service) and MechJeb 2.15.4; without them they say so.
  * The first time you orbit a body, the script samples its biomes to draw a real
    map. That takes a minute or two and is then kept in the tablet_maps folder.
  * It keeps running if KSP closes and picks up again when it comes back.

Usage
  python ksp_flight_tablet.py              run the server
  python ksp_flight_tablet.py --demo       fake telemetry, to test the tablet without KSP
  python ksp_flight_tablet.py --port 8090  use another web port (default 8080)
  (The released KSPFlightTablet.exe takes the same options; it keeps its log, maps and mission file in PluginData.)
"""
import json
import math
import os
import re
import socket
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

VERSION = "1.0.0"        # release version (also in KSPFlightTablet.version and the CKAN files)
PORT = 8080              # change if another program already uses 8080 (or start with --port N)
UPDATE_S = 0.2           # telemetry rate (5 per second)
RETRY_S = 2
MAP_W, MAP_H = 120, 60   # biome map resolution (cells); 120x60 = one cell per 3 degrees

FROZEN = getattr(sys, "frozen", False)   # True when run as the released KSPFlightTablet.exe (PyInstaller)
HERE = os.path.dirname(os.path.abspath(sys.executable if FROZEN else __file__))
PAGE = os.path.join(HERE, "flight_tablet.html")
DATA_DIR = os.path.join(HERE, "PluginData") if FROZEN else HERE   # log, maps, mission memory (exe: GameData\KSPFlightTablet\PluginData)
try:
    os.makedirs(DATA_DIR, exist_ok=True)
except OSError:
    pass
MAP_DIR = os.path.join(DATA_DIR, "tablet_maps")
LOG_FILE = os.path.join(DATA_DIR, "tablet_log.txt")
LOG_MAX = 2_000_000      # bytes; then the log moves to tablet_log.txt.1 (older ones shift up to .5)
LOG_KEEP = 5             # old logs kept (2026-11-24: flight records are used to tune the landing, one was too few)
_log_lock = threading.Lock()


def log(message, exc=False, echo=True):
    """Print a status line and keep it (with the error details when exc=True) in tablet_log.txt."""
    if echo:
        print(message)
    line = time.strftime("%Y-%m-%d %H:%M:%S ") + message
    if exc:
        line += "\n" + "".join("    " + l for l in traceback.format_exc().splitlines(True))
    with _log_lock:
        try:
            if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > LOG_MAX:
                for i in range(LOG_KEEP - 1, 0, -1):
                    if os.path.exists(f"{LOG_FILE}.{i}"):
                        os.replace(f"{LOG_FILE}.{i}", f"{LOG_FILE}.{i + 1}")
                os.replace(LOG_FILE, LOG_FILE + ".1")
            with open(LOG_FILE, "a", encoding="utf-8") as handle:
                handle.write(line.rstrip() + "\n")
        except OSError:
            pass


# ---------------------------------------------------------------- shared state

MISSION_FILE = os.path.join(DATA_DIR, "tablet_mission.json")
MISSION_PAGE_KEYS = ("kspLandSpot", "kspLandTarget", "kspGuidePlanned", "kspGuideTuned")   # the page's own values


class Mission:
    """Mission memory (2026-11-24, Roger picked Consistency C): flight choices kept in tablet_mission.json so that a
    page reload, another browser and a server restart all agree. The page keeps its landing spot / choice and guided
    rendezvous step here (MISSION_PAGE_KEYS, same strings as its localStorage, sent back as slow.mission); the server
    keeps Auto science, the chosen docking port and the tablet's deorbit node UT. Before this, a choice lived either in
    the tablet's browser or in the server's memory only (an old Flat spot came back 2026-11-21; a restart lost
    MechJeb's thrust limit 2026-11-22)."""

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        try:
            with open(path, encoding="utf-8") as handle:
                data = json.load(handle)
            self.data = data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            self.data = {}

    def get(self, key, default=None):
        with self.lock:
            return self.data.get(key, default)

    def set(self, key, value):
        with self.lock:                      # change and save in one go: two saves at once cannot write an older copy
            if key in self.data and self.data[key] == value:
                return
            self.data[key] = value
            try:
                tmp = self.path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as handle:
                    json.dump(self.data, handle, indent=1)
                os.replace(tmp, self.path)
            except OSError as exc:
                error = exc
            else:
                return
        log(f"Mission memory: could not save tablet_mission.json ({error})")

    def page(self):
        with self.lock:
            return {k: self.data[k] for k in MISSION_PAGE_KEYS if k in self.data}


MISSION = Mission(MISSION_FILE)


def mission_attr(key, default=None):
    """A class attribute kept in the mission memory (reads and writes go to tablet_mission.json)."""
    return property(lambda self: MISSION.get(key, default), lambda self, value: MISSION.set(key, value))


def clean(value):
    """JSON has no NaN/Infinity (KSP returns them on escape orbits): send null instead."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [clean(v) for v in value]
    return value


class Hub:
    """Holds the latest telemetry frame; browser connections wait on it."""

    def __init__(self):
        self.cond = threading.Condition()
        self.frame = '{"ok":false,"reason":"Starting"}'
        self.seq = 0

    def publish(self, data):
        text = json.dumps(clean(data), separators=(",", ":"))
        with self.cond:
            self.frame = text
            self.seq += 1
            self.cond.notify_all()

    def wait(self, seen, timeout):
        with self.cond:
            if self.seq == seen:
                self.cond.wait(timeout)
            return self.seq, self.frame


class Maps:
    """Biome maps, one per body: sampled from the game once, then cached on disk."""

    def __init__(self, krpc):
        self.krpc = krpc
        self.lock = threading.Lock()
        self.state = {}      # body name -> ("ready", payload) | ("building", 0..1) | ("failed", message)

    def path(self, body):
        safe = "".join(c for c in body if c.isalnum() or c in "-_") or "body"
        return os.path.join(MAP_DIR, f"{safe}_{MAP_W}x{MAP_H}.json")

    def get(self, body):
        with self.lock:
            return self.state.get(body)

    def ensure(self, body):
        """Start loading or building the map for this body if that has not happened yet."""
        with self.lock:
            if body in self.state or self.krpc is None:
                return
            self.state[body] = ("building", 0.0)
        threading.Thread(target=self._load_or_build, args=(body,), daemon=True).start()

    def _set(self, body, kind, value):
        with self.lock:
            self.state[body] = (kind, value)

    def _load_or_build(self, body):
        try:
            with open(self.path(body), encoding="utf-8") as handle:
                self._set(body, "ready", json.load(handle))
            log(f"Map of {body}: loaded from tablet_maps.")
            return
        except (OSError, ValueError):
            pass
        log(f"Map of {body}: sampling biomes from the game (one time, a minute or two)...")
        conn = None
        try:
            conn = self.krpc.connect(name="Flight Tablet map")
            target = conn.space_center.bodies[body]
            names, rows = [], []
            for row in range(MAP_H):                       # north to south
                lat = 90 - (row + 0.5) * 180 / MAP_H
                cells = []
                for col in range(MAP_W):                   # west to east
                    lon = -180 + (col + 0.5) * 360 / MAP_W
                    name = target.biome_at(lat, lon) or "?"
                    if name not in names:
                        names.append(name)
                    cells.append(chr(48 + names.index(name)))
                rows.append("".join(cells))
                self._set(body, "building", (row + 1) / MAP_H)
            payload = {"body": body, "w": MAP_W, "h": MAP_H, "biomes": names, "rows": rows}
            os.makedirs(MAP_DIR, exist_ok=True)
            with open(self.path(body), "w", encoding="utf-8") as handle:
                json.dump(payload, handle)
            self._set(body, "ready", payload)
            log(f"Map of {body}: done ({len(names)} biomes).")
        except Exception as exc:
            message = first_line(exc)
            self._set(body, "failed", message)
            log(f"Map of {body}: could not be built ({message}). The tablet shows the track without terrain.")
        finally:
            try:
                conn.close()
            except Exception:
                pass


# ---------------------------------------------------------------- web server

def code_version():
    try:
        return os.stat(sys.executable if FROZEN else os.path.abspath(__file__)).st_mtime_ns
    except OSError:
        return None


STARTED_AS = code_version()              # if the script file changes after this, the running server is out of date


def page_version():
    """Changes whenever flight_tablet.html is edited; the tablet reloads itself when its copy is older."""
    try:
        info = os.stat(PAGE)
        return f"{info.st_mtime_ns:x}-{info.st_size:x}"
    except OSError:
        return ""


# Two players (Roger 2026-11-26, choice C): the mission control PC opens the MFD's dashboard (port 8081, /mc), which
# sets the cookie ksp_role=mc for this PC's address (cookies ignore the port, so the tablet sees it too). From a
# mission control browser only planning and read-only commands run; anything that moves or changes the ship is
# refused and left to the astronaut. An accident guard between friends, not a lock.
MC_ALLOWED = {"targets", "dock_ports", "ctrl_parts", "science_list", "best_spots", "flat_spot", "mission_set",
              "set_target", "set_dock_port", "delete_nodes", "mj_node", "retune_pe", "deorbit_to", "land_site",
              "land_node", "mj_ascent", "mj_profile", "mj_target_ap", "mj_inclination", "mj_autostage", "mj_defaults", "quicksave"}
# The tablet's top-bar switch (Roger 2026-12-05) sets / clears the same cookie through POST /role; the page shows
# the state itself (window.KSP_ROLE), so the old bottom banner is gone.
ROLE_COOKIE = {"mc": "ksp_role=mc; Path=/; Max-Age=31536000; SameSite=Lax",
               "astronaut": "ksp_role=; Path=/; Max-Age=0; SameSite=Lax"}


def request_role(headers):
    """"mc" when the browser carries the mission control cookie, else "astronaut"."""
    for part in (headers.get("Cookie") or "").split(";"):
        key, _, value = part.strip().partition("=")
        if key == "ksp_role" and value == "mc":
            return "mc"
    return "astronaut"


def make_handler(hub, maps, commander):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):       # keep the console for status lines only
            pass

        def send_json(self, code, data):
            body = json.dumps(data, separators=(",", ":")).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            url = urlparse(self.path)
            try:
                if url.path in ("/", "/index.html"):
                    self.page()
                elif url.path == "/events":
                    self.events()
                elif url.path == "/map":
                    self.map(parse_qs(url.query).get("body", [""])[0])
                else:
                    self.send_error(404)
            except (ConnectionError, OSError):
                pass                         # the tablet went away; nothing to do

        def do_POST(self):
            try:
                if urlparse(self.path).path == "/role":
                    self.set_role()
                    return
                if urlparse(self.path).path != "/cmd":
                    self.send_error(404)
                    return
                length = int(self.headers.get("Content-Length") or 0)
                try:
                    request = json.loads(self.rfile.read(length) or b"{}")
                    name, value = str(request.get("cmd", "")), request.get("value")
                except (ValueError, AttributeError):
                    self.send_json(400, {"ok": False, "message": "Bad request"})
                    return
                if request_role(self.headers) == "mc" and name not in MC_ALLOWED:
                    log(f"Tablet: {name} {value!r} refused for mission control", echo=False)
                    self.send_json(200, {"ok": False, "message": "Mission control can only plan: ask the astronaut"})
                    return
                self.send_json(200, commander.run(name, value))
            except (ConnectionError, OSError):
                pass

        def set_role(self):
            """Top-bar switch: {"role": "mc"} = planning only, {"role": "astronaut"} = full control, for this
            browser (the cookie is shared with the MFD and the mission control dashboard on this PC)."""
            length = int(self.headers.get("Content-Length") or 0)
            try:
                role = str(json.loads(self.rfile.read(length) or b"{}").get("role", ""))
            except (ValueError, AttributeError):
                role = ""
            if role not in ROLE_COOKIE:
                self.send_json(400, {"ok": False, "message": "Bad request"})
                return
            log(f"Tablet: {self.client_address[0]} switched to "
                + ("PLANNING ONLY" if role == "mc" else "FULL CONTROL"))
            body = json.dumps({"ok": True, "role": role}).encode("utf-8")
            self.send_response(200)
            self.send_header("Set-Cookie", ROLE_COOKIE[role])
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def page(self):
            try:
                version = page_version()
                with open(PAGE, "rb") as handle:
                    body = handle.read()
            except OSError:
                self.send_error(500, "flight_tablet.html is missing next to the script")
                return
            body = body.replace(b"window.KSP_LIVE = true;",
                                b'window.KSP_LIVE = true; window.KSP_PAGE = "' + version.encode("ascii")
                                + b'"; window.KSP_ROLE = "' + request_role(self.headers).encode("ascii") + b'";', 1)
            log(f"Page sent to {self.client_address[0]} (version {version})")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def events(self):
            """Live frames for one open page. Opening / closing is logged (2026-11-21: the tablet showed "Connection
            lost" mid-launch; the page now reopens a silent stream, and the log shows when and for how long)."""
            who, opened = self.client_address[0], time.monotonic()
            log(f"Tablet stream opened ({who})", echo=False)
            try:
                self._events()
            finally:
                log(f"Tablet stream closed ({who}) after {time.monotonic() - opened:.0f} s", echo=False)

        def _events(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            seen = -1
            told = None
            while True:
                version = page_version()
                if version and version != told:      # lets an open page notice it is out of date and reload
                    self.wfile.write(b"event: page\ndata: " + version.encode("ascii") + b"\n\n")
                    told = version
                if STARTED_AS is not None and code_version() not in (None, STARTED_AS):
                    self.wfile.write(b"event: server\ndata: outdated\n\n")
                seq, frame = hub.wait(seen, 2.0)
                if seq == seen:
                    self.wfile.write(b": keep-alive\n\n")
                else:
                    self.wfile.write(b"data: " + frame.encode("utf-8") + b"\n\n")
                    seen = seq
                self.wfile.flush()

        def map(self, body):
            if not body:
                self.send_json(400, {"status": "failed", "message": "no body named"})
                return
            maps.ensure(body)
            state = maps.get(body)
            if state is None:
                self.send_json(200, {"status": "none"})
            elif state[0] == "ready":
                self.send_json(200, {"status": "ready", "map": state[1]})
            elif state[0] == "building":
                self.send_json(200, {"status": "building", "progress": round(state[1], 3)})
            else:
                self.send_json(200, {"status": "failed", "message": state[1]})

    return Handler


def lan_address():
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("10.255.255.255", 1))     # no packet is sent; this only picks the LAN interface
        return probe.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        probe.close()


# ---------------------------------------------------------------- telemetry

def make_reader(conn, vessel, slow):
    """Return (function producing one telemetry frame, [streams to remove later])."""
    sc = conn.space_center
    streams = []

    def s(obj, attr):
        stream = conn.add_stream(getattr, obj, attr)
        streams.append(stream)
        return stream

    def call(func, *args):
        stream = conn.add_stream(func, *args)
        streams.append(stream)
        return stream

    orbit = vessel.orbit
    body = orbit.body
    control = vessel.control
    surf = vessel.flight(body.reference_frame)     # surface-relative values
    nav = vessel.flight()                           # pitch / heading / roll
    # velocity as (up, north, east): position from the body, axes from the vessel's surface frame
    hybrid = sc.ReferenceFrame.create_hybrid(position=body.reference_frame, rotation=vessel.surface_reference_frame)
    velocity = call(vessel.velocity, hybrid)
    body_info = {
        "name": body.name,
        "radius": body.equatorial_radius,
        "gm": body.gravitational_parameter,
        "atm": body.atmosphere_depth if body.has_atmosphere else 0,
        "rot_period": body.rotational_period,
    }
    for key, attr in (("fly_high", "flying_high_altitude_threshold"), ("space_high", "space_high_altitude_threshold")):
        try:
            body_info[key] = getattr(body, attr)
        except Exception:
            body_info[key] = None
    name = vessel.name
    o = {key: s(orbit, attr) for key, attr in {
        "ap": "apoapsis_altitude", "pe": "periapsis_altitude", "tap": "time_to_apoapsis", "tpe": "time_to_periapsis",
        "a": "semi_major_axis", "e": "eccentricity", "inc": "inclination", "argpe": "argument_of_periapsis",
        "lan": "longitude_of_ascending_node", "nu": "true_anomaly", "M": "mean_anomaly", "period": "period",
        "r": "radius", "speed": "speed"}.items()}
    f = {"lat": s(surf, "latitude"), "lon": s(surf, "longitude"), "alt": s(surf, "mean_altitude"), "biome": s(vessel, "biome"),
         "radar": s(surf, "surface_altitude"), "vs": s(surf, "vertical_speed"), "hs": s(surf, "horizontal_speed"),
         "speed": s(surf, "speed"), "g": s(surf, "g_force"), "q": s(surf, "dynamic_pressure"), "aoa": s(surf, "angle_of_attack"),
         "pitch": s(nav, "pitch"), "heading": s(nav, "heading"), "roll": s(nav, "roll"),
         "mass": s(vessel, "mass"), "thrust": s(vessel, "thrust"), "thrust_max": s(vessel, "available_thrust")}
    c = {"sas": s(control, "sas"), "rcs": s(control, "rcs"), "gear": s(control, "gear"), "lights": s(control, "lights"),
         "brakes": s(control, "brakes"), "throttle": s(control, "throttle"), "warp": s(sc, "rails_warp_factor"),
         "warp_rate": s(sc, "warp_rate"), "solar": s(control, "solar_panels"), "antenna": s(control, "antennas")}
    sas_mode, speed_mode = s(control, "sas_mode"), s(control, "speed_mode")
    met = s(vessel, "met")
    situation = s(vessel, "situation")
    camera = sc.camera

    def frame():
        flight = {key: stream() for key, stream in f.items()}
        up, north, east = velocity()
        flight.update(vu=up, vn=north, ve=east)
        ctrl = {key: stream() for key, stream in c.items()}
        ctrl["sas_mode"] = sas_mode().name
        ctrl["speed_mode"] = speed_mode().name
        return {
            "ok": True,
            "vessel": name,
            "situation": situation().name,
            "met": met(),
            "body": body_info,
            "orbit": {key: stream() for key, stream in o.items()},
            "flight": flight,
            "ctrl": ctrl,
            "slow": dict(slow.data, dock=slow.dock, reentry=slow.reentry, landing=slow.landing),
        }

    return frame, streams


def first_line(exc):
    return str(exc).splitlines()[0] if str(exc) else type(exc).__name__


class Slow:
    """Values that are expensive or change slowly: read about once a second on a separate connection."""
    auto_sci = mission_attr("auto_sci", False)      # Map tab Auto science toggle (kept across restarts since 2026-11-24)
    deorbit_ut = mission_attr("deorbit_ut")         # Landing: UT of the deorbit node the tablet made (Commander.do_land_node)

    def __init__(self, krpc):
        self.krpc = krpc
        self.data = {}
        self.steadying = None                # SAS mode whose "steady, then SAS off" is running (set by Commander)
        self.rdv_was_on = False              # MechJeb rendezvous running at the last look
        self.rdv_aborted = False             # set by Commander when Roger taps Abort: then SAS is not touched
        self.asc_was_on = False              # MechJeb ascent guidance running at the last look
        self.asc_aborted = False             # set by Commander when Roger disengages it from the tablet
        self.commander = None                # set by run(): its "steady, then SAS off" job is reused here
        self.launch_plan = None              # smart launch: {"ut", "ahead", "armed", "target"} until liftoff / abort
        self.exec_was_on = False             # MechJeb node executor running at the last look
        self.exec_aborted = False            # set by Commander when Roger stops it from the tablet: then SAS is not touched
        # deorbit_ut: class attribute in the mission memory (a restart keeps "DEORBIT NODE READY" and Clear working)
        self.land_after = None               # Landing: {"site", "speed"}: MechJeb lands once the node executor finished the deorbit burn
        self.coast_warped = False            # the tablet already warped this ascent's coast to the circularization burn
        self.wake = threading.Event()        # set after a command, so the tablet sees its effect quickly
        self.stop = threading.Event()
        self.dock = None                     # Docking tab values (dock_state), from their own loop
        self.reentry = None                  # Reentry tab values (reentry_state), from their own loop
        self.reentry_seen = {}               # landing predictions kept to compare with the real landing (log)
        self.landing = None                  # Landing tab values (landing_state), from the reentry loop
        self.land_site = None                # Landing tab: chosen spot {"name", "lat", "lon"}, "mj" or None (anywhere)
        self.land_seen = {}                  # Landing tab: what the log already said (touchdown, MechJeb status)
        # auto_sci: class attribute in the mission memory (was: off after a server restart)
        self.auto_sci_failed = set()         # experiments whose automatic run KSP refused: logged once

    def start(self):
        threading.Thread(target=self._loop, daemon=True).start()
        threading.Thread(target=self._dock_loop, daemon=True).start()
        threading.Thread(target=self._reentry_loop, daemon=True).start()

    def _reentry_loop(self):
        """Reentry values on their own connection, every REENTRY_EVERY_S (the landing prediction takes a moment)."""
        conn = None
        try:
            conn = self.krpc.connect(name="Flight Tablet reentry")
            sc = conn.space_center
            predictor = LandingPredictor()
            land_cache = {}
            failed = land_failed = False
            while not self.stop.is_set():
                try:
                    vessel = active_vessel_or_none(sc)
                    if vessel is None:
                        self.reentry = None
                        self.landing = None
                        self.stop.wait(1.0)
                        continue
                    data = reentry_state(sc, vessel, predictor)
                    self.reentry = data
                    self.reentry_log(sc, vessel, data)
                    failed = False
                    try:
                        land = landing_state(conn, sc, vessel, predictor, data, self.land_site, land_cache)
                        self.landing = land
                        self.landing_log(vessel, land)
                        land_failed = False
                    except Exception as exc:
                        if not is_rpc_error(exc):
                            raise
                        if not land_failed:
                            log(f"Landing values not readable: {first_line(exc)}", exc=True)
                        land_failed = True
                        self.landing = {"error": first_line(exc)}
                except Exception as exc:
                    if not is_rpc_error(exc):
                        return               # game gone; the main loop starts a new session
                    if not failed:
                        log(f"Reentry values not readable: {first_line(exc)}", exc=True)
                    failed = True
                    self.reentry = {"error": first_line(exc)}
                self.stop.wait(REENTRY_EVERY_S)
        except Exception as exc:
            log(f"Reentry loop stopped: {first_line(exc)}")
        finally:
            try:
                conn.close()
            except Exception:
                pass

    LAND_WARP_STOP_S = 120.0     # s: during a MechJeb landing no time warp this close to the ground

    def landing_warp_guard(self, sc, mj):
        """Mun crash 2026-11-21 (try 2): MechJeb came out of its warp 1 s before hitting the ground. While MechJeb lands,
        stop any time warp once the predicted impact (falling without the engine) is under LAND_WARP_STOP_S away. The
        prediction is up to 2 s old and this loop looks about once a second: 3 s of warp kept as margin."""
        if not mj.get("land_on"):
            return
        pred = (self.landing or {}).get("pred") or {}
        t = pred.get("t")
        if pred.get("src") != "now" or not isinstance(t, (int, float)):
            return
        rate = sc.warp_rate
        # 2026-11-21 23:40: a fixed 120 s (+ 3 s of warp) fought MechJeb's own "warping to start of braking burn"
        # (that burn starts earlier with the thrust cap). Now only a last resort: stop the warp when the ground is
        # closer than the braking time (whole speed at the capped thrust) + 15 s, i.e. MechJeb is late ending it.
        # Option B (2026-11-22): no thrust cap, so full thrust; and no margin on top: MechJeb ends its own warp 5 s
        # before its braking starts, the tablet steps in only when even that moment has passed.
        stop_s = 10.0
        try:
            vessel = sc.active_vessel
            body = vessel.orbit.body
            g = body.surface_gravity
            accel = vessel.available_thrust / vessel.mass if vessel.mass > 0 else 0.0
            speed = vessel.flight(body.reference_frame).speed
            if accel > g * 1.05:
                stop_s = max(stop_s, speed / (accel - g))
        except Exception:
            stop_s = self.LAND_WARP_STOP_S
        if rate > 1.01 and t - 3.0 * rate < stop_s:
            sc.rails_warp_factor = 0
            sc.physics_warp_factor = 0
            now = time.monotonic()
            if now - getattr(self, "land_warp_logged", 0) > 5:
                self.land_warp_logged = now
                log(f"MechJeb landing: ground in about {t:.0f} s, stopped the {rate:.0f}x time warp (last resort, "
                    f"braking needs about {stop_s:.0f} s)")

    NODE_WARP_SPARE = 15.0       # s: any time warp is over this long before a maneuver node's burn should start
    NODE_NO_THRUST_BURN = 60.0   # s: burn time assumed when no engine gives thrust (engine not staged yet)
    RAILS_RATES = (1, 5, 10, 50, 100, 1000, 10000, 100000)    # KSP's on-rails warp levels 0..7

    def node_warp_guard(self, sc, vessel):
        """Mun circularization 2026-11-21: the time warp went past the node before the burn could start. Whoever warps
        (MechJeb's node executor, the button box, a tablet warp), the tablet slows the warp down step by step as the
        burn start (node time - half the burn) gets near, and ends it NODE_WARP_SPARE before it. A level is kept only
        while at least ~4 real seconds (or 3 loop turns, if the loop is slow) of it remain before that point."""
        now = time.monotonic()
        dt = now - getattr(self, "node_guard_at", now)
        self.node_guard_at = now
        if sc.warp_rate <= 1.01:
            return                           # nothing to guard (and after a landing KSP refuses to list nodes:
                                             # "Maneuver node editing is not available" was logged every second)
        if vessel.situation.name in ("pre_launch", "landed", "splashed"):
            return
        nodes = vessel.control.nodes
        if not nodes:
            return
        rate = sc.warp_rate
        node = nodes[0]
        burn, how = burn_time(vessel, node.remaining_delta_v)
        if burn is None:
            burn = self.NODE_NO_THRUST_BURN
        left = node.time_to - burn / 2 - self.NODE_WARP_SPARE      # game seconds until the warp must be over
        if node.time_to < -burn:
            return                           # an old node already behind the ship: not ours to guard
        real = max(4.0, 3.0 * min(dt, 5.0))  # real seconds each warp level needs before the stop point
        key = round(node.ut)
        physics = sc.rails_warp_factor == 0  # physics warp (2x-4x) has no steps worth taking: only the stop
        allowed = 0                          # highest rails level that still leaves `real` seconds before the stop point
        for level, r in enumerate(self.RAILS_RATES):
            if left / r >= real:
                allowed = level
        if (physics and left <= rate * real) or (not physics and allowed == 0):
            # last moment: stop it completely
            if self.commander is not None:
                self.commander.stop_warp_to()
            sc.rails_warp_factor = 0
            sc.physics_warp_factor = 0
            if getattr(self, "node_stop_logged", None) != key:
                self.node_stop_logged = key
                log(f"Node warp guard: stopped the {rate:.0f}x warp {node.time_to:.0f} s before the node "
                    f"(burn about {burn:.0f} s, {how}; {node.remaining_delta_v:.0f} m/s)")
            return
        if physics:
            return
        if sc.rails_warp_factor > allowed:
            if self.commander is not None:
                self.commander.stop_warp_to()    # a tablet "warp to" would push the rate back up
            before = sc.rails_warp_factor
            sc.rails_warp_factor = allowed
            log(f"Node warp guard: warp level {before} -> {allowed} ({rate:.0f}x -> {self.RAILS_RATES[allowed]}x), "
                f"burn starts in {node.time_to - burn / 2:.0f} s (burn about {burn:.0f} s, {how})")

    def autostage_off_on_load(self, conn, vessel, mj):
        """Roger 2026-11-26 (B): MechJeb Autostage starts OFF on each new flight / vessel (Revert = a new vessel too);
        he taps it on, or Reset defaults turns it on. Done once per vessel, as soon as MechJeb is ready; left alone
        while MechJeb flies the ascent."""
        if not mj.get("ok") or getattr(self, "autostage_checked", None) == vessel:
            return
        self.autostage_checked = vessel
        if mj.get("ascent_on") or not mj.get("autostage"):
            return
        try:
            conn.mech_jeb.ascent_guidance.settings.autostage = False
            mj["autostage"] = False
            log("MechJeb autostage turned off for this flight (tap Autostage or Reset defaults to turn it on)")
        except Exception as exc:
            if not is_rpc_error(exc):
                raise
            log(f"MechJeb autostage not turned off: {first_line(exc)}")

    def land_after_burn(self, conn, vessel, mj):
        """Landing tab: MechJeb Land with the tablet's deorbit node first burns the node (node executor), then MechJeb's
        landing starts at once (option B, 2026-11-22; its many tiny "course correction 0.1-0.3 m/s" steps on the way
        down are normal). Stopped from the tablet -> forgotten. Runs before hold_after_burn (no SAS grab then)."""
        if mj.get("ok") and not mj.get("land_on") and not getattr(self, "accel_checked", False):
            self.accel_checked = True        # once per server start, while MechJeb is not landing
            try:
                land_accel_repair(conn.mech_jeb)
            except Exception as exc:
                if not is_rpc_error(exc):
                    raise
        if not self.land_after or not mj.get("ok"):
            return
        on = bool(mj.get("exec_on"))
        if self.exec_aborted:
            self.land_after = None
            log("Deorbit burn stopped: MechJeb will not land by itself")
            return
        if on or not self.exec_was_on:
            return
        want, self.land_after = self.land_after, None
        self.exec_was_on = False             # handled here: hold_after_burn must not put SAS on
        self.deorbit_ut = None
        # Option B (Roger 2026-11-22, after the review of the 23:50 crash): MechJeb lands right after the burn. The
        # delayed handover (coast + warp, MechJeb 150-400 s before the ground) left it big, late corrections; it got
        # stuck in one and never braked. Right after the burn it fixes the error in tiny bits while there is time.
        self.start_mj_landing(conn, vessel, want, "Deorbit burn done")

    def start_mj_landing(self, conn, vessel, want, why):
        """MechJeb landing at want["site"] (or anywhere) with want["speed"]: after the tablet's deorbit burn."""
        try:
            mech = conn.mech_jeb
            land = mech.landing_guidance
            land.touchdown_speed = want.get("speed") or land.touchdown_speed
            for attr in ("deploy_gears", "deploy_chutes", "rcs_adjustment"):
                try:
                    setattr(land, attr, True)
                except Exception:
                    pass
            site = want.get("site")
            body = vessel.orbit.body
            land_thrust_cap(mech, vessel)
            if isinstance(site, dict) and site.get("lat") is not None:
                land.set_target(body, float(site["lat"]), float(site["lon"]))
                land.land_at_target()
                log(f"{why}: MechJeb landing at {site.get('name') or 'the spot'} "
                    f"({float(site['lat']):.3f}, {float(site['lon']):.3f})")
            else:
                land.land_somewhere()
                log(f"{why}: MechJeb landing wherever the ship comes down")
        except Exception as exc:
            log(f"{why}, but MechJeb landing did not start: {first_line(exc)}")

    def hold_after_burn(self, sc, vessel, mj):
        """Roger 2026-11-21: after MechJeb's node executor finishes a burn, SAS on in Stability assist so the ship
        stays still (and is left on). Not after Stop on the tablet, not while MechJeb's rendezvous / landing / ascent
        autopilots fly (they use the executor themselves), not on the ground."""
        if not mj.get("ok"):
            return
        on = bool(mj.get("exec_on"))
        busy = mj.get("rdv_on") or mj.get("land_on") or mj.get("ascent_on")
        if self.exec_was_on and not on and not self.exec_aborted and not busy:
            try:
                situation = vessel.situation.name
                if situation not in ("pre_launch", "landed", "splashed"):
                    control = vessel.control
                    control.throttle = 0.0
                    control.sas = True
                    time.sleep(0.2)          # KSP needs a moment before it accepts a mode
                    control.sas_mode = sc.SASMode.stability_assist
                    log("MechJeb node burn finished: SAS on (Stability), left on")
                else:
                    log(f"MechJeb node execution ended ({situation}): SAS left as it was")
            except Exception as exc:
                log(f"After the node burn, SAS hold failed: {first_line(exc)}")
        if on:
            self.exec_aborted = False
        self.exec_was_on = on

    def log_mj_landing(self, sc, vessel, mj):
        """MechJeb landing steps in the log, with how the ship is doing: height above the ground, speeds, TWR here,
        throttle. A step is logged when it changes (numbers in its text ignored); braking and the final descent
        every 2 s, to see afterwards why a landing went wrong (Mun crash 2026-11-21)."""
        status = (mj.get("land_status") or "on") if mj.get("land_on") else None
        kind = re.sub(r"-?[\d.]+|NaN", "#", status) if status else None
        now = time.monotonic()
        busy = bool(status) and ("Braking" in status or "descent" in status or "Killing" in status)
        since = now - getattr(self, "land_log_at", 0)
        if kind == getattr(self, "land_kind_seen", None) and not (busy and since >= 2) and not (status and since >= 10):
            return                           # (any step stays in the log every 10 s: 23:39 one step hid 3 minutes)
        # MechJeb flipping between course correction and coasting every second: one line per 10 s is enough
        flip = ("on", "Coasting toward deceleration burn", "Performing course correction of about # m/s")
        if kind in flip and getattr(self, "land_kind_seen", None) in flip and now - getattr(self, "land_log_at", 0) < 10:
            self.land_kind_seen = kind
            return
        self.land_kind_seen, self.land_log_at = kind, now
        if not status:
            log("MechJeb landing: off")
            return
        extra = ""
        try:
            body = vessel.orbit.body
            flight = vessel.flight(body.reference_frame)
            g = body.surface_gravity
            twr = vessel.available_thrust / (vessel.mass * g) if vessel.mass > 0 and g > 0 else 0
            extra = (f" | {flight.surface_altitude:,.0f} m above ground, vertical {flight.vertical_speed:.0f} m/s, "
                     f"horizontal {flight.horizontal_speed:.0f} m/s, TWR {twr:.2f}, thrust {real_throttle(vessel) * 100:.0f}%, "
                     f"warp {sc.warp_rate:.0f}x, SAS {'on' if vessel.control.sas else 'off'}")
        except Exception:
            pass
        log("MechJeb landing: " + status + extra)

    MJ_STUCK_SAME_S = 30.0       # s in course correction with the same text and the engine off: MechJeb is stuck
    MJ_STUCK_URGENT_S = 10.0     # s of that (engine off) is enough once the ground is near

    def mj_stuck_guard(self, conn, sc, vessel, mj):
        """Safety net (option B, review 2026-11-22). Mun crash 2026-11-21 23:51-23:56: MechJeb sat in "Performing course
        correction of about 8.0 m/s" for 5 minutes, engine off, and never braked. In MechJeb's code that step only
        moves on when the error is under 150 m or 200 m above the ground; with its landing prediction not ready it
        just cuts the throttle and keeps the old text. So:
        1. same text, engine off for MJ_STUCK_SAME_S: start the same targeted landing again (once per landing);
        2. still in course correction, engine off for MJ_STUCK_URGENT_S, and the ground nearer than twice the braking
           time (full thrust) + 60 s: switch to "land anywhere" (no course correction, goes on to braking)."""
        st = getattr(self, "mj_stuck", None)
        status = (mj.get("land_status") or "") if mj.get("land_on") else ""
        if not status.startswith("Performing course correction"):
            if not mj.get("land_on"):
                self.mj_stuck = None         # landing over: a new one starts with a clean slate
            elif st:
                st["since"] = None
            return
        now = time.monotonic()
        throttle = real_throttle(vessel)     # (control.throttle stays 0 while MechJeb flies: log 2026-11-22)
        if st is None:
            st = self.mj_stuck = {"restarted": False, "rescued": False}
        if st.get("since") is None or throttle > 0.01:
            st.update(since=now, text=status, same_since=now)
            return
        if status != st.get("text"):
            st.update(text=status, same_since=now)
        off_s = now - st["since"]                # course correction with the engine off this long
        if st["rescued"]:
            return
        pred = (self.landing or {}).get("pred") or {}
        t = pred.get("t") if pred.get("src") == "now" else None
        brake = None
        try:
            body = vessel.orbit.body
            g = body.surface_gravity
            accel = vessel.available_thrust / vessel.mass if vessel.mass > 0 else 0.0
            if accel > g * 1.05:
                brake = vessel.flight(body.reference_frame).speed / (accel - g)
        except Exception:
            pass
        land = conn.mech_jeb.landing_guidance
        if (off_s >= self.MJ_STUCK_URGENT_S and isinstance(t, (int, float)) and brake is not None
                and t < 2 * brake + 60):
            st["rescued"] = True
            land.land_somewhere()
            log(f"MechJeb stuck in course correction {off_s:.0f} s with the engine off, ground in {t:.0f} s "
                f"(braking needs about {brake:.0f} s): switched to land anywhere so that it brakes")
            return
        if not st["restarted"] and now - st["same_since"] >= self.MJ_STUCK_SAME_S:
            st["restarted"] = True
            st.update(since=now, same_since=now)
            site = self.land_site if isinstance(self.land_site, dict) else None
            if site and site.get("lat") is not None:
                land.set_target(vessel.orbit.body, float(site["lat"]), float(site["lon"]))
            land.land_at_target()
            log(f"MechJeb stuck: \"{status}\" for {self.MJ_STUCK_SAME_S:.0f} s with the engine off: landing started again")

    TOUCH_TOP_M = 2000.0         # m above the ground: the touchdown watch looks below this
    TOUCH_LOW_M = 100.0          # m: never re-aims MechJeb this low
    TOUCH_STEEP = 8.0            # deg: touchdown ground steeper than this -> look for flat ground
    TOUCH_FLAT = 5.0             # deg: flat enough to move to
    TOUCH_REACH_M = 1000.0       # m: searched around the middle of ship -> touchdown, plus half the drift (max 2 km)
    TOUCH_MOVES = 2              # re-aims per landing
    TOUCH_WAIT_S = 15.0          # s between re-aims / searches
    TOUCH_MAX_HS = 40.0          # m/s sideways: faster than this no re-aim (not in control)
    TOUCH_MAX_DOWN = 20.0        # m/s falling: faster than this no re-aim

    def touchdown_watch(self, conn, sc, vessel, mj):
        """Roger 2026-11-22 (A, after landing 2.3 km off the flat Best spot on a 15 deg slope: MechJeb reached 530 m
        still drifting 60 m/s, then crawled 2 min in "Killing horizontal velocity"). While MechJeb lands, below
        TOUCH_TOP_M and once it no longer steers to the spot (Killing horizontal velocity / Final descent): where it
        will touch down at this drift (speed² / 2 x the measured slowing, else speed x time to the ground), and that
        ground's slope. Steeper than TOUCH_STEEP and flat ground (< TOUCH_FLAT) within TOUCH_REACH_M: MechJeb is
        pointed at it (landing_guidance.land_at_target), at most TOUCH_MOVES times, never below TOUCH_LOW_M. The tablet shows
        it; a tap there (touch_watch off) stops it for this landing and points MechJeb back at the chosen spot."""
        status = (mj.get("land_status") or "") if mj.get("land_on") else ""
        w = getattr(self, "touch", None)
        if not mj.get("land_on"):
            if w is not None and w.get("state") != "idle":
                self.touch = {"state": "idle", "moves": 0, "hist": []}
            return
        if w is None or w.get("state") == "idle":
            w = self.touch = {"state": "watching", "moves": 0, "hist": [], "off": False, "next": 0.0}
        body = vessel.orbit.body
        flight = vessel.flight(body.reference_frame)
        radar, lat, lon, hs = flight.surface_altitude, flight.latitude, flight.longitude, flight.horizontal_speed
        now = time.monotonic()
        hist = w["hist"]
        hist.append((now, lat, lon, hs))
        while hist and now - hist[0][0] > 6:
            hist.pop(0)
        late = "Killing horizontal" in status or "Final descent" in status
        if w.get("off") or not late or radar > self.TOUCH_TOP_M or len(hist) < 2 or now - hist[0][0] < 2:
            w.pop("touch", None)
            return
        R = body.equatorial_radius
        t0, la0, lo0, hs0 = hist[0]
        dt = now - t0
        moved = great_circle(la0, lo0, lat, lon, R)
        brg = 0.0
        if moved < 1.0 or hs < 0.5:
            tlat, tlon, drift = lat, lon, 0.0      # (nearly) still: it comes down here
        else:
            brg = math.degrees(math.atan2(
                math.sin(math.radians(lon - lo0)) * math.cos(math.radians(lat)),
                math.cos(math.radians(la0)) * math.sin(math.radians(lat))
                - math.sin(math.radians(la0)) * math.cos(math.radians(lat)) * math.cos(math.radians(lon - lo0))))
            slowing = (hs0 - hs) / dt
            down = max(1.0, -flight.vertical_speed)
            if slowing > 0.05:
                drift = hs * hs / (2 * slowing)
            else:
                drift = hs * min(120.0, radar / down)
            drift = min(drift, 3000.0)
            tlat, tlon = dest_point(lat, lon, brg, drift, R)
        slope = ground_slope(body, tlat, tlon, FLAT_STEP_M)
        w["touch"] = {"lat": tlat, "lon": tlon, "slope": round(slope, 1), "drift": round(drift)}
        if slope <= self.TOUCH_STEEP:
            if w["state"] == "steep":
                w["state"] = "watching"
            return
        if now < w["next"] or w["moves"] >= self.TOUCH_MOVES or radar < self.TOUCH_LOW_M:
            return
        # 10:55 2026-11-22: it re-aimed at 260 m with 124 m/s sideways and -46 m/s (engine had cut out higher up):
        # that is no time to move anywhere; only re-aim a ship that is nearly under control
        if hs > self.TOUCH_MAX_HS or flight.vertical_speed < -self.TOUCH_MAX_DOWN:
            return
        w["next"] = now + self.TOUCH_WAIT_S
        # flat ground anywhere between here and a bit past the touchdown point (MechJeb can also go back)
        mlat, mlon = dest_point(lat, lon, brg, drift / 2, R) if drift > 0 else (lat, lon)
        reach = min(2000.0, self.TOUCH_REACH_M + drift / 2)
        flat = find_flat_spot(body, mlat, mlon, reach, budget=1.5)
        if (flat is None or flat["slope"] >= self.TOUCH_FLAT or slope - flat["slope"] < 3
                or great_circle(lat, lon, flat["lat"], flat["lon"], R) > 2500.0):
            if w["state"] != "steep":
                log(f"Touchdown watch: ground where MechJeb comes down is {slope:.0f} deg ({drift:.0f} m ahead), "
                    f"no flat ground near (best {flat['slope']:.0f} deg)" if flat else
                    f"Touchdown watch: ground where MechJeb comes down is {slope:.0f} deg, no flat ground found")
            w["state"] = "steep"
            return
        mech = conn.mech_jeb
        mech.landing_guidance.set_target(body, float(flat["lat"]), float(flat["lon"]))
        mech.landing_guidance.land_at_target()
        w["moves"] += 1
        dist = great_circle(lat, lon, flat["lat"], flat["lon"], R)
        w["state"] = "moved"
        w["to"] = {"lat": flat["lat"], "lon": flat["lon"], "slope": round(flat["slope"], 1), "dist": round(dist),
                   "dir": compass_from(lat, lon, flat["lat"], flat["lon"]), "was": round(slope, 1)}
        w["moved_at"] = time.time()
        log(f"Touchdown watch: MechJeb was coming down on {slope:.0f} deg ground ({drift:.0f} m ahead, "
            f"{radar:.0f} m up, {hs:.0f} m/s sideways, \"{status.splitlines()[0]}\"): pointed at flat ground "
            f"{dist:.0f} m {w['to']['dir']} ({flat['slope']:.1f} deg), move {w['moves']} of {self.TOUCH_MOVES}")

    def touch_info(self):
        """For the tablet: slow.touch {state, touch {lat, lon, slope, drift}, to {...}, moves, ago, off}."""
        w = getattr(self, "touch", None)
        if not w or w.get("state") == "idle":
            return None
        out = {k: w.get(k) for k in ("state", "touch", "to", "moves", "off")}
        if w.get("moved_at"):
            out["ago"] = round(time.time() - w["moved_at"], 1)
        return out

    def landing_log(self, vessel, land):
        """Log the touchdown once: where, how far from the chosen spot, the slope and the last vertical speed seen."""
        seen = self.land_seen
        if seen.get("vessel") != vessel.name:
            seen.clear()
            seen["vessel"] = vessel.name
        sit = vessel.situation.name
        if sit not in ("landed", "splashed"):
            seen["flying"] = True
            seen["vs"] = land.get("vs")
            pred = land.get("pred") or {}
            if "lat" in pred:
                seen["pred"] = (pred["lat"], pred["lon"])
            return
        if not seen.get("flying") or seen.get("done"):
            return
        seen["done"] = True
        body = vessel.orbit.body
        flight = vessel.flight(body.reference_frame)
        lat, lon = flight.latitude, flight.longitude
        site = land.get("site") or {}
        bits = [f"Landing: {sit} on {body.name} at {lat:.3f}, {lon:.3f}"]
        if site.get("lat") is not None:
            bits.append(f"{great_circle(lat, lon, site['lat'], site['lon'], body.equatorial_radius) / 1000:.2f} km from "
                        f"{site.get('name')}")
        if seen.get("pred"):
            bits.append(f"last prediction {great_circle(lat, lon, *seen['pred'], body.equatorial_radius) / 1000:.2f} km off")
        if land.get("slope_here") is not None:
            bits.append(f"slope {land['slope_here']:.0f} deg")
        if isinstance(seen.get("vs"), (int, float)):
            bits.append(f"last vertical speed seen {seen['vs']:.1f} m/s (up to 2 s before)")
        if land.get("tol") is not None:
            bits.append(f"{land.get('tol_by')} take {land['tol']:.0f} m/s")
        log(", ".join(bits))

    def reentry_log(self, sc, vessel, data):
        """Log the prediction at a few moments of the way down, then the real landing, to see how good it is."""
        seen, pred = self.reentry_seen, data.get("pred") or {}
        if seen.get("vessel") != vessel.name:
            seen.clear()
            seen["vessel"] = vessel.name
        sit = vessel.situation.name
        body = vessel.orbit.body
        if sit in ("landed", "splashed"):
            if seen.get("marks") and not seen.get("done"):
                flight = vessel.flight(body.reference_frame)
                lat, lon = flight.latitude, flight.longitude
                parts = [f"{name}: {great_circle(lat, lon, p[0], p[1], body.equatorial_radius) / 1000:.1f} km off"
                         for name, p in seen["marks"].items()]
                log(f"Reentry: {sit} at {lat:.3f}, {lon:.3f} on {body.name}. Prediction " + "; ".join(parts))
                seen["done"] = True
            return
        alt = vessel.flight(body.reference_frame).mean_altitude
        atm = body.atmosphere_depth
        if alt > atm:
            seen["space"] = True             # only a way down from space counts (Taxi 5: logged during the launch)
        if "lat" not in pred or not seen.get("space"):
            return
        marks = seen.setdefault("marks", {})
        for name, below in (("in orbit", None), ("at the atmosphere top", atm), ("at 30 km", 30000.0), ("at 10 km", 10000.0)):
            if name in marks or (below is not None and alt > below) or (below is None and alt < atm):
                continue
            if below is None and pred.get("src") != "now":
                continue
            marks[name] = (pred["lat"], pred["lon"])
            log(f"Reentry prediction {name}: lands at {pred['lat']:.3f}, {pred['lon']:.3f} in {pred['t']:.0f} s, "
                f"peak {pred.get('peak_g', 0):.1f} g (drag table {pred.get('cells')} cells, {pred.get('took')} s)")

    def _dock_loop(self):
        """Docking values on their own connection: 5 times a second within DOCK_FAST_M of the target, else once a second."""
        conn = None
        try:
            conn = self.krpc.connect(name="Flight Tablet docking")
            sc = conn.space_center
            failed = False
            while not self.stop.is_set():
                near = False
                try:
                    vessel = active_vessel_or_none(sc)
                    if vessel is None:       # not in flight: nothing to read, nothing to log
                        self.dock = {"error": "Not in flight"}
                        failed = False
                        self.stop.wait(1.0)
                        continue
                    data = dock_state(sc, vessel)
                    self.dock = data
                    near = data.get("dist") is not None and data["dist"] < DOCK_FAST_M
                    failed = False
                except Exception as exc:
                    if not is_rpc_error(exc):
                        return               # game gone; the main loop starts a new session
                    if not failed:
                        log(f"Docking values not readable: {first_line(exc)}")
                    failed = True
                    self.dock = {"error": first_line(exc)}
                self.stop.wait(UPDATE_S if near else 1.0)
        except Exception as exc:
            log(f"Docking loop stopped: {first_line(exc)}")
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def auto_science(self, vessel):
        """Map tab Auto science: run every empty experiment that can run here, can run again later (so the Goo and the
        Materials Bay are never used up) and would still earn science here."""
        ran = []
        for experiment in vessel.parts.experiments:
            try:
                if experiment.has_data or not experiment.rerunnable or experiment.inoperable or not experiment.available:
                    continue
                subject = experiment.science_subject
                if subject.science_cap - subject.science <= 0.05:
                    continue
                experiment.run()
                ran.append(experiment.title)
            except Exception as exc:
                if not is_rpc_error(exc):
                    raise
                key = (experiment.part._object_id, first_line(exc))
                if key not in self.auto_sci_failed:
                    self.auto_sci_failed.add(key)
                    log(f"Auto science: could not run an experiment: {first_line(exc)}")
        if ran:
            log("Auto science ran: " + ", ".join(ran))

    ORBIT_SPEED_AT = 100.0   # m/s surface speed: the navball switches to orbit speed during the climb (Roger 2026-11-15)

    def auto_orbit_speed(self, sc, vessel):
        """Once per launch: armed while the ship sits on the ground; when it climbs past ORBIT_SPEED_AT with the navball
        on surface speed, switch the navball to orbit speed. Only once, so Roger can switch back by hand."""
        if vessel is None:                   # Space Center / tracking station: no ship (was logging an error every second)
            return
        situation = vessel.situation.name
        if situation in ("pre_launch", "landed", "splashed"):
            self.orbit_speed_armed = True
            return
        if not getattr(self, "orbit_speed_armed", False):
            return
        flight = vessel.flight(vessel.orbit.body.reference_frame)
        if flight.speed > self.ORBIT_SPEED_AT and flight.vertical_speed > 0:
            self.orbit_speed_armed = False
            control = vessel.control
            if control.speed_mode == sc.SpeedMode.surface:
                control.speed_mode = sc.SpeedMode.orbit
                log(f"Launch: navball switched to orbit speed (surface speed over {self.ORBIT_SPEED_AT:.0f} m/s)")

    HOLD_NEAR = 2000.0       # m: MechJeb counts as having finished the rendezvous when it stops this close

    def stop_warp_before_launch(self, sc, vessel, mj, window):
        """Timed / smart launch armed in MechJeb: stop any time warp shortly before the launch window, so warping by hand
        cannot skip past it (Roger, Taxi 5: warped during the last 2 minutes and the launch time went by)."""
        mode = mj.get("launch_mode") if mj.get("ok") else None
        if not window or mode not in ("target_plane", "rendezvous") or not mj.get("ascent_on"):
            return
        left = window.get("plane" if mode == "target_plane" else "phase")
        if left is None:
            return
        rate = sc.warp_rate
        margin = max(LAUNCH_WARP_STOP_S, rate * 3.0)   # the loop looks about once a second: 3 s at this rate
        if rate > 1.0 and left < margin:
            sc.rails_warp_factor = 0
            sc.physics_warp_factor = 0
            log(f"Launch window in about {left:.0f} s: stopped the {rate:.0f}x time warp")

    def hold_after_rendezvous(self, sc, vessel, mj):
        """When MechJeb's rendezvous autopilot switches itself off near the target, the ship can be left turning:
        SAS on in Target mode keeps it still, pointing at the target (Roger, 2026-11-14). Not after a tablet Abort."""
        on = bool(mj.get("rdv_on"))
        if self.rdv_was_on and not on and not self.rdv_aborted:
            try:
                target = sc.target_vessel
                if target is not None:
                    x, y, z = target.position(vessel.reference_frame)
                    dist = math.sqrt(x * x + y * y + z * z)
                    if dist < self.HOLD_NEAR:
                        control = vessel.control
                        control.sas = True
                        time.sleep(0.2)          # KSP needs a moment before it accepts a mode
                        control.sas_mode = sc.SASMode.target
                        log(f"MechJeb rendezvous finished {dist:.0f} m from {target.name}: SAS on, pointing at the target")
                        self.sas_off_when_aimed()
                    else:
                        log(f"MechJeb rendezvous stopped {dist:.0f} m from {target.name}: SAS left as it was")
            except Exception as exc:
                log(f"After the rendezvous, SAS target hold failed: {first_line(exc)}")
        if on:
            self.rdv_aborted = False
        self.rdv_was_on = on

    COAST_SPARE = 30.0           # s: the coast warp stops this long before MechJeb should start the circularization burn

    def coast_warp(self, sc, vessel, mj):
        """Roger 2026-11-16 (Taxi 3): MechJeb's ascent "Auto-warp" set through kRPC reads back on but does not warp the
        coast up to the apoapsis, so the tablet does it: once per ascent, when MechJeb's ascent is flying, the engines
        are off and the rocket is above the atmosphere, warp to (half the circularization burn + COAST_SPARE) before the
        apoapsis. The burn time comes from the speed missing at the apoapsis and the available thrust."""
        if not mj.get("ascent_on"):
            self.coast_warped = False        # ready for the next ascent
            self.coast_quiet = 0
            return
        if self.coast_warped or self.commander is None:
            return
        body = vessel.orbit.body
        atm = body.atmosphere_depth if body.has_atmosphere else 0.0
        flight = vessel.flight(body.reference_frame)
        if flight.mean_altitude < atm + 1000 or vessel.control.throttle > 0.01 or sc.warp_rate > 1.01:
            self.coast_quiet = 0
            return
        orbit = vessel.orbit
        want = mj.get("alt")                # MechJeb's target apoapsis: the real coast starts once it is reached
        if isinstance(want, (int, float)) and want > 0 and orbit.apoapsis_altitude < want - 2000:
            self.coast_quiet = 0             # still climbing (Taxi 4: a staging pause looked like the coast)
            return
        self.coast_quiet = getattr(self, "coast_quiet", 0) + 1
        if self.coast_quiet < 3:             # engines off for ~3 s in a row (the slow loop runs about once a second)
            return
        tap = orbit.time_to_apoapsis
        if not 0 < tap < orbit.period / 2 + 60:
            return
        gm, r_ap, a = body.gravitational_parameter, orbit.apoapsis, orbit.semi_major_axis
        missing = math.sqrt(gm / r_ap) - math.sqrt(max(0.0, gm * (2 / r_ap - 1 / a)))
        accel = vessel.available_thrust / vessel.mass if vessel.mass > 0 else 0.0
        burn = missing / accel if accel > 0 else 120.0
        lead = burn / 2 + self.COAST_SPARE
        if tap <= lead + 30:
            return                           # too close already: nothing worth warping
        self.coast_warped = True
        self.commander.warp_to(sc.ut + tap - lead)
        log(f"Coast warp: to {lead:.0f} s before the apoapsis (circularization about {missing:.0f} m/s, {burn:.0f} s burn), "
            f"{tap - lead:.0f} s of coast")

    def hold_after_ascent(self, sc, vessel, mj):
        """When MechJeb's ascent guidance switches itself off in orbit, the ship can be left turning (Roger, 2026-11-16):
        SAS on in Stability assist, then SAS off once the ship has stopped turning (the same job as a second tap on a
        SAS button; the Stability button shows "steadying"). Not after a tablet disengage, not below orbit."""
        if not mj.get("ok"):
            return                           # MechJeb not readable: no change seen
        on = bool(mj.get("ascent_on"))
        if self.asc_was_on and not on and not self.asc_aborted:
            try:
                situation = vessel.situation.name
                if situation == "orbiting" and self.commander is not None:
                    control = vessel.control
                    control.sas = True
                    time.sleep(0.2)          # KSP needs a moment before it accepts a mode
                    control.sas_mode = sc.SASMode.stability_assist
                    log("MechJeb ascent finished in orbit: SAS on (Stability) until the ship stops turning, then SAS off")
                    try:                         # calibration of the smart launch: where is the target now?
                        target = sc.target_vessel
                        if target is not None and target.orbit is not None and target.orbit.body.name == vessel.orbit.body.name:
                            frame = vessel.orbit.body.non_rotating_reference_frame
                            ahead = phase_ahead(vessel.position(frame), target.position(frame), target.velocity(frame))
                            x, y, z = target.position(vessel.reference_frame)
                            log(f"In orbit: {target.name} is {ahead:.1f} deg ahead, {math.sqrt(x * x + y * y + z * z) / 1000:.0f} km away")
                    except Exception as exc:
                        log(f"In orbit: target position not readable ({first_line(exc)})")
                    self.commander.sas_off_when_steady("Stability")
                else:
                    log(f"MechJeb ascent stopped ({situation}): SAS left as it was")
            except Exception as exc:
                log(f"After the ascent, SAS hold failed: {first_line(exc)}")
        if on:
            self.asc_aborted = False
        self.asc_was_on = on

    AIM_DEG = 1.0            # nose within this angle of the target ...
    AIM_RATE = 0.005         # ... and turning slower than this (rad/s, about 0.3 deg/s) ...
    AIM_FOR = 1.0            # ... for this many seconds: then SAS off
    AIM_GIVE_UP = 60.0       # s: if it never gets there, SAS is left on in Target mode

    def sas_off_when_aimed(self):
        """After the rendezvous hold: once SAS Target has the nose on the target and the ship has stopped turning,
        SAS off (Roger, 2026-11-14). Runs in the background on its own connection; the tablet shows the SAS Target
        button as "steadying" meanwhile. Any SAS change by Roger ends it and leaves SAS as he set it."""
        self.steadying = "Target"

        def job():
            conn = None
            try:
                conn = self.krpc.connect(name="Flight Tablet aim hold")
                sc = conn.space_center
                vessel = sc.active_vessel
                control = vessel.control
                frame = vessel.orbit.body.non_rotating_reference_frame
                start = time.monotonic()
                calm_since = None
                while not self.stop.is_set():
                    if not control.sas or control.sas_mode != sc.SASMode.target:
                        log("Rendezvous hold: SAS changed, leaving it as it is")
                        return
                    target = sc.target_vessel
                    if target is None:
                        log("Rendezvous hold: target gone, SAS left on")
                        return
                    x, y, z = target.position(vessel.reference_frame)     # y = where the nose points
                    size = math.sqrt(x * x + y * y + z * z)
                    angle = math.degrees(math.acos(max(-1.0, min(1.0, y / size)))) if size > 1e-6 else 0.0
                    rate = math.sqrt(sum(c * c for c in vessel.angular_velocity(frame)))
                    now = time.monotonic()
                    if angle < self.AIM_DEG and rate < self.AIM_RATE:
                        calm_since = calm_since or now
                        if now - calm_since >= self.AIM_FOR:
                            control.sas = False
                            log(f"Rendezvous hold: nose on the target ({angle:.1f} deg) and steady after {now - start:.1f} s, SAS off")
                            return
                    else:
                        calm_since = None
                    if now - start > self.AIM_GIVE_UP:
                        log(f"Rendezvous hold: not aimed and steady after {self.AIM_GIVE_UP:.0f} s "
                            f"({angle:.1f} deg, {math.degrees(rate):.2f} deg/s); SAS left on in Target mode")
                        return
                    time.sleep(0.1)
            except Exception as exc:
                log(f"Rendezvous hold stopped: {first_line(exc)}")
            finally:
                if self.steadying == "Target":
                    self.steadying = None
                    self.wake.set()
                try:
                    conn.close()
                except Exception:
                    pass
        threading.Thread(target=job, daemon=True).start()

    def _loop(self):
        conn = None
        try:
            conn = self.krpc.connect(name="Flight Tablet slow")
            sc = conn.space_center
            limits = {}                      # part -> (max temperature, max skin temperature); these never change
            tick = 0
            while not self.stop.is_set():
                try:
                    vessel = sc.active_vessel
                    data = dict(self.data)
                    data["mj"] = read_mechjeb(conn)
                    self.autostage_off_on_load(conn, vessel, data["mj"])
                    if self.deorbit_ut is not None or self.land_after:
                        try:                 # Landing tab: is the tablet's deorbit node still there; landing queued
                            data["mj"]["deorbit"] = self.deorbit_ut is not None and any(
                                abs(n.ut - self.deorbit_ut) < 1.0 for n in vessel.control.nodes)
                            if not data["mj"]["deorbit"] and not self.land_after:
                                self.deorbit_ut = None
                        except Exception as exc:
                            if not is_rpc_error(exc):
                                raise
                        data["mj"]["land_after"] = bool(self.land_after)
                    self.hold_after_rendezvous(sc, vessel, data["mj"])
                    self.hold_after_ascent(sc, vessel, data["mj"])
                    self.land_after_burn(conn, vessel, data["mj"])
                    self.hold_after_burn(sc, vessel, data["mj"])
                    try:
                        self.coast_warp(sc, vessel, data["mj"])
                    except Exception as exc:
                        if not is_rpc_error(exc):
                            raise
                        log(f"Coast warp failed: {first_line(exc)}")
                    try:
                        self.auto_orbit_speed(sc, vessel)
                    except Exception as exc:
                        if not is_rpc_error(exc):
                            raise
                        log(f"Navball auto switch failed: {first_line(exc)}")
                    self.log_mj_landing(sc, vessel, data["mj"])
                    if ("prev" in LAND_ACCEL and data["mj"].get("ok") and not data["mj"].get("land_on")
                            and not self.land_after and time.monotonic() - LAND_ACCEL.get("at", 0) > 10):
                        land_accel_restore(conn.mech_jeb)   # landing over (touchdown, Cancel, MechJeb off): full thrust
                    try:
                        self.mj_stuck_guard(conn, sc, vessel, data["mj"])
                    except Exception as exc:
                        if not is_rpc_error(exc):
                            raise
                        log(f"MechJeb stuck check failed: {first_line(exc)}")
                    try:
                        self.touchdown_watch(conn, sc, vessel, data["mj"])
                    except Exception as exc:             # new code (2026-11-22): never let it stop the loop mid-landing
                        if not getattr(self, "touch_failed", False):
                            log(f"Touchdown watch failed: {first_line(exc)}", exc=not is_rpc_error(exc))
                        self.touch_failed = True
                    data["touch"] = self.touch_info()
                    try:
                        self.landing_warp_guard(sc, data["mj"])
                    except Exception as exc:
                        if not is_rpc_error(exc):
                            raise
                        log(f"Landing warp stop failed: {first_line(exc)}")
                    try:
                        self.node_warp_guard(sc, vessel)
                    except Exception as exc:
                        if not is_rpc_error(exc):
                            raise
                        log(f"Node warp guard failed: {first_line(exc)}")
                    ready = data["mj"].get("ok")
                    if ready != getattr(self, "mj_ready", None):
                        self.mj_ready = ready
                        log("MechJeb link: " + ("ready" if ready else "NOT ready (" + str(data["mj"].get("why")) + ")"))
                    data["map_view"] = sc.camera.mode == sc.CameraMode.map
                    data["fuel"] = stage_fuel(vessel)
                    data["node"] = read_node(vessel)
                    data["soi"] = soi_change(sc, vessel)   # Maneuver: "Warp to <body>" (Roger 2026-11-26, C)
                    data["eng"] = engine_state(vessel)
                    data["target"] = target_state(sc, vessel)
                    data["window"] = None                # Launch tab: time to the launch window (on the ground only)
                    if (vessel.situation.name in ("pre_launch", "landed", "splashed") and data["target"]
                            and data["target"].get("kind") == "vessel"):
                        try:
                            data["window"] = launch_window(sc, vessel, sc.target_vessel, data["mj"].get("phase_angle") or 0.0)
                        except Exception as exc:
                            if not is_rpc_error(exc):
                                raise
                    try:
                        self.stop_warp_before_launch(sc, vessel, data["mj"], data["window"])
                    except Exception as exc:
                        if not is_rpc_error(exc):
                            raise
                        log(f"Launch warp stop failed: {first_line(exc)}")
                    data["here"] = here_state(vessel)
                    data["steadying"] = self.steadying
                    data["auto_sci"] = self.auto_sci
                    data["mission"] = MISSION.page()   # the page's mission values (landing spot / choice, guided step)
                    plan = self.launch_plan
                    if plan is not None and vessel.situation.name not in ("pre_launch", "landed", "splashed"):
                        self.launch_plan = plan = None   # lifted off: the plan is done
                    data["launch_plan"] = None if plan is None else {
                        "in": plan["ut"] - sc.ut, "ahead": plan["ahead"], "armed": plan["armed"]}
                    if self.auto_sci and tick % 2 == 0:
                        self.auto_science(vessel)
                    data["sun"] = sun_geometry(vessel)
                    data["has_solar"] = any_deployable(vessel.parts.solar_panels)
                    data["has_antenna"] = any_deployable(vessel.parts.antennas)
                    data["has_ladder"], data["ladder_out"] = ladder_state(vessel)      # Controls tab, no action groups
                    data["has_bay"], data["bay_open"] = bay_state(vessel)
                    data["has_engines"], data["engines_on"] = engines_running(vessel)
                    data["subsolar"] = subsolar_point(vessel)
                    if tick % 2 == 0:
                        data["science"] = science_state(vessel)
                    if tick % 5 == 0:
                        data["waypoints"] = read_waypoints(conn, vessel)
                    if tick % 2 == 0:
                        data["heat"], data["hot_part"], data["hot_k"], data["hot_max_k"] = hottest_part(vessel, limits)
                    self.data = data
                except Exception as exc:
                    if not is_rpc_error(exc):
                        return               # game gone; the main loop starts a new session
                tick += 1
                self.wake.wait(1.0)
                self.wake.clear()
        except Exception:
            pass
        finally:
            try:
                conn.close()
            except Exception:
                pass


def read_mechjeb(conn):
    """MechJeb state through kRPC's MechJeb service (kRPC 0.8, MechJeb 2.15), or {"ok": False} when it is not there."""
    try:
        mj = conn.mech_jeb
        if not mj.ready:
            return {"ok": False, "why": "not ready"}
        ascent = mj.ascent_guidance
        out = {"ok": True, "ascent_on": ascent.enabled, "status": ascent.status,
               "path": 1 if ascent.ascent_type.name == "pvg" else 0,     # 0 Classic, 1 PVG (MechJeb 2.15 has no Stock GT)
               "alt": ascent.desired_orbit_altitude, "inc": ascent.desired_inclination,
               "autostage": ascent.settings.autostage, "exec_on": mj.maneuver_planner.executing_node}
    except Exception as exc:
        return {"ok": False, "why": first_line(exc)}
    try:                                     # Launch tab: timed launch ("normal", "rendezvous", "target_plane")
        out["launch_mode"] = ascent.launch_mode.name
        out["phase_angle"] = ascent.launch_phase_angle
    except Exception:
        pass
    try:                                     # Rendezvous tab: MechJeb's rendezvous autopilot
        rdv = mj.rendezvous_autopilot
        out["rdv_on"] = rdv.enabled
        out["rdv_dist"] = rdv.desired_distance
        try:
            out["rdv_status"] = rdv.status
        except Exception:
            pass
    except Exception:
        pass
    try:                                     # Landing tab: MechJeb's landing autopilot
        land = mj.landing_guidance
        out["land_on"] = land.enabled
        out["land_speed"] = land.touchdown_speed
        try:
            out["land_status"] = land.status
        except Exception:
            pass
    except Exception:
        pass
    try:                                     # Docking tab: MechJeb's docking autopilot
        dock = mj.docking_autopilot
        out["dock_on"] = dock.enabled
        out["dock_speed"] = dock.speed_limit
        try:
            out["dock_status"] = dock.status
        except Exception:
            pass
    except Exception:
        pass
    return out


SOI_WARP_AFTER = 10.0      # s: "Warp to encounter" stops this long after entering the next sphere of influence


def soi_change(sc, vessel):
    """The next sphere-of-influence change on the current path: {"t": s from now, "body": the body after it, "kind":
    "enter" (an encounter) / "leave" (escaping to the parent)}, or None."""
    try:
        orbit = vessel.orbit
        t = orbit.time_to_soi_change
        if not math.isfinite(t) or t <= 0:
            return None
        nxt = orbit.next_orbit
        if nxt is None:
            return None
        here = orbit.body
        leave = here.orbit is not None and nxt.body.name == here.orbit.body.name
        return {"t": t, "body": nxt.body.name, "kind": "leave" if leave else "enter"}
    except Exception:
        return None


def read_node(vessel):
    """The next maneuver node and the orbit it leads to, or None when there is no node."""
    try:
        nodes = vessel.control.nodes
        if not nodes:
            return None
        node = nodes[0]
        after = node.orbit
        aim = None
        try:                                 # where the burn points, seen from the vessel (y = nose, x = right, z = bottom)
            bx, by, bz = node.remaining_burn_vector(vessel.reference_frame)
            size = math.sqrt(bx * bx + by * by + bz * bz)
            if size > 1e-6:
                side = math.sqrt(bx * bx + bz * bz)
                aim = {"deg": math.degrees(math.atan2(side, by)),
                       "x": bx / side if side > 1e-9 else 0.0, "z": bz / side if side > 1e-9 else 0.0}
        except Exception:
            pass
        return {"count": len(nodes), "dv": node.remaining_delta_v, "total": node.delta_v, "t": node.time_to, "aim": aim,
                "nu": vessel.orbit.true_anomaly_at_ut(node.ut), "nu2": after.true_anomaly_at_ut(node.ut), "a2": after.semi_major_axis,
                "ap": after.apoapsis_altitude, "pe": after.periapsis_altitude, "e": after.eccentricity, "inc": after.inclination,
                "argpe": after.argument_of_periapsis, "lan": after.longitude_of_ascending_node}
    except Exception:
        return None


G0 = 9.80665
PROPELLANTS = ("LiquidFuel", "Oxidizer", "SolidFuel", "XenonGas")


def burn_time(vessel, dv):
    """Seconds a burn of dv m/s takes with the engines active now (rocket equation, vacuum Isp), and how it was found.
    (None, reason) when no engine gives thrust (for example the lander engine is not staged yet)."""
    thrust, mass = vessel.available_thrust, vessel.mass
    if thrust <= 0 or mass <= 0:
        return None, "no engine thrust"
    isp = vessel.vacuum_specific_impulse
    if isp and isp > 0:
        ve = isp * G0
        return mass * ve / thrust * (1 - math.exp(-dv / ve)), f"{thrust / 1000:.0f} kN"
    return dv * mass / thrust, f"{thrust / 1000:.0f} kN"


def engine_state(vessel):
    """Engine numbers for the Maneuver tab: vacuum Isp (s) and full thrust (N) of the active engines, and the delta-v
    left in the stage that is burning, from its propellant mass and the rocket equation ("src": "stage", or "vessel"
    when the stage's tanks could not be told apart and the whole vessel was counted)."""
    out = {"isp": None, "thrust": None, "dv": None, "src": None}
    try:
        out["isp"] = vessel.vacuum_specific_impulse
        out["thrust"] = vessel.available_thrust
    except Exception:
        return out
    try:
        stage = vessel.control.current_stage
        pools = [("stage", vessel.decouple_stage_at(stage - 1).resources(False)), ("vessel", vessel.resources)]
    except Exception:
        pools = [("vessel", vessel.resources)]
    mass = vessel.mass
    for src, pool in pools:
        try:
            fuel = sum(r.amount * r.density for r in pool.all if r.name in PROPELLANTS)
        except Exception:
            continue
        if fuel > 0:
            isp = out["isp"] or 0
            if isp > 0 and mass > fuel:
                out["dv"] = isp * G0 * math.log(mass / (mass - fuel))
            out["src"] = src
            break
    if out["src"] is None:
        out["dv"], out["src"] = 0.0, "stage"
    return out


def here_state(vessel):
    """The body the ship is going round and what that body goes round (None for the star): the Maneuver tab offers
    "Return home" at a moon and "Interplanetary" at a planet."""
    try:
        body = vessel.orbit.body
        parent = body.orbit.body if body.orbit is not None else None
        return {"name": body.name, "around": parent.name if parent is not None else None,
                "around_star": parent is not None and parent.orbit is None}
    except Exception:
        return None


def target_state(sc, vessel):
    """The game's target (vessel or body): name, its orbit when it goes round the same body as the vessel, closest
    approach and relative inclination. None when nothing is targeted."""
    try:
        target = sc.target_vessel
        kind = "vessel"
        if target is None:
            target, kind = sc.target_body, "body"
        if target is None:
            return None
        out = {"name": target.name, "kind": kind, "same": False}
        orbit = vessel.orbit
        if kind == "body":
            close_up(out, target, vessel, orbit)
        try:                                     # distance and relative speed for the title line (inertial frame)
            frame = orbit.body.non_rotating_reference_frame
            px, py, pz = target.position(vessel.reference_frame)
            out["dist"] = math.sqrt(px * px + py * py + pz * pz)
            va, vb = vessel.velocity(frame), target.velocity(frame)
            out["rel_v"] = math.sqrt(sum((a - b) ** 2 for a, b in zip(va, vb)))
        except Exception:
            pass
        torbit = target.orbit
        if torbit is None:
            return out
        out["same"] = torbit.body.name == orbit.body.name
        if not out["same"]:
            out["around"] = torbit.body.name
            return out
        for key, attr in (("a", "semi_major_axis"), ("e", "eccentricity"), ("inc", "inclination"), ("argpe", "argument_of_periapsis"),
                          ("lan", "longitude_of_ascending_node"), ("nu", "true_anomaly"), ("ap", "apoapsis_altitude"), ("pe", "periapsis_altitude")):
            try:
                out[key] = getattr(torbit, attr)
            except Exception:
                out[key] = None
        try:
            out["rel_inc"] = orbit.relative_inclination(torbit)
        except Exception:
            pass
        try:
            ca = orbit.next_closest_approach(torbit)              # kRPC 0.8 (was time_of / distance_at_closest_approach)
            when = ca.ut
            out["ca_t"] = when - sc.ut
            out["ca_d"] = ca.distance
            out["ca_nu"] = orbit.true_anomaly_at_ut(when)          # Rendezvous diagram: where both are at closest approach
            out["ca_tnu"] = torbit.true_anomaly_at_ut(when)
        except Exception:
            pass
        if kind == "vessel":
            out["rel"] = relative_motion(sc, vessel, target)
        # Fine-tune "before -> after": a moon's periapsis on the encounter now and after the next node,
        # or for a vessel the closest approach after the next node
        try:
            if kind == "body":
                nxt = orbit.next_orbit
                out["enc_pe"] = nxt.periapsis_altitude if nxt is not None and nxt.body.name == target.name else None
            nodes = vessel.control.nodes
            if nodes:
                after = nodes[0].orbit
                if kind == "body":
                    nxt = after.next_orbit
                    out["enc_pe_after"] = nxt.periapsis_altitude if nxt is not None and nxt.body.name == target.name else None
                else:
                    out["ca_after"] = after.next_closest_approach(torbit).distance
                out["after_ok"] = True
        except Exception:
            pass
        return out
    except Exception:
        return None


def relative_motion(sc, vessel, target):
    """Rendezvous close-up: where the ship is and how it drifts, seen from the target vessel. Axes follow the
    target's orbit: x = along its direction of travel (prograde), y = up (away from the body), z = distance out of
    the orbit plane (always >= 0: kRPC frames are left-handed, so the side is not told). Positions in m,
    velocities in m/s (ship minus target), closing > 0 when the distance is shrinking."""
    try:
        body = vessel.orbit.body
        inertial = body.non_rotating_reference_frame
        # origin at the ship, axes fixed in space: one call each gives target minus ship
        here = sc.ReferenceFrame.create_hybrid(position=vessel.reference_frame, rotation=inertial)
        rx, ry, rz = target.position(here)
        vx, vy, vz = target.velocity(here)
        r, v = (-rx, -ry, -rz), (-vx, -vy, -vz)
        pt, vt = target.position(inertial), target.velocity(inertial)

        def unit(a):
            size = math.sqrt(sum(c * c for c in a))
            return tuple(c / size for c in a) if size > 1e-9 else None

        def dot(a, b):
            return sum(x * y for x, y in zip(a, b))

        up = unit(pt)
        if up is None:
            return None
        along = unit(tuple(a - dot(vt, up) * u for a, u in zip(vt, up)))
        if along is None:
            return None
        x, y = dot(r, along), dot(r, up)
        side = math.sqrt(max(0.0, dot(r, r) - x * x - y * y))
        dist = math.sqrt(dot(r, r))
        out = {"ut": sc.ut, "x": x, "y": y, "z": side, "vx": dot(v, along), "vy": dot(v, up),
               "closing": -dot(r, v) / dist if dist > 1e-6 else 0.0}
        try:                                 # where the nose points, on the same axes (the close-up's ship arrow)
            nose = vessel.direction(inertial)
            out["nx"], out["ny"] = dot(nose, along), dot(nose, up)
        except Exception:
            pass
        return out
    except Exception:
        return None


DOCK_FAST_M = 500.0      # m: closer than this the docking values are read 5 times a second instead of once


def part_name(part):
    """A part's name for the tablet: its title, plus its name tag when Roger gave it one."""
    try:
        tag = part.tag
    except Exception:
        tag = ""
    return part.title + (f" '{tag}'" if tag else "")


def port_name(port):
    return part_name(port.part)


def port_size(port):
    """"Jr", "Sr" or "" (standard) from the part's internal name or title; only ports of the same size can dock.
    A guess for mod parts."""
    try:
        name, title = port.part.name.lower(), port.part.title.lower()
    except Exception:
        return None
    if name == "dockingport3" or "jr" in title:
        return "Jr"
    if "large" in name or "sr" in title:
        return "Sr"
    return ""


# The docking port Roger chose on the Docking tab: KSP drops a port target when the ship is far away (the target goes
# back to the whole vessel), so the tablet keeps the choice and sets it again within DOCK_RETARGET_M.
class KeptPort(dict):
    """CHOSEN_PORT: also kept in the mission memory (2026-11-24), so a server restart mid-docking keeps the choice."""

    def update(self, *args, **kwargs):
        super().update(*args, **kwargs)
        MISSION.set("chosen_port", {"vessel": self.get("vessel"), "part": self.get("part")})


CHOSEN_PORT = KeptPort(vessel=None, part=None)
dict.update(CHOSEN_PORT, {k: v for k, v in (MISSION.get("chosen_port") or {}).items() if k in ("vessel", "part")})
DOCK_RETARGET_M = 190.0
DOCK_RETARGET_S = 3.0      # s between tries: KSP sometimes drops the port target again at once (seen 5 times / s)
RETARGET = {"last": 0.0, "tries": 0, "logged": None}
SIZE_WORD = {"Jr": "Jr.", "Sr": "Sr.", "": "standard"}


def my_docking_port(vessel):
    """(the docking port the ship is controlled from, True), else (its first free port, False), else (None, False)."""
    ports = vessel.parts.docking_ports
    if not ports:
        return None, False
    try:
        controlling = vessel.parts.controlling
        for port in ports:
            if port.part == controlling:
                return port, True
    except Exception:
        pass
    free = [p for p in ports if p.state.name == "ready"]
    return (free or ports)[0], False


def dock_state(sc, vessel):
    """Docking tab: our docking port against the target's docking port, seen from our ship (x = right, up, y = forward).
    along = how far in front of their port we are; ox / oy = where their port's line is, to our right / above us (m)
    (translate that way); dox / doy = how fast ox / oy change; ang = angle between our nose and their port's line
    (deg) and ax / ay = which way to turn the nose; closing > 0 = getting nearer (m/s). Without a target port only
    the distance and closing speed to the target vessel. {"target": None} when nothing is targeted."""
    port, controlling = my_docking_port(vessel)
    out = {"ut": sc.ut, "has_port": port is not None, "ctrl": controlling, "my_state": port.state.name if port else None}
    if port is not None and out["my_state"] == "docked" and CHOSEN_PORT["vessel"] is not None:
        CHOSEN_PORT.update(vessel=None, part=None)          # docked: that port choice is done (mission memory)
        log("Docked: their port choice forgotten")
    if port is not None:
        out["my_port"] = port_name(port)
    try:                                     # the "Control from" button shows where the ship is flown from
        out["ctrl_name"] = part_name(vessel.parts.controlling)
    except Exception:
        pass
    tport = sc.target_docking_port
    target = tport.part.vessel if tport is not None else sc.target_vessel
    if target is None:
        out["target"] = None
        return out
    out["target"] = target.name
    if tport is None and CHOSEN_PORT["vessel"] == target._object_id:      # KSP dropped the port target: use the choice
        try:
            match = [p for p in target.parts.docking_ports if p.part._object_id == CHOSEN_PORT["part"]]
        except Exception:
            match = []
        if match:
            tport = match[0]
            try:
                x, y, z = tport.position(vessel.reference_frame)
                now = time.time()
                if (math.sqrt(x * x + y * y + z * z) < DOCK_RETARGET_M and tport.state.name == "ready"
                        and now - RETARGET["last"] >= DOCK_RETARGET_S):
                    RETARGET["last"] = now
                    RETARGET["tries"] += 1
                    sc.target_docking_port = tport
                    pick = (CHOSEN_PORT["vessel"], CHOSEN_PORT["part"])
                    if RETARGET["logged"] != pick:              # one log line per chosen port, then only every 20th try
                        RETARGET["logged"] = pick
                        RETARGET["tries"] = 1
                        log(f"Docking: target port set again ({port_name(tport)}), KSP had dropped it")
                    elif RETARGET["tries"] % 20 == 0:
                        log(f"Docking: KSP keeps dropping the port target ({RETARGET['tries']} tries so far)")
            except Exception:
                pass
    if port is not None and tport is not None:
        out["my_size"], out["t_size"] = port_size(port), port_size(tport)
    if tport is not None:
        out["t_port"] = port_name(tport)
        out["t_state"] = tport.state.name
    ship = vessel.reference_frame
    inertial = vessel.orbit.body.non_rotating_reference_frame

    def dot(a, b):
        return sum(x * y for x, y in zip(a, b))

    mine = port.position(ship) if port else (0.0, 0.0, 0.0)
    nose = port.direction(ship) if port else (0.0, 1.0, 0.0)
    theirs = tport.position(ship) if tport is not None else target.position(ship)
    r = tuple(a - b for a, b in zip(mine, theirs))              # us, seen from their port
    dist = math.sqrt(dot(r, r))
    out["dist"] = dist
    # relative velocity (ship minus target) on the ship's axes: measured in a frame that does not turn, then projected
    here = sc.ReferenceFrame.create_hybrid(position=ship, rotation=inertial)
    tv = target.velocity(here)
    axes = [sc.transform_direction(a, ship, inertial) for a in ((1, 0, 0), (0, 1, 0), (0, 0, 1))]
    v = tuple(-dot(tv, a) for a in axes)
    if tport is None:
        out["closing"] = -dot(r, v) / dist if dist > 1e-6 else 0.0
        return out
    axis = tport.direction(ship)                                # out of their port
    along = dot(r, axis)
    lat = tuple(a - along * c for a, c in zip(r, axis))
    va = dot(v, axis)
    lv = tuple(a - va * c for a, c in zip(v, axis))
    want = tuple(-c for c in axis)                              # where our nose should point
    ang = math.degrees(math.acos(max(-1.0, min(1.0, dot(nose, want)))))
    out.update(along=along, ox=-lat[0], oy=lat[2], dox=-lv[0], doy=lv[2], closing=-va, ang=ang,
               ax=want[0], ay=-want[2])                         # ship z points down: up = -z
    return out


def close_up(out, body, vessel, orbit):
    """For the Maneuver close-up of a moon / planet target: its size, and the shape of the ship's path inside its gravity
    now ("enc") and after the next node ("enc_after"): periapsis altitude, eccentricity, inclination, time to periapsis."""
    def shape(o):
        return {"pe": o.periapsis_altitude, "e": o.eccentricity, "inc": o.inclination, "tpe": o.time_to_periapsis}

    def at_body(o):
        if o is None:
            return None
        if o.body.name == body.name:
            return o
        nxt = o.next_orbit
        return nxt if nxt is not None and nxt.body.name == body.name else None
    try:
        out["radius"] = body.equatorial_radius
        out["atm"] = body.atmosphere_depth if body.has_atmosphere else 0
        out["inside"] = orbit.body.name == body.name
        enc = at_body(orbit)
        out["enc"] = shape(enc) if enc is not None else None
        nodes = vessel.control.nodes
        if nodes:
            enc = at_body(nodes[0].orbit)
            out["enc_after"] = shape(enc) if enc is not None else None
    except Exception:
        pass


def sun_geometry(vessel):
    """Where the star is, seen in the vessel's orbit plane: {"phi": angle from the periapsis direction, measured the way
    the vessel moves, "beta": angle of the star above / below the orbit plane}. None when orbiting the star itself."""
    try:
        body = vessel.orbit.body
        star = body
        while star.orbit is not None:
            star = star.orbit.body
        if star.name == body.name:
            return None
        frame = body.non_rotating_reference_frame
        r, v, s = vessel.position(frame), vessel.velocity(frame), star.position(frame)
        dot = lambda a, b: a[0] * b[0] + a[1] * b[1] + a[2] * b[2]
        cross = lambda a, b: (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])
        unit = lambda a: tuple(c / math.sqrt(dot(a, a)) for c in a)
        rh, sh = unit(r), unit(s)
        n = unit(cross(r, v))
        ahead = cross(n, rh)                 # in the orbit plane, 90 degrees ahead of the vessel (formula works in left-handed frames too)
        phi = math.atan2(dot(sh, ahead), dot(sh, rh))
        beta = math.asin(max(-1.0, min(1.0, dot(n, sh))))
        return {"phi": phi + vessel.orbit.true_anomaly, "beta": beta, "star": star.name}
    except Exception:
        return None


def subsolar_point(vessel):
    """Latitude / longitude (degrees) of the point on the body with the star straight overhead; None around the star."""
    try:
        body = vessel.orbit.body
        star = body
        while star.orbit is not None:
            star = star.orbit.body
        if star.name == body.name:
            return None
        frame = body.reference_frame
        pos = star.position(frame)
        return {"lat": body.latitude_at_position(pos, frame), "lon": body.longitude_at_position(pos, frame)}
    except Exception:
        return None


def science_state(vessel):
    """Experiments on board: how many, how many already hold data, how many could run here now, and the science
    still to be had here by running the ready ones ("here": points, each subject counted once; None if unreadable;
    "new": how many ready experiments would earn something)."""
    try:
        experiments = vessel.parts.experiments
    except Exception:
        return None
    total = full = ready = new = 0
    subjects, readable = {}, False
    for experiment in experiments:
        total += 1
        try:
            if experiment.has_data:
                full += 1
            elif experiment.available and not experiment.inoperable:
                ready += 1
                try:
                    subject = experiment.science_subject
                    value = max(0.0, subject.science_cap - subject.science)
                    readable = True
                    if value > 0.05:
                        new += 1
                    subjects[subject.title] = value
                except Exception:
                    pass
        except Exception:
            pass
    crew = None                              # crew who can do EVA reports / surface samples (tourists can't)
    try:
        crew = sum(1 for member in vessel.crew if member.type.name != "tourist")
    except Exception:
        try:
            crew = vessel.crew_count
        except Exception:
            pass
    return {"total": total, "full": full, "ready": ready, "new": new,
            "here": sum(subjects.values()) if readable else None, "crew": crew}


PARK_BELOW = 60000.0   # m: parking orbit this far below the target (Taxi 5: 20 km below caught up only ~18 deg/h)


def target_ascent(vessel, target):
    """Launch tab: MechJeb ascent settings for reaching a vessel target, or None when it does not apply (not on the
    ground, no vessel target around the same body). Target Ap = PARK_BELOW (60 km) below the target's periapsis, rounded to 10 km,
    at least 10 km above the atmosphere (the same suggestion the page shows); inclination = the target's (degrees,
    positive: MechJeb's "launch into plane" picks the direction itself)."""
    if vessel.situation.name not in ("pre_launch", "landed", "splashed") or target is None or target.orbit is None:
        return None
    body = vessel.orbit.body
    if target.orbit.body.name != body.name:
        return None
    atm = body.atmosphere_depth if body.has_atmosphere else 0.0
    pe = target.orbit.periapsis_altitude
    floor = math.ceil((atm + 10000) / 10000) * 10000
    alt = max(floor, round((pe - PARK_BELOW) / 10000) * 10000) if pe > atm + 15000 else None
    return {"alt": alt, "inc": round(math.degrees(target.orbit.inclination), 1)}


def apply_target_ascent(ascent, settings):
    """Puts target_ascent() settings into MechJeb's ascent autopilot; returns a short text for the answer."""
    parts = []
    if settings["alt"] is not None:
        ascent.desired_orbit_altitude = float(settings["alt"])
        parts.append(f"Target Ap {settings['alt'] / 1000:.0f} km")
    ascent.desired_inclination = settings["inc"]
    parts.append(f"inclination {settings['inc']:.1f}°")
    return ", ".join(parts)


def launch_window(sc, vessel, target, phase_deg=0.0):
    """Launch tab, on the ground with a vessel target around the same body: about how long until
    "plane" = the launch site passes under the target's orbit plane, and
    "phase" = the target is phase_deg ahead of the launch site (MechJeb's launch phase angle), seconds or None.
    The site turns with the body; the target moves on a circle at its mean motion (fine for a station). Only
    direction-free vector maths, so the left-handed kRPC frames do not matter. MechJeb's own timing may differ a bit."""
    body = vessel.orbit.body
    if target is None or target.orbit is None or target.orbit.body.name != body.name:
        return None
    frame = body.non_rotating_reference_frame
    p0, v0 = vessel.position(frame), vessel.velocity(frame)
    rt, vt = target.position(frame), target.velocity(frame)
    return window_maths(p0, v0, rt, vt, body.rotational_speed, 2 * math.pi / target.orbit.period, phase_deg, smart=True)


SMART_AHEAD = (16.0, 34.0, 22.0)   # deg the target should be ahead of the pad at a "smart" launch: lowest, highest, best
                                   # (Taxi 2 / 3, 2026-11-16: the ascent costs ~12 deg, so 22 at launch = ~10 ahead in orbit)
SMART_DAYS = 30                     # how many of the body's days ahead the smart launch looks


def window_maths(p0, v0, rt, vt, omega, n_t, phase_deg, smart=False):
    """launch_window without kRPC (testable): p0 / v0 = site position / velocity, rt / vt = target's, all in the
    body's non-rotating frame (y = polar axis); omega = body rotation, n_t = target mean motion (rad/s)."""
    def dot(a, b):
        return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]

    def cross(a, b):
        return a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]

    def unit(a):
        size = math.sqrt(dot(a, a))
        return tuple(c / size for c in a)
    if omega <= 0 or math.hypot(v0[0], v0[2]) < 1e-3:
        return None
    # site: circle around the polar axis (y), turning the way it moves now
    rs = (p0[0], 0.0, p0[2])
    rs_len = math.hypot(p0[0], p0[2])
    us = tuple(c * rs_len for c in unit((v0[0], 0.0, v0[2])))

    def site(t):
        return tuple((0.0, p0[1], 0.0)[i] + rs[i] * math.cos(omega * t) + us[i] * math.sin(omega * t) for i in range(3))
    # target: circle in its own plane at its mean motion
    r2 = dot(rt, rt)
    vperp = tuple(vt[i] - dot(vt, rt) / r2 * rt[i] for i in range(3))
    ut = tuple(c * math.sqrt(r2) for c in unit(vperp))

    def tgt(t):
        return tuple(rt[i] * math.cos(n_t * t) + ut[i] * math.sin(n_t * t) for i in range(3))
    n = unit(cross(rt, vt))                  # orbit normal (the handedness cancels out below)

    def phase(t):                            # degrees the target is ahead of the site, in its direction of travel
        s, r = site(t), tgt(t)
        sp = tuple(s[i] - dot(s, n) * n[i] for i in range(3))
        return math.degrees(math.atan2(dot(cross(sp, r), n), dot(sp, r)))

    day = 2 * math.pi / omega
    out = {"plane": None, "phase": None, "smart": None}
    step = day / 720
    t, prev = 0.0, dot(n, site(0.0))
    while t < day * 1.01:                    # next time the site crosses the plane
        cur = dot(n, site(t + step))
        if (prev < 0) != (cur < 0):
            lo, hi = t, t + step
            for _ in range(30):
                mid = (lo + hi) / 2
                if (dot(n, site(lo)) < 0) != (dot(n, site(mid)) < 0):
                    hi = mid
                else:
                    lo = mid
            out["plane"] = (lo + hi) / 2
            break
        prev, t = cur, t + step

    def wrap(a):
        return (a + 180.0) % 360.0 - 180.0
    span = min(20 * day, 50 * 2 * math.pi / max(1e-9, abs(n_t - omega)))
    step = min(day / 720, span / 4000)
    t, prev = 0.0, wrap(phase(0.0) - phase_deg)
    while t < span:                          # next time the phase difference passes zero (not a +-180 wrap)
        cur = wrap(phase(t + step) - phase_deg)
        if (prev < 0) != (cur < 0) and abs(cur - prev) < 90:
            out["phase"] = t + step * abs(prev) / max(1e-9, abs(cur - prev))
            break
        prev, t = cur, t + step
    if smart:
        out["smart"] = smart_pass(site, n, phase, day)
    return out


def smart_pass(site, n, phase, day):
    """Realistic launch (Roger 2026-11-16): of the next plane passes (the pad under the target's orbit plane, about two
    per day) the first one with the target SMART_AHEAD[0..1] deg ahead of the pad; else the one nearest SMART_AHEAD[2].
    {"t": s from now, "ahead": deg, "passes": how many passes were looked at} or None."""
    lo_ok, hi_ok, best = SMART_AHEAD

    def side(t):
        s = site(t)
        return n[0] * s[0] + n[1] * s[1] + n[2] * s[2] < 0
    step, t, prev = day / 360, 0.0, side(0.0)
    fallback, passes = None, 0
    while t < day * SMART_DAYS:
        cur = side(t + step)
        if cur != prev:
            lo, hi = t, t + step
            for _ in range(30):
                mid = (lo + hi) / 2
                if side(lo) != side(mid):
                    hi = mid
                else:
                    lo = mid
            when = (lo + hi) / 2
            ahead = phase(when)
            passes += 1
            if lo_ok <= ahead <= hi_ok:
                return {"t": when, "ahead": ahead, "passes": passes}
            if fallback is None or abs(ahead - best) < abs(fallback["ahead"] - best):
                fallback = {"t": when, "ahead": ahead, "passes": passes}
        prev, t = cur, t + step
    return fallback


def phase_ahead(rs, rt, vt):
    """Degrees the target (position rt, velocity vt) is ahead of a ship at rs, measured in the target's orbit plane in
    its direction of travel (same frame for all three)."""
    def dot(a, b):
        return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]

    def cross(a, b):
        return a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]
    nrm = cross(rt, vt)
    size = math.sqrt(dot(nrm, nrm))
    n = tuple(c / size for c in nrm)
    sp = tuple(rs[i] - dot(rs, n) * n[i] for i in range(3))
    return math.degrees(math.atan2(dot(cross(sp, rt), n), dot(sp, rt)))


def read_waypoints(conn, vessel):
    """Contract and custom waypoints on the body the vessel is at (at most 20)."""
    try:
        body = vessel.orbit.body.name
        out = []
        for waypoint in conn.space_center.waypoint_manager.waypoints:
            if waypoint.body.name == body:
                out.append({"name": waypoint.name, "lat": waypoint.latitude, "lon": waypoint.longitude})
            if len(out) >= 20:
                break
        return out
    except Exception:
        return None


def any_deployable(parts):
    """True when at least one of these panels / antennas can extend and retract (None when it cannot be read)."""
    try:
        return any(part.deployable for part in parts)
    except Exception:
        return None


LADDER_MODULE = "RetractableLadder"


def ladder_events(module):
    """(extend event, retract event) a retractable ladder offers right now (only one is active at a time); kRPC
    has Module.event_list (PartEvent: name, gui_name, active, trigger()), not the older Module.events."""
    ext = ret = None
    for ev in module.event_list:
        if not ev.active:
            continue
        low = (ev.name + " " + ev.gui_name).lower()
        if "extend" in low:
            ext = ev
        elif "retract" in low:
            ret = ev
    return ext, ret


def ladder_state(vessel):
    """(has retractable ladders, any of them extended); (None, None) when it cannot be read."""
    try:
        mods = vessel.parts.modules_with_name(LADDER_MODULE)
        if not mods:
            return False, False
        return True, any(ladder_events(m)[1] is not None for m in mods)
    except Exception:
        return None, None


def engines_running(vessel):
    """(has engines, any engine active) for the Controls tab; (None, None) when it cannot be read."""
    try:
        engines = vessel.parts.engines
        return bool(engines), any(e.active for e in engines)
    except Exception:
        return None, None


def bay_state(vessel):
    """(has cargo / service bays, any of them open); (None, None) when it cannot be read."""
    try:
        bays = vessel.parts.cargo_bays
        if not bays:
            return False, False
        return True, any(bay.open for bay in bays)
    except Exception:
        return None, None


def stage_fuel(vessel):
    """Fraction of liquid + solid fuel left in the stage that is burning (whole vessel as a fallback)."""
    try:
        stage = vessel.control.current_stage
        pools = [vessel.decouple_stage_at(stage - 1).resources(False), vessel.resources]
    except Exception:
        pools = [vessel.resources]
    for pool in pools:
        try:
            have = pool.amount("LiquidFuel") + pool.amount("SolidFuel")
            full = pool.max("LiquidFuel") + pool.max("SolidFuel")
            if full > 0:
                return have / full
        except Exception:
            continue
    return None


def hottest_part(vessel, limits, most=150):
    """(temperature as a fraction of its limit, part title) for the part closest to overheating."""
    worst, title, temp, limit = 0.0, "", None, None
    for part in vessel.parts.all[:most]:
        try:
            if part not in limits:
                limits[part] = (part.max_temperature, part.max_skin_temperature)
            core, skin = limits[part]
            t_core, t_skin = part.temperature, part.skin_temperature
            for level, t, lim in ((t_core / core if core else 0, t_core, core), (t_skin / skin if skin else 0, t_skin, skin)):
                if level > worst:
                    worst, title, temp, limit = level, part.title, t, lim
        except Exception:
            continue                         # part destroyed or decoupled since the list was read
    return worst, title, temp, limit


# ---------------------------------------------------------------- Reentry tab: chutes, ablator, landing prediction

KSC_LAT, KSC_LON = -0.0972, -74.5577   # Kerbin's Space Center
MJ_EXEC_LEAD = 30.0                    # s: MechJeb's node executor ends its warp this long before the burn starts
LAUNCH_WARP_STOP_S = 20.0             # s before a timed launch the tablet stops any time warp (more at high warp)
REENTRY_EVERY_S = 2.0                  # s between landing predictions
PRED_STEP_S = 1.0                      # s per integration step in the air
PRED_MAX_S = 4000.0                    # s of flight in the air before the prediction gives up
DRAG_ALT_STEP = 500.0                  # m: drag is asked from the game on a grid of heights ...
DRAG_SPEED_STEP = math.log(1.03)       # ... and speeds 3% apart, then interpolated in between
GROUND_STEP_M = 400.0                  # m between ground heights under the predicted path (Landing side view) ...
GROUND_POINTS = 250                    # ... at most this many points
AIRLESS_TOP_M = 25000.0                # m: bodies without air: the fall is worked out step by step below this height ...
AIRLESS_PEAK_M = {"Mun": 7100, "Minmus": 5800, "Ike": 12800, "Gilly": 6500, "Moho": 7000, "Dres": 5800, "Vall": 8000,
                  "Tylo": 11500, "Bop": 21800, "Pol": 5700, "Eeloo": 3900}   # ... or below the highest peak, when known


def _vsub(a, b):
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _vadd(a, b, k=1.0):
    return (a[0] + k * b[0], a[1] + k * b[1], a[2] + k * b[2])


def _vmul(a, k):
    return (a[0] * k, a[1] * k, a[2] * k)


def _vdot(a, b):
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _vcross(a, b):
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def _vlen(a):
    return math.sqrt(_vdot(a, a))


def _vunit(a):
    n = _vlen(a)
    return _vmul(a, 1.0 / n) if n > 0 else a


def _rotate(v, k, angle):
    """v turned by angle about the unit axis k (Rodrigues, with the same cross product as everything else here)."""
    c, s = math.cos(angle), math.sin(angle)
    kxv, kv = _vcross(k, v), _vdot(k, v)
    return (v[0] * c + kxv[0] * s + k[0] * kv * (1 - c), v[1] * c + kxv[1] * s + k[1] * kv * (1 - c),
            v[2] * c + kxv[2] * s + k[2] * kv * (1 - c))


def great_circle(lat1, lon1, lat2, lon2, radius):
    p1, p2, dl = math.radians(lat1), math.radians(lat2), math.radians(lon2 - lon1)
    h = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return radius * 2 * math.asin(min(1.0, math.sqrt(h)))


def real_throttle(vessel):
    """How hard the engines push now (0-1): thrust / available thrust. vessel.control.throttle is only the player's
    throttle and read 0 all through MechJeb's 2026-11-22 Mun landing while it braked."""
    try:
        avail = vessel.available_thrust
        return max(0.0, min(1.0, vessel.thrust / avail)) if avail > 0 else 0.0
    except Exception:
        return 0.0


def dest_point(lat, lon, bearing_deg, dist, radius):
    """The point dist m from lat / lon toward bearing_deg, on a sphere of radius."""
    p1, d, t = math.radians(lat), dist / radius, math.radians(bearing_deg)
    p2 = math.asin(math.sin(p1) * math.cos(d) + math.cos(p1) * math.sin(d) * math.cos(t))
    lo = lon + math.degrees(math.atan2(math.sin(t) * math.sin(d) * math.cos(p1), math.cos(d) - math.sin(p1) * math.sin(p2)))
    return math.degrees(p2), (lo + 540.0) % 360.0 - 180.0


def compass_from(lat1, lon1, lat2, lon2):
    """8-point compass direction of point 2 seen from point 1."""
    p1, p2, dl = math.radians(lat1), math.radians(lat2), math.radians(lon2 - lon1)
    b = math.degrees(math.atan2(math.sin(dl) * math.cos(p2),
                                math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)))
    return ("N", "NE", "E", "SE", "S", "SW", "W", "NW")[int(((b % 360) + 22.5) // 45) % 8]


def chute_state(vessel):
    """Parachutes: how many, armed / open, and KSP's own 'safe to open' verdict (worst over the closed ones)."""
    chutes = vessel.parts.parachutes
    if not chutes:
        return {"n": 0}
    armed = opened = cut = 0
    safe, low = None, None
    rank = {"unsafe": 3, "risky": 2, "safe": 1}
    for chute in chutes:
        try:
            state = chute.state.name
            if state in ("semi_deployed", "deployed"):
                opened += 1
            elif state == "armed":
                armed += 1
            elif state == "cut":
                cut += 1                     # used and cut loose: cannot be armed again
            if state in ("stowed", "armed"):
                verdict = chute.safe_state.name
                if verdict in rank and (safe is None or rank[verdict] > rank[safe]):
                    safe = verdict
                alt = chute.deploy_altitude
                low = alt if low is None else min(low, alt)
        except Exception:
            continue                         # chute gone (decoupled / destroyed) since the list was read
    return {"n": len(chutes), "armed": armed, "open": opened, "cut": cut, "safe": safe, "deploy_alt": low}


def ablator_state(vessel):
    """Heat shield ablator on board (all parts together), or None when the ship has none."""
    try:
        res = vessel.resources
        if not res.has_resource("Ablator"):
            return None
        return {"amt": res.amount("Ablator"), "max": res.max("Ablator")}
    except Exception:
        return None


def landing_mass(vessel):
    """Mass of the part that comes down: the parts no decoupler drops (decouple_stage -1), e.g. the capsule without its
    service module (Taxi 5: planning with the whole ship landed 145 km short). Whole ship if that cannot be read."""
    try:
        mass = sum(part.mass for part in vessel.parts.all if part.decouple_stage == -1)
        return mass if mass > 0 else vessel.mass
    except Exception:
        return vessel.mass


class LandingPredictor:
    """Where the ship comes down, with air drag. The game is asked for the ship's drag (heat shield first, as when
    holding retrograde) on a grid of heights and speeds, cached; the fall is then worked out step by step here."""

    def __init__(self):
        self.drag = {}
        self.drag_key = None
        self.terrain = {}

    def reset_if_changed(self, vessel, chutes):
        key = (vessel, len(vessel.parts.all), chutes.get("open", 0), vessel.orbit.body.name)   # body: its terrain
        if key != self.drag_key:             # staged, decoupled the service module, chutes opened: drag changed
            self.drag, self.drag_key = {}, key
            self.terrain = {}

    def predict(self, sc, vessel, body, mass, node=None, start=None, step=PRED_STEP_S, keep_path=True):
        nonrot, rot = body.non_rotating_reference_frame, body.reference_frame
        radius, mu, atm = body.equatorial_radius, body.gravitational_parameter, body.atmosphere_depth
        ut = sc.ut
        # where the rotating body's axes point now (to turn positions into latitude / longitude)
        ex = sc.transform_direction((1, 0, 0), rot, nonrot)
        ey = sc.transform_direction((0, 1, 0), rot, nonrot)
        ez = sc.transform_direction((0, 0, 1), rot, nonrot)
        omega_vec = body.angular_velocity(nonrot)
        spin = _vlen(omega_vec)
        axis = _vunit(omega_vec) if spin > 0 else (0.0, 1.0, 0.0)
        r_ship = vessel.position(nonrot)
        v_ship = vessel.velocity(nonrot)
        # which way the ground moves under the ship, measured, so the frames' handedness does not matter
        ground = _vsub(v_ship, sc.transform_direction(vessel.velocity(rot), rot, nonrot))
        sign = -1.0 if _vdot(_vcross(omega_vec, r_ship), ground) < 0 else 1.0
        # latitude / longitude conventions of the body's frame, asked once from the game with two test points
        p_rot = vessel.position(rot)
        flight = vessel.flight(rot)
        lat_sign = -1.0 if body.latitude_at_position((0.0, radius, 0.0), rot) < 0 else 1.0
        lon_sign = -1.0 if body.longitude_at_position((0.0, 0.0, radius), rot) < 0 else 1.0
        nose = vessel.direction(rot)
        attitude = vessel.rotation(rot)
        up = _vunit(p_rot)

        def latlon(p, t):
            q = _rotate(p, axis, -sign * spin * (t - ut))      # the ground point under p at time t, where it is now
            x, y, z = _vdot(q, ex), _vdot(q, ey), _vdot(q, ez)
            rr = math.sqrt(x * x + y * y + z * z)
            return lat_sign * math.degrees(math.asin(max(-1.0, min(1.0, y / rr)))), math.degrees(math.atan2(lon_sign * z, x))

        def drag_at(i, j):
            key = (i, j)
            if key not in self.drag:
                alt, speed = i * DRAG_ALT_STEP, math.exp(j * DRAG_SPEED_STEP)
                force = flight.simulate_aerodynamic_force_at(body, _vmul(up, radius + alt), _vmul(nose, -speed), attitude)
                self.drag[key] = max(_vdot(force, nose), 1e-9)   # air from behind the nose = heat shield first
            return self.drag[key]

        def drag(alt, speed):
            a, s = alt / DRAG_ALT_STEP, math.log(max(speed, 1.0)) / DRAG_SPEED_STEP
            i, j = int(math.floor(a)), int(math.floor(s))
            fa, fs = a - i, s - j
            l00, l10 = math.log(drag_at(i, j)), math.log(drag_at(i + 1, j))
            l01, l11 = math.log(drag_at(i, j + 1)), math.log(drag_at(i + 1, j + 1))
            return math.exp((l00 * (1 - fa) + l10 * fa) * (1 - fs) + (l01 * (1 - fa) + l11 * fa) * fs)

        cell = max(0.01, math.degrees(150.0 / radius))     # terrain asked about every 150 m (0.01 deg on Kerbin)

        def ground_height(lat, lon):
            key = (round(lat / cell), round(lon / cell))
            if key not in self.terrain:
                self.terrain[key] = (body.surface_height(lat, lon), body.bedrock_height(lat, lon))
            return self.terrain[key]

        # start: now, or just after the planned burn
        src = "now"
        if start is not None:                # (ut, position, velocity) in the non-rotating frame, e.g. just after a burn
            t0, r0, v0 = start
            src = "plan"
        elif node is not None:
            orbit = node.orbit
            if orbit.body != body:
                return None
            t0 = node.ut
            r0 = orbit.position_at(t0, nonrot)
            v0 = _vsub(orbit.position_at(t0 + 0.5, nonrot), orbit.position_at(t0 - 0.5, nonrot))   # per 1 s
            src = "node"
        else:
            t0, r0, v0 = ut, r_ship, v_ship
        ceiling = atm if atm > 0 else AIRLESS_PEAK_M.get(body.name, AIRLESS_TOP_M) + 500.0   # no air: from above the peaks
        top = radius + ceiling
        out = {"src": src}
        # coast in vacuum (Kepler) down to the top of the atmosphere
        if _vlen(r0) > top:
            h = _vcross(r0, v0)
            hn = _vlen(h)
            e_vec = _vsub(_vmul(_vcross(v0, h), 1.0 / mu), _vunit(r0))
            e = _vlen(e_vec)
            p = hn * hn / mu
            if e < 1e-7 or p / (1 + e) >= top:
                return {"src": src, "none": True}            # periapsis above the atmosphere: no entry
            P = _vmul(e_vec, 1.0 / e)
            Q = _vunit(_vcross(h, P))                         # direction of motion at periapsis
            nu0 = math.acos(max(-1.0, min(1.0, _vdot(P, _vunit(r0)))))
            if _vdot(r0, v0) < 0:
                nu0 = -nu0
            nue = -math.acos(max(-1.0, min(1.0, (p / top - 1) / e)))
            if e < 1:
                n = math.sqrt(mu * ((1 - e * e) / p) ** 3)

                def mean(nu):
                    E = 2 * math.atan(math.sqrt((1 - e) / (1 + e)) * math.tan(nu / 2))
                    return E - e * math.sin(E)
                dt = ((mean(nue) - mean(nu0)) % (2 * math.pi)) / n
            else:
                if nu0 > 0:
                    return {"src": src, "none": True}        # climbing away on an escape path
                n = math.sqrt(mu * ((e * e - 1) / p) ** 3)

                def mean(nu):
                    F = 2 * math.atanh(math.sqrt((e - 1) / (e + 1)) * math.tan(nu / 2))
                    return e * math.sinh(F) - F
                dt = (mean(nue) - mean(nu0)) / n
            vk = math.sqrt(mu / p)
            r = _vadd(_vmul(P, top * math.cos(nue)), Q, top * math.sin(nue))
            v = _vadd(_vmul(P, -vk * math.sin(nue)), Q, vk * (e + math.cos(nue)))
            t = t0 + dt
        else:
            r, v, t = r0, v0, t0
            if atm <= 0:                     # no air, already low: a periapsis above every peak never comes down
                h = _vcross(r0, v0)
                e = _vlen(_vsub(_vmul(_vcross(v0, h), 1.0 / mu), _vunit(r0)))
                if _vlen(h) ** 2 / mu / (1 + e) > top:
                    return {"src": src, "none": True}
        out["entry_in"] = t - ut

        def accel(r, v):
            rn = _vlen(r)
            a = _vmul(r, -mu / rn ** 3)
            alt = rn - radius
            if alt < atm:
                v_air = _vsub(v, _vmul(_vcross(omega_vec, r), sign))   # the air turns with the body
                speed = _vlen(v_air)
                if speed > 1:
                    d = drag(max(alt, 0.0), speed)
                    return _vadd(a, v_air, -d / (mass * speed)), d / mass
            return a, 0.0

        path, peak = [], (0.0, None)
        lat, lon = latlon(r, t)
        alt = _vlen(r) - radius
        path.append((lat, lon, alt))
        t_air, landed, skip, water, last_rec = 0.0, False, False, False, 0.0
        dt = step
        while t_air < PRED_MAX_S:
            a1, g1 = accel(r, v)
            if g1 > peak[0]:
                peak = (g1, alt)
            a2, _ = accel(_vadd(r, v, dt / 2), _vadd(v, a1, dt / 2))
            a3, _ = accel(_vadd(r, _vadd(v, a1, dt / 2), dt / 2), _vadd(v, a2, dt / 2))
            a4, _ = accel(_vadd(r, _vadd(v, a2, dt / 2), dt), _vadd(v, a3, dt))
            r = _vadd(r, _vadd(v, _vadd(_vadd(a1, a2), a3), dt / 6), dt)      # Runge-Kutta for a 2nd order system
            v = _vadd(v, _vadd(_vadd(a1, _vmul(a2, 2)), _vadd(_vmul(a3, 2), a4)), dt / 6)
            t, t_air = t + dt, t_air + dt
            alt = _vlen(r) - radius
            if alt > ceiling and _vdot(r, v) > 0:
                skip = True                                   # bounced off the atmosphere (no air: misses the ground)
                break
            if alt < (8000 if atm > 0 else ceiling):
                lat, lon = latlon(r, t)
                height, bed = ground_height(lat, lon)
                if alt <= height:
                    landed, water = True, bed < 0 and height <= 0.5
                    alt = height
                    break
            if t_air - last_rec >= 5:
                last_rec = t_air
                lat, lon = latlon(r, t)
                path.append((lat, lon, alt))
        if skip:
            out["skip"] = True
            return out
        if not landed:
            return {"src": src, "none": True}
        lat, lon = latlon(r, t)
        path.append((lat, lon, max(alt, 0.0)))
        v_ground = _vsub(v, _vmul(_vcross(omega_vec, r), sign))   # speed over the ground when it gets there
        out.update(lat=lat, lon=lon, t=t - ut, water=water, peak_g=peak[0] / 9.81, peak_alt=peak[1], cells=len(self.drag),
                   ground=alt, v_imp=_vlen(v_ground))
        if not keep_path:
            return out
        out["path"] = [(round(great_circle(la, lo, lat, lon, radius)), round(al)) for la, lo, al in path]
        if atm <= 0 and len(path) > 1:      # Landing tab: the real hills and crater rims under the way down
            total = sum(great_circle(a[0], a[1], b[0], b[1], radius) for a, b in zip(path, path[1:]))
            spacing = max(GROUND_STEP_M, total / GROUND_POINTS)
            prof = []
            for (la1, lo1, _), (la2, lo2, _) in zip(path, path[1:]):
                dlo = (lo2 - lo1 + 540.0) % 360.0 - 180.0
                n = max(1, int(great_circle(la1, lo1, la2, lo2, radius) / spacing))
                for k in range(n):
                    la, lo = la1 + (la2 - la1) * k / n, lo1 + dlo * k / n
                    prof.append((round(great_circle(la, lo, lat, lon, radius)), round(ground_height(la, lo)[0])))
            prof.append((0, round(alt)))
            out["ground_path"] = prof
        if body.name == "Kerbin":
            out["ksc"] = great_circle(lat, lon, KSC_LAT, KSC_LON, radius)
            out["ksc_dir"] = compass_from(KSC_LAT, KSC_LON, lat, lon)
            e_lat, e_lon = path[0][0], path[0][1]           # KSC further along the way than the landing?
            out["ksc_short"] = (great_circle(e_lat, e_lon, KSC_LAT, KSC_LON, radius) >
                                great_circle(e_lat, e_lon, lat, lon, radius))
        return out


def plan_deorbit_to(sc, vessel, predictor, lat, lon, aim_alt, orbits=3):
    """Pick the time of a retrograde deorbit burn (periapsis to aim_alt) whose predicted landing is nearest to lat / lon,
    within the next few orbits. Returns (burn ut, delta-v, landing prediction, miss distance) or raises RuntimeError."""
    body = vessel.orbit.body
    orbit = vessel.orbit
    nonrot = body.non_rotating_reference_frame
    radius, mu = body.equatorial_radius, body.gravitational_parameter
    if orbit.eccentricity >= 1 or orbit.periapsis_altitude < body.atmosphere_depth:
        raise RuntimeError("Only from a closed orbit above the atmosphere")
    ut = sc.ut
    want = radius + aim_alt
    predictor.reset_if_changed(vessel, chute_state(vessel))
    mass = landing_mass(vessel)

    def after_burn(tb):
        r = orbit.position_at(tb, nonrot)
        v = _vsub(orbit.position_at(tb + 0.5, nonrot), orbit.position_at(tb - 0.5, nonrot))
        rn = _vlen(r)
        if rn <= want:
            return None

        def pe_of(k):                        # periapsis radius after slowing to k x the speed, along the velocity
            w = _vmul(v, k)
            h = _vlen(_vcross(r, w))
            energy = _vdot(w, w) / 2 - mu / rn
            p = h * h / mu
            e = math.sqrt(max(0.0, 1 + 2 * energy * h * h / (mu * mu)))
            return p / (1 + e)
        lo, hi = 0.0, 1.0
        if pe_of(hi) <= want:
            return r, v, 0.0
        for _ in range(40):
            mid = (lo + hi) / 2
            if pe_of(mid) > want:
                hi = mid
            else:
                lo = mid
        return r, _vmul(v, hi), _vlen(v) * (1 - hi)

    def miss(tb, step):
        state = after_burn(tb)
        if state is None:
            return None
        r, v, dv = state
        pred = predictor.predict(sc, vessel, body, mass, start=(tb, r, v), step=step, keep_path=False)
        if not pred or "lat" not in pred:
            return None
        return great_circle(pred["lat"], pred["lon"], lat, lon, radius), dv, pred

    best = None
    first = ut + 60.0                        # time to turn the ship before the burn
    span = min(orbit.period * orbits, 3 * 3600.0)
    tb = first
    while tb < first + span:
        m = miss(tb, 2.0)
        if m is not None and (best is None or m[0] < best[1]):
            best = (tb, m[0])
        tb += 60.0
    if best is None:
        raise RuntimeError("No landing found for any burn time")
    for half, step in ((60.0, 10.0), (10.0, 2.0), (2.0, 0.5)):
        centre = best[0]
        t = max(first, centre - half)
        while t <= centre + half:
            m = miss(t, 2.0 if step > 1 else 1.0)
            if m is not None and m[0] < best[1]:
                best = (t, m[0])
            t += step
    m = miss(best[0], PRED_STEP_S)
    if m is None:
        raise RuntimeError("No landing found for the best burn time")
    return best[0], m[1], m[2], m[0]


def reentry_state(sc, vessel, predictor):
    """Reentry tab values: ablator, chutes, and the landing prediction (from the planned burn if there is one)."""
    body = vessel.orbit.body
    out = {"ablator": ablator_state(vessel), "chutes": chute_state(vessel)}
    try:
        out["airbrakes"] = len(vessel.parts.with_module("ModuleAeroSurface"))   # stock airbrakes
    except Exception:
        pass
    if not body.has_atmosphere:
        out["no_atm"] = True
        return out
    if vessel.situation.name in ("pre_launch", "landed", "splashed"):
        return out
    predictor.reset_if_changed(vessel, out["chutes"])
    nodes = vessel.control.nodes
    node = nodes[0] if nodes else None
    started = time.monotonic()
    mass, whole = landing_mass(vessel), vessel.mass
    pred = predictor.predict(sc, vessel, body, mass, node) if node is not None else None
    if node is not None and (pred is None or pred.get("none")):
        out["plan_no_entry"] = True                           # the planned burn does not bring the ship down
        pred = None
    if pred is None:
        pred = predictor.predict(sc, vessel, body, mass) or {"src": "now", "none": True}
    pred["took"] = round(time.monotonic() - started, 2)
    pred["capsule"] = mass < whole * 0.95                     # worked out for the capsule alone (parts still to drop)
    out["pred"] = pred
    return out


# ---------------------------------------------------------------- Landing tab: prediction without air, slope, fuel, legs

SLOPE_STEP_M = 8.0                     # m between the terrain heights a slope is measured from
SLOPE_NEAR_M = 20000.0                 # m above the ground: below this the slope under the ship is measured


def ground_slope(body, lat, lon, step=SLOPE_STEP_M):
    """Ground slope (deg) at lat / lon from four terrain heights step m away (KSP's terrain, rocks not included)."""
    radius = body.equatorial_radius
    dlat = math.degrees(step / radius)
    dlon = dlat / max(0.05, math.cos(math.radians(lat)))
    hn, hs = body.surface_height(lat + dlat, lon), body.surface_height(lat - dlat, lon)
    he, hw = body.surface_height(lat, lon + dlon), body.surface_height(lat, lon - dlon)
    return math.degrees(math.atan(math.hypot((hn - hs) / (2 * step), (he - hw) / (2 * step))))


FLAT_STEP_M = 30.0                     # m: "Find a flat spot" judges the ground over about 60 m (a landing's scatter)
FLAT_BUDGET_S = 8.0                    # s: the search stops and keeps the best so far after this long
FLAT_PER_KM = 1.0                      # deg of slope a spot 1 km further away must save to be preferred


def find_flat_spot(body, lat, lon, radius_m, budget=None):
    """Flattest ground within radius_m of lat / lon: a coarse grid, then a finer one around the three best. A spot
    further away must be flatter by FLAT_PER_KM deg per km. Water is skipped. Returns a dict or None."""
    big = body.equatorial_radius
    has_sea = body.has_atmosphere              # only bodies with air have oceans in the stock system
    started = time.monotonic()
    cos_lat = max(0.05, math.cos(math.radians(lat)))

    def at(dn, de):
        return lat + math.degrees(dn / big), lon + math.degrees(de / (big * cos_lat))

    def judge(dn, de):
        la, lo = at(dn, de)
        if has_sea and body.bedrock_height(la, lo) < 0 and body.surface_height(la, lo) <= 0.5:
            return None
        slope = ground_slope(body, la, lo, FLAT_STEP_M)
        dist = math.hypot(dn, de)
        return {"score": slope + FLAT_PER_KM * dist / 1000, "slope": slope, "dn": dn, "de": de, "dist": dist}

    found = []
    grid = []                                  # for the tablet's slope picture: [north step, east step, slope or -1 = water]
    coarse = radius_m / 6
    for i in range(-6, 7):
        for j in range(-6, 7):
            if math.hypot(i, j) > 6.01:
                continue
            if time.monotonic() - started > (budget or FLAT_BUDGET_S):
                break
            spot = judge(i * coarse, j * coarse)
            grid.append([i, j, round(spot["slope"], 1) if spot is not None else -1])
            if spot is not None:
                found.append(spot)
    if not found:
        return None
    found.sort(key=lambda x: x["score"])
    fine = coarse / 4
    for seed in found[:3]:
        for i in range(-2, 3):
            for j in range(-2, 3):
                if (i or j) and time.monotonic() - started < (budget or FLAT_BUDGET_S):
                    dn, de = seed["dn"] + i * fine, seed["de"] + j * fine
                    if math.hypot(dn, de) <= radius_m:
                        spot = judge(dn, de)
                        if spot is not None:
                            found.append(spot)
    found.sort(key=lambda x: x["score"])
    picks = []                                 # the 3 best places, apart from each other (so the choice means something)
    apart = max(1.5 * coarse, 300.0)
    for cand in found:
        if all(math.hypot(cand["dn"] - p["dn"], cand["de"] - p["de"]) >= apart for p in picks):
            picks.append(cand)
            if len(picks) == 3:
                break
    spots = []
    for p in picks:
        la, lo = at(p["dn"], p["de"])
        try:
            close = ground_slope(body, la, lo)  # the 8 m slope too: a flat area can still hold a small bump
        except Exception:
            close = 0.0
        spots.append({"lat": la, "lon": lo, "slope": max(p["slope"], close), "dist": p["dist"],
                      "dir": compass_from(lat, lon, la, lo), "dn": round(p["dn"]), "de": round(p["de"])})
    best = dict(spots[0])
    best.update({"tried": len(found), "took": round(time.monotonic() - started, 1), "spots": spots,
                 "grid": grid, "step": coarse, "radius": radius_m})
    return best


LAND_ACCEL = {}                        # "prev": MechJeb's own acceleration limit (crewed ascent 3 g), "at": when set


def land_accel_limit(mech, body, twr):
    """Gentler MechJeb landing: its thrust controller's acceleration limit = twr x surface gravity. MechJeb's
    braking plans with the limited thrust. The previous setting comes back with land_accel_restore."""
    try:
        tc = mech.utilities.thrust
        if "prev" not in LAND_ACCEL:
            LAND_ACCEL["prev"] = (tc.limit_acceleration, tc.max_acceleration)
        tc.max_acceleration = twr * body.surface_gravity
        tc.limit_acceleration = True
        LAND_ACCEL["at"] = time.monotonic()
        return True
    except Exception as exc:
        log(f"MechJeb landing: thrust limit not set: {first_line(exc)}")
        return False


LAND_CAP_OVER_TWR = 15.0               # Roger 2026-11-26 (B, Minmus TWR 47: MechJeb braked at 173 m, then overshot to 310 m):
LAND_CAP_TWR = 10.0                    # a lander stronger than 15x its weight here lands with at most 10x


def land_thrust_cap(mech, vessel):
    """Called when MechJeb's landing starts: only for a very strong lander (TWR here > LAND_CAP_OVER_TWR), MechJeb's
    acceleration limit = LAND_CAP_TWR x the local weight; land_accel_restore puts the old limit back after the landing."""
    try:
        body = vessel.orbit.body
        g = body.surface_gravity
        twr = vessel.available_thrust / (vessel.mass * g) if vessel.mass > 0 and g > 0 else 0.0
    except Exception as exc:
        log(f"MechJeb landing: thrust cap not checked: {first_line(exc)}")
        return
    if twr <= LAND_CAP_OVER_TWR or "prev" in LAND_ACCEL:
        return
    if land_accel_limit(mech, body, LAND_CAP_TWR):
        log(f"MechJeb landing: TWR {twr:.0f} here, thrust limited to {LAND_CAP_TWR:.0f}x the weight "
            f"({LAND_CAP_TWR * g:.1f} m/s²) for a smoother braking")


LAND_CAP_LEFT_BELOW = 15.0             # m/s²: a MechJeb acceleration limit under this is a leftover landing cap


def land_accel_repair(mech):
    """Review 2026-11-22: the old landing cap (3x the Mun's gravity, 4.9 m/s²) got stuck in MechJeb's GLOBAL settings
    (a server restart mid-landing lost the saved value; the next landing saved the cap as "previous"). A Kerbin launch
    would then get half a g. No one sets a limit that low on purpose: put the 3 g launch limit back."""
    tc = mech.utilities.thrust
    if tc.limit_acceleration and tc.max_acceleration < LAND_CAP_LEFT_BELOW:
        old = tc.max_acceleration
        tc.max_acceleration = CREW_MAX_ACCEL
        log(f"MechJeb thrust limit was {old:.1f} m/s² (an old landing cap): set back to {CREW_MAX_ACCEL:.0f} m/s² (3 g)")


def land_accel_restore(mech):
    prev = LAND_ACCEL.pop("prev", None)
    LAND_ACCEL.pop("at", None)
    if prev is None:
        return
    try:
        tc = mech.utilities.thrust
        tc.max_acceleration = prev[1]
        tc.limit_acceleration = prev[0]
        log("MechJeb landing over: thrust limit back to " + (f"{prev[1]:.1f} m/s²" if prev[0] else "none"))
    except Exception as exc:
        log(f"MechJeb thrust limit not restored: {first_line(exc)}")


def fmt_duration(s):
    """12m 30s / 1h 05m for messages on the tablet."""
    s = int(round(s))
    return f"{s // 3600}h {s % 3600 // 60:02d}m" if s >= 3600 else f"{s // 60}m {s % 60:02d}s" if s >= 60 else f"{s}s"


DEORBIT_LEAD_S = 120.0                # s: the deorbit node is placed at least this far ahead (time to check it and turn)
DEORBIT_DROP = 0.08                   # periapsis this share of the body's radius under the spot (5 km at least): a
                                       # clear descent, not a graze that a small error turns into a long overshoot


def _v_add(a, b):
    return (a[0] + b[0], a[1] + b[1], a[2] + b[2])


def _v_mul(a, k):
    return (a[0] * k, a[1] * k, a[2] * k)


def _v_dot(a, b):
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _v_cross(a, b):
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def _v_norm(a):
    return math.sqrt(_v_dot(a, a))


def _kepler_elements(r, v, gm):
    """Ellipse from a position / velocity: dict with a, e, p, n, P, Q (perifocal unit vectors), nu (true anomaly)."""
    h = _v_cross(r, v)
    rn = _v_norm(r)
    evec = _v_add(_v_mul(_v_cross(v, h), 1.0 / gm), _v_mul(r, -1.0 / rn))
    e = _v_norm(evec)
    a = 1.0 / (2.0 / rn - _v_dot(v, v) / gm)
    p = _v_dot(h, h) / gm
    if a <= 0 or e >= 1 or e < 1e-9:
        return None
    P = _v_mul(evec, 1.0 / e)
    W = _v_mul(h, 1.0 / _v_norm(h))
    Q = _v_cross(W, P)
    nu = math.atan2(_v_dot(r, Q), _v_dot(r, P)) % (2 * math.pi)
    return {"a": a, "e": e, "p": p, "n": math.sqrt(gm / a ** 3), "P": P, "Q": Q, "nu": nu}


def _mean_from_true(nu, e):
    E = 2 * math.atan2(math.sqrt(1 - e) * math.sin(nu / 2), math.sqrt(1 + e) * math.cos(nu / 2))
    return (E - e * math.sin(E)) % (2 * math.pi)


def _true_from_mean(M, e):
    E = M if e < 0.8 else math.pi
    for _ in range(30):
        E -= (E - e * math.sin(E) - M) / (1 - e * math.cos(E))
    return 2 * math.atan2(math.sqrt(1 + e) * math.sin(E / 2), math.sqrt(1 - e) * math.cos(E / 2))


def _kepler_state(el, nu, gm):
    """Position and velocity on the ellipse at true anomaly nu."""
    r = el["p"] / (1 + el["e"] * math.cos(nu))
    pos = _v_add(_v_mul(el["P"], r * math.cos(nu)), _v_mul(el["Q"], r * math.sin(nu)))
    k = math.sqrt(gm / el["p"])
    vel = _v_add(_v_mul(el["P"], -k * math.sin(nu)), _v_mul(el["Q"], k * (el["e"] + math.cos(nu))))
    return pos, vel


def plan_deorbit(sc, vessel, lat, lon):
    """Landing tab "deorbit node" (Roger 2026-11-21: see the node before anything burns). A retrograde burn on the
    present orbit, 2 min to one orbit ahead, whose fall (no air, Kepler, body turning) comes down closest to lat / lon;
    periapsis DEORBIT_DROP x radius under the spot. Returns ({"ut", "dv", "miss", "t_fall", "pe_alt"}, None) or
    (None, why). MechJeb Land then corrects the rest on the way down."""
    orbit = vessel.orbit
    body = orbit.body
    gm, R = body.gravitational_parameter, body.equatorial_radius
    rot = body.rotational_period or 0.0
    if body.has_atmosphere:
        return None, f"{body.name} has air: use the Reentry tab's landing prediction"
    if orbit.eccentricity >= 1:
        return None, "Not on a closed orbit"
    if orbit.periapsis_altitude < 0:
        return None, "Already coming down: MechJeb Land steers to the spot from here"
    nonrot = body.non_rotating_reference_frame
    fixed = body.reference_frame
    ut0 = sc.ut
    r0 = orbit.position_at(ut0, nonrot)
    v0 = _v_mul(_v_add(orbit.position_at(ut0 + 0.5, nonrot), _v_mul(orbit.position_at(ut0 - 0.5, nonrot), -1)), 1.0)
    el0 = _kepler_elements(r0, v0, gm)
    if el0 is None:
        return None, "Orbit too round or open to plan on"
    # body axes (now) in the non-rotating frame, for latitude / longitude without a call per point
    ax = sc.transform_direction((1, 0, 0), fixed, nonrot)
    ay = sc.transform_direction((0, 1, 0), fixed, nonrot)
    az = sc.transform_direction((0, 0, 1), fixed, nonrot)
    lon_sign = 1.0
    test_lon = body.longitude_at_position(r0, nonrot)
    u0 = _v_mul(r0, 1.0 / _v_norm(r0))
    if abs((math.degrees(math.atan2(_v_dot(u0, az), _v_dot(u0, ax))) - test_lon + 180) % 360 - 180) > 1:
        lon_sign = -1.0

    def latlon(pos, dt):
        u = _v_mul(pos, 1.0 / _v_norm(pos))
        la = math.degrees(math.asin(max(-1.0, min(1.0, _v_dot(u, ay)))))
        lo = lon_sign * math.degrees(math.atan2(_v_dot(u, az), _v_dot(u, ax)))
        if rot:
            lo -= 360.0 * dt / rot
        return la, (lo + 180) % 360 - 180

    try:
        h_spot = max(0.0, body.surface_height(lat, lon)) if lat is not None else 0.0
    except Exception:
        h_spot = 0.0
    r_imp = R + h_spot
    rp_want = r_imp - max(5000.0, DEORBIT_DROP * R)
    M0, period = _mean_from_true(el0["nu"], el0["e"]), 2 * math.pi / el0["n"]
    s_lat, s_lon = (math.radians(lat), math.radians(lon)) if lat is not None else (0.0, 0.0)

    W0 = _v_cross(el0["P"], el0["Q"])       # orbit normal (unit)

    def fall(tb, nd=0.0):
        """Burn at ut0 + tb, nd m/s along the orbit normal: (miss in m, retrograde dv, fall time, impact lat, lon,
        impact position) or None."""
        nu = _true_from_mean((M0 + el0["n"] * tb) % (2 * math.pi), el0["e"])
        r, v = _kepler_state(el0, nu, gm)
        side = _v_mul(W0, nd)
        if _v_norm(r) <= r_imp:
            return None
        lo_k, hi_k = 0.0, 0.999
        el = None
        for _ in range(40):                  # retrograde share of the speed that puts the periapsis at rp_want
            k = (lo_k + hi_k) / 2
            el = _kepler_elements(r, _v_add(_v_mul(v, 1 - k), side), gm)
            rp = el["a"] * (1 - el["e"]) if el else 0.0
            if rp > rp_want:
                lo_k = k
            else:
                hi_k = k
        k = (lo_k + hi_k) / 2
        el = _kepler_elements(r, _v_add(_v_mul(v, 1 - k), side), gm)
        if el is None:
            return None
        c = (el["p"] / r_imp - 1) / el["e"]
        if abs(c) > 1:
            return None
        nu_imp = 2 * math.pi - math.acos(c)  # coming down: the half before periapsis
        dt = ((_mean_from_true(nu_imp, el["e"]) - _mean_from_true(el["nu"], el["e"])) % (2 * math.pi)) / el["n"]
        pos, vel = _kepler_state(el, nu_imp, gm)
        # aimed straight at the spot (option B, Roger 2026-11-22): MechJeb takes over right after the burn and its
        # own small corrections allow for its braking (the old aim past the spot was for the 3x thrust cap)
        la, lo = latlon(pos, tb + dt)
        p1, p2 = math.radians(la), s_lat
        ca = math.sin(p1) * math.sin(p2) + math.cos(p1) * math.cos(p2) * math.cos(math.radians(lo) - s_lon)
        miss = r_imp * math.acos(max(-1.0, min(1.0, ca)))
        return miss, k * _v_norm(v), dt, la, lo, pos

    if lat is None:                          # "Anywhere": a plain retrograde burn DEORBIT_LEAD_S from now
        got = fall(DEORBIT_LEAD_S)
        if got is None:
            return None, "Could not plan a deorbit burn from this orbit"
        miss, dv, t_fall, la, lo, pos = got
        return {"ut": ut0 + DEORBIT_LEAD_S, "t": DEORBIT_LEAD_S, "dv": dv, "normal": 0.0, "miss": 0.0, "t_fall": t_fall,
                "lat": la, "lon": lo, "pe_alt": rp_want - R, "impact_pos": pos}, None
    n_try = 240
    best = None
    for i in range(n_try + 1):
        tb = DEORBIT_LEAD_S + period * i / n_try
        got = fall(tb)
        if got is not None and (best is None or got[0] < best[1][0]):
            best = (tb, got)
    if best is None:
        return None, "Could not plan a deorbit burn from this orbit"
    def golden(f, lo_x, hi_x):
        """x in [lo_x, hi_x] with the smallest miss f(x) (None counts as an endless miss)."""
        for _ in range(32):
            m1, m2 = lo_x + (hi_x - lo_x) * 0.382, lo_x + (hi_x - lo_x) * 0.618
            f1, f2 = f(m1), f(m2)
            if (f1[0] if f1 else 1e30) < (f2[0] if f2 else 1e30):
                hi_x = m2
            else:
                lo_x = m1
        return (lo_x + hi_x) / 2

    tb, nd = best[0], 0.0
    vmax = 0.15 * _v_norm(v0)
    for _ in range(3):                       # burn time, then the sideways part (spot off the path), three rounds
        tb = golden(lambda x: fall(x, nd), max(DEORBIT_LEAD_S, tb - period / n_try), tb + period / n_try)
        nd = golden(lambda x: fall(tb, x), -vmax, vmax)
    got = fall(tb, nd)
    if got is None or got[0] > best[1][0]:
        tb, nd, got = best[0], 0.0, best[1]
    miss, dv, t_fall, la, lo, pos = got
    return {"ut": ut0 + tb, "t": tb, "dv": dv, "normal": nd, "miss": miss, "t_fall": t_fall, "lat": la, "lon": lo,
            "pe_alt": rp_want - R, "impact_pos": pos}, None


def touchdown_limit(vessel):
    """What touches the ground first and the speed (m/s) it survives: the weakest landing leg, else the weakest of the
    parts at the bottom of the ship (its lowest 0.5 m, nose up). Returns (m/s, "legs" / "bottom") or (None, None)."""
    try:
        legs = vessel.parts.legs
        if legs:
            return min(leg.part.impact_tolerance for leg in legs), "legs"
        frame = vessel.reference_frame
        parts = [(part.position(frame)[1], part) for part in vessel.parts.all]
        low = min(y for y, _ in parts)
        return min(part.impact_tolerance for y, part in parts if y < low + 0.5), "bottom"
    except Exception:
        return None, None


def landing_dv(vessel, body, pred, node):
    """Delta-v to land, about: the planned burn still to do + killing the speed over the ground at touchdown, with
    the gravity loss of a full-thrust stop (a / (a - g)). In orbit with no landing yet: a fall from here to the surface."""
    mu, radius = body.gravitational_parameter, body.equatorial_radius
    g = mu / radius ** 2
    mass = vessel.mass
    acc = vessel.available_thrust / mass if mass > 0 else 0.0
    if acc <= g * 1.05:
        return {"need": None, "weak": True}  # cannot stop the fall at full thrust (or the engines are off / staged away)
    loss = acc / (acc - g)
    if pred and "v_imp" in pred:
        burn = node.remaining_delta_v if node is not None and pred.get("src") == "node" else 0.0
        return {"need": burn + pred["v_imp"] * loss, "how": "plan" if burn else "fall"}
    r1, r2 = vessel.orbit.radius, radius
    a = (r1 + r2) / 2
    deorbit = abs(math.sqrt(mu / r1) - math.sqrt(mu * (2 / r1 - 1 / a)))
    ground = 2 * math.pi * radius / body.rotational_period if body.rotational_period else 0.0
    brake = max(0.0, math.sqrt(mu * (2 / r2 - 1 / a)) - ground)
    return {"need": deorbit + brake * loss, "how": "orbit"}


def parse_mj_position(text):
    """MechJeb's position target as text (e.g. 1° 2' 3" S, 74° 33' 27" W) -> (lat, lon), or None."""
    found = re.findall(r"(-?\d+(?:\.\d+)?)\s*°\s*(?:(\d+(?:\.\d+)?)\s*['′]\s*)?(?:(\d+(?:\.\d+)?)\s*[\"″]\s*)?([NSEW])", text or "")
    if len(found) >= 2:
        vals = {}
        for d, m, sec, hemi in found[:2]:
            v = abs(float(d)) + float(m or 0) / 60 + float(sec or 0) / 3600
            vals["lat" if hemi in "NS" else "lon"] = -v if hemi in "SW" else v
        if "lat" in vals and "lon" in vals:
            return vals["lat"], vals["lon"]
    nums = re.findall(r"-?\d+(?:\.\d+)?", text or "")
    if len(nums) == 2:
        return float(nums[0]), float(nums[1])
    return None


def mj_position_target(conn):
    """The spot picked on the game's map with MechJeb, as {"lat", "lon"} (None when unknown), or None when none."""
    try:
        mj = conn.mech_jeb
        mj.landing_guidance.get_target_position()     # kRPC 0.8: throws when there is no landing target
        text = mj.landing_guidance.get_target_string()
    except Exception:
        return None
    where = parse_mj_position(text)
    out = {"name": "MechJeb spot", "text": text, "lat": None, "lon": None}
    if where:
        out["lat"], out["lon"] = where
    return out


CLOSE_VIEW_M = 3500.0                  # m above the ground: below this the Landing tab shows the close-up ground view
CLOSE_HALF_M = 1500.0                  # m: half the side of the slope grid around the ship
CLOSE_N = 11                           # cells per side (300 m apart); slope over FLAT_STEP_M like "Find a flat spot"


def slope_grid(body, lat, lon, cache):
    """Landing tab close-up (Roger 2026-11-21, E): ground slope on a CLOSE_N x CLOSE_N grid CLOSE_HALF_M around the
    ship, rows from north to south, columns west to east; -1 = water. Measured again after 3 s and 150 m of movement."""
    now = time.monotonic()
    big = body.equatorial_radius
    old = cache.get("slope_grid")
    if old is not None and old["body"] == body.name and now - old["at"] < 3:
        return old["out"]
    if old is not None and old["body"] == body.name:
        o = old["out"]
        dn = math.radians(lat - o["lat"]) * big
        de = math.radians(lon - o["lon"]) * big * math.cos(math.radians(lat))
        if math.hypot(dn, de) < 150:
            old["at"] = now
            return o
    cos_lat = max(0.05, math.cos(math.radians(lat)))
    step = 2 * CLOSE_HALF_M / (CLOSE_N - 1)
    has_sea = body.has_atmosphere
    cells = []
    for i in range(CLOSE_N):
        for j in range(CLOSE_N):
            la = lat + math.degrees((CLOSE_HALF_M - i * step) / big)
            lo = lon + math.degrees((-CLOSE_HALF_M + j * step) / (big * cos_lat))
            if has_sea and body.bedrock_height(la, lo) < 0 and body.surface_height(la, lo) <= 0.5:
                cells.append(-1)
                continue
            cells.append(round(ground_slope(body, la, lo, FLAT_STEP_M), 1))
    out = {"lat": lat, "lon": lon, "half": CLOSE_HALF_M, "n": CLOSE_N, "cells": cells}
    cache["slope_grid"] = {"body": body.name, "at": now, "out": out}
    return out


def landing_state(conn, sc, vessel, predictor, reentry, site, cache):
    """Landing tab values. reentry: this round's reentry values (their prediction is reused where there is air).
    site: the landing spot chosen on the tablet ({"name", "lat", "lon"}, "mj" = MechJeb's map pick, or None)."""
    body = vessel.orbit.body
    sit = vessel.situation.name
    flight = vessel.flight(body.reference_frame)
    out = {"body": body.name}
    if site == "mj":
        site = mj_position_target(conn) or {"name": "MechJeb spot", "lat": None, "lon": None, "missing": True}
    out["site"] = site
    if site and site.get("lat") is not None:
        key = (body.name, site.get("lat"), site.get("lon"))
        if cache.get("biome_key") != key:
            try:
                cache["biome"] = body.biome_at(site["lat"], site["lon"]) or None
            except Exception:
                cache["biome"] = None
            cache["biome_key"] = key
        out["site_biome"] = cache.get("biome")
    # what touches down and how fast it may: worked out again when parts come and go
    count = len(vessel.parts.all)
    if cache.get("parts") != (vessel, count):
        cache["parts"] = (vessel, count)
        cache["tol"], cache["tol_by"] = touchdown_limit(vessel)
        try:
            cache["gear"] = len(vessel.parts.legs) + len(vessel.parts.wheels)
        except Exception:
            cache["gear"] = None
    out["tol"], out["tol_by"], out["gear_n"] = cache["tol"], cache["tol_by"], cache["gear"]
    landed = sit in ("pre_launch", "landed", "splashed")
    try:
        nodes = vessel.control.nodes
    except Exception as exc:
        if not is_rpc_error(exc):
            raise
        nodes = []                           # nodes not allowed now (crashed, on EVA, tracking station not upgraded)
    node = nodes[0] if nodes else None
    pred = None
    if body.has_atmosphere:
        pred = (reentry or {}).get("pred")
    elif not landed:
        predictor.reset_if_changed(vessel, {})
        started = time.monotonic()
        mass = vessel.mass
        if node is not None:
            pred = predictor.predict(sc, vessel, body, mass, node)
            if pred is None or pred.get("none") or pred.get("skip"):
                out["plan_no_entry"] = True
                pred = None
        if pred is None:
            pred = predictor.predict(sc, vessel, body, mass) or {"src": "now", "none": True}
        pred["took"] = round(time.monotonic() - started, 2)
    if pred and "lat" in pred and not pred.get("water"):
        try:
            pred["slope"] = ground_slope(body, pred["lat"], pred["lon"])
        except Exception:
            pass
        try:
            pred["biome"] = body.biome_at(pred["lat"], pred["lon"]) or None
        except Exception:
            pass
    out["pred"] = pred
    if not landed:
        try:
            out["dv"] = landing_dv(vessel, body, pred if pred and "lat" in pred else None, node)
        except Exception:
            pass
    radar = flight.surface_altitude
    if radar < CLOSE_VIEW_M or landed:           # E: the close-up ground view's slope colours
        try:
            out["ground"] = slope_grid(body, flight.latitude, flight.longitude, cache)
        except Exception as exc:
            if not is_rpc_error(exc):
                raise
    if radar < SLOPE_NEAR_M or landed:
        try:
            out["slope_here"] = ground_slope(body, flight.latitude, flight.longitude)
        except Exception:
            pass
    if site and site.get("lat") is not None:
        key = (body.name, site.get("lat"), site.get("lon"))
        if cache.get("site_key") != key:
            try:
                cache["site_slope"] = ground_slope(body, site["lat"], site["lon"])
            except Exception:
                cache["site_slope"] = None
            cache["site_key"] = key
        out["slope_site"] = cache.get("site_slope")
    # under open chutes: the speed at the ground, from the speed now and the thicker air down there
    chutes = (reentry or {}).get("chutes") or {}
    if body.has_atmosphere and chutes.get("open") and not landed:
        try:
            alt = flight.mean_altitude
            rho, rho_g = body.density_at(alt), body.density_at(max(0.0, alt - radar))
            if rho > 0 and rho_g > 0:
                out["td"] = abs(flight.vertical_speed) * math.sqrt(rho / rho_g)
        except Exception:
            pass
    out["vs"] = flight.vertical_speed
    return out


# ---------------------------------------------------------------- commands from the tablet

# MechJeb ascent settings put back by the "Reset defaults" button (Classic profile, stock Kerbin).
# Settings not listed here (fairings, clamp thrust, electric limit, ascent path shape) are left as they are.
MJ_DEFAULTS = {
    ("ascent", "ascent_type"): "classic",             # Classic (a MechJeb AscentType name)
    ("ascent", "desired_orbit_altitude"): 100000.0,   # m
    ("ascent", "desired_inclination"): 0.0,
    ("settings", "force_roll"): True,
    ("settings", "vertical_roll"): 90.0,              # "climb"
    ("settings", "turn_roll"): 90.0,                  # "turn"
    ("settings", "limit_angle_of_attack"): True,
    ("settings", "max_angle_of_attack"): 5.0,
    ("settings", "angle_of_attack_limit_fadeout_pressure"): 2500.0,
    ("settings", "corrective_steering"): False,
    ("settings", "autostage"): True,
    ("settings", "autodeploy_solar_panels"): True,
    ("settings", "auto_deploy_antennas"): True,
    ("settings", "skip_circularization"): False,
    ("settings", "autowarp"): True,                   # warp through the coast up to the apoapsis (Roger 2026-11-16)
    ("thrust", "limit_to_prevent_overheats"): True,
    ("thrust", "limit_dynamic_pressure"): False,
    ("thrust", "limit_throttle"): False,
    ("staging", "autostage_pre_delay"): 0.5,          # wait after a flameout before staging (Roger 2026-11-21: safer)
    ("staging", "autostage_post_delay"): 1.0,         # wait after staging before the next stage can fire
    ("staging", "autostage_limit"): 0,
    ("staging", "hot_staging"): False,
}

MJ_NOT_READY = ("This vessel has no MechJeb (no MechJeb part, or MechJeb has not loaded on it yet). "
                "Wait a few seconds; if it stays, switch to another vessel and back")
CREW_MAX_ACCEL = 30.0       # m/s2, about 3 g: used by "Reset defaults" when the vessel carries crew

SAS_MODES = {"Stability": "stability_assist", "Prograde": "prograde", "Retrograde": "retrograde", "Normal": "normal",
             "Anti-normal": "anti_normal", "Radial out": "radial", "Radial in": "anti_radial", "Target": "target",
             "Anti-target": "anti_target", "Maneuver": "maneuver"}
SWITCHES = {"rcs": "RCS", "sas": "SAS", "gear": "Gear", "lights": "Lights", "brakes": "Brakes"}


class Commander:
    """Runs button presses from the tablet against the game, one at a time, on its own connection."""
    deorbit_ut = mission_attr("deorbit_ut")         # Landing: the tablet's deorbit node (one value shared with Slow,
                                                    # kept in the mission memory: setting it here sets it there too)

    def __init__(self, krpc):
        self.krpc = krpc
        self.lock = threading.Lock()
        self.conn = None
        self.slow = None                     # set by the bridge, to refresh slow values after a command
        self.warp_conn = None                # connection of the running "warp to", closed to cancel it
        self.sas_job = None                  # pending "steady, then SAS off" (see sas_off_when_steady)
        self.engines_off = []                # Controls tab: engines the tablet shut down, to switch back on

    def run(self, name, value):
        if self.krpc is None:
            return {"ok": False, "message": "Demo mode: buttons do nothing"}
        if name == "mission_set":            # page bookkeeping, no game needed (and not logged as a button press)
            return {"ok": True, "message": self.mission_set(value)}
        action = getattr(self, "do_" + name, None)
        if action is None:
            return {"ok": False, "message": f"Unknown command: {name}"}
        with self.lock:
            try:
                for attempt in (1, 2):
                    try:
                        if self.conn is None:
                            self.conn = self.krpc.connect(name="Flight Tablet commands")
                        answer = action(self.conn, value)
                        extra = {}
                        if isinstance(answer, dict):      # e.g. the target list: a message plus data for the page
                            extra, answer = answer, answer.get("message", "")
                        log(f"Tablet: {name} {value!r} -> {answer}")
                        return dict(extra, ok=True, message=answer)
                    except Exception as exc:
                        if is_rpc_error(exc):
                            log(f"Tablet: {name} {value!r} refused: {first_line(exc)}", exc=not isinstance(exc, RuntimeError))
                            return {"ok": False, "message": "Not possible right now: " + first_line(exc)}
                        log(f"Tablet: {name} lost the connection (attempt {attempt})", exc=True)
                        try:
                            self.conn.close()
                        except Exception:
                            pass
                        self.conn = None             # a revert or scene change can leave the old one dead
                return {"ok": False, "message": "KSP is not connected"}
            finally:
                if self.slow is not None:
                    self.slow.wake.set()

    @staticmethod
    def mission_set(value):
        """Page: keep one of its mission values on the PC ({key, value}; value None forgets it)."""
        value = value if isinstance(value, dict) else {}
        key, val = value.get("key"), value.get("value")
        if key not in MISSION_PAGE_KEYS:
            return "Unknown mission value"
        if val is not None and (not isinstance(val, str) or len(val) > 4000):
            return "Mission value refused"
        if MISSION.get(key) != val:
            log(f"Mission memory: {key} " + ("forgotten" if val is None else "= " + val[:120]), echo=False)
        MISSION.set(key, val)
        return "Kept on the PC"

    # --- vessel
    @staticmethod
    def control(conn):
        return conn.space_center.active_vessel.control

    def do_switch(self, conn, value):
        key = str(value)
        if key not in SWITCHES:
            raise ValueError(key)
        if key == "sas":
            self.sas_job = None              # switching SAS by hand cancels a pending "steady, then SAS off"
            self.show_steadying(None)
        control = self.control(conn)
        wanted = not getattr(control, key)
        setattr(control, key, wanted)
        return SWITCHES[key] + (" on" if wanted else " off")

    def do_sas_mode(self, conn, value):
        sc = conn.space_center
        control = self.control(conn)
        mode = SAS_MODES[str(value)]
        self.sas_job = None                  # a new SAS tap cancels a pending "steady, then SAS off"
        self.show_steadying(None)
        if control.sas and mode != "stability_assist" and control.sas_mode.name == mode:
            control.sas_mode = sc.SASMode.stability_assist     # second tap on the active mode: steady the ship first,
            self.sas_off_when_steady(str(value))                          # then SAS off once it has stopped turning
            return f"SAS {value} off · steadying, then SAS off"
        if not control.sas:
            control.sas = True
            time.sleep(0.2)                  # KSP needs a moment before it accepts a mode
        control.sas_mode = getattr(sc.SASMode, mode)
        end = time.monotonic() + 0.4         # KSP can quietly refuse a mode a few frames later
        seen = None
        while time.monotonic() < end:
            time.sleep(0.05)
            seen = control.sas_mode.name
        if seen != mode:
            return f"SAS mode {value} is not available right now"
        return f"SAS mode: {value}"

    STEADY_RATE = 0.005      # rad/s (about 0.3 deg/s): the ship counts as steady below this
    STEADY_FOR = 1.0         # s it has to stay that steady
    STEADY_GIVE_UP = 30.0    # s: if it never settles, SAS is left on in Stability assist

    def show_steadying(self, mode):
        """Tells the tablet which SAS button to show dimmed while the ship is being steadied."""
        if self.slow is not None:
            self.slow.steadying = mode
            self.slow.wake.set()

    def sas_off_when_steady(self, mode):
        """Runs in the background on its own connection, so the tablet gets its answer at once."""
        self.sas_job = job_id = object()                # a newer request (or any SAS tap) replaces this one
        self.show_steadying(mode)

        def job():
            conn = None
            try:
                conn = self.krpc.connect(name="Flight Tablet SAS")
                sc = conn.space_center
                vessel = sc.active_vessel
                control = vessel.control
                frame = vessel.orbit.body.non_rotating_reference_frame
                start = time.monotonic()
                calm_since = None
                while self.sas_job is job_id:
                    if not control.sas or control.sas_mode != sc.SASMode.stability_assist:
                        log("Tablet: SAS changed while steadying; leaving it as it is")
                        return
                    rate = math.sqrt(sum(c * c for c in vessel.angular_velocity(frame)))
                    now = time.monotonic()
                    if rate < self.STEADY_RATE:
                        calm_since = calm_since or now
                        if now - calm_since >= self.STEADY_FOR:
                            control.sas = False
                            log(f"Tablet: ship steady after {now - start:.1f} s, SAS off")
                            return
                    else:
                        calm_since = None
                    if now - start > self.STEADY_GIVE_UP:
                        log(f"Tablet: ship still turning ({math.degrees(rate):.2f} deg/s) after "
                            f"{self.STEADY_GIVE_UP:.0f} s; SAS left on in Stability assist")
                        return
                    time.sleep(0.1)
            except Exception as exc:
                log(f"Tablet: steadying stopped: {first_line(exc)}")
            finally:
                if self.sas_job is job_id:
                    self.sas_job = None
                    self.show_steadying(None)
                try:
                    conn.close()
                except Exception:
                    pass
        threading.Thread(target=job, daemon=True).start()

    def do_ladder(self, conn, value):
        """Controls tab: extends or retracts every retractable ladder directly (no action group needed)."""
        vessel = conn.space_center.active_vessel
        mods = vessel.parts.modules_with_name(LADDER_MODULE)
        if not mods:
            return "This vessel has no retractable ladder"
        events = [ladder_events(m) for m in mods]
        extend = not any(ret for _, ret in events)
        done = 0
        for m, (ext, ret) in zip(mods, events):
            ev = ext if extend else ret
            if ev is not None:
                ev.trigger()
                done += 1
        if not done:
            names = [f"{ev.name}/{ev.gui_name}/{ev.active}" for ev in mods[0].event_list]
            log(f"Ladder: no extend / retract event found; events: {names}")
            return "Ladders cannot move now (see tablet_log.txt)"
        return ("Extending " if extend else "Retracting ") + (f"{done} ladders" if done > 1 else "the ladder")

    def do_engines(self, conn, value):
        """Controls tab Engines on / off: shuts down every running engine and remembers them; the next tap starts the
        remembered ones again (or, if none are remembered, the engines already staged in the current stage or earlier)."""
        vessel = conn.space_center.active_vessel
        engines = vessel.parts.engines
        if not engines:
            return "This vessel has no engines"
        running = [e for e in engines if e.active]
        if running:
            for e in running:
                e.active = False
            self.engines_off = running
            return f"Engines off ({len(running)})"
        again = [e for e in engines if e in self.engines_off]
        if not again:                        # nothing remembered: engines already staged (not the ones still waiting)
            stage = vessel.control.current_stage
            again = [e for e in engines if e.part.stage >= stage]
        if not again:
            return "No staged engines to switch on (stage first)"
        for e in again:
            e.active = True
        self.engines_off = []
        return f"Engines on ({len(again)})"

    def do_bay(self, conn, value):
        """Controls tab: opens or closes every cargo / service bay directly (no action group needed)."""
        bays = conn.space_center.active_vessel.parts.cargo_bays
        if not bays:
            return "This vessel has no cargo bay"
        wanted = not any(bay.open for bay in bays)
        for bay in bays:
            bay.open = wanted
        return ("Opening " if wanted else "Closing ") + (f"{len(bays)} bays" if len(bays) > 1 else "the bay")

    def do_solar(self, conn, value):
        """Extends or retracts every deployable solar panel directly (no action group needed)."""
        vessel = conn.space_center.active_vessel
        if not any(panel.deployable for panel in vessel.parts.solar_panels):
            return "This vessel has no deployable solar panels"
        wanted = not vessel.control.solar_panels
        vessel.control.solar_panels = wanted
        return "Solar panels " + ("extending" if wanted else "retracting")

    def do_antenna(self, conn, value):
        """Extends or retracts every deployable antenna directly (no action group needed)."""
        vessel = conn.space_center.active_vessel
        if not any(antenna.deployable for antenna in vessel.parts.antennas):
            return "This vessel has no deployable antennas"
        wanted = not vessel.control.antennas
        vessel.control.antennas = wanted
        return "Antennas " + ("extending" if wanted else "retracting")

    def do_science(self, conn, value):
        """Runs every experiment on the vessel that can run now and holds no data yet (no action group needed)."""
        experiments = conn.space_center.active_vessel.parts.experiments
        if not experiments:
            return "This vessel has no science experiments"
        ran = full = 0
        for experiment in experiments:
            try:
                if experiment.has_data:
                    full += 1
                elif experiment.available and not experiment.inoperable:
                    experiment.run()
                    ran += 1
            except Exception as exc:
                if not is_rpc_error(exc):
                    raise
        if ran:
            return f"Science: {ran} experiment{'s' if ran != 1 else ''} run" + (f", {full} already had data" if full else "")
        if full:
            return f"Science: nothing new to run ({full} already hold data)"
        return "Science: no experiment can run here"

    def do_auto_science(self, conn, value):
        """Map tab toggle: Auto science on / off (the slow loop does the work)."""
        if self.slow is None:
            return "Not connected to the game"
        self.slow.auto_sci = not self.slow.auto_sci
        return ("Auto science on: experiments run by themselves where there is new science (not the single-use ones)"
                if self.slow.auto_sci else "Auto science off")

    @staticmethod
    def experiment_ids(vessel):
        """[(id, experiment)]: id = "<part object id>:<n>", n counting the experiments on that part (a part can have
        more than one)."""
        out, count = [], {}
        for experiment in vessel.parts.experiments:
            pid = experiment.part._object_id
            n = count.get(pid, 0)
            count[pid] = n + 1
            out.append((f"{pid}:{n}", experiment))
        return out

    def do_science_list(self, conn, value):
        """Map tab review list (Experiments tile): every experiment holding data, with its science if brought home and
        if sent, whether it can run again after sending, and whether the ship can send now."""
        vessel = conn.space_center.active_vessel
        rows = []
        for eid, experiment in self.experiment_ids(vessel):
            try:
                if not experiment.has_data:
                    continue
                data = experiment.data
                try:
                    name = experiment.title
                except Exception:
                    name = experiment.part.title
                rows.append({"id": eid, "name": name, "home": sum(d.science_value for d in data),
                             "sent": sum(d.transmit_value for d in data), "rerun": experiment.rerunnable})
            except Exception as exc:
                if not is_rpc_error(exc):
                    raise
        try:
            can_send = vessel.comms.can_transmit_science
        except Exception:
            can_send = None
        return {"message": f"{len(rows)} experiment{'s' if len(rows) != 1 else ''} holding data", "rows": rows,
                "can_send": can_send}

    def find_experiment(self, vessel, value):
        wanted = str((value or {}).get("id"))
        match = [e for eid, e in self.experiment_ids(vessel) if eid == wanted]
        return match[0] if match and match[0].has_data else None

    def do_science_send(self, conn, value):
        """Review list: transmit one experiment's data."""
        vessel = conn.space_center.active_vessel
        experiment = self.find_experiment(vessel, value)
        if experiment is None:
            return "That experiment holds no data any more"
        try:
            if not vessel.comms.can_transmit_science:
                return "No connection home: extend an antenna (Controls tab) or wait for the signal"
        except Exception as exc:
            if not is_rpc_error(exc):
                raise
        worth = sum(d.transmit_value for d in experiment.data)
        name = experiment.title
        experiment.transmit()
        return f"Transmitting {name} · about {worth:.1f} science"

    def do_science_discard(self, conn, value):
        """Review list: throw one experiment's data away (the page asks for a second tap)."""
        experiment = self.find_experiment(conn.space_center.active_vessel, value)
        if experiment is None:
            return "That experiment holds no data any more"
        name = experiment.title
        experiment.dump()
        return f"Discarded the data of {name}"

    def do_stow(self, conn, value):
        control = self.control(conn)
        control.solar_panels = False
        control.antennas = False
        return "Solar panels and antennas retracted"

    def do_deorbit_to(self, conn, value):
        """Reentry tab: plan a retrograde deorbit burn (periapsis to "km") timed so the predicted landing is nearest to
        {"lat", "lon", "name"}; the node is made directly (MechJeb flies it with Execute)."""
        sc = conn.space_center
        vessel = sc.active_vessel
        body = vessel.orbit.body
        if not body.has_atmosphere:
            return f"{body.name} has no atmosphere: use the Landing tab"
        try:
            lat, lon, km = float(value["lat"]), float(value["lon"]), float(value.get("km") or 30)
        except (KeyError, TypeError, ValueError):
            return "No landing target given"
        name = str(value.get("name") or "the target")
        try:
            if self.mechjeb(conn).maneuver_planner.executing_node:
                return "MechJeb is executing a node: stop it before planning another"
        except Exception:
            pass
        if not hasattr(self, "predictor"):
            self.predictor = LandingPredictor()
        started = time.monotonic()
        try:
            tb, dv, pred, miss = plan_deorbit_to(sc, vessel, self.predictor, lat, lon, km * 1000)
        except RuntimeError as exc:
            return f"Could not plan a landing at {name}: {exc}"
        control = vessel.control
        control.remove_nodes()
        control.add_node(tb, prograde=-dv)
        where = "right there" if miss < 2000 else f"{miss / 1000:.0f} km {compass_from(lat, lon, pred['lat'], pred['lon'])} of it"
        log(f"Deorbit to {name} ({lat:.3f}, {lon:.3f}): burn {dv:.1f} m/s in {tb - sc.ut:.0f} s, predicted landing "
            f"{pred['lat']:.3f}, {pred['lon']:.3f} = {where} ({time.monotonic() - started:.1f} s to work out)")
        mins = (tb - sc.ut) / 60
        return (f"Deorbit planned: burn {dv:.0f} m/s in {mins:.0f} min, lands about {where}"
                + (" · this is the closest in the next 3 orbits" if miss > 20000 else "") + " · check it, then Execute deorbit")

    def do_arm_chutes(self, conn, value):
        """Arm every parachute: KSP opens each one by itself as soon as it is safe."""
        chutes = conn.space_center.active_vessel.parts.parachutes
        if not chutes:
            return "This ship has no parachutes"
        armed = 0
        for chute in chutes:
            if chute.state.name == "stowed":
                chute.arm()
                armed += 1
        if not armed:
            return "The parachutes are already armed or open"
        return f"{armed} parachute{'s' if armed > 1 else ''} armed: they open by themselves when it is safe"

    def do_delete_nodes(self, conn, value):
        self.control(conn).remove_nodes()
        return "Maneuver nodes deleted"

    def do_ctrl_parts(self, conn, value):
        """Docking tab "Control from" list: the ship's docking ports, then its command pods / probe cores."""
        vessel = conn.space_center.active_vessel
        controlling = vessel.parts.controlling
        rows, seen = [], set()
        for port in vessel.parts.docking_ports:
            seen.add(port.part._object_id)
            rows.append({"id": port.part._object_id, "name": port_name(port), "kind": "port", "state": port.state.name,
                         "on": port.part == controlling, "size": port_size(port)})
        for part in vessel.parts.with_module("ModuleCommand"):
            if part._object_id not in seen:
                seen.add(part._object_id)
                rows.append({"id": part._object_id, "name": part_name(part), "kind": "command", "on": part == controlling})
        return {"message": f"{len(rows)} places to control from", "parts": rows}

    def do_set_ctrl_part(self, conn, value):
        vessel = conn.space_center.active_vessel
        wanted = (value or {}).get("id")
        if wanted is None:                   # "Back to the pod": the first command pod / probe core
            pods = list(vessel.parts.with_module("ModuleCommand"))
            if not pods:
                return "This ship has no command pod or probe core"
            vessel.parts.controlling = pods[0]
            return "Controlling from " + part_name(pods[0]) + " again"
        parts = [p.part for p in vessel.parts.docking_ports] + list(vessel.parts.with_module("ModuleCommand"))
        match = [p for p in parts if p._object_id == wanted]
        if not match:
            return "That part is not there any more"
        vessel.parts.controlling = match[0]
        return "Controlling from " + part_name(match[0])

    @staticmethod
    def dock_target(sc):
        tport = sc.target_docking_port
        return tport, (tport.part.vessel if tport is not None else sc.target_vessel)

    def do_dock_ports(self, conn, value):
        """The target vessel's docking ports, nearest first, for the Docking tab's port list."""
        sc = conn.space_center
        me = sc.active_vessel
        tport, target = self.dock_target(sc)
        if target is None:
            return {"message": "No target vessel", "ports": [], "vessel": None}
        ports = []
        try:
            for port in target.parts.docking_ports:
                x, y, z = port.position(me.reference_frame)
                chosen = port.part == tport.part if tport is not None else (
                    CHOSEN_PORT["vessel"] == target._object_id and CHOSEN_PORT["part"] == port.part._object_id)
                ports.append({"id": port.part._object_id, "name": port_name(port), "state": port.state.name,
                              "dist": math.sqrt(x * x + y * y + z * z), "on": chosen, "size": port_size(port)})
        except Exception as exc:
            if not is_rpc_error(exc):
                raise
            return {"message": f"Get closer to {target.name}: its ports show within about 2 km", "ports": [], "vessel": target.name}
        ports.sort(key=lambda p: p["dist"])
        mine, _ = my_docking_port(me)
        log(f"Docking ports on {target.name}: " + "; ".join(           # to see later why a port was (not) offered
            f"{p['name']} {p['state']} {SIZE_WORD.get(p['size'], '?')} {p['dist']:.0f} m" for p in ports)
            + f" · mine {SIZE_WORD.get(port_size(mine), '?') if mine is not None else 'none'}")
        return {"message": f"{len(ports)} docking ports on {target.name}", "ports": ports, "vessel": target.name,
                "my_size": port_size(mine) if mine is not None else None}

    def do_set_dock_port(self, conn, value):
        sc = conn.space_center
        tport, target = self.dock_target(sc)
        if target is None:
            return "Choose a target vessel first"
        wanted = (value or {}).get("id")
        if wanted is None:                   # "Clear port": back to the whole vessel as target
            CHOSEN_PORT.update(vessel=None, part=None)
            sc.target_vessel = target
            return f"Port choice cleared: target is {target.name}"
        match = [p for p in target.parts.docking_ports if p.part._object_id == wanted]
        if not match:
            return "That docking port is not there any more"
        sc.target_docking_port = match[0]
        CHOSEN_PORT.update(vessel=target._object_id, part=wanted)
        return f"Target: {port_name(match[0])} on {target.name}" + (" (kept until you are close)" if sc.target_docking_port is None else "")

    def do_kill_rel(self, conn, value):
        """Rendezvous tab "Kill relative speed": navball in Target mode and SAS Retrograde, so SAS points against the
        drift and a burn stops it. Second tap while it is on: steady the ship, then SAS off, navball back to Orbit."""
        sc = conn.space_center
        control = self.control(conn)
        if (sc.target_vessel or sc.target_body or sc.target_docking_port) is None:   # a chosen port is a target too (Taxi 5)
            return "Choose a target first"
        if control.sas and control.sas_mode == sc.SASMode.retrograde and control.speed_mode == sc.SpeedMode.target:
            control.sas_mode = sc.SASMode.stability_assist
            control.speed_mode = sc.SpeedMode.orbit
            self.sas_off_when_steady("Kill relative speed")
            return "Kill relative speed off · navball back to Orbit · steadying, then SAS off"
        self.sas_job = None                  # a new SAS tap cancels a pending "steady, then SAS off"
        self.show_steadying(None)
        control.speed_mode = sc.SpeedMode.target
        if not control.sas:
            control.sas = True
            time.sleep(0.2)                  # KSP needs a moment before it accepts a mode
        control.sas_mode = sc.SASMode.retrograde
        end = time.monotonic() + 0.4         # KSP can quietly refuse a mode a few frames later
        seen = None
        while time.monotonic() < end:
            time.sleep(0.05)
            seen = control.sas_mode
        if seen != sc.SASMode.retrograde:
            return "SAS retrograde is not available right now"
        return "Navball Target mode, SAS retrograde: burn to stop the drift"

    def do_nav_target(self, conn, value):
        sc = conn.space_center
        control = self.control(conn)
        to_target = control.speed_mode != sc.SpeedMode.target
        control.speed_mode = sc.SpeedMode.target if to_target else sc.SpeedMode.orbit
        return "Navball: " + ("target" if to_target else "orbit")

    # --- target (Maneuver tab)
    SKIP_TYPES = ("debris", "flag", "dropped_part", "deployed_science_controller", "deployed_science_part", "deployable_ground_part")

    def do_targets(self, conn, value):
        """Vessels nearest first (at most 40, no debris or flags) and the bodies, for the tablet's target list."""
        sc = conn.space_center
        me = sc.active_vessel
        here = me.orbit.body.name
        frame = me.reference_frame
        vessels = []
        for vessel in sc.vessels:
            try:
                if vessel == me or vessel.type.name in self.SKIP_TYPES:
                    continue
                x, y, z = vessel.position(frame)
                vessels.append({"id": vessel._object_id, "name": vessel.name, "type": vessel.type.name,
                                "body": vessel.orbit.body.name, "dist": math.sqrt(x * x + y * y + z * z)})
            except Exception as exc:
                if not is_rpc_error(exc):
                    raise
        vessels.sort(key=lambda v: v["dist"])
        bodies = []
        for name, body in sc.bodies.items():
            try:
                parent = body.orbit.body.name if body.orbit is not None else None
            except Exception:
                parent = None
            if name == here:
                continue
            # moons of the body we are at first, then the rest by name
            bodies.append({"name": name, "around": parent, "near": parent == here})
        bodies.sort(key=lambda b: (not b["near"], b["name"]))
        current = None
        try:
            current = (sc.target_vessel or sc.target_body).name if (sc.target_vessel or sc.target_body) else None
        except Exception:
            pass
        return {"message": f"{len(vessels)} vessels, {len(bodies)} bodies", "vessels": vessels[:40], "bodies": bodies, "current": current}

    def do_retune_pe(self, conn, value):
        """Periapsis tile changed while a node exists: nudge that node so the periapsis at the target moon / planet
        becomes the new value (same search as after a Hohmann). value: {"pe": metres}."""
        sc = conn.space_center
        body = sc.target_body
        if body is None or sc.target_vessel is not None:
            return "Periapsis kept for the next node (no moon / planet target)"
        nodes = sc.active_vessel.control.nodes
        if not nodes:
            return "Periapsis kept for the next node"
        try:
            if self.mechjeb(conn).maneuver_planner.executing_node:
                return "MechJeb is flying the burn: periapsis kept for the next node"
        except Exception as exc:
            if not is_rpc_error(exc):
                raise
        return "Node " + tune_encounter_pe(nodes[0], body, float(value["pe"]))

    def do_set_target(self, conn, value):
        sc = conn.space_center
        kind = str((value or {}).get("kind"))
        if self.slow is not None and self.slow.launch_plan is not None:   # a new target ends a pending smart launch
            log("Smart launch cancelled: target changed")
            self.do_mj_launch_to(conn, {"mode": "abort"})
        if kind == "none":
            sc.clear_target()
            return "Target cleared"
        if kind == "body":
            name = str(value.get("name"))
            body = sc.bodies.get(name)
            if body is None:
                return f"No body called {name}"
            sc.target_body = body
            return f"Target: {name}"
        if kind == "vessel":
            wanted, name = value.get("id"), str(value.get("name"))
            match = [v for v in sc.vessels if v._object_id == wanted] or [v for v in sc.vessels if v.name == name]
            if not match:
                return f"{name} is not there any more"
            if match[0] == sc.active_vessel:
                return "That is the vessel you are flying"
            sc.target_vessel = match[0]
            answer = f"Target: {match[0].name}"
            try:                                 # on the pad: MechJeb's Target Ap / Inclination follow (Roger 2026-11-16)
                settings = target_ascent(sc.active_vessel, match[0])
                if settings is not None:
                    ascent = self.mechjeb(conn).ascent_guidance
                    if not ascent.enabled:
                        answer += " · MechJeb set to " + apply_target_ascent(ascent, settings)
            except Exception as exc:
                if not is_rpc_error(exc) and not isinstance(exc, RuntimeError):
                    raise
                log(f"Target: MechJeb ascent not updated ({first_line(exc)})")
            return answer
        raise ValueError(kind)

    # --- game
    def warp_to(self, ut, then=None):
        """warp_to only returns when the warp is over, so it gets a connection and a thread of its own. then(conn): run
        afterwards on the same connection when the warp was not cancelled (a cancel closes the connection)."""
        self.stop_warp_to()                  # a second "warp to" replaces the first
        def job():
            conn = None
            try:
                conn = self.warp_conn = self.krpc.connect(name="Flight Tablet warp")
                conn.space_center.warp_to(ut)
                if then is not None and self.warp_conn is conn:
                    then(conn)
            except Exception as exc:
                if self.warp_conn is conn and conn is not None:      # not a cancel: say why the warp stopped
                    log(f"Tablet: warp stopped: {first_line(exc)}")
            finally:
                if self.warp_conn is conn:
                    self.warp_conn = None
                try:
                    conn.close()
                except Exception:
                    pass
        threading.Thread(target=job, daemon=True).start()

    def stop_warp_to(self):
        """kRPC keeps driving a "warp to" until its client goes away, so cancelling means closing that connection."""
        conn, self.warp_conn = self.warp_conn, None
        if conn is None:
            return False
        try:
            conn.close()
        except Exception:
            pass
        return True

    def do_warp_cancel(self, conn, value):
        sc = conn.space_center
        was_warping = self.stop_warp_to() or sc.warp_rate > 1.01
        end = time.monotonic() + 2.0         # the game may push the warp back up until it notices the closed connection
        calm = 0
        while time.monotonic() < end and calm < 4:
            if sc.rails_warp_factor > 0:
                sc.rails_warp_factor = 0
                calm = 0
            elif sc.physics_warp_factor > 0:
                sc.physics_warp_factor = 0
                calm = 0
            else:
                calm += 1
            time.sleep(0.1)
        if calm < 4:
            return "Warp is still running: stop it in the game"
        return "Warp cancelled" if was_warping else "No warp to cancel"

    def do_warp(self, conn, value):
        sc = conn.space_center
        factor = min(sc.maximum_rails_warp_factor, max(0, sc.rails_warp_factor + (1 if int(value) > 0 else -1)))
        sc.rails_warp_factor = factor
        return f"Time warp level {factor}"

    def do_warp_to_apsis(self, conn, value):
        sc = conn.space_center
        orbit = sc.active_vessel.orbit
        to_ap, to_pe = orbit.time_to_apoapsis, orbit.time_to_periapsis
        ap_next = orbit.eccentricity < 1 and math.isfinite(to_ap) and 0 < to_ap < to_pe
        wait = to_ap if ap_next else to_pe
        if not math.isfinite(wait) or wait <= 30:
            return "Already at the " + ("apoapsis" if ap_next else "periapsis")
        self.warp_to(sc.ut + wait - 30)
        return "Warping to 30 s before " + ("apoapsis" if ap_next else "periapsis")

    def do_warp_to_soi(self, conn, value):
        """Maneuver tab "Warp to <body>" (Roger 2026-11-26, C): warp to SOI_WARP_AFTER s after the next sphere-of-influence
        change (encounter or escape), so the capture burn can be planned there. The node warp guard still stops it
        before a node's burn."""
        sc = conn.space_center
        soi = soi_change(sc, sc.active_vessel)
        if soi is None:
            return "No encounter or escape on this orbit"
        self.warp_to(sc.ut + soi["t"] + SOI_WARP_AFTER)
        log(f"Warp to SOI change: {soi['kind']} {soi['body']} in {soi['t']:.0f} s")
        return f"Warping to {soi['body']}: stops just after " + ("entering its sphere of influence" if soi["kind"] == "enter" else "leaving for it")

    def do_warp_to_eq_node(self, conn, value):
        """Orbit tab: warp to 30 s before the next equatorial ascending / descending node (where the orbit crosses the
        equator; inclination burns happen there). Closed orbits only."""
        sc = conn.space_center
        orbit = sc.active_vessel.orbit
        e = orbit.eccentricity
        if not e < 1:
            return "Only on a closed orbit"
        if abs(math.degrees(orbit.inclination)) <= 0.1:       # same limit as the AN / DN rings on the Orbit diagram
            return "The orbit is on the equator: no AN / DN"
        argpe, period, nu_now = orbit.argument_of_periapsis, orbit.period, orbit.true_anomaly

        def mean(nu):
            ecc = 2 * math.atan(math.sqrt((1 - e) / (1 + e)) * math.tan(nu / 2))
            return ecc - e * math.sin(ecc)

        def wait(nu):
            return ((mean(nu) - mean(nu_now)) % (2 * math.pi)) / (2 * math.pi) * period
        t_an, t_dn = wait(-argpe), wait(math.pi - argpe)
        name, when = ("AN", t_an) if t_an <= t_dn else ("DN", t_dn)
        if when <= 30:                       # just passing one: go to the other
            name, when = ("DN", t_dn) if name == "AN" else ("AN", t_an)
        self.warp_to(sc.ut + when - 30)
        return f"Warping to 30 s before the {'ascending' if name == 'AN' else 'descending'} node ({name})"

    def do_map_view(self, conn, value):
        sc = conn.space_center
        to_map = sc.camera.mode != sc.CameraMode.map
        sc.camera.mode = sc.CameraMode.map if to_map else sc.CameraMode.automatic
        return "Map view " + ("on" if to_map else "off")

    def do_quicksave(self, conn, value):
        conn.space_center.quicksave()
        try:                                 # kRPC's quicksave shows nothing in the game (F5 does): say it on screen
            conn.ui.message("Quicksaved (tablet)", 3.0)
        except Exception:
            pass
        return "Quicksaved " + time.strftime("%H:%M:%S")

    def do_quickload(self, conn, value):
        """Controls tab (second tap on the page): loads the last quicksave."""
        conn.space_center.quickload()
        return "Quickload: loading the last quicksave"

    # --- MechJeb (kRPC 0.8's MechJeb service, MechJeb 2.15.4; the KRPC.MechJeb 0.7.1 add-on until 2026-11-26)
    @staticmethod
    def mechjeb(conn):
        try:
            mj = conn.mech_jeb
            available = mj.available
            ready = available and mj.ready
        except Exception:
            raise RuntimeError("MechJeb is not available (kRPC 0.8 or later and MechJeb 2.15 are needed)") from None
        if not available:
            raise RuntimeError("MechJeb is not installed in the game")
        if not ready:
            raise RuntimeError(MJ_NOT_READY)
        return mj

    def do_mj_ascent(self, conn, value):
        ascent = self.mechjeb(conn).ascent_guidance
        wanted = not ascent.enabled
        if not wanted and self.slow is not None:
            self.slow.asc_aborted = True         # Roger disengaged it: do not grab SAS afterwards
        ascent.enabled = wanted
        return "MechJeb ascent guidance " + ("engaged" if wanted else "disengaged")

    def do_mj_launch_to(self, conn, value):
        """Launch tab timed launch. value: {"mode": "plane" (launch when the pad passes under the target's orbit plane),
        "rendezvous" (launch when the target is at MechJeb's phase angle) or "abort"}. MechJeb waits, warps, launches."""
        mode = str((value or {}).get("mode"))
        sc = conn.space_center
        ascent = self.mechjeb(conn).ascent_guidance
        if mode == "abort":
            if self.slow is not None:
                self.slow.asc_aborted = True
                self.slow.launch_plan = None
            ascent.abort_timed_launch()
            ascent.enabled = False
            if self.stop_warp_to() or sc.warp_rate > 1.01:
                self.do_warp_cancel(conn, None)
            return "Timed launch stopped: MechJeb ascent disengaged"
        vessel = sc.active_vessel
        if vessel.situation.name not in ("pre_launch", "landed", "splashed"):
            return "Timed launch only from the ground"
        target = sc.target_vessel
        if target is None:
            return "Choose a target vessel first (tap the title line)"
        if target.orbit is None or target.orbit.body.name != vessel.orbit.body.name:
            return f"{target.name} is not around {vessel.orbit.body.name}"
        if mode == "smart":
            return self.smart_launch(sc, vessel, target, ascent)
        if mode == "plane":
            ascent.launch_to_target_plane()
            what = "the pad passes under the orbit of " + target.name
        elif mode == "rendezvous":
            # MechJeb only times this launch: give it the target's inclination first (Roger 2026-11-16)
            ascent.desired_inclination = round(math.degrees(target.orbit.inclination), 1)
            ascent.launch_to_rendezvous()
            what = target.name + " is in the right place"
        else:
            return f"Unknown timed launch: {mode}"
        if not ascent.enabled:
            ascent.enabled = True
        self.ascent_autowarp(ascent)         # MechJeb's own countdown warp, if the link can set it (logged)
        warp = "no warp: the window is close"
        try:                                 # Roger 2026-11-16: MechJeb did not warp, so the tablet does it
            try:
                phase = ascent.launch_phase_angle
            except Exception:
                phase = 0.0
            win = launch_window(sc, vessel, target, phase) or {}
            secs = win.get("plane" if mode == "plane" else "phase")
            if secs is None:
                warp = "no warp: launch window not found"
            elif secs > self.LAUNCH_WARP_MARGIN + 30:
                self.warp_to(sc.ut + secs - self.LAUNCH_WARP_MARGIN)
                warp = f"the tablet warps to about {self.LAUNCH_WARP_MARGIN / 60:.0f} min before the launch"
                log(f"Timed launch: tablet warp to {secs - self.LAUNCH_WARP_MARGIN:.0f} s from now (window in about {secs:.0f} s)")
        except Exception as exc:
            if not is_rpc_error(exc):
                raise
            warp = "warp failed: " + first_line(exc)
        return (f"MechJeb waits until {what}, then launches by itself · inclination {ascent.desired_inclination:.1f}°"
                f" · {warp}")

    LAUNCH_WARP_MARGIN = 120.0   # s: the tablet's window is computed, MechJeb's may be a little earlier
    SMART_ARM_BEFORE = 600.0     # s: smart launch: MechJeb's plane launch is armed this long before the chosen pass

    def smart_launch(self, sc, vessel, target, ascent):
        """Realistic timed launch (Roger 2026-11-16): the plane pass with the target SMART_AHEAD deg ahead (smart_pass),
        maybe days away. MechJeb's plane launch always takes the NEXT pass, so the tablet warps to SMART_ARM_BEFORE
        before the chosen pass, then arms MechJeb's plane launch (+ ascent on), then warps to LAUNCH_WARP_MARGIN before.
        The plan is shown on the tablet (slow.launch_plan) and Abort cancels it."""
        try:
            phase = ascent.launch_phase_angle
        except Exception:
            phase = 0.0
        win = launch_window(sc, vessel, target, phase) or {}
        pick = win.get("smart")
        if not pick:
            return "No launch window found in the next days: use Into its orbit plane"
        plan_ut = sc.ut + pick["t"]
        name = target.name
        ok = SMART_AHEAD[0] <= pick["ahead"] <= SMART_AHEAD[1]
        if self.slow is not None:
            self.slow.launch_plan = {"ut": plan_ut, "ahead": pick["ahead"], "armed": False, "target": name}
            self.slow.asc_aborted = False
        log(f"Smart launch: pass {pick['passes']} in {pick['t']:.0f} s, {name} {pick['ahead']:.1f} deg ahead"
            + ("" if ok else " (no pass in the wanted range: nearest)"))

        def arm(conn):                       # on the warp connection, about SMART_ARM_BEFORE before the pass
            plan = self.slow.launch_plan if self.slow is not None else None
            if plan is None or plan.get("ut") != plan_ut:
                return                       # aborted or replaced meanwhile
            sc2 = conn.space_center
            ship = sc2.active_vessel
            tgt = sc2.target_vessel
            if ship.situation.name not in ("pre_launch", "landed", "splashed") or tgt is None or tgt.name != name:
                log("Smart launch: not armed (ship left the ground or the target changed)")
                self.slow.launch_plan = None
                return
            asc = conn.mech_jeb.ascent_guidance
            asc.launch_to_target_plane()
            self.ascent_autowarp(asc)
            if not asc.enabled:
                asc.enabled = True
            plan["armed"] = True
            log(f"Smart launch: MechJeb armed for the pass in {plan_ut - sc2.ut:.0f} s (inclination {asc.desired_inclination:.1f})")
            if plan_ut - sc2.ut > self.LAUNCH_WARP_MARGIN + 30:
                sc2.warp_to(plan_ut - self.LAUNCH_WARP_MARGIN)
        if pick["t"] > self.SMART_ARM_BEFORE + 60:
            self.warp_to(plan_ut - self.SMART_ARM_BEFORE, then=arm)
            when = "the tablet warps there, then MechJeb launches by itself"
        else:                                # the chosen pass is the next one: arm MechJeb now
            ascent.launch_to_target_plane()
            self.ascent_autowarp(ascent)
            if not ascent.enabled:
                ascent.enabled = True
            if self.slow is not None:
                self.slow.launch_plan["armed"] = True
            if pick["t"] > self.LAUNCH_WARP_MARGIN + 30:
                self.warp_to(plan_ut - self.LAUNCH_WARP_MARGIN)
            when = "MechJeb launches by itself"
        days = pick["t"] / 21600.0
        wait = f"{days:.1f} Kerbin days" if days >= 1 else f"{pick['t'] / 3600:.1f} h"
        return (f"Smart launch in about {wait}: {name} will be {pick['ahead']:.0f}° ahead · {when}"
                + ("" if ok else " · no ideal pass found, this is the nearest"))

    @staticmethod
    def ascent_autowarp(ascent):
        """MechJeb ascent warps on (Roger 2026-11-16), read back to be sure: warp_count_down = warp to the timed-launch
        moment, autowarp = warp through the coast up to the apoapsis (MechJeb's "Auto-warp" box; without it Roger had
        to warp the coast by hand on Taxi 2). Logs which stuck; returns "on" when both did."""
        ok, reasons = [], []
        for name in ("warp_count_down", "autowarp"):
            try:
                obj = ascent if name == "warp_count_down" else ascent.settings     # kRPC 0.8: autowarp is a setting
                setattr(obj, name, True)
                if getattr(obj, name):            # kRPC may answer 1 instead of True
                    ok.append(name)
                else:
                    reasons.append(f"{name} read back {getattr(obj, name)!r}")
            except Exception as exc:
                if not is_rpc_error(exc) and not isinstance(exc, AttributeError):
                    raise
                reasons.append(f"{name}: {first_line(exc)}")
        log("Timed launch: MechJeb warps on: " + (", ".join(ok) or "none")
            + ("" if not reasons else " · not set: " + "; ".join(reasons)))
        return "on" if not reasons else "partly"

    def do_mj_profile(self, conn, value):
        index = int(value) % 2                       # MechJeb 2.15 has no Stock GT profile any more
        mj = self.mechjeb(conn)
        mj.ascent_guidance.ascent_type = (mj.AscentType.classic, mj.AscentType.pvg)[index]
        return "MechJeb ascent profile: " + ("Classic", "PVG")[index]

    def do_mj_target_ap(self, conn, value):
        ascent = self.mechjeb(conn).ascent_guidance
        km = max(10, round(ascent.desired_orbit_altitude / 1000 / 10) * 10 + (10 if int(value) > 0 else -10))
        ascent.desired_orbit_altitude = km * 1000.0
        return f"MechJeb target orbit: {km} km"

    def do_mj_inclination(self, conn, value):
        ascent = self.mechjeb(conn).ascent_guidance
        degrees = round(ascent.desired_inclination / 5) * 5 + (5 if int(value) > 0 else -5)
        degrees = max(-180, min(180, degrees))
        ascent.desired_inclination = float(degrees)
        return f"MechJeb orbit inclination: {degrees}°"

    def do_mj_autostage(self, conn, value):
        ascent = self.mechjeb(conn).ascent_guidance
        wanted = not ascent.settings.autostage
        ascent.settings.autostage = wanted
        if wanted:                                    # turning it on also sets the safer staging delays
            try:
                staging = self.mechjeb(conn).utilities.staging
                staging.autostage_pre_delay = MJ_DEFAULTS[("staging", "autostage_pre_delay")]
                staging.autostage_post_delay = MJ_DEFAULTS[("staging", "autostage_post_delay")]
            except Exception as exc:
                if not is_rpc_error(exc):
                    raise
        return "MechJeb autostage " + ("on" if wanted else "off")

    def do_mj_defaults(self, conn, value):
        """Roger's standard settings for the Classic ascent profile (see MJ_DEFAULTS at the top)."""
        mj = self.mechjeb(conn)
        ascent = mj.ascent_guidance
        if ascent.enabled:
            return "Disengage the autopilot first, then reset"
        targets = {"ascent": ascent, "settings": ascent.settings, "thrust": mj.utilities.thrust,
                   "staging": mj.utilities.staging}
        failed = []
        for (part, name), wanted in MJ_DEFAULTS.items():
            try:
                if name == "ascent_type":
                    wanted = getattr(mj.AscentType, wanted)
                setattr(targets[part], name, wanted)
            except Exception as exc:
                if not is_rpc_error(exc):
                    raise
                failed.append(name)
        crewed = conn.space_center.active_vessel.crew_count > 0
        try:                                          # crewed rockets get a 3 g limit, uncrewed none
            targets["thrust"].limit_acceleration = crewed
            targets["thrust"].max_acceleration = CREW_MAX_ACCEL
        except Exception as exc:
            if not is_rpc_error(exc):
                raise
            failed.append("limit_acceleration")
        kept = ""
        try:                                          # with a vessel target on the pad: its Ap / inclination, not 100 km / 0
            settings = target_ascent(conn.space_center.active_vessel, conn.space_center.target_vessel)
            if settings is not None:
                kept = " · for the target: " + apply_target_ascent(ascent, settings)
        except Exception as exc:
            if not is_rpc_error(exc):
                raise
            failed.append("target Ap / inclination")
        if failed:
            return "MechJeb defaults applied, except: " + ", ".join(failed) + kept
        return ("MechJeb defaults applied: Classic" + ("" if kept else ", 100 km")
                + (", crewed so 3 g limit" if crewed else ", uncrewed so no g limit") + kept)

    def do_mj_rdv(self, conn, value):
        """Rendezvous tab: MechJeb's rendezvous autopilot. value: {"on": true / false (start / stop; left out = only
        set the distance), "dist": stop distance in m}."""
        value = value or {}
        mj = self.mechjeb(conn)
        rdv = mj.rendezvous_autopilot
        dist = value.get("dist")
        if dist is not None:
            rdv.desired_distance = max(10.0, float(dist))
        shown = f"{rdv.desired_distance:,.0f} m"
        on = value.get("on")
        if on is None:
            return f"MechJeb rendezvous stops at {shown}"
        if not on:
            if self.slow is not None:
                self.slow.rdv_aborted = True     # Roger stopped it: do not grab SAS afterwards
                self.slow.exec_aborted = True
            rdv.enabled = False
            try:
                if mj.maneuver_planner.executing_node:
                    mj.maneuver_planner.abort_node_execution()
            except Exception as exc:
                if not is_rpc_error(exc):
                    raise
            return "MechJeb rendezvous stopped (planned nodes are kept)"
        sc = conn.space_center
        target = sc.target_vessel
        if target is None:
            body = sc.target_body
            return f"Rendezvous needs a vessel as target, not {body.name}" if body is not None else "Choose a vessel as target first"
        here = sc.active_vessel.orbit.body.name
        if target.orbit.body.name != here:
            return f"{target.name} is not around {here}"
        try:
            mj.maneuver_planner.autowarp = True     # MechJeb flies its burns through the node executor
        except Exception:
            pass
        rdv.enabled = True
        return f"MechJeb rendezvous with {target.name} started · stops at {shown}"

    def do_land_site(self, conn, value):
        """Landing tab: the spot to land at, {"name", "lat", "lon"}, {"mj": true} (picked on the game's map with
        MechJeb) or None (anywhere). Kept on the PC for the slope and the touchdown log line."""
        if self.slow is None:
            return "Not connected"
        if isinstance(value, dict) and value.get("mj"):
            self.slow.land_site = "mj"
            return "Landing spot: the one picked on the game's map with MechJeb"
        if isinstance(value, dict) and value.get("lat") is not None:
            try:
                self.slow.land_site = {"name": str(value.get("name") or "the spot"), "lat": float(value["lat"]),
                                       "lon": float(value["lon"])}
            except (TypeError, ValueError):
                return "No landing spot given"
            return f"Landing spot: {self.slow.land_site['name']}"
        self.slow.land_site = None
        return "Landing spot: anywhere"

    def do_flat_spot(self, conn, value):
        """Landing tab "Find a flat spot": the flattest ground within value["km"] (default 4) of {"lat", "lon"} (the
        predicted landing, or the chosen spot). Answers with the spot; the page makes it the landing spot."""
        try:
            lat, lon = float(value["lat"]), float(value["lon"])
            km = float(value.get("km") or 4)
        except (KeyError, TypeError, ValueError):
            return "No place to search around"
        body = conn.space_center.active_vessel.orbit.body
        spot = find_flat_spot(body, lat, lon, km * 1000)
        if spot is None:
            return "No dry ground found there"
        where = "right there" if spot["dist"] < 100 else f"{spot['dist'] / 1000:.1f} km {spot['dir']}"
        log(f"Flat spot on {body.name} near {lat:.3f}, {lon:.3f}: {spot['lat']:.4f}, {spot['lon']:.4f}, slope "
            f"{spot['slope']:.1f} deg, {where} ({spot['tried']} places in {spot['took']} s)")
        return {"message": f"Flattest spot: slope {spot['slope']:.0f}°, {where}", "spot": spot}

    def do_best_spots(self, conn, value):
        """Landing tab "Best spot" (Roger 2026-11-21, A): the flattest places around several centres the page chose
        (sunlit places under the orbit, or where the ship comes down). value {"centres": [{"lat", "lon"}...], "km"}.
        Answers {"found": [{"i": centre index, "spots": [...]}...]}; the page scores them with sun and time."""
        value = value or {}
        centres = list(value.get("centres") or [])[:8]
        try:
            km = float(value.get("km") or 3)
        except (TypeError, ValueError):
            km = 3.0
        if not centres:
            return "No places to search"
        body = conn.space_center.active_vessel.orbit.body
        started, found, tried = time.monotonic(), [], 0
        for i, c in enumerate(centres):
            left = 9.0 - (time.monotonic() - started)
            if left < 0.3:
                break
            try:
                got = find_flat_spot(body, float(c["lat"]), float(c["lon"]), km * 1000, budget=min(2.0, left))
            except (KeyError, TypeError, ValueError):
                continue
            if got:
                tried += got.get("tried") or 0
                found.append({"i": i, "spots": got["spots"]})
        log(f"Best spot on {body.name}: {len(found)} of {len(centres)} places searched, {tried} points in "
            f"{time.monotonic() - started:.1f} s")
        if not found:
            return "No dry ground found there"
        return {"message": f"{len(found)} places checked", "found": found}

    def do_land_node(self, conn, value):
        """Landing tab: put the deorbit node for the chosen spot {"name", "lat", "lon"} on the map, to be checked before
        anything burns (Roger 2026-11-21). Replaces the tablet's previous deorbit node; other nodes are kept. Then
        MechJeb Land burns it with the node executor and lands (do_mj_land after_node)."""
        value = value or {}
        if value.get("clear"):                   # Land where? "Clear the spot": only the tablet's deorbit node goes
            old = self.deorbit_ut
            removed = 0
            if old is not None:
                for node in self.control(conn).nodes:
                    if abs(node.ut - old) < 1.0:
                        node.remove()
                        removed += 1
            self.deorbit_ut = None
            return "Landing spot cleared" + (" · its deorbit node removed" if removed else "")
        if value.get("anywhere"):                # Land where? Anywhere: a plain deorbit burn 2 min from now
            lat = lon = None
            name = "anywhere"
        else:
            try:
                lat, lon = float(value["lat"]), float(value["lon"])
            except (KeyError, TypeError, ValueError):
                return "No landing spot given"
            name = str(value.get("name") or "the spot")
        sc = conn.space_center
        vessel = sc.active_vessel
        if vessel.situation.name in ("pre_launch", "landed", "splashed"):
            return "Already on the ground"
        control = vessel.control
        old = self.deorbit_ut
        if old is not None:
            for node in control.nodes:
                if abs(node.ut - old) < 1.0:
                    node.remove()
            self.deorbit_ut = None
        started = time.monotonic()
        plan, why = plan_deorbit(sc, vessel, lat, lon)
        if plan is None:
            return why
        node = control.add_node(plan["ut"], prograde=-plan["dv"], normal=plan["normal"])
        # KSP's "normal" may point the other way from the maths: keep the sign whose fall reaches the planned place
        if abs(plan["normal"]) > 0.5:
            try:
                nonrot = vessel.orbit.body.non_rotating_reference_frame
                ut_hit = plan["ut"] + plan["t_fall"]

                def off():
                    p = node.orbit.position_at(ut_hit, nonrot)
                    return _v_norm(_v_add(p, _v_mul(plan["impact_pos"], -1)))
                first = off()
                if first > 2000:
                    node.normal = -plan["normal"]
                    if off() > first:
                        node.normal = plan["normal"]
                    else:
                        log("Deorbit node: KSP's normal points the other way, sign flipped")
            except Exception as exc:
                log(f"Deorbit node: normal check failed: {first_line(exc)}")
        self.deorbit_ut = plan["ut"]
        total = math.hypot(plan["dv"], plan["normal"])
        side = f", {abs(plan['normal']):.0f} m/s of it sideways (the spot is off your path)" if abs(plan["normal"]) > 3 else ""
        where = f"({lat:.3f}, {lon:.3f})" if lat is not None else f"(comes down at {plan['lat']:.3f}, {plan['lon']:.3f})"
        log(f"Deorbit node for {name} {where}: in {plan['t']:.0f} s, retrograde {plan['dv']:.1f} m/s, "
            f"normal {plan['normal']:.1f} m/s, fall {plan['t_fall']:.0f} s, miss {plan['miss']:.0f} m, periapsis "
            f"{plan['pe_alt'] / 1000:.1f} km ({time.monotonic() - started:.1f} s to plan)")
        if lat is None:
            msg = f"Deorbit node: {total:.0f} m/s in {fmt_duration(plan['t'])}, you come down wherever it falls"
        elif plan["miss"] > 3000:                # too far off the path for one burn (sideways part capped)
            msg = (f"Deorbit node for {name} comes down {plan['miss'] / 1000:.0f} km from it: the spot is far off "
                   f"your path · change your orbit's plane first (Maneuver tab) or choose a spot nearer your path")
        else:
            msg = f"Deorbit node for {name}: {total:.0f} m/s in {fmt_duration(plan['t'])}{side}"
        return {"message": msg + " · check it, then MechJeb Land",
                "deorbit": {"t": plan["t"], "dv": total, "miss": plan["miss"]}}

    def do_land_pick(self, conn, value):
        """Landing tab: let Roger click the landing spot on the game's map (MechJeb's map picker)."""
        mj = self.mechjeb(conn)
        sc = conn.space_center
        try:
            sc.camera.mode = sc.CameraMode.map
        except Exception:
            pass
        mj.landing_guidance.pick_target_on_map()
        if self.slow is not None:
            self.slow.land_site = "mj"
        return "Click the landing spot on the game's map"

    def do_touch_watch(self, conn, value):
        """Landing tab: {"off": true} stops the touchdown watch for this landing; if it had moved MechJeb, MechJeb is
        pointed back at the chosen spot."""
        slow = self.slow
        w = getattr(slow, "touch", None) if slow is not None else None
        if not w or w.get("state") == "idle":
            return "Touchdown watch: nothing to stop"
        w["off"] = True
        back = ""
        site = slow.land_site if isinstance(slow.land_site, dict) else None
        if w.get("moves") and site and site.get("lat") is not None:
            mj = self.mechjeb(conn)
            body = conn.space_center.active_vessel.orbit.body
            mj.landing_guidance.set_target(body, float(site["lat"]), float(site["lon"]))
            mj.landing_guidance.land_at_target()
            back = f": MechJeb aims at {site.get('name') or 'the spot'} again"
        log("Touchdown watch stopped from the tablet" + back)
        return "Touchdown watch off for this landing" + back

    def do_mj_land(self, conn, value):
        """Landing tab: MechJeb's landing autopilot. value: {"on": true / false (start / stop; left out = only set the
        touchdown speed), "speed": touchdown speed in m/s, "site": {"name", "lat", "lon"} / "mj" / None (anywhere)}.
        MechJeb does the deorbit burn, the braking and the final descent, and lowers the gear (and opens the chutes)."""
        value = value or {}
        mj = self.mechjeb(conn)
        land = mj.landing_guidance
        speed = value.get("speed")
        if speed is not None:
            land.touchdown_speed = max(0.5, min(20.0, float(speed)))
        shown = f"{land.touchdown_speed:.1f} m/s"
        on = value.get("on")
        if on is None:
            return f"MechJeb touchdown speed {shown}"
        if not on:
            # Cancel: stop the autopilot, stop a burn MechJeb's node executor is flying for it, and remove the
            # maneuver nodes MechJeb added for this landing (deorbit / plane change / course correction). Nodes that
            # were there before Land was tapped are kept.
            if self.slow is not None:
                self.slow.exec_aborted = True    # Roger stopped it: do not grab SAS afterwards
                self.slow.land_after = None      # nor land after the deorbit burn
            try:
                land.abort_autoland()
            except Exception:
                land.enabled = False
            land_accel_restore(mj)               # full thrust for Roger's hand landing
            try:
                if mj.maneuver_planner.executing_node:
                    mj.maneuver_planner.abort_node_execution()
            except Exception as exc:
                if not is_rpc_error(exc):
                    raise
            removed = 0
            before = getattr(self, "land_nodes_before", None)
            if before is not None:
                try:
                    for node in self.control(conn).nodes:
                        if round(node.ut, 1) not in before:
                            node.remove()
                            removed += 1
                except Exception as exc:
                    if not is_rpc_error(exc):
                        raise
                self.land_nodes_before = None
            if removed:
                log(f"MechJeb landing cancelled: {removed} MechJeb node(s) removed")
            return "MechJeb landing stopped: you have control" + (
                f" · {removed} MechJeb burn{'s' if removed > 1 else ''} removed" if removed else "")
        sc = conn.space_center
        vessel = sc.active_vessel
        if vessel.situation.name in ("pre_launch", "landed", "splashed"):
            return "Already on the ground"
        if vessel.available_thrust <= 0:
            return "No engine thrust: stage to the landing engine first"
        try:                                     # fuel check (2026-11-24): what the tablet compared, for the log
            eng = engine_state(vessel)
            need = (((self.slow.landing or {}) if self.slow is not None else {}).get("dv") or {}).get("need")
            log(f"MechJeb Land fuel: this stage about {eng['dv'] or 0:.0f} m/s ({eng['src']}), landing needs about "
                f"{need or 0:.0f} m/s, TWR {vessel.available_thrust / (vessel.mass * vessel.orbit.body.surface_gravity):.1f}")
        except Exception:
            pass
        if not land.enabled:                     # a fresh start (not a change of spot): remember the nodes already there
            try:
                self.land_nodes_before = {round(n.ut, 1) for n in vessel.control.nodes}
            except Exception:
                self.land_nodes_before = None
        for attr in ("deploy_gears", "deploy_chutes", "rcs_adjustment"):
            try:
                setattr(land, attr, True)
            except Exception:
                pass
        site = value.get("site")
        body = vessel.orbit.body
        # the tablet's deorbit node is there and checked: burn it with the node executor, then land (land_after_burn)
        dut = self.deorbit_ut
        if value.get("after_node") and dut is not None and self.slow is not None and not land.enabled:
            nodes = vessel.control.nodes
            if nodes and abs(nodes[0].ut - dut) < 1.0 and vessel.orbit.periapsis_altitude > 0:
                executor = mj.maneuver_planner
                try:
                    executor.autowarp = True
                    executor.lead_time = MJ_EXEC_LEAD
                except Exception:
                    pass
                self.slow.exec_aborted = False
                self.slow.land_after = {"site": site if isinstance(site, dict) else None, "speed": land.touchdown_speed}
                executor.execute_next_node()
                where = site.get("name") if isinstance(site, dict) else "wherever the ship comes down"
                log(f"MechJeb Land: burning the deorbit node first (in {nodes[0].time_to:.0f} s, "
                    f"{nodes[0].remaining_delta_v:.0f} m/s), then landing at {where}")
                return f"MechJeb burns the deorbit node, then lands at {where} · touchdown {shown}"
        # (no 3x thrust cap since option B, review 2026-11-22; only very strong landers get the milder one, 2026-11-26)
        land_thrust_cap(mj, vessel)
        if site == "mj":
            try:                                 # kRPC 0.8: throws when there is no landing target
                mj.landing_guidance.get_target_position()
            except Exception as exc:
                if not is_rpc_error(exc):
                    raise
                return "Pick the spot on the game's map first (Land where?)"
            land.land_at_target()
            return f"MechJeb landing at the spot picked on the map · touchdown {shown}"
        if isinstance(site, dict) and site.get("lat") is not None:
            name = str(site.get("name") or "the spot")
            mj.landing_guidance.set_target(body, float(site["lat"]), float(site["lon"]))
            land.land_at_target()
            log(f"MechJeb landing at {name} ({float(site['lat']):.3f}, {float(site['lon']):.3f}) on {body.name}")
            return f"MechJeb landing at {name} · touchdown {shown}"
        land.land_somewhere()
        return f"MechJeb landing wherever the ship comes down · touchdown {shown}"

    def do_mj_dock(self, conn, value):
        """Docking tab: MechJeb's docking autopilot. value: {"on": true / false (start / stop; left out = only set the
        speed), "speed": speed limit in m/s}. Needs a target docking port; switches control to our port first."""
        value = value or {}
        mj = self.mechjeb(conn)
        dock = mj.docking_autopilot
        speed = value.get("speed")
        if speed is not None:
            dock.speed_limit = max(0.1, float(speed))
        shown = f"{dock.speed_limit:.1f} m/s"
        on = value.get("on")
        if on is None:
            return f"MechJeb docking speed limit {shown}"
        if not on:
            dock.enabled = False
            return "MechJeb docking stopped"
        sc = conn.space_center
        if sc.target_docking_port is None:
            return ("Get within 190 m first: KSP keeps a port target only up close (the tablet sets it again then)"
                    if CHOSEN_PORT["part"] is not None else "Choose their docking port first (Their port button)")
        vessel = sc.active_vessel
        port, controlling = my_docking_port(vessel)
        if port is None:
            return "This vessel has no docking port"
        mine, theirs = port_size(port), port_size(sc.target_docking_port)
        if mine is not None and theirs is not None and mine != theirs:
            return (f"Ports do not fit: yours {SIZE_WORD[mine]}, theirs {SIZE_WORD[theirs]} · "
                    "choose other ports (Control from / Their port)")
        if not controlling:
            vessel.parts.controlling = port.part
        dock.enabled = True
        return f"MechJeb docking started from {port_name(port)} · speed limit {shown}"

    def do_mj_exec(self, conn, value):
        executor = self.mechjeb(conn).maneuver_planner      # kRPC 0.8: the node executor is part of the planner
        if executor.executing_node:
            if self.slow is not None:
                self.slow.exec_aborted = True    # Roger stopped it: do not grab SAS afterwards
            executor.abort_node_execution()
            return "MechJeb node execution stopped"
        if not self.control(conn).nodes:
            return "There is no maneuver node to execute"
        try:
            executor.autowarp = True         # otherwise MechJeb waits for the burn in real time
        except Exception:
            pass
        lead = "?"
        try:                                 # MechJeb ends its warp this long before the burn (its default 3 s overshot,
            executor.lead_time = MJ_EXEC_LEAD    # Mun 2026-11-21); the tablet's node warp guard stops it a bit later
            lead = f"{executor.lead_time:.0f} s"
        except Exception as exc:
            lead = "not set: " + first_line(exc)
        warn = ""
        try:
            vessel = conn.space_center.active_vessel
            node = vessel.control.nodes[0]
            burn, how = burn_time(vessel, node.remaining_delta_v)
            if burn is None:
                warn = " · NO ENGINE THRUST: stage the engine first"
            log(f"Execute node: node in {node.time_to:.0f} s, {node.remaining_delta_v:.0f} m/s, burn about "
                + (f"{burn:.0f} s ({how})" if burn is not None else "? s (" + how + ")") + f", MechJeb warp lead {lead}")
        except Exception:
            pass
        executor.execute_next_node()
        return "MechJeb is executing the next node" + warn

    def do_mj_node(self, conn, value):
        """value: {"op": "Circularize" | "Change Ap" | "Change Pe" | "Change inclination" | "Hohmann" | "Match planes" |
        "Fine-tune" | "Match velocities", "km": number,
        "replace": true to delete the nodes already there first (the Orbit tab plans one burn at a time)}"""
        mj = self.mechjeb(conn)
        if str(value.get("op")) in ("Hohmann", "Match planes", "Fine-tune", "Match velocities"):
            sc = conn.space_center
            if (sc.target_vessel or sc.target_body) is None:     # checked before the old nodes are deleted
                return "Set a target first (tap the target line)"
        if value.get("replace"):
            if mj.maneuver_planner.executing_node:
                return "MechJeb is executing a node: stop it before planning another"
            self.control(conn).remove_nodes()
        planner = mj.maneuver_planner
        op, km = str(value.get("op")), value.get("km")
        orbit = conn.space_center.active_vessel.orbit
        if op == "Circularize":
            operation = planner.operation_circularize
            at_ap = orbit.eccentricity < 1 and 0 < orbit.time_to_apoapsis < orbit.time_to_periapsis
            operation.time_selector.time_reference = mj.TimeReference.apoapsis if at_ap else mj.TimeReference.periapsis
            what = "circularize at " + ("apoapsis" if at_ap else "periapsis")
        elif op == "Change Ap":
            operation = planner.operation_apoapsis
            operation.new_apoapsis = float(km) * 1000
            operation.time_selector.time_reference = mj.TimeReference.periapsis
            what = f"apoapsis to {float(km):g} km"
        elif op == "Change Pe":
            operation = planner.operation_periapsis
            operation.new_periapsis = float(km) * 1000
            operation.time_selector.time_reference = mj.TimeReference.apoapsis
            what = f"periapsis to {float(km):g} km"
        elif op == "Change inclination":
            degrees = float(value.get("deg"))
            if not 0 <= degrees <= 180:
                return "Inclination must be between 0 and 180 degrees"
            operation = planner.operation_inclination
            operation.new_inclination = degrees
            when = {"highest": ("eq_highest_ad", "at the cheapest node"), "nearest": ("eq_nearest_ad", "at the next node"),
                    "an": ("eq_ascending", "at the ascending node"), "dn": ("eq_descending", "at the descending node")}
            ref, where = when.get(str(value.get("when") or "highest"), when["highest"])
            operation.time_selector.time_reference = getattr(mj.TimeReference, ref)
            what = f"inclination to {degrees:g}° {where}"
        elif op == "Return home":
            sc = conn.space_center
            moon = sc.active_vessel.orbit.body
            if moon.orbit is None or moon.orbit.body.orbit is None:
                return "Return home works from a moon (you are not orbiting one)"
            operation = planner.operation_moon_return
            pe = value.get("pe")
            if isinstance(pe, (int, float)) and pe >= 0:
                operation.moon_return_altitude = float(pe)
            what = f"return from {moon.name} to {moon.orbit.body.name}" + (f", periapsis {pe / 1000:g} km" if isinstance(pe, (int, float)) else "")
        elif op == "Interplanetary":
            sc = conn.space_center
            target = sc.target_body
            if target is None or sc.target_vessel is not None:
                return "Choose a planet as target first"
            operation = planner.operation_interplanetary_transfer
            asap = str(value.get("when") or "") == "asap"
            operation.wait_for_phase_angle = not asap
            what = f"transfer to {target.name} " + ("as soon as possible" if asap else "at the next transfer window")
        elif op in ("Hohmann", "Match planes", "Fine-tune", "Match velocities"):
            sc = conn.space_center
            target = sc.target_vessel or sc.target_body
            if target is None:
                return "Set a target first (tap the target line)"
            name = target.name
            when = str(value.get("when") or "")
            try:
                lead = max(0.0, float(value.get("lead") or 0))
            except (TypeError, ValueError):
                lead = 0.0

            def burn_at(operation, choices, default):
                """Set MechJeb's "schedule the burn" choice; returns the words for the answer."""
                ref, words = choices.get(when, choices[default])
                operation.time_selector.time_reference = getattr(mj.TimeReference, ref)
                if ref == "x_from_now":
                    operation.time_selector.lead_time = lead
                    words = f"in {lead / 60:g} min"
                return words
            if op == "Hohmann":
                operation = planner.operation_transfer
                try:                                     # with the capture burn, unless asked for the transfer only
                    operation.coplanar = False             # (guided rendezvous: fine-tune + match speed replace it)
                    operation.rendezvous = True            # meet the target (MechJeb 2.15), not only reach its orbit
                    # a moon / planet: no capture in the transfer (MechJeb 2.15 warns "Insertion burn to a celestial
                    # with an SOI is not supported"); the tablet sets the periapsis there, Circularize captures (2026-11-26)
                    vessel_target = sc.target_vessel is not None
                    operation.capture = vessel_target
                    operation.plan_capture = vessel_target and not value.get("intercept_only")
                except Exception as exc:
                    if not is_rpc_error(exc):
                        raise
                where = burn_at(operation, {"optimum": ("computed", "at the optimum time"), "pe": ("periapsis", "at the next periapsis"),
                                            "ap": ("apoapsis", "at the next apoapsis"), "fixed": ("x_from_now", "")}, "optimum")
                what = f"Hohmann transfer to {name} {where}"
            elif op == "Match planes":
                operation = planner.operation_plane
                where = burn_at(operation, {"nearest": ("rel_nearest_ad", "at the next AN/DN"), "highest": ("rel_highest_ad", "at the cheapest node"),
                                            "an": ("rel_ascending", "at the AN"), "dn": ("rel_descending", "at the DN")}, "nearest")
                what = f"match planes with {name} {where}"
            elif op == "Fine-tune":
                operation = planner.operation_course_correction
                dist = value.get("dist")
                if isinstance(dist, (int, float)) and dist >= 0:
                    if sc.target_vessel is None:                                   # target is a moon / planet
                        operation.final_periapsis_altitude = float(dist)      # periapsis height at the moon / planet, m
                        what = f"fine-tune: periapsis {dist / 1000:g} km at {name}"
                    else:
                        operation.intercept_distance = float(dist)              # closest approach to the vessel, m
                        what = f"fine-tune: pass {dist:g} m from {name}"
                else:
                    what = f"fine-tune closest approach to {name}"
            else:
                operation = planner.operation_kill_rel_vel
                where = burn_at(operation, {"closest": ("closest_approach", "at closest approach"), "fixed": ("x_from_now", "")}, "closest")
                what = f"match velocities with {name} {where}"
        else:
            raise ValueError(op)
        try:
            made = operation.make_nodes()
        except Exception as exc:
            text = str(exc)
            if not is_rpc_error(exc) or "alglib" not in text.lower():
                raise
            # MechJeb's transfer solver gave up (seen with Hohmann at a fixed time: "alglib+alglibexception").
            # Try once more without the capture burn, which is an easier problem for the solver.
            if op == "Hohmann" and when != "optimum":
                try:
                    operation.plan_capture = False
                    operation.make_nodes()
                    return f"MechJeb node created: {what}, intercept only (no capture burn: the solver could not fit one)"
                except Exception as exc2:
                    if not is_rpc_error(exc2) or "alglib" not in str(exc2).lower():
                        raise
                finally:
                    try:
                        operation.plan_capture = True
                    except Exception:
                        pass
                return ("MechJeb could not find a transfer leaving at that time (its solver gave up). "
                        "Use Optimum time, which waits for the right moment")
            return "MechJeb could not plan it: its solver gave up. Try another time or operation"
        problem = operation.error_message
        if problem and not made:
            return f"MechJeb could not plan it: {problem}"
        if problem:                                   # nodes made anyway, but MechJeb warns (e.g. an extreme course correction)
            return f"Node created, but MechJeb warns: {problem}"
        count = len(made) if made is not None else 1
        if op in ("Hohmann", "Interplanetary") and made and value.get("pe") is not None and conn.space_center.target_vessel is None:
            what += ", " + tune_encounter_pe(made[0], conn.space_center.target_body, float(value["pe"]))
        elif op == "Fine-tune" and made and conn.space_center.target_vessel is None and isinstance(value.get("dist"), (int, float)):
            # MechJeb's course correction to a moon / planet only estimates the periapsis: with a low one (e.g. 45 km
            # at the Mun) it can end on an impact course (2026-11-21). Check the node and nudge it to the asked
            # periapsis: prograde first, then radial, then normal if that cannot reach it.
            body = conn.space_center.target_body
            try:
                nxt = made[0].orbit.next_orbit
                mj_pe = f"{nxt.periapsis_altitude / 1000:.0f} km" if nxt is not None and nxt.body.name == body.name else "no encounter"
            except Exception:
                mj_pe = "?"
            for axis in ("prograde", "radial", "normal"):
                result = tune_encounter_pe(made[0], body, float(value["dist"]), axis)
                if not result.startswith("could not"):
                    break
            log(f"Fine-tune at {body.name}: MechJeb's node gave periapsis {mj_pe}; tablet: {result}")
            what += ", " + result
        return f"MechJeb node{'s' if count > 1 else ''} created: {what}" + (f" ({count} burns)" if count > 1 else "")


def tune_encounter_pe(node, body, want_alt, axis="prograde"):
    """Nudge a transfer node's prograde (or `axis`: "radial" / "normal") delta-v so the ship's periapsis at `body` (moon / planet) after the burn is
    `want_alt` metres. MechJeb's Hohmann only aims at the body; this makes the same single burn give the wanted
    periapsis. Works on a signed periapsis radius (negative = passing the other way round), so it can cross an impact
    course smoothly, and keeps the side MechJeb chose. Returns words for the answer; puts the node back if it fails."""
    name, radius = body.name, body.equatorial_radius

    def signed():
        try:
            nxt = node.orbit.next_orbit
            if nxt is None or nxt.body.name != name:
                return None
            r = nxt.periapsis
            return r if nxt.inclination < math.pi / 2 else -r
        except Exception:
            return None

    base = getattr(node, axis)
    s0 = signed()
    if s0 is None:
        return "no encounter with " + name + " to adjust"
    side = 1.0 if s0 >= 0 else -1.0
    goal = side * (radius + want_alt)
    x0, f0 = base, s0 - goal
    if abs(f0) < 500:
        return f"periapsis at {name} already {want_alt / 1000:g} km"
    x1 = base + 0.5                                             # second point for the secant
    best = (abs(f0), x0)
    for _ in range(30):
        setattr(node, axis, x1)
        time.sleep(0.05)                                        # let KSP recompute the patches
        s1 = signed()
        if s1 is None:                                          # stepped off the encounter: come halfway back
            x1 = (x0 + x1) / 2
            continue
        f1 = s1 - goal
        if abs(f1) < best[0]:
            best = (abs(f1), x1)
        if abs(f1) < 500:                                       # within 0.5 km
            break
        step = -f1 * (x1 - x0) / (f1 - f0) if f1 != f0 else 0.1
        step = max(-20.0, min(20.0, step))
        x0, f0, x1 = x1, f1, x1 + step
    if best[0] > max(5000.0, 0.05 * (radius + want_alt)):       # could not get close: put MechJeb's node back
        setattr(node, axis, base)
        return f"could not adjust it to a {want_alt / 1000:g} km periapsis at {name} (left as MechJeb planned)"
    setattr(node, axis, best[1])
    time.sleep(0.05)
    s = signed()
    got = (abs(s) - radius) / 1000 if s is not None else want_alt / 1000
    return f"adjusted to a {got:.0f} km periapsis at {name} ({best[1] - base:+.1f} m/s" + ("" if axis == "prograde" else " " + axis) + ")"


def is_rpc_error(exc):
    """True when KSP answered with a refusal, false when the connection itself is gone."""
    if isinstance(exc, (ConnectionError, OSError, EOFError)):
        return False
    errors = sys.modules.get("krpc.error")         # kRPC 0.8 client: its own ConnectionError when the link is lost
    lost = getattr(errors, "ConnectionError", None)
    return not (lost is not None and isinstance(exc, lost))


def active_vessel_or_none(sc):
    """The ship being flown, or None outside the flight scene (KSP refuses the call there, or answers None)."""
    try:
        return sc.active_vessel
    except Exception as exc:
        if is_rpc_error(exc) and "scene" in str(exc).lower():
            return None
        raise


def run(krpc, hub, commander, say):
    """One KSP session: returns only by raising (KSP gone, Ctrl+C)."""
    conn = krpc.connect(name="Flight Tablet")
    slow = Slow(krpc)
    commander.slow = slow
    slow.commander = commander
    slow.start()
    try:
        sc = conn.space_center
        context, frame, streams = None, None, []
        failures = 0
        say("Connected to KSP.")
        while True:
            started = time.monotonic()
            try:
                vessel = active_vessel_or_none(sc)
                if vessel is None:              # Space Center, VAB, Tracking Station...: wait quietly, keep the link
                    if context != "no ship":
                        for stream in streams:
                            try:
                                stream.remove()
                            except Exception:
                                pass
                        streams = []
                        context = "no ship"
                        say("Not in flight: waiting for a ship")
                    hub.publish({"ok": False, "reason": "Not in flight"})
                    failures = 0
                    time.sleep(1.0)
                    continue
                key = (vessel, vessel.orbit.body)
                if key != context:              # new vessel, new sphere of influence, or reverted flight
                    for stream in streams:
                        try:
                            stream.remove()
                        except Exception:
                            pass
                    streams = []
                    frame, streams = make_reader(conn, vessel, slow)
                    context = key
                    say(f"Sending telemetry for: {vessel.name}")
                hub.publish(frame())
                took = time.monotonic() - started
                if took > 1.0:                  # the tablet calls it "Connection lost" after 3 s without a frame
                    log(f"Telemetry: one frame took {took:.1f} s to read from KSP")
                failures = 0
            except Exception as exc:
                if not is_rpc_error(exc):
                    raise
                # KSP refused a read: usually the scene is loading (Revert flight, quickload, vessel switch).
                # Rebuild the readers on the next pass; give up on this connection after ~10 s of failures.
                failures += 1
                context = None
                if failures == 1:
                    log(f"Telemetry interrupted ({first_line(exc)}), retrying", exc=True)
                    hub.publish({"ok": False, "reason": "Loading"})
                if failures > 50:
                    raise
            time.sleep(UPDATE_S)
    finally:
        slow.stop.set()
        slow.wake.set()
        try:
            conn.close()
        except Exception:
            pass


def bridge(krpc, hub, commander):
    last = [None]

    def say(message):                  # print each status once, not every retry
        if message != last[0]:
            log(message)
            last[0] = message

    while True:
        try:
            run(krpc, hub, commander, say)
        except Exception as exc:       # KSP closed, no vessel, server not started...
            detail = first_line(exc)
            reason = "Not in flight" if "vessel" in detail.lower() else "Waiting for KSP"
            hub.publish({"ok": False, "reason": reason})
            if f"{reason} ({detail})" != last[0]:
                log(f"Session ended: {detail}", exc=True, echo=False)
            say(f"{reason} ({detail})")
        time.sleep(RETRY_S)


def demo_dock(t):
    """Fake Docking tab values: a 60 s approach from 40 m that lines up on the way in, then docked for 6 s."""
    t %= 66.0
    if t >= 60:
        return {"ut": t, "has_port": True, "ctrl": True, "my_state": "docked", "my_port": "Clamp-O-Tron Docking Port",
                "target": None}
    k = math.exp(-t / 14)
    along = 40.0 * (1 - t / 60)
    ox, oy = 3.2 * k * math.cos(t * 0.3), -2.1 * k * math.cos(t * 0.23 + 1)
    return {"ut": t, "has_port": True, "ctrl": True, "my_state": "ready", "my_port": "Clamp-O-Tron Docking Port",
            "target": "Kerbin Station", "t_port": "Clamp-O-Tron Docking Port 'Front'", "t_state": "ready",
            "dist": math.sqrt(along * along + ox * ox + oy * oy), "along": along, "ox": ox, "oy": oy,
            "dox": -0.3 * 3.2 * k * math.sin(t * 0.3), "doy": 0.23 * 2.1 * k * math.sin(t * 0.23 + 1), "closing": 40.0 / 60,
            "ang": 8.0 * k, "ax": 0.6, "ay": 0.8}


def demo(hub):
    """Fake telemetry: an 84.5 x 141.2 km orbit around Kerbin, inclined 28.4 degrees, 25x speed."""
    radius, gm = 600000.0, 3.5316e12
    r_pe, r_ap = radius + 84500, radius + 141200
    a, e = (r_ap + r_pe) / 2, (r_ap - r_pe) / (r_ap + r_pe)
    n = math.sqrt(gm / a ** 3)
    period, rot = 2 * math.pi / n, 2 * math.pi / 21549.425
    inc, argpe, lan = math.radians(28.4), math.radians(40), math.radians(-120)
    print("Demo mode: sending fake telemetry (no KSP needed).")
    start = time.monotonic()
    while True:
        t = (time.monotonic() - start) * 25 + period * 0.15
        mean = (n * t) % (2 * math.pi)
        ecc = mean
        for _ in range(8):
            ecc -= (ecc - e * math.sin(ecc) - mean) / (1 - e * math.cos(ecc))
        nu = 2 * math.atan2(math.sqrt(1 + e) * math.sin(ecc / 2), math.sqrt(1 - e) * math.cos(ecc / 2))
        r = a * (1 - e * math.cos(ecc))
        u = argpe + nu
        lat = math.degrees(math.asin(math.sin(inc) * math.sin(u)))
        lon = math.degrees(math.atan2(math.cos(inc) * math.sin(u), math.cos(u)) + lan - rot * t)
        lon = (lon + 180) % 360 - 180
        hub.publish({
            "ok": True, "demo": True, "vessel": "Demo craft", "situation": "orbiting", "met": t,
            "body": {"name": "Kerbin", "radius": radius, "gm": gm, "atm": 70000, "rot_period": 21549.425,
                     "fly_high": 18000, "space_high": 250000},
            "orbit": {"ap": r_ap - radius, "pe": r_pe - radius, "tap": ((math.pi - mean) % (2 * math.pi)) / n,
                      "tpe": (2 * math.pi - mean) / n, "a": a, "e": e, "inc": inc, "argpe": argpe, "lan": lan,
                      "nu": nu % (2 * math.pi), "M": mean, "period": period, "r": r,
                      "speed": math.sqrt(gm * (2 / r - 1 / a))},
            "flight": {"lat": lat, "lon": lon, "alt": r - radius, "biome": "Northern Ice Shelf", "heading": 90},
            "slow": {"subsolar": {"lat": 0.0, "lon": (100 - math.degrees(rot * t)) % 360 - 180},
                     "science": {"total": 6, "full": 2, "ready": 3, "new": 2, "here": 14.5, "crew": 1},
                     "waypoints": [{"name": "Site Alpha", "lat": 12.0, "lon": -40.0}, {"name": "Site Bravo", "lat": -20.0, "lon": 60.0}],
                     "dock": demo_dock(time.monotonic() - start)},
        })
        time.sleep(UPDATE_S)


# ---------------------------------------------------------------- main

def stop_with(message):
    """End with a message. The exe's window would close at once, so it waits for Enter first."""
    print(message)
    if FROZEN:
        try:
            input("Press Enter to close this window.")
        except (EOFError, KeyboardInterrupt):
            pass
    sys.exit(1)


def main():
    global PORT
    is_demo = "--demo" in sys.argv
    if "--port" in sys.argv:
        try:
            PORT = int(sys.argv[sys.argv.index("--port") + 1])
        except (IndexError, ValueError):
            stop_with("--port needs a number, like:  --port 8090")
    if not os.path.exists(PAGE):
        stop_with(f"flight_tablet.html is missing: it must be in the same folder ({HERE}).")
    krpc = None
    if not is_demo:
        import krpc    # pip install krpc  (imported here so --demo works without it)
    hub = Hub()
    maps = Maps(krpc)
    commander = Commander(krpc)
    ThreadingHTTPServer.daemon_threads = True
    try:
        server = ThreadingHTTPServer(("0.0.0.0", PORT), make_handler(hub, maps, commander))
    except OSError as exc:
        stop_with(f"Could not start the web server on port {PORT} ({exc}). "
                  "Is the tablet server already running? Otherwise start it with another port, like:  --port 8090")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log(f"Server started (version {VERSION}{', exe' if FROZEN else ''}).", echo=False)
    print(f"KSP flight tablet {VERSION} is running.")
    print(f"  On the tablet (same Wi-Fi), open in Chrome:   http://{lan_address()}:{PORT}")
    print(f"  On this PC:                                   http://localhost:{PORT}")
    print("  If Windows asks about the firewall, allow access on Private networks.")
    print("  Ctrl+C stops it.")
    try:
        if is_demo:
            demo(hub)
        else:
            bridge(krpc, hub, commander)
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()


if __name__ == "__main__":
    if FROZEN:
        try:
            main()
        except SystemExit:
            raise
        except Exception:                    # the exe's window would vanish: show what went wrong first
            log("The server stopped with an error.", exc=True)
            stop_with("The tablet server stopped with an error (details in PluginData\\tablet_log.txt).")
    else:
        main()
