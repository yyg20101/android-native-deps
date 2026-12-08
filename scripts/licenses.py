from __future__ import annotations

from dataclasses import dataclass
from functools import cache
import hashlib
import json
from pathlib import Path
import re
from urllib.request import urlopen

from common import ANDROID, LOCK, ROOT, run

LICENSE_LOCK = json.loads((ROOT / "licenses.lock.json").read_text())
NDK_LICENSE = LICENSE_LOCK["ndk"]
CPUFEATURES = Path("sources/android/cpufeatures")


def git_blob(data):
    return hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()


@cache
def tracked_blobs(root):
    entries = run("git", "ls-tree", "-r", "-z", "HEAD", cwd=root, capture=True).split("\0")
    blobs = {}
    for entry in filter(None, entries):
        metadata, path = entry.split("\t", 1)
        _, kind, fingerprint = metadata.split()
        if kind == "blob":
            blobs[path] = fingerprint
    return blobs


@dataclass
class Repository:
    name: str
    root: Path
    url: str
    revision: str


def repositories(component, source, work, evidence):
    selected = {source: LOCK["sources"][component]}
    others = {}
    if component == "angle":
        others = json.loads((evidence / "git-revisions.json").read_text())
        for directory, pin in others.items():
            path = work / directory
            if pin["rev"] and (path / ".git").exists():
                selected[path] = {"repository": pin["url"], "revision": pin["rev"]}
    elif component == "skia":
        for directory, spec in json.loads((evidence / "DEPS.resolved.json").read_text()).items():
            repo, revision = spec.rsplit("@", 1)
            path = source / directory
            selected[path] = {"repository": repo, "revision": revision}
        for name in ("harfbuzz", "icu"):
            selected[work / name] = LOCK["sources"][name]
    repos = [
        Repository(path.relative_to(work).as_posix(), path.resolve(), pin["repository"], pin["revision"])
        for path, pin in selected.items()
    ]
    return sorted(repos, key=lambda repo: -len(repo.root.parts)), others


def notice_files(directory):
    if not directory.is_dir():
        return []
    return sorted(path for path in directory.iterdir() if path.is_file()
                  and path.name.upper().startswith(
                      ("LICENSE", "LICENCE", "COPYING", "NOTICE", "COPYRIGHT", "PATENTS", "FTL.TXT")
                  ))


