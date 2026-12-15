# Copyright (c) 2022, IRIS-HEP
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
from pathlib import Path
import re

from transformer_sidecar.transformer_stats import TransformerStats

ORIGIN_TIMEOUT = "XRootD [3007] no reply from origin"
HTTPS_REJECTED = "XRootD [3000] unsupported scheme: https"


class AODStats(TransformerStats):
    def __init__(self, log_path: Path):
        super().__init__(log_path)

        # First see if the total events processed is printed
        range_matches = re.findall(r"Processing events 0-(\d+) in file", self.log_body)
        if range_matches:
            self.total_events = int(range_matches[-1])
        else:
            # Fallback: "Processed N events" is a periodic progress marker
            progress_matches = re.findall(r"Processed (\d+) events", self.log_body)
            if progress_matches:
                self.total_events = max(int(m) for m in progress_matches)

        # Only promote known server responses. The rest of a line can
        # contain a signed URL, so never copy it into the error summary.
        for line in self.log_body.splitlines():
            if "TNetXNGFile::" not in line:
                continue
            if "[3007] no reply from origin" in line:
                self.error_info = ORIGIN_TIMEOUT
            elif "[3000] unsupported scheme: https" in line:
                self.error_info = HTTPS_REJECTED

        # Look for incorrect property names
        matches = re.findall(
            r"error: ('[^']+') has no member named ('[^']+'); did you mean ('[^']+')?",
            self.log_body,
        )
        if matches:
            err = matches[0]
            self.error_info = (
                f"Property naming error: {err[0]} has not member named {err[1]};"
                f" did you mean {err[2]}"
            )
