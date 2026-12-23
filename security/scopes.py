TOOL_SCOPES = {
    "product": {
        "get_product_detail",
        "compare_products",
        "search_products",
        "check_inventory",
        "search_by_image",
        "knowledge_search",
    },
    "order": {"list_my_orders", "get_order_detail", "get_logistics"},
    "technical": {"knowledge_search"},
    "aftersales": {"check_return_eligibility", "order_cases", "get_aftersales_status", "knowledge_search"},
}

TOOL_SCOPES["confirm"] = {
    "create_return_request",
    "create_exchange_request",
    "cancel_aftersales",
    "create_ticket",
}
