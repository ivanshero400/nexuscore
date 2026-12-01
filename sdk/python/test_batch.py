import io
import json
import unittest
from unittest.mock import patch

from nexuscore import NexusClient, NexusError


class BatchTransportTests(unittest.TestCase):
    def setUp(self):
        self.client = NexusClient("http://127.0.0.1", "project", "writer-example")
        self.operations = [{"method": "POST", "resource": "books", "body": {"title": "Atlas"}}]

    def test_optional_header_preserves_request(self):
        with patch.object(self.client._opener, "open", side_effect=lambda *a, **kw: io.BytesIO(b"[]")) as send:
            self.client.batch(self.operations)
            self.client.batch(self.operations, idempotency_key="orders:7/line=2")
            for call, key in zip(send.call_args_list, [None, "orders:7/line=2"]):
                request = call.args[0]
                self.assertEqual(request.full_url, "http://127.0.0.1/v1/projects/project/batch")
                self.assertEqual(request.method, "POST")
                self.assertEqual(request.get_header("Idempotency-key"), key)
                self.assertEqual(json.loads(request.data), {"operations": self.operations})
            self.assertEqual(send.call_count, 2)
            for invalid in ["", "x" * 129, "new\nline", "contains space", "é"]:
                with self.assertRaises(ValueError):
                    self.client.batch(self.operations, idempotency_key=invalid)
            self.assertEqual(send.call_count, 2)

    def test_receipt_at_limit_with_encoder_newline(self):
        receipt = b'["' + b"x" * ((8 << 20) - 4) + b'"]\n'
        with patch.object(self.client._opener, "open", return_value=io.BytesIO(receipt)):
            self.assertEqual(len(self.client.batch(self.operations, idempotency_key="k")[0]), (8 << 20) - 4)
        with patch.object(self.client._opener, "open", return_value=io.BytesIO(receipt + b" ")):
            with self.assertRaises(NexusError) as raised:
                self.client.batch(self.operations, idempotency_key="k")
        self.assertEqual(raised.exception.details["code"], "response_too_large")


if __name__ == "__main__":
    unittest.main()
