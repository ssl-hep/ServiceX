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
from flask import current_app

from servicex_app.decorators import auth_required
from servicex_app.models import Dataset, LogMessage
from servicex_app.resources.log_query import InvalidLogQuery, LogQuery
from servicex_app.resources.servicex_resource import ServiceXResource


class DatasetLogs(ServiceXResource):
    """
    The DID finder's log records for a dataset, which is where the reason for a
    transform's Bad Dataset status lives. Takes the same parameters as
    TransformationLogs.
    """

    @auth_required
    def get(self, dataset_id):
        dataset = Dataset.find_by_id(dataset_id)
        if not dataset:
            msg = f"Dataset not found with id: {dataset_id}"
            current_app.logger.error(msg, extra={"dataset_id": dataset_id})
            return {"message": msg}, 404

        try:
            log_query = LogQuery.from_request()
        except InvalidLogQuery as exc:
            return {"message": str(exc)}, 400

        query = LogMessage.for_dataset(dataset.id, **log_query.filters)
        return {"dataset_id": dataset.id, **log_query.page_of(query)}
