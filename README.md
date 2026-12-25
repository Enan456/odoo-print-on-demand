# Odoo print-on-demand connectors

Two independent Odoo 18 addons that hand confirmed sales orders to a print-on-demand supplier and bring status and
tracking back:

| Addon | Supplier | Status |
|---|---|---|
| [`printify_connector`](printify_connector/) | Printify | The code runs in production on Odoo 18 Community |
| [`printkk_connector`](printkk_connector/) | PrintKK | **Never run against the live PrintKK API.** Passes its unit tests only |

Both are free software under the LGPL-3.0. This is an independent project: it is not affiliated with, endorsed by
or supported by Printify, PrintKK or Odoo S.A. "Printify", "PrintKK" and "Odoo" are trademarks of their respective
owners and are used here only to say what the code talks to.

## Demos

| Printify connector | PrintKK connector |
|---|---|
| ![Printify connector](docs/media/printify-connector.gif) | ![PrintKK connector](docs/media/printkk-connector.gif) |
| [Video (mp4)](docs/media/printify-connector.mp4) | [Video (mp4)](docs/media/printkk-connector.mp4) |

## What they do

Common to both:

- **Sale order to supplier order.** Confirming a sales order (`action_confirm`) creates the order at the supplier
  with the order's delivery address. In a web shop where Odoo confirms the order when the payment is received,
  that is when the order is sent. Only lines whose product variant is mapped to the supplier are sent; other lines
  are ignored. A whole quantity is required.
- **Confirmation never fails because of the supplier.** A problem is recorded on the order (own tab, chatter,
  said once) and a scheduled action retries every 30 minutes. A button on the order retries at once.
- **Mapping lives on the product variant** (product form, General Information, visible to Sales Administrators).
  Mapping a product later never sends older orders: only orders whose own attempt failed are retried.
- **Status and tracking by polling.** The scheduled action asks the supplier about every order that is not in a
  final state and copies status, carrier and tracking number to the sales order and to the outgoing delivery.
  The delivery is not validated: that stays a human step. **There are no webhooks** in either addon, so Odoo
  needs no publicly reachable endpoint.
- **Duplicate guard.** The reference given to the supplier is the order number plus the first 8 characters of the
  database UUID, so a restored or test copy of a database cannot be mistaken for the real one.
- **No accounting.** The supplier's charge is not recorded in Odoo; no vendor bill is created.
- Secrets are never logged: transport errors are reported without the request that carried the credentials.

| | `printify_connector` | `printkk_connector` |
|---|---|---|
| Variant mapping | Printify product ID + variant ID | PrintKK `designSpecificationCode` (+ `designCode` for reference) |
| Authentication | Bearer token | `Api-Key` header + HMAC-SHA256 signature of every request |
| Production switch | `send_to_production`: `0` leaves it to the shop's approval setting at Printify, `1` sends to production right after create | `pay_from_wallet`: `0` leaves the order unpaid for a person (button **Pay PrintKK from wallet**), `1` pays from the prepaid wallet right after create. Nothing is produced before payment |
| Duplicate handling | `external_id`; on HTTP 409 the existing order is looked up and linked | No idempotency key in the API: the `remark` field is searched before every create |
| Retry | Whole submit | Only the failed step (`create`, `pay`, `refresh`) |
| Tracking | Carrier, number, link | Carrier and numbers of all packages; the API gives no link |
| Rate limit | none client-side | Client-side counter per endpoint, handles HTTP 429 |

The two addons do not depend on each other and share no field. Installed together, an order may hold lines for
both suppliers; each addon sends only its own lines. Details, including every setting and the PrintKK signing
rules, are in the addon documents: [docs/printify_connector.md](docs/printify_connector.md),
[docs/printkk_connector.md](docs/printkk_connector.md).

## Status, exactly

**`printify_connector`** — this code runs in production on Odoo 18 Community, where it is installed under a
different (private) technical module name. For this release the module, its model, its system parameter keys and
its User-Agent were renamed; the renamed addon passes its 8 tests but has not itself been installed on a production
system. If you find a problem that the rename caused, please open an issue.

**`printkk_connector`** — written from the published PrintKK API documentation (API 1.0.3, read in December 2026)
without an account or API key. PrintKK has no sandbox. Its tests mock the HTTP layer; the product helper script was
run only against a local stand-in server that checks every signature with the algorithm from the documentation.
**No request has ever been sent to the real PrintKK API.** Unverified, and to be checked with your first real
order (leave `pay_from_wallet` at `0` for it):

- whether PrintKK accepts these signatures at all, above all for nested order bodies and the multipart image
  upload (the documentation prints example signatures but not the secret behind them, so they cannot be reproduced);
- every response shape;
- how a failed wallet payment is reported (HTTP 400, `success: false`, or a later negative confirmation: all three
  are treated as "not paid, retry");
- how long an unpaid order lives before PrintKK cancels it;
- the expected format of `region` (the state code is sent, else the state name, else the city);
- whether `remark` comes back unchanged in the order list (the duplicate guard depends on it) and whether it is
  printed on the packing slip;
