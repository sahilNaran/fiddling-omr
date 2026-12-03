# SPDX-License-Identifier: AGPL-3.0-or-later
"""The AWS backend against botocore's Stubber, and the two Lambda entry points.

No network: every client has made-up credentials and a stubbed answer for each call.
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlparse

os.environ["AWS_EC2_METADATA_DISABLED"] = "true"
SERVICE_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SERVICE_ROOT))

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from botocore.stub import ANY, Stubber

from app import handlers
from app.aws import DynamoJobs, LambdaLauncher, S3Blobs, clients
from app.config import Settings
from app.jobs import Charge, Job
from app.local import DiskBlobs, MemoryJobs
from app.main import Backend

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_api import FakeReader  # noqa: E402

CREDS = {"aws_access_key_id": "AKIDTEST", "aws_secret_access_key": "secret", "region_name": "eu-west-2"}


def _client(service: str, **kw):
    return boto3.client(service, **CREDS, **kw)


def _job_item(status: str = "queued", **extra) -> dict:
    item = {
        "pk": {"S": "job#abcdefghijklmnopqrstuv"},
        "st": {"S": status},
        "page_bytes": {"L": [{"N": "10"}, {"N": "20"}]},
        "page_types": {"L": [{"S": "image/jpeg"}, {"S": "image/png"}]},
        "created": {"N": "1764670000.5"},
        "upload_exp": {"N": "1764670600.5"},
        "lanes": {"N": "2"},
        "lane_owner": {"M": {"0": {"S": "tok"}}},
        "lanes_done": {"M": {}},
        "page_seconds": {"M": {"1": {"N": "23.4"}}},
    }
    item.update(extra)
    return item


def _cancelled(*codes: str) -> dict:
    return {"service_error_code": "TransactionCanceledException",
            "service_message": "cancelled",
            "response_meta": {},
            "modeled_fields": {"CancellationReasons": [{"Code": c} for c in codes]}}


class DynamoJobsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = _client("dynamodb")
        self.stub = Stubber(self.db)
        self.stub.activate()
        self.addCleanup(self.stub.deactivate)
        self.jobs = DynamoJobs("fiddling-reader-test", self.db)
        self.charge = Charge("2026-12-02", 2, 60, "2026-12", 500.0, 350_000)

    def _start_fails(self, *codes: str) -> str:
        self.stub.add_client_error("transact_write_items", **_cancelled(*codes))
        return self.jobs.start("abcdefghijklmnopqrstuv", 2, 1764671000.0, self.charge)

    def test_start_charges_both_counters_in_one_transaction(self) -> None:
        def check(params: dict) -> None:
            job, day, month = (i["Update"] for i in params["TransactItems"])
            self.assertEqual(job["ConditionExpression"], "#st = :uploading")
            self.assertEqual(day["Key"], {"pk": {"S": "day#2026-12-02"}})
            self.assertEqual(day["ExpressionAttributeValues"][":most"], {"N": "58"})
            self.assertEqual(month["Key"], {"pk": {"S": "month#2026-12"}})
            self.assertEqual(month["ExpressionAttributeValues"][":most"], {"N": "349500.0"})
            self.assertEqual(month["ExpressionAttributeValues"][":gb"], {"N": "500.0"})
            self.assertLessEqual(len(params["ClientRequestToken"]), 36)

        captured = {}
        self.stub.add_response("transact_write_items", {}, {"TransactItems": ANY, "ClientRequestToken": ANY})
        self.db.meta.events.register("provide-client-params.dynamodb.TransactWriteItems",
                                     lambda params, **_: captured.update(params))
        self.assertEqual(self.jobs.start("abcdefghijklmnopqrstuv", 2, 1764671000.0, self.charge), "started")
        check(captured)

    def test_start_reports_which_condition_failed(self) -> None:
        self.assertEqual(self._start_fails("ConditionalCheckFailed", "None", "None"), "not_uploading")
        self.assertEqual(self._start_fails("None", "ConditionalCheckFailed", "None"), "daily_limit")
        self.assertEqual(self._start_fails("None", "None", "ConditionalCheckFailed"), "monthly_limit")
        # Both ceilings: the day is named first.
        self.assertEqual(self._start_fails("None", "ConditionalCheckFailed", "ConditionalCheckFailed"), "daily_limit")

    def test_start_tries_again_after_a_collision_with_a_fresh_token(self) -> None:
        tokens = []
        self.db.meta.events.register("provide-client-params.dynamodb.TransactWriteItems",
                                     lambda params, **_: tokens.append(params["ClientRequestToken"]))
        self.stub.add_client_error("transact_write_items", **_cancelled("None", "TransactionConflict", "None"))
        self.stub.add_response("transact_write_items", {})
        with mock.patch("app.aws.time.sleep"):
            self.assertEqual(self.jobs.start("abcdefghijklmnopqrstuv", 2, None, self.charge), "started")
        self.assertEqual(len(set(tokens)), 2)

    def test_no_ceiling_means_no_condition(self) -> None:
        captured = {}
        self.db.meta.events.register("provide-client-params.dynamodb.TransactWriteItems",
                                     lambda params, **_: captured.update(params))
        self.stub.add_response("transact_write_items", {})
        self.jobs.start("abcdefghijklmnopqrstuv", 1, None, Charge("d", 1, 0, "m", 5.0, 0))
        _, day, month = (i["Update"] for i in captured["TransactItems"])
        self.assertNotIn("ConditionExpression", day)
        self.assertNotIn("ConditionExpression", month)

    def test_claim_lane(self) -> None:
        self.stub.add_response("update_item", {"Attributes": _job_item("running")})
        job = self.jobs.claim_lane("abcdefghijklmnopqrstuv", 0, "tok", 1.0)
        self.assertEqual((job.status, job.pages, job.lanes, job.page_seconds), ("running", 2, 2, {1: 23.4}))
        self.assertEqual(job.lane_owner, {0: "tok"})
        self.stub.add_client_error("update_item", service_error_code="ConditionalCheckFailedException")
        self.assertIsNone(self.jobs.claim_lane("abcdefghijklmnopqrstuv", 0, "other", 1.0))

    def test_finish_lane_counts_and_stops_on_a_stopped_job(self) -> None:
        done = _job_item("running", lanes_done={"M": {"0": {"BOOL": True}, "1": {"BOOL": True}}})
        self.stub.add_response("update_item", {"Attributes": done})
        self.assertEqual(self.jobs.finish_lane("abcdefghijklmnopqrstuv", 1), 2)
        self.stub.add_client_error("update_item", service_error_code="ConditionalCheckFailedException")
        self.assertIsNone(self.jobs.finish_lane("abcdefghijklmnopqrstuv", 1))

    def test_other_errors_are_not_swallowed(self) -> None:
        self.stub.add_client_error("update_item", service_error_code="ProvisionedThroughputExceededException")
        with self.assertRaises(ClientError):
            self.jobs.record_page("abcdefghijklmnopqrstuv", 1, 2.0)

    def test_settle_failure_leaves_the_reservation(self) -> None:
        self.stub.add_client_error("update_item", service_error_code="ConditionalCheckFailedException")
        self.jobs.settle("2026-12", -400.0)  # logs, doesn't raise
        self.stub.assert_no_pending_responses()

    def test_get_and_usage(self) -> None:
        self.stub.add_response("get_item", {"Item": _job_item("done", err={"M": {}}, finished={"N": "5"})})
        job = self.jobs.get("abcdefghijklmnopqrstuv")
        self.assertEqual((job.id, job.status, job.page_types), ("abcdefghijklmnopqrstuv", "done", ["image/jpeg", "image/png"]))
        self.stub.add_response("get_item", {"Item": {"pk": {"S": "day#d"}, "n": {"N": "12"}}})
        self.stub.add_response("get_item", {})
        self.assertEqual(self.jobs.usage("d", "m"), (12, 0.0))


class S3BlobsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.s3 = _client("s3", endpoint_url="https://s3.af-south-1.amazonaws.com",
                          config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}))
        self.blobs = S3Blobs("fiddling-reader-test", self.s3, 600)

    def test_presigned_upload_signs_its_size_and_type_on_the_regional_endpoint(self) -> None:
        job = Job(id="abcdefghijklmnopqrstuv", page_bytes=[1234], page_types=["image/png"],
                  created_at=0, upload_expires_at=600)
        target = self.blobs.upload_target(job, 1, "unused")
        url = urlparse(target["url"])
        self.assertEqual(url.netloc, "fiddling-reader-test.s3.af-south-1.amazonaws.com")
        self.assertEqual(url.path, "/jobs/abcdefghijklmnopqrstuv/upload-01")
        q = parse_qs(url.query)
        self.assertEqual(q["X-Amz-SignedHeaders"], ["content-length;content-type;host"])
        self.assertEqual(q["X-Amz-Expires"], ["600"])
        self.assertEqual(q["X-Amz-Algorithm"], ["AWS4-HMAC-SHA256"])
        self.assertEqual(target["headers"], {"Content-Type": "image/png"})
        self.assertEqual(target["method"], "PUT")

    def test_missing_objects(self) -> None:
        stub = Stubber(self.s3)
        stub.add_client_error("head_object", service_error_code="404", http_status_code=404)
        stub.add_response("head_object", {"ContentLength": 99})
        stub.add_client_error("get_object", service_error_code="NoSuchKey", http_status_code=404)
        with stub:
            self.assertIsNone(self.blobs.size("j", "upload-01"))
            self.assertEqual(self.blobs.size("j", "upload-01"), 99)
            self.assertIsNone(self.blobs.get_text("j", "score.musicxml"))

    def test_job_ids_only_counts_old_objects(self) -> None:
        import datetime as dt

        stub = Stubber(self.s3)
        old = dt.datetime.fromtimestamp(1000, dt.UTC)
        new = dt.datetime.fromtimestamp(5000, dt.UTC)
        stub.add_response("list_objects_v2", {"Contents": [
            {"Key": "jobs/a/upload-01", "LastModified": old},
            {"Key": "jobs/b/upload-01", "LastModified": new},
        ]})
        with stub:
            self.assertEqual(self.blobs.job_ids(2000), {"a"})


class LambdaLauncherTests(unittest.TestCase):
    def test_launch_is_one_async_invoke(self) -> None:
        client = _client("lambda")
        stub = Stubber(client)
        stub.add_response("invoke", {"StatusCode": 202}, {
            "FunctionName": "fiddling-reader-test-worker", "InvocationType": "Event", "Payload": ANY})
        with stub:
            LambdaLauncher("fiddling-reader-test-worker", client).launch("j", 1, 3, "2026-12", 735.0)

    def test_the_clients_that_must_not_retry_dont(self) -> None:
        with mock.patch.dict(os.environ, {"AWS_ACCESS_KEY_ID": "AKIDTEST", "AWS_SECRET_ACCESS_KEY": "x"}):
            c = clients(Settings(region="af-south-1"))
        # botocore's max_attempts counts retries; total_max_attempts counts every attempt.
        self.assertEqual(c["lambda"].meta.config.retries["total_max_attempts"], 1)
        self.assertEqual(c["dynamodb_once"].meta.config.retries["total_max_attempts"], 1)
        self.assertEqual(c["s3"].meta.endpoint_url, "https://s3.af-south-1.amazonaws.com")


class Context:
    def __init__(self, remaining_ms: int = 900_000) -> None:
        self.remaining_ms = remaining_ms

    def get_remaining_time_in_millis(self) -> int:
        return self.remaining_ms


class HandlerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.work = Path(tempfile.mkdtemp(prefix="omr-handler-"))
        self.addCleanup(shutil.rmtree, self.work, True)
        self.s = Settings(work_dir=self.work, workers_per_job=1)
        self.store, self.blobs, self.reader = MemoryJobs(), DiskBlobs(self.work / "jobs"), FakeReader()
        handlers._worker = (self.s, Backend(self.store, self.blobs, None), self.reader)
        self.addCleanup(setattr, handlers, "_worker", None)
        self.job = Job(id="handlerjob000000000000", page_bytes=[4], page_types=["image/png"],
                       created_at=time.time(), upload_expires_at=time.time() + 600)
        self.store.create(self.job)
        self.blobs.write(self.job.id, "upload-01", b"abcd")
        self.store.start(self.job.id, 1, None, Charge("d", 1, 0, "2026-12", 1000.0, 0))

    def event(self) -> dict:
        return {"job": self.job.id, "lane": 0, "size": 1, "month": "2026-12", "reserved": 1000.0}

    def test_a_lane_settles_its_reservation_down_to_what_it_used(self) -> None:
        self.assertEqual(handlers.worker(self.event(), Context()), {"result": "done"})
        used = self.store.usage("d", "2026-12")[1]
        self.assertGreater(used, 0)
        self.assertLess(used, 10, "the 1000 reserved came back, less what was used")

    def test_a_second_delivery_does_nothing_and_gives_back_nothing(self) -> None:
        handlers.worker(self.event(), Context())
        after_first = self.store.usage("d", "2026-12")[1]
        self.assertEqual(handlers.worker(self.event(), Context()), {"result": "skipped"})
        self.assertGreaterEqual(self.store.usage("d", "2026-12")[1], after_first)
        self.assertEqual(self.reader.read_pages, [1])

    def test_the_lane_stops_before_lambda_would_kill_it(self) -> None:
        # Fifteen seconds left is all margin: no time to read a page.
        self.assertEqual(handlers.worker(self.event(), Context(remaining_ms=15_000)), {"result": "failed"})
        self.assertEqual(self.store.get(self.job.id).error["code"], "timeout")

    def test_api_routes_http_and_the_sweep(self) -> None:
        from mangum import Mangum

        from app.main import build_app
        from test_api import FakeAwsLauncher

        app = build_app(Backend(self.store, self.blobs, FakeAwsLauncher()), self.s)
        handlers._api = (app, Mangum(app, lifespan="off"))
        self.addCleanup(setattr, handlers, "_api", None)
        event = {
            "version": "2.0", "routeKey": "$default", "rawPath": "/health", "rawQueryString": "",
            "headers": {"host": "x.lambda-url.eu-west-2.on.aws"},
            "requestContext": {"http": {"method": "GET", "path": "/health", "protocol": "HTTP/1.1",
                                        "sourceIp": "203.0.113.1", "userAgent": "test"},
                               "domainName": "x.lambda-url.eu-west-2.on.aws", "stage": "$default"},
            "isBase64Encoded": False,
        }
        answer = handlers.api(event, Context())
        self.assertEqual(answer["statusCode"], 200)
        self.assertIn('"status":"ok"', answer["body"])
        swept = handlers.api({"source": "aws.events", "detail-type": "Scheduled Event"}, Context())
        self.assertEqual(swept["jobs"], 1)


if __name__ == "__main__":
    unittest.main()
