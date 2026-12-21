# Copyright (c) 2026, IRIS-HEP
# All rights reserved.
#
# Redistribution and use in source and binary forms, with or without
# modification, are permitted provided that the following conditions are met:
#
# * Redistributions of source code must retain the above copyright notice, this
#   list of conditions and the following disclaimer.
#
# * Redistributions in binary form must reproduce the above copyright notice,
#   this list of conditions and the following disclaimer in the documentation
#   and/or other materials provided with the distribution.
#
# * Neither the name of the copyright holder nor the names of its
#   contributors may be used to endorse or promote products derived from
#   this software without specific prior written permission.
#
# THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
# AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
# IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE
# DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE LIABLE
# FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL
# DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR
# SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER
# CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY,
# OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE
# OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.
import re
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from flask import current_app

from servicex_app.models import TransformRequest
from servicex_app.resources.servicex_resource import ServiceXResource

# A directory this new may belong to a submit whose request row isn't committed yet.
GRACE_PERIOD = timedelta(hours=1)
# What the code generator names a directory: <request_id>, or <request_id>.tmp-<uuid>
# while it writes. Anything else on the volume (lost+found, say) is left alone.
REQUEST_DIR = re.compile(r"^[A-Za-z0-9_-]+$")
TMP_DIR = re.compile(r"^[A-Za-z0-9_-]+\.tmp-[A-Za-z0-9-]+$")


class CleanupKubernetesResources(ServiceXResource):
    @classmethod
    def make_api(cls):
        return cls

    def post(self):
        """Delete generated-code directories whose request is over. The
        orchestrator deletes a request's pilot Jobs and directory when the request
        finishes; this catches directories whose request never got that far (a
        submit that failed after code generation) and ones a code generator left
        half-written. The body's `maxAge` is accepted and ignored."""
        root = current_app.config.get("GENERATED_CODE_ROOT")
        if not root:
            current_app.logger.info(
                "Kubernetes reaper: GENERATED_CODE_ROOT is not set, nothing to sweep"
            )
            return

        now = datetime.now(tz=timezone.utc)
        logging_message = ["Kubernetes reaper report"]
        try:
            for entry in sorted(Path(root).iterdir()):
                if not entry.is_dir() or entry.is_symlink():
                    continue
                modified = datetime.fromtimestamp(entry.stat().st_mtime, timezone.utc)
                if now - modified < GRACE_PERIOD:
                    continue
                reason = _stale_reason(entry.name)
                if reason:
                    logging_message.append(f"Deleting {entry.name}: {reason}")
                    shutil.rmtree(entry, ignore_errors=True)
        except Exception as e:
            logging_message.append(str(e))
            current_app.logger.warning("\n".join(logging_message))
        else:
            current_app.logger.info("\n".join(logging_message))


def _stale_reason(name: str) -> Optional[str]:
    """Why the directory can go, or None to keep it."""
    if TMP_DIR.match(name):
        return "left half-written by a code generator"
    if not REQUEST_DIR.match(name):
        return None
    request = TransformRequest.query.filter_by(request_id=name).one_or_none()
    if request is None:
        return "no such request"
    if request.status.is_complete:
        return f"request is {request.status.string_name}"
    return None
