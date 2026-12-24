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
from servicex_app_test.resource_test_base import ResourceTestBase


class TestServicexInfo(ResourceTestBase):
    def test_get_info(self, client, mock_app_version):
        response = client.get("/servicex")
        assert response.status_code == 200
        print(response.json)
        assert response.json == {
            "app-version": "3.14.15",
            "code-gen-image": {
                "atlasxaod": "sslhep/servicex_code_gen_func_adl_xaod:develop",
                "cms": "sslhep/servicex_code_gen_cms_aod:develop",
                "python": "sslhep/servicex_code_gen_python:develop",
                "uproot": "sslhep/servicex_code_gen_func_adl_uproot:develop",
            },
            "capabilities": [
                "poll_local_transformation_results",
                "long_sample_titles_10240",
                "cancel_transform_post_method",
                "generate_file_urls",
                "bearer_exchange",
                "log_messages_api",
            ],
        }  # noqa: E501

    def test_get_info_extended(self, mock_app_version):
        client = self._test_client(extra_config={"OAUTH_DEVICE_FLOW_CLIENT_ID": "oidc"})
        response = client.get("/servicex")
        assert response.status_code == 200
        print(response.json)
        assert response.json == {
            "app-version": "3.14.15",
            "code-gen-image": {
                "atlasxaod": "sslhep/servicex_code_gen_func_adl_xaod:develop",
                "cms": "sslhep/servicex_code_gen_cms_aod:develop",
                "python": "sslhep/servicex_code_gen_python:develop",
                "uproot": "sslhep/servicex_code_gen_func_adl_uproot:develop",
            },
            "capabilities": [
                "poll_local_transformation_results",
                "long_sample_titles_10240",
                "cancel_transform_post_method",
                "generate_file_urls",
                "bearer_exchange",
                "log_messages_api",
                "oauth_device_flow",
            ],
        }  # noqa: E501
