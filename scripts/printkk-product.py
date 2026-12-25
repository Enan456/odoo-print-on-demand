#!/usr/bin/env python3
"""Create a print-on-demand design at PrintKK and its twin product in Odoo, with rendered mockups pulled back.

Needs PRINTKK_API_KEY and PRINTKK_API_SECRET (or PRINTKK_VAULT_PATH), and for the Odoo half ODOO_DB and
ODOO_PASSWORD (ODOO_URL, ODOO_USER optional); see pod_common.py. Prints no secret. Safe to run again: an
existing PrintKK design (--design-code, or one of the same product carrying the same tag) and an existing Odoo
product (matched on the PrintKK design code) are updated, not duplicated.

Find the product first:
    scripts/printkk-product.py --search shorts                 # catalogue products with this word in the name
    scripts/printkk-product.py --describe ABC123               # specifications, print areas, base price

Then create the design and the Odoo product:
    scripts/printkk-product.py --product ABC123 --artwork 1801=~/art/shorts-front.png --title "Game Day Shorts" \
        --sku GDS --only Black
    scripts/printkk-product.py --product ABC123 --design-code D123 --title "Game Day Shorts" --sku GDS   # link only

--artwork takes AREA=FILE, AREA being a print area code or name from --describe; give it once per area. A product
with a single print area accepts a bare FILE. Files are JPG or PNG, 100 MB at most.

A PrintKK design has one "design specification" per size and colour; that code is what an order names, so every
Odoo variant gets one (printkk_connector field printkk_specification_code). --only keeps the specifications whose name
contains the text (repeatable); the text is cut out of the Odoo variant name, so "Black / M" with --only Black
becomes size "M". Odoo list price = PrintKK base price x --markup (default 1, at cost), in USD.

PRINTKK_URL overrides https://api.printkk.com.

Written from api-docs.printkk.com without an account: nothing here has run against the real API yet.
What the API does not give: the pixel size of a print area (see the product page in the PrintKK dashboard),
sizes and colours as separate fields (they are part of the specification name), shipping prices.
"""
import argparse
import base64
import hashlib
import hmac
import json
import mimetypes
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from pod_common import Odoo, secrets

API = os.environ.get("PRINTKK_URL", "https://api.printkk.com").rstrip("/")
UA = "odoo-printkk-connector"
SIZE_ORDER = ["XXS", "XS", "S", "M", "L", "XL", "2XL", "XXL", "3XL", "XXXL", "4XL", "5XL", "6XL"]
MIN_INTERVAL = 1.1  # seconds between two calls of one endpoint: PrintKK allows 60 a minute per endpoint
TASK_POLL = 3  # seconds between two looks at a design task
TASK_TIMEOUT = 600


# ------------------------------------------------------------------ signing (api-docs.printkk.com, Signature)

def serialize_value(value):
    """Java's List/Map toString, which is what PrintKK's verifier signs; not JSON."""
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(serialize_value(item) for item in value) + "]"
    if isinstance(value, dict):
        return "{" + ", ".join("%s=%s" % (key, serialize_value(item)) for key, item in value.items()) + "}"
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def normalize_params(params):
    return {key: serialize_value(value) for key, value in params.items()
            if key not in ("signature", "file") and value is not None and value != "" and value != "null"}


def sign(secret, method, path, params):
    normalized = normalize_params(params)
    parts = [method.upper(), path]
    pairs = "&".join("%s=%s" % (key, normalized[key]) for key in sorted(normalized))
    if pairs:
        parts.append(pairs)
    return hmac.new(secret.encode(), "\n".join(parts).encode(), hashlib.sha256).hexdigest()


