import unittest
import json
from unittest.mock import patch
import sys
import os

from botocore.exceptions import ClientError

# Ensure root directory is in path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

import view_counter as vc

IP = "203.0.113.7"
NOW = 1_800_000_000


def make_event(ip=IP):
    return {"requestContext": {"http": {"sourceIp": ip}}}


def client_error(code, op="PutItem"):
    return ClientError({"Error": {"Code": code, "Message": code}}, op)


@patch("view_counter.time.time", return_value=NOW)
@patch("view_counter.table")
class TestLambdaHandler(unittest.TestCase):

    def body(self, response):
        self.assertEqual(response["statusCode"], 200)
        return json.loads(response["body"])

    def test_new_visitor_creates_marker_and_counts(self, mock_table, _time):
        mock_table.update_item.return_value = {"Attributes": {"views": 6}}

        body = self.body(vc.lambda_handler(make_event(), None))

        self.assertEqual(body["views"], 6)
        put_kwargs = mock_table.put_item.call_args.kwargs
        self.assertEqual(put_kwargs["Item"]["expires_at"], NOW + vc.VISITOR_WINDOW_SECONDS)
        self.assertEqual(put_kwargs["ConditionExpression"],
                         "attribute_not_exists(ID) OR expires_at < :now")
        self.assertEqual(put_kwargs["ExpressionAttributeValues"], {":now": NOW})
        mock_table.update_item.assert_called_once()
        mock_table.get_item.assert_not_called()

    def test_repeat_visitor_within_window_not_counted(self, mock_table, _time):
        mock_table.put_item.side_effect = client_error("ConditionalCheckFailedException")
        mock_table.get_item.return_value = {"Item": {"ID": "nicolexanportfolio", "views": 6}}

        body = self.body(vc.lambda_handler(make_event(), None))

        self.assertEqual(body["views"], 6)
        mock_table.update_item.assert_not_called()

    def test_window_is_24_hours_by_default(self, mock_table, _time):
        self.assertEqual(vc.VISITOR_WINDOW_SECONDS, 24 * 60 * 60)

    def test_raw_ip_is_never_stored(self, mock_table, _time):
        mock_table.update_item.return_value = {"Attributes": {"views": 1}}

        vc.lambda_handler(make_event(), None)

        vid = mock_table.put_item.call_args.kwargs["Item"]["ID"]
        self.assertTrue(vid.startswith("visitor#"))
        self.assertNotIn(IP, vid)
        self.assertEqual(vid, vc.visitor_id(IP))

    def test_marker_never_overwrites_counter_item(self, mock_table, _time):
        self.assertNotEqual(vc.visitor_id(IP), vc.COUNTER_KEY["ID"])

    def test_different_ips_get_different_markers(self, mock_table, _time):
        self.assertNotEqual(vc.visitor_id("203.0.113.7"), vc.visitor_id("203.0.113.8"))

    def test_missing_source_ip_still_works(self, mock_table, _time):
        mock_table.update_item.return_value = {"Attributes": {"views": 3}}

        body = self.body(vc.lambda_handler({}, None))

        self.assertEqual(body["views"], 3)

    def test_unexpected_dynamodb_error_is_raised(self, mock_table, _time):
        mock_table.put_item.side_effect = client_error("ProvisionedThroughputExceededException")

        with self.assertRaises(ClientError):
            vc.lambda_handler(make_event(), None)
        mock_table.update_item.assert_not_called()


if __name__ == "__main__":
    unittest.main()
