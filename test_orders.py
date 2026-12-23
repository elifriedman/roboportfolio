import os
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi import HTTPException
from roboadvisor.client_api import Position, Stock

with patch.dict(os.environ, SESSION_SECRET="test"):
    from roboadvisor import web_server as web


class OrdersTest(unittest.TestCase):
    def setUp(self):
        self.account = SimpleNamespace(account_id="A", session=Mock(), usd_cash=100,
                                       usd_tradable_cash=None, update_cash_balances=Mock())
        self.orders = []
        self.account.session.get.return_value = {"orders": self.orders}
        self.activity = web._activity["A"] = web.OrderActivity()
        self.items = [SimpleNamespace(stock=SimpleNamespace(symbol=s, conid=i), shares_to_purchase=2)
                      for i, s in enumerate("XYZ")]
        self.plan = SimpleNamespace(investments=self.items)
        state = patch.dict(web.state, investments=self.plan, plan_cash=100, plan_id="test")
        state.start()
        self.addCleanup(state.stop)
        self.request = web.OrderRequest(live=True, plan_id="test")

    def test_partial_batch_and_delayed_fill(self):
        self.account.session.post.side_effect = [
            [{"order_id": "12", "order_status": "Submitted"}], {"error": "Rejected"}]
        rows = web.api_orders(self.request, self.account)["results"]
        self.assertEqual([r["status"] for r in rows], ["Submitted", "Failed", "Skipped"])
        self.assertIn("Rejected", rows[1]["message"])
        self.assertTrue(self.activity.refresh(self.account)["blocked"])
        with self.assertRaises(HTTPException):
            web.api_orders(self.request, self.account)
        self.orders.append(dict(acct="A", orderId=12, status="Submitted", filledQuantity=1,
                                remainingQuantity=1, totalSize=2, ticker="X"))
        snapshot = self.activity.refresh(self.account)
        self.assertEqual(len(snapshot["orders"]), 3)
        self.assertTrue(snapshot["blocked"])
        self.orders[0].update(status="Filled", filledQuantity=2, remainingQuantity=0)
        self.assertTrue(self.activity.refresh(self.account)["awaiting_cash"])
        self.account.usd_cash = 20
        self.assertFalse(self.activity.refresh(self.account)["blocked"])

    def test_new_pending_order_prevents_submission(self):
        self.orders.append(dict(acct="B", orderId=1, status="Submitted"))
        self.assertFalse(self.activity.refresh(self.account)["orders"])
        self.orders.append(dict(acct="A", orderId=2, status="PendingCancel"))
        with self.assertRaises(HTTPException):
            web.api_orders(self.request, self.account)
        self.account.session.post.assert_not_called()
        self.orders[-1]["status"] = "Cancelled"
        self.assertFalse(self.activity.refresh(self.account)["blocked"])

    def test_unknown_and_failed_snapshot(self):
        self.account.session.post.side_effect = TimeoutError()
        web.api_orders(self.request, self.account)
        self.assertTrue(self.activity.refresh(self.account)["blocked"])
        ref = self.account.session.post.call_args.kwargs["json_payload"]["orders"][0]["cOID"]
        self.orders.append(dict(acct="A", orderId=1, order_ref=ref, status="Rejected"))
        self.assertFalse(self.activity.refresh(self.account)["blocked"])
        self.account.session.get.return_value = {}
        self.assertTrue(self.activity.refresh(self.account)["error"])

    def test_simulation_and_cash_change(self):
        self.account.session.post.return_value = {"amount": 50}
        web.api_orders(web.OrderRequest(symbol="X"), self.account)
        self.assertTrue(self.account.session.post.call_args.args[0].endswith("/whatif"))
        self.assertFalse(self.activity.receipts)
        self.account.usd_tradable_cash = 0
        with self.assertRaises(HTTPException):
            web.api_orders(self.request, self.account)
        self.assertEqual(self.account.session.post.call_count, 1)

    def test_custom_budget_limits_plan_and_allows_submission(self):
        self.account.usd_cash = 200
        self.account.usd_tradable_cash = 100
        stock = Stock("X", conid=1, exchange="NYSE")
        stock.price = 40
        position = Position(stock, num_shares=0, allocation=1)

        def load_positions(path, portfolio, holdings):
            portfolio.add_position(position)
            return [position]

        allocation = [web.AllocationRow(stock="X", allocation=1)]
        with (patch.object(web, "read_allocation", return_value=allocation),
              patch.object(web.Portfolio, "stock_holdings", return_value=[]),
              patch.object(web.PlanReader, "update_portfolio", side_effect=load_positions),
              patch.object(Stock, "update_prices")):
            with self.assertRaises(HTTPException):
                web.api_portfolio(self.account, buy_budget=101)
            plan = web.api_portfolio(self.account, buy_budget=90)

        self.assertEqual(plan["positions"][0]["shares_to_purchase"], 2)
        self.assertEqual(plan["total_cost"], 80)
        self.assertEqual(plan["cash_after_purchase"], 120)

        self.account.session.post.return_value = [{"order_id": "12", "order_status": "Submitted"}]
        order = web.OrderRequest(live=True, plan_id=plan["plan_id"])
        self.assertEqual(web.api_orders(order, self.account)["results"][0]["status"], "Submitted")
