# SPDX-License-Identifier: AGPL-3.0-or-later
"""The AWS backend: jobs and counters in DynamoDB, files in S3, and lanes as Lambda invocations.

Every change to a job is one conditional write, so lanes running in separate invocations
agree on who does what. Nothing here retries work: the Lambda client makes one attempt,
and the writes that botocore may resend are written so that a resend changes nothing.
"""

from __future__ import annotations

import json
import logging
import secrets
import time
from decimal import Decimal
from pathlib import Path

import boto3
from boto3.dynamodb.types import TypeDeserializer
from botocore.config import Config
from botocore.exceptions import ClientError

from app.config import Settings
from app.engine import engine_version
from app.jobs import Charge, Job, upload_name

log = logging.getLogger("omr")

DAY = 86400
_des = TypeDeserializer()


def _n(x: float | int) -> dict:
    return {"N": str(round(x, 3) if isinstance(x, float) else x)}


def _s(x: str) -> dict:
    return {"S": x}


def _code(e: ClientError) -> str:
    return e.response.get("Error", {}).get("Code", "")


def _num(x) -> float | None:
    return None if x is None else float(x)


def _job_from(item: dict) -> Job:
    d = {k: _des.deserialize(v) for k, v in item.items()}
    return Job(
        id=d["pk"].split("#", 1)[1],
        page_bytes=[int(b) for b in d["page_bytes"]],
        page_types=list(d["page_types"]),
        created_at=float(d["created"]),
        upload_expires_at=float(d["upload_exp"]),
        status=d["st"],
        started_at=_num(d.get("started")),
        finished_at=_num(d.get("finished")),
        expires_at=_num(d.get("expires")),
        deadline=_num(d.get("deadline")),
        lanes=int(d.get("lanes", 0)),
        lane_owner={int(k): v for k, v in (d.get("lane_owner") or {}).items()},
        lanes_done={int(k) for k in (d.get("lanes_done") or {})},
        finisher=d.get("finisher"),
        page_seconds={int(k): float(v) for k, v in (d.get("page_seconds") or {}).items()},
        error=dict(d["err"]) if d.get("err") else None,
    )


