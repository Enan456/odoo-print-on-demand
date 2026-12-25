import logging

import requests

from odoo import api, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

BASE_URL = "https://api.printify.com/v1/"
TIMEOUT = 20  # seconds; Printify answers order calls in well under a second


class PrintifyError(UserError):
    """An HTTP or transport failure talking to Printify. `status` is 0 when no answer arrived."""

    def __init__(self, message, status=0):
        super().__init__(message)
        self.status = status


class PrintifyApi(models.AbstractModel):
    _name = "printify.connector.api"
    _description = "Printify REST API client"

    @api.model
    def _param(self, key, default=""):
        return self.env["ir.config_parameter"].sudo().get_param("printify_connector." + key) or default

    @api.model
    def _shop_path(self, suffix):
        shop = self._param("shop_id")
        if not shop:
            raise PrintifyError("Printify is not configured: system parameter printify_connector.shop_id is empty.")
        return "shops/%s/%s" % (shop, suffix)

    @api.model
    def _request(self, method, path, payload=None, params=None):
        token = self._param("api_token")
        if not token:
            raise PrintifyError("Printify is not configured: system parameter printify_connector.api_token is empty.")
        try:
            response = requests.request(
                method, BASE_URL + path, json=payload, params=params, timeout=TIMEOUT,
                headers={"Authorization": "Bearer " + token, "User-Agent": "odoo-printify-connector"},
            )
        except requests.RequestException as exc:
            # never include the exception's request object: it carries the Authorization header
            raise PrintifyError("Printify could not be reached (%s)." % type(exc).__name__) from None
        if response.status_code >= 400:
            _logger.warning("Printify %s %s answered %s", method, path, response.status_code)
            raise PrintifyError(
                "Printify answered %s for %s %s: %s" % (response.status_code, method, path, response.text[:500]),
                status=response.status_code,
            )
        return response.json() if response.content else {}