class PrintKK:
    def __init__(self, api_key, secret):
        self.api_key, self.secret = api_key, secret
        self.last_call = {}

    def _pace(self, method, path):
        key = "%s %s" % (method, re.sub(r"/\d+(?=/|$)", "/{id}", path))
        wait = self.last_call.get(key, 0) + MIN_INTERVAL - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self.last_call[key] = time.monotonic()

    def _signed(self, method, path, fields):
        signed = dict(fields, timestamp=str(int(time.time() * 1000)), recvWindow="5000")
        return signed, sign(self.secret, method, path, signed)

    def _send(self, request, method, path):
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                answer = json.load(response)
        except urllib.error.HTTPError as exc:
            sys.exit("PrintKK %s %s answered %s: %s" % (method, path, exc.code, exc.read().decode(errors="replace")[:600]))
        except urllib.error.URLError as exc:
            sys.exit("PrintKK could not be reached: %s" % exc.reason)
        if not isinstance(answer, dict) or answer.get("success") is not True:  # business errors can be HTTP 200
            sys.exit("PrintKK %s %s failed: %s" % (method, path, json.dumps(answer)[:600]))
        return answer.get("data")

    def call(self, method, path, fields=None):
        """GET: `fields` are query parameters. Anything else: `fields` is the JSON body."""
        self._pace(method, path)
        signed, signature = self._signed(method, path, {k: v for k, v in (fields or {}).items() if v not in (None, "")})
        headers = {"Api-Key": self.api_key, "User-Agent": UA}
        if method == "GET":
            query = urllib.parse.urlencode(dict(normalize_params(signed), signature=signature))
            request = urllib.request.Request(API + path + "?" + query, method=method, headers=headers)
        else:
            request = urllib.request.Request(
                API + path, method=method, data=json.dumps(dict(signed, signature=signature)).encode(),
                headers=dict(headers, **{"Content-Type": "application/json"}))
        return self._send(request, method, path)

    def upload(self, filename, name):
        """POST /api/v1/image, multipart: the form fields are signed, the file is not."""
        path = "/api/v1/image"
        self._pace("POST", path)
        signed, signature = self._signed("POST", path, {"fileName": name[:50]})
        boundary = uuid.uuid4().hex
        body = b""
        for key, value in dict(signed, signature=signature).items():
            body += ("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n" % (boundary, key, value)).encode()
        mime = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        body += ("--%s\r\nContent-Disposition: form-data; name=\"file\"; filename=\"%s\"\r\nContent-Type: %s\r\n\r\n" % (
            boundary, os.path.basename(filename).replace('"', ""), mime)).encode()
        body += open(filename, "rb").read() + ("\r\n--%s--\r\n" % boundary).encode()
        request = urllib.request.Request(API + path, method="POST", data=body, headers={
            "Api-Key": self.api_key, "User-Agent": UA, "Content-Type": "multipart/form-data; boundary=" + boundary})
        return self._send(request, "POST", path)

    def pages(self, path, fields):
        """Every record of a paginated listing (50 a page, the most PrintKK returns)."""
        page = 1
        while True:
            data = self.call("GET", path, dict(fields, current=page, size=50)) or {}
            records = data.get("records") or []
            yield from records
            if not records or page * 50 >= int(data.get("total") or 0):
                return
            page += 1

    def download(self, url):
        request = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(request, timeout=120) as response:
            return response.read()


def size_key(size):
    return SIZE_ORDER.index(size.upper()) if size.upper() in SIZE_ORDER else len(SIZE_ORDER)


def sku_part(label):
    """'2" × 2"' -> '2X2', '11oz' -> '11OZ', 'XL' -> 'XL'."""
    return re.sub(r"[^A-Za-z0-9]+", "", label.replace("×", "x")).upper()


def prices(product):
    return [s["productSpecificationOriginalPrice"] for s in product.get("productSpecifications") or []
            if s.get("productSpecificationOriginalPrice") is not None]


def areas(product):
    """[(isWhole, code, name)] of every print area of a catalogue product."""
    return [(group.get("isWhole"), str(area.get("printAreaCode")), area.get("printAreaName") or "")
            for group in product.get("productPrintAreas") or [] for area in group.get("printAreas") or []]


def search(kk, word):
    found = 0
    for product in kk.pages("/api/v1/product/page", {"productName": word}):
        cost = prices(product)
        print("%-14s %s  [%s]  %s specifications%s" % (
            product.get("productCode"), product.get("productName"), product.get("productCategoryName") or "",
            len(product.get("productSpecifications") or []), ", from USD %.2f" % min(cost) if cost else ""))
        found += 1
    if not found:
        print("no catalogue product has %r in its name" % word)


