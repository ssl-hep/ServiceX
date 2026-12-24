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
from __future__ import annotations

import hashlib
import logging
from datetime import datetime, timedelta
from enum import Enum
from typing import Iterable, List, Optional, Union

from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import ColumnElement, DateTime, false, func
from sqlalchemy import ForeignKey
from sqlalchemy.orm import relationship
from sqlalchemy.orm.exc import NoResultFound
from sqlalchemy import text

from servicex_app.mailgun_adaptor import MailgunAdaptor

db = SQLAlchemy()
logger = logging.getLogger(__name__)
max_string_size = 10485760


class UserModel(db.Model):
    __tablename__ = "users"
    admin = db.Column(db.Boolean, default=False)
    created_at = db.Column(DateTime, default=datetime.utcnow)
    email = db.Column(db.String(320), nullable=False)
    experiment = db.Column(db.String(120))
    id = db.Column(db.Integer, primary_key=True)
    institution = db.Column(db.String(120))
    name = db.Column(db.String(120), nullable=False)
    pending = db.Column(db.Boolean, default=True)
    refresh_token = db.Column(db.Text, nullable=True, unique=True)
    sub = db.Column(db.String(120), nullable=False, unique=True, index=True)
    requests = db.relationship("TransformRequest", backref="user")
    updated_at = db.Column(DateTime, default=datetime.utcnow)

    __table_args__ = (db.Index("ix_users_email", db.func.lower(email), unique=True),)

    def save_to_db(self):
        db.session.add(self)
        db.session.commit()

    def delete_from_db(self):
        db.session.delete(self)
        db.session.commit()

    def send_email(self, template_path):
        MailgunAdaptor().send(self.email, template_path)

    @classmethod
    def find_by_email(cls, email) -> Optional["UserModel"]:
        return cls.query.filter(
            func.lower(UserModel.email) == func.lower(email)
        ).first()

    @classmethod
    def update_refresh_token_by_email(
        cls, email, refresh_token, pending
    ) -> dict[str, str]:
        db.session.query(UserModel).filter(
            func.lower(UserModel.email) == func.lower(email)
        ).update({"refresh_token": refresh_token, "pending": pending})
        db.session.commit()
        return {"message": "{}'s refresh token updated".format(email)}

    @classmethod
    def find_by_sub(cls, sub) -> Optional["UserModel"]:
        return cls.query.filter_by(sub=sub).first()

    # Defined for convenience in testing, since query is difficult to mock.
    @classmethod
    def find_by_id(cls, user_id) -> Optional["UserModel"]:
        return db.session.get(cls, user_id)
        # return cls.query.get(user_id)

    @classmethod
    def return_all(cls):
        def to_json(x):
            return {
                "email": x.email,
                "id": x.id,
                "admin": x.admin,
                "pending": x.pending,
            }

        return {"users": list(map(lambda x: to_json(x), UserModel.query.all()))}

    @classmethod
    def return_all_pending(cls):
        def to_json(x):
            return {"email": x.email, "id": x.id, "admin": x.admin}

        return {
            "users": list(
                map(lambda x: to_json(x), UserModel.query.filter_by(pending=True))
            )
        }

    @classmethod
    def delete_all(cls):
        num_rows_deleted = db.session.query(cls).delete()
        db.session.commit()
        return {"message": "{} row(s) deleted".format(num_rows_deleted)}

    @classmethod
    def delete_all_pending(cls):
        num_rows_deleted = db.session.query.filter_by(pending=True).delete()
        db.session.commit()
        return {"message": "{} row(s) deleted".format(num_rows_deleted)}

    @classmethod
    def accept(cls, email):
        pending_user = UserModel.find_by_email(email)
        if not pending_user:
            raise NoResultFound(f"No user registered with email: {email}")
        pending_user.pending = False
        pending_user.save_to_db()
        pending_user.send_email("welcome.html")

    @staticmethod
    def generate_hash(password):
        return hashlib.sha256(password.encode("utf-8")).hexdigest()

    @staticmethod
    def verify_hash(provided_password, key):
        return UserModel.generate_hash(provided_password) == key


