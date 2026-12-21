"""The shared volume that holds each request's generated transformer code (plan §4.5).

The code generator writes one directory per request under the volume root:

    <root>/<request_id>/
        generated/        # the code, mounted read-only at /generated in the pilot
        generated.zip     # the same files zipped, for backends that ship a file

`PoolSpec.generated_code_dir` is `<request_id>`, relative to the root. The
orchestrator mounts the volume too, so it can delete a request's directory when the
request ends.
"""

import re
import shutil
from pathlib import Path

# Where the science container finds the code; generated code and the science command
# use this absolute path.
GENERATED_CODE_MOUNT = "/generated"
CODE_SUBDIR = "generated"

# The directory name is joined into a path, so allow nothing that could leave the root.
_DIR_NAME = re.compile(r"^[A-Za-z0-9_-]+$")


def check_dir_name(generated_code_dir: str) -> str:
    if not _DIR_NAME.match(generated_code_dir):
        raise ValueError(f"Bad generated-code directory name: {generated_code_dir!r}")
    return generated_code_dir


def code_sub_path(generated_code_dir: str) -> str:
    """The pilot's subPath on the volume: the request's unpacked code."""
    return f"{check_dir_name(generated_code_dir)}/{CODE_SUBDIR}"


def delete_request_code(root: str, generated_code_dir: str) -> bool:
    """Delete the request's directory. Returns False if it was already gone."""
    path = Path(root) / check_dir_name(generated_code_dir)
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        return False
    return True