def describe(kk, code):
    product = kk.call("GET", "/api/v1/product/%s" % urllib.parse.quote(code, safe="")) or {}
    print("%s %s [%s]" % (product.get("productCode"), product.get("productName"), product.get("productCategoryName") or ""))
    specifications = product.get("productSpecifications") or []
    cost = prices(product)
    if cost:
        print("base price: USD %.2f (highest USD %.2f), before shipping and tax" % (min(cost), max(cost)))
    # PrintKK has no size or colour field: both are part of the specification name. Where every name splits into
    # the same number of parts, the distinct values per part are the sizes and the colours.
    split = [[part.strip() for part in re.split(r"\s*[/|,;]\s*|\s+-\s+", s.get("productSpecificationName") or "")]
             for s in specifications]
    if split and len(split[0]) > 1 and all(len(parts) == len(split[0]) for parts in split):
        for index in range(len(split[0])):
            values = sorted(dict.fromkeys(parts[index] for parts in split), key=lambda v: (size_key(v), v))
            print("option %s: %s" % (index + 1, ", ".join(values)))
    print("specifications (one per size and colour):")
    for spec in specifications:
        price = spec.get("productSpecificationOriginalPrice")
        print("  %-40s %s  id %s" % (spec.get("productSpecificationName"),
                                     "USD %.2f" % price if price is not None else "no price",
                                     spec.get("productSpecificationId")))
    print("print areas:")
    for whole, area_code, name in areas(product):
        print("  %-12s %-30s %s" % (area_code, name, "whole print (isWhole 1)" if whole else "placement (isWhole 0)"))
    print("pixel sizes: not part of the PrintKK API; read them on the product's page in the PrintKK dashboard.\n"
          "Artwork is fitted to the area by --fill (cover, contain or fill).")


def default_tag(args):
    return re.sub(r"[^a-z0-9]+", "-", (args.sku or args.title).lower()).strip("-")[:20]


def ensure_design(kk, args, product):
    """Returns the full PrintKK design; creates it (uploading the artwork) when it does not exist."""
    if args.design_code:
        return kk.call("GET", "/api/v1/design/%s" % urllib.parse.quote(args.design_code, safe=""))
    tag = args.tag or default_tag(args)
    for design in kk.pages("/api/v1/design/page", {"designTag": tag, "productCode": args.product}):
        print("PrintKK: reusing design %s (same product and tag %s)" % (design["designCode"], tag))
        return kk.call("GET", "/api/v1/design/%s" % urllib.parse.quote(design["designCode"], safe=""))
    if not args.artwork:
        sys.exit("--artwork is needed to create the PrintKK design")
    known = areas(product)
    chosen = []  # (isWhole, area code, file)
    for item in args.artwork:
        wanted, _, filename = item.rpartition("=")
        if not wanted:
            if len(known) != 1:
                sys.exit("this product has %s print areas: give --artwork AREA=FILE (see --describe)" % len(known))
            match = known[0]
        else:
            match = next((a for a in known if wanted in (a[1], a[2]) or wanted.lower() == a[2].lower()), None)
            if not match:
                sys.exit("print area %s is not offered; see --describe" % wanted)
        filename = os.path.expanduser(filename)
        if not os.path.isfile(filename):
            sys.exit("no such artwork file: %s" % filename)
        if os.path.splitext(filename)[1].lower() not in (".png", ".jpg", ".jpeg"):
            sys.exit("PrintKK takes JPG and PNG only: %s" % filename)
        chosen.append((match[0], match[1], filename))
    whole = {is_whole for is_whole, _code, _file in chosen}
    if len(whole) != 1:
        sys.exit("the chosen print areas mix whole-print and placement areas; a design uses one kind")
    is_whole = whole.pop()
    left_out = [name or area_code for area_whole, area_code, name in known
                if area_whole == is_whole and area_code not in {c[1] for c in chosen}]
    if is_whole and left_out:
        print("warning: whole-print areas without artwork: %s" % ", ".join(left_out))
    print_areas = []
    for _whole, area_code, filename in chosen:
        image = kk.upload(filename, os.path.basename(filename))
        print("PrintKK: uploaded %s as image %s" % (os.path.basename(filename), image["id"]))
        print_areas.append({"printAreaCode": area_code, "imageId": str(image["id"]), "imageFillingMode": args.fill})
    task = kk.call("POST", "/api/v1/design", {
        "productCode": args.product, "isWhole": 1 if is_whole else 0, "productPrintAreas": print_areas,
        "designTags": [tag]})
    print("PrintKK: design task %s, waiting for the render" % task)
    deadline = time.monotonic() + TASK_TIMEOUT
    while True:
        state = kk.call("GET", "/api/v1/design/task/%s" % urllib.parse.quote(str(task), safe="")) or {}
        if state.get("designTaskStatus") == "completed" and state.get("designCode"):
            break
        if state.get("designTaskStatus") not in ("pending", "generating", "completed"):
            sys.exit("PrintKK design task %s ended as %s" % (task, state.get("designTaskStatus")))
        if time.monotonic() > deadline:
            sys.exit("PrintKK design task %s is still %s after %s s; run again later with the same --tag, or with "
                     "--design-code once it is done" % (task, state.get("designTaskStatus"), TASK_TIMEOUT))
        time.sleep(TASK_POLL)
    design_code = state["designCode"]
    print("PrintKK: created design %s" % design_code)
    kk.call("PUT", "/api/v1/design/%s" % urllib.parse.quote(design_code, safe=""), {"designName": args.title[:500]})
    return kk.call("GET", "/api/v1/design/%s" % urllib.parse.quote(design_code, safe=""))


