import asyncio
from collections import defaultdict
from uuid import uuid4
import csv
import math
import os
import re
import time
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Annotated, Optional
import uvicorn
from requests import RequestException as GatewayConnectionError
from uvicorn.config import LOGGING_CONFIG


from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from playwright.sync_api import Error as LoginBrowserError
from pydantic import BaseModel, Field
from starlette.middleware.sessions import SessionMiddleware

from roboadvisor.client_api import (
    Account,
    InvestmentPlanStrategy,
    Order,
    OrderException,
    Portfolio,
    PlanReader,
)
from roboadvisor.ibkr_session import IBKRSession, RequestException
from roboadvisor.initial_login import login_to_ibkr
from roboadvisor.order_activity import OrderActivity

SESSION_SECRET = os.getenv("SESSION_SECRET")
if not SESSION_SECRET:
    raise RuntimeError("SESSION_SECRET env var is required — generate one with: openssl rand -hex 32")

SESSION_TIMEOUT_SECONDS = int(float(os.getenv("SESSION_TIMEOUT_HOURS", "3")) * 3600)

ALLOCATION_PATH = Path("config/allocation.csv")
STATIC_DIR = Path(__file__).parent / "static"


app = FastAPI()
app.add_middleware(
    SessionMiddleware,
    secret_key=SESSION_SECRET,
    max_age=SESSION_TIMEOUT_SECONDS,
    same_site="strict",
    https_only=False,
)

# Single-user global state
_session = IBKRSession()
_activity = defaultdict(OrderActivity)
_account_lock = asyncio.Lock()
state: dict = {
    "account": None,
    "investments": None,
    "keepalive": None,
    "session_id": uuid4().hex,
}


# ── Pydantic models ───────────────────────────────────────────────────────────

class SelectAccountRequest(BaseModel):
    account_id: str


class ConvertILSRequest(BaseModel):
    amount: Optional[float] = None


class AllocationRow(BaseModel):
    stock: str
    allocation: float = Field(ge=0, le=1)


class LoginRequest(BaseModel):
    username: str
    password: str


class OrderRequest(BaseModel):
    plan_id: str | None = None
    live: bool = False
    symbol: Optional[str] = None


# ── Helpers ───────────────────────────────────────────────────────────────────

async def lock_account():
    async with _account_lock:
        yield


def require_auth(request: Request, _locked: None = Depends(lock_account)) -> None:
    if request.session.get("session_id") != state["session_id"]:
        request.session.clear()
        raise HTTPException(status_code=401, detail="Not authenticated")


def require_account(
    _: None = Depends(require_auth),
    expected_account_id: str | None = Header(default=None, alias="X-Account-Id"),
) -> Account:
    account = state["account"]
    if account is None:
        raise HTTPException(status_code=401, detail="No account selected")
    if expected_account_id is not None and expected_account_id != account.account_id:
        raise HTTPException(status_code=409, detail="The active account changed. Refresh the page to continue.")
    return account


# ── Auth & account routes ─────────────────────────────────────────────────────

def brokerage_authenticated() -> bool:
    try:
        status = _session.get("/iserver/auth/status", raise_on_error=False) or {}
    except GatewayConnectionError as exc:
        raise HTTPException(status_code=503, detail="IBKR gateway is unavailable") from exc
    if status.get("error_code") == 401:
        return False
    if not isinstance(status.get("authenticated"), bool):
        raise HTTPException(status_code=502, detail="Could not check the IBKR sign-in")
    return status["authenticated"] and status.get("connected") is True


@app.get("/api/auth-status", dependencies=[Depends(lock_account)])
def api_auth_status(request: Request):
    """Check the gateway before accepting a saved browser session."""
    authenticated = request.session.get("session_id") == state["session_id"]
    if not authenticated:
        request.session.clear()
    if authenticated and not brokerage_authenticated():
        request.session.clear()
        return {
            "authenticated": False,
            "account_selected": False,
            "account_id": None,
            "reason": "session_expired",
        }
    account = state["account"]
    account_selected = authenticated and bool(request.session.get("account_selected")) and account is not None
    return {
        "authenticated": authenticated,
        "account_selected": account_selected,
        "account_id": account.account_id if account_selected else None,
    }


