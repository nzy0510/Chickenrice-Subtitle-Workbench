"""Windows AMD runtime checks shared by setup and the inference process."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess


BIN = Path("_internal/_rocm_sdk_libraries_custom/bin")
BUNDLED = {"gfx110x_all": ("gfx1100", "gfx1101", "gfx1102"), "gfx120x_all": ("gfx1200", "gfx1201")}
ORIGINAL_DLL = "53dee2f4daa68b02724d2fda1697e0e347ba71dfa16a30185f3d2827f988bb98"
RESOURCES = json.loads((Path(__file__).resolve().parents[1] / "scripts/resources.json").read_text(encoding="utf-8"))
PACKAGES = {arch: (name, spec) for name, spec in RESOURCES["rocblas_packages"].items()
            for arch in spec["arches"]}


def gpu_arch(engine):
    """Prefer HIP device 0, the one used by the packaged CLI. CIM is a fallback."""
    if os.name != "nt":
        return None
    hip = engine / "_internal/_rocm_sdk_core/bin/hipInfo.exe"
    if hip.is_file():
        try:
            info = subprocess.check_output([str(hip)], cwd=hip.parent, timeout=12,
                                           creationflags=subprocess.CREATE_NO_WINDOW, stderr=subprocess.DEVNULL)
            match = re.search(rb"gcnArchName:\s*(gfx[0-9a-f]+)\b", info)
            if match:
                return match[1].decode()
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        names = subprocess.check_output([
            "powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
            "Get-CimInstance Win32_VideoController -ErrorAction Stop | Select-Object -ExpandProperty Name",
        ], timeout=8, creationflags=subprocess.CREATE_NO_WINDOW, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    cards = re.findall(rb"\bRX\s*(\d{4})([MS]?)", names.upper())
    arches = set()
    for model, suffix in cards:
        number = int(model)
        if number in (5600, 5700):
            arch = "gfx1010"
        elif number in (5300, 5500):
            arch = "gfx1012"
        elif number in (6300, 6400, 6450, 6500, 6550):
            arch = "gfx1034"
        elif number in (6600, 6650) or (number in (6700, 6800) and suffix == b"S"):
            arch = "gfx1032"
        elif number in (6700, 6750, 6850) or (number == 6800 and suffix == b"M"):
            arch = "gfx1031"
        elif number in (6800, 6900, 6950):
            arch = "gfx1030"
        else:
            return None
        arches.add(arch)
    return next(iter(arches)) if len(arches) == 1 else None


def has_library(directory, arch):
    catalogs = (f"TensileLibrary_lazy_{arch}.dat", f"TensileLibrary_{arch}.dat", "TensileLibrary.dat")
    return any((directory / name).is_file() and (directory / name).stat().st_size for name in catalogs) and any(
        p.is_file() and p.stat().st_size and p.suffix.lower() in {".co", ".hsaco"}
        for p in directory.glob(f"*{arch}*"))


def dll_digest(engine):
    dll = engine / BIN / "rocblas.dll"
    return hashlib.sha256(dll.read_bytes()).hexdigest() if dll.is_file() else None


def library_digest(directory):
    digest = hashlib.sha256()
    for item in sorted(directory.iterdir(), key=lambda path: path.name):
        if not item.is_file():
            return None
        digest.update(item.name.encode() + b"\0" + hashlib.sha256(item.read_bytes()).digest())
    return digest.hexdigest()


def library_path(engine, arch):
    return engine / "rocblas-7.1.1" / PACKAGES[arch][1]["arches"][0]


def verified_library(engine, arch):
    directory = library_path(engine, arch)
    spec = PACKAGES[arch][1]
    return (directory.is_dir() and dll_digest(engine) == spec["dll_sha256"]
            and library_digest(directory) == spec["library_sha256"])
