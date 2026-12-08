from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys


def main():
    command = sys.argv[1:]
    inputs = [argument for argument in command[1:] if not argument.startswith("-")
              and Path(argument).suffix in {".c", ".cc", ".cpp", ".cxx", ".C", ".S", ".s"}]
    if "-c" not in command or not inputs:
        return subprocess.call(command)
    source = Path(inputs[-1]).resolve()
    output = Path(command[command.index("-o") + 1] if "-o" in command else source.with_suffix(".o").name).resolve()
    path = Path(os.environ["SDK_CC_RECEIPTS"]) / hashlib.sha256(os.fsencode(output)).hexdigest()
    if "-MF" in command:
        depfile = Path(command[command.index("-MF") + 1]).resolve()
    else:
        depfile = path.with_suffix(".d")
        command.extend(("-MD", "-MF", str(depfile)))
    subprocess.run(command, check=True)
    dependencies = [str(source)]
    if depfile.is_file():
        rule = depfile.read_text().replace("\\\n", " ").splitlines()[0]
        dependencies.extend(str(Path(value).resolve()) for value in shlex.split(rule.split(":", 1)[1]))
    path.with_suffix(".json").write_text(json.dumps({
        "object": str(output), "source": str(source), "inputs": list(dict.fromkeys(dependencies)),
        "command": shlex.join(command),
    }) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
