import os
import asyncio
import logging
import urllib.request
import json
from typing import Dict, Any, Optional
from polymarket import AsyncSecureClient, RelayerApiKey

try:
    from . import config
    from . import db
    from . import notifier
except (ImportError, ValueError):
    import config
    import db
    import notifier

logger = logging.getLogger("executor")

def calculate_dynamic_stake(equity: float) -> float:
    raw_stake = equity * config.RISK_FRACTION
    safe_stake = max(config.MIN_STAKE_USD, min(raw_stake, config.MAX_STAKE_USD))
    return round(safe_stake, 2)

async def get_live_portfolio_balance(live_client: Optional[AsyncSecureClient] = None) -> Dict[str, float]:
    """
    Fetches real mark-to-market balances directly from CLOB & Data API.
    Guarantees:
      1. Zero unit scaling traps (always explicit 1e6 scaling on CLOB raw int).
      2. Available cash accounts for capital locked in resting open orders.
      3. Open positions valued at current market mark-to-market value.
      4. Safe fallback to local DB ledger in DRY_RUN or if network fails.
    """
    if config.DRY_RUN:
        db_cash = db.get_cash_balance()
        db_eq = db.get_portfolio_equity()
        return {
            "cash": db_cash,
            "locked_orders": 0.0,
            "free_cash": db_cash,
            "positions_value": max(0.0, db_eq - db_cash),
            "equity": db_eq,
            "source": "dry_run_db"
        }

    try:
        if live_client is None:
            live_client = await get_live_client()
        if live_client is None:
            raise ValueError("No live client available")

        # 1. Total collateral held in proxy wallet on Polymarket (USDC.e)
        bal = await live_client.get_balance_allowance(asset_type="COLLATERAL")
        total_cash = float(bal.balance) / 1e6

        # 2. Subtract capital locked in active resting maker limit orders
        locked_cash = 0.0
        try:
            order_page = live_client.list_wallet_open_orders().first_page()
            if hasattr(order_page, "__await__"):
                order_page = await order_page
            orders = list(getattr(order_page, "items", []))
            for o in orders:
                if str(getattr(o, "side", "")).upper() == "BUY":
                    orig = float(getattr(o, "original_size", 0.0))
                    matched = float(getattr(o, "size_matched", 0.0))
                    p = float(getattr(o, "price", 0.0))
                    remaining = max(0.0, orig - matched)
                    locked_cash += remaining * p
        except Exception as oe:
            logger.warning(f"Could not compute locked order capital: {oe}")

        free_cash = max(0.0, total_cash - locked_cash)

        # 3. Mark-to-market value of open positions from Data API
        positions_val = 0.0
        try:
            user = config.POLYMARKET_WALLET_ADDRESS
            url = f"https://data-api.polymarket.com/v2/positions?user={user}"
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Polybot/1.0)"})
            loop = asyncio.get_running_loop()
            def fetch_pos():
                with urllib.request.urlopen(req, timeout=10) as r:
                    return json.loads(r.read().decode()).get("data", [])
            data = await loop.run_in_executor(None, fetch_pos)
            for p in data:
                if p.get("status") == "OPEN":
                    cv = p.get("current_value")
                    if cv is not None:
                        positions_val += float(cv)
                    else:
                        sz = float(p.get("current_size", 0.0))
                        px = float(p.get("current_price", 0.0))
                        positions_val += sz * px
        except Exception as pe:
            logger.warning(f"Could not fetch MTM position values: {pe}")

        true_equity = total_cash + positions_val

        # Auto-reconcile internal DB cash so ledger doesn't drift permanently
        try:
            current_db_cash = db.get_cash_balance()
            if abs(current_db_cash - total_cash) > 1.0:
                logger.info(f"Reconciling DB ledger cash with on-chain collateral: DB={current_db_cash:.2f} -> Chain={total_cash:.2f} USD")
                db.update_cash_balance(round(total_cash, 2))
        except Exception as re_err:
            logger.warning(f"Failed to auto-sync DB cash: {re_err}")

        return {
            "cash": round(total_cash, 2),
            "locked_orders": round(locked_cash, 2),
            "free_cash": round(free_cash, 2),
            "positions_value": round(positions_val, 2),
            "equity": round(true_equity, 2),
            "source": "onchain_clob"
        }

    except Exception as e:
        logger.error(f"Live balance evaluation failed ({e}). Falling back safely to local DB ledger.")
        db_cash = db.get_cash_balance()
        db_eq = db.get_portfolio_equity()
        return {
            "cash": db_cash,
            "locked_orders": 0.0,
            "free_cash": db_cash,
            "positions_value": max(0.0, db_eq - db_cash),
            "equity": db_eq,
            "source": "db_fallback"
        }