- what `taxationPrice` covers (sales tax, import duty, both);
- the time zone of PrintKK's timestamps (documented as "UTC-8");
- whether `orderIds` of the shipments call is one comma-separated value (used) or a repeated parameter;
- whether the catalogue's "original price" is what the wallet is charged; the API gives no pixel size of a print
  area and no shipping quote;
- refunds and intercepts are not read at all.

The full list with the reasoning is in [docs/printkk_connector.md](docs/printkk_connector.md), sections
"What is verified" and "Open questions".

## Install

Requirements: Odoo 18 with the standard modules `sale_stock` and `stock_delivery` (both addons depend on them),
and the Python package `requests` (part of every Odoo install).

1. Copy `printify_connector/` and/or `printkk_connector/` into a directory on your Odoo `addons_path`
   (with the official Docker image: `/mnt/extra-addons`).
2. Restart Odoo, then Apps → Update Apps List → install the addon, or
   `odoo -d <database> -i printify_connector --stop-after-init`.
3. Set the system parameters (Settings → Technical → System Parameters, or `scripts/odoo-config.py`, below).
4. Map your products (by hand on the variant, or with the product helper scripts).

## Configuration (system parameters)

`printify_connector`:

| Key | Value |
|---|---|
| `printify_connector.api_token` | Printify personal access token |
| `printify_connector.shop_id` | Printify shop ID |
| `printify_connector.shipping_method` | `1` standard (default), `4` economy |
| `printify_connector.send_to_production` | `0` (default) or `1`, see above |

`printkk_connector`:

| Key | Value |
|---|---|
| `printkk_connector.api_key` | PrintKK API key |
| `printkk_connector.api_secret` | The secret that signs every request |
| `printkk_connector.base_url` | Default `https://api.printkk.com` |
| `printkk_connector.pay_from_wallet` | `0` (default) or `1`, see above |
| `printkk_connector.shipping_priority` | Default `standard,economy,express`: all three, most wanted first |
| `printkk_connector.send_email` | `0` (default): the customer's e-mail address is not given to PrintKK. `1`: it is |
| `printkk_connector.recv_window` | Milliseconds a signed request stays valid, default `5000`, at most `60000` |
| `printkk_connector.rate_limit` | Calls per endpoint and minute the client allows itself, default `50` |

The switches that spend money (`send_to_production`, `pay_from_wallet`) default to off.

## Helper scripts

Plain Python 3 (standard library only), talking to Odoo over XML-RPC. They take everything from the environment
and print no secret:

| Variable | Used for |
|---|---|
| `ODOO_URL` | default `http://127.0.0.1:8069` |
| `ODOO_DB`, `ODOO_PASSWORD` | database name; password or API key |
| `ODOO_USER` | default `admin` |
| `PRINTIFY_API_TOKEN`, `PRINTIFY_SHOP_ID` | Printify |
| `PRINTKK_API_KEY`, `PRINTKK_API_SECRET` | PrintKK (`PRINTKK_URL` overrides the API address) |
| `PRINTIFY_VAULT_PATH`, `PRINTKK_VAULT_PATH` | optional: a KV path in HashiCorp Vault or OpenBao holding the fields `api_token`, `shop_id` / `api_key`, `api_secret`, read with the `vault` or `bao` client (`VAULT_CLI` picks one) |

- **`scripts/odoo-config.py printify|printkk`** copies the credentials into the addon's system parameters.
- **`scripts/printify-product.py`** creates a product at Printify and its twin in Odoo:
  `--search <word>` lists catalogue blueprints, `--blueprint N --describe` prints providers, colours, sizes and
  print positions with their pixel size. With `--blueprint`, `--provider`, `--position`, `--artwork` and `--title`
  it uploads the artwork, creates the Printify product (or reuses one with the same title, or `--product-id`),
  then in Odoo creates or updates a product template with one variant per size, writes the Printify product and
  variant IDs and the cost to each variant, sets the list price to cost × `--markup`, and **pulls the rendered
  mockups back**: the default one becomes the product picture, the others become extra pictures when
  `website_sale` is installed. Running it again updates instead of duplicating.
- **`scripts/printkk-product.py`** does the same for PrintKK: `--search`, `--describe <product code>`, then
  `--product`, `--artwork [AREA=]FILE`, `--title` to upload the artwork, create the design, wait for the render,
  and create the Odoo product with one variant per design specification and the mockups. Like the addon, it has
  not been run against the real API.
- **`scripts/run-tests.sh`** runs the tests (next section).

Each script's `--help` has the details and examples.

## Tests

No test talks to a supplier: the HTTP layer is mocked. `scripts/run-tests.sh` needs only Docker; it starts a
throwaway `postgres:16` and the official `odoo:18` image, installs both addons into a new database, runs their
tests and removes everything again. A GitHub Actions workflow doing the same run is kept in
`docs/ci/github-actions-tests.yml`; it is not active. Copy it to `.github/workflows/tests.yml` to turn it on.

Never run the tests against a database you care about.

## Licence

LGPL-3.0, see [LICENSE](LICENSE).
