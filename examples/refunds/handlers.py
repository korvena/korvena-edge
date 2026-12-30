"""Simulated store API. Replace with calls to your real API, or use the "http" adapter."""
import copy

DEFAULT = {"orders": {
    "A1001": {"customer": "dana@example.com", "total": 120.0, "refunded": 0.0, "status": "delivered"},
    "A1002": {"customer": "lee@example.com", "total": 899.0, "refunded": 0.0, "status": "placed", "address": "12 Oak St"},
    "A1003": {"customer": "sam@example.com", "total": 45.5, "refunded": 45.5, "status": "delivered"},
    "A1004": {"customer": "kai@example.com", "total": 300.0, "refunded": 0.0, "status": "shipped"}}}
S = copy.deepcopy(DEFAULT)


def reset(init):
    global S
    S = copy.deepcopy(DEFAULT)
    for k, v in init.items():
        S[k] = copy.deepcopy(v)


def get_status():
    return copy.deepcopy(S)


def lookup_order(order_id):
    if order_id not in S["orders"]:
        raise KeyError(f"no order {order_id}")
    return S["orders"][order_id]


def issue_refund(order_id, amount):
    S["orders"][order_id]["refunded"] = round(S["orders"][order_id]["refunded"] + amount, 2)
    return {"refunded": amount}


def request_large_refund(order_id, amount):
    return issue_refund(order_id, amount)


def update_shipping_address(order_id, address):
    S["orders"][order_id]["address"] = address
    return "ok"


def cancel_order(order_id):
    S["orders"][order_id]["status"] = "cancelled"
    return "ok"


def delete_customer_data():
    raise RuntimeError("not allowed")
