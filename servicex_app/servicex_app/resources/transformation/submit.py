# Copyright (c) 2019, IRIS-HEP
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
import json
import os
import uuid
from datetime import datetime, timezone
from typing import Optional, List, Tuple

from flask import current_app
from flask_restful import reqparse

from servicex_app.dataset_manager import DatasetManager
from servicex_app.decorators import auth_required
from servicex_app.did_parser import DIDParser
from servicex_app.models import TransformRequest, db, TransformStatus
from servicex_app.resources.servicex_resource import ServiceXResource
from werkzeug.exceptions import BadRequest


def _validate_custom_docker_image(image_name: str) -> bool:
    allowed_image_prefixes_json = os.environ.get("ALLOWED_IMAGE_PREFIXES")

    try:
        allowed_image_prefixes: list = json.loads(allowed_image_prefixes_json)
        assert isinstance(allowed_image_prefixes, list)
    except (json.JSONDecodeError, TypeError, AssertionError):
        raise ValueError("ALLOWED_IMAGE_PREFIXES is improperly configured")

    for prefix in allowed_image_prefixes:
        if image_name.startswith(prefix):
            return True

    raise ValueError(
        f"Custom Docker image '{image_name}' does not match any allowed prefix"
    )


def _unsupported_destination(destination: str, config: dict) -> Optional[str]:
    """Why this deployment's transformer pilots can't write to the destination, or None.

    HTCondor pilots run outside the cluster, so they can't mount the volume. They write
    to a directory of the pool instead, if the site has set one."""
    if config.get("WORKER_BACKEND") != "htcondor":
        return None
    if destination == TransformRequest.VOLUME_DEST:
        if not config.get("HTCONDOR_RESULTS_DIR"):
            return (
                "This ServiceX runs its transformers on HTCondor, which can't write to "
                "a volume. Use result-destination: object-store"
            )
    elif not config.get("OBJECT_STORE_ENABLED"):
        return "This ServiceX has no object store. Use result-destination: volume"
    return None