async def get_live_client() -> Optional[AsyncSecureClient]:
    if config.DRY_RUN:
        return None
    if not (config.SIGNER_PRIVATE_KEY and config.POLYMARKET_WALLET_ADDRESS):
        raise ValueError("Live execution requires SIGNER_PRIVATE_KEY and POLYMARKET_WALLET_ADDRESS in .env")

    kwargs = {
        "private_key": config.SIGNER_PRIVATE_KEY,
        "wallet": config.POLYMARKET_WALLET_ADDRESS,
        "environment": config.polymarket_environment(),
    }
    if config.POLYMARKET_RELAYER_API_KEY and config.POLYMARKET_RELAYER_API_KEY_ADDRESS:
        kwargs["api_key"] = RelayerApiKey(
            key=config.POLYMARKET_RELAYER_API_KEY,
            address=config.POLYMARKET_RELAYER_API_KEY_ADDRESS,
        )
    return await AsyncSecureClient.create(**kwargs)

async def execute_trade(candidate: Dict[str, Any], live_client: Optional[AsyncSecureClient] = None) -> Optional[int]:
    market_id = candidate["market_id"]
    event_id = candidate["event_id"]
    
    # 0. Live Balance & Hard Circuit Breakers
    balance_state = await get_live_portfolio_balance(live_client)
    equity = balance_state["equity"]
    free_cash = balance_state["free_cash"]
    
    peak = db.get_peak_equity()
    if peak > 0:
        drawdown = (peak - equity) / peak
        if drawdown >= config.CIRCUIT_BREAKER_MAX_DRAWDOWN:
            logger.critical(
                f"[CIRCUIT BREAKER ACTIVE] Drawdown {drawdown*100:.1f}% >= threshold {config.CIRCUIT_BREAKER_MAX_DRAWDOWN*100:.1f}%. "
                f"Peak: {peak:.2f} USD, Current: {equity:.2f} USD. Halting new trades!"
            )
            await notifier.notify_circuit_breaker(
                reason=f"Drawdown {drawdown*100:.1f}% >= {config.CIRCUIT_BREAKER_MAX_DRAWDOWN*100:.0f}%",
                details=f"Peak: {peak:.2f} USD, Current: {equity:.2f} USD"
            )
            return None

    loss_streak = db.get_consecutive_losses()
    if loss_streak >= config.CIRCUIT_BREAKER_MAX_CONSECUTIVE_LOSSES:
        logger.critical(
            f"[CIRCUIT BREAKER ACTIVE] Consecutive losses {loss_streak} >= limit {config.CIRCUIT_BREAKER_MAX_CONSECUTIVE_LOSSES}. "
            f"Halting new trades!"
        )
        await notifier.notify_circuit_breaker(
            reason=f"Loss streak of {loss_streak} hit limit {config.CIRCUIT_BREAKER_MAX_CONSECUTIVE_LOSSES}",
            details="Trading halted automatically."
        )
        return None

    # 1. Capacity & event risk checks
    open_count = db.get_open_positions_count()
    if open_count >= config.MAX_OPEN_POSITIONS:
        logger.info(f"Skipping {market_id}: Max open positions reached ({open_count}/{config.MAX_OPEN_POSITIONS})")
        return None

    event_open = db.get_event_open_count(event_id)
    if event_open >= config.MAX_POSITIONS_PER_EVENT:
        logger.info(f"Skipping {market_id}: Max open positions for event {event_id} reached ({event_open}/{config.MAX_POSITIONS_PER_EVENT})")
        return None

    # 2. Bankroll & stake sizing (2.0% dynamic Quarter-Kelly, checked against free uncommitted cash)
    stake = calculate_dynamic_stake(equity)

    if free_cash < stake:
        logger.warning(f"Skipping {market_id}: Insufficient free cash ({free_cash:.2f} USD < {stake:.2f} USD, locked in orders={balance_state['locked_orders']:.2f} USD)")
        return None

    # Entry target price: Best Bid (maker order)
    # If best_bid is 0, fall back to best_ask
    entry_price = candidate["best_bid"] if candidate["best_bid"] > 0 else candidate["best_ask"]
    if entry_price <= 0:
        logger.warning(f"Invalid entry price for {market_id}: {entry_price}")
        return None

    shares = round(stake / entry_price, 2)
    if shares < 1.0:
        logger.warning(f"Skipping {market_id}: Calculated shares ({shares}) below minimum order unit 1.0")
        return None

    token_id = candidate["token_id"]

    # 3. Execution routing
    if config.DRY_RUN:
        logger.info(f"[DRY-RUN] Placing simulated Maker Limit BUY on {candidate['series']}: {candidate['question']}")
        logger.info(f"          Stake: {stake:.2f} USD @ {entry_price:.3f} | Shares: {shares} | Cash remaining: {cash - stake:.2f} USD")
        trade_id = db.record_trade(
            market_id=market_id,
            event_id=event_id,
            question=candidate["question"],
            series=candidate["series"],
            outcome_name=candidate["outcome_name"],
            token_id=token_id,
            stake_usd=stake,
            entry_price=entry_price,
            shares=shares,
            is_dry_run=True
        )
        await notifier.notify_order(
            candidate=candidate,
            stake=stake,
            entry_price=entry_price,
            shares=shares,
            is_dry_run=True
        )
        return trade_id
    else:
        if live_client is None:
            live_client = await get_live_client()
        logger.info(f"[LIVE] Submitting Maker Limit Order to CLOB for {candidate['question']}...")
        try:
            # Place limit order at best bid
            resp = await live_client.place_limit_order(
                asset_id=token_id,
                side="BUY",
                price=str(round(entry_price, 3)),
                size=str(int(shares))
            )
            if resp.ok:
                logger.info(f"[LIVE] Order accepted by CLOB! OrderID: {resp.order_id}, Status: {resp.status}")
                trade_id = db.record_trade(
                    market_id=market_id,
                    event_id=event_id,
                    question=candidate["question"],
                    series=candidate["series"],
                    outcome_name=candidate["outcome_name"],
                    token_id=token_id,
                    stake_usd=stake,
                    entry_price=entry_price,
                    shares=shares,
                    is_dry_run=False,
                    order_id=str(getattr(resp, 'order_id', '') or '')
                )
                await notifier.notify_order(
                    candidate=candidate,
                    stake=stake,
                    entry_price=entry_price,
                    shares=shares,
                    is_dry_run=False,
                    order_id=str(getattr(resp, 'order_id', '') or '')
                )
                return trade_id
            else:
                logger.error(f"[LIVE] Order rejected: {resp.code} - {resp.message}")
                return None
        except Exception as e:
            logger.error(f"[LIVE] Error placing order: {e}")
            return None

