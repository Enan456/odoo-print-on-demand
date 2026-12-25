from odoo import fields, models


class ProductProduct(models.Model):
    _inherit = "product.product"

    printify_product_id = fields.Char(
        "Printify product ID", copy=False,
        help="ID of the product in the Printify shop (My Products). Set together with the variant ID.")
    printify_variant_id = fields.Integer(
        "Printify variant ID", copy=False,
        help="Printify catalog variant (one size and colour). An order line with this product is fulfilled by Printify.")