@app.post("/api/login", dependencies=[Depends(lock_account)])
def api_login(req: LoginRequest, request: Request):
    """Log in to IBKR via Playwright using the provided credentials."""
    status = api_auth_status(request)
    if status["authenticated"]:
        return {
            "ok": True,
            "already_logged_in": True,
            "account_selected": status["account_selected"],
            "account_id": status["account_id"],
        }

    try:
        success = login_to_ibkr(req.username, req.password)
    except LoginBrowserError as exc:
        raise HTTPException(status_code=502, detail="Could not complete sign-in on the IBKR login page") from exc
    if not success:
        raise HTTPException(status_code=401, detail="Login failed — check credentials or approve the 2FA prompt")
    if not brokerage_authenticated():
        try:
            _session.post(
                "/iserver/auth/ssodh/init",
                json_payload={"publish": True, "compete": True},
            )
        except (RequestException, GatewayConnectionError) as exc:
            raise HTTPException(status_code=502, detail="IBKR could not start the brokerage session") from exc
        for _ in range(5):
            time.sleep(1)
            if brokerage_authenticated():
                break
        else:
            raise HTTPException(status_code=502, detail="IBKR did not confirm the brokerage session. Please try again.")

    state["account"] = None
    state["investments"] = None
    state["session_id"] = uuid4().hex
    request.session.update(session_id=state["session_id"], account_selected=False)
    return {"ok": True, "already_logged_in": False, "account_selected": False}


@app.post("/api/logout", dependencies=[Depends(lock_account)])
async def api_logout(request: Request):
    session_id = request.session.get("session_id")
    request.session.clear()
    if session_id != state["session_id"]:
        return {"ibkr_logged_out": True}

    state["session_id"] = uuid4().hex
    state["account"] = state["investments"] = None
    keepalive = state["keepalive"]
    if keepalive is not None:
        keepalive.cancel()
        state["keepalive"] = None
    state.pop("plan_id", None)
    state.pop("plan_cash", None)
    try:
        result = await asyncio.to_thread(_session.post, "/logout", timeout=10)
        logged_out = isinstance(result, dict) and result.get("status") is True
    except RequestException as exc:
        logged_out = exc.args[0].get("error_code") == 401
    except GatewayConnectionError:
        logged_out = False
    return {"ibkr_logged_out": logged_out}


async def keep_connection_alive(account: Account, session_id: str):
    while True:
        await asyncio.sleep(30)
        async with _account_lock:
            if session_id != state["session_id"]:
                return
            try:
                await asyncio.to_thread(account.session.post, "/tickle", timeout=10)
            except RequestException as exc:
                if exc.args[0].get("error_code") == 401:
                    return
            except GatewayConnectionError:
                pass


@app.get("/api/accounts")
def api_accounts(request: Request, _: None = Depends(require_auth)):
    """Return list of available IBKR accounts."""
    try:
        return _session.get("/portfolio/accounts")
    except RequestException as exc:
        if exc.args[0].get("error_code") == 401:
            request.session.clear()
            raise HTTPException(status_code=401, detail="Your IBKR session expired. Please log in again.") from None
        raise HTTPException(status_code=502, detail="Could not load accounts from IBKR") from None
    except GatewayConnectionError as exc:
        raise HTTPException(status_code=503, detail="IBKR gateway is unavailable") from exc


@app.post("/api/accounts/select", dependencies=[Depends(require_auth)])
async def api_select_account(req: SelectAccountRequest, request: Request):
    """Select an account and initialise the Account object."""
    account = Account(account_id=req.account_id, session=_session)
    await asyncio.to_thread(account.update_cash_balances)
    await asyncio.to_thread(account.set_account)
    keepalive = state["keepalive"]
    if keepalive is not None:
        keepalive.cancel()
    state["keepalive"] = asyncio.create_task(keep_connection_alive(account, state["session_id"]))
    state["account"] = account
    state["investments"] = None
    request.session["account_selected"] = True
    return {"ok": True}


# ── Cash routes ───────────────────────────────────────────────────────────────

@app.get("/api/cash")
def api_cash(account: Account = Depends(require_account)):
    account.update_cash_balances()
    return {
        "ils": account.ils_cash,
        "usd": account.usd_cash,
        "usd_tradable": account.usd_tradable_cash,
    }


