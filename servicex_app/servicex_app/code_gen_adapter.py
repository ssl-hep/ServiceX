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
import requests
from requests_toolbelt.multipart import decoder
from servicex_app.reliable_requests import REQUEST_TIMEOUT, servicex_retry


class CodeGenAdapter:
    def __init__(self, code_gen_service_urls):
        self.code_gen_service_urls = code_gen_service_urls

    @servicex_retry()
    def post_request(self, post_url, post_obj):
        result = requests.post(post_url, json=post_obj, timeout=REQUEST_TIMEOUT)
        return result

    def generate_code_for_selection(
        self,
        selection_string: str,
        request_id: str,
        user_codegen_name: str,
    ) -> tuple[str, str, str, str]:
        """
        Generates the transformer code for a request's selection string. The code
        generator writes it to the shared generated-code volume, in a directory
        named for the request, which the transformer pilots mount.
        :param selection_string: String representing the selection criteria.
        :param request_id: ID of the request.
        :param user_codegen_name: Name provided by user for selecting the codegen URL
               from config dictionary
        :returns a tuple of (generated-code directory relative to the volume root,
                 default transformer image, transformer language, transformer command)
        """
        # Finding Codegen URL from the config dictionary and user provided input
        post_url = self.code_gen_service_urls.get(user_codegen_name, None)

        if not post_url:
            raise ValueError(f"{user_codegen_name}, code generator unavailable for use")

        result = self.post_request(
            post_url + "/servicex/generated-code",
            post_obj={
                "code": selection_string,
                "request_id": request_id,
            },
        )

        if result.status_code != 200:
            try:
                msg = result.json()["Message"]
            except KeyError:
                msg = str(result.json())
            raise ValueError(f"Failed to generate translation code: {msg}")

        decoder_parts = decoder.MultipartDecoder.from_response(result)

        # A generator that sends the code back as a zip (a fourth part) predates the
        # shared volume and wrote nothing to it.
        if len(decoder_parts.parts) != 3:
            raise ValueError(
                f"Code generator {user_codegen_name} returned the code inline; it "
                "needs a servicex_code_gen_lib that writes to the generated-code volume"
            )

        transformer_image = (decoder_parts.parts[0].text).strip()
        transformer_language = (decoder_parts.parts[1].text).strip()
        transformer_command = (decoder_parts.parts[2].text).strip()

        return (
            request_id,
            transformer_image,
            transformer_language,
            transformer_command,
        )
