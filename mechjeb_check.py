"""Step-by-step check of the MechJeb link used by the flight tablet: kRPC 0.8's MechJeb service with MechJeb 2.15.4
(until 2026-11-26 it was the separate KRPC.MechJeb 0.7.1 add-on with MechJeb 2.14.3).

Run it with KSP in flight (any vessel with a MechJeb part or MechJeb unlocked) and the kRPC server started.
It only READS MechJeb settings, except one harmless write: it sets the ascent target altitude to the value it already has.
It reads every MechJeb member the tablet uses, so a FAIL line names the button that would not work.
Everything is printed and also saved to mechjeb_check_log.txt.
"""
import sys
import traceback

LOG = open("mechjeb_check_log.txt", "w", encoding="utf-8")


def out(text=""):
    print(text)
    LOG.write(text + "\n")
    LOG.flush()


def step(title, func):
    try:
        value = func()
        out(f"OK    {title}: {value!r}")
        return value
    except Exception as exc:
        out(f"FAIL  {title}: {type(exc).__name__}: {exc}")
        for line in traceback.format_exc().splitlines()[-6:]:
            out("        " + line)
        return None


def reads(name, obj, attrs):
    """Read each attribute of obj (None = skipped, the object itself failed)."""
    if obj is None:
        return
    for attr in attrs:
        step(f"{name}.{attr}", lambda a=attr: getattr(obj, a))


out(f"Python {sys.version.split()[0]}")
import krpc
out(f"krpc client {getattr(krpc, '__version__', '?')} (the tablet needs 0.8 or later)")
conn = step("connect to kRPC", lambda: krpc.connect(name="MechJeb check"))
if conn is None:
    sys.exit("Start KSP, enter a flight and start the kRPC server, then run this again.")
step("kRPC server version", lambda: conn.krpc.get_status().version)
services = step("services offered by the game", lambda: [s.name for s in conn.krpc.get_services().services])
if services is not None and "MechJeb" not in services:
    out("      -> The game does not offer a MechJeb service: kRPC is older than 0.8, or its MechJeb part did not load.")
step("game scene", lambda: conn.krpc.game_scene)
step("active vessel", lambda: conn.space_center.active_vessel.name)
mj = step("conn.mech_jeb", lambda: conn.mech_jeb)
if mj is not None:
    step("available (MechJeb installed)", lambda: mj.available)
    step("ready (this vessel has MechJeb)", lambda: mj.ready)
    ascent = step("ascent_guidance", lambda: mj.ascent_guidance)
    reads("ascent", ascent, ["enabled", "status", "ascent_type", "launch_mode", "launch_phase_angle",
                             "desired_inclination", "warp_count_down"])
    if ascent is not None:
        alt = step("ascent.desired_orbit_altitude", lambda: ascent.desired_orbit_altitude)
        if alt is not None:
            def rewrite():
                ascent.desired_orbit_altitude = alt
                return ascent.desired_orbit_altitude
            step("write desired_orbit_altitude (same value)", rewrite)
        settings = step("ascent.settings", lambda: ascent.settings)
        reads("settings", settings, ["autostage", "autowarp", "force_roll", "vertical_roll", "turn_roll",
                                     "limit_angle_of_attack", "max_angle_of_attack",
                                     "angle_of_attack_limit_fadeout_pressure", "corrective_steering",
                                     "autodeploy_solar_panels", "auto_deploy_antennas", "skip_circularization"])
    utilities = step("utilities", lambda: mj.utilities)
    if utilities is not None:
        reads("thrust", step("utilities.thrust", lambda: utilities.thrust),
              ["limit_acceleration", "max_acceleration", "limit_to_prevent_overheats", "limit_dynamic_pressure",
               "limit_throttle"])
        reads("staging", step("utilities.staging", lambda: utilities.staging),
              ["autostage_pre_delay", "autostage_post_delay", "autostage_limit", "hot_staging"])
    planner = step("maneuver_planner", lambda: mj.maneuver_planner)
    reads("planner", planner, ["executing_node", "autowarp", "lead_time"])
    if planner is not None:
        op = step("operation_circularize", lambda: planner.operation_circularize)
        if op is not None:
            step("circularize.time_selector.time_reference", lambda: op.time_selector.time_reference)
            step("circularize.error_message", lambda: op.error_message)
        reads("transfer", step("operation_transfer", lambda: planner.operation_transfer),
              ["capture", "plan_capture", "coplanar", "rendezvous"])
        reads("course correction", step("operation_course_correction", lambda: planner.operation_course_correction),
              ["intercept_distance", "final_periapsis_altitude"])
    step("TimeReference.apoapsis", lambda: mj.TimeReference.apoapsis)
    reads("rendezvous", step("rendezvous_autopilot", lambda: mj.rendezvous_autopilot),
          ["enabled", "desired_distance", "status"])
    reads("landing", step("landing_guidance", lambda: mj.landing_guidance),
          ["enabled", "touchdown_speed", "status", "deploy_gears", "deploy_chutes", "rcs_adjustment"])
    reads("docking", step("docking_autopilot", lambda: mj.docking_autopilot), ["enabled", "speed_limit", "status"])
conn.close()
out()
out("Done. Saved to mechjeb_check_log.txt")
