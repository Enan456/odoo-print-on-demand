#!/usr/bin/env python3
"""Copy the supplier credentials into the addon's Odoo system parameters. Prints no secret; safe to run again.

    scripts/odoo-config.py printify     # PRINTIFY_API_TOKEN, PRINTIFY_SHOP_ID  -> printify_connector.*
    scripts/odoo-config.py printkk      # PRINTKK_API_KEY, PRINTKK_API_SECRET   -> printkk_connector.*

Run it after installing the addon and after replacing a token or key. Switches that spend money
(printify_connector.send_to_production, printkk_connector.pay_from_wallet) are left alone: set those by hand.
See pod_common.py for the Odoo variables and for reading the credentials from Vault or OpenBao instead.
"""
import sys

from pod_common import Odoo, secrets

SUPPLIERS = {
    "printify": ("printify_connector", "PRINTIFY", {"api_token": "PRINTIFY_API_TOKEN", "shop_id": "PRINTIFY_SHOP_ID"}),
    "printkk": ("printkk_connector", "PRINTKK", {"api_key": "PRINTKK_API_KEY", "api_secret": "PRINTKK_API_SECRET"}),
}


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in SUPPLIERS:
        sys.exit(__doc__)
    module, prefix, fields = SUPPLIERS[sys.argv[1]]
    values = secrets(prefix, fields)
    odoo = Odoo(module)
    changed = []
    for key, value in values.items():
        name = "%s.%s" % (module, key)
        if odoo.x("ir.config_parameter", "get_param", name) != value:
            odoo.x("ir.config_parameter", "set_param", name, value)
            changed.append(key)
    print("set: " + ", ".join(changed) if changed else "no changes")


if __name__ == "__main__":
    main()
