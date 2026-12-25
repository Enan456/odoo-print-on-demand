from unittest.mock import patch

from odoo.addons.printkk_connector.models.printkk_api import PrintKKError
from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged

API = "odoo.addons.printkk_connector.models.printkk_api.PrintKKApi._request"
PRINTIFY_API = "odoo.addons.printify_connector.models.printify_api.PrintifyApi._request"


class FakePrintKK:
    """PrintKK's order endpoints, as far as the spec at api-docs.printkk.com/business describes them."""

    def __init__(self):
        self.calls = []
        self.orders = {}  # order ID (str) -> {"status", "remark", "payload"}
        self.next_id = 9001
        self.fail = {}  # (method, path prefix) -> exception to raise
        self.wallet_ok = True  # False: pay/wallet answers OK but the payment query says not paid
        self.shipments = {}  # order ID -> packages of /api/v1/order/shipments
        self.legacy_shipping = {}  # order ID -> orderProductShippingList of the order detail

    def add(self, remark, status="pendingPayment", payload=None):
        order_id = str(self.next_id)
        self.next_id += 1
        self.orders[order_id] = {"status": status, "remark": remark, "payload": payload}
        return order_id

    def count(self, method, path):
        return len([call for call in self.calls if call[0] == method and call[1] == path])

    def __call__(self, model, method, path, payload=None, params=None):
        self.calls.append((method, path, payload if method != "GET" else params))
        for (failing_method, prefix), error in self.fail.items():
            if method == failing_method and path.startswith(prefix):
                raise error
        if (method, path) == ("GET", "/api/v1/order/page"):
            records = [{"orderId": int(i), "remark": o["remark"], "orderStatus": o["status"]}
                       for i, o in self.orders.items()]
            return {"current": 1, "size": 50, "total": len(records), "records": records}
        if (method, path) == ("POST", "/api/v1/order"):
            return int(self.add(payload["remark"], payload=payload))
        if (method, path) == ("POST", "/api/v1/pay/wallet"):
            if self.wallet_ok:
                self.orders[payload["orderId"]]["status"] = "waitingForFulfillment"
            return None
        if (method, path) == ("GET", "/api/v1/order/shipments"):
            return [{"orderId": int(i), "shipments": self.shipments.get(i, [])} for i in params["orderIds"].split(",")]
        if method == "GET" and path.startswith("/api/v1/pay/"):
            order_id = path.rsplit("/", 1)[1]
            return {"orderId": order_id, "success": self.orders[order_id]["status"] != "pendingPayment"}
        if method == "GET" and path.startswith("/api/v1/order/"):
            order_id = path.rsplit("/", 1)[1]
            order = self.orders[order_id]
            return {
                "orderId": int(order_id), "orderStatus": order["status"], "remark": order["remark"],
                "orderPrice": 8.0, "shippingCost": 4.0, "taxationPrice": 0.5, "orderPriceTotal": 12.5,
                "orderExpireTime": "12/31/2026 00:00:00",
                "payTime": None if order["status"] in ("pendingPayment", "canceled", "closed") else "12/24/2026 10:00:00",
                "orderProductShippingList": self.legacy_shipping.get(order_id, []),
            }
        raise AssertionError("unexpected PrintKK call %s %s" % (method, path))


