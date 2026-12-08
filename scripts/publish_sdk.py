from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from time import sleep
from zipfile import ZipFile

from common import ANDROID, LOCK, SDK_VERSION, run, sha256, write_json


def release_for_tag(endpoint, tag, *, wait=False):
    delays = (0, 1, 2, 4, 8, 16) if wait else (0,)
    for delay in delays:
        if delay:
            sleep(delay)
        pages = json.loads(run("gh", "api", "--paginate", "--slurp",
                               f"{endpoint}/releases?per_page=100", capture=True))
        matches = [release for page in pages for release in page if release["tag_name"] == tag]
        if len(matches) > 1:
            raise ValueError(f"Multiple releases use {tag}")
        if matches:
            return matches[0]
    return None


def tag_commit(endpoint, tag):
    refs = json.loads(run("gh", "api", f"{endpoint}/git/matching-refs/tags/{tag}", capture=True))
    for ref in refs:
        if ref["ref"] != f"refs/tags/{tag}":
            continue
        target = ref["object"]
        while target["type"] == "tag":
            data = run("gh", "api", f"{endpoint}/git/tags/{target['sha']}", capture=True)
            target = json.loads(data)["object"]
        if target["type"] != "commit":
            raise ValueError(f"{tag} does not point to a commit")
        return target["sha"]
    return None


def release_asset(release, filename):
    return next((asset for asset in release["assets"] if asset["name"] == filename), None)


def verify_asset(asset, archive, digest):
    if not asset or (asset["state"], asset["size"], asset["digest"]) != (
        "uploaded", archive.stat().st_size, f"sha256:{digest}",
    ):
        raise ValueError(f"The GitHub release asset does not match {archive.name}")


def delivery_receipt(archive, commit, artifact_id, digest):
    with ZipFile(archive) as bundle:
        index = bundle.read("SHA256SUMS")
        lines = [line.split("  ", 1) for line in index.decode().splitlines()]
        listed = {name: checksum for checksum, name in lines}
        actual = [member.filename for member in bundle.infolist()
                  if not member.is_dir() and member.filename != "SHA256SUMS"]
        if len(listed) != len(lines) or len(actual) != len(listed) or set(actual) != set(listed):
            raise ValueError("The SDK ZIP manifest does not cover every distributed file")
        for name, expected in listed.items():
            with bundle.open(name) as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
                    raise ValueError(f"{name}: SDK manifest checksum mismatch")
        receipt = json.loads(bundle.read("build-receipt.json"))
    if receipt["source_commit"] != commit or receipt["sdk_version"] != SDK_VERSION:
        raise ValueError("The SDK delivery receipt does not match this source commit and version")
    return receipt | {"artifact_id": artifact_id, "zip_sha256": digest,
                      "manifest_sha256": hashlib.sha256(index).hexdigest()}


def upload_asset(repository, endpoint, tag, release, path, digest):
    asset = release_asset(release, path.name)
    if asset and asset["state"] == "starter" and asset["size"] == 0:
        run("gh", "api", "--method", "DELETE", f"{endpoint}/releases/assets/{asset['id']}")
        asset = None
    if not asset:
        run("gh", "release", "upload", tag, path, "--repo", repository)
        release = release_for_tag(endpoint, tag)
        asset = release_asset(release, path.name)
    verify_asset(asset, path, digest)
    return release


def release_notes(archive):
    abis = ANDROID["abis"]
    reports = {}
    with ZipFile(archive) as bundle:
        if json.loads(bundle.read("sources.lock.json")) != LOCK:
            raise ValueError("The assembled SDK does not match the current version and source lock")
        coverage = json.loads(bundle.read("coverage.json"))
        if len(abis) != 4 or set(coverage) != set(abis):
            raise ValueError("The release SDK must contain all four Android ABIs")
        for abi in abis:
            report = json.loads(bundle.read(f"{abi}/audit/link-audit.json"))
            if set(coverage[abi]) != set(LOCK["sources"]) or (
                report["abi"], report["status"], report["api"], report["ndk_revision"],
            ) != (abi, "passed", ANDROID["api"], ANDROID["ndk_revision"]):
                raise ValueError(f"{abi}: the complete SDK and a passing link audit are required")
            page = 16384 if abis[abi]["elf_class"] == "ELF64" else 4096
            if report["page_size"] != page or not report["gnu_relro"] or any(
                segment["end_address"] % page for segment in report["gnu_relro"]
            ):
                raise ValueError(f"{abi}: the SDK requires aligned GNU_RELRO")
            reports[abi] = report

        abi = next(iter(abis))
        builds = {}
        for component in LOCK["sources"]:
            receipt = json.loads(
                bundle.read(f"{abi}/android-native-deps-{component}-{abi}/source-build.json")
            )
            builds[component] = receipt["build"]

    def flags(options, *keys):
        return "、".join(
            f"`{key}={str(options[key]).lower() if isinstance(options[key], bool) else options[key]}`"
            for key in keys
        )

    angle = flags(builds["angle"]["gn_args"], "angle_enable_gl", "angle_enable_vulkan")
    skia = flags(builds["skia"]["gn_args"], "skia_use_gl", "skia_use_system_harfbuzz",
                 "skia_use_system_icu", "skia_use_partition_alloc")
    harfbuzz = flags(builds["harfbuzz"]["cmake_args"], "HB_BUILD_SUBSET", "HB_HAVE_ICU",
                     "HB_HAVE_FREETYPE")
    icu = "、".join(
        f"`{option}`" for option in builds["icu"]["target_configure"]
        if option in ("--enable-static", "--disable-shared", "--with-data-packaging=static")
    )
    alignment = "、".join(
        f"`{abi}` {min(reports[abi]['load_segment_alignment']) // 1024} KiB"
        for abi, settings in abis.items() if settings["elf_class"] == "ELF64"
    )
    names = "、".join(f"`{abi}`" for abi in abis)
    return (
        f"**SDK 版本** `v{SDK_VERSION}`\n\n"
        f"**支持的 ABI** {names}\n\n"
        f"**NDK 与原生 API** NDK `{ANDROID['ndk_revision']}`"
        f"，API `{ANDROID['api']}`\n\n"
        "## 编译配置\n\n"
        f"- Release 构建，提供 PIC 静态库（`.a`），使用 Android NDK libc++。"
        f"64 位 PT_LOAD 和 GNU_RELRO 按 {alignment} 验收，32 位按 4 KiB 验收。\n"
        f"- **ANGLE** EGL/GLES 静态入口，使用固定 Chromium Clang 和 Android NDK sysroot。{angle}。\n"
        f"- **Skia** Ganesh GLES，使用独立构建的 HarfBuzz 和 ICU。{skia}。\n"
        f"- **HarfBuzz** 核心库及字体子集库。{harfbuzz}。\n"
        f"- **ICU {LOCK['reference']['icu_upstream_release']}** 通用库、国际化库和 Unicode 数据。{icu}。\n"
    )


