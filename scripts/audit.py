from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess

from common import ANDROID, LOCK, ROOT, clang_target, elf_header, files_under, manifest, ndk_bin, run, write_json

from provenance import verify_provenance

PROBE = "android_native_deps_link_probe"
ARCHIVES = {
    "angle": ("libangle.a",),
    "skia": ("libskia.a", "libskshaper.a", "libskunicode_core.a", "libskunicode_icu.a"),
    "harfbuzz": ("libharfbuzz.a", "libharfbuzz-subset.a"),
    "icu": ("libicui18n.a", "libicuuc.a", "libicudata.a"),
}
ALLOWED_SHARED = {"libandroid.so", "libc.so", "libdl.so", "liblog.so", "libm.so", "libz.so"}


def check_bundle(package, component, abi):
    receipt = json.loads((package / "source-build.json").read_text())
    if (receipt["component"], receipt["abi"], receipt["api"], receipt["ndk_revision"]) != (
        component, abi, ANDROID["api"], ANDROID["ndk_revision"],
    ):
        raise ValueError(f"{package.name}: component, ABI, API or NDK does not match the lock")
    if receipt["source"] != LOCK["sources"][component]:
        raise ValueError(f"{package.name}: upstream source does not match the lock")
    sums = dict((name, checksum) for checksum, name in
                (line.split("  ", 1) for line in (package / "SHA256SUMS").read_text().splitlines()))
    actual = manifest(package, [path for path in files_under(package) if path.name != "SHA256SUMS"])
    if sums != actual:
        raise ValueError(f"{package.name}: content does not match SHA256SUMS")
    verify_provenance(package, component)
    return receipt


def page_alignment(program_headers, abi):
    page = 16384 if ANDROID["abis"][abi]["elf_class"] == "ELF64" else 4096
    loads = []
    relro = []
    for line in program_headers.splitlines():
        columns = line.split()
        if not columns or columns[0] not in {"LOAD", "GNU_RELRO"}:
            continue
        segment = {
            "file_offset": int(columns[1], 16),
            "virtual_address": int(columns[2], 16),
            "memory_size": int(columns[5], 16),
            "alignment": int(columns[-1], 16),
        }
        if columns[0] == "LOAD":
            loads.append(segment)
        else:
            segment["end_address"] = segment["virtual_address"] + segment["memory_size"]
            relro.append(segment)
    if not loads or any(
        load["alignment"] < page or (load["virtual_address"] - load["file_offset"]) % page
        for load in loads
    ):
        raise ValueError(f"{abi}: invalid PT_LOAD alignment for {page}-byte pages: {loads}")
    if not relro or any(not segment["memory_size"] or segment["end_address"] % page for segment in relro):
        ends = [hex(segment["end_address"]) for segment in relro]
        raise ValueError(f"{abi}: GNU_RELRO end addresses {ends} are not aligned to {page} bytes")
    return {"page_size": page, "pt_load": loads, "gnu_relro": relro,
            "load_segment_alignment": [load["alignment"] for load in loads]}


