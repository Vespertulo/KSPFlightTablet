# KSP Flight Tablet

**A second screen for Kerbal Space Program 1.** Put a tablet next to your keyboard and fly with big live numbers,
clear diagrams and large buttons: one page for each stage of a mission, from launch to landing.

**[⬇ Download the latest release](https://github.com/Vespertulo/KSPFlightTablet/releases/latest)** ·
**Install with CKAN:** search for *KSP Flight Tablet* (listing waiting for CKAN's approval) ·
**[Player guide](docs/GUIDE.md)**

| | |
|---|---|
| ![Launch page](docs/screenshots/launch.png) **Launch**: MechJeb ascent, launch timed for a rendezvous | ![Orbit page](docs/screenshots/orbit.png) **Orbit**: orbit diagram, circularize, warp to apsis or AN / DN |
| ![Map page](docs/screenshots/map.png) **Map**: ground track over the biome map, science, waypoints | ![Docking page](docs/screenshots/docking.png) **Docking**: view out of your docking port, MechJeb docking |
| ![Landing page](docs/screenshots/landing.png) **Landing**: choose a flat spot, deorbit node, MechJeb landing | ![Controls page](docs/screenshots/controls.png) **Controls**: SAS modes, systems, time warp, quicksave |

Also: **Maneuver** (targets, transfers, return home, executing nodes), **Rendezvous** (a guided rendezvous in
steps) and **Reentry** (a guided reentry with the predicted landing spot). *Screenshots are from the demo mode.*

## Quick start

You need a Windows PC with KSP 1.12, and a tablet (or phone, or another PC) on the same home Wi-Fi.

1. **Install** with CKAN, which also adds kRPC 0.8 and MechJeb2. Or unzip the release into your KSP folder and
   install [kRPC 0.8](https://github.com/krpc/krpc/releases) and [MechJeb2](https://github.com/MuMech/MechJeb2/releases) yourself.
2. **In the game**, load a flight, open the **kRPC** window and press **Start server**.
3. **On the PC**, run `GameData\KSPFlightTablet\KSPFlightTablet.exe`. The first time, Windows shows
   *"Windows protected your PC"*: click **More info**, then **Run anyway** (the program is new and unsigned; the
   source is right here). Allow the firewall on **Private networks**.
4. **On the tablet**, open the address the window shows (like `http://192.168.1.20:8080`) in Chrome and tap
   **Full screen**.

More help (settings, problems, uninstalling, building from source): **[player guide](docs/GUIDE.md)**.

## How far it has been tested

- **Flown many times:** Launch, Orbit, Maneuver, Rendezvous and Docking. The whole trip from the pad to docked at a
  station has been flown with the tablet several times.
- **Working, still being polished:** Map, and Landing (it has landed on the Mun with MechJeb).
- **New, fewer flights so far:** Reentry and Controls.

Made and tested with KSP 1.12.5, kRPC 0.8.0 and MechJeb2 2.15.4 on Windows, with a Galaxy Tab A9 in Chrome.
Found a problem? Open an [issue](https://github.com/Vespertulo/KSPFlightTablet/issues) and attach
`GameData\KSPFlightTablet\PluginData\tablet_log.txt`.

## License

MIT (see [LICENSE](LICENSE)). The .exe also contains Python, the kRPC Python client (LGPL-3.0) and protobuf
(BSD-3-Clause): see `THIRD-PARTY-NOTICES.txt` in the release. kRPC and MechJeb2 are separate mods by their own
authors.
