from odoo import fields, models


class ProductProduct(models.Model):
    _inherit = "product.product"

    printkk_specification_code = fields.Char(
        "PrintKK design specification", copy=False,
        help="designSpecificationCode of one size and colour of a PrintKK design (GET /api/v1/design/{designCode}). "
             "An order line with this product is fulfilled by PrintKK.")
    printkk_design_code = fields.Char(
        "PrintKK design", copy=False,
        help="designCode of the PrintKK design this variant belongs to. For reference only: orders are placed with "
             "the design specification.")
