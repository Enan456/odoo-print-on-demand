#!/usr/bin/env python3
"""Create a print-on-demand product at Printify and its twin in Odoo, with rendered mockups pulled back.

Needs PRINTIFY_API_TOKEN and PRINTIFY_SHOP_ID (or PRINTIFY_VAULT_PATH), and for the Odoo half ODOO_DB and
ODOO_PASSWORD (ODOO_URL, ODOO_USER optional); see pod_common.py. Prints no secret. Safe to run again: an existing
Printify product (--product-id, or one with the same title) and an existing Odoo product (matched on the Printify
product ID) are updated, not duplicated.

Examples (blueprint, provider and position come from --search and --describe):
    scripts/printify-product.py --blueprint 1234 --provider 56 --color Black \
        --position left_chest_embroidery --artwork ~/art/logo-leftchest.png \
        --title "Quarter-Zip Fleece (Black)" --sku FLEECE-BLK
    scripts/printify-product.py --blueprint 400 --provider 99 --option surface=White --position front \
        --artwork ~/art/sticker.png --title "Logo Sticker" --sku LOGO-STK

Find the numbers first:
    scripts/printify-product.py --search "quarter zip"          # blueprints matching a word
    scripts/printify-product.py --blueprint 1234 --describe      # providers, colours, sizes, positions, costs

The artwork must already be sized for the print area (--describe prints the pixel size per position); it is
placed centred and unscaled across the full area. Odoo list price = Printify cost x --markup (default 1, at cost).
"""
import argparse
import base64
import json
import os
import re
import sys
import urllib.error
import urllib.request

from pod_common import Odoo, secrets

API = "https://api.printify.com/v1/"
UA = "odoo-printify-connector"
SIZE_ORDER = ["XXS", "XS", "S", "M", "L", "XL", "2XL", "3XL", "4XL", "5XL", "6XL"]