async def check_and_settle_trades(public_client):
    open_trades = db.get_open_trades()
    if not open_trades:
        return

    logger.info(f"Checking settlement status for {len(open_trades)} open positions...")
    import httpx
    for t in open_trades:
        market_id = t["market_id"]
        token_id = t.get("token_id", "")
        resolved = False
        won = False

        # Method 1: Try public_client Gamma market lookup
        try:
            m = await public_client.get_market(market_id=market_id)
            if m and getattr(m, 'state', None) and m.state.closed:
                resolved = True
                p_yes = float(getattr(m.outcomes.yes, 'price', 0.0) or 0.0)
                # Over / Yes wins if p_yes > 0.5; Under / No wins if p_yes <= 0.5
                won = (p_yes > 0.5) if t["outcome_name"] in ("Yes", "Over") else (p_yes <= 0.5)
        except Exception as e:
            logger.debug(f"Gamma check failed for market {market_id}: {e}")

        # Method 2: Robust CLOB token fallback (handles condition/resolution direct)
        if not resolved and token_id:
            try:
                async with httpx.AsyncClient(timeout=8.0) as http_c:
                    r1 = await http_c.get(f"https://clob.polymarket.com/markets-by-token/{token_id}")
                    if r1.status_code == 200:
                        cid = r1.json().get("condition_id")
                        r2 = await http_c.get(f"https://clob.polymarket.com/markets/{cid}")
                        if r2.status_code == 200:
                            m_clob = r2.json()
                            if m_clob.get("closed"):
                                resolved = True
                                for tok in m_clob.get("tokens", []):
                                    if tok.get("token_id") == token_id:
                                        won = bool(tok.get("winner", False))
                                        break
            except Exception as e:
                logger.debug(f"CLOB settlement fallback error for token {token_id}: {e}")

        if resolved:
            outcome_label = "WON" if won else "LOST"
            logger.info(f"Position {t['id']} ({t['question']}) resolved: {outcome_label}")
            db.settle_trade(trade_id=t["id"], won=won)
            payout = t["shares"] * 1.0 if won else 0.0
            pnl = payout - t["stake_usd"]
            new_cash = db.get_cash_balance()
            await notifier.notify_settlement(
                trade=t,
                won=won,
                payout=payout,
                pnl=pnl,
                new_cash=new_cash
            )

