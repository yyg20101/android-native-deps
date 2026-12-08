from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shlex
import sys
import shutil
import subprocess

from common import (
    ANDROID, JOBS, LOCK, ROOT, checkout, clang_target, elf_header,
    files_under, manifest, ndk_bin, notices, run, sha256, verify_source, write_json,
)

from provenance import record_icu, record_ninja, verify_provenance

SKIA_DEPS = (
    "expat", "freetype", "libjpeg-turbo", "libpng", "libwebp", "zlib",
    "egl-registry", "opengl-registry",
)


def tool_version(tool):
    return run(tool, "--version", capture=True).splitlines()[0]


def gn_gen(gn, source, build, args, evidence, env=None):
    build.mkdir()
    config = "\n".join(f"{key} = {json.dumps(value)}" for key, value in args.items()) + "\n"
    (build / "args.gn").write_text(config)
    (evidence / "args.gn").write_text(config)
    run(gn, "gen", build, "--fail-on-unused-args", cwd=source, env=env)


def stage_libraries(gn, source, build, targets, bundle, evidence, ar, env=None):
    libraries = bundle / "lib"
    libraries.mkdir()
    system_libraries = set()
    originals = {}
    for target in targets:
        descriptor = run(gn, "desc", build, target, "--format=json", cwd=source,
                         env=env, capture=True)
        descriptions = json.loads(descriptor)
        write_json(evidence / f"{target.rsplit(':', 1)[-1]}.json", descriptions)
        outputs = [output for value in descriptions.values() for output in value["outputs"]
                   if output.endswith(".a")]
        if len(outputs) != 1:
            raise ValueError(f"{target}: expected one static library, GN reported {outputs}")
        archive = source / outputs[0].removeprefix("//")
        output = libraries / archive.name
        originals[archive.name] = archive
        with archive.open("rb") as stream:
            magic = stream.read(8)
        if magic == b"!<thin>\n":
            standalone = archive.with_suffix(".portable.a")
            script = f"CREATE {standalone.name}\nADDLIB {archive.name}\nSAVE\nEND\n"
            run(ar, "-M", cwd=archive.parent, input_text=script)
            shutil.move(standalone, output)
        elif magic == b"!<arch>\n":
            shutil.copy2(archive, output)
        else:
            raise ValueError(f"{archive}: unsupported archive format")
        for description in descriptions.values():
            system_libraries.update(description.get("libs", []))
    return sorted(system_libraries), originals


def prepare_angle(source, work, evidence):
    depot = checkout(work / "depot_tools", LOCK["angle_depot_tools"])
    env = os.environ | {
        "DEPOT_TOOLS_UPDATE": "0",
        "PATH": f"{depot}:{os.environ['PATH']}",
    }
    gclient = depot / "gclient"
    run(gclient, "config", "--unmanaged", "--name", "angle",
        LOCK["sources"]["angle"]["repository"], cwd=work, env=env)
    with (work / ".gclient").open("a") as config:
        config.write("\ntarget_os = ['android']\n")
    run(gclient, "sync", "--no-history", f"--jobs={JOBS}",
        f"--output-json={evidence / 'gclient-sync.json'}", cwd=work, env=env)
    verify_source(source, LOCK["sources"]["angle"])
    # Record installed packages and checked-out revisions after applying .gclient conditions.
    run(gclient, "revinfo", "--actual", "--ignore-dep-type", "cipd",
        f"--output-json={evidence / 'git-revisions.json'}", cwd=work, env=env)
    cipd_receipt = evidence / "cipd-instances.json"
    run(depot / "cipd", "installed", "-root", work,
        "-json-output", cipd_receipt, cwd=work, env=env)
    installed = json.loads(cipd_receipt.read_text())["result"]
    sysroot = LOCK["angle_android_sysroot"]
    pins = installed["angle/third_party/android_toolchain/ndk"]
    if not any(item["package"] == sysroot["package"] and
               item["pin"]["instance_id"] == sysroot["instance_id"] for item in pins):
        raise ValueError("ANGLE's deployed Android sysroot does not match sources.lock.json")
    shutil.copy2(work / ".gclient", evidence / "gclient.config")

    # This aggregate keeps the link closure of both real upstream static entry points.
    with (source / "BUILD.gn").open("a") as gn_file:
        gn_file.write('''
angle_static_library("android_sdk") {
  complete_static_lib = true
  output_name = "angle"
  deps = [
    ":libEGL_static",
    ":libGLESv2_static",
  ]
}
''')
    patch = run("git", "diff", "--", "BUILD.gn", cwd=source, capture=True)
    (evidence / "angle-sdk.patch").write_text(patch + "\n")
    return env