class Licenses:
    def __init__(self, component, source, work, bundle, evidence, ndk):
        self.component = component
        self.source = source
        self.ndk = ndk
        self.bundle = bundle
        self.repos, self.resolved_checkouts = repositories(component, source, work, evidence)
        self.origins = {}
        self.files = {}
        self.sysroot = source / "third_party/android_toolchain/ndk"
        self.clang = source / "third_party/llvm-build/Release+Asserts"

    def add_origin(self, name, repository, revision, **details):
        return self.origins.setdefault(name, {
            "repository": repository, "revision": revision, "licenses": {}, **details,
        })

    def copy(self, origin, path, data, **proof):
        record = self.origins[origin]
        if path in record["licenses"]:
            return
        relative = Path("notices") / origin / path
        destination = self.bundle / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(data)
        record["licenses"][path] = {
            "package_path": relative.as_posix(), "sha256": hashlib.sha256(data).hexdigest(), **proof,
        }

    @cache
    def repo_blobs(self, name):
        repo = next(repo for repo in self.repos if repo.name == name)
        revision = run("git", "rev-parse", "HEAD", cwd=repo.root, capture=True)
        if revision != repo.revision:
            raise ValueError(f"{name}: observed Git revision {revision} does not match {repo.revision}")
        return tracked_blobs(repo.root)

    @cache
    def git_license(self, origin, repo_name, path, expected=None):
        repo = next(repo for repo in self.repos if repo.name == repo_name)
        actual_path = (repo.root / path).resolve().relative_to(repo.root).as_posix()
        data = (repo.root / actual_path).read_bytes()
        blob = git_blob(data)
        if blob != self.repo_blobs(repo_name).get(actual_path) or (expected and blob != expected):
            raise ValueError(f"{repo_name}/{path}: license bytes do not match the pinned Git blob")
        self.copy(origin, path, data, upstream_path=actual_path, git_blob=blob)

    @cache
    def git_origin(self, repo_name, directory):
        repo = next(repo for repo in self.repos if repo.name == repo_name)
        root = repo.root
        name = repo_name
        pins = LICENSE_LOCK["git"].get(root.name, {})
        embedded = {path: blob for path, blob in pins.items()
                    if (root / path).parent != root and directory.is_relative_to((root / path).parent)}
        if embedded:
            name = f"{repo_name}/{Path(next(iter(embedded))).parent}"
        origin = self.add_origin(name, repo.url, repo.revision, checkout=repo_name)
        for license_path in embedded:
            metadata = LICENSE_LOCK["embedded_upstreams"].get(license_path)
            if metadata:
                path = metadata["metadata"]
                raw = (root / path).read_bytes()
                fields = {line.split(": ", 1)[0]: line.split(": ", 1)[1]
                          for line in raw.decode().splitlines() if ": " in line}
                if (fields.get("URL"), fields.get("Version"), fields.get("Revision")) != (
                    metadata["repository"], metadata["version"], metadata.get("revision"),
                ):
                    raise ValueError(f"{repo_name}/{path}: embedded component version does not match the license lock")
                blob = git_blob(raw)
                if blob != self.repo_blobs(repo_name).get(path):
                    raise ValueError(f"{repo_name}/{path}: embedded component metadata is not pinned")
                origin["embedded_upstream"] = metadata | {"git_blob": blob, "sha256": hashlib.sha256(raw).hexdigest()}
        required = embedded | {path: blob for path, blob in pins.items() if (root / path).parent == root}
        for path, blob in required.items():
            self.git_license(name, repo_name, path, blob)
        current = directory
        while current != root:
            for license_file in notice_files(current):
                self.git_license(name, repo_name, license_file.relative_to(root).as_posix())
            current = current.parent
        for location in (root, root / "docs", root / "expat", root / "LICENSES"):
            for license_file in notice_files(location):
                self.git_license(name, repo_name, license_file.relative_to(root).as_posix())
        if not self.origins[name]["licenses"]:
            raise ValueError(f"{name}: no original license file for {directory}")
        return name

    @cache
    def ndk_file(self, name):
        data = (self.ndk / name).read_bytes()
        if hashlib.sha256(data).hexdigest() != NDK_LICENSE["files"][name]:
            raise ValueError(f"NDK {name}: SHA-256 does not match licenses.lock.json")
        return data

    @cache
    def ndk_origin(self, name, cpufeatures=False):
        source = NDK_LICENSE["url"]
        self.add_origin(name, source, ANDROID["ndk_revision"], archive_sha256=NDK_LICENSE["archive_sha256"])
        if name == "angle-ndk-sysroot":
            self.origins[name]["cipd"] = LOCK["angle_android_sysroot"]
        for notice in ("NOTICE", "NOTICE.toolchain"):
            self.copy(name, f"ndk-{notice}" if cpufeatures else notice, self.ndk_file(notice), upstream_path=notice)
        if cpufeatures:
            impl = (CPUFEATURES / "cpu-features.c").as_posix()
            header = (CPUFEATURES / "cpu-features.h").as_posix()
            notice = (CPUFEATURES / "NOTICE").as_posix()
            license_text = re.match(rb"/\*.*?\*/\n", self.ndk_file(impl), re.S)
            header_text = re.match(rb"/\*.*?\*/\n", self.ndk_file(header), re.S)
            if not license_text or not header_text or license_text[0] != header_text[0] or (
                hashlib.sha256(license_text[0]).hexdigest() != NDK_LICENSE["cpufeatures_license_sha256"]
            ):
                raise ValueError("CPU features BSD license block does not match the pinned NDK")
            self.copy(name, "LICENSE", license_text[0], upstream_path=impl,
                      upstream_sha256=NDK_LICENSE["files"][impl], upstream_byte_range=[0, len(license_text[0])])
            self.copy(name, "NOTICE", self.ndk_file(notice), upstream_path=notice)
        return name

    @cache
    def clang_origin(self):
        pin = LICENSE_LOCK["clang"]
        name = "chromium-clang"
        source = f"https://raw.githubusercontent.com/llvm/llvm-project/{pin['revision']}/{pin['license']}"
        version = run(self.clang / "bin/clang", "--version", capture=True).splitlines()[0]
        if pin["revision"] not in version:
            raise ValueError("The compiler resource headers are not from the locked Chromium Clang revision")
        with urlopen(source, timeout=45) as response:
            data = response.read()
        if git_blob(data) != pin["blob"]:
            raise ValueError("Chromium Clang license does not match the pinned upstream Git blob")
        self.add_origin(name, pin["repository"], pin["revision"], compiler=version)
        self.copy(name, "LICENSE.TXT", data, upstream_path=pin["license"], git_blob=pin["blob"])
        return name

    def git_file(self, path, data):
        for repo in self.repos:
            if path.is_relative_to(repo.root):
                upstream = path.relative_to(repo.root)
                blob = self.repo_blobs(repo.name).get(upstream.as_posix())
                if not blob:
                    raise ValueError(f"{repo.name}/{upstream}: input is not tracked by the pinned upstream")
                if git_blob(data) != blob:
                    raise ValueError(f"{repo.name}/{upstream}: input differs from the pinned Git blob")
                return repo, upstream, blob
        raise ValueError(f"{path}: no pinned upstream origin")

    def tool_source(self, path):
        data = path.read_bytes()
        repo, upstream, blob = self.git_file(path, data)
        return {"repository": repo.url, "revision": repo.revision, "upstream_path": upstream.as_posix(),
                "git_blob": blob, "sha256": hashlib.sha256(data).hexdigest()}

    def source_file(self, path):
        if path in self.files:
            return self.files[path]
        data = path.read_bytes()
        details = {}
        if path.is_relative_to(self.ndk):
            upstream = path.relative_to(self.ndk)
            cpufeatures = upstream.is_relative_to(CPUFEATURES)
            origin = self.ndk_origin("ndk-cpufeatures" if cpufeatures else "android-ndk", cpufeatures)
        elif path.is_relative_to(self.sysroot):
            upstream = path.relative_to(self.sysroot)
            origin = self.ndk_origin("angle-ndk-sysroot")
        elif path.is_relative_to(self.clang):
            upstream = path.relative_to(self.clang)
            origin = self.clang_origin()
        else:
            repo, upstream, blob = self.git_file(path, data)
            origin = self.git_origin(repo.name, path.parent)
            details["git_blob"] = blob
        record = {"origin": origin, "upstream_path": upstream.as_posix(),
                  "sha256": hashlib.sha256(data).hexdigest(), **details}
        self.files[path] = record
        return record