class TransformStatus(Enum):
    submitted = ("Submitted", False)
    pending_lookup = ("Pending Lookup", False)
    lookup = ("Lookup", False)
    running = ("Running", False)
    complete = ("Complete", True)
    fatal = ("Fatal", True)
    canceled = ("Canceled", True)
    bad_dataset = ("Bad Dataset", True)

    def __init__(self, string_name, is_complete):
        self.string_name = string_name
        self.is_complete = is_complete

    @classmethod
    def status_from_string(cls, string_name: str):
        for typ in cls:
            if typ.value[0] == string_name:
                return typ
        raise RuntimeError(f"No TransformStatus corresponding to {string_name}")


class TransformRequest(db.Model):
    __tablename__ = "requests"
    OBJECT_STORE_DEST = "object-store"
    VOLUME_DEST = "volume"

    id = db.Column(db.Integer, primary_key=True)
    request_id = db.Column(db.String(48), unique=True, nullable=False, index=True)
    title = db.Column(db.String(10240), nullable=True)
    submit_time = db.Column(db.DateTime, nullable=False)
    finish_time = db.Column(db.DateTime, nullable=True)
    did = db.Column(db.String(1024), unique=False, nullable=False)
    did_id = db.Column(
        db.Integer, ForeignKey("datasets.id"), unique=False, nullable=False
    )
    selection = db.Column(db.String(max_string_size), unique=False, nullable=True)
    tree_name = db.Column(db.String(512), unique=False, nullable=True)
    image = db.Column(db.String(128), nullable=True)
    workers = db.Column(db.Integer, nullable=True)
    result_destination = db.Column(db.String(32), nullable=False)
    result_format = db.Column(db.String(32), nullable=False)
    output_path = db.Column(db.Text, nullable=True)
    submitted_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)

    files = db.Column(db.Integer, default=0, nullable=False)
    files_completed = db.Column(db.Integer, default=0, nullable=False)
    files_failed = db.Column(db.Integer, default=0, nullable=False)

    total_events = db.Column(db.BigInteger, nullable=True)
    total_bytes = db.Column(db.BigInteger, nullable=True)
    did_lookup_time = db.Column(db.Integer, nullable=True)
    generated_code_cm = db.Column(db.String(128), nullable=True)
    status = db.Column(db.Enum(TransformStatus), nullable=False)
    failure_description = db.Column(db.String(max_string_size), nullable=True)
    app_version = db.Column(db.String(64), nullable=True)
    code_gen_image = db.Column(db.String(256), nullable=True)
    transformer_language = db.Column(db.String(256), nullable=True)
    transformer_command = db.Column(db.String(256), nullable=True)

    dataset = relationship("Dataset", back_populates="transform_requests")

    def save_to_db(self):
        db.session.add(self)
        db.session.commit()

    def to_json(self):
        iso_fmt = "%Y-%m-%dT%H:%M:%S.%fZ"
        result_obj = {
            "request_id": self.request_id,
            "title": self.title,
            "did": self.did,
            "did_id": self.did_id,
            "selection": self.selection,
            "tree-name": self.tree_name,
            "image": self.image,
            "workers": self.workers,
            "result-destination": self.result_destination,
            "result-format": self.result_format,
            "generated-code-cm": self.generated_code_cm,
            "status": self.status.string_name,
            "failure-info": self.failure_description,
            "app-version": self.app_version,
            "code-gen-image": self.code_gen_image,
            "files": self.files,
            "files-completed": self.files_completed,
            "files-failed": self.files_failed,
            "files-remaining": self.files_remaining,
            "submit-time": str(self.submit_time.strftime(iso_fmt)),
            "finish-time": str(self.finish_time),
        }
        if self.finish_time is not None:
            result_obj["finish-time"] = str(self.finish_time.strftime(iso_fmt))
        return result_obj

    @classmethod
    def active_user_transformations(cls, user: UserModel):
        active_statuses = [s for s in TransformStatus if not s.is_complete]

        return (
            cls.query.filter(
                cls.submitted_by == user.id,
                cls.status.in_(active_statuses),
            )
            .with_for_update()
            .all()
        )

    @classmethod
    def return_json(cls, requests: Iterable["TransformRequest"]):
        return {"requests": [r.to_json() for r in requests]}

    @classmethod
    def lookup(cls, key: Union[str, int]) -> Optional["TransformRequest"]:
        """
        Looks up a TransformRequest by its request_id (UUID) or integer ID.
        :param key: Lookup key. Must be an integer, UUID, or string representation of an integer.
        If key is a numeric string, e.g. '17', it will be treated as an integer ID.
        All other strings are assumed to be UUIDs (request_id).
        :return result: TransformRequest with the given key, or None if not found.
        """
        try:
            if isinstance(key, int) or key.isnumeric():
                return db.session.get(cls, key)
            else:
                return cls.query.filter_by(request_id=key).one()
        except NoResultFound:
            return None

    @classmethod
    def lookup_running_by_dataset_id(cls, dataset_id: int) -> list[TransformRequest]:
        """
        Looks up TransformRequests in "Lookup" state that needs the dataset
        given by its dataset_id.
        :param dataset_id: dataset id. Must be an integer.
        :return result: list of TransformRequests, or empty list if not found.
        """
        try:
            return cls.query.filter(
                (cls.status == TransformStatus.lookup) & (cls.did_id == dataset_id)
            ).all()
        except NoResultFound:
            return []

    @classmethod
    def lookup_pending_on_dataset(cls, dataset_id: int) -> list[TransformRequest]:
        """
        Looks up TransformRequests that have been pending resolving of the given
        dataset ID.
        :param dataset_id: dataset id. Must be an integer.
        :return result: list of TransformRequests, or empty list if not found.
        """
        try:
            return cls.query.filter(
                (cls.status == TransformStatus.pending_lookup)
                & (cls.did_id == dataset_id)
            ).all()
        except NoResultFound:
            return []

    @property
    def age(self) -> timedelta:
        return datetime.utcnow() - self.submit_time

    @property
    def submitter_name(self):
        if self.submitted_by is None:
            return None
        elif self.user is None:
            return "[deleted]"
        return self.user.name

    @property
    def files_remaining(self) -> Optional[int]:
        if self.files:
            return self.files - self.files_completed - self.files_failed
        else:
            return None

    @property
    def result_count(self) -> int:
        return self.files_completed + self.files_failed

    @property
    def results(self) -> List["TransformationResult"]:
        return TransformationResult.query.filter_by(request_id=self.request_id).all()

    @classmethod
    def total_cache_size(cls) -> int:
        total_bytes_sum = db.session.query(
            func.sum(TransformationResult.total_bytes)
        ).scalar()
        if total_bytes_sum is None:
            return 0
        else:
            return total_bytes_sum

    @classmethod
    def latest_request_to_accumulated_cache_size(
        cls, threshold: int
    ) -> Optional[datetime]:
        """
        This query finds the first request where the cumulative total of bytes
        (summed across all requests up to that point) reaches or exceeds a specified
        threshold.

        The inner query:
            - Takes each request from the `requests` table
            - Uses a **window function** (`SUM() OVER`) to calculate a running total of
              `total_bytes`
            - Orders by `submit_time` ascending, so it accumulates bytes chronologically
            - Creates a `cumulative_bytes` column that shows the total bytes processed up
              to and including each request

        The outer query:
            - Filters the inner query to only include requests where `cumulative_bytes`
              exceeds the specified threshold
            - Selects the `submit_time` of the first such request
            - Returns the first such request, or None if no such request exists

        Returns:
            DateTime: The `submit_time` of the first request where the cumulative total of
                      bytes exceeds the threshold, or None if no such request exists.
        """
        with db.engine.connect() as conn:
            result = conn.execute(
                text("""
                SELECT request_id, submit_time, cumulative_bytes
                FROM (
                    SELECT
                        request_id,
                        submit_time,
                        total_bytes,
                        SUM(total_bytes) OVER (ORDER BY submit_time ASC) AS cumulative_bytes
                    FROM requests
                ) subquery
                WHERE cumulative_bytes >= :threshold
                ORDER BY submit_time ASC
                LIMIT 1;
                """),
                {"threshold": threshold},
            )
            row = result.fetchone()
            return row[1] if row else None

    def truncate_results(self):
        TransformationResult.query.filter_by(request_id=self.request_id).delete()
        db.session.commit()

    def purge(self, session, object_store=None) -> int:
        """
        Tear down everything this transform owns, returning the log record count.

        Deletes the results, the shipped log records, the object store bucket and
        the request itself. Like LogMessage._delete_by this runs in the caller's
        transaction and never commits, so both the delete endpoint and the
        expiry sweep get the whole teardown as one atomic unit. truncate_results
        is not reusable here for exactly that reason - it commits.
        """
        session.query(TransformationResult).filter_by(
            request_id=self.request_id
        ).delete()

        purged_logs = LogMessage.delete_by_request_id(self.request_id, session=session)

        if (
            object_store
            and self.result_destination == TransformRequest.OBJECT_STORE_DEST
        ):
            if self.output_path:
                object_store.delete_bucket_and_contents(self.output_path)
            else:
                logger.warning(
                    f"Transform request {self.request_id} has no output_path "
                    "recorded; skipping bucket cleanup",
                    extra={"request_id": self.request_id},
                )

        session.delete(self)
        return purged_logs

    @property
    def all_files(self) -> List["DatasetFile"]:
        return DatasetFile.query.filter_by(dataset_id=self.did_id).all()

    @property
    def statistics(self) -> Optional[dict]:
        rslt_list = (
            db.session.query(
                TransformationResult.request_id,
                func.min(TransformationResult.transform_time).label("min_time"),
                func.max(TransformationResult.transform_time).label("max_time"),
                func.avg(TransformationResult.transform_time).label("avg_time"),
                func.sum(TransformationResult.transform_time).label("total_time"),
                func.avg(TransformationResult.avg_rate).label("avg_rate"),
                func.sum(TransformationResult.total_bytes).label("total_bytes"),
                func.sum(TransformationResult.total_events).label("total_events"),
            )
            .group_by(TransformationResult.request_id)
            .filter_by(request_id=self.request_id)
            .all()
        )

        if len(rslt_list) == 0:
            return None

        rslt = rslt_list[0]

        return {
            "min-time": int(rslt.min_time),
            "max-time": int(rslt.max_time),
            "avg-time": float(rslt.avg_time),
            "total-time": int(rslt.total_time),
            "avg-rate": float(rslt.avg_rate),
            "total-bytes": int(rslt.total_bytes),
            "total-events": int(rslt.total_events),
        }