def variant_label(name, only):
    """The Odoo attribute value of a design specification: its name without the --only texts."""
    label = name
    for text in only:
        label = re.sub(re.escape(text), "", label, flags=re.IGNORECASE)
    label = re.sub(r"(\s*[/|,;]\s*){2,}", " / ", label)  # the separators the cut-out text stood between
    label = re.sub(r"^[\s/|,;-]+|[\s/|,;-]+$", "", label)
    return label or name


def sync_odoo(odoo, kk, args, product, design):
    specs = [s for s in design.get("designSpecifications") or []
             if all(text.lower() in (s.get("designSpecificationName") or "").lower() for text in args.only)]
    if not specs:
        sys.exit("the PrintKK design has no specification matching %s" % (args.only or "the request"))
    # the design specification carries no price: it is taken from the catalogue specification of the same name
    cost_of = {(s.get("productSpecificationName") or "").strip().lower(): s.get("productSpecificationOriginalPrice")
               for s in product.get("productSpecifications") or []}
    labels, costs = {}, {}
    for spec in specs:
        label = variant_label(spec["designSpecificationName"], args.only)
        if label in labels:
            sys.exit("two specifications would both be the Odoo variant %r; narrow them with --only" % label)
        labels[label] = spec
        costs[label] = cost_of.get(spec["designSpecificationName"].strip().lower())
    known_costs = [cost for cost in costs.values() if cost is not None]
    if len(known_costs) < len(costs):
        print("warning: no catalogue price found for %s; their Odoo cost is left alone" % ", ".join(
            label for label, cost in costs.items() if cost is None))
    base_cost = min(known_costs) if known_costs else 0.0
    if args.list_price is None and not known_costs:
        print("warning: no price known, the Odoo list price is set to 0; give --list-price")
    ordered = sorted(labels, key=lambda label: (size_key(label), list(labels).index(label)))

    attr = odoo.x("product.attribute", "search", [("name", "=", args.attribute)], limit=1)
    attr_id = attr[0] if attr else odoo.x("product.attribute", "create", {"name": args.attribute, "create_variant": "always"})
    value_ids = {}
    for label in ordered:
        found = odoo.x("product.attribute.value", "search", [("attribute_id", "=", attr_id), ("name", "=", label)], limit=1)
        value_ids[label] = found[0] if found else odoo.x(
            "product.attribute.value", "create", {"attribute_id": attr_id, "name": label, "sequence": 10 + size_key(label)})

    design_code = design["designCode"]
    existing = odoo.x("product.product", "search_read", [("printkk_design_code", "=", design_code),
                                                          ("active", "in", [True, False])], fields=["product_tmpl_id"], limit=1)
    template_values = {
        "name": args.title, "type": "consu", "sale_ok": True, "purchase_ok": False,
        "list_price": args.list_price if args.list_price is not None else round(base_cost * args.markup, 2),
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
    ptav_label = {p["id"]: p["name"] for p in ptavs}
    for ptav in ptavs:
        cost = costs.get(ptav["name"])
        if cost is not None and args.list_price is None:
            odoo.x("product.template.attribute.value", "write", [ptav["id"]],
                   {"price_extra": round((cost - base_cost) * args.markup, 2)})
    mapped = 0
    for prod in odoo.x("product.product", "search_read", [("product_tmpl_id", "=", tmpl_id)],
                       fields=["product_template_attribute_value_ids"]):
        found = [ptav_label[i] for i in prod["product_template_attribute_value_ids"] if i in ptav_label]
        spec = labels.get(found[0]) if found else None
        if not spec:
            continue
        values = {"printkk_specification_code": spec["designSpecificationCode"], "printkk_design_code": design_code}
        if costs[found[0]] is not None:
            values["standard_price"] = costs[found[0]]
        if args.sku:
            values["default_code"] = "%s-%s" % (args.sku, sku_part(found[0]))
        odoo.x("product.product", "write", [prod["id"]], values)
        mapped += 1
    print("Odoo: %s variants mapped to PrintKK design %s%s" % (
        mapped, design_code, " (cost %.2f to %.2f USD)" % (base_cost, max(known_costs)) if known_costs else ""))

    # rendered mockups: the main one becomes the product picture, the rest extra pictures (website_sale)
    urls = list(dict.fromkeys(url for url in [design.get("designMainImageUrl")] + (design.get("designImageUrls") or []) if url))
    pictures = [("%02d" % index, kk.download(url)) for index, url in enumerate(urls, 1)]
    if pictures:
        odoo.x("product.template", "write", [tmpl_id], {"image_1920": base64.b64encode(pictures[0][1]).decode()})
        if odoo.x("ir.model", "search_count", [("model", "=", "product.image")]):
            old = odoo.x("product.image", "search", [("product_tmpl_id", "=", tmpl_id), ("name", "like", "PrintKK mockup")])
            if old:
                odoo.x("product.image", "unlink", old)
            for label, data in pictures[1:]:
                odoo.x("product.image", "create", {"product_tmpl_id": tmpl_id, "name": "PrintKK mockup: " + label,
                                                   "image_1920": base64.b64encode(data).decode()})
        print("Odoo: %s mockups pulled back" % len(pictures))
    if args.save_mockups:
        os.makedirs(args.save_mockups, exist_ok=True)
        for (label, data), url in zip(pictures, urls):
            extension = os.path.splitext(urllib.parse.urlparse(url).path)[1] or ".jpg"
            open(os.path.join(args.save_mockups, label + extension), "wb").write(data)
        print("mockups saved in %s" % args.save_mockups)
    return tmpl_id


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--search", metavar="WORD", help="list catalogue products with this word in the name, then exit")
    parser.add_argument("--describe", metavar="PRODUCT_CODE",
                        help="print specifications (sizes, colours), print areas and base price of a product, then exit")
    parser.add_argument("--product", metavar="PRODUCT_CODE", help="catalogue product to put the design on")
    parser.add_argument("--artwork", action="append", default=[], metavar="[AREA=]FILE",
                        help="JPG or PNG for one print area (code or name); repeatable")
    parser.add_argument("--fill", choices=["cover", "contain", "fill"], default="contain",
                        help="how the artwork is fitted to its print area (default contain: nothing is cropped)")
    parser.add_argument("--title")
    parser.add_argument("--description")
    parser.add_argument("--sku", help="Odoo internal reference prefix; the variant name is appended")
    parser.add_argument("--tag", help="PrintKK design tag the design is found by on a second run (20 characters; "
                                      "default: from --sku or --title)")
    parser.add_argument("--design-code", help="existing PrintKK design to link instead of creating one")
    parser.add_argument("--only", action="append", default=[], metavar="TEXT",
                        help="keep only design specifications whose name contains this, e.g. a colour; repeatable")
    parser.add_argument("--attribute", default="Size", help="Odoo attribute the variants hang on (default Size)")
    parser.add_argument("--markup", type=float, default=1.0, help="Odoo list price = PrintKK base price x this (default 1)")
    parser.add_argument("--list-price", type=float, help="set the Odoo list price outright, same for every variant")
    parser.add_argument("--save-mockups", help="also write the mockup images to this directory")
    parser.add_argument("--printkk-only", action="store_true", help="do not touch Odoo")
    args = parser.parse_args()

    found = secrets("PRINTKK", {"api_key": "PRINTKK_API_KEY", "api_secret": "PRINTKK_API_SECRET"})
    kk = PrintKK(found["api_key"], found["api_secret"])
    if args.search:
        return search(kk, args.search)
    if args.describe:
        return describe(kk, args.describe)
    for needed in ("product", "title"):
        if not getattr(args, needed):
            parser.error("--%s is required" % needed)
    product = kk.call("GET", "/api/v1/product/%s" % urllib.parse.quote(args.product, safe="")) or {}
    design = ensure_design(kk, args, product)
    print("PrintKK design %s: %s (%s specifications)" % (
        design["designCode"], design.get("designName") or args.title, len(design.get("designSpecifications") or [])))
    if not args.printkk_only:
        sync_odoo(Odoo("printkk_connector"), kk, args, product, design)


if __name__ == "__main__":
    main()
