from __future__ import annotations

import json
import subprocess
from pathlib import Path

from build_inputs import gn_closure, members, ninja_inputs, trace_archives
from common import files_under, sha256, write_json
from licenses import CPUFEATURES, LICENSE_LOCK, Licenses


class InputMap:
    def __init__(self, licenses, build, graph, commands, scripts):
        self.licenses = licenses
        self.build = build
        self.graph = graph
        self.commands = commands
        self.paths = {}
        self.inputs = {}
        self.tools = {}
        self.scripts = scripts
        self.unresolved = {}

    def generated(self, path):
        return path.is_relative_to(self.build) or path in self.commands

    def register(self, path):
        if path in self.paths:
            return self.paths[path]
        try:
            if self.generated(path):
                name = (f"generated/{path.relative_to(self.build).as_posix()}"
                        if path.is_relative_to(self.build) else str(path))
                self.paths[path] = name
                self.inputs[name] = self.generated_entry(path)
            else:
                entry = self.licenses.source_file(path)
                name = f"{entry['origin']}:{entry['upstream_path']}"
                self.inputs[name] = entry
                self.paths[path] = name
        except (ValueError, OSError) as exc:
            name = f"unresolved:{path}"
            self.unresolved[str(path)] = str(exc)
            self.paths[path] = name
        return name

    def generated_entry(self, path):
        inputs = []
        tools = []
        script_sources = []
        for parent in self.graph.get(path, []):
            if parent == path or not parent.is_file() or parent.suffix in {".stamp", ".rsp"}:
                continue
            identifier = str(parent)
            if parent in self.commands and parent.suffix in {".o", ".a", ".so", ""}:
                if identifier not in self.tools:
                    self.tools[identifier] = {"command": self.commands[parent], "sha256": sha256(parent)}
                tools.append(identifier)
            elif parent in self.scripts or parent.suffix in {".py", ".sh", ".pl", ".gn", ".gni", ".cmake"}:
                if identifier not in self.tools:
                    self.tools[identifier] = self.licenses.tool_source(parent)
                tools.append(identifier)
                script_sources.append(parent)
            else:
                inputs.append(self.register(parent))
        if not inputs:
            inputs.extend(self.register(script) for script in script_sources)
        if not inputs:
            raise ValueError(f"{path}: no versioned input was recorded for the generated file")
        return {"sha256": sha256(path), "generated_from": inputs,
                "generator": self.commands.get(path), "build_tools": tools}

    def public_header(self, header, bundle):
        source = self.licenses.source
        component = self.licenses.component
        relative = header.relative_to(bundle / "include")
        if component == "angle":
            candidates = [source / "include" / relative]
        elif component == "skia":
            candidates = [source / relative.relative_to("skia")]
        elif component == "harfbuzz":
            candidates = [source / "src" / relative.name, *self.build.rglob(relative.name)]
        else:
            candidates = [root / relative for root in (source / "icu4c/source").iterdir() if root.is_dir()]
            candidates.extend(self.build.rglob(relative.name))
        digest = sha256(header)
        for candidate in candidates:
            if candidate.is_file() and sha256(candidate) == digest:
                return {"input": self.register(candidate.resolve()), "sha256": digest}
        raise ValueError(f"{header}: no upstream or generated input matches the distributed header")


def record(component, source, work, build, bundle, evidence, ndk, originals, objects, graph, commands,
           tools, scripts=()):
    if evidence.name != "pass-1":
        return
    licenses = Licenses(component, source, work, bundle, evidence.parent, ndk)
    inputs = InputMap(licenses, build, graph, commands, scripts)
    archives = trace_archives(bundle, originals, objects, graph)
    for library, rows in archives.items():
        for row in rows:
            output = row["object"]
            entry = objects[output]
            row.update(object=output.relative_to(build).as_posix(),
                       source=inputs.register(entry["source"]),
                       compile_inputs=[inputs.register(path) for path in entry["inputs"] if path != output],
                       command=entry["command"])
    headers = {
        path.relative_to(bundle).as_posix(): inputs.public_header(path, bundle)
        for path in files_under(bundle / "include")
    }
    write_json(evidence / "provenance.json", {
        "schema": 1, "component": component, "headers": headers,
        "archives": {name: {"package_path": f"lib/{name}", "members": rows}
                     for name, rows in archives.items()},
        "inputs": inputs.inputs, "origins": licenses.origins,
    })
    if inputs.unresolved:
        write_json(evidence / "unresolved-provenance.json", inputs.unresolved)
        example = next(iter(inputs.unresolved.values()))
        raise ValueError(f"{component}: {len(inputs.unresolved)} unresolved inputs. First: {example}")
    used = {origin["checkout"] for origin in licenses.origins.values() if "checkout" in origin}
    unused = {path: pin for path, pin in licenses.resolved_checkouts.items() if path not in used}
    tests = {path: pin for path, pin in unused.items() if any(
        name in path.lower() for name in ("cts", "googletest", "testdata", "gmock")
    )}
    write_json(evidence / "build-tools.json", {
        **tools, "generators": inputs.tools, "test_checkouts": tests,
        "other_checkouts": {path: pin for path, pin in unused.items() if path not in tests},
    })


