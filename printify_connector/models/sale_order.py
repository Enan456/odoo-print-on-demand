import logging
from urllib.parse import quote

from odoo import api, fields, models
from odoo.exceptions import UserError

from .printify_api import PrintifyError

_logger = logging.getLogger(__name__)

# Printify order statuses after which nothing changes any more
FINAL_STATUSES = ("fulfilled", "canceled")
LOOKUP_PAGES = 5  # pages of 50 searched for an order Printify says already exists


class SaleOrder(models.Model):
    _inherit = "sale.order"

    printify_order_id = fields.Char("Printify order", copy=False, readonly=True, tracking=True)
    printify_status = fields.Char("Printify status", copy=False, readonly=True, tracking=True)
    printify_carrier = fields.Char("Printify carrier", copy=False, readonly=True)
    printify_tracking_number = fields.Char("Printify tracking number", copy=False, readonly=True, tracking=True)
    printify_tracking_url = fields.Char("Printify tracking link", copy=False, readonly=True)
    printify_synced_at = fields.Datetime("Printify last checked", copy=False, readonly=True)
    printify_error = fields.Text("Printify problem", copy=False, readonly=True, groups="base.group_user")
    has_printify_lines = fields.Boolean(compute="_compute_has_printify_lines")

    @api.depends("order_line.product_id.printify_variant_id")
    def _compute_has_printify_lines(self):
        for order in self:
            order.has_printify_lines = bool(order._printify_lines())

    def _printify_lines(self):
        self.ensure_one()
        return self.order_line.filtered(
            lambda l: not l.display_type and l.product_id.printify_variant_id and l.product_uom_qty > 0)

    # ------------------------------------------------------------------ submit

    def action_confirm(self):
        res = super().action_confirm()
        for order in self:
            if order.state == "sale" and not order.printify_order_id and order._printify_lines():
                order._printify_submit()
        return res

    def action_printify_submit(self):
        for order in self:
            if order.printify_order_id:
                raise UserError("%s was already sent to Printify (%s)." % (order.name, order.printify_order_id))
            if order.state != "sale" or not order._printify_lines():
                raise UserError("%s is not a confirmed order with Printify products." % order.name)
            order._printify_submit()
        return True

    def _printify_external_id(self):
        """Unique per database, so a test or restored copy can never collide with this one in the same shop."""
        self.ensure_one()
        uuid = self.env["ir.config_parameter"].sudo().get_param("database.uuid") or ""
        return "%s-%s" % (self.name, uuid[:8])

    def _printify_address(self):
        self.ensure_one()
        partner = self.partner_shipping_id
        names = (partner.name or partner.commercial_partner_id.name or "").split(None, 1)
        address = {
            "first_name": names[0] if names else "",
            "last_name": names[1] if len(names) > 1 else (names[0] if names else ""),
            "email": partner.email or self.partner_id.email or self.company_id.email or "",
            "phone": partner.phone or partner.mobile or "",
            "country": partner.country_id.code or "",
            "region": partner.state_id.code or "",
            "address1": partner.street or "",
            "address2": partner.street2 or "",
            "city": partner.city or "",
            "zip": partner.zip or "",
        }
        required = ["first_name", "country", "address1", "city", "zip"]
        if address["country"] in ("US", "CA", "AU"):
            required.append("region")
        missing = [key for key in required if not address[key]]
        if missing:
            raise UserError("The delivery address of %s is incomplete (%s)." % (self.name, ", ".join(missing)))
        return address

    def _printify_payload(self):
        self.ensure_one()
        api_model = self.env["printify.connector.api"]
        items = []
        for line in self._printify_lines():
            product = line.product_id
            if not product.printify_product_id:
                raise UserError("%s has a Printify variant ID but no Printify product ID." % product.display_name)
            if line.product_uom_qty != int(line.product_uom_qty):
                raise UserError("%s: Printify needs a whole quantity." % product.display_name)
            items.append({
                "product_id": product.printify_product_id,
                "variant_id": product.printify_variant_id,
                "quantity": int(line.product_uom_qty),
            })
        return {
            "external_id": self._printify_external_id(),
            "label": self.name,
            "line_items": items,
            "shipping_method": int(api_model._param("shipping_method", "1")),
            "send_shipping_notification": False,
            "address_to": self._printify_address(),
        }

    def _printify_find_existing(self):
        """The Printify order that already carries our external ID, after a 409 on create."""
        api_model = self.env["printify.connector.api"]
        wanted = self._printify_external_id()
        for page in range(1, LOOKUP_PAGES + 1):
            listing = api_model._request("GET", api_model._shop_path("orders.json"), params={"limit": 50, "page": page})
            for candidate in listing.get("data", []):
                metadata = candidate.get("metadata") or {}
                if wanted in (candidate.get("external_id"), metadata.get("shop_order_id")):
                    return candidate
            if page >= (listing.get("last_page") or 1):
                break
        return None

    def _printify_submit(self):
        """Create the order at Printify. Never raises: a failure is recorded on the order and the cron retries."""
        self.ensure_one()
        api_model = self.env["printify.connector.api"]
        try:
            payload = self._printify_payload()
            try:
                created = api_model._request("POST", api_model._shop_path("orders.json"), payload)
            except PrintifyError as exc:
                if exc.status != 409:
                    raise
                # created earlier, but our record of it was lost (rolled-back transaction)
                created = self._printify_find_existing()
                if not created:
                    raise UserError(
                        "Printify already has an order with ID %s but it could not be found." % payload["external_id"]
                    ) from None
            self.write({"printify_order_id": created["id"], "printify_error": False})
            self.message_post(body="Sent to Printify as order %s." % created["id"])
            if api_model._param("send_to_production", "0") == "1":
                api_model._request("POST", api_model._shop_path("orders/%s/send_to_production.json" % created["id"]))
            self._printify_refresh()
        except UserError as exc:  # PrintifyError is a UserError
            self._printify_record_error(str(exc))
            return False
        return True

    def _printify_record_error(self, message):
        self.ensure_one()
        _logger.warning("Printify: %s: %s", self.name, message)
        if self.printify_error != message:  # say it once, not on every cron run
            self.printify_error = message
            self.message_post(body="Printify: %s" % message)

    # ----------------------------------------------------------------- refresh

    def action_printify_refresh(self):
        for order in self.filtered("printify_order_id"):
            order._printify_refresh()
        return True

    def _printify_refresh(self):
        """Copy status and tracking from Printify. Raises PrintifyError when Printify cannot be asked."""
        self.ensure_one()
        api_model = self.env["printify.connector.api"]
        remote = api_model._request("GET", api_model._shop_path("orders/%s.json" % quote(str(self.printify_order_id), safe="")))
        shipments = remote.get("shipments") or []
        shipment = shipments[-1] if shipments else {}
        values = {
            "printify_status": remote.get("status") or False,
            "printify_carrier": shipment.get("carrier") or False,
            "printify_tracking_number": shipment.get("number") or False,
            "printify_tracking_url": shipment.get("url") or False,
        }
        changed = {key: value for key, value in values.items() if self[key] != value}
        self.write(dict(changed, printify_synced_at=fields.Datetime.now(), printify_error=False))
        if changed.get("printify_tracking_number"):
            pickings = self.picking_ids.filtered(
                lambda p: p.picking_type_code == "outgoing" and p.state != "cancel" and not p.carrier_tracking_ref)
            pickings.write({"carrier_tracking_ref": changed["printify_tracking_number"]})
            self.message_post(body="Printify shipped this order: %s %s %s" % (
                values["printify_carrier"] or "", values["printify_tracking_number"], values["printify_tracking_url"] or ""))
        return remote

    # -------------------------------------------------------------------- cron

    @api.model
    def _cron_printify_sync(self):
        # Retry only what was tried and failed: mapping a product to Printify later must never send old orders.
        pending = self.search([
            ("state", "=", "sale"),
            ("printify_order_id", "=", False),
            ("printify_error", "!=", False),
            ("order_line.product_id.printify_variant_id", "!=", 0),
        ])
        for order in pending:
            order._printify_submit()
        open_orders = self.search([
            ("printify_order_id", "!=", False),
            "|", ("printify_status", "=", False), ("printify_status", "not in", FINAL_STATUSES),
        ])
        for order in open_orders:
            try:
                order._printify_refresh()
            except UserError as exc:
                order._printify_record_error(str(exc))