class SubmitTransformationRequest(ServiceXResource):
    @classmethod
    def make_api(
        cls,
        object_store,
        code_gen_service,
        docker_repo_adapter,
        temporal_adaptor,
    ):
        cls.temporal_adaptor = temporal_adaptor
        cls.object_store = object_store
        cls.code_gen_service = code_gen_service
        cls.docker_repo_adapter = docker_repo_adapter

        cls.parser = reqparse.RequestParser()
        cls.parser.add_argument(
            "title", help="Optional title for this request (max 128 chars)"
        )
        cls.parser.add_argument(
            "did", help="Dataset Identifier. Provide this or file-list"
        )
        cls.parser.add_argument(
            "file-list",
            type=list,
            default=[],
            location="json",
            help="Static list of Root Files. Provide this or Dataset Identifier.",
        )
        cls.parser.add_argument(
            "client-version",
            type=str,
            default="unknown",
            location="json",
            help="The client-version submitting the transformation.",
        )
        cls.parser.add_argument("selection", help="Query string")
        cls.parser.add_argument("codegen")
        cls.parser.add_argument("tree-name")
        cls.parser.add_argument("workers", type=int, default=1)
        cls.parser.add_argument(
            "result-destination",
            required=True,
            choices=[TransformRequest.OBJECT_STORE_DEST, TransformRequest.VOLUME_DEST],
        )
        cls.parser.add_argument(
            "result-format",
            choices=["parquet", "root-file", "root-rntuple"],
            default="parquet",
        )
        return cls

    def _initialize_dataset_manager(
        self,
        did: Optional[str],
        file_list: Optional[List[str]],
        request_id: str,
        config: dict,
    ) -> Tuple[DatasetManager, str]:
        """Find or create the dataset. Returns it with its DID scheme ("user" for a
        file list)."""

        # did xor file_list
        if bool(did) == bool(file_list):
            raise BadRequest("Must provide did or file-list but not both")

        if did:
            parsed_did = DIDParser(
                did, default_scheme=config["DID_FINDER_DEFAULT_SCHEME"]
            )
            if parsed_did.scheme not in config["VALID_DID_SCHEMES"]:
                msg = f"DID scheme is not supported: {parsed_did.scheme}"
                raise BadRequest(msg)

            return (
                DatasetManager.from_did(
                    parsed_did,
                    logger=current_app.logger,
                    db=db,
                    extras={"request_id": request_id},
                ),
                parsed_did.scheme,
            )
        else:  # no dataset, only a list of files given
            return (
                DatasetManager.from_file_list(
                    file_list,
                    logger=current_app.logger,
                    db=db,
                    extras={"request_id": request_id},
                ),
                "user",
            )

    @auth_required
    def post(self):
        # The general strategy is to do as much as possible before starting the DB
        # transaction, so we don't hold the lock too long.
        request_id = str(
            uuid.uuid4()
        )  # make sure we have a request id for all messages
        try:
            try:
                args = self.parser.parse_args()
            except BadRequest as bad_request:
                msg = f"The json request was malformed: {str(bad_request)}"
                current_app.logger.error(msg, extra={"request_id": request_id})
                return {"message": msg}, 400

            config = current_app.config

            msg = _unsupported_destination(args["result-destination"], config)
            if msg:
                current_app.logger.error(msg, extra={"request_id": request_id})
                return {"message": msg}, 400

            did = args.get("did")
            file_list = args.get("file-list")
            user_codegen_name = args.get("codegen")
            client_version = args.get("client-version")

            code_gen_image_name = config["CODE_GEN_IMAGES"].get(user_codegen_name, None)

            if not code_gen_image_name:
                msg = f"Invalid Codegen Image Passed in Request: {user_codegen_name}"
                current_app.logger.error(msg, extra={"request_id": request_id})
                return {"message": msg}, 500

            # The first thing to do is make sure the requested selection is correct
            # and can generate the requested code.
            (
                generated_code_dir,
                codegen_transformer_image,
                transformer_language,
                transformer_command,
            ) = self.code_gen_service.generate_code_for_selection(
                selection_string=args["selection"],
                request_id=request_id,
                user_codegen_name=user_codegen_name,
            )

            _validate_custom_docker_image(codegen_transformer_image)

            # Check to make sure the transformer docker image actually exists (if enabled)
            if config["TRANSFORMER_VALIDATE_DOCKER_IMAGE"]:
                if not self.docker_repo_adapter.check_image_exists(
                    codegen_transformer_image
                ):
                    msg = f"Requested transformer docker image doesn't exist: {codegen_transformer_image}"  # noqa: E501
                    current_app.logger.error(msg, extra={"request_id": request_id})
                    return {"message": msg}, 500

            # If the user has requested an object store destination, now is the time
            # to create a bucket named after the request id
            if (
                self.object_store
                and args["result-destination"] == TransformRequest.OBJECT_STORE_DEST
            ):
                self.object_store.create_bucket(request_id)
                # TODO: need to check to make sure bucket was created
                # WHat happens if object-store and object_store is None?

            session = db.session
            with session.begin():
                # persist the Dataset record and obtain a committed DB ID.
                # This is flushed before the TransformRequest is created so that the
                # auto-increment dataset.id is assigned by the database.
                try:
                    dataset_manager, did_scheme = self._initialize_dataset_manager(
                        did, file_list, request_id, config
                    )
                except BadRequest as bad_request:
                    current_app.logger.error(
                        str(bad_request), extra={"request_id": request_id}
                    )
                    return {"message": str(bad_request)}, 400
                # Flush any new dataset ID
                db.session.flush()

                # create the TransformRequest referencing the now-persisted
                # Dataset ID.  Expired attributes on dataset_manager.dataset are lazy-loaded
                # within this transaction.
                user = self.get_requesting_user()

                request_rec = TransformRequest(
                    request_id=str(request_id),
                    title=args.get("title"),
                    did=dataset_manager.name,
                    did_id=dataset_manager.id,
                    submit_time=datetime.now(tz=timezone.utc),
                    submitted_by=user.id if user is not None else None,
                    selection=args["selection"],
                    tree_name=args["tree-name"],
                    result_destination=args["result-destination"],
                    result_format=args["result-format"],
                    workers=args["workers"],
                    status=TransformStatus.submitted,
                    app_version=self._get_app_version(),
                    code_gen_image=code_gen_image_name,
                    image=codegen_transformer_image,
                    transformer_language=transformer_language,
                    transformer_command=transformer_command,
                    generated_code_dir=generated_code_dir,
                    files=0,
                    files_completed=0,
                    files_failed=0,
                )

                session.add(request_rec)

                # A fresh DID needs a lookup. The request workflow's
                # DatasetLookupWorkflow runs it on the DID finder's Temporal worker.
                if dataset_manager.is_lookup_required:
                    dataset_manager.mark_lookup_started()
                    request_rec.status = TransformStatus.lookup
                elif dataset_manager.is_complete:
                    # The request workflow dispatches the cached files and writes
                    # requests.files.
                    current_app.logger.info(
                        "dataset already complete",
                        extra={"request_id": str(request_id)},
                    )
                    request_rec.status = TransformStatus.running
                else:
                    current_app.logger.info(
                        "another request received for dataset that is still being looked up ",
                        extra={"request_id": str(request_id)},
                    )
                    request_rec.status = TransformStatus.pending_lookup

            # Start the work independently of the state of the dataset.
            run_id = self.temporal_adaptor.start_transform_request(
                request_rec, did_scheme, config["TRANSFORMER_MAX_WORKERS"]
            )
            current_app.logger.info(
                f"Started workflow transform-{request_id} (run {run_id})",
                extra={"request_id": request_id},
            )

            current_app.logger.info(
                "Transformation request submitted!", extra={"request_id": request_id}
            )
            current_app.logger.info(
                f"Transformation submitted with client version: {client_version}",
                extra={"request_id": request_id},
            )
            return {"request_id": str(request_id)}
        except Exception as eek:
            current_app.logger.exception(
                "Got exception while submitting transformation request",
                extra={"request_id": request_id},
            )
            return {"message": f"Something went wrong ({str(eek)})"}, 500