class TransformationResult(db.Model):
    __tablename__ = "transform_result"

    id = db.Column(db.Integer, primary_key=True)
    file_id = db.Column(db.Integer, ForeignKey("files.id"))
    file_path = db.Column(db.String(512), unique=False, nullable=False)
    request_id = db.Column(db.String(48), unique=False, nullable=False)
    transform_status = db.Column(db.String(120), nullable=False)
    transform_time = db.Column(db.Integer, nullable=True)
    total_events = db.Column(db.BigInteger, nullable=True)
    total_bytes = db.Column(db.BigInteger, nullable=True)
    avg_rate = db.Column(db.Float, nullable=True)
    created_at = db.Column(DateTime, default=func.now(), nullable=False)
    s3_object_name = db.Column(db.String(512), unique=False, nullable=True)

    __table_args__ = (
        db.UniqueConstraint("file_id", "request_id", name="uix_file_request"),
        db.Index("ix_transform_result_created_at", "created_at", unique=False),
        db.Index("ix_transform_result_request_id", "request_id"),
    )

    @classmethod
    def to_json_list(cls, a_list):
        return [TransformationResult.to_json(msg) for msg in a_list]

    @classmethod
    def to_json(cls, x):
        return {
            "id": x.id,
            "request-id": x.request_id,
            "file-id": x.id,
            "file-path": x.file_path,
            "s3-object-name": x.s3_object_name,
            "transform_status": x.transform_status,
            "transform_time": x.transform_time,
            "total-events": x.total_events,
            "total-bytes": x.total_bytes,
            "avg-rate": x.avg_rate,
            "created_at": x.created_at.isoformat() if x.created_at else None,
        }

    def save_to_db(self):
        db.session.add(self)
        db.session.flush()


