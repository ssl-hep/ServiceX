# Copyright (c) 2025, IRIS-HEP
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

from celery import group, shared_task, current_app
from celery.utils.log import get_task_logger
from celery.signals import celeryd_after_setup
from ..celery_task_router import route_task
from functools import lru_cache
import os
from datetime import datetime
from servicex_app.models import (
    TransformRequest,
    Dataset,
    db,
    LogMessage,
    DatasetFile,
)
from servicex_app.object_store_manager import ObjectStoreManager
from flask_sqlalchemy.session import Session
from sqlalchemy import select, exists
from sqlalchemy.orm.scoping import scoped_session

logger = get_task_logger(__name__)


def celery_task_name(request_id):
    return f"transformer-{request_id}.transform_file"


@lru_cache
def advertised_endpoint():
    return f"http://{os.environ['INSTANCE_NAME']}-servicex-app:8000/"


@celeryd_after_setup.connect
def setup_routing(sender, instance, **kwargs):
    instance.app.conf.task_routes = (route_task,)


@shared_task
def add_files_to_processing_queue(request, files):
    from ..models import TransformStatus

    if TransformStatus.status_from_string(request["status"]).is_complete:
        logger.debug(
            "Rejecting file addition request, request is canceled",
            extra={"task_id": celery_task_name(request["request_id"])},
        )
        return

    tasks = group(
        [
            current_app.signature(
                "transformer_sidecar.transform_file",
                kwargs={
                    "request_id": request["request_id"],
                    "file_id": file_record["id"],
                    "paths": file_record["paths"].split(","),
                    "service_endpoint": advertised_endpoint()
                    + "servicex/internal/transformation/"
                    + request["request_id"],
                    "result_destination": request["result-destination"],
                    "result_format": request["result-format"],
                },
            )
            for file_record in files
        ]
    )
    tasks.apply_async()

    logger.info(
        "Added files to processing queue",
        extra={
            "num_files": len(files),
            "task_id": celery_task_name(request["request_id"]),
            "request_id": request["request_id"],
        },
    )


def _delete_expired_transforms(
    session: scoped_session[Session],
    object_store,
    cutoff_timestamp: datetime,
) -> list[str]:
    deleted_log = []

    with session.begin():
        expired_transforms = (
            session.query(TransformRequest)
            .filter(TransformRequest.submit_time <= cutoff_timestamp)
            .all()
        )

    for transform in expired_transforms:
        with session.begin():
            purged_logs = transform.purge(session, object_store)

            deleted_log.append(
                f"{transform.submitter_name} - {transform.request_id}: "
                f"{transform.title} ({purged_logs} log records)"
            )
    return deleted_log


def _delete_orphaned_datasets(session: scoped_session[Session]):
    deleted_datasets = []

    with session.begin():
        # Use a subquery to find the transforms that are using this dataset
        subquery = select(1).where(TransformRequest.did_id == Dataset.id)

        # And then use ~exist to narrow down to the datasets that are not being used
        query = select(Dataset).where(~exists(subquery))
        orphaned_datasets = session.execute(query).scalars().all()

    for dataset in orphaned_datasets:
        with session.begin():
            session.query(DatasetFile).filter_by(dataset_id=dataset.id).delete()

            # Delete the DID finder log records for this dataset
            purged_logs = LogMessage.delete_by_dataset_id(
                dataset.id, session=session
            )

            session.delete(dataset)

            deleted_datasets.append(
                f"{dataset.name} - {dataset.id} ({purged_logs} log records)"
            )

    return deleted_datasets


@shared_task
def data_lifecycle_task(cutoff_timestamp: datetime,
                        max_desired_cache_size: int | None,
                        object_store_config: dict[str, str]):
    """
    Clear out old transform requests by timestamp and extends the date range to
    bring the total cache size down to the desired size.

    Also deletes orphaned datasets.

    Request Args:
        cutoff_timestamp: datetime
        max_desired_cache_size: int
    """
    object_store = ObjectStoreManager.from_config(object_store_config, logger=logger)

    with db.session.begin():
        # See how many bytes are currently in the cache
        total_bytes = TransformRequest.total_cache_size()

        # How much do we need to delete to bring the cache size down to the desired size?
        # Note, the desired size may be less than the current cache size. Don't go negative!
        if max_desired_cache_size is None:
            bytes_to_delete = 0
        else:
            bytes_to_delete = max(total_bytes - max_desired_cache_size, 0)

        # Find the last request needed to bring the cache size down to the desired size
        if bytes_to_delete:
            cache_size_timestamp = (
                TransformRequest.latest_request_to_accumulated_cache_size(
                    bytes_to_delete
                )
            )
        else:
            cache_size_timestamp = None

        # Extend the time range to include requests needed to bring the
        # cache size down to the desired size
        if cache_size_timestamp:
            cutoff_timestamp = min(cutoff_timestamp, cache_size_timestamp)

    logger.info(
        f"Data lifecycle ops request using {cutoff_timestamp.isoformat()} Timestamp "
        f"to reduce by {bytes_to_delete}"
    )

    deleted_log = _delete_expired_transforms(
        session=db.session,
        object_store=object_store,
        cutoff_timestamp=cutoff_timestamp,
    )

    if deleted_log:
        logger.info(
            "Deleted expired transforms", extra={"deleted": deleted_log}
        )
    else:
        logger.info("No expired transforms found")

    # Now let's see if there are any orphaned datasets and delete them
    deleted_datasets = _delete_orphaned_datasets(db.session)

    if deleted_datasets:
        logger.info(
            "Deleted orphaned datasets", extra={"deleted": deleted_datasets}
        )
    else:
        logger.info("No orphaned datasets found")

    with db.session.begin():
        after_cache_size = TransformRequest.total_cache_size()

    logger.info(
        f"Total bytes before delete: {total_bytes}, after delete: {after_cache_size}"
    )
