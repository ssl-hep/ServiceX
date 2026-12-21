# Copyright (c) 2024, IRIS-HEP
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
import logging
import os
import socket

# The socket file, in the directory the sidecar shares with the science container.
# watch.sh and the orchestrator's science command use the same name.
SOCKET_NAME = "sidecar.sock"


class ScienceContainerException(Exception):
    pass


class ScienceContainerCommand:
    def __init__(self, socket_path: str, request_id: str = ""):
        handler = logging.NullHandler()
        self.logger = logging.getLogger(__name__)
        self.logger.addHandler(handler)
        self.request_id = request_id
        self.socket_path = socket_path

        # A Unix socket in the shared directory, not a TCP port: HTCondor pilots
        # share the host's network, so two on one node would collide on a port.
        # watch.sh connects as soon as the file appears, so it is bound and made
        # ready under another name, then renamed into place.
        staging_path = f"{socket_path}.{os.getpid()}"
        # A socket left by an earlier sidecar would make bind fail
        self._remove_socket_file(staging_path)
        self._remove_socket_file(socket_path)
        self.serv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.serv.bind(staging_path)
        # The science container may run as another uid, and connecting needs write
        # permission on the socket. The directory (the pod's emptyDir, or the job's
        # private scratch directory) is what limits who can reach it.
        os.chmod(staging_path, 0o666)
        self.serv.listen()
        os.rename(staging_path, socket_path)
        self.conn, self.addr = self.serv.accept()

    def synch(self):
        while True:
            self.logger.debug(
                "waiting for the GeT", extra={"request_id": self.request_id}
            )
            req = self.conn.recv(4096)
            if not req:
                self.logger.error(
                    "problem in getting GeT", extra={"request_id": self.request_id}
                )
                raise ScienceContainerException("problem in getting GeT")
            req1 = req.decode("utf8")
            self.logger.debug(
                f"REQ >>>>>>>>>>>>>>>{req1}", extra={"request_id": self.request_id}
            )
            if req1.startswith("GeT"):
                break

    def send(self, transform_request: dict):
        res = json.dumps(transform_request) + "\n"
        self.logger.debug(f"sending: {res}", extra={"request_id": self.request_id})
        self.conn.send(res.encode())

    def await_response(self):
        self.logger.debug(
            "WAITING FOR STATUS...", extra={"request_id": self.request_id}
        )
        req = self.conn.recv(4096)
        # if not req:
        #     break
        req2 = req.decode("utf8").strip()
        self.logger.debug(
            f"STATUS RECEIVED: {req2}", extra={"request_id": self.request_id}
        )
        return req2

    def confirm(self):
        self.conn.send("confirmed.\n".encode())

    def close(self):
        self.conn.send("stop.\n".encode())
        self.conn.close()
        self.serv.close()
        self._remove_socket_file(self.socket_path)

    @staticmethod
    def _remove_socket_file(path: str):
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
