from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess

ROOT = Path(__file__).resolve().parent.parent
LOCK = json.loads((ROOT / "sources.lock.json").read_text())
ANDROID = LOCK["android"]
SDK_VERSION = LOCK["sdk_version"]
if not re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}", SDK_VERSION):
    raise ValueError("sdk_version in sources.lock.json must use MAJOR.MINOR.PATCH")
JOBS = str(min(4, os.cpu_count() or 1))


def run(*args, cwd=None, env=None, capture=False, input_text=None):
    command = [str(arg) for arg in args]
    print("+", shlex.join(command), flush=True)
    result = subprocess.run(command, cwd=cwd, env=env, text=True, check=True, input=input_text,
                            stdout=subprocess.PIPE if capture else None)
    return result.stdout.strip() if capture else None


def write_json(path, data):
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def files_under(path):
    return sorted(file for file in path.rglob("*") if file.is_file())


def manifest(root, paths):
    return {path.relative_to(root).as_posix(): sha256(path) for path in paths}


def checkout(destination, source):
    destination.mkdir(parents=True, exist_ok=False)
    run("git", "init", "-q", destination)
    run("git", "remote", "add", "origin", source["repository"], cwd=destination)
    run("git", "fetch", "--quiet", "--depth=1", "origin", source["revision"], cwd=destination)
    run("git", "checkout", "--quiet", "--detach", "FETCH_HEAD", cwd=destination)
    verify_source(destination, source)
    return destination


def verify_source(path, source):
    revision = run("git", "rev-parse", "HEAD", cwd=path, capture=True)
    if revision != source["revision"]:
        raise ValueError(f"{path}: expected {source['revision']}, got {revision}")
    for name, digest in source.get("files", {}).items():
        if sha256(path / name) != digest:
            raise ValueError(f"{path / name}: SHA-256 does not match sources.lock.json")


def ndk_bin(ndk):
    revision = (ndk / "source.properties").read_text()
    if not re.search(rf"^Pkg\.Revision\s*=\s*{re.escape(ANDROID['ndk_revision'])}\s*$", revision, re.M):
        raise ValueError(f"{ndk}: expected NDK {ANDROID['ndk_revision']}")
    return ndk / "toolchains/llvm/prebuilt/linux-x86_64/bin"


def clang_target(abi):
    return f"{ANDROID['abis'][abi]['clang_target']}{ANDROID['api']}"


def elf_header(tool, path, abi):
    headers = run(tool, "-h", path, capture=True)
    machines = re.findall(r"^\s*Machine:\s*(.+)$", headers, re.M)
    classes = re.findall(r"^\s*Class:\s*(.+)$", headers, re.M)
    expected = ANDROID["abis"][abi]
    if not machines or set(machines) != {expected["elf_machine"]}:
        raise ValueError(f"{path}: machines {sorted(set(machines))}, expected {expected['elf_machine']}")
    if len(classes) != len(machines) or set(classes) != {expected["elf_class"]}:
        raise ValueError(f"{path}: ELF classes {sorted(set(classes))}, expected {expected['elf_class']}")
    return {"machine": machines[0], "elf_class": classes[0], "objects": len(machines)}


def notices(source, destination):
    candidates = (
        source, source / "docs", source / "expat", source / "LICENSES",
    )
    for directory in candidates:
        if not directory.is_dir():
            continue
        for file in sorted(directory.iterdir()):
            if file.is_file() and file.name.upper().startswith(
                ("LICENSE", "LICENCE", "COPYING", "NOTICE", "FTL.TXT", "PATENTS")
            ):
                output = destination / file.relative_to(source)
                output.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(file, output)
