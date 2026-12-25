# printify_connector

Sends confirmed sales orders that contain Printify products to Printify and copies production status and tracking
back. Nothing in the code is specific to one product, blueprint or print provider.

## How it works

- A product variant is a Printify product when **Printify product ID** and **Printify variant ID** are set on it
  (product form, General Information, Sales Administrator only). `scripts/printify-product.py` fills both.
- Confirming a sales order creates the order at Printify (`POST /v1/shops/{shop}/orders.json`) with the delivery
  address of the order. Lines without Printify IDs are ignored. The Printify order ID lands on the order's
  Printify tab and in the chatter. With a web shop that confirms the order when the payment arrives, that is the
  moment the order goes to Printify.
- Confirmation never fails because of Printify. A problem (incomplete address, Printify down) is written to
  **Printify problem** and the chatter, and the scheduled action retries every 30 minutes. The **Send to Printify**
  button retries at once.
- The scheduled action also asks Printify for every order that is not `fulfilled` or `canceled` and copies status,
  carrier, tracking number and link. The tracking number is written to the delivery order too. Odoo does not
  validate the delivery: that stays a human step.
- Polling only. There is no webhook endpoint: Printify never calls Odoo, so Odoo needs no public path.
- The scheduled action only retries orders whose first attempt failed. Giving Printify IDs to a product later
  never sends older orders.

## Settings (system parameters)

| Key | Value |
|---|---|
| `printify_connector.api_token` | Printify personal access token. Tokens expire: note the date |
| `printify_connector.shop_id` | Printify shop ID |
| `printify_connector.shipping_method` | `1` standard (default), `4` economy |
| `printify_connector.send_to_production` | `0` (default): the shop's own approval setting at Printify decides when the order is produced, which can leave time to cancel. `1`: send to production right after creating the order |

`scripts/odoo-config.py printify` sets the token and the shop ID. Run it after installing the addon and after
rotating the token.

## Money

Printify charges the payment method stored in the Printify account for every order sent to production. Odoo records
nothing about that cost: no vendor bill is created. The customer's shipping price is whatever delivery method the
Odoo order uses; this addon does not ask Printify for shipping rates.

## Duplicates

The external ID sent to Printify is the order number plus the first 8 characters of the database UUID, so a test or
restored copy of the database cannot collide with the real one. If Printify answers 409 (the order exists, but Odoo
lost the answer), the existing Printify order is looked up (the latest 250 orders of the shop) and linked instead of
creating a second one.

## Tests

`tests/test_printify.py` mocks the HTTP layer; no test talks to Printify. See the repository README for how to
run them against a throwaway database.
