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
import pytest
from servicex_app.code_gen_adapter import CodeGenAdapter
from servicex_app.models import TransformRequest

CODE_GEN_SERVICE_URLS = {
    "uproot": "http://localhost:8000",
    "xAOD": "http://localhost:8000",
    "python": "http://localhost:8000",
}


@pytest.fixture
def transform_request():
    request = TransformRequest()
    request.request_id = "462-33"
    request.selection = "test-string"
    return request


class TestCodeGenAdapter:
    def test_init(self):
        service = CodeGenAdapter(CODE_GEN_SERVICE_URLS)
        assert service.code_gen_service_urls == CODE_GEN_SERVICE_URLS

    @staticmethod
    def _mock_codegen_response(mocker, extra_parts=()):
        mock_response = mocker.MagicMock()
        mock_response.status_code = 200
        mock_requests_post = mocker.patch("requests.post", return_value=mock_response)

        mock_parts = mocker.MagicMock()
        mock_parts.parts = [
            mocker.MagicMock(text="my-transformer:test\n"),
            mocker.MagicMock(text="scala"),
            mocker.MagicMock(text="echo hello, world"),
            *extra_parts,
        ]
        mocker.patch(
            "servicex_app.code_gen_adapter.decoder.MultipartDecoder.from_response",
            return_value=mock_parts,
        )
        return mock_requests_post

    def test_generate_code_for_selection(self, mocker, transform_request):
        mock_requests_post = self._mock_codegen_response(mocker)

        code_gen = CodeGenAdapter(CODE_GEN_SERVICE_URLS)
        code_dir, transformer_image, transformer_language, transformer_command = (
            code_gen.generate_code_for_selection(
                transform_request.selection,
                transform_request.request_id,
                "uproot",
            )
        )

        assert code_dir == "462-33"
        assert transformer_image == "my-transformer:test"
        assert transformer_language == "scala"
        assert transformer_command == "echo hello, world"
        mock_requests_post.assert_called_once()
        assert mock_requests_post.call_args.args == (
            "http://localhost:8000/servicex/generated-code",
        )
        assert mock_requests_post.call_args.kwargs["json"] == {
            "code": "test-string",
            "request_id": "462-33",
        }

    def test_generator_that_returns_a_zip_is_refused(self, mocker, transform_request):
        self._mock_codegen_response(mocker, extra_parts=[mocker.MagicMock()])

        with pytest.raises(ValueError, match="returned the code inline"):
            CodeGenAdapter(CODE_GEN_SERVICE_URLS).generate_code_for_selection(
                transform_request.selection,
                transform_request.request_id,
                "uproot",
            )

    def test_generate_code_bad_response(self, mocker, transform_request):
        mock_response = mocker.MagicMock()
        mock_response.status_code = 500
        mock_response.json = mocker.MagicMock(return_value={"Message": "Ooops"})
        mocker.patch("requests.post", return_value=mock_response)
        service = CodeGenAdapter(CODE_GEN_SERVICE_URLS)

        with pytest.raises(ValueError) as eek:
            service.generate_code_for_selection(
                transform_request.selection,
                transform_request.request_id,
                "uproot",
            )
        assert str(eek.value) == "Failed to generate translation code: Ooops"

    def test_wrong_user_input_codegen(self, mocker, transform_request):
        mock_response = mocker.MagicMock()
        mock_response.status_code = 500
        mock_response.json = mocker.MagicMock(return_value={"Message": "Ooops"})
        mocker.patch("requests.post", return_value=mock_response)
        service = CodeGenAdapter(CODE_GEN_SERVICE_URLS)

        with pytest.raises(ValueError) as eek:
            service.generate_code_for_selection(
                transform_request.selection,
                transform_request.request_id,
                "foo",
            )
        assert str(eek.value) == "foo, code generator unavailable for use"