class DatasetStatus(str, Enum):
    created = "created"
    looking = "looking"
    complete = "complete"
    does_not_exist = "does_not_exist"
    bad_name = "bad_name"
    internal_failure = "internal_failure"


class Dataset(db.Model):
    __tablename__ = "datasets"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(1024), unique=False, nullable=False)
    last_used = db.Column(db.DateTime, nullable=False)
    last_updated = db.Column(db.DateTime, nullable=True)
    did_finder = db.Column(db.String(64), nullable=False)
    n_files = db.Column(db.Integer, default=0, nullable=True)
    size = db.Column(db.BigInteger, default=0, nullable=True)
    events = db.Column(db.BigInteger, default=0, nullable=True)
    lookup_status = db.Column(db.Enum(DatasetStatus), nullable=False)
    stale = db.Column(db.Boolean, default=False, nullable=False)

    files = relationship("DatasetFile", back_populates="dataset")
    transform_requests = relationship("TransformRequest", back_populates="dataset")

    __table_args__ = (
        db.Index(
            "ix_datasets_name", name, unique=True, postgresql_where=(stale.is_(False))
        ),
    )

    def save_to_db(self):
        db.session.add(self)
        db.session.commit()

    def to_json(self):
        iso_fmt = "%Y-%m-%dT%H:%M:%S.%fZ"
        result_obj = {
            "id": self.id,
            "name": self.name,
            "did_finder": self.did_finder,
            "n_files": self.n_files,
            "size": self.size,
            "events": self.events,
            "last_used": str(self.last_used.strftime(iso_fmt)),
            "last_updated": str(self.last_updated.strftime(iso_fmt)),
            "lookup_status": self.lookup_status,
            "is_stale": self.stale,
        }
        return result_obj

    @classmethod
    def find_by_name_with_lock(cls, name) -> Optional["Dataset"]:
        return cls.query.filter_by(name=name, stale=False).with_for_update().first()

    @classmethod
    def find_by_id(cls, id) -> Optional["Dataset"]:
        return cls.query.get(id)

    @classmethod
    def get_by_did_finder(cls, did_finder, show_deleted: bool = False) -> List[Dataset]:
        if show_deleted:
            return cls.query.filter_by(did_finder=did_finder)
        else:
            return cls.query.filter_by(did_finder=did_finder, stale=False)

    @classmethod
    def get_all(cls, show_deleted: bool = False) -> List[Dataset]:
        if show_deleted:
            return cls.query.all()
        else:
            return cls.query.filter_by(stale=False)

    @classmethod
    def delete_dataset(cls, dataset_id) -> Optional[bool]:
        dataset = cls.find_by_id(dataset_id)

        if not dataset:
            return None

        if dataset.stale:
            return False

        # Drop the DID finder log records for this dataset before the commit
        # below, so the purge and the stale flag land in one transaction.
        LogMessage.delete_by_dataset_id(dataset.id)

        dataset.stale = True
        dataset.save_to_db()

        return True


