# Copyright (c) 2024, IRIS-HEP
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
from datetime import datetime
from typing import List

from flask import request, current_app
from sqlalchemy import select, exists
from sqlalchemy.orm import Session

from servicex_app import ObjectStoreManager
from servicex_app.models import (
    TransformRequest,
    Dataset,
    db,
    LogMessage,
    DatasetFile,
)
from servicex_app.resources.servicex_resource import ServiceXResource
from ...celery import server_tasks


class DataLifecycleOps(ServiceXResource):
    @classmethod
    def make_api(cls, object_store_manager):
        cls.object_store = object_store_manager

    @property
    def max_desired_cache_size(self):
        value = current_app.config.get("MAX_DESIRED_TRANSFORM_CACHE_SIZE")
        if not value:
            return None
        value = value.strip().lower()
        if value.endswith("pb"):
            return int(float(value[:-2]) * 1024**5)
        elif value.endswith("tb"):
            return int(float(value[:-2]) * 1024**4)
        elif value.endswith("gb"):
            return int(float(value[:-2]) * 1024**3)
        elif value.endswith("mb"):
            return int(float(value[:-2]) * 1024**2)
        else:
            return int(value)

    def post(self):
        """
        Clear out old transform requests by timestamp and extends the date range to
        bring the total cache size down to the desired size.

        Also deletes orphaned datasets.

        Request Args:
            cutoff_timestamp: ISO formatted datetime string.
        """

        cutoff_timestamp = datetime.fromisoformat(request.args["cutoff_timestamp"])

        server_tasks.data_lifecycle_task.delay(
            cutoff_timestamp,
            self.max_desired_cache_size,
            self.object_store.get_config(),
        )

        return {}