def record_ninja(component, source, work, build, bundle, evidence, ndk, originals, ninja,
                 gn=None, targets=(), env=None):
    if evidence.name != "pass-1":
        return
    objects, graph, commands = ninja_inputs(ninja, build, originals, env)
    tools = {"build_system": "Ninja", "ninja": str(ninja)}
    scripts = set()
    if gn:
        closure = gn_closure(gn, source, build, targets, env)
        write_json(evidence / "gn-dependencies.json", {"roots": targets, "targets": closure})
        scripts = {(source / entry["script"].removeprefix("//")).resolve() for entry in closure.values()
                   if entry.get("script")}
        tools["gn_toolchains"] = sorted({entry["toolchain"] for entry in closure.values()})
        tools["gn_test_targets"] = sorted(label for label, entry in closure.items() if entry.get("testonly"))
    if component == "harfbuzz":
        for name in ("hb-version.h", "hb-features.h"):
            for header in build.rglob(name):
                template = source / "src" / f"{name}.in"
                graph[header.resolve()] = [p for p in (
                    template, source / "CMakeLists.txt", source / "meson.build"
                ) if p.is_file()]
                commands[header.resolve()] = f"HarfBuzz CMake configuration for {name}"
    record(component, source, work, build, bundle, evidence, ndk, originals, objects, graph, commands,
           tools, scripts)


def icu_data_inputs(source, build, evidence):
    directory = build / "target/data"
    result = subprocess.run(
        ["make", "-C", str(directory), "--print-data-base", "--question", "packagedata"],
        text=True, stdout=subprocess.PIPE,
    )
    if result.returncode not in (0, 1):
        raise ValueError("Could not inspect the configured ICU data prerequisites")
    rules = {}
    files = result.stdout.split("# Files\n", 1)[1].split("# VPATH Search Paths", 1)[0]
    for line in files.splitlines():
        if line and not line.startswith(("#", " ", "\t", ".")) and ":" in line:
            name, prerequisites = line.split(":", 1)
            if " " not in name:
                rules[(directory / name).resolve()] = [
                    (directory / path).resolve() for path in prerequisites.split("|", 1)[0].split()
                ]
        elif line.startswith(("./", "../")) and ":" in line:
            name, prerequisites = line.split(":", 1)
            rules[(directory / name).resolve()] = [
                (directory / path).resolve() for path in prerequisites.split("|", 1)[0].split()
            ]
    pending = [directory / "packagedata"]
    selected = set()
    while pending:
        path = pending.pop()
        if path not in selected:
            selected.add(path)
            pending.extend(rules.get(path, []))
    upstream = sorted(path for path in selected if path.is_relative_to(source) and
                      not path.is_relative_to(build) and path.is_file())
    if not any(path.is_relative_to(source / "icu4c/source/data") for path in upstream):
        raise ValueError("The ICU package data graph has no pinned data inputs")
    for relative in ("rules.mk", "out/tmp/icudata.lst", "icupkg.inc"):
        path = directory / relative
        if path.is_file():
            (evidence / f"icu-{path.name}").write_bytes(path.read_bytes())
    write_json(evidence / "icu-data-inputs.json", {
        "target": "packagedata", "upstream_files": [path.relative_to(source).as_posix() for path in upstream],
        "rules": {str(path): [str(dep) for dep in rules[path]] for path in sorted(selected) if path in rules},
    })
    return upstream


