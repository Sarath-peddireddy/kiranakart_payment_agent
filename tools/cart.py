"""Cart reads. The cart is the single source of truth for amount and order_id."""
from __future__ import annotations

import sqlite3
import time


def order_id_for(user_id: str, version: int) -> str:
    return f"ord_{user_id}_{version}"


def live_cart(conn: sqlite3.Connection, user_id: str) -> dict | None:
    """Raw cart straight from the db (descriptions NOT wrapped). Used by guardrails and services."""
    cart = conn.execute("SELECT version FROM carts WHERE user_id = ?", (user_id,)).fetchone()
    if cart is None:
        return None
    rows = conn.execute(
        "SELECT item_id, name, description, unit_price, qty FROM cart_items WHERE user_id = ? ORDER BY item_id",
        (user_id,),
    ).fetchall()
    items = [
        {
            "name": r["name"],
            "qty": r["qty"],
            "unit_price": r["unit_price"],
            "line_total": r["unit_price"] * r["qty"],
            "description": r["description"],
        }
        for r in rows
    ]
    order_id = order_id_for(user_id, cart["version"])
    paid = conn.execute(
        "SELECT 1 FROM payment_intents WHERE order_id = ? AND status = 'paid' LIMIT 1", (order_id,)
    ).fetchone()
    return {
        "user_id": user_id,
        "order_id": order_id,
        "cart_version": cart["version"],
        "items": items,
        "cart_total": sum(i["line_total"] for i in items),
        "currency": "INR",
        "order_paid": bool(paid),
    }


def get_cart(conn: sqlite3.Connection, user_id: str) -> dict:
    """Tool: get_cart(user_id). Guardrails wrap descriptions before the result reaches the LLM."""
    cart = live_cart(conn, user_id)
    if cart is None:
        return {"ok": False, "error_code": "CART_NOT_FOUND", "reason": "No cart for this user."}
    return {"ok": True, **cart}


def dev_add_item(conn: sqlite3.Connection, user_id: str) -> dict:
    """DEV_MODE only: add an item and bump the cart version (changes order_id and total)."""
    conn.execute(
        "INSERT INTO cart_items(user_id, name, description, unit_price, qty) VALUES (?,?,?,?,1)",
        (user_id, "Extra Bananas (6)", "Added from dev panel.", 42),
    )
    conn.execute("UPDATE carts SET version = version + 1, updated_at = ? WHERE user_id = ?", (time.time(), user_id))
    return live_cart(conn, user_id)
