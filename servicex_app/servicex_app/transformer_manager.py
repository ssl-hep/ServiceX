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
import base64
from typing import Optional

import kubernetes
from flask import current_app
from kubernetes import client
from kubernetes.client.exceptions import ApiException

# The orchestrator labels every transformer pilot Job with its request id
# (servicex_orchestrator/backends/kubernetes_job.py).
REQUEST_ID_LABEL = "servicex/request-id"
GENERATED_SOURCE_SUFFIX = "-generated-source"


class TransformerManager:
    """The Kubernetes calls the app still makes for transformers. The orchestrator
    launches and deletes the transformer pilot Jobs; the app creates each request's
    generated-code ConfigMap, reports how many pilots are running, and sweeps
    ConfigMaps a request left behind."""

    def __init__(self, manager_mode):
        if manager_mode == "internal-kubernetes":
            kubernetes.config.load_incluster_config()
        elif manager_mode == "external-kubernetes":
            kubernetes.config.load_kube_config()
        else:
            current_app.logger.error(f"Manager mode {manager_mode} not valid")
            raise ValueError("Manager mode " + manager_mode + " not valid")

    def persistent_volume_claim_exists(self, claim_name, namespace):
        api = client.CoreV1Api()

        pvcs = api.list_namespaced_persistent_volume_claim(
            namespace=namespace, watch=False
        )
        for pvc in pvcs.items:
            if pvc.metadata.name == claim_name:
                if pvc.status.phase == "Bound":
                    return True
                else:
                    current_app.logger.warning(
                        f"Volume Claim '{claim_name} found, " f"but it is not bound"
                    )
                    return False
        return False

    @staticmethod
    def get_worker_count(request_id: str) -> Optional[int]:
        """The number of the request's pilot pods that are pending or running, or
        None when the request has no pilot Jobs at all."""
        namespace = current_app.config["TRANSFORMER_NAMESPACE"]
        api = client.BatchV1Api()
        jobs: client.V1JobList = api.list_namespaced_job(
            namespace, label_selector=f"{REQUEST_ID_LABEL}={request_id}"
        )
        if not jobs.items:
            return None
        return sum((job.status.active or 0) if job.status else 0 for job in jobs.items)

    @staticmethod
    def create_configmap_from_zip(zipfile, request_id, namespace):
        configmap_name = f"{request_id}{GENERATED_SOURCE_SUFFIX}"
        data = {
            file.filename: base64.b64encode(zipfile.open(file).read()).decode("ascii")
            for file in zipfile.filelist
        }

        metadata = client.V1ObjectMeta(
            name=configmap_name,
            namespace=namespace,
        )

        # Instantiate the configmap object
        configmap = client.V1ConfigMap(
            api_version="v1", kind="ConfigMap", binary_data=data, metadata=metadata
        )

        api_instance = client.CoreV1Api()
        api_instance.create_namespaced_config_map(namespace=namespace, body=configmap)
        return configmap_name

    @staticmethod
    def get_all_transformer_configmaps() -> list[client.models.V1ConfigMap]:
        namespace = current_app.config["TRANSFORMER_NAMESPACE"]
        api = client.CoreV1Api()
        configmaps: client.V1ConfigMapList = api.list_namespaced_config_map(namespace)
        return [
            _
            for _ in configmaps.items
            if _.metadata.name.endswith(GENERATED_SOURCE_SUFFIX)
        ]

    @staticmethod
    def delete_configmap(name: str, namespace: str) -> None:
        """Delete a ConfigMap; one that is already gone is not an error."""
        api = client.CoreV1Api()
        try:
            api.delete_namespaced_config_map(name, namespace)
        except ApiException as exc:
            if exc.status != 404:
                raise