def record_icu(source, work, build, bundle, evidence, ndk, receipts, tools):
    if evidence.name != "pass-1":
        return
    objects = {}
    for path in receipts.glob("*.json"):
        entry = json.loads(path.read_text())
        output = Path(entry["object"])
        if output.is_file():
            objects[output] = {
                "source": Path(entry["source"]), "inputs": [Path(p) for p in entry["inputs"]],
                "command": entry["command"],
            }
    recipe = icu_data_inputs(source, build, evidence)
    recipe += [source / "icu4c/source/data/Makefile.in", source / "icu4c/source/tools/pkgdata/pkgdata.cpp"]
    graph = {}
    commands = {}
    for path in (build / "target/data").rglob("*.*"):
        if not path.is_file() or path.suffix not in {".S", ".s", ".c", ".o", ".dat"}:
            continue
        graph[path] = recipe
        commands[path] = "ICU pkgdata --with-data-packaging=static"
        if path.suffix == ".o":
            objects.setdefault(path, {"source": path, "inputs": recipe, "command": commands[path]})
    originals = {path.name: build / "target/lib" / path.name for path in (bundle / "lib").glob("*.a")}
    record("icu", source, work, build, bundle, evidence, ndk, originals, objects, graph, commands,
           {"build_system": "Make", **tools})


def verify_provenance(package, component):
    data = json.loads((package / "build-evidence/pass-1/provenance.json").read_text())
    if data["component"] != component:
        raise ValueError(f"{package.name}: provenance component mismatch")
    origins = data["origins"]
    for origin, entry in origins.items():
        if not entry["repository"] or not entry["revision"] or not entry["licenses"]:
            raise ValueError(f"{origin}: missing pinned source or license")
        for proof in entry["licenses"].values():
            relative = Path(proof["package_path"])
            path = package / relative
            if (not relative.is_relative_to("notices") or ".." in relative.parts or
                    not path.is_file() or sha256(path) != proof["sha256"]):
                raise ValueError(f"{origin}: missing or altered license {path}")
    tools = json.loads((package / "build-evidence/pass-1/build-tools.json").read_text())
    generators = tools["generators"]
    for entry in data["inputs"].values():
        if "origin" in entry and entry["origin"] not in origins:
            raise ValueError(f"{package.name}: no pinned origin for {entry['upstream_path']}")
        if "generated_from" in entry:
            parents = entry["generated_from"]
            tools = entry["build_tools"]
            if (not parents or any(name not in data["inputs"] for name in parents)
                    or any(name not in generators for name in tools)):
                raise ValueError(f"{package.name}: generated input without traceable parents")
    archives = {path.name: list(members(path)) for path in (package / "lib").glob("*.a")}
    if set(archives) != set(data["archives"]):
        raise ValueError(f"{package.name}: archive set does not match the source map")
    for library, trace in data["archives"].items():
        if trace["package_path"] != f"lib/{library}":
            raise ValueError(f"{package.name}: incorrect package path for {library}")
        rows = trace["members"]
        if [(row["member"], row["sha256"]) for row in rows] != archives[library]:
            raise ValueError(f"{package.name}: {library} members differ from their source map")
        if any(row["source"] not in data["inputs"] or
               any(name not in data["inputs"] for name in row["compile_inputs"]) for row in rows):
            raise ValueError(f"{package.name}: {library} has unmapped compile inputs")
    expected = {path.relative_to(package).as_posix(): sha256(path) for path in files_under(package / "include")}
    if expected != {name: row["sha256"] for name, row in data["headers"].items()} or any(
        row["input"] not in data["inputs"] for row in data["headers"].values()
    ):
        raise ValueError(f"{package.name}: incomplete public header map")

    licenses = [proof for entry in origins.values() for proof in entry["licenses"].values()]
    blobs = {proof.get("git_blob") for proof in licenses}
    required = set(LICENSE_LOCK["git"].get(component, {}).values())
    if component == "skia":
        required.update(LICENSE_LOCK["git"]["libjpeg-turbo"].values())
        ndk = LICENSE_LOCK["ndk"]
        digests = {proof["sha256"] for proof in licenses}
        if not {ndk["cpufeatures_license_sha256"], ndk["files"][
            (CPUFEATURES / "NOTICE").as_posix()
        ]}.issubset(digests):
            raise ValueError(f"{package.name}: required cpufeatures license or NOTICE is absent")
    if not required.issubset(blobs):
        raise ValueError(f"{package.name}: a required upstream license blob is absent")
