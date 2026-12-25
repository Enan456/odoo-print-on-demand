from unittest.mock import patch

from odoo.addons.printify_connector.models.printify_api import PrintifyError
from odoo.tests import TransactionCase, tagged

API = "odoo.addons.printify_connector.models.printify_api.PrintifyApi._request"


@tagged("post_install", "-at_install")
class TestPrintify(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        params = cls.env["ir.config_parameter"].sudo()
        params.set_param("printify_connector.api_token", "test-token")
        params.set_param("printify_connector.shop_id", "111")
        params.set_param("printify_connector.send_to_production", "0")
        cls.uuid8 = params.get_param("database.uuid")[:8]
        usa = cls.env.ref("base.us")
        cls.partner = cls.env["res.partner"].create({
            "name": "Ada Lovelace", "email": "ada@example.com", "street": "1 Main St", "city": "Springfield",
            "zip": "62701", "country_id": usa.id, "state_id": cls.env["res.country.state"].search([("code", "=", "IL"), ("country_id", "=", usa.id)]).id,
        })
        cls.fleece = cls.env["product.product"].create({
            "name": "Fleece L", "type": "consu", "list_price": 60,
            "printify_product_id": "prod123", "printify_variant_id": 20001,
        })
        cls.plain = cls.env["product.product"].create({"name": "Sticker", "type": "consu", "list_price": 1})

    def _order(self, product=None, qty=2, partner=None):
        return self.env["sale.order"].create({
            "partner_id": (partner or self.partner).id,
            "order_line": [(0, 0, {"product_id": (product or self.fleece).id, "product_uom_qty": qty})],
        })

    def _fake(self, calls, status="pending", shipments=None, create_error=None, listing=None):
        def fake(model, method, path, payload=None, params=None):
            calls.append((method, path, payload))
            if method == "POST" and path.endswith("orders.json"):
                if create_error:
                    raise create_error
                return {"id": "pfy1"}
            if method == "GET" and path.endswith("orders.json"):
                return listing or {"data": [], "last_page": 1}
            if method == "GET":
                return {"id": "pfy1", "status": status, "shipments": shipments or []}
            return {}
        return fake

    def test_confirm_sends_order(self):
        order, calls = self._order(), []
        with patch(API, autospec=True, side_effect=self._fake(calls)):
            order.action_confirm()
        self.assertEqual(order.state, "sale")
        self.assertEqual(order.printify_order_id, "pfy1")
        self.assertEqual(order.printify_status, "pending")
        self.assertFalse(order.printify_error)
        method, path, payload = calls[0]
        self.assertEqual((method, path), ("POST", "shops/111/orders.json"))
        self.assertEqual(payload["external_id"], "%s-%s" % (order.name, self.uuid8))
        self.assertEqual(payload["line_items"], [{"product_id": "prod123", "variant_id": 20001, "quantity": 2}])
        self.assertEqual(payload["address_to"]["first_name"], "Ada")
        self.assertEqual(payload["address_to"]["last_name"], "Lovelace")
        self.assertEqual(payload["address_to"]["country"], "US")
        self.assertEqual(payload["address_to"]["region"], "IL")
        self.assertEqual(payload["shipping_method"], 1)
        self.assertFalse(any("send_to_production" in call[1] for call in calls))

    def test_send_to_production_when_enabled(self):
        self.env["ir.config_parameter"].sudo().set_param("printify_connector.send_to_production", "1")
        order, calls = self._order(), []
        with patch(API, autospec=True, side_effect=self._fake(calls)):
            order.action_confirm()
        self.assertIn(("POST", "shops/111/orders/pfy1/send_to_production.json", None), calls)

    def test_order_without_printify_product_is_untouched(self):
        order, calls = self._order(product=self.plain), []
        with patch(API, autospec=True, side_effect=self._fake(calls)):
            order.action_confirm()
        self.assertEqual(calls, [])
        self.assertFalse(order.printify_order_id)
        self.assertFalse(order.has_printify_lines)

    def test_incomplete_address_does_not_block_confirmation(self):
        partner = self.env["res.partner"].create({"name": "No Address"})
        order, calls = self._order(partner=partner), []
        with patch(API, autospec=True, side_effect=self._fake(calls)):
            order.action_confirm()
        self.assertEqual(order.state, "sale")
        self.assertEqual(calls, [])
        self.assertFalse(order.printify_order_id)
        self.assertIn("incomplete", order.printify_error)

    def test_failure_is_recorded_and_cron_retries(self):
        order, calls = self._order(), []
        failure = PrintifyError("Printify answered 500", status=500)
        with patch(API, autospec=True, side_effect=self._fake(calls, create_error=failure)):
            order.action_confirm()
        self.assertEqual(order.state, "sale")
        self.assertFalse(order.printify_order_id)
        self.assertIn("500", order.printify_error)
        with patch(API, autospec=True, side_effect=self._fake(calls)):
            self.env["sale.order"]._cron_printify_sync()
        self.assertEqual(order.printify_order_id, "pfy1")
        self.assertFalse(order.printify_error)

    def test_cron_never_sends_orders_that_were_not_attempted(self):
        order = self._order(product=self.plain)
        order.action_confirm()
        # the product is mapped to Printify only after the order was confirmed
        self.plain.write({"printify_product_id": "prod9", "printify_variant_id": 9})
        calls = []
        with patch(API, autospec=True, side_effect=self._fake(calls)):
            self.env["sale.order"]._cron_printify_sync()
        self.assertEqual(calls, [])
        self.assertFalse(order.printify_order_id)

    def test_duplicate_is_linked_to_the_existing_order(self):
        order, calls = self._order(), []
        existing = {"id": "pfy-old", "metadata": {"shop_order_id": "%s-%s" % (order.name, self.uuid8)}}
        fake = self._fake(calls, create_error=PrintifyError("exists", status=409),
                          listing={"data": [{"id": "other", "metadata": {}}, existing], "last_page": 1})
        with patch(API, autospec=True, side_effect=fake):
            order.action_confirm()
        self.assertEqual(order.printify_order_id, "pfy-old")

    def test_refresh_copies_tracking_to_the_delivery(self):
        order, calls = self._order(), []
        with patch(API, autospec=True, side_effect=self._fake(calls)):
            order.action_confirm()
        shipment = {"carrier": "usps", "number": "9400TRACK", "url": "https://track.example/9400TRACK"}
        with patch(API, autospec=True, side_effect=self._fake(calls, status="fulfilled", shipments=[shipment])):
            self.env["sale.order"]._cron_printify_sync()
        self.assertEqual(order.printify_status, "fulfilled")
        self.assertEqual(order.printify_tracking_number, "9400TRACK")
        self.assertEqual(order.printify_tracking_url, "https://track.example/9400TRACK")
        self.assertTrue(order.picking_ids)
        self.assertEqual(order.picking_ids.mapped("carrier_tracking_ref"), ["9400TRACK"])
        # fulfilled is final: the next run does not ask Printify again
        calls.clear()
        with patch(API, autospec=True, side_effect=self._fake(calls)):
            self.env["sale.order"]._cron_printify_sync()
        self.assertEqual(calls, [])