def build_angle(source, work, abi, build, bundle, evidence, env):
    gn = source / "buildtools/linux64/gn"
    ninja = source / "third_party/ninja/ninja"
    args = {
        "target_os": "android", "target_cpu": ANDROID["abis"][abi]["gn_cpu"],
        "is_component_build": False, "is_debug": False, "symbol_level": 0,
        "use_custom_libcxx": False, "use_thin_lto": False,
        "treat_warnings_as_errors": False,
        "default_min_sdk_version": ANDROID["api"], "android_ndk_api_level": ANDROID["api"],
        "angle_build_tests": False, "angle_enable_gl": True, "angle_enable_vulkan": True,
    }
    if abi == "arm64-v8a":
        args["arm_control_flow_integrity"] = "none"
    gn_gen(gn, source, build, args, evidence, env)
    # Retain sysroot and compiler headers in Clang's dependency report.
    toolchain_rules = build / "toolchain.ninja"
    rules, count = re.subn(r"(?<!\S)-MMD(?!\S)", "-MD", toolchain_rules.read_text())
    if not count:
        raise ValueError("ANGLE's GN toolchain contains no -MMD dependency rules")
    toolchain_rules.write_text(rules)
    for target in ("//:libEGL_static", "//:libGLESv2_static"):
        path = evidence / f"{target[3:]}.json"
        path.write_text(run(gn, "desc", build, target, "--format=json",
                            cwd=source, env=env, capture=True) + "\n")
    run(ninja, "-C", build, "-j", JOBS, "libEGL_static", "libGLESv2_static", "android_sdk",
        cwd=source, env=env)
    ndk = Path(env["ANDROID_NDK_HOME"]).resolve()
    ar = ndk_bin(ndk) / "llvm-ar"
    targets = ("//:android_sdk",)
    system, originals = stage_libraries(gn, source, build, targets, bundle, evidence, ar, env)
    shutil.copytree(source / "include", bundle / "include", ignore=shutil.ignore_patterns(".*"))
    record_ninja("angle", source, work, build, bundle, evidence, ndk, originals, ninja, gn, targets, env)
    return {"gn": tool_version(gn), "ninja": tool_version(ninja), "gn_args": args,
            "gn_system_libraries": system, "compiler_dependency_flag": "-MD"}


def prepare_skia(source, work, evidence):
    raw_deps = (source / "DEPS").read_text()
    # Skia's sync tool consumes a DEPS file. Select only the locked options for this build.
    scope = {"Var": lambda key: scope["vars"][key]}
    exec(compile(raw_deps, str(source / "DEPS"), "exec"), scope)
    deps = {f"third_party/externals/{name}": scope["deps"][f"third_party/externals/{name}"]
            for name in SKIA_DEPS}
    selected = source / "DEPS.android-sdk"
    selected.write_text(f"deps = {deps!r}\ndeps_os = {{}}\n")
    write_json(evidence / "DEPS.resolved.json", deps)
    run("python3", "tools/git-sync-deps", cwd=source, env=os.environ | {
        "GIT_SYNC_DEPS_PATH": str(selected), "GIT_SYNC_DEPS_SKIP_EMSDK": "1",
    })
    for directory, selector in deps.items():
        repo, rev = selector.rsplit("@", 1)
        verify_source(source / directory, {"repository": repo, "revision": rev})
    for name in ("harfbuzz", "icu"):
        checkout(work / name, LOCK["sources"][name])
        (source / "third_party" / "externals" / name).symlink_to(work / name, target_is_directory=True)
    hb_gn = source / "third_party/harfbuzz/BUILD.gn"
    hb_gn.write_text(hb_gn.read_text().replace(
        '"/usr/include/harfbuzz"', '"../externals/harfbuzz/src"'))
    icu_gn = source / "third_party/icu/BUILD.gn"
    icu_gn.write_text(icu_gn.read_text().replace(
        'system("icu") {', 'system("icu") {\n    include_dirs = [\n      "../externals/icu/icu4c/source/common",\n      "../externals/icu/icu4c/source/i18n",\n    ]'))
    patch = run("git", "diff", "--", "third_party", cwd=source, capture=True)
    (evidence / "skia-external-headers.patch").write_text(patch + "\n")



