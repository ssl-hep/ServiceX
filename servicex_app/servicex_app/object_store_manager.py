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
from tenacity import retry, stop_after_attempt, wait_random_exponential
from abc import ABC, abstractmethod
import os


class ObjectStoreManager(ABC):
    @abstractmethod
    def create_bucket(self, bucket_name):
        """Create an output directory"""

    @abstractmethod
    def list_buckets(self):
        """List all output directories"""

    @abstractmethod
    def delete_bucket_and_contents(self, bucket_name):
        """Delete an output directory and its contents"""


class S3ObjectStoreManager(ObjectStoreManager):

    def __init__(self, url, username, password, use_https=False):
        from minio import Minio

        self.minio_client = Minio(
            endpoint=url, access_key=username, secret_key=password, secure=use_https
        )

    @retry(
        stop=stop_after_attempt(3), wait=wait_random_exponential(max=60), reraise=True
    )
    def create_bucket(self, bucket_name):
        self.minio_client.make_bucket(bucket_name)

    def list_buckets(self):
        return self.minio_client.list_buckets()

    def delete_bucket_and_contents(self, bucket_name):
        if not self.minio_client.bucket_exists(bucket_name):
            print(f"Bucket '{bucket_name}' does not exist. Nothing to delete.")
            return

        # List all objects in the bucket
        objects = self.minio_client.list_objects(bucket_name, recursive=True)

        # Remove each object
        for obj in objects:
            self.minio_client.remove_object(bucket_name, obj.object_name)

        # Remove the bucket itself
        self.minio_client.remove_bucket(bucket_name)
        print(f"Bucket '{bucket_name}' deleted successfully.")


class XRootDStoreManager(ObjectStoreManager):
    def __init__(self, host, path="/", username=None, password=None):
        import fsspec

        self.path = path
        storage_options: dict[str, str] = {"hostid": host}
        xrd_user = username if username else os.environ.get("MINIO_ACCESS_KEY")
        xrd_pass = password if password else os.environ.get("MINIO_SECRET_KEY")
        if xrd_user is not None:
            storage_options["user"] = xrd_user
        if xrd_pass is not None:
            storage_options["pass"] = xrd_pass

        self.filesystem: fsspec.AbstractFileSystem = fsspec.filesystem(
            "root", **storage_options
        )

    @retry(
        stop=stop_after_attempt(3), wait=wait_random_exponential(max=60), reraise=True
    )
    def create_bucket(self, bucket_name):
        self.filesystem.mkdir(os.path.join(self.path, bucket_name), create_parents=True)

    def list_buckets(self):
        return self.filesystem.ls(self.path)

    def delete_bucket_and_contents(self, bucket_name):
        _path = os.path.join(self.path, bucket_name)
        if not self.filesystem.isdir(_path):
            print(f"Bucket '{bucket_name}' does not exist. Nothing to delete.")
            return

        # Recursive delete
        self.filesystem.rm(_path, recursive=True)

        print(f"Bucket '{bucket_name}' deleted successfully.")