class Printify:
    def __init__(self, token, shop):
        self.token, self.shop = token, shop

    def call(self, method, path, body=None):
        request = urllib.request.Request(
            API + path, method=method, data=json.dumps(body).encode() if body is not None else None,
            headers={"Authorization": "Bearer " + self.token, "User-Agent": UA, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            sys.exit("Printify %s %s answered %s: %s" % (method, path, exc.code, exc.read().decode()[:600]))

    def download(self, url):
        request = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.read()


def size_key(size):
    return SIZE_ORDER.index(size) if size in SIZE_ORDER else len(SIZE_ORDER)


def sku_part(label):
    """'2" × 2"' -> '2X2', '11oz' -> '11OZ', 'XL' -> 'XL'."""
    return re.sub(r"[^A-Za-z0-9]+", "", label.replace("×", "x")).upper()


def describe(pfy, blueprint, provider):
    info = pfy.call("GET", "catalog/blueprints/%s.json" % blueprint)
    print("%s %s (%s), blueprint %s" % (info["brand"], info["title"], info["model"], info["id"]))
    for prov in pfy.call("GET", "catalog/blueprints/%s/print_providers.json" % blueprint):
        if provider and prov["id"] != provider:
            continue
        print("\nprovider %s %s" % (prov["id"], prov["title"]))
        variants = pfy.call("GET", "catalog/blueprints/%s/print_providers/%s/variants.json" % (blueprint, prov["id"]))["variants"]
        colours = sorted({v["options"].get("color", "") for v in variants})
        sizes = sorted({v["options"].get("size", "") for v in variants}, key=size_key)
        print("  colours: %s\n  sizes: %s" % (", ".join(colours), ", ".join(sizes)))
        for place in variants[0]["placeholders"]:
            print("  position %-28s %sx%s px (%s)" % (place["position"], place["width"], place["height"],
                                                     place.get("decoration_method", "")))


def search(pfy, word):
    for bp in pfy.call("GET", "catalog/blueprints.json"):
        text = "%s %s %s" % (bp["brand"], bp["title"], bp["model"])
        if word.lower() in text.lower():
            print("%6s  %s" % (bp["id"], text))


def ensure_printify_product(pfy, args, variants):
    """Returns the full Printify product; creates it (uploading the artwork) when it does not exist."""
    if args.product_id:
        return pfy.call("GET", "shops/%s/products/%s.json" % (pfy.shop, args.product_id))
    page = 1
    while True:
        listing = pfy.call("GET", "shops/%s/products.json?limit=50&page=%s" % (pfy.shop, page))
        for product in listing["data"]:
            if product["title"] == args.title:
                print("Printify: reusing product %s (same title)" % product["id"])
                return product
        if page >= listing.get("last_page", 1):
            break
        page += 1
    if not args.artwork:
        sys.exit("--artwork is needed to create the Printify product")
    artwork = os.path.expanduser(args.artwork)
    upload = pfy.call("POST", "uploads/images.json", {
        "file_name": os.path.basename(artwork), "contents": base64.b64encode(open(artwork, "rb").read()).decode()})
    area = next((p for p in variants[0]["placeholders"] if p["position"] == args.position), None)
    if not area:
        sys.exit("position %s is not offered; see --describe" % args.position)
    if (upload["width"], upload["height"]) != (area["width"], area["height"]):
        print("warning: artwork is %sx%s px, the %s area is %sx%s px; it will be scaled to the area's width" % (
            upload["width"], upload["height"], args.position, area["width"], area["height"]))
    ids = [v["id"] for v in variants]
    product = pfy.call("POST", "shops/%s/products.json" % pfy.shop, {
        "title": args.title, "description": args.description or args.title,
        "blueprint_id": args.blueprint, "print_provider_id": args.provider,
        "variants": [{"id": i, "price": 100, "is_enabled": True} for i in ids],  # retail price is Odoo's business
        "print_areas": [{"variant_ids": ids, "placeholders": [{"position": args.position, "images": [
            {"id": upload["id"], "x": 0.5, "y": 0.5, "scale": 1, "angle": 0}]}]}],
    })
    print("Printify: created product %s" % product["id"])
    return product


def sync_odoo(odoo, pfy, args, product, variants):
    size_of = {v["id"]: v["options"].get("size") or v["title"] for v in variants}
    catalog_order = {v["id"]: index for index, v in enumerate(variants)}  # non-apparel sizes keep the catalog's order
    enabled = sorted((v for v in product["variants"] if v["is_enabled"] and v["id"] in size_of),
                     key=lambda v: (size_key(size_of[v["id"]]), catalog_order[v["id"]]))
    if not enabled:
        sys.exit("the Printify product has no enabled variants matching the chosen colour and options")
    base_cost = min(v["cost"] for v in enabled)

    attr = odoo.x("product.attribute", "search", [("name", "=", "Size")], limit=1)
    attr_id = attr[0] if attr else odoo.x("product.attribute", "create", {"name": "Size", "create_variant": "always"})
    value_ids = {}
    for seq, variant in enumerate(enabled):
        size = size_of[variant["id"]]
        found = odoo.x("product.attribute.value", "search", [("attribute_id", "=", attr_id), ("name", "=", size)], limit=1)
        value_ids[size] = found[0] if found else odoo.x(
            "product.attribute.value", "create", {"attribute_id": attr_id, "name": size, "sequence": 10 + size_key(size)})

    existing = odoo.x("product.product", "search_read", [("printify_product_id", "=", product["id"]),
                                                          ("active", "in", [True, False])], fields=["product_tmpl_id"], limit=1)
    template_values = {
        "name": args.title, "type": "consu", "sale_ok": True, "purchase_ok": False,
        "list_price": round(base_cost * args.markup / 100, 2),
        "description_sale": args.description or False,
    }
    if existing:
        tmpl_id = existing[0]["product_tmpl_id"][0]
        odoo.x("product.template", "write", [tmpl_id], template_values)
        print("Odoo: updated product template %s" % tmpl_id)
    else:
        tmpl_id = odoo.x("product.template", "create", dict(template_values, attribute_line_ids=[
            (0, 0, {"attribute_id": attr_id, "value_ids": [(6, 0, list(value_ids.values()))]})]))
        print("Odoo: created product template %s" % tmpl_id)

    ptavs = odoo.x("product.template.attribute.value", "search_read",
                   [("product_tmpl_id", "=", tmpl_id), ("attribute_id", "=", attr_id)], fields=["name"])
    ptav_size = {p["id"]: p["name"] for p in ptavs}
    by_size = {size_of[v["id"]]: v for v in enabled}
    for ptav in ptavs:
        variant = by_size.get(ptav["name"])
        if variant:
            odoo.x("product.template.attribute.value", "write", [ptav["id"]],
                   {"price_extra": round((variant["cost"] - base_cost) * args.markup / 100, 2)})
    mapped = 0
    for prod in odoo.x("product.product", "search_read", [("product_tmpl_id", "=", tmpl_id)],
                       fields=["product_template_attribute_value_ids"]):
        sizes = [ptav_size[i] for i in prod["product_template_attribute_value_ids"] if i in ptav_size]
        variant = by_size.get(sizes[0]) if sizes else None
        if not variant:
            continue
        values = {"printify_product_id": product["id"], "printify_variant_id": variant["id"],
                  "standard_price": variant["cost"] / 100}
        if args.sku:
            values["default_code"] = "%s-%s" % (args.sku, sku_part(sizes[0]))
        odoo.x("product.product", "write", [prod["id"]], values)
        mapped += 1
    print("Odoo: %s size variants mapped to Printify (cost %.2f to %.2f)" % (
        mapped, base_cost / 100, max(v["cost"] for v in enabled) / 100))

    # rendered mockups: the default one becomes the product picture, the rest extra pictures (website_sale)
    images = sorted(product.get("images", []), key=lambda i: not i.get("is_default"))
    seen, pictures = set(), []
    for image in images:
        label = image["src"].split("camera_label=")[-1] if "camera_label=" in image["src"] else str(len(seen))
        if label not in seen:
            seen.add(label)
            pictures.append((label, pfy.download(image["src"])))
    if pictures:
        odoo.x("product.template", "write", [tmpl_id], {"image_1920": base64.b64encode(pictures[0][1]).decode()})
        has_gallery = bool(odoo.x("ir.model", "search_count", [("model", "=", "product.image")]))
        if has_gallery:
            old = odoo.x("product.image", "search", [("product_tmpl_id", "=", tmpl_id), ("name", "like", "Printify mockup")])
            if old:
                odoo.x("product.image", "unlink", old)
            for label, data in pictures[1:]:
                odoo.x("product.image", "create", {"product_tmpl_id": tmpl_id, "name": "Printify mockup: " + label,
                                                   "image_1920": base64.b64encode(data).decode()})
        print("Odoo: %s mockups pulled back (%s)" % (len(pictures), ", ".join(label for label, _ in pictures)))
    if args.save_mockups:
        os.makedirs(args.save_mockups, exist_ok=True)
        for label, data in pictures:
            open(os.path.join(args.save_mockups, label + ".jpg"), "wb").write(data)
        print("mockups saved in %s" % args.save_mockups)
    return tmpl_id


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--shop", help="Printify shop ID (default: PRINTIFY_SHOP_ID)")
    parser.add_argument("--search", help="list catalog blueprints containing this word, then exit")
    parser.add_argument("--describe", action="store_true", help="print providers, colours, sizes and positions, then exit")
    parser.add_argument("--blueprint", type=int)
    parser.add_argument("--provider", type=int)
    parser.add_argument("--color", help="garment colour; leave out for products without one (mugs, stickers)")
    parser.add_argument("--option", action="append", default=[], metavar="NAME=VALUE",
                        help="keep only variants with this catalog option, e.g. surface=White; repeatable")
    parser.add_argument("--position", help="print area, e.g. left_chest_embroidery")
    parser.add_argument("--artwork", help="PNG sized for the print area")
    parser.add_argument("--title")
    parser.add_argument("--description")
    parser.add_argument("--sku", help="Odoo internal reference prefix; the size is appended")
    parser.add_argument("--product-id", help="existing Printify product to link instead of creating one")
    parser.add_argument("--markup", type=float, default=1.0, help="Odoo list price = Printify cost x this (default 1)")
    parser.add_argument("--save-mockups", help="also write the mockup JPEGs to this directory")
    parser.add_argument("--printify-only", action="store_true", help="do not touch Odoo")
    args = parser.parse_args()

    fields = {"api_token": "PRINTIFY_API_TOKEN"}
    if not args.shop and not args.search and not args.describe:  # the catalogue calls need no shop
        fields["shop_id"] = "PRINTIFY_SHOP_ID"
    found = secrets("PRINTIFY", fields)
    pfy = Printify(found["api_token"], args.shop or found.get("shop_id"))
    if args.search:
        return search(pfy, args.search)
    if not args.blueprint:
        parser.error("--blueprint is required")
    if args.describe:
        return describe(pfy, args.blueprint, args.provider)
    for needed in ("provider", "title"):
        if not getattr(args, needed):
            parser.error("--%s is required" % needed)
    if not args.product_id and not args.position:
        parser.error("--position is required to create the Printify product")

    catalog = pfy.call("GET", "catalog/blueprints/%s/print_providers/%s/variants.json" % (args.blueprint, args.provider))
    wanted = dict(option.split("=", 1) for option in args.option)
    if args.color:
        wanted["color"] = args.color
    variants = [v for v in catalog["variants"]
                if all(str(v["options"].get(name, "")).lower() == value.lower() for name, value in wanted.items())]
    if not variants:
        sys.exit("no variant matches %s; see --describe" % (wanted or "the request"))
    product = ensure_printify_product(pfy, args, variants)
    if not product.get("images"):  # a fresh product's mockups can lag the create call
        product = pfy.call("GET", "shops/%s/products/%s.json" % (pfy.shop, product["id"]))
    print("Printify product %s: %s" % (product["id"], product["title"]))
    if not args.printify_only:
        sync_odoo(Odoo("printify_connector"), pfy, args, product, variants)


if __name__ == "__main__":
    main()
