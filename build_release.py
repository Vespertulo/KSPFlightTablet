"""Build the KSP Flight Tablet release: KSPFlightTablet.exe and release\\KSPFlightTablet-<version>.zip.

Run it with build_release.bat (or: python build_release.py). It needs Python 3.10+ and internet the first time.
It makes its own Python environment in the temp folder (so nothing is installed into your own Python), installs
the pinned kRPC client, protobuf and PyInstaller there, builds the one-file .exe and puts together the CKAN layout:

    release\\KSPFlightTablet-<version>.zip
        GameData\\KSPFlightTablet\\KSPFlightTablet.exe
        GameData\\KSPFlightTablet\\flight_tablet.html
        GameData\\KSPFlightTablet\\KSPFlightTablet.version     (KSP-AVC file: CKAN reads the KSP versions from it)
        GameData\\KSPFlightTablet\\LICENSE.txt, README.md, GUIDE.md, THIRD-PARTY-NOTICES.txt

The version comes from VERSION at the top of ksp_flight_tablet.py.
"""
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile

REPO = "Vespertulo/KSPFlightTablet"      # GitHub owner/name (download links in the .version file)
FOLDER = "KSPFlightTablet"               # folder name in GameData, and the .exe name
KSP_VERSION = (1, 12, 5)                 # made with
KSP_MIN, KSP_MAX = (1, 12, 0), (1, 12, 99)
PINS = ["krpc==0.8.0", "protobuf==7.36.2", "pyinstaller==6.22.3"]

HERE = os.path.dirname(os.path.abspath(__file__))
WORK = os.path.join(tempfile.gettempdir(), "KSPFlightTablet-build")
VENV = os.path.join(WORK, "venv")
PY = os.path.join(VENV, "Scripts", "python.exe")
OUT = os.path.join(HERE, "release")


def run(*args):
    print(">", " ".join(args))
    subprocess.run(args, check=True)


def version():
    text = open(os.path.join(HERE, "ksp_flight_tablet.py"), encoding="utf-8").read()
    match = re.search(r'^VERSION = "(\d+)\.(\d+)\.(\d+)"', text, re.M)
    if not match:
        sys.exit("VERSION = \"x.y.z\" not found at the top of ksp_flight_tablet.py")
    return tuple(int(n) for n in match.groups())


def avc_file(ver):
    def v(t):
        return {"MAJOR": t[0], "MINOR": t[1], "PATCH": t[2]}
    return {
        "NAME": "KSP Flight Tablet",
        "URL": f"https://raw.githubusercontent.com/{REPO}/main/{FOLDER}.version",
        "DOWNLOAD": f"https://github.com/{REPO}/releases",
        "GITHUB": {"USERNAME": REPO.split("/")[0], "REPOSITORY": REPO.split("/")[1], "ALLOW_PRE_RELEASE": False},
        "VERSION": {**v(ver), "BUILD": 0},
        "KSP_VERSION": v(KSP_VERSION),
        "KSP_VERSION_MIN": v(KSP_MIN),
        "KSP_VERSION_MAX": v(KSP_MAX),
    }


def license_texts():
    """The licences of everything bundled into the .exe, read from the build environment itself."""
    site = os.path.join(VENV, "Lib", "site-packages")
    parts = []

    def add(title, note, files):
        texts = []
        for path in files:
            with open(path, encoding="utf-8", errors="replace") as handle:
                texts.append(handle.read().strip())
        parts.append("=" * 78 + f"\n{title}\n{note}\n" + "=" * 78 + "\n\n" + "\n\n".join(texts) + "\n")

    def dist_licenses(name):
        found = []
        for info in glob.glob(os.path.join(site, f"{name}-*.dist-info")):
            for pattern in ("LICENSE*", "COPYING*", os.path.join("licenses", "*"), os.path.join("licenses", "**", "*")):
                found += [p for p in glob.glob(os.path.join(info, pattern), recursive=True) if os.path.isfile(p)]
        return sorted(set(found))

    add("kRPC Python client (krpc 0.8.0)",
        "License: LGPL-3.0-or-later. Source: https://github.com/krpc/krpc (python client) and https://pypi.org/project/krpc/\n"
        "It is included unmodified. To use your own copy of it, run the tablet from source (python ksp_flight_tablet.py\n"
        f"with your krpc installed) or rebuild the .exe with build_release.py: https://github.com/{REPO}",
        dist_licenses("krpc"))
    add("protobuf", "License: BSD-3-Clause. Source: https://github.com/protocolbuffers/protobuf", dist_licenses("protobuf"))
    add("PyInstaller bootloader",
        "License: GPL-2.0-or-later with the PyInstaller bootloader exception (programs built with it may use any license).",
        [p for p in dist_licenses("pyinstaller") if os.path.basename(p).upper().startswith(("COPYING", "LICENSE"))])
    python_license = os.path.join(sys.base_prefix, "LICENSE.txt")
    add(f"Python {sys.version.split()[0]}", "License: Python Software Foundation License Version 2.",
        [python_license] if os.path.exists(python_license) else [])
    head = ("KSP Flight Tablet is MIT licensed (LICENSE.txt). KSPFlightTablet.exe also contains the following\n"
            "third-party software, under their own licenses:\n\n")
    return head + "\n".join(parts)


def main():
    ver = version()
    ver_s = ".".join(map(str, ver))
    print(f"Building KSP Flight Tablet {ver_s}")
    if not os.path.exists(PY):
        run(sys.executable, "-m", "venv", VENV)
    run(PY, "-m", "pip", "install", "--disable-pip-version-check", "-q", *PINS)

    dist = os.path.join(WORK, "dist")
    run(PY, "-m", "PyInstaller", "--noconfirm", "--clean", "--onefile", "--console",
        "--name", FOLDER, "--distpath", dist, "--workpath", os.path.join(WORK, "work"),
        "--specpath", WORK, "--collect-submodules", "krpc", "--exclude-module", "tkinter", "--exclude-module", "krpc.test",
        os.path.join(HERE, "ksp_flight_tablet.py"))

    stage = os.path.join(OUT, "GameData", FOLDER)
    shutil.rmtree(os.path.join(OUT, "GameData"), ignore_errors=True)
    os.makedirs(stage)
    shutil.copy2(os.path.join(dist, FOLDER + ".exe"), stage)
    shutil.copy2(os.path.join(HERE, "flight_tablet.html"), stage)
    shutil.copy2(os.path.join(HERE, "README.md"), stage)
    shutil.copy2(os.path.join(HERE, "docs", "GUIDE.md"), stage)
    shutil.copy2(os.path.join(HERE, "LICENSE"), os.path.join(stage, "LICENSE.txt"))
    with open(os.path.join(stage, FOLDER + ".version"), "w", encoding="utf-8") as handle:
        json.dump(avc_file(ver), handle, indent=2)
    with open(os.path.join(HERE, FOLDER + ".version"), "w", encoding="utf-8") as handle:   # repo copy (URL above)
        json.dump(avc_file(ver), handle, indent=2)
    with open(os.path.join(stage, "THIRD-PARTY-NOTICES.txt"), "w", encoding="utf-8") as handle:
        handle.write(license_texts())

    zip_path = os.path.join(OUT, f"{FOLDER}-{ver_s}.zip")
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as archive:
        for root, _, files in os.walk(stage):
            for name in sorted(files):
                full = os.path.join(root, name)
                archive.write(full, os.path.relpath(full, OUT))
    print()
    print(f"Done: {zip_path}  ({os.path.getsize(zip_path) / 1e6:.1f} MB)")
    print(f"Unzipped copy:  {stage}")


if __name__ == "__main__":
    main()