@app.post("/api/convert-ils")
def api_convert_ils(req: ConvertILSRequest, account: Account = Depends(require_account)):
    account.update_cash_balances()
    if req.amount is None:
        account.convert_all_ils_to_usd()
    else:
        account.convert_to_usd(req.amount)
    return {"ok": True}


# ── Allocation routes ─────────────────────────────────────────────────────────

def account_allocation_path(account: Account, *, use_default: bool = True) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", account.account_id):
        raise HTTPException(status_code=400, detail="Invalid account ID")
    path = ALLOCATION_PATH.parent / "allocations" / f"{account.account_id}.csv"
    if use_default and not path.exists():
        return ALLOCATION_PATH
    return path


def read_allocation(path: Path) -> list[AllocationRow]:
    if not path.exists():
        return []
    with path.open(newline="") as file:
        return [AllocationRow(**row) for row in csv.DictReader(file)]


@app.get("/api/allocation")
def api_get_allocation(account: Account = Depends(require_account)):
    return read_allocation(account_allocation_path(account))


@app.put("/api/allocation")
def api_put_allocation(rows: list[AllocationRow], account: Account = Depends(require_account)):
    symbols = [row.stock.strip().upper() for row in rows]
    if not all(symbols) or len(set(symbols)) != len(symbols):
        raise HTTPException(status_code=400, detail="Enter a unique stock ticker for each allocation row")
    total = sum(r.allocation for r in rows)
    if not math.isclose(total, 1.0, abs_tol=0.001):
        raise HTTPException(
            status_code=400,
            detail=f"Allocations must sum to 1.0, got {total:.4f}",
        )
    path = account_allocation_path(account, use_default=False)
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", dir=path.parent, newline="", delete=False) as file:
        temporary_path = Path(file.name)
        try:
            writer = csv.writer(file)
            writer.writerow(["stock", "allocation"])
            writer.writerows((symbol, row.allocation) for symbol, row in zip(symbols, rows))
            file.close()
            temporary_path.replace(path)
        finally:
            temporary_path.unlink(missing_ok=True)
    state["investments"] = None
    return {"ok": True}


# ── Portfolio route ───────────────────────────────────────────────────────────

def other_stock_positions(holdings: list[dict], portfolio: Portfolio) -> list[dict]:
    target_conids = {str(position.stock.conid) for position in portfolio.positions}
    usd_rates = {"USD": 1.0}
    positions_by_conid = {}
    for holding in holdings:
        conid = str(holding["conid"])
        if conid in target_conids or holding["position"] == 0:
            continue
        currency = holding["currency"]
        if currency not in usd_rates:
            rate = portfolio.session.get("/iserver/exchangerate", params={"source": currency, "target": "USD"})["rate"]
            if not math.isfinite(rate) or rate <= 0:
                raise HTTPException(status_code=502, detail=f"No USD exchange rate for {currency}")
            usd_rates[currency] = rate
        row = positions_by_conid.setdefault(conid, {
            "symbol": holding.get("ticker") or holding["contractDesc"],
            "is_other": True,
            "price": holding["mktPrice"] * usd_rates[currency],
            "num_shares": 0,
            "current_value": 0,
            "planned_value": 0,
            "ideal_pct": 0,
            "shares_desired": 0,
            "shares_to_purchase": 0,
            "value_to_purchase": 0,
        })
        value = holding["mktValue"] * usd_rates[currency]
        row["num_shares"] += holding["position"]
        row["current_value"] += value
        row["planned_value"] += value
    return list(positions_by_conid.values())


def purchase_budget(account):
    tradable = account.usd_tradable_cash
    return max(0, account.usd_cash if tradable is None else min(account.usd_cash, tradable))


