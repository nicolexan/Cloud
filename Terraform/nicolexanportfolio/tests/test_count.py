import unittest
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
import sys
import os

from botocore.exceptions import ClientError

# Ensure root directory is in path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

import view_counter as vc

IP = "203.0.113.7"


def make_event(ip=IP):
    return {"requestContext": {"http": {"sourceIp": ip}}}


def client_error(code, op="Op"):
    return ClientError({"Error": {"Code": code, "Message": code}}, op)


@patch("view_counter.s3")
@patch("view_counter.table")
class TestLambdaHandler(unittest.TestCase):

    def setUp(self):
        self.now = datetime.now(timezone.utc)

    def body(self, response):
        self.assertEqual(response["statusCode"], 200)
        return json.loads(response["body"])

    def test_first_visit_creates_marker_and_counts(self, mock_table, mock_s3):
        mock_s3.head_object.side_effect = client_error("404", "HeadObject")
        mock_table.update_item.return_value = {"Attributes": {"views": 6}}

        body = self.body(vc.lambda_handler(make_event(), None))

        self.assertEqual(body["views"], 6)
        put_kwargs = mock_s3.put_object.call_args.kwargs
        self.assertEqual(put_kwargs["IfNoneMatch"], "*")
        self.assertNotIn("IfMatch", put_kwargs)
        mock_table.update_item.assert_called_once()
        mock_table.get_item.assert_not_called()

    def test_repeat_visit_within_window_not_counted(self, mock_table, mock_s3):
        mock_s3.head_object.return_value = {
            "LastModified": self.now - timedelta(hours=2), "ETag": '"abc"'}
        mock_table.get_item.return_value = {"Item": {"ID": "nicolexanportfolio", "views": 6}}

        body = self.body(vc.lambda_handler(make_event(), None))

        self.assertEqual(body["views"], 6)
        mock_s3.put_object.assert_not_called()
        mock_table.update_item.assert_not_called()

    def test_visit_after_window_refreshes_marker_and_counts(self, mock_table, mock_s3):
        mock_s3.head_object.return_value = {
            "LastModified": self.now - timedelta(hours=25), "ETag": '"abc"'}
        mock_table.update_item.return_value = {"Attributes": {"views": 7}}

        body = self.body(vc.lambda_handler(make_event(), None))

        self.assertEqual(body["views"], 7)
        put_kwargs = mock_s3.put_object.call_args.kwargs
        self.assertEqual(put_kwargs["IfMatch"], '"abc"')
        self.assertNotIn("IfNoneMatch", put_kwargs)
        mock_table.update_item.assert_called_once()

    def test_concurrent_first_visit_counted_once(self, mock_table, mock_s3):
        mock_s3.head_object.side_effect = client_error("404", "HeadObject")
        mock_s3.put_object.side_effect = client_error("PreconditionFailed", "PutObject")
        mock_table.get_item.return_value = {"Item": {"views": 6}}

        body = self.body(vc.lambda_handler(make_event(), None))

        self.assertEqual(body["views"], 6)
        mock_table.update_item.assert_not_called()

    def test_concurrent_refresh_conflict_counted_once(self, mock_table, mock_s3):
        mock_s3.head_object.return_value = {
            "LastModified": self.now - timedelta(hours=30), "ETag": '"abc"'}
        mock_s3.put_object.side_effect = client_error("ConditionalRequestConflict", "PutObject")
        mock_table.get_item.return_value = {"Item": {"views": 6}}

        body = self.body(vc.lambda_handler(make_event(), None))

        self.assertEqual(body["views"], 6)
        mock_table.update_item.assert_not_called()

    def test_raw_ip_is_never_stored(self, mock_table, mock_s3):
        mock_s3.head_object.side_effect = client_error("404", "HeadObject")
        mock_table.update_item.return_value = {"Attributes": {"views": 1}}

        vc.lambda_handler(make_event(), None)

        key = mock_s3.put_object.call_args.kwargs["Key"]
        self.assertTrue(key.startswith("visitors/"))
        self.assertNotIn(IP, key)
        self.assertEqual(key, vc.visitor_key(IP))

    def test_different_ips_get_different_markers(self, mock_table, mock_s3):
        self.assertNotEqual(vc.visitor_key("203.0.113.7"), vc.visitor_key("203.0.113.8"))

    def test_missing_source_ip_still_works(self, mock_table, mock_s3):
        mock_s3.head_object.side_effect = client_error("404", "HeadObject")
        mock_table.update_item.return_value = {"Attributes": {"views": 3}}

        body = self.body(vc.lambda_handler({}, None))

        self.assertEqual(body["views"], 3)

    def test_unexpected_s3_error_is_raised(self, mock_table, mock_s3):
        mock_s3.head_object.side_effect = client_error("403", "HeadObject")

        with self.assertRaises(ClientError):
            vc.lambda_handler(make_event(), None)
        mock_table.update_item.assert_not_called()


if __name__ == "__main__":
    unittest.main()
