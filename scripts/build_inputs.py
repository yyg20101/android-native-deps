from __future__ import annotations

from collections import defaultdict
from functools import cache
import hashlib
import json
from pathlib import Path
import re

from common import run


def members(archive):
    """Read member data from a portable GNU/BSD ar archive, excluding the symbol index."""
    strings = b""
    with archive.open("rb") as stream:
        if stream.read(8) != b"!<arch>\n":
            raise ValueError(f"{archive}: expected a self-contained ar archive")
        while header := stream.read(60):
            if len(header) != 60 or header[-2:] != b"\x60\n":
                raise ValueError(f"{archive}: malformed archive header")
            name = header[:16].decode().rstrip()
            size = int(header[48:58])
            data = stream.read(size)
            if len(data) != size:
                raise ValueError(f"{archive}: truncated archive member {name}")
            stream.read(size % 2)
            if name == "//":
                strings = data
                continue
            if name in {"/", "/SYM64/"}:
                continue
            if name.startswith("#1/"):
                length = int(name[3:])
                name = data[:length].rstrip(b"\0").decode()
                data = data[length:]
            elif name.startswith("/") and name[1:].isdigit():
                name = strings[int(name[1:]):].split(b"\n", 1)[0].rstrip(b"/\0").decode()
            else:
                name = name.removesuffix("/")
            if not name.startswith("__.SYMDEF"):
                yield name, hashlib.sha256(data).hexdigest()


def ninja_graph(raw, build):
    nodes = {}
    rules = {}
    phony = set()
    incoming = defaultdict(list)
    for line in raw.splitlines():
        if node := re.fullmatch(r'"([^"]+)" \[label=(".*?")(, shape=ellipse)?\]', line):
            identifier, label, rule = node.groups()
            nodes[identifier] = json.loads(label)
            if rule:
                rules[identifier] = nodes[identifier]
        if edge := re.match(r'"([^"]+)" -> "([^"]+)"', line):
            src, dst = edge.groups()
            if "style=dotted" not in line:
                incoming[dst].append(src)
                if '[label=" phony"]' in line:
                    phony.add(dst)
    dependencies = {}
    for identifier, parents in incoming.items():
        if identifier in rules or identifier not in nodes:
            continue
        if any(rules.get(parent) == "phony" for parent in parents):
            phony.add(identifier)
        dependencies[identifier] = [source for parent in parents for source in
                                    (incoming.get(parent, []) if parent in rules else [parent])]

    @cache
    def file_inputs(identifier):
        if identifier not in phony:
            return (identifier,)
        return tuple(source for parent in dependencies[identifier] for source in file_inputs(parent))

    return {
        (build / nodes[identifier]).resolve(): list(dict.fromkeys(
            (build / nodes[source]).resolve()
            for parent in parents for source in file_inputs(parent) if source in nodes
        ))
        for identifier, parents in dependencies.items() if identifier not in phony
    }


def ninja_inputs(ninja, build, archives, env=None):
    database = json.loads(run(ninja, "-C", build, "-t", "compdb", "-x", capture=True, env=env))
    graph = ninja_graph(run(ninja, "-C", build, "-t", "graph",
                            *(path.relative_to(build) for path in archives.values()),
                            capture=True, env=env), build)
    deps = {}
    current = None
    for line in run(ninja, "-C", build, "-t", "deps", capture=True, env=env).splitlines():
        if match := re.match(r"^(.+): #deps \d+,", line):
            current = deps.setdefault((build / match[1]).resolve(), [])
        elif current is not None and line.startswith("    "):
            current.append((build / line.strip()).resolve())
    commands = {(build / edge["output"]).resolve(): edge for edge in database}
    objects = {}
    for output, edge in commands.items():
        if output.suffix not in {".o", ".obj"} or not output.is_file():
            continue
        source = (build / edge["file"]).resolve()
        build_inputs = [path for path in graph.get(output, []) if path.suffix not in {".stamp", ".rsp"}]
        inputs = list(dict.fromkeys([source, *build_inputs, *deps.get(output, [])]))
        objects[output] = {"source": source, "inputs": inputs, "command": edge["command"]}
    return objects, graph, {path: edge["command"] for path, edge in commands.items()}


def gn_closure(gn, source, build, targets, env=None):
    database = json.loads(run(gn, "desc", build, "*", "--format=json", cwd=source,
                              env=env, capture=True))
    pending = list(targets)
    targets = {}
    while pending:
        label = pending.pop()
        if label in targets:
            continue
        entry = database[label]
        targets[label] = {key: entry[key] for key in (
            "type", "testonly", "toolchain", "deps", "public", "sources", "outputs", "inputs", "script"
        ) if key in entry}
        pending.extend(entry.get("deps", []))
    return targets


def trace_archives(bundle, original, objects, graph):
    by_name = defaultdict(list)
    for output in objects:
        by_name[output.name].append(output)
    hashes = {}
    archives = {}
    for name, built in original.items():
        rows = []
        used = set()
        order = {path: offset for offset, path in enumerate(graph.get(built, ()))}
        for member, digest in members(bundle / "lib" / name):
            candidates = by_name[Path(member).name]
            exact = (built.parent / member).resolve()
            candidates = sorted(candidates, key=lambda p: (p != exact, order.get(p, len(order)), str(p)))
            for candidate in candidates:
                if candidate in used:
                    continue
                if candidate not in hashes:
                    with candidate.open("rb") as stream:
                        hashes[candidate] = hashlib.file_digest(stream, "sha256").hexdigest()
                if hashes[candidate] == digest:
                    break
            else:
                raise ValueError(f"{name}: no compiled object matches archive member {member} ({digest})")
            used.add(candidate)
            rows.append({"member": member, "sha256": digest, "object": candidate})
        if not rows:
            raise ValueError(f"{name}: archive has no traced members")
        archives[name] = rows
    return archives
