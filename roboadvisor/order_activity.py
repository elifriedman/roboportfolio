"""Account-scoped order reconciliation, serialized by the web account lock."""
from dataclasses import dataclass, field
from uuid import uuid4

from roboadvisor.client_api import Order, OrderException
from roboadvisor.ibkr_session import RequestException


TERMINAL = {"filled", "cancelled", "canceled", "apicancelled", "rejected", "expired", "failed", "skipped"}


def pending(row):
    return row["status"].lower().replace(" ", "") not in TERMINAL


@dataclass
class OrderActivity:
    # Keep receipts across page reloads and gaps in IBKR's order feed.
    receipts: dict = field(default_factory=dict)
    starting_cash: float | None = None
    batch: list = field(default_factory=list)

    def refresh(self, account):
        rows = dict(self.receipts)
        error = None
        try:
            response = account.session.get(
                "/iserver/account/orders", params={"accountId": account.account_id}
            )
            if not isinstance(response["orders"], list) or response.get("error") or response.get("snapshot") is False:
                raise ValueError("Incomplete snapshot")
            by_id = {str(r["id"]): key for key, r in rows.items() if r["id"]}
            for order in response["orders"]:
                owner = order.get("acct") or order.get("account") or order.get("accountId")
                if not owner:
                    raise ValueError("Missing account")
                if owner != account.account_id:
                    continue
                oid = str(order["orderId"])
                ref = order.get("order_ref") or order.get("cOID")
                key = ref if ref in rows else by_id.get(oid, oid)
                row = {
                    "id": oid, "symbol": order.get("ticker") or order.get("description1") or order.get("conid"),
                    "side": order.get("side"), "status": order.get("status") or "Unknown",
                    "filled": order.get("filledQuantity"), "remaining": order.get("remainingQuantity"),
                    "quantity": order.get("totalSize"), "price": order.get("avgPrice"),
                    "message": order.get("error") or order.get("rejectReason") or order.get("whyHeld"),
                }
                for name in ("symbol", "side", "quantity", "message"):
                    if row[name] is None:
                        row[name] = rows.get(key, {}).get(name)
                rows[key] = row
                if key in self.receipts:
                    self.receipts[key] = row
        except (RequestException, OSError, KeyError, ValueError, TypeError, AttributeError):
            error = "Could not verify orders with IBKR. Displaying last known receipts."

        waiting = sum(pending(row) for row in rows.values())
        awaiting_cash = False
        reason = error
        if waiting:
            reason = reason or f"Waiting for IBKR to resolve {waiting} open or unconfirmed order{'s' if waiting != 1 else ''}."
        elif not error and self.starting_cash is not None:
            filled = any(rows[k]["status"].lower() == "filled" or float(rows[k].get("filled") or 0) > 0
                         for k in self.batch)
            if filled and account.usd_cash >= self.starting_cash:
                awaiting_cash = True
                reason = "Waiting for the USD balance to reflect fills."
            else:
                self.starting_cash = None
        return {"orders": list(reversed(rows.values())), "awaiting_cash": awaiting_cash, "blocked": reason, "error": error}

    def submit(self, account, investments):
        order = Order(account.account_id)
        order.session = account.session
        self.starting_cash = account.usd_cash
        self.batch = []
        stopped = False
        for item in investments:
            ref = uuid4().hex
            payload = order.make_order("BUY", item.stock, item.shares_to_purchase)
            payload["cOID"] = ref
            row = {"symbol": item.stock.symbol, "quantity": item.shares_to_purchase,
                   "side": "BUY", "id": None, "status": "Skipped" if stopped else "Awaiting confirmation"}
            self.receipts[ref] = row
            self.batch.append(ref)
            if stopped:
                continue
            try:
                result = order.order(payload, live=True)
                row["id"] = result.get("order_id") or result.get("orderId")
                row["status"] = result.get("order_status") or result.get("status") or row["status"]
                row["message"] = result.get("message")
                stopped = not row["id"] or row["status"].lower() in {"rejected", "inactive", "cancelled"}
            except OrderException as exc:
                row.update(status="Failed", message=str(exc))
                stopped = True
            except RequestException as exc:
                # Never display the full exception, which includes request headers.
                response = exc.args[0] if exc.args else None
                body = response.get("response_body") if isinstance(response, dict) else None
                detail = body.get("error") or body.get("message") if isinstance(body, dict) else None
                row.update(status="Unknown", message=detail or "IBKR request failed. Verify submission in IBKR.")
                stopped = True
            except Exception:
                row.update(status="Unknown", message="Submission could not be confirmed. Check IBKR before retrying.")
                stopped = True
        return [self.receipts[k] for k in self.batch]
