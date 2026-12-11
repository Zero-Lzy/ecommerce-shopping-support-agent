"""Construct a price and availability preview using the read-only catalog."""

from product_tools import dispatch


def preview_order(catalog, sku, quantity):
    if type(quantity) is not int or quantity < 1:
        return {"status": "INVALID_ARGUMENT", "preview": None, "message": "数量必须是正整数。"}

    availability = dispatch(catalog, "order-preview-stock", "get_stock", {"sku": sku})
    status = availability["status"]
    if status == "OK" and availability["result"]["stock"] < quantity:
        status = "INSUFFICIENT_STOCK"
    if status != "OK":
        return {"status": status, "preview": None, "stock_check": availability}

    unit_price = catalog.products[sku]["price_cny"]
    return {
        "status": "OK",
        "preview": {"state": "PREVIEW", "sku": sku, "quantity": quantity,
                    "unit_price_cny": unit_price, "total_cny": unit_price * quantity,
                    "catalog_version": catalog.version},
        "stock_check": availability,
    }