def publish(repository, commit, artifact_id, digest):
    tag = f"v{SDK_VERSION}"
    filename = f"android-native-deps-sdk-{tag}.zip"
    receipt_name = f"android-native-deps-sdk-{tag}.receipt.json"
    endpoint = f"repos/{repository}"
    release = release_for_tag(endpoint, tag)
    asset = release_asset(release, filename) if release else None
    receipt_asset = release_asset(release, receipt_name) if release else None
    if release and not release["draft"] and all(
        entry and entry["state"] == "uploaded" and entry["size"] > 0 for entry in (asset, receipt_asset)
    ):
        print(f"Reusing published SDK {tag}: {release['html_url']}", flush=True)
        return

    pinned = tag_commit(endpoint, tag)
    if pinned and pinned != commit:
        raise ValueError(f"{tag} points to {pinned}, but the SDK was built from {commit}")
    if release and (release["prerelease"] or (not pinned and (
        not release["draft"] or release["target_commitish"] != commit
    ))):
        raise ValueError(f"{tag} does not describe a release for SDK source {commit}")

    with TemporaryDirectory(prefix="android-sdk-release-") as directory:
        archive = Path(directory) / filename
        with archive.open("wb") as output:
            subprocess.run(["gh", "api", f"{endpoint}/actions/artifacts/{artifact_id}/zip"],
                           stdout=output, check=True)
        if sha256(archive) != digest:
            raise ValueError("The downloaded SDK ZIP does not match the assembled artifact SHA-256")
        receipt = Path(directory) / receipt_name
        write_json(receipt, delivery_receipt(archive, commit, artifact_id, digest))
        receipt_digest = sha256(receipt)
        notes = Path(directory) / "notes.md"
        notes.write_text(release_notes(archive), encoding="utf-8")

        if not release:
            run("gh", "release", "create", tag, "--repo", repository, "--target", commit,
                "--title", f"Android Native Dependencies SDK {tag}", "--notes-file", notes, "--draft")
            # The release list may briefly omit a successfully created draft.
            release = release_for_tag(endpoint, tag, wait=True)
            if not release or not release["draft"] or (not pinned and release["target_commitish"] != commit):
                raise ValueError(f"Expected a draft release for {tag} at {commit}")

        release = upload_asset(repository, endpoint, tag, release, archive, digest)
        upload_asset(repository, endpoint, tag, release, receipt, receipt_digest)

        run("gh", "release", "edit", tag, "--repo", repository, "--notes-file", notes, "--draft=false")
        published = release_for_tag(endpoint, tag)
        if (not published or published["draft"] or tag_commit(endpoint, tag) != commit or
                published["body"].strip() != notes.read_text(encoding="utf-8").strip()):
            raise ValueError(f"Could not verify the published release for {tag}")
        verify_asset(release_asset(published, filename), archive, digest)
        verify_asset(release_asset(published, receipt_name), receipt, receipt_digest)
        print(f"Published SDK {tag}: {published['html_url']}", flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("artifact_id", type=int)
    parser.add_argument("artifact_digest")
    args = parser.parse_args()
    digest = args.artifact_digest.removeprefix("sha256:").lower()
    if args.artifact_id <= 0 or not re.fullmatch(r"[0-9a-f]{64}", digest):
        parser.error("the assembled SDK artifact ID and SHA-256 digest are required")
    publish(os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_SHA"], args.artifact_id, digest)


if __name__ == "__main__":
    main()