class DynamoJobs:
    def __init__(self, table: str, client, settle_client=None) -> None:
        self.table = table
        self.db = client
        # Settling must never be sent twice: a resent settle would undercount.
        self.settle_db = settle_client or client

    def _key(self, job_id: str) -> dict:
        return {"pk": _s(f"job#{job_id}")}

    def _update(self, job_id: str, expression: str, condition: str, values: dict, names: dict | None = None,
                returns: bool = False) -> dict | None:
        """One conditional update. None if the condition failed."""
        names = {"#st": "st", **(names or {})}
        args = {
            "TableName": self.table,
            "Key": self._key(job_id),
            "UpdateExpression": expression,
            "ConditionExpression": condition,
            "ExpressionAttributeNames": {k: v for k, v in names.items() if k in expression + condition},
            "ExpressionAttributeValues": values,
        }
        if returns:
            args["ReturnValues"] = "ALL_NEW"
        try:
            answer = self.db.update_item(**args)
        except ClientError as e:
            if _code(e) == "ConditionalCheckFailedException":
                return None
            raise
        return answer.get("Attributes", {}) if returns else {}

    def create(self, job: Job) -> None:
        self.db.put_item(
            TableName=self.table,
            Item={
                **self._key(job.id),
                "st": _s(job.status),
                "page_bytes": {"L": [_n(b) for b in job.page_bytes]},
                "page_types": {"L": [_s(t) for t in job.page_types]},
                "created": _n(job.created_at),
                "upload_exp": _n(job.upload_expires_at),
                "ttl": _n(int(job.created_at) + DAY),
            },
            ConditionExpression="attribute_not_exists(pk)",
        )

    def get(self, job_id: str) -> Job | None:
        item = self.db.get_item(TableName=self.table, Key=self._key(job_id), ConsistentRead=True).get("Item")
        return _job_from(item) if item else None

    def all(self) -> list[Job]:
        jobs, start = [], None
        while True:
            args = {
                "TableName": self.table,
                "FilterExpression": "begins_with(pk, :p)",
                "ExpressionAttributeValues": {":p": _s("job#")},
                "ConsistentRead": True,
            }
            if start:
                args["ExclusiveStartKey"] = start
            page = self.db.scan(**args)
            jobs += [_job_from(i) for i in page.get("Items", [])]
            start = page.get("LastEvaluatedKey")
            if not start:
                return jobs

    def delete(self, job_id: str) -> None:
        self.db.delete_item(TableName=self.table, Key=self._key(job_id))

    def start(self, job_id: str, lanes: int, deadline: float | None, charge: Charge) -> str:
        now = time.time()
        job_set = "SET #st = :queued, lanes = :lanes, lane_owner = :m, lanes_done = :m, page_seconds = :m"
        job_values = {":queued": _s("queued"), ":uploading": _s("uploading"), ":lanes": _n(lanes), ":m": {"M": {}}}
        if deadline is not None:
            job_set += ", deadline = :dl"
            job_values[":dl"] = _n(deadline)
        day = {
            "TableName": self.table,
            "Key": {"pk": _s(f"day#{charge.day}")},
            "UpdateExpression": "ADD n :pages SET #ttl = if_not_exists(#ttl, :ttl)",
            "ExpressionAttributeNames": {"#ttl": "ttl"},
            "ExpressionAttributeValues": {":pages": _n(charge.pages), ":ttl": _n(int(now) + 3 * DAY)},
        }
        if charge.day_limit:
            day["ConditionExpression"] = "attribute_not_exists(n) OR n <= :most"
            day["ExpressionAttributeValues"][":most"] = _n(charge.day_limit - charge.pages)
        month = {
            "TableName": self.table,
            "Key": {"pk": _s(f"month#{charge.month}")},
            "UpdateExpression": "ADD gb :gb SET #ttl = if_not_exists(#ttl, :ttl)",
            "ExpressionAttributeNames": {"#ttl": "ttl"},
            "ExpressionAttributeValues": {":gb": _n(float(charge.gb_seconds)), ":ttl": _n(int(now) + 40 * DAY)},
        }
        if charge.month_limit:
            month["ConditionExpression"] = "attribute_not_exists(gb) OR gb <= :most"
            month["ExpressionAttributeValues"][":most"] = _n(float(charge.month_limit - charge.gb_seconds))
        items = [
            {
                "Update": {
                    "TableName": self.table,
                    "Key": self._key(job_id),
                    "UpdateExpression": job_set,
                    "ConditionExpression": "#st = :uploading",
                    "ExpressionAttributeNames": {"#st": "st"},
                    "ExpressionAttributeValues": job_values,
                }
            },
            {"Update": day},
            {"Update": month},
        ]
        # A fresh token for each attempt: botocore may resend one attempt safely, and a
        # second start of the same job can't be mistaken for a resend of the first.
        nonce = secrets.token_hex(4)
        for attempt in range(4):
            try:
                self.db.transact_write_items(TransactItems=items, ClientRequestToken=f"{job_id}-{nonce}-{attempt}")
                return "started"
            except ClientError as e:
                if _code(e) != "TransactionCanceledException":
                    raise
                reasons = [r.get("Code", "None") for r in e.response.get("CancellationReasons", [])]
            if reasons and reasons[0] == "ConditionalCheckFailed":
                return "not_uploading"
            if len(reasons) > 1 and reasons[1] == "ConditionalCheckFailed":
                return "daily_limit"
            if len(reasons) > 2 and reasons[2] == "ConditionalCheckFailed":
                return "monthly_limit"
            # Another start touched a counter at the same moment. Nothing was written.
            time.sleep(0.1 * (attempt + 1))
        raise RuntimeError("the start kept colliding with others")

    def claim_lane(self, job_id: str, lane: int, token: str, now: float) -> Job | None:
        item = self._update(
            job_id,
            "SET lane_owner.#l = :tok, #st = :running, started = if_not_exists(started, :now)",
            "(#st = :queued OR #st = :running) AND (attribute_not_exists(lane_owner.#l) OR lane_owner.#l = :tok)",
            {":tok": _s(token), ":running": _s("running"), ":queued": _s("queued"), ":now": _n(now)},
            {"#l": str(lane)},
            returns=True,
        )
        return _job_from(item) if item else None

    def record_page(self, job_id: str, page: int, seconds: float) -> bool:
        return self._update(
            job_id, "SET page_seconds.#p = :sec", "#st = :running",
            {":sec": _n(float(seconds)), ":running": _s("running")}, {"#p": str(page)},
        ) is not None

    def finish_lane(self, job_id: str, lane: int) -> int | None:
        item = self._update(
            job_id, "SET lanes_done.#l = :t", "#st = :running",
            {":t": {"BOOL": True}, ":running": _s("running")}, {"#l": str(lane)}, returns=True,
        )
        return None if item is None else len(item.get("lanes_done", {}).get("M", {}))

    def claim_finish(self, job_id: str, token: str) -> bool:
        return self._update(
            job_id, "SET finisher = :tok",
            "#st = :running AND (attribute_not_exists(finisher) OR finisher = :tok)",
            {":tok": _s(token), ":running": _s("running")},
        ) is not None

    def complete(self, job_id: str, token: str, now: float, ttl: float) -> bool:
        return self._update(
            job_id, "SET #st = :done, finished = :now, expires = :exp, #ttl = :ttl",
            "#st = :running AND finisher = :tok",
            {":done": _s("done"), ":running": _s("running"), ":tok": _s(token), ":now": _n(now),
             ":exp": _n(now + ttl), ":ttl": _n(int(now + ttl) + 3600)},
            {"#ttl": "ttl"},
        ) is not None

    def fail(self, job_id: str, error: dict, now: float, ttl: float) -> bool:
        return self._update(
            job_id, "SET #st = :failed, err = :err, finished = :now, expires = :exp, #ttl = :ttl",
            "#st IN (:u, :q, :r)",
            {":failed": _s("failed"), ":u": _s("uploading"), ":q": _s("queued"), ":r": _s("running"),
             ":err": {"M": {"code": _s(error["code"]), "message": _s(error["message"])}},
             ":now": _n(now), ":exp": _n(now + ttl), ":ttl": _n(int(now + ttl) + 3600)},
            {"#ttl": "ttl"},
        ) is not None

    def usage(self, day: str, month: str) -> tuple[int, float]:
        def get(key: str, attribute: str) -> Decimal:
            item = self.db.get_item(TableName=self.table, Key={"pk": _s(key)}, ConsistentRead=True).get("Item")
            return _des.deserialize(item[attribute]) if item and attribute in item else Decimal(0)

        return int(get(f"day#{day}", "n")), float(get(f"month#{month}", "gb"))

    def settle(self, month: str, delta: float) -> None:
        try:
            self.settle_db.update_item(
                TableName=self.table,
                Key={"pk": _s(f"month#{month}")},
                UpdateExpression="ADD gb :d",
                ConditionExpression="attribute_exists(gb)",
                ExpressionAttributeValues={":d": _n(float(delta))},
            )
        except ClientError as e:
            # The reservation stands, which overcounts: the safe side.
            log.info("settling %s failed: %s", month, _code(e))