def stage_skia_headers(source, output):
    roots = ("include", "modules/skshaper/include", "modules/skunicode/include")
    pending = [file for root in roots for file in files_under(source / root)
               if file.suffix in (".h", ".hpp", ".inc")]
    copied = set()
    while pending:
        header = pending.pop()
        if header in copied:
            continue
        copied.add(header)
        destination = output / header.relative_to(source)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(header, destination)
        for include in re.findall(r'^\s*#\s*include\s+"([^"]+)"', header.read_text(), re.M):
            for candidate in (header.parent / include, source / include):
                resolved = candidate.resolve()
                if resolved.is_relative_to(source) and resolved.is_file():
                    pending.append(resolved)
                    break


def build_skia(source, work, abi, build, bundle, evidence, ndk):
    gn = source / "bin/gn"
    # Give GN's system targets the pinned headers. These libraries are linked separately.
    args = {
        "target_os": "android", "target_cpu": ANDROID["abis"][abi]["gn_cpu"],
        "ndk": str(ndk), "ndk_api": ANDROID["api"], "is_debug": False,
        "is_component_build": False, "is_official_build": False,
        "skia_enable_tools": False, "skia_enable_skshaper": True,
        "skia_use_system_icu": True, "skia_use_system_harfbuzz": True,
        "skia_use_gl": True, "skia_use_angle": False, "skia_use_vulkan": False,
        "skia_use_perfetto": False, "skia_use_piex": False, "skia_use_dng_sdk": False,
        "skia_use_partition_alloc": False,
        "skia_use_wuffs": False, "skia_enable_svg": False, "skia_enable_skottie": False,
        "extra_cflags": ["-g0"],
    }
    gn_gen(gn, source, build, args, evidence)
    targets = (
        "//:skia",
        "//modules/skshaper:skshaper",
        "//modules/skunicode:skunicode_core",
        "//modules/skunicode:skunicode_icu",
    )
    run("ninja", "-C", build, "-j", JOBS, *(target.removeprefix("//").lstrip(":") for target in targets))
    ar = ndk_bin(ndk) / "llvm-ar"
    system, originals = stage_libraries(gn, source, build, targets, bundle, evidence, ar)
    stage_skia_headers(source, bundle / "include/skia")
    record_ninja("skia", source, work, build, bundle, evidence, ndk, originals, "ninja", gn, targets)
    return {"gn": tool_version(gn), "gn_package": LOCK["skia_gn"], "ninja": tool_version("ninja"),
            "gn_args": args, "gn_system_libraries": system,
            "external_headers": {name: LOCK["sources"][name] for name in ("harfbuzz", "icu")}}


def build_harfbuzz(source, work, abi, build, bundle, evidence, ndk):
    flags = ["-g0", f"-ffile-prefix-map={source}=/src/harfbuzz",
             f"-ffile-prefix-map={build}=/build/harfbuzz"]
    args = {
        "CMAKE_TOOLCHAIN_FILE": str(ndk / "build/cmake/android.toolchain.cmake"),
        "CMAKE_POLICY_VERSION_MINIMUM": "3.5",
        "ANDROID_ABI": abi, "ANDROID_PLATFORM": f"android-{ANDROID['api']}",
        "ANDROID_STL": "c++_static", "CMAKE_BUILD_TYPE": "Release",
        "CMAKE_INSTALL_PREFIX": str(bundle), "CMAKE_INSTALL_LIBDIR": "lib",
        "CMAKE_POSITION_INDEPENDENT_CODE": "ON", "BUILD_SHARED_LIBS": "OFF",
        "CMAKE_C_FLAGS": " ".join(flags), "CMAKE_CXX_FLAGS": " ".join(flags),
        "HB_HAVE_ICU": "OFF", "HB_HAVE_FREETYPE": "OFF",
        "HB_BUILD_UTILS": "OFF", "HB_BUILD_SUBSET": "ON",
    }
    write_json(evidence / "cmake-args.json", args)
    run("cmake", "-S", source, "-B", build, "-G", "Ninja",
        *(f"-D{name}={value}" for name, value in args.items()))
    run("cmake", "--build", build, "--parallel", JOBS)
    run("cmake", "--install", build)
    shutil.rmtree(bundle / "lib/cmake", ignore_errors=True)
    shutil.rmtree(bundle / "lib/pkgconfig", ignore_errors=True)
    originals = {path.name: build / path.name for path in (bundle / "lib").glob("*.a")}
    record_ninja("harfbuzz", source, work, build, bundle, evidence, ndk, originals, "ninja")
    return {"cmake": tool_version("cmake"), "ninja": tool_version("ninja"), "cmake_args": args}


