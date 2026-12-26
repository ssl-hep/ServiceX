# Copyright (c) 2019-2025, IRIS-HEP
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
from flask import current_app as app

from servicex_app.resources.datasets.delete_dataset import DeleteDataset
from servicex_app.resources.datasets.get_all import AllDatasets
from servicex_app.resources.datasets.get_one import OneDataset
from servicex_app.resources.transformation.delete import DeleteTransform
from servicex_app.resources.internal.data_lifecycle_ops import DataLifecycleOps
from servicex_app.resources.internal.dataset_lifecycle_ops import DatasetLifecycleOps


def add_routes(
    api,
    transformer_manager,
    rabbit_mq_adaptor,
    object_store,
    code_gen_service,
    lookup_result_processor,
    docker_repo_adapter,
    celery_app,
):

    from servicex_app.resources.info import Info

    from servicex_app.resources.internal.add_file_to_dataset import AddFileToDataset
    from servicex_app.resources.internal.fileset_complete import FilesetComplete
    from servicex_app.resources.internal.fileset_error import FilesetError
    from servicex_app.resources.internal.transform_status import (
        TransformationStatusInternal,
    )
    from servicex_app.resources.internal.transformer_file_complete import (
        TransformerFileComplete,
    )
    from servicex_app.resources.internal.kubernetes_resource_cleanup import (
        CleanupKubernetesResources,
    )

    from servicex_app.resources.transformation.submit import SubmitTransformationRequest
    from servicex_app.resources.transformation.status import TransformationStatus
    from servicex_app.resources.transformation.cancel import CancelTransform
    from servicex_app.resources.transformation.cancel_all import CancelAllTransforms
    from servicex_app.resources.transformation.get_all import AllTransformationRequests
    from servicex_app.resources.transformation.get_one import TransformationRequest
    from servicex_app.resources.transformation.deployment import DeploymentStatus
    from servicex_app.resources.transformation.results import (
        TransformationResultsInsecure,
        TransformationResultsSecure,
    )
    from servicex_app.resources.transformation.file_urls import (
        FileURLGeneratorInsecure,
        FileURLGeneratorSecure,
    )

    from servicex_app.resources.users.all_users import AllUsers
    from servicex_app.resources.users.token_refresh import TokenRefresh
    from servicex_app.resources.users.accept_user import AcceptUser
    from servicex_app.resources.users.delete_user import DeleteUser
    from servicex_app.resources.users.pending_users import PendingUsers
    from servicex_app.resources.users.slack_interaction import SlackInteraction

    from servicex_app.web.home import home
    from servicex_app.web.about import about
    from servicex_app.web.monitor import monitor
    from servicex_app.web.logs import logs
    from servicex_app.web.sign_in import sign_in
    from servicex_app.web.sign_out import sign_out
    from servicex_app.web.auth_callback import auth_callback
    from servicex_app.web.user_dashboard import user_dashboard
    from servicex_app.web.global_dashboard import global_dashboard
    from servicex_app.web.view_profile import view_profile
    from servicex_app.web.edit_profile import edit_profile
    from servicex_app.web.api_token import api_token
    from servicex_app.web.servicex_file import servicex_file
    from servicex_app.web.file_activity import file_activity, file_activity_data
    from servicex_app.web.transformation_request import transformation_request
    from servicex_app.web.transformation_results import transformation_results
    from servicex_app.web.multiple_codegen_list import multiple_codegen_list
    from servicex_app.resources.users.bearer_token_exchange import (
        bearer_token_exchange,
        device_flow_info,
    )
    from servicex_app.web.datasets import datasets as datasets_page
    from servicex_app.web.dataset import dataset as dataset_page

    # Must be its own module to allow patching
    from servicex_app.web.create_profile import create_profile

    SubmitTransformationRequest.make_api(
        rabbitmq_adaptor=rabbit_mq_adaptor,
        object_store=object_store,
        code_gen_service=code_gen_service,
        lookup_result_processor=lookup_result_processor,
        docker_repo_adapter=docker_repo_adapter,
        transformer_manager=transformer_manager,
        celery_app=celery_app,
    )

    # Web Frontend Routes
    app.add_url_rule("/", "home", home)
    app.add_url_rule("/about", "about", about)
    app.add_url_rule("/monitor", "monitor", monitor)
    app.add_url_rule("/logs", "logs", logs)
    app.add_url_rule("/global-dashboard", "global-dashboard", global_dashboard)
    app.add_url_rule("/sign-in", "sign_in", sign_in)
    app.add_url_rule("/sign-out", "sign_out", sign_out)
    app.add_url_rule("/auth-callback", "auth_callback", auth_callback)
    app.add_url_rule("/api-token", "api_token", api_token)
    app.add_url_rule("/.servicex", "servicex-file", servicex_file)
    app.add_url_rule("/dashboard", "user-dashboard", user_dashboard)
    app.add_url_rule("/profile", "profile", view_profile)
    app.add_url_rule(
        "/bearer-token-exchange", "bearer_token_exchange", bearer_token_exchange
    )
    app.add_url_rule("/device-flow-info", "device_flow_info", device_flow_info)
    app.add_url_rule(
        "/profile/new", "create_profile", create_profile, methods=["GET", "POST"]
    )
    app.add_url_rule(
        "/profile/edit", "edit_profile", edit_profile, methods=["GET", "POST"]
    )
    app.add_url_rule("/transformation-request/<id_>/activity", view_func=file_activity)
    app.add_url_rule(
        "/transformation-request/<id_>/activity/data", view_func=file_activity_data
    )
    app.add_url_rule(
        "/transformation-request/<id_>",
        "transformation_request",
        transformation_request,
    )
    app.add_url_rule(
        "/transformation-request/<id_>/results",
        "transformation_results",
        transformation_results,
    )
    app.add_url_rule(
        "/multiple-codegen-list", "multiple_codegen_list", multiple_codegen_list
    )
    app.add_url_rule("/datasets", "datasets", datasets_page)
    app.add_url_rule("/datasets/<int:id_>", "dataset", dataset_page)

    # User management and Authentication Endpoints
    api.add_resource(TokenRefresh, "/token/refresh")
    api.add_resource(AllUsers, "/users")
    api.add_resource(AcceptUser, "/accept")
    api.add_resource(DeleteUser, "/users/<user_id>")
    api.add_resource(PendingUsers, "/pending")
    api.add_resource(SlackInteraction, "/slack")

    # Client public endpoints
    api.add_resource(Info, "/servicex")
    api.add_resource(AllDatasets, "/servicex/datasets")
    api.add_resource(OneDataset, "/servicex/datasets/<int:dataset_id>")
    api.add_resource(DeleteDataset, "/servicex/datasets/<int:dataset_id>")

    prefix = "/servicex/transformation"
    api.add_resource(SubmitTransformationRequest, prefix)
    api.add_resource(AllTransformationRequests, prefix)

    CancelAllTransforms.make_api(transformer_manager)
    api.add_resource(CancelAllTransforms, prefix + "/cancel-all")

    api.add_resource(FileURLGeneratorSecure, prefix + "/file-urls")
    prefix += "/<string:request_id>"
    api.add_resource(TransformationRequest, prefix)
    api.add_resource(TransformationResultsSecure, prefix + "/results")

    DeleteTransform.make_api(object_store)
    api.add_resource(DeleteTransform, prefix)

    api.add_resource(TransformationStatus, prefix + "/status")

    DeploymentStatus.make_api(transformer_manager)
    api.add_resource(DeploymentStatus, prefix + "/deployment-status")

    CancelTransform.make_api(transformer_manager)
    api.add_resource(CancelTransform, prefix + "/cancel")

    # Internal service endpoints
    api.add_resource(
        TransformationStatusInternal,
        "/servicex/internal/transformation/<string:request_id>/status",
    )

    AddFileToDataset.make_api(lookup_result_processor, transformer_manager)
    api.add_resource(
        AddFileToDataset, "/servicex/internal/transformation/<string:dataset_id>/files"
    )

    FilesetComplete.make_api(lookup_result_processor, transformer_manager)
    api.add_resource(
        FilesetComplete,
        "/servicex/internal/transformation/<string:dataset_id>/complete",
    )

    FilesetError.make_api(lookup_result_processor, transformer_manager)
    api.add_resource(
        FilesetError,
        "/servicex/internal/transformation/<string:dataset_id>/error",
    )

    TransformerFileComplete.make_api(transformer_manager)
    api.add_resource(
        TransformerFileComplete,
        "/servicex/internal/transformation/<string:request_id>/file-complete",
    )

    DataLifecycleOps.make_api(object_store)
    api.add_resource(DataLifecycleOps, "/servicex/internal/data-lifecycle")

    api.add_resource(DatasetLifecycleOps, "/servicex/internal/dataset-lifecycle")

    CleanupKubernetesResources.make_api(transformer_manager)
    api.add_resource(
        CleanupKubernetesResources, "/servicex/internal/kubernetes-cleanup"
    )

    api.add_resource(
        TransformationResultsInsecure,
        "/servicex/internal/transformation/<string:request_id>/results",
    )
    api.add_resource(
        FileURLGeneratorInsecure, "/servicex/internal/transformation/file-urls"
    )