async def cancel_stale_prematch_orders(live_client, public_client=None):
    """
    Sweeps open maker limit orders.
    Cancels unfilled orders if kickoff is within CANCEL_UNFILLED_HOURS_TO_KICKOFF (e.g. 90m)
    to prevent adverse selection when lineups drop or odds shift.
    """
    if config.DRY_RUN or live_client is None:
        return

    logger.info("Checking open maker orders for pre-kickoff cancellation sweep...")
    from datetime import datetime, timezone
    import httpx

    try:
        open_orders = live_client.list_open_orders()
        now = datetime.now(timezone.utc)
        cancel_cutoff_hours = config.CANCEL_UNFILLED_HOURS_TO_KICKOFF

        async for order in open_orders.iter_items():
            order_id = getattr(order, 'id', None)
            token_id = getattr(order, 'asset_id', None)
            if not order_id or not token_id:
                continue

            price = float(getattr(order, 'price', 0.0) or 0.0)
            orig_size = float(getattr(order, 'original_size', 0.0) or 0.0)
            matched = float(getattr(order, 'size_matched', 0.0) or 0.0)
            remaining_shares = int(orig_size - matched)

            if remaining_shares <= 0:
                continue

            # Query CLOB market metadata for game start time
            try:
                async with httpx.AsyncClient(timeout=8.0) as http_c:
                    r1 = await http_c.get(f"https://clob.polymarket.com/markets-by-token/{token_id}")
                    if r1.status_code != 200:
                        continue
                    cid = r1.json().get("condition_id")
                    r2 = await http_c.get(f"https://clob.polymarket.com/markets/{cid}")
                    if r2.status_code != 200:
                        continue
                    m_data = r2.json()

                question = m_data.get("question", "Soccer Match")
                outcome_name = getattr(order, 'outcome', 'Over') or 'Over'
                start_iso = m_data.get("game_start_time") or m_data.get("end_date_iso")
                is_closed = m_data.get("closed", False)

                should_cancel = False
                reason = ""

                if is_closed:
                    should_cancel = True
                    reason = "Market already closed/resolved"
                elif start_iso:
                    kickoff = datetime.fromisoformat(start_iso.replace("Z", "+00:00"))
                    hours_to_kick = (kickoff - now).total_seconds() / 3600.0
                    if hours_to_kick <= cancel_cutoff_hours:
                        should_cancel = True
                        if hours_to_kick <= 0:
                            reason = f"Match already started ({abs(hours_to_kick):.1f}h ago)"
                        else:
                            reason = f"Kickoff in {hours_to_kick*60:.0f} mins (within {cancel_cutoff_hours*60:.0f}m cutoff)"

                if should_cancel:
                    logger.warning(f"Cancelling stale order {order_id} for {question}: {reason}")
                    cancel_resp = await live_client.cancel_order(order_id=order_id)
                    logger.info(f"Order {order_id} cancellation response: {cancel_resp}")
                    await notifier.notify_order_cancelled(
                        match_title=question,
                        outcome_name=outcome_name,
                        shares=remaining_shares,
                        price=price,
                        reason=reason
                    )
            except Exception as e:
                logger.error(f"Error inspecting/cancelling order {order_id}: {e}")
    except Exception as e:
        logger.error(f"Error in cancel_stale_prematch_orders sweep: {e}")