def build_icu(source, work, abi, build, bundle, evidence, ndk):
    configure = source / "icu4c/source/configure"
    if not re.search(r'^#define U_ICU_VERSION\s+"79\.1"$',
                     (configure.parent / "common/unicode/uvernum.h").read_text(), re.M):
        raise ValueError("ICU source is not 79.1")
    build.mkdir()
    host = build / "host"
    target = build / "target"
    host.mkdir()
    target.mkdir()
    common = ["--disable-tests", "--disable-samples", "--disable-extras", "--disable-icuio"]
    host_args = [*common, "--enable-shared", "--disable-static"]
    run(configure, *host_args, cwd=host)
    run("make", f"-j{JOBS}", cwd=host)
    bin_dir = ndk_bin(ndk)
    triple = clang_target(abi)
    host_triple = ANDROID["abis"][abi]["clang_target"]
    if abi == "armeabi-v7a":
        host_triple = "arm-linux-androideabi"
    compiler = {
        "CC": str(bin_dir / f"{triple}-clang"), "CXX": str(bin_dir / f"{triple}-clang++"),
        "AR": str(bin_dir / "llvm-ar"), "RANLIB": str(bin_dir / "llvm-ranlib"),
        "CFLAGS": f"-O2 -g0 -fPIC -ffile-prefix-map={source}=/src/icu",
        "CXXFLAGS": f"-O2 -g0 -fPIC -ffile-prefix-map={source}=/src/icu",
    }
    receipts = build / "compiler-receipts"
    if evidence.name == "pass-1":
        receipts.mkdir()
        for name in ("CC", "CXX"):
            compiler[name] = shlex.join([sys.executable, str(ROOT / "scripts/compiler_receipt.py"), compiler[name]])
        compiler["SDK_CC_RECEIPTS"] = str(receipts)
    target_args = [
        *common, f"--host={host_triple}", f"--with-cross-build={host}",
        f"--prefix={bundle}", "--enable-static", "--disable-shared",
        "--disable-tools", "--with-data-packaging=static",
    ]
    write_json(evidence / "configure.json",
               {"host": host_args, "target": target_args, "target_environment": compiler})
    env = os.environ | compiler
    run(configure, *target_args, cwd=target, env=env)
    run("make", f"-j{JOBS}", cwd=target, env=env)
    run("make", "install", cwd=target, env=env)
    for directory in ("bin", "sbin", "share", "lib/icu", "lib/pkgconfig"):
        shutil.rmtree(bundle / directory, ignore_errors=True)
    record_icu(source, work, build, bundle, evidence, ndk, receipts,
               {"host_compiler": tool_version("cc"), "host_configure": host_args,
                "host_tools": ["pkgdata", "genccode", "icupkg"]})
    return {"host_compiler": tool_version("cc"), "target_configure": target_args,
            "host_configure": host_args, "target_environment": compiler,
            "host_tools": "Built from the same pinned source in each clean pass"}


RECIPES = {
    "angle": build_angle, "skia": build_skia, "harfbuzz": build_harfbuzz, "icu": build_icu,
}