class DatasetFile(db.Model):
    __tablename__ = "files"

    id = db.Column(db.Integer, primary_key=True)
    dataset_id = db.Column(
        db.Integer, ForeignKey("datasets.id"), unique=False, nullable=False
    )
    adler32 = db.Column(db.String(48), nullable=True)
    file_size = db.Column(db.BigInteger, nullable=True)
    file_events = db.Column(db.BigInteger, nullable=True)
    paths = db.Column(db.Text(), unique=False, nullable=False)
    dataset = relationship("Dataset", back_populates="files")

    def to_json(self):
        return {
            "id": self.id,
            "adler32": self.adler32,
            "file_size": self.file_size,
            "file_events": self.file_events,
            "paths": self.paths,
        }

    def save_to_db(self):
        db.session.add(self)
        db.session.flush()

    @classmethod
    def get_by_id(cls, dataset_file_id):
        return cls.query.filter_by(id=dataset_file_id).one()


class LogMessage(db.Model):
    """
    Application log records shipped to Postgres by the Vector aggregator. The app
    never inserts into this table itself; it only reads records back and purges
    them when the transform or dataset they describe is deleted. Columns match
    the JSON event fields emitted by VectorFormatter, plus a UUID `id` minted by
    the aggregator's remap transform (kept as a plain string PK so Vector's
    `INSERT ... SELECT * FROM json_populate_recordset(...)` never has to
    populate a serial column).

    A record is keyed by either `request_id` (app, transformer and science
    container logs) or `dataset_id` (DID finder logs), never both; the unused
    column is null.

    Severity is stored as both a name and a number. `level` is what the UI
    renders; `level_no` is what gets compared, so the log grid's "this level and
    above" filter is one range predicate rather than an IN over an ordered list
    of level names. The vector aggregator derives the number from the name for
    every record it writes, so LEVELS below is only ever read, never written.
    """

    __tablename__ = "log_messages"

    id = db.Column(db.String(36), primary_key=True)
    timestamp = db.Column(DateTime(timezone=True))
    level = db.Column(db.String(16))
    level_no = db.Column(db.Integer)
    logger = db.Column(db.String(255))
    instance = db.Column(db.String(255))
    component = db.Column(db.String(64))
    message = db.Column(db.Text)
    request_id = db.Column(db.String(48))
    dataset_id = db.Column(db.Integer)
    extra = db.Column(db.JSON)

    # python's logging levelnos, which is what the aggregator writes into
    # level_no. Ordered least to most severe so it also drives the web log
    # grid's filter dropdown.
    LEVELS = {"DEBUG": 10, "INFO": 20, "WARNING": 30, "ERROR": 40, "CRITICAL": 50}

    # Default page size shared by the web log grid and the REST logs endpoint.
    PAGE_SIZE = 50

    __table_args__ = (
        # timestamp DESC rides along so the web log grid's "one transform,
        # newest first, 50 at a time" read is answered straight from the index
        # instead of sorting every record for the transform. level_no is
        # deliberately not in here: as a key column it would break that
        # ordering, and as an INCLUDE it buys nothing measurable, because the
        # grid selects whole rows and so visits the heap either way.
        # dataset_id needs no second column: a dataset's DID finder records
        # are few enough that sorting them for the REST logs endpoint is
        # cheap, so they are matched here and ordered in memory.
        db.Index(
            "ix_log_messages_request_id",
            request_id,
            timestamp.desc(),
            postgresql_where=request_id.isnot(None),
        ),
        db.Index(
            "ix_log_messages_dataset_id",
            dataset_id,
            postgresql_where=dataset_id.isnot(None),
        ),
    )

    @classmethod
    def level_no_for(cls, name: Optional[str]) -> Optional[int]:
        """
        The numeric severity for a level name, case insensitive. None for an
        empty or unrecognized name, leaving callers to decide whether that is
        "no filter" (the web grid) or a bad request (the REST endpoint).
        """
        if not name:
            return None
        return cls.LEVELS.get(name.upper())

    @classmethod
    def for_request(cls, request_id: Optional[str], **filters):
        """
        Query for a transform's log records, ready to paginate. See _filtered
        for the filters.

        An empty request_id matches nothing - filtering on None would match
        every DID finder record instead.
        """
        if not request_id:
            return cls.query.filter(false())
        return cls._filtered(cls.request_id == request_id, **filters)

    @classmethod
    def for_dataset(cls, dataset_id: Optional[int], **filters):
        """
        Query for a dataset's DID finder log records, ready to paginate. See
        _filtered for the filters.

        A null dataset_id matches nothing - filtering on None would match
        every transform record instead.
        """
        if dataset_id is None:
            return cls.query.filter(false())
        return cls._filtered(cls.dataset_id == dataset_id, **filters)

    @classmethod
    def _filtered(
        cls,
        owner_criterion: ColumnElement[bool],
        *,
        min_level_no: Optional[int] = None,
        component: Optional[str] = None,
        since: Optional[datetime] = None,
        newest_first: bool = True,
    ):
        """
        The records matching owner_criterion, narrowed by the optional filters.

        owner_criterion is a SQLAlchemy boolean expression that picks out the
        records belonging to one owner, i.e. the WHERE clause that scopes the
        query before any filter is applied. Every record has exactly one owner,
        either a transform or a dataset (see the class docstring), so in
        practice it is one of:

          - cls.request_id == "<uuid>"  a transform's records (for_request)
          - cls.dataset_id == 42        a dataset's DID finder records
                                        (for_dataset)

        It is an expression rather than an id so this method does not need to
        know which column it is filtering on, and the two public entry points
        share all of the narrowing and ordering below. Those entry points are
        also where a missing id is turned into a match-nothing query: passing
        `cls.request_id == None` here would become `request_id IS NULL`, which
        matches every DID finder record, so callers must never build an owner
        criterion from a null id.

        min_level_no keeps records at that severity and above; component keeps
        only records from that component; since keeps records strictly newer
        than it. id breaks timestamp ties so page boundaries are stable.
        """
        query = cls.query.filter(owner_criterion)
        if min_level_no is not None:
            query = query.filter(cls.level_no >= min_level_no)
        if component:
            query = query.filter(cls.component == component)
        if since is not None:
            query = query.filter(cls.timestamp > since)

        if newest_first:
            return query.order_by(cls.timestamp.desc(), cls.id.desc())
        return query.order_by(cls.timestamp.asc(), cls.id.asc())

    def to_json(self) -> dict:
        return {
            "timestamp": self.timestamp.isoformat() if self.timestamp else None,
            "level": self.level,
            "level_no": self.level_no,
            "logger": self.logger,
            "component": self.component,
            "message": self.message,
            "extra": self.extra,
        }

    @classmethod
    def _delete_by(cls, session, **criteria) -> int:
        """
        Purge the log records matching `criteria`, returning the row count.

        The delete runs in the caller's transaction and is never committed
        here: callers inside a `with session.begin():` block get it as part of
        that transaction, and callers on the implicit db.session commit for
        themselves.
        """
        session = session or db.session
        return (
            session.query(cls).filter_by(**criteria).delete(synchronize_session=False)
        )

    @classmethod
    def delete_by_request_id(cls, request_id: str, session=None) -> int:
        """
        Purge the log records for a transform request, returning the row count.

        An empty request_id deletes nothing - filtering on None would match
        every DID finder record instead.
        """
        if not request_id:
            return 0
        return cls._delete_by(session, request_id=request_id)

    @classmethod
    def delete_by_dataset_id(cls, dataset_id: int, session=None) -> int:
        """
        Purge the DID finder log records for a dataset, returning the row count.
        """
        if dataset_id is None:
            return 0
        return cls._delete_by(session, dataset_id=dataset_id)
