{
    "name": "Printify Connector (print on demand)",
    "summary": "Confirmed sales orders with Printify products are sent to Printify; status and tracking come back by polling",
    "version": "18.0.1.0.0",
    "license": "LGPL-3",
    "author": "Enan456",
    "website": "https://github.com/Enan456/odoo-print-on-demand",
    "category": "Sales",
    "depends": ["sale_stock", "stock_delivery"],
    "data": [
        "data/ir_cron.xml",
        "views/product_views.xml",
        "views/sale_order_views.xml",
    ],
    "installable": True,
}