@tagged("post_install", "-at_install")
class TestPrintKK(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.params = cls.env["ir.config_parameter"].sudo()
        cls.params.set_param("printkk_connector.api_key", "ak-test")
        cls.params.set_param("printkk_connector.api_secret", "test-secret")
        cls.params.set_param("printkk_connector.pay_from_wallet", "0")
        cls.uuid8 = cls.params.get_param("database.uuid")[:8]
        usa = cls.env.ref("base.us")
        cls.partner = cls.env["res.partner"].create({
            "name": "Ada Lovelace", "email": "ada@example.com", "phone": "+1 217 555 0100",
            "street": "1 Main St", "city": "Springfield", "zip": "62701", "country_id": usa.id,
            "state_id": cls.env["res.country.state"].search([("code", "=", "IL"), ("country_id", "=", usa.id)]).id,
        })
        cls.shorts = cls.env["product.product"].create({
            "name": "Shorts M", "type": "consu", "list_price": 30,
            "printkk_specification_code": "DS-SHORTS-M", "printkk_design_code": "D-SHORTS",
        })
        cls.bikini = cls.env["product.product"].create({
            "name": "Bikini S", "type": "consu", "list_price": 35, "printkk_specification_code": "DS-BIKINI-S",
        })
        cls.plain = cls.env["product.product"].create({"name": "Sticker", "type": "consu", "list_price": 1})

    def setUp(self):
        super().setUp()
        self.kk = FakePrintKK()

    def _order(self, products=None, qty=2, partner=None):
        return self.env["sale.order"].create({
            "partner_id": (partner or self.partner).id,
            "order_line": [(0, 0, {"product_id": product.id, "product_uom_qty": qty})
                           for product in (products or [self.shorts])],
        })

    def _mock(self):
        return patch(API, autospec=True, side_effect=self.kk)

    def _confirm(self, order):
        with self._mock():
            order.action_confirm()

    def _cron(self):
        with self._mock():
            self.env["sale.order"]._cron_printkk_sync()

    def _remark(self, order):
        return "%s-%s" % (order.name, self.uuid8)

    def _bodies(self, order):
        return " ".join(str(body) for body in order.message_ids.mapped("body"))

    # ---------------------------------------------------------------- create

    def test_confirm_sends_order(self):
        order = self._order([self.shorts, self.plain])
        self._confirm(order)
        self.assertEqual(order.state, "sale")
        self.assertEqual(order.printkk_order_id, "9001")
        self.assertEqual(order.printkk_status, "pendingPayment")
        self.assertFalse(order.printkk_paid)
        self.assertAlmostEqual(order.printkk_total, 12.5)
        self.assertFalse(order.printkk_error)
        self.assertFalse(order.printkk_failed_step)
        # looks for an earlier order first, creates, reads the status; pay_from_wallet is 0: nothing is paid
        self.assertEqual([call[:2] for call in self.kk.calls], [
            ("GET", "/api/v1/order/page"), ("POST", "/api/v1/order"), ("GET", "/api/v1/order/9001")])
        payload = self.kk.calls[1][2]
        self.assertEqual(payload, {
            "orderProducts": [{"designSpecificationCode": "DS-SHORTS-M", "quantity": 2}],
            "shippingAddress": {
                "fullName": "Ada Lovelace", "addressLine1": "1 Main St", "city": "Springfield", "region": "IL",
                "countryCode": "US", "zipCode": "62701", "phone": "+1 217 555 0100"},
            "shippingType": ["standard", "economy", "express"],
            "remark": self._remark(order),
        })
        bodies = self._bodies(order)
        self.assertIn("Sent to PrintKK as order 9001", bodies)
        self.assertIn("USD 12.50", bodies)

    def test_payload_options(self):
        self.params.set_param("printkk_connector.shipping_priority", "economy, express, standard")
        self.params.set_param("printkk_connector.send_email", "1")
        order = self._order([self.shorts, self.bikini, self.shorts], qty=1)
        self._confirm(order)
        payload = self.kk.orders["9001"]["payload"]
        # the same design specification on two lines is one PrintKK item
        self.assertEqual(payload["orderProducts"], [
            {"designSpecificationCode": "DS-SHORTS-M", "quantity": 2},
            {"designSpecificationCode": "DS-BIKINI-S", "quantity": 1}])
        self.assertEqual(payload["shippingType"], ["economy", "express", "standard"])
        self.assertEqual(payload["shippingAddress"]["email"], "ada@example.com")

    def test_region_falls_back_to_the_city_where_odoo_has_no_state(self):
        partner = self.env["res.partner"].create({
            "name": "Niels Bohr", "street": "Blegdamsvej 17", "city": "Copenhagen", "zip": "2100",
            "country_id": self.env.ref("base.dk").id})
        order = self._order(partner=partner)
        self._confirm(order)
        address = self.kk.orders["9001"]["payload"]["shippingAddress"]
        self.assertEqual((address["countryCode"], address["region"]), ("DK", "Copenhagen"))
        self.assertNotIn("phone", address)
        self.assertNotIn("addressLine2", address)

    def test_order_without_printkk_product_is_untouched(self):
        order = self._order([self.plain])
        self._confirm(order)
        self.assertEqual(self.kk.calls, [])
        self.assertFalse(order.printkk_order_id)
        self.assertFalse(order.has_printkk_lines)

    def test_problems_a_person_must_fix_do_not_block_and_are_not_retried(self):
        nowhere = self.env["res.partner"].create({"name": "No Address"})
        order = self._order(partner=nowhere)
        self._confirm(order)
        self.assertEqual(order.state, "sale")
        self.assertEqual(self.kk.calls, [])
        self.assertIn("incomplete", order.printkk_error)
        self.assertFalse(order.printkk_failed_step)
        self._cron()
        self.assertEqual(self.kk.calls, [])
        # fixed by a person, sent with the button
        order.partner_shipping_id = self.partner
        with self._mock():
            order.action_printkk_submit()
        self.assertEqual(order.printkk_order_id, "9001")
        self.assertFalse(order.printkk_error)

        self.params.set_param("printkk_connector.shipping_priority", "economy,standard")
        other = self._order()
        self._confirm(other)
        self.assertIn("shipping_priority", other.printkk_error)
        self.assertFalse(other.printkk_order_id)

        half = self._order(qty=1.5)
        self._confirm(half)
        self.assertIn("whole quantity", half.printkk_error)

    # ----------------------------------------------------------- idempotency

    def test_order_is_created_once(self):
        order = self._order()
        self._confirm(order)
        with self._mock(), self.assertRaises(UserError):
            order.action_printkk_submit()
        with self._mock():
            order._printkk_submit()
        self._cron()
        self.assertEqual(self.kk.count("POST", "/api/v1/order"), 1)
        self.assertEqual(list(self.kk.orders), ["9001"])

    def test_lost_answer_is_linked_not_created_again(self):
        order = self._order()
        self.kk.add("some-other-order")
        # PrintKK created the order, but Odoo never learned its ID
        lost = self.kk.add(self._remark(order))
        self._confirm(order)
        self.assertEqual(order.printkk_order_id, lost)
        self.assertEqual(self.kk.count("POST", "/api/v1/order"), 0)
        self.assertIn("Found again at PrintKK as order %s" % lost, self._bodies(order))
        # the search starts before the order date, in PrintKK's date format
        params = self.kk.calls[0][2]
        self.assertEqual((params["current"], params["size"]), (1, 50))
        self.assertRegex(params["beginDate"], r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d$")

    def test_canceled_order_with_our_remark_is_not_reused(self):
        order = self._order()
        self.kk.add(self._remark(order), status="canceled")
        self._confirm(order)
        self.assertEqual(order.printkk_order_id, "9002")
        self.assertEqual(self.kk.count("POST", "/api/v1/order"), 1)

    def test_no_create_when_the_duplicate_check_cannot_run(self):
        order = self._order()
        self.kk.fail[("GET", "/api/v1/order/page")] = PrintKKError("PrintKK answered 403", status=403)
        self._confirm(order)
        self.assertEqual(self.kk.count("POST", "/api/v1/order"), 0)
        self.assertEqual(order.printkk_failed_step, "create")

    # ----------------------------------------------------------------- retry

    def test_create_failure_is_recorded_and_cron_retries(self):
        order = self._order()
        self.kk.fail[("POST", "/api/v1/order")] = PrintKKError("PrintKK answered 500", status=500)
        self._confirm(order)
        self.assertEqual(order.state, "sale")
        self.assertFalse(order.printkk_order_id)
        self.assertIn("500", order.printkk_error)
        self.assertEqual(order.printkk_failed_step, "create")
        self._cron()  # still failing: said once in the chatter, not on every run
        self.assertEqual(self._bodies(order).count("PrintKK answered 500"), 1)
        self.kk.fail.clear()
        self._cron()
        self.assertEqual(order.printkk_order_id, "9001")
        self.assertFalse(order.printkk_error)
        self.assertFalse(order.printkk_failed_step)
        self.assertEqual(len(self.kk.orders), 1)

    def test_cron_never_sends_orders_that_were_not_attempted(self):
        order = self._order([self.plain])
        self._confirm(order)
        # the product is mapped to PrintKK only after the order was confirmed
        self.plain.write({"printkk_specification_code": "DS-LATE"})
        self._cron()
        self.assertEqual(self.kk.calls, [])
        self.assertFalse(order.printkk_order_id)

    # --------------------------------------------------------------- payment

    def test_wallet_payment_when_enabled(self):
        self.params.set_param("printkk_connector.pay_from_wallet", "1")
        order = self._order()
        self._confirm(order)
        self.assertIn(("POST", "/api/v1/pay/wallet", {"orderId": "9001"}), self.kk.calls)
        self.assertTrue(order.printkk_paid)
        self.assertEqual(order.printkk_status, "waitingForFulfillment")
        self.assertFalse(order.printkk_error)
        self.assertIn("Paid PrintKK order 9001 from the wallet", self._bodies(order))
        self._cron()
        self.assertEqual(self.kk.count("POST", "/api/v1/pay/wallet"), 1)

    def test_payment_failure_retries_the_payment_only(self):
        self.params.set_param("printkk_connector.pay_from_wallet", "1")
        order = self._order()
        self.kk.fail[("POST", "/api/v1/pay/wallet")] = PrintKKError("PrintKK answered 400: balance", status=400, code=400)
        self._confirm(order)
        self.assertEqual(order.state, "sale")
        self.assertEqual(order.printkk_order_id, "9001")
        self.assertFalse(order.printkk_paid)
        self.assertEqual(order.printkk_failed_step, "pay")
        self.assertIn("balance", order.printkk_error)
        self.kk.fail.clear()
        self._cron()
        self.assertTrue(order.printkk_paid)
        self.assertFalse(order.printkk_error)
        self.assertFalse(order.printkk_failed_step)
        self.assertEqual(self.kk.count("POST", "/api/v1/order"), 1)  # the order was not created a second time
        self.assertEqual(self.kk.count("POST", "/api/v1/pay/wallet"), 2)

    def test_payment_that_printkk_does_not_confirm(self):
        self.params.set_param("printkk_connector.pay_from_wallet", "1")
        order = self._order()
        self.kk.wallet_ok = False  # pay/wallet answers success, the payment query says not paid
        self._confirm(order)
        self.assertFalse(order.printkk_paid)
        self.assertEqual(order.printkk_failed_step, "pay")
        self.assertIn("did not confirm", order.printkk_error)
        self.kk.wallet_ok = True
        self._cron()
        self.assertTrue(order.printkk_paid)

    def test_payment_that_went_through_unnoticed_is_not_repeated(self):
        self.params.set_param("printkk_connector.pay_from_wallet", "1")
        order = self._order()
        self.kk.fail[("GET", "/api/v1/pay/")] = PrintKKError("PrintKK could not be reached (ReadTimeout).")
        self._confirm(order)  # paid at PrintKK, but the confirmation never arrived
        self.assertEqual(order.printkk_failed_step, "pay")
        self.kk.fail.clear()
        self._cron()
        self.assertTrue(order.printkk_paid)
        self.assertFalse(order.printkk_error)
        self.assertEqual(self.kk.count("POST", "/api/v1/pay/wallet"), 1)

    def test_expired_unpaid_order_stops_retrying_and_can_be_sent_again(self):
        self.params.set_param("printkk_connector.pay_from_wallet", "1")
        order = self._order()
        self.kk.fail[("POST", "/api/v1/pay/wallet")] = PrintKKError("PrintKK answered 400: balance", status=400)
        self._confirm(order)
        self.kk.orders["9001"]["status"] = "canceled"  # PrintKK expired the unpaid order
        self.kk.fail.clear()
        self._cron()
        self.assertEqual(order.printkk_status, "canceled")
        self.assertIn("can not be paid", order.printkk_error)
        self.assertFalse(order.printkk_failed_step)
        calls = len(self.kk.calls)
        self._cron()
        self.assertEqual(len(self.kk.calls), calls)  # canceled is final and nothing is retried
        with self._mock():
            order.action_printkk_submit()
        self.assertEqual(order.printkk_order_id, "9002")
        self.assertTrue(order.printkk_paid)
        self.assertEqual(order.printkk_status, "waitingForFulfillment")

    def test_pay_button_and_dashboard_payment(self):
        order = self._order()
        self._confirm(order)  # pay_from_wallet is 0
        self._cron()
        self.assertEqual(self.kk.count("POST", "/api/v1/pay/wallet"), 0)
        with self._mock():
            order.action_printkk_pay()
        self.assertTrue(order.printkk_paid)
        # paid by a person in the PrintKK dashboard: the poll notices
        other = self._order()
        self._confirm(other)
        self.kk.orders[other.printkk_order_id]["status"] = "beingFulfilled"
        self._cron()
        self.assertTrue(other.printkk_paid)
        self.assertEqual(self.kk.count("POST", "/api/v1/pay/wallet"), 1)

    # -------------------------------------------------------------- tracking

    def test_poll_copies_tracking_to_the_order_and_the_delivery(self):
        order = self._order()
        self._confirm(order)
        self.kk.orders["9001"]["status"] = "partiallyShipped"
        self.kk.shipments["9001"] = [
            {"packageId": 1, "shipmentStatus": "shipped", "carrierCode": "usps", "carrierName": "USPS",
             "trackingNumber": "9400TRACK"},
            {"packageId": 2, "shipmentStatus": "pendingShipment", "carrierName": "USPS", "trackingNumber": None}]
        self.kk.calls.clear()
        self._cron()
        # one shipments call for all open orders, one detail call per order
        self.assertEqual(self.kk.calls, [
            ("GET", "/api/v1/order/shipments", {"orderIds": "9001"}), ("GET", "/api/v1/order/9001", None)])
        self.assertEqual(order.printkk_status, "partiallyShipped")
        self.assertTrue(order.printkk_paid)
        self.assertEqual(order.printkk_carrier, "USPS")
        self.assertEqual(order.printkk_tracking_number, "9400TRACK")
        self.assertTrue(order.picking_ids)
        self.assertEqual(order.picking_ids.mapped("carrier_tracking_ref"), ["9400TRACK"])
        self.assertIn("PrintKK shipped this order: USPS 9400TRACK", self._bodies(order))
        # the second package ships with another carrier
        self.kk.orders["9001"]["status"] = "completed"
        self.kk.shipments["9001"][1].update(shipmentStatus="shipped", carrierName="UPS", trackingNumber="1ZTRACK")
        self._cron()
        self.assertEqual(order.printkk_status, "completed")
        self.assertEqual(order.printkk_carrier, "USPS, UPS")
        self.assertEqual(order.printkk_tracking_number, "9400TRACK, 1ZTRACK")
        self.assertEqual(order.picking_ids.mapped("carrier_tracking_ref"), ["9400TRACK, 1ZTRACK"])
        # completed is final: the next run does not ask PrintKK again
        self.kk.calls.clear()
        self._cron()
        self.assertEqual(self.kk.calls, [])

    def test_poll_batches_the_shipments_call(self):
        first, second = self._order(), self._order()
        self._confirm(first)
        self._confirm(second)
        self.kk.calls.clear()
        self._cron()
        shipment_calls = [call for call in self.kk.calls if call[1] == "/api/v1/order/shipments"]
        self.assertEqual(len(shipment_calls), 1)
        self.assertEqual(set(shipment_calls[0][2]["orderIds"].split(",")), {"9001", "9002"})

    def test_tracking_from_the_order_itself_when_shipments_cannot_be_read(self):
        order = self._order()
        self._confirm(order)
        self.kk.orders["9001"]["status"] = "shipped"
        self.kk.legacy_shipping["9001"] = [{"carrierName": "DHL", "shippingOrderId": "JD0001", "shippingType": "standard"}]
        self.kk.fail[("GET", "/api/v1/order/shipments")] = PrintKKError("PrintKK answered 403", status=403)
        self._cron()
        self.assertEqual((order.printkk_carrier, order.printkk_tracking_number), ("DHL", "JD0001"))
        self.assertFalse(order.printkk_error)

    def test_poll_failure_is_recorded_and_clears_itself(self):
        order = self._order()
        self._confirm(order)
        self.kk.fail[("GET", "/api/v1/order/9001")] = PrintKKError("PrintKK could not be reached (ConnectTimeout).")
        self._cron()
        self.assertEqual(order.printkk_failed_step, "refresh")
        self.assertIn("could not be reached", order.printkk_error)
        self.kk.fail.clear()
        self._cron()
        self.assertFalse(order.printkk_error)
        self.assertFalse(order.printkk_failed_step)
        self.assertEqual(self.kk.count("POST", "/api/v1/order"), 1)

    def test_refresh_button_reads_shipments_itself(self):
        order = self._order()
        self._confirm(order)
        self.kk.orders["9001"]["status"] = "shipped"
        self.kk.shipments["9001"] = [{"carrierName": "USPS", "trackingNumber": "9400TRACK"}]
        with self._mock():
            order.action_printkk_refresh()
        self.assertEqual(order.printkk_tracking_number, "9400TRACK")

    # ------------------------------------------------------- with Printify

    def _printify(self, calls, error=None, shipments=None, status="pending"):
        def fake(model, method, path, payload=None, params=None):
            calls.append((method, path, payload))
            if error:
                raise error
            if method == "POST" and path.endswith("orders.json"):
                return {"id": "pfy1"}
            if method == "GET" and path.endswith("orders.json"):
                return {"data": [], "last_page": 1}
            if method == "GET":
                return {"id": "pfy1", "status": status, "shipments": shipments or []}
            return {}
        return patch(PRINTIFY_API, autospec=True, side_effect=fake)

    def _mixed_order(self):
        if "printify_variant_id" not in self.env["product.product"]._fields:
            self.skipTest("printify_connector is not installed in this database")
        self.params.set_param("printify_connector.api_token", "test-token")
        self.params.set_param("printify_connector.shop_id", "111")
        self.params.set_param("printify_connector.send_to_production", "0")
        fleece = self.env["product.product"].create({
            "name": "Fleece L", "type": "consu", "list_price": 60,
            "printify_product_id": "prod123", "printify_variant_id": 202379})
        return self._order([fleece, self.shorts, self.plain], qty=1)

    def test_mixed_order_each_supplier_gets_its_own_lines(self):
        order, printify_calls = self._mixed_order(), []
        with self._mock(), self._printify(printify_calls):
            order.action_confirm()
        self.assertEqual(order.state, "sale")
        self.assertEqual(order.printify_order_id, "pfy1")
        self.assertEqual(order.printkk_order_id, "9001")
        self.assertEqual(printify_calls[0][2]["line_items"], [{"product_id": "prod123", "variant_id": 202379, "quantity": 1}])
        self.assertEqual(self.kk.orders["9001"]["payload"]["orderProducts"],
                         [{"designSpecificationCode": "DS-SHORTS-M", "quantity": 1}])
        self.assertFalse(order.printify_error)
        self.assertFalse(order.printkk_error)
        # both suppliers ship: both numbers are on the order, and the delivery keeps the first and gains the second
        self.kk.orders["9001"]["status"] = "shipped"
        self.kk.shipments["9001"] = [{"carrierName": "USPS", "trackingNumber": "KK123"}]
        shipped = [{"carrier": "ups", "number": "PFY999", "url": "https://track.example/PFY999"}]
        with self._mock(), self._printify(printify_calls, shipments=shipped, status="fulfilled"):
            self.env["sale.order"]._cron_printify_sync()
            self.env["sale.order"]._cron_printkk_sync()
        self.assertEqual(order.printify_tracking_number, "PFY999")
        self.assertEqual(order.printkk_tracking_number, "KK123")
        self.assertEqual(order.picking_ids.mapped("carrier_tracking_ref"), ["PFY999, KK123"])

    def test_mixed_order_printify_failure_does_not_block_printkk(self):
        order, printify_calls = self._mixed_order(), []
        from odoo.addons.printify_connector.models.printify_api import PrintifyError
        with self._mock(), self._printify(printify_calls, error=PrintifyError("Printify answered 500", status=500)):
            order.action_confirm()
        self.assertEqual(order.state, "sale")
        self.assertFalse(order.printify_order_id)
        self.assertIn("500", order.printify_error)
        self.assertEqual(order.printkk_order_id, "9001")
        self.assertFalse(order.printkk_error)
        # each scheduled action retries only its own supplier
        with self._mock(), self._printify(printify_calls):
            self.env["sale.order"]._cron_printkk_sync()
            self.assertFalse(order.printify_order_id)
            self.env["sale.order"]._cron_printify_sync()
        self.assertEqual(order.printify_order_id, "pfy1")
        self.assertEqual(self.kk.count("POST", "/api/v1/order"), 1)

    def test_mixed_order_printkk_failure_does_not_block_printify(self):
        order, printify_calls = self._mixed_order(), []
        self.kk.fail[("POST", "/api/v1/order")] = PrintKKError("PrintKK answered 500", status=500)
        with self._mock(), self._printify(printify_calls):
            order.action_confirm()
        self.assertEqual(order.state, "sale")
        self.assertEqual(order.printify_order_id, "pfy1")
        self.assertFalse(order.printify_error)
        self.assertFalse(order.printkk_order_id)
        self.assertEqual(order.printkk_failed_step, "create")
        self.kk.fail.clear()
        posts = len([call for call in printify_calls if call[0] == "POST"])
        with self._mock(), self._printify(printify_calls):
            self.env["sale.order"]._cron_printify_sync()
            self.env["sale.order"]._cron_printkk_sync()
        self.assertEqual(order.printkk_order_id, "9001")
        self.assertEqual(len([call for call in printify_calls if call[0] == "POST"]), posts)  # Printify not sent twice
