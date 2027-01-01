"""Run the generated scripts as the science container does, with a stand-in for EWKit."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from ewkit_code_generator.request_translator import EWKitTranslator

# As much of EWKit's EWRunScript as ewkit_run.py relies on
EWRUNSCRIPT = """
import argparse, json, os, sys

class EWRunScript:
    def __init__(self):
        import logging
        self.logger = logging.getLogger("fake")
        parser = argparse.ArgumentParser()
        for name in ("--input-list", "--text-config", "--output-name", "--max-events",
                     "--analysis"):
            parser.add_argument(name)
        for name in ("--merge-output-files", "--doSys", "--noSys"):
            parser.add_argument(name, action="store_true")
        self.args = parser.parse_args()

    def modifyParserArguments(self):
        if self.args.analysis:
            self.args.text_config = "the image's"

    def setup(self):
        if os.environ.get("FAKE_MODE") != "old release":
            self.modifyParserArguments()

    def run(self):
        self.setup()
        mode = os.environ.get("FAKE_MODE")
        if mode == "fail":
            sys.exit(3)
        if mode == "no output":
            return
        seen = vars(self.args)
        seen["input"] = open(seen["input_list"]).read()
        seen["config"] = open(seen["text_config"]).read()
        seen["files"] = sorted(os.listdir(os.path.dirname(seen["text_config"])))
        with open(seen["output_name"] + ".root", "w") as out:
            json.dump(seen, out)
"""


@pytest.fixture
def run(tmp_path):
    fake = tmp_path / "fake"
    for module, text in {
        "AnaAlgorithm/Logging.py": "import logging\n",
        "EWKit/EWRunScript.py": EWRUNSCRIPT,
    }.items():
        (fake / module).parent.mkdir(parents=True)
        (fake / module).write_text(text)

    query = {
        "analysis": "SleptonWjetFF",
        "config": "Extend: ../CompressedSleptons/config.yaml\na: 1\n",
        "base_config": "b: 1\n",
        "systematics": False,
    }
    generated = EWKitTranslator().generate_code(json.dumps(query), str(tmp_path))

    def run(mode="", output_format="root-file"):
        output = tmp_path / "out.root"
        process = subprocess.run(
            [
                sys.executable,
                str(Path(generated.output_dir, "transform_single_file.py")),
                "root://site//file.root",
                str(output),
                output_format,
            ],
            env={"PYTHONPATH": str(fake), "FAKE_MODE": mode, "TMPDIR": str(tmp_path)},
            capture_output=True,
            text=True,
        )
        assert not list(tmp_path.glob("ewkit_*"))  # leaves nothing behind
        return process, output

    return run


def test_success(run):
    process, output = run()
    assert process.returncode == 0, process.stderr
    seen = json.loads(output.read_text())
    assert seen["input"] == "root://site//file.root\n"
    # Both the request's config and the analysis's name
    assert seen["config"] == "Extend: base_config.yaml\na: 1\n"
    assert seen["analysis"] == "SleptonWjetFF"
    assert seen["files"] == ["base_config.yaml", "config.yaml", "input.txt"]
    assert seen["noSys"] and not seen["doSys"]


@pytest.mark.parametrize(
    "arguments, message",
    [
        ({"mode": "fail"}, "ERROR: EWKit ended with 3"),
        ({"mode": "old release"}, "AnalysisBase is too old for EWKit"),
        ({"mode": "no output"}, "wrote no output.root"),
        ({"output_format": "parquet"}, "EWKit writes root-file, not parquet"),
    ],
)
def test_failures(run, arguments, message):
    process, output = run(**arguments)
    assert process.returncode != 0
    assert message in process.stderr
    assert not output.exists()
