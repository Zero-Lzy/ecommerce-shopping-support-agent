"""Read-only browser entry point shared with the precomputed examples."""
from product_tools import Catalog, dispatch, tool_turn


def run_demo(settings):
    catalog = Catalog(sold_out="A2" if settings["inventory"] == "empty" else None)
    facts = {"budget_cny": settings["budget"]}
    if settings["width"] is not None:
        facts["width_mm"] = settings["width"]
    if settings["ring"] is not None:
        facts["case_ring"] = settings["ring"]

    def mismatched_observation(call_id, arguments):
        event = dispatch(catalog, call_id, "get_stock", arguments)
        event["result"] = {**event["result"], "sku": "OTHER"}
        return event

    return tool_turn(catalog, facts, "demo", max_calls=settings["limit"],
                     remote_stock=mismatched_observation if settings["inventory"] == "mismatch" else None)