class S3Blobs:
    def __init__(self, bucket: str, client, upload_seconds: int) -> None:
        self.bucket = bucket
        self.s3 = client
        self.upload_seconds = upload_seconds

    @staticmethod
    def _key(job_id: str, name: str) -> str:
        return f"jobs/{job_id}/{name}"

    def upload_target(self, job: Job, page: int, base_url: str) -> dict:
        kind = job.page_types[page - 1]
        # Content-Length and Content-Type are signed, so S3 refuses a body of any other
        # size or type.
        url = self.s3.generate_presigned_url(
            "put_object",
            Params={
                "Bucket": self.bucket,
                "Key": self._key(job.id, upload_name(page)),
                "ContentType": kind,
                "ContentLength": job.page_bytes[page - 1],
            },
            ExpiresIn=self.upload_seconds,
            HttpMethod="PUT",
        )
        return {"page": page, "method": "PUT", "url": url, "headers": {"Content-Type": kind}}

    def size(self, job_id: str, name: str) -> int | None:
        try:
            return int(self.s3.head_object(Bucket=self.bucket, Key=self._key(job_id, name))["ContentLength"])
        except ClientError as e:
            if _code(e) in ("404", "NoSuchKey", "NotFound"):
                return None
            raise

    def fetch(self, job_id: str, name: str, path: Path) -> bool:
        try:
            answer = self.s3.get_object(Bucket=self.bucket, Key=self._key(job_id, name))
        except ClientError as e:
            if _code(e) in ("404", "NoSuchKey", "NotFound"):
                return False
            raise
        with open(path, "wb") as out:
            for chunk in answer["Body"].iter_chunks(1024 * 1024):
                out.write(chunk)
        return True

    def put_text(self, job_id: str, name: str, text: str) -> None:
        self.s3.put_object(
            Bucket=self.bucket, Key=self._key(job_id, name), Body=text.encode("utf-8"),
            ContentType="application/vnd.recordare.musicxml+xml",
        )

    def get_text(self, job_id: str, name: str) -> str | None:
        try:
            answer = self.s3.get_object(Bucket=self.bucket, Key=self._key(job_id, name))
        except ClientError as e:
            if _code(e) in ("404", "NoSuchKey", "NotFound"):
                return None
            raise
        return answer["Body"].read().decode("utf-8")

    def _delete_keys(self, keys: list[str]) -> None:
        for i in range(0, len(keys), 1000):
            batch = keys[i : i + 1000]
            if batch:
                self.s3.delete_objects(
                    Bucket=self.bucket, Delete={"Objects": [{"Key": k} for k in batch], "Quiet": True}
                )

    def delete(self, job_id: str, names: list[str]) -> None:
        self._delete_keys([self._key(job_id, n) for n in names])

    def _list(self, prefix: str) -> list[dict]:
        found, token = [], None
        while True:
            args = {"Bucket": self.bucket, "Prefix": prefix}
            if token:
                args["ContinuationToken"] = token
            page = self.s3.list_objects_v2(**args)
            found += page.get("Contents", [])
            token = page.get("NextContinuationToken")
            if not token:
                return found

    def delete_job(self, job_id: str) -> None:
        self._delete_keys([o["Key"] for o in self._list(f"jobs/{job_id}/")])

    def job_ids(self, older_than: float) -> set[str]:
        return {
            o["Key"].split("/")[1]
            for o in self._list("jobs/")
            if o["Key"].count("/") >= 2 and o["LastModified"].timestamp() < older_than
        }


