import hashlib
import hmac
from unittest.mock import patch

from odoo.addons.printkk_connector.models import printkk_api
from odoo.addons.printkk_connector.models.printkk_api import PrintKKError, sign, sign_string
from odoo.tests import TransactionCase, tagged

REQUEST = "odoo.addons.printkk_connector.models.printkk_api.requests.request"
SLEEP = "odoo.addons.printkk_connector.models.printkk_api.time.sleep"
SECRET = "test-secret"


def docs_serialize_value(value):
    """Copied from api-docs.printkk.com, Signature, Python: the reference the client is checked against."""
    if isinstance(value, list):
        return "[" + ", ".join(docs_serialize_value(item) for item in value) + "]"
    if isinstance(value, dict):
        pairs = (f"{key}={docs_serialize_value(item)}" for key, item in value.items())
        return "{" + ", ".join(pairs) + "}"
    if isinstance(value, bool):
        return str(value).lower()
    return str(value)


def docs_generate_signature(secret_key, method, path, params):
    normalized = {
        key: docs_serialize_value(value)
        for key, value in params.items()
        if key not in ("signature", "file")
        and value not in (None, "", "null")
    }
    param_string = "&".join(
        f"{key}={normalized[key]}" for key in sorted(normalized)
    )
    sign_string = f"{method.upper()}\n{path}\n{param_string}"
    return hmac.new(
        secret_key.encode("utf-8"),
        sign_string.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


class FakeResponse:
    def __init__(self, status=200, body=None, headers=None, text=None):
        self.status_code = status
        self._body = body
        self.headers = headers or {}
        self.text = text if text is not None else str(body)
        self.content = b"x" if (body is not None or text) else b""

    def json(self):
        if self._body is None:
            raise ValueError("no JSON")
        return self._body


def ok(data=None):
    return FakeResponse(200, {"code": 200, "success": True, "msg": "ok", "data": data})


@tagged("post_install", "-at_install")
class TestPrintKKApi(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        params = cls.env["ir.config_parameter"].sudo()
        params.set_param("printkk_connector.api_key", "ak-test")
        params.set_param("printkk_connector.api_secret", SECRET)
        cls.api = cls.env["printkk.connector.api"]

    def setUp(self):
        super().setUp()
        printkk_api._CALLS.clear()

    # ------------------------------------------------------------ signature

    def test_string_to_sign_matches_the_documented_examples(self):
        # api-docs.printkk.com, Authentication: the two worked examples
        self.assertEqual(
            sign_string("GET", "/api/v1/general/ping", {"timestamp": "1750233945814", "recvWindow": "5000"}),
            "GET\n/api/v1/general/ping\nrecvWindow=5000&timestamp=1750233945814")
        self.assertEqual(
            sign_string("post", "/api/v1/image/folder", {"name": "zvbso", "timestamp": "1750234675765", "recvWindow": "5000"}),
            "POST\n/api/v1/image/folder\nname=zvbso&recvWindow=5000&timestamp=1750234675765")

    def test_normalization_rules(self):
        # Signature, Parameter Normalization: rules 1 to 5
        text = sign_string("POST", "/api/v1/x", {
            "signature": "old", "file": b"bytes", "none": None, "empty": "", "null": "null",
            "number": 5, "yes": True, "no": False,
            "shippingType": ["economy", "standard", "express"],
            "address": {"city": "Los Angeles", "zipCode": 90001},
        })
        self.assertEqual(
            text,
            "POST\n/api/v1/x\naddress={city=Los Angeles, zipCode=90001}&no=false&number=5"
            "&shippingType=[economy, standard, express]&yes=true")
        self.assertEqual(sign_string("GET", "/api/v1/x", {}), "GET\n/api/v1/x")

    def test_fixed_vectors(self):
        # The documentation prints signatures but not the secret behind them, so these two were computed
        # outside this code with `printf ... | openssl dgst -sha256 -hmac test-secret`.
        self.assertEqual(
            sign(SECRET, "GET", "/api/v1/general/ping", {"timestamp": "1750233945814", "recvWindow": "5000"}),
            "ab6f81f4b0320ac60ac3a5a89ca4a5510c2c3b81a270f2ef5892637bfa0668a1")
        order = {
            "orderProducts": [{"designSpecificationCode": "DS-1", "quantity": 2}],
            "shippingAddress": {"fullName": "Ada Lovelace", "city": "Los Angeles", "zipCode": "90001"},
            "shippingType": ["economy", "standard", "express"],
            "remark": "S00001-abcd1234",
            "timestamp": "1750234675765", "recvWindow": "5000",
        }
        self.assertEqual(
            sign(SECRET, "POST", "/api/v1/order", order),
            "7cf56621de1dc536e7f4269ba7336eb85b738703667e13408127fc6627cfddc0")
        self.assertEqual(sign(SECRET, "POST", "/api/v1/order", order),
                         docs_generate_signature(SECRET, "POST", "/api/v1/order", order))

    # -------------------------------------------------------------- request

    def test_get_puts_signature_in_the_query(self):
        with patch(REQUEST, return_value=ok("pong")) as request:
            self.assertEqual(self.api._request("GET", "/api/v1/order/shipments", params={"orderIds": "1,2"}), "pong")
        (method, url), kwargs = request.call_args
        self.assertEqual((method, url), ("GET", "https://api.printkk.com/api/v1/order/shipments"))
        self.assertEqual(kwargs["headers"]["Api-Key"], "ak-test")
        self.assertNotIn("json", kwargs)
        query = dict(kwargs["params"])
        signature = query.pop("signature")
        self.assertEqual(set(query), {"orderIds", "timestamp", "recvWindow"})
        self.assertEqual(query["recvWindow"], "5000")
        self.assertTrue(query["timestamp"].isdigit() and len(query["timestamp"]) == 13)
        self.assertEqual(signature, docs_generate_signature(SECRET, "GET", "/api/v1/order/shipments", query))
        self.assertNotIn(SECRET, repr(request.call_args))

    def test_post_puts_signature_in_the_json_body(self):
        payload = {
            "orderProducts": [{"designSpecificationCode": "DS-1", "quantity": 2}],
            "shippingAddress": {"fullName": "Ada Lovelace", "addressLine2": "", "city": "Springfield", "phone": None},
            "shippingType": ["standard", "economy", "express"],
            "remark": "",
        }
        with patch(REQUEST, return_value=ok(9001)) as request:
            self.assertEqual(self.api._request("POST", "/api/v1/order", payload), 9001)
        (method, url), kwargs = request.call_args
        self.assertEqual((method, url), ("POST", "https://api.printkk.com/api/v1/order"))
        self.assertNotIn("params", kwargs)
        body = dict(kwargs["json"])
        signature = body.pop("signature")
        # empty members are sent nowhere: not in the body and so not in the signature
        self.assertEqual(body["shippingAddress"], {"fullName": "Ada Lovelace", "city": "Springfield"})
        self.assertNotIn("remark", body)
        self.assertEqual(signature, docs_generate_signature(SECRET, "POST", "/api/v1/order", body))
        self.assertEqual(len(signature), 64)
        self.assertNotIn(SECRET, repr(request.call_args))

    def test_base_url_and_recv_window_parameters(self):
        params = self.env["ir.config_parameter"].sudo()
        params.set_param("printkk_connector.base_url", "https://kk.example/")
        params.set_param("printkk_connector.recv_window", "999999")
        with patch(REQUEST, return_value=ok()) as request:
            self.api._request("GET", "/api/v1/general/ping")
        (_method, url), kwargs = request.call_args
        self.assertEqual(url, "https://kk.example/api/v1/general/ping")
        self.assertEqual(kwargs["params"]["recvWindow"], "60000")  # PrintKK's maximum

    def test_not_configured(self):
        self.env["ir.config_parameter"].sudo().set_param("printkk_connector.api_secret", "")
        with patch(REQUEST) as request, self.assertRaises(PrintKKError):
            self.api._request("GET", "/api/v1/general/ping")
        request.assert_not_called()

    # --------------------------------------------------------------- errors

    def test_http_error_carries_status_code_and_message(self):
        answer = FakeResponse(401, {"code": 401, "success": False, "msg": "signature mismatch"})
        with patch(REQUEST, return_value=answer), self.assertRaises(PrintKKError) as caught:
            self.api._request("GET", "/api/v1/general/ping")
        self.assertEqual((caught.exception.status, caught.exception.code), (401, 401))
        self.assertIn("signature mismatch", str(caught.exception))

    def test_business_error_with_http_200(self):
        answer = FakeResponse(200, {"code": 400, "success": False, "msg": "Insufficient balance"})
        with patch(REQUEST, return_value=answer), self.assertRaises(PrintKKError) as caught:
            self.api._request("POST", "/api/v1/pay/wallet", {"orderId": "9001"})
        self.assertEqual((caught.exception.status, caught.exception.code), (200, 400))
        self.assertIn("Insufficient balance", str(caught.exception))

    def test_answer_that_is_not_json(self):
        with patch(REQUEST, return_value=FakeResponse(502, None, text="<html>bad gateway</html>")), \
                self.assertRaises(PrintKKError) as caught:
            self.api._request("GET", "/api/v1/general/ping")
        self.assertEqual(caught.exception.status, 502)

    def test_transport_error_does_not_leak_the_request(self):
        import requests
        boom = requests.ConnectionError("https://api.printkk.com/?signature=abc Api-Key ak-test")
        with patch(REQUEST, side_effect=boom), self.assertRaises(PrintKKError) as caught:
            self.api._request("GET", "/api/v1/general/ping")
        self.assertEqual(caught.exception.status, 0)
        self.assertNotIn("ak-test", str(caught.exception))
        self.assertNotIn("signature", str(caught.exception))

    # ----------------------------------------------------------- rate limit

    def test_429_fails_at_once_for_a_person(self):
        limited = FakeResponse(429, {"code": 429, "success": False, "msg": "Too Many Requests"})
        with patch(REQUEST, return_value=limited) as request, patch(SLEEP) as sleep, \
                self.assertRaises(PrintKKError) as caught:
            self.api._request("GET", "/api/v1/order/9001")
        self.assertEqual(caught.exception.status, 429)
        self.assertEqual(request.call_count, 1)
        sleep.assert_not_called()

    def test_429_is_waited_out_once_by_the_scheduled_action(self):
        limited = FakeResponse(429, {"code": 429, "success": False, "msg": "Too Many Requests"}, {"Retry-After": "7"})
        with patch(REQUEST, side_effect=[limited, ok({"orderId": 9001})]) as request, patch(SLEEP) as sleep:
            data = self.api.with_context(printkk_wait=True)._request("GET", "/api/v1/order/9001")
        self.assertEqual(data, {"orderId": 9001})
        self.assertEqual(request.call_count, 2)
        sleep.assert_called_once_with(7)
        with patch(REQUEST, return_value=limited) as request, patch(SLEEP), self.assertRaises(PrintKKError):
            self.api.with_context(printkk_wait=True)._request("GET", "/api/v1/order/9001")
        self.assertEqual(request.call_count, 2)  # one retry, not a loop

    def test_own_limit_is_per_endpoint(self):
        self.env["ir.config_parameter"].sudo().set_param("printkk_connector.rate_limit", "2")
        with patch(REQUEST, return_value=ok()) as request, patch(SLEEP) as sleep:
            self.api._request("GET", "/api/v1/order/9001")
            self.api._request("GET", "/api/v1/order/9002")  # same endpoint, another order
            with self.assertRaises(PrintKKError) as caught:
                self.api._request("GET", "/api/v1/order/9003")
            self.assertEqual(caught.exception.status, 429)
            self.assertEqual(request.call_count, 2)  # the third call never left
            self.api._request("GET", "/api/v1/order/page")  # another endpoint has its own budget
            self.assertEqual(request.call_count, 3)
            sleep.assert_not_called()
            # the scheduled action waits for the slot instead
            sleep.side_effect = lambda seconds: printkk_api._CALLS.clear()
            self.api.with_context(printkk_wait=True)._request("GET", "/api/v1/order/9003")
            self.assertEqual(sleep.call_count, 1)
            self.assertEqual(request.call_count, 4)
