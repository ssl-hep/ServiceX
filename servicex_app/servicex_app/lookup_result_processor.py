# Copyright (c) 2019-25, IRIS-HEP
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

from flask import current_app
from .celery import server_tasks
from .models import TransformRequest, DatasetFile
from typing import List, Optional


class LookupResultProcessor:
    def add_files_to_processing_queue(
        self, request: TransformRequest, files: Optional[List[DatasetFile]] = None
    ):
        if files is None:
            files = request.all_files
        if request.status.is_complete:
            current_app.logger.debug(
                "Rejecting file addition request, request is canceled",
                extra={"task_id": server_tasks.celery_task_name(request.request_id)},
            )
            return

        server_tasks.add_files_to_processing_queue.delay(
            request.to_json(),
            files=[file.to_json() for file in files],
        )

        # The broker accepted the dispatch task. Worker pickup is a separate
        # event, and can race this log entry on a fast worker.
        if current_app.config.get("TRANSFORMER_VECTOR_ENABLED"):
            for file in files:
                current_app.logger.info(
                    "Submitted file for processing.",
                    extra={"request_id": request.request_id, "file_id": file.id},
                )
