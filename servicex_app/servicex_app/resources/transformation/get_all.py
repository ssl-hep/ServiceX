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
from flask_restful import inputs, reqparse
from sqlalchemy.orm import defer

from servicex_app.decorators import auth_required
from servicex_app.models import TransformRequest
from servicex_app.resources.servicex_resource import ServiceXResource

parser = reqparse.RequestParser()
parser.add_argument("submitted_by", type=int, location="args")
parser.add_argument("limit", type=inputs.int_range(1, 1000), location="args")
parser.add_argument("offset", type=inputs.int_range(0, 2**63 - 1), location="args")
parser.add_argument("summary", type=inputs.boolean, default=False, location="args")


class AllTransformationRequests(ServiceXResource):

    @auth_required
    def get(self):
        args = parser.parse_args()
        if args.offset is not None and args.limit is None:
            return {"message": "offset requires limit"}, 400

        query = TransformRequest.query
        if args.submitted_by is not None:
            query = query.filter_by(submitted_by=args.submitted_by)
        if args.summary:
            query = query.options(
                defer(TransformRequest.selection),
                defer(TransformRequest.failure_description),
            )
        if args.limit is not None:
            # Break ties so a shared submission time cannot shuffle page boundaries.
            query = (
                query.order_by(
                    TransformRequest.submit_time.desc(), TransformRequest.id.desc()
                )
                .limit(args.limit)
                .offset(args.offset or 0)
            )
        return TransformRequest.return_json(query, summary=args.summary)