def execute(component, abi, work, artifacts):
    diagnosis = artifacts / "diagnosis"
    source = checkout(work / component, LOCK["sources"][component])
    if (source / "DEPS").is_file():
        shutil.copy2(source / "DEPS", diagnosis / "DEPS.upstream")
    ndk = Path(os.environ["ANDROID_NDK_HOME"]).resolve()
    bin_dir = ndk_bin(ndk)
    compiler = bin_dir / f"{clang_target(abi)}-clang++"
    toolchain = ndk
    if component == "angle":
        toolchain = prepare_angle(source, work, diagnosis)
        compiler = source / "third_party/llvm-build/Release+Asserts/bin/clang++"
        sysroot = source / "third_party/android_toolchain/ndk/toolchains/llvm/prebuilt/linux-x86_64/sysroot"
        if not (sysroot / "usr/include").is_dir():
            raise ValueError(f"ANGLE's pinned CIPD sysroot is missing at {sysroot}")
    if component == "skia":
        prepare_skia(source, work, diagnosis)
    for index in (1, 2):
        evidence = diagnosis / f"pass-{index}"
        evidence.mkdir()
        build = source / f"out-sdk-{index}"
        bundle = artifacts / ("package" if index == 1 else "reproduction")
        bundle.mkdir()
        recipe = RECIPES[component](source, work, abi, build, bundle, evidence, toolchain)
        shutil.rmtree(build)
        library_files = sorted((bundle / "lib").glob("*.a"))
        headers = files_under(bundle / "include")
        if not library_files or not headers:
            raise ValueError(f"{component}: missing static libraries or public headers")
        archives = {file.name: elf_header(bin_dir / "llvm-readelf", file, abi) |
                    {"sha256": sha256(file), "size": file.stat().st_size}
                    for file in library_files}
        hashes = manifest(bundle, library_files + headers)
        write_json(evidence / "products.json", hashes)
        if index == 1:
            first = hashes
            first_recipe = recipe
            first_archives = archives
        else:
            shutil.rmtree(bundle)

    differences = [{"path": path, "first": first.get(path), "second": hashes.get(path)}
                   for path in sorted(first.keys() | hashes.keys()) if first.get(path) != hashes.get(path)]
    bundle = artifacts / "package"
    notices(source, bundle / "notices")
    if not (bundle / "notices" / LOCK["sources"][component]["license"]).is_file():
        raise ValueError(f"{component}: missing upstream license")
    shutil.copytree(diagnosis, bundle / "build-evidence")
    shutil.copy2(ROOT / "sources.lock.json", bundle)
    shutil.copy2(ROOT / "licenses.lock.json", bundle)
    verify_provenance(bundle, component)
    metadata = {
        "component": component, "source": LOCK["sources"][component],
        "abi": abi, "api": ANDROID["api"], "ndk_revision": ANDROID["ndk_revision"],
        "compiler": tool_version(compiler),
        "build": first_recipe, "archives": first_archives,
        "reproduction": {"compared_files": len(first.keys() | hashes.keys()),
                         "identical": not differences, "differences": differences},
    }
    write_json(bundle / "source-build.json", metadata)
    link = "\n".join(f"lib/{name}" for name in first_archives)
    (bundle / "link-inputs.rsp").write_text(link + "\n")
    (bundle / "REPRODUCE.md").write_text(
        f"From a clean checkout of the build repository on Linux, run `python3 scripts/build.py {component} {abi}`.\n"
        "Configure ANDROID_NDK_HOME to the pinned NDK. ANGLE builds with the Chromium Clang "
        "and Android sysroot installed by gclient.\n\n"
        "The package response file uses paths relative to this directory. "
        "See the ABI audit package for the complete static link order and system libraries.\n"
    )
    checksums = manifest(bundle, files_under(bundle))
    (bundle / "SHA256SUMS").write_text("".join(f"{digest}  {name}\n" for name, digest in checksums.items()))
    print(f"{component}/{abi}: {len(first_archives)} archives; {len(differences)} reproducibility differences")
    if differences:
        print("::warning::Clean builds differ; see source-build.json")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("component", choices=RECIPES)
    parser.add_argument("abi", choices=ANDROID["abis"])
    args = parser.parse_args()
    work = ROOT / "_work"
    artifacts = ROOT / "artifacts"
    diagnosis = artifacts / "diagnosis"
    work.mkdir()
    diagnosis.mkdir(parents=True)
    try:
        execute(args.component, args.abi, work, artifacts)
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        write_json(diagnosis / "failure.json",
                   {"component": args.component, "abi": args.abi, "error": str(error)})
        raise


if __name__ == "__main__":
    main()