def link_and_check(abi, bundles, output, report):
    locations = {name: bundles / f"android-native-deps-{name}-{abi}" for name in ARCHIVES}
    report["components"] = {name: {"present": location.is_dir()} for name, location in locations.items()}
    missing = [name for name, status in report["components"].items() if not status["present"]]
    if missing:
        raise ValueError(f"Missing component packages for {abi}: {', '.join(missing)}")

    tools = ndk_bin(Path(os.environ["ANDROID_NDK_HOME"]).resolve())
    readelf = tools / "llvm-readelf"
    nm = tools / "llvm-nm"
    for name, location in locations.items():
        receipt = check_bundle(location, name, abi)
        artifacts = report["components"][name]
        artifacts["reproduction"] = receipt["reproduction"]
        artifacts["archives"] = {}
        for archive in ARCHIVES[name]:
            path = location / "lib" / archive
            artifacts["archives"][archive] = elf_header(readelf, path, abi)
            if name == "icu":
                continue
            symbols = run(nm, "--extern-only", "--defined-only", path, capture=True)
            if re.search(r" (?:[A-Z]) (?:u_getVersion(?:_\w+)?|ucnv_open(?:_\w+)?|_ZN\d+icu_?\w*|icudt\d+_dat)$",
                         symbols, re.M):
                raise ValueError(f"{path.name} also defines ICU symbols")

    # Relative paths make the response file reusable after unzipping the package directories.
    relative = {name: location.name for name, location in locations.items()}
    archives = [f"{relative[name]}/lib/{archive}" for name, names in ARCHIVES.items() for archive in names]
    includes = [f"-I{relative[name]}/include" for name in ARCHIVES if name != "skia"]
    includes.append(f"-I{relative['skia']}/include/skia")
    flags = [
        "-std=c++20", "-fPIC", "-fvisibility=hidden", "-shared", "-static-libstdc++", "-Wl,-z,defs",
        "-Wl,--exclude-libs,ALL", "-DSK_GANESH", "-DSK_GL", "-DSK_ASSUME_GL_ES=1",
        "-DU_STATIC_IMPLEMENTATION", *includes,
    ]
    page = 16384 if ANDROID["abis"][abi]["elf_class"] == "ELF64" else 4096
    flags += ["-Wl,-z,relro", f"-Wl,-z,max-page-size={page}", f"-Wl,-z,common-page-size={page}"]
    static_link = ["-Wl,--start-group", *archives, "-Wl,--end-group",
                   "-landroid", "-llog", "-ldl", "-lm", "-lz", "-latomic"]
    # The source file is separate from the response file to keep both relocatable.
    response = output / "link.rsp"
    response.write_text("\n".join(flags + static_link) + "\n")
    shutil.copy2(ROOT / "scripts/link-probe.cc", output)
    compiler = tools / f"{clang_target(abi)}-clang++"
    library = output / "libandroid_native_deps_probe.so"
    run(compiler, output / "link-probe.cc", f"@{response}", "-Wl,-Map," + str(output / "link.map"),
        "-o", library, cwd=bundles)

    report["elf"] = elf_header(readelf, library, abi)
    dumps = {}
    for name, opts in {"elf-header": ["-h"], "program-headers": ["-W", "-l"],
                       "dynamic": ["-d"], "elf-notes": ["-n"]}.items():
        dumps[name] = run(readelf, *opts, library, capture=True)
        (output / f"{name}.txt").write_text(dumps[name] + "\n")
    needed = re.findall(r"\(NEEDED\).*?\[(.*?)\]", dumps["dynamic"])
    report["needed"] = needed
    if set(needed) - ALLOWED_SHARED:
        raise ValueError(f"Unexpected shared libraries: {sorted(set(needed) - ALLOWED_SHARED)}")
    report.update(page_alignment(dumps["program-headers"], abi))

    exports = run(nm, "--dynamic", "--defined-only", library, capture=True)
    (output / "exports.txt").write_text(exports + "\n")
    if {line.split()[-1] for line in exports.splitlines() if line.strip()} != {PROBE}:
        raise ValueError("Expected only the link-probe entry point to be exported")
    symbols = run(nm, "--defined-only", "--demangle", library, capture=True)
    expected = ("eglGetDisplay", "glGetString", "hb_buffer_create", "hb_subset_input_create_or_fail",
                "u_getVersion_79", "unum_open_79", "icudt79_dat")
    for symbol in expected:
        if not re.search(rf" {re.escape(symbol)}$", symbols, re.M):
            raise ValueError(f"Link probe is missing {symbol}")
    report["resolved_symbols"] = list(expected)
    report["device_tested"] = False
    (output / "README.md").write_text(
        "Unzip the four component artifacts into directories named after the respective artifacts.\n"
        "From their shared parent directory, run this command with the audit directory beside them.\n\n"
        "    $ANDROID_NDK_HOME/toolchains/llvm/prebuilt/linux-x86_64/bin/"
        f"{clang_target(abi)}-clang++ audit/link-probe.cc @audit/link.rsp -o libprobe.so\n\n"
        "The ELF file and reports show the result of linking on the CI host.\n"
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("abi", choices=ANDROID["abis"])
    parser.add_argument("bundles", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / "sources.lock.json", output)
    report = {"abi": args.abi, "api": ANDROID["api"], "ndk_revision": ANDROID["ndk_revision"]}
    try:
        link_and_check(args.abi, args.bundles.resolve(), output, report)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        report.update(status="failed", error=str(error))
        raise
    else:
        report["status"] = "passed"
    finally:
        write_json(output / "link-audit.json", report)
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary:
            with Path(summary).open("a") as stream:
                stream.write(f"### {args.abi}\n\nLink audit {report.get('status', 'failed')}.\n")
                if "error" in report:
                    stream.write(f"\n{report['error']}\n")


if __name__ == "__main__":
    main()