class LambdaLauncher:
    name = "aws"
    engine_name = "homr"
    ready = True

    def __init__(self, function: str, client) -> None:
        self.function = function
        self.client = client
        self.engine_version = engine_version()

    def launch(self, job_id: str, lane: int, lane_size: int, month: str, reserved: float) -> None:
        payload = {"job": job_id, "lane": lane, "size": lane_size, "month": month, "reserved": reserved}
        answer = self.client.invoke(
            FunctionName=self.function, InvocationType="Event", Payload=json.dumps(payload).encode()
        )
        if answer.get("StatusCode") != 202:
            raise RuntimeError(f"invoke answered {answer.get('StatusCode')}")


def clients(s: Settings) -> dict:
    region = s.region
    retrying = Config(region_name=region, retries={"mode": "standard", "total_max_attempts": 3},
                      connect_timeout=5, read_timeout=20)
    once = Config(region_name=region, retries={"mode": "standard", "total_max_attempts": 1},
                  connect_timeout=5, read_timeout=20)
    # Regional endpoint and SigV4, as opt-in regions such as af-south-1 require for
    # presigned URLs.
    s3_config = retrying.merge(Config(signature_version="s3v4", s3={"addressing_style": "virtual"}))
    return {
        "dynamodb": boto3.client("dynamodb", config=retrying),
        "dynamodb_once": boto3.client("dynamodb", config=once),
        "s3": boto3.client("s3", endpoint_url=f"https://s3.{region}.amazonaws.com", config=s3_config),
        "lambda": boto3.client("lambda", config=once),
    }


def aws_backend(s: Settings):
    from app.main import Backend

    c = clients(s)
    return Backend(
        DynamoJobs(s.table, c["dynamodb"], c["dynamodb_once"]),
        S3Blobs(s.bucket, c["s3"], s.upload_seconds),
        LambdaLauncher(s.worker_function, c["lambda"]),
    )
