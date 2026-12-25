import logging
from datetime import timedelta
from urllib.parse import quote

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError

from .printkk_api import PrintKKError

_logger = logging.getLogger(__name__)

# PrintKK order statuses: pendingPayment -> waitingForFulfillment -> beingFulfilled -> partiallyShipped -> shipped
# -> completed, or pendingPayment -> canceled -> closed
UNPAID_STATUS = "pendingPayment"
DEAD_STATUSES = ("canceled", "closed")
FINAL_STATUSES = ("completed",) + DEAD_STATUSES  # nothing changes any more
PAID_STATUSES = ("waitingForFulfillment", "beingFulfilled", "partiallyShipped", "shipped", "completed")
SHIPPING_PRIORITY = "standard,economy,express"
SHIPPING_TYPES = {"standard", "economy", "express"}
PAGE_SIZE = 50  # the most /api/v1/order/page returns, and the batch size for /api/v1/order/shipments
LOOKUP_PAGES = 5  # pages searched for an order that already carries our remark
LOOKUP_DAYS = 2  # how far before the Odoo order date the search starts; also covers PrintKK's own time zone


class PrintKKStop(UserError):
    """A problem that repeating the call cannot solve: it is recorded, but the scheduled action leaves it alone."""


class SaleOrder(models.Model):
    _inherit = "sale.order"

    printkk_order_id = fields.Char("PrintKK order", copy=False, readonly=True, tracking=True)
    printkk_status = fields.Char("PrintKK status", copy=False, readonly=True, tracking=True)
    printkk_paid = fields.Boolean("Paid at PrintKK", copy=False, readonly=True, tracking=True)
    printkk_total = fields.Float(
        "PrintKK total (USD)", copy=False, readonly=True, digits=(16, 2), groups="base.group_user",
        help="What PrintKK charges for this order: products, shipping and tax (orderPriceTotal).")
    printkk_carrier = fields.Char("PrintKK carrier", copy=False, readonly=True)
    printkk_tracking_number = fields.Char("PrintKK tracking number", copy=False, readonly=True, tracking=True)
    printkk_synced_at = fields.Datetime("PrintKK last checked", copy=False, readonly=True)
    printkk_error = fields.Text("PrintKK problem", copy=False, readonly=True, groups="base.group_user")
    printkk_failed_step = fields.Selection(
        [("create", "Creating the order"), ("pay", "Paying from the wallet"), ("refresh", "Reading the status")],
        "PrintKK failed step", copy=False, readonly=True,
        help="The step the scheduled action repeats. Empty with a problem shown: a person has to act.")
    has_printkk_lines = fields.Boolean(compute="_compute_has_printkk_lines")

    @api.depends("order_line.product_id.printkk_specification_code")
    def _compute_has_printkk_lines(self):
        for order in self:
            order.has_printkk_lines = bool(order._printkk_lines())

    def _printkk_lines(self):
        self.ensure_one()
        return self.order_line.filtered(
            lambda l: not l.display_type and l.product_id.printkk_specification_code and l.product_uom_qty > 0)

    # ------------------------------------------------------------------ submit

    def action_confirm(self):
        res = super().action_confirm()
        for order in self:
            if order.state == "sale" and not order.printkk_order_id and order._printkk_lines():
                order._printkk_submit()
        return res

    def action_printkk_submit(self):
        for order in self:
            if order.state != "sale" or not order._printkk_lines():
                raise UserError("%s is not a confirmed order with PrintKK products." % order.name)
            if order.printkk_order_id:
                if order.printkk_status not in DEAD_STATUSES:
                    raise UserError("%s was already sent to PrintKK (%s)." % (order.name, order.printkk_order_id))
                order.message_post(body="PrintKK order %s is %s; placing the order again." % (
                    order.printkk_order_id, order.printkk_status))
                order.write({
                    "printkk_order_id": False, "printkk_status": False, "printkk_paid": False, "printkk_total": 0,
                    "printkk_carrier": False, "printkk_tracking_number": False})
            order._printkk_submit()
        return True

    def action_printkk_pay(self):
        """The button: pays also while printkk_connector.pay_from_wallet is 0, and shows a failure to the person."""
        if not self.env.user.has_group("sales_team.group_sale_salesman"):
            raise AccessError("Only sales users can pay a PrintKK order.")
        for order in self.filtered("printkk_order_id"):
            order._printkk_pay()
        return True

    def _printkk_external_id(self):
        """Unique per database, so a test or restored copy can never be taken for this one in the same account."""
        self.ensure_one()
        uuid = self.env["ir.config_parameter"].sudo().get_param("database.uuid") or ""
        return "%s-%s" % (self.name, uuid[:8])

    def _printkk_address(self):
        self.ensure_one()
        api_model = self.env["printkk.connector.api"]
        partner = self.partner_shipping_id
        address = {
            "fullName": partner.name or partner.commercial_partner_id.name or "",
            "addressLine1": partner.street or "",
            "addressLine2": partner.street2 or "",
            "city": partner.city or "",
            # required by PrintKK for every country; where Odoo has no state the city stands in
            "region": partner.state_id.code or partner.state_id.name or partner.city or "",
            "countryCode": partner.country_id.code or "",
            "zipCode": partner.zip or "",
            "phone": partner.phone or partner.mobile or "",
            "email": "",
        }
        if api_model._param("send_email", "0") == "1":
            address["email"] = partner.email or self.partner_id.email or ""
        required = ["fullName", "addressLine1", "city", "countryCode", "zipCode"]
        if address["countryCode"] in ("US", "CA", "AU") and not partner.state_id:
            required.append("state")
        missing = [key for key in required if not address.get(key)]
        if missing:
            raise PrintKKStop("The delivery address of %s is incomplete (%s)." % (self.name, ", ".join(missing)))
        return {key: value for key, value in address.items() if value}

    def _printkk_shipping_types(self):
        """All three shipping types, most wanted first: PrintKK takes the first one it can use."""
        raw = self.env["printkk.connector.api"]._param("shipping_priority", SHIPPING_PRIORITY)
        types = [part.strip() for part in raw.split(",") if part.strip()]
        if len(types) != 3 or set(types) != SHIPPING_TYPES:
            raise PrintKKStop(
                "System parameter printkk_connector.shipping_priority must list standard, economy and express once each, "
                "most wanted first (it is %r)." % raw)
        return types

    def _printkk_payload(self):
        self.ensure_one()
        quantities = {}
        for line in self._printkk_lines():
            product = line.product_id
            if line.product_uom_qty != int(line.product_uom_qty):
                raise PrintKKStop("%s: PrintKK needs a whole quantity." % product.display_name)
            code = product.printkk_specification_code.strip()
            quantities[code] = quantities.get(code, 0) + int(line.product_uom_qty)
        return {
            "orderProducts": [{"designSpecificationCode": code, "quantity": quantity}
                              for code, quantity in quantities.items()],
            "shippingAddress": self._printkk_address(),
            "shippingType": self._printkk_shipping_types(),
            # the order API has no external ID: the remark is the only field of ours PrintKK gives back
            "remark": self._printkk_external_id(),
        }

    def _printkk_find_existing(self):
        """The live PrintKK order that already carries our remark: created earlier, but our record of it was lost
        (lost answer, rolled-back transaction). PrintKK has no idempotency key, so this runs before every create."""
        self.ensure_one()
        api_model = self.env["printkk.connector.api"]
        wanted = self._printkk_external_id()
        since = (self.date_order or self.create_date or fields.Datetime.now()) - timedelta(days=LOOKUP_DAYS)
        for page in range(1, LOOKUP_PAGES + 1):
            listing = api_model._request("GET", "/api/v1/order/page", params={
                "current": page, "size": PAGE_SIZE, "beginDate": since.strftime("%Y-%m-%d %H:%M:%S")}) or {}
            for candidate in listing.get("records") or []:
                if (candidate.get("remark") or "").strip() == wanted and candidate.get("orderStatus") not in DEAD_STATUSES:
                    return candidate
            if page * PAGE_SIZE >= int(listing.get("total") or 0):
                return None
        raise UserError(
            "PrintKK has more than %s orders since %s, too many to make sure %s is not there already. "
            "Check the PrintKK dashboard for remark %s." % (LOOKUP_PAGES * PAGE_SIZE, since.date(), self.name, wanted))

    def _printkk_create(self):
        """Create the order at PrintKK, or link the one that is already there. Raises on failure."""
        self.ensure_one()
        api_model = self.env["printkk.connector.api"]
        payload = self._printkk_payload()
        existing = self._printkk_find_existing()
        if existing and existing.get("orderId"):
            order_id, how = existing["orderId"], "Found again at PrintKK as order %s."
        else:
            order_id, how = api_model._request("POST", "/api/v1/order", payload), "Sent to PrintKK as order %s."
            if not order_id:
                raise UserError("PrintKK accepted the order but answered without an order ID.")
        self.write({"printkk_order_id": str(order_id), "printkk_error": False, "printkk_failed_step": False})
        self.message_post(body=how % order_id)
        remote = self._printkk_refresh()
        if self.printkk_status == UNPAID_STATUS:
            self.message_post(body="PrintKK order %s costs USD %.2f (shipping %.2f, tax %.2f) and waits for payment%s." % (
                order_id, remote.get("orderPriceTotal") or 0, remote.get("shippingCost") or 0,
                remote.get("taxationPrice") or 0,
                " until %s (PrintKK time)" % remote["orderExpireTime"] if remote.get("orderExpireTime") else ""))

    def _printkk_pay(self):
        """Pay the order from the PrintKK wallet. Reads the status first, so an order is never paid twice and
        never on stale knowledge. Raises on failure."""
        self.ensure_one()
        api_model = self.env["printkk.connector.api"]
        self._printkk_refresh()
        if self.printkk_paid:
            return True
        if self.printkk_status != UNPAID_STATUS:
            raise PrintKKStop(
                "PrintKK order %s is %s and can not be paid. Unpaid orders expire; use Send to PrintKK to place it again."
                % (self.printkk_order_id, self.printkk_status or "in an unknown state"))
        api_model._request("POST", "/api/v1/pay/wallet", {"orderId": self.printkk_order_id})
        result = api_model._request("GET", "/api/v1/pay/%s" % quote(str(self.printkk_order_id), safe="")) or {}
        if not result.get("success"):
            raise PrintKKError(
                "PrintKK did not confirm the wallet payment of order %s. Check the wallet balance in the PrintKK dashboard."
                % quote(str(self.printkk_order_id), safe=""))
        self.write({"printkk_paid": True, "printkk_error": False, "printkk_failed_step": False})
        self.message_post(body="Paid PrintKK order %s from the wallet (USD %.2f)." % (
            self.printkk_order_id, self.printkk_total))
        self._printkk_refresh()
        return True

    def _printkk_submit(self):
        """Create the order at PrintKK if it is not there yet, then pay it when printkk_connector.pay_from_wallet is 1.
        Each step runs only while it is still owed, so calling this again repeats only what failed.
        Never raises: a failure is recorded on the order and the scheduled action retries it."""
        self.ensure_one()
        pay = self.env["printkk.connector.api"]._param("pay_from_wallet", "0") == "1"
        try:
            if not self.printkk_order_id:
                self._printkk_create()
            if pay and not self.printkk_paid:
                self._printkk_pay()
            if self.printkk_error:
                self.write({"printkk_error": False, "printkk_failed_step": False})
        except PrintKKStop as exc:
            self._printkk_record_error(False, str(exc))
            return False
        except (UserError, KeyError, TypeError, ValueError) as exc:  # PrintKKError is a UserError
            step = "create" if not self.printkk_order_id else "pay" if pay and not self.printkk_paid else "refresh"
            self._printkk_record_error(step, str(exc) or type(exc).__name__)
            return False
        return True

    def _printkk_record_error(self, step, message):
        self.ensure_one()
        _logger.warning("PrintKK: %s: %s", self.name, message)
        values = {"printkk_failed_step": step or False}
        if self.printkk_error != message:  # say it once, not on every cron run
            values["printkk_error"] = message
            self.message_post(body="PrintKK: %s" % message)
        self.write(values)

    # ----------------------------------------------------------------- refresh

    def action_printkk_refresh(self):
        for order in self.filtered("printkk_order_id"):
            order._printkk_refresh()
        return True

    def _printkk_refresh(self, packages=None):
        """Copy status, cost and tracking from PrintKK. `packages` are this order's entries of
        /api/v1/order/shipments when the caller fetched them in a batch; None asks for them here.
        Raises PrintKKError when PrintKK cannot be asked."""
        self.ensure_one()
        api_model = self.env["printkk.connector.api"]
        remote = api_model._request("GET", "/api/v1/order/%s" % quote(str(self.printkk_order_id), safe="")) or {}
        status = remote.get("orderStatus") or False
        if packages is None:
            packages = []
            if status in PAID_STATUSES:
                answer = api_model._request("GET", "/api/v1/order/shipments", params={"orderIds": self.printkk_order_id})
                packages = [package for entry in answer or [] for package in entry.get("shipments") or []]
        parcels = [(p.get("carrierName") or p.get("carrierCode"), p.get("trackingNumber")) for p in packages]
        if not any(number for _carrier, number in parcels):  # older shape, part of the order itself
            parcels = [(s.get("carrierName"), s.get("shippingOrderId")) for s in remote.get("orderProductShippingList") or []]
        numbers = list(dict.fromkeys(number for _carrier, number in parcels if number))
        carriers = list(dict.fromkeys(carrier for carrier, number in parcels if carrier and number))
        values = {
            "printkk_status": status,
            "printkk_carrier": ", ".join(carriers) or False,
            "printkk_tracking_number": ", ".join(numbers) or False,
        }
        if not self.printkk_paid and (status in PAID_STATUSES or remote.get("payTime")):
            values["printkk_paid"] = True
        changed = {key: value for key, value in values.items() if self[key] != value}
        changed.update(printkk_synced_at=fields.Datetime.now(), printkk_total=remote.get("orderPriceTotal") or 0.0)
        if self.printkk_failed_step == "refresh":
            changed.update(printkk_error=False, printkk_failed_step=False)
        self.write(changed)
        if changed.get("printkk_tracking_number"):
            for picking in self.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing" and p.state != "cancel"):
                # another supplier's number may already be there (an order can hold Printify lines too): add, never replace
                known = picking.carrier_tracking_ref or ""
                new = [number for number in numbers if number not in known]
                if new:
                    picking.carrier_tracking_ref = ", ".join(([known] if known else []) + new)
            self.message_post(body="PrintKK shipped this order: %s %s" % (
                values["printkk_carrier"] or "", values["printkk_tracking_number"]))
        return remote

    # -------------------------------------------------------------------- cron

    @api.model
    def _cron_printkk_sync(self):
        self = self.with_context(printkk_wait=True)  # the API client waits for its rate limit instead of failing
        # Retry only what was tried and failed: mapping a product to PrintKK later must never send old orders,
        # and an order that waits for a person (no failed step) is left alone.
        failed = self.search([
            ("state", "=", "sale"),
            ("printkk_error", "!=", False),
            ("printkk_failed_step", "in", ("create", "pay")),
        ])
        for order in failed:
            order._printkk_submit()
        open_orders = self.search([
            ("printkk_order_id", "!=", False),
            "|", ("printkk_status", "=", False), ("printkk_status", "not in", FINAL_STATUSES),
        ]) - failed
        api_model = self.env["printkk.connector.api"]
        packages = {}
        for start in range(0, len(open_orders), PAGE_SIZE):
            batch = open_orders[start:start + PAGE_SIZE]
            try:
                answer = api_model._request("GET", "/api/v1/order/shipments", params={
                    "orderIds": ",".join(batch.mapped("printkk_order_id"))})
            except PrintKKError as exc:
                # the order itself still carries carrier and number (orderProductShippingList)
                _logger.warning("PrintKK: shipments could not be read: %s", exc)
                continue
            for entry in answer or []:
                packages[str(entry.get("orderId"))] = entry.get("shipments") or []
        for order in open_orders:
            try:
                order._printkk_refresh(packages=packages.get(order.printkk_order_id, []))
            except (UserError, KeyError, TypeError, ValueError) as exc:
                order._printkk_record_error("refresh", str(exc) or type(exc).__name__)
                if getattr(exc, "status", 0) == 429:
                    break  # PrintKK says slow down: the rest waits for the next run
