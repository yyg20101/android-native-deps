from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil

from audit import check_bundle
from common import ANDROID, LOCK, ROOT, SDK_VERSION, files_under, manifest, write_json


def assemble(input_dir, output):
    output.mkdir()
    coverage = {}
    for abi in ANDROID["abis"]:
        audit = input_dir / f"android-native-deps-audit-{abi}"
        report = json.loads((audit / "link-audit.json").read_text())
        if (report["abi"], report["api"], report["ndk_revision"], report["status"]) != (
            abi, ANDROID["api"], ANDROID["ndk_revision"], "passed",
        ):
            raise ValueError(f"{abi}: a passing link audit for the pinned configuration is required")
        abi_output = output / abi
        abi_output.mkdir()
        coverage[abi] = {}
        for component in LOCK["sources"]:
            package = input_dir / f"android-native-deps-{component}-{abi}"
            receipt = check_bundle(package, component, abi)
            coverage[abi][component] = {
                "archives": receipt["archives"],
                "reproducible": receipt["reproduction"]["identical"],
            }
            shutil.move(package, abi_output / package.name)
        shutil.move(audit, abi_output / "audit")

    (output / "README.md").write_text(
        f"# Android native dependencies SDK v{SDK_VERSION}\n\n"
        f"Android NDK {ANDROID['ndk_revision']} · Minimum native API {ANDROID['api']}.\n\n"
        "Open the directory for the Android ABI you are building. Each component directory contains "
        "its static archives, headers, notices and checksums. Open audit/README.md in that ABI "
        "directory for the complete link example and ELF results. The application selects one "
        "compatible libc++ runtime when it links its shared libraries.\n\n"
        "coverage.json identifies the archives and the result of the two clean builds for each target.\n"
    )
    shutil.copy2(ROOT / "sources.lock.json", output)
    shutil.copy2(ROOT / "licenses.lock.json", output)
    write_json(output / "coverage.json", coverage)
    if run_id := os.environ.get("GITHUB_RUN_ID"):
        repository = os.environ["GITHUB_REPOSITORY"]
        write_json(output / "build-receipt.json", {
            "sdk_version": SDK_VERSION,
            "source_commit": os.environ["GITHUB_SHA"],
            "workflow_commit": os.environ["GITHUB_WORKFLOW_SHA"],
            "run_attempt": int(os.environ["GITHUB_RUN_ATTEMPT"]),
            "run_url": f"{os.environ['GITHUB_SERVER_URL']}/{repository}/actions/runs/{run_id}",
        })
    checksums = manifest(output, files_under(output))
    (output / "SHA256SUMS").write_text("".join(f"{digest}  {name}\n" for name, digest in checksums.items()))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("bundles", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    assemble(args.bundles, args.output)


if __name__ == "__main__":
    main()