@app.get("/api/portfolio")
def api_portfolio(
    account: Account = Depends(require_account),
    include_other_stocks: bool = False,
    buy_budget: Annotated[float | None, Query(ge=0, allow_inf_nan=False)] = None,
):
    account.update_cash_balances()

    available_cash = purchase_budget(account)
    if buy_budget is not None and buy_budget > available_cash:
        raise HTTPException(400, f"Buy budget cannot exceed available USD cash of ${available_cash:,.2f}.")
    activity = _activity[account.account_id].refresh(account)
    budget = available_cash if buy_budget is None else buy_budget
    if activity["blocked"]:
        budget = 0
    portfolio = Portfolio(account_id=account.account_id, session=account.session)
    path = account_allocation_path(account)
    has_allocation = any(row.allocation > 0 for row in read_allocation(path))
    holdings = list(portfolio.stock_holdings(account.account_id)) if has_allocation or include_other_stocks else []
    strategy = None
    if has_allocation:
        investments = PlanReader.update_portfolio(str(path), portfolio, holdings)
        strategy = InvestmentPlanStrategy(
            account_id=account.account_id, investments=investments
        ).run(portfolio=portfolio, cash_available=budget)

    positions = []
    for pos in portfolio.positions:
        if pos.stock.price is None:
            raise ValueError(f"Could not get stock price for {pos.stock.price}")
        current_value = pos.market_value
        planned_value = current_value + pos.shares_to_purchase * pos.stock.price
        positions.append({
            "symbol": pos.stock.symbol,
            "price": pos.stock.price,
            "num_shares": pos.num_shares,
            "current_value": current_value,
            "ideal_pct": pos.allocation,
            "shares_desired": pos.shares_desired,
            "shares_to_purchase": pos.shares_to_purchase,
            "value_to_purchase": pos.value_to_purchase,
            "planned_value": planned_value,
        })

    target_total = sum(row["current_value"] for row in positions) + account.usd_cash
    if include_other_stocks:
        positions.extend(other_stock_positions(holdings, portfolio))
    total_invested = sum(row["current_value"] for row in positions)
    grand_total = total_invested + account.usd_cash
    for row in positions:
        row["current_pct"] = row["current_value"] / grand_total if grand_total > 0 else 0
        row["planned_pct"] = row["planned_value"] / grand_total if grand_total > 0 else 0
    state["investments"] = strategy if not activity["blocked"] else None
    state["plan_id"] = uuid4().hex
    state["plan_cash"] = available_cash

    total_cost = math.fsum(row["shares_to_purchase"] * row["price"] for row in positions
                           if row["shares_to_purchase"] > 0)

    return {
        "budget": budget,
        "available_cash": available_cash,
        "total_cost": total_cost,
        "cash_after_purchase": account.usd_cash - total_cost,
        "activity": activity,
        "plan_id": state["plan_id"],
        "total_invested": total_invested,
        "total_with_cash": grand_total,
        "target_total": target_total,
        "usd_cash": account.usd_cash,
        "positions": positions,
    }


# ── Orders route ──────────────────────────────────────────────────────────────

@app.get("/api/orders")
def api_order_status(account: Account = Depends(require_account)):
    return _activity[account.account_id].refresh(account)


@app.post("/api/orders")
def api_orders(req: OrderRequest, account: Account = Depends(require_account)):
    strategy = state["investments"]
    if strategy is None or (req.live and req.plan_id != state.get("plan_id")):
        raise HTTPException(409, "Plan expired. Refresh the portfolio before buying.")
    items = [i for i in strategy.investments if i.shares_to_purchase > 0
             and (req.symbol is None or i.stock.symbol == req.symbol)]
    if not items:
        raise HTTPException(400, "No shares to purchase.")
    if req.live:
        state["investments"] = None
        account.update_cash_balances()
        activity = _activity[account.account_id]
        reason = activity.refresh(account)["blocked"]
        if reason or purchase_budget(account) != state["plan_cash"]:
            raise HTTPException(409, reason or "Cash changed. Review the refreshed plan.")
        return {"results": activity.submit(account, items)}

    order = Order(account.account_id)
    order.session = account.session
    try:
        return {"results": [order.order(order.make_order("BUY", i.stock, i.shares_to_purchase),
                                        live=False) for i in items]}
    except OrderException as exc:
        raise HTTPException(502, str(exc)) from exc


# ── Static files ──────────────────────────────────────────────────────────────
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
def index():
    return FileResponse(str(STATIC_DIR / "index.html"))


LOGGING_CONFIG["formatters"]["default"]["fmt"] = "%(levelprefix)s %(asctime)s %(message)s"
LOGGING_CONFIG["formatters"]["access"]["fmt"] = '%(levelprefix)s %(asctime)s %(client_addr)s - "%(request_line)s" %(status_code)s'

if __name__ == "__main__":
    uvicorn.run(app)
