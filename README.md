# KSP Flight Tablet

A second screen for **Kerbal Space Program 1** on a tablet. A small program on your PC reads the game through
kRPC and shows one page per flight stage in the tablet's web browser, with big numbers, live diagrams and
large buttons:

| Page | What it is for |
|---|---|
| **Launch** | Ascent with MechJeb: target orbit, launch timed for a rendezvous, warps on the pad and during the coast |
| **Orbit** | Orbit diagram, apoapsis / periapsis / inclination, circularize, warp to apsis or AN / DN |
| **Map** | Ground track over a biome map, science here, review / send / discard science, waypoints |
| **Maneuver** | Targets, MechJeb maneuver planner (transfers, return home, interplanetary), execute nodes |
| **Rendezvous** | Guided rendezvous in steps (match planes, transfer, fine-tune, arrive), closest approach |
| **Docking** | View out of your docking port, choose ports, MechJeb docking autopilot |
| **Reentry** | Guided reentry, predicted landing spot with drag, arm chutes |
| **Landing** | Choose a flat spot, deorbit node, MechJeb landing, slope / fuel / legs checks |
| **Controls** | SAS modes, lights, gear, panels, antennas, time warp, map view, quicksave / quickload |

It was designed for a large tablet in landscape (Galaxy Tab A9, Chrome), but any tablet or PC browser works.
Staging, abort, RCS / SAS on-off and time warp are left to the keyboard (or your own button box) on the
flight pages.

## What you need

- **Windows** PC with **KSP 1.12** (made with 1.12.5).
- **kRPC 0.8** and **MechJeb2 2.15.4** in the game (CKAN installs both for you).
- A tablet (or phone, or another PC) on the **same Wi-Fi / home network** as the game PC.
- No Python needed: the tablet server is one program, `KSPFlightTablet.exe`.

## Install

**With CKAN (easiest):** search for *KSP Flight Tablet* and install it. CKAN adds kRPC and MechJeb2 too.

**By hand:** download `KSPFlightTablet-x.y.z.zip` from the
[Releases page](https://github.com/Vespertulo/KSPFlightTablet/releases) and unzip it into your KSP folder, so you
get `GameData\KSPFlightTablet\KSPFlightTablet.exe`. Install [kRPC 0.8](https://github.com/krpc/krpc/releases) and
[MechJeb2](https://github.com/MuMech/MechJeb2/releases) the same way.

## First flight

1. **Start KSP** and load a flight. In the **kRPC** window (toolbar button) press **Start server**. Under
   *Advanced settings* you can turn on *Auto-start server* and *Auto-accept new clients* so this is automatic.
2. **Start the tablet server**: open your KSP folder, then `GameData\KSPFlightTablet`, and double-click
   `KSPFlightTablet.exe`. (Tip: right-click it, *Send to > Desktop (create shortcut)*.) A window opens and prints
   an address like `http://192.168.1.20:8080`. Keep that window open while you play.
3. **First time only, Windows asks two questions:**
   - *"Windows protected your PC"* (SmartScreen): click **More info**, then **Run anyway**. This appears because
     the program is new and not signed with a paid certificate, not because something was found in it. The
     source code is in this repository and every release is built from it.
   - *Windows Firewall*: allow access on **Private networks** (so the tablet can reach the PC). Your home
     network must be set to *Private* in Windows' network settings.
   - kRPC may also ask in the game to accept the new client "Flight Tablet": accept it.
4. **On the tablet**, open Chrome at the address the window printed and tap **Full screen**. Turn the tablet to
   landscape. Then tap the page you need.

The server can be started before or after KSP, and it keeps running when you go back to the space center or
close the game.

## Good to know

- **Anyone on your home network** who opens the address can press the buttons. Use it on a home network you
  trust, and do not open port 8080 on your router.
- **Planning only** switch (top bar): makes that browser a planner. It can choose targets, nodes and landing
  spots, but most flying buttons are refused. Tap it twice to go back to full control.
- **Buttons that undo things** (such as Quickload, or shutting the engines down) need a second tap.
- **MechJeb** buttons need MechJeb available on the ship, and MechJeb 2.15.4 with kRPC 0.8. Without it they say so.
- **Biome maps**: the first time you orbit a body, the server samples its biomes (a minute or two) and keeps the map.
- **Another port**: if something else uses 8080, start it with `KSPFlightTablet.exe --port 8090` (make a shortcut
  and add `--port 8090` after the path in its *Target* box).
- **Try it without the game**: `KSPFlightTablet.exe --demo` shows a fake Kerbin orbit (buttons do nothing).
- **Files it writes** go to `GameData\KSPFlightTablet\PluginData`: `tablet_log.txt` (every button press with its
  answer, and errors: attach it when you report a problem), `tablet_maps\` and `tablet_mission.json` (choices
  kept for the current flight, such as the landing spot).

## Problems

- **Tablet says "Connection lost"**: is the server window still open? Are both on the same network? Try the
  address on the PC itself (`http://localhost:8080`). If the PC works and the tablet does not, it is the Windows
  firewall or the network being *Public*.
- **"Waiting for KSP"**: start the kRPC server in the game (step 1) and accept the client.
- **The window closes at once / shows an error**: read the message, and look in `PluginData\tablet_log.txt`.
- **Antivirus removes the .exe**: some antivirus programs distrust small unsigned programs. Restore it and add an
  exception, or run from source (below).

Report problems on the [Issues page](https://github.com/Vespertulo/KSPFlightTablet/issues), with your
`tablet_log.txt`.

## Uninstall

Remove it in CKAN (or delete `GameData\KSPFlightTablet`). CKAN leaves the `PluginData` folder (your log and maps):
delete it by hand if you like.

## Run from source / build it yourself

- Run: install Python 3.10+, `pip install krpc==0.8.0`, then `python ksp_flight_tablet.py` (or `run_tablet.bat`;
  `run_tablet_demo.bat` for the demo). Run from source, it keeps its files next to the script.
- Build the release zip: `build_release.bat` (makes its own Python environment in `.build\`, builds the .exe with
  PyInstaller and writes `release\KSPFlightTablet-<version>.zip`). The version is `VERSION` at the top of
  `ksp_flight_tablet.py`.
- `ksp_flight_tablet.py` is the web server + kRPC bridge, `flight_tablet.html` the page (one file, no libraries).
  `check_tablet.bat` checks both (and loads the page on a demo copy on port 8099). `mechjeb_check.bat` checks the
  MechJeb link step by step.

## License

MIT (see `LICENSE`). The .exe also contains Python, the kRPC Python client (LGPL-3.0) and protobuf (BSD-3-Clause):
see `THIRD-PARTY-NOTICES.txt` in the release. kRPC and MechJeb2 are separate mods by their own authors.
