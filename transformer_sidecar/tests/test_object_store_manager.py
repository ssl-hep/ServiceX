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
import os

import pytest

from transformer_sidecar.object_store_manager import (
    ObjectStoreManager,
    ObjectStoreError,
)


class TestObjectStoreManager:
    def test_init(self, mocker):
        mock_minio = mocker.patch("fsspec.filesystem")
        ObjectStoreManager("localhost:9999", "foo", "bar")
        called_config = mock_minio.call_args[1]
        assert called_config["endpoint_url"] == "http://localhost:9999"
        assert called_config["key"] == "foo"
        assert called_config["secret"] == "bar"

        ObjectStoreManager("localhost:9999", "foo", "bar", True)
        called_config = mock_minio.call_args[1]
        assert called_config["endpoint_url"] == "https://localhost:9999"
        assert called_config["key"] == "foo"
        assert called_config["secret"] == "bar"

    def test_init_from_env(self, mocker):
        os.environ["MINIO_URL"] = "localhost:9999"
        os.environ["MINIO_ACCESS_KEY"] = "test"
        os.environ["MINIO_SECRET_KEY"] = "shhh"
        mock_minio = mocker.patch("fsspec.filesystem")

        ObjectStoreManager()
        called_config = mock_minio.call_args[1]
        assert called_config["endpoint_url"] == "http://localhost:9999"
        assert called_config["key"] == "test"
        assert called_config["secret"] == "shhh"

        os.environ["MINIO_ENCRYPT"] = "True"
        ObjectStoreManager()
        called_config = mock_minio.call_args[1]
        assert called_config["endpoint_url"] == "https://localhost:9999"
        assert called_config["key"] == "test"
        assert called_config["secret"] == "shhh"

    def test_upload_file(self, mocker):
        import s3fs

        mock_minio = mocker.MagicMock(s3fs.S3FileSystem)
        mock_minio.put_file = mocker.Mock()
        mocker.patch("fsspec.filesystem", return_value=mock_minio)
        result = ObjectStoreManager("localhost:9999", "foo", "bar")
        result.upload_file("my-bucket", "foo.txt", "/tmp/foo.txt")
        mock_minio.put_file.assert_called()

    def test_upload_file_exception(self, mocker):
        import s3fs
        import asyncio
        import errno

        def s3_error(code):
            """
            Construct an S3Error with a specific code.
            """
            return OSError(err)

        mock_filesystem = mocker.MagicMock(s3fs.S3FileSystem)
        mock_filesystem.put_file = mocker.Mock()

        # Throw a retryable error
        mock_filesystem.put_file.side_effect = [
            OSError(errno.EBUSY, "busy"),
            None
        ]

        mocker.patch("fsspec.filesystem", return_value=mock_filesystem)
        result = ObjectStoreManager("localhost:9999", "foo", "bar")
        with pytest.raises(ObjectStoreError):
            result.upload_file("my-bucket", "foo.txt", "/tmp/foo.txt")
        assert mock_filesystem.put_file.call_count == 2

        # Now throw one retryable exception and one non-retryable which should
        # cause the upload to fail after the first retry
        mock_filesystem.put_file.reset_mock()
        mock_filesystem.put_file.side_effect = [
            OSError(errno.EBUSY, "busy"),
            OSError(errno.EINVAL, "invalid")
        ]
        with pytest.raises(ObjectStoreError):
            result.upload_file("my-bucket", "foo.txt", "/tmp/foo.txt")
        assert mock_filesystem.put_file.call_count == 2

        # Now test out something like PermissionError which is non-retryable
        mock_filesystem.put_file.reset_mock()
        mock_filesystem.put_file.side_effect = PermissionError()
        with pytest.raises(ObjectStoreError):
            result.upload_file("my-bucket", "foo.txt", "/tmp/foo.txt")
        assert mock_filesystem.put_file.call_count == 1
