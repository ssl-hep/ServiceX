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
from datetime import datetime, timedelta, timezone

from flask import request, current_app

from servicex_app.resources.servicex_resource import ServiceXResource
from servicex_app.transformer_manager import TransformerManager


class CleanupKubernetesResources(ServiceXResource):
    @classmethod
    def make_api(cls, transformer_manager: TransformerManager):
        cls.transformer_manager = transformer_manager
        return cls

    def post(self):
        """Delete generated-code ConfigMaps older than maxAge hours. The orchestrator
        deletes a request's pilot Jobs and ConfigMap when the request finishes; this
        catches ConfigMaps whose request never got that far, e.g. a submit that
        created the ConfigMap but failed to start the workflow."""
        maxage = float(request.get_json().get("maxAge", 24))

        namespace = current_app.config["TRANSFORMER_NAMESPACE"]
        now = datetime.now(tz=timezone.utc)
        delta = timedelta(hours=maxage)
        logging_message = ["Kubernetes reaper report"]
        try:
            for config_map in self.transformer_manager.get_all_transformer_configmaps():
                age = now - config_map.metadata.creation_timestamp
                if age > delta:
                    name = config_map.metadata.name
                    logging_message.append(f"Deleting {name}, age {age}")
                    self.transformer_manager.delete_configmap(name, namespace)
        except Exception as e:
            logging_message.append(str(e))
            current_app.logger.warning("\n".join(logging_message))
        else:
            current_app.logger.info("\n".join(logging_message))
