"""Run EWKit on one input file. ServiceX starts this in the science container, for each file:

    transform_single_file.py <input file or URL> <output path> <output format>

Any failure ends with a non-zero exit code, so that the file isn't counted as done.
"""

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

GENERATED = Path(__file__).resolve().parent


def transform_single_file(
    file_path: str, output_path: Path, output_format: str
) -> None:
    if output_format != "root-file":
        sys.exit(f"ERROR: EWKit writes root-file, not {output_format}")

    # A directory of its own in /tmp. The image may be read-only, EWKit writes beside its
    # config, and one pilot runs many files.
    with tempfile.TemporaryDirectory(prefix="ewkit_") as work_dir:
        work = Path(work_dir)
        for config in GENERATED.glob("*.yaml"):
            shutil.copyfile(config, work / config.name)
        (work / "input.txt").write_text(file_path + "\n")

        command = [
            sys.executable,
            str(GENERATED / "ewkit_run.py"),
            "--input-list",
            "input.txt",
            "--text-config",
            str(work / "config.yaml"),
            "--output-name",
            "output",
            *json.loads((GENERATED / "ewkit_options.json").read_text()),
        ]
        print("Running", " ".join(command), flush=True)
        status = subprocess.run(command, cwd=work).returncode
        if status != 0:
            sys.exit(f"ERROR: EWKit ended with {status}")

        output = work / "output.root"
        if not output.is_file() or output.stat().st_size == 0:
            sys.exit("ERROR: EWKit ended normally, but wrote no output.root")
        shutil.move(output, output_path)


if __name__ == "__main__":
    transform_single_file(sys.argv[1], Path(sys.argv[2]), sys.argv[3])
