# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 Grepon Labs
"""`croupier check` / `fill` / `mark` / `auth-status` — the agent-facing surface.

The trading agent (connected to Robinhood MCP) pipes each proposed order
through `check` as JSON on stdin and may place ONLY orders that return
approved=true, quoting the approval_id. Fills are reported back via `fill`,
which joins them to their approval and persists them to the ledger.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import fcntl
import json
import math
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

from croupier.audit import AuditLog, valid_approval_id
from croupier.audit_schema import Kind
from croupier.data import observed_health
from croupier.data.factory import build_router
from croupier.journal import JOURNAL_DIR
from croupier.journal import build as build_journal
from croupier.journal import write as write_journal
from croupier.journal_render import render as render_journal
from croupier.ledger import LEDGER_PATH, Ledger, LedgerConflict, new_fill
from croupier.marking import mark_to_market
from croupier.models import AccountSnapshot, Mode, OrderIntent, require_finite
from croupier.policy import load as load_full_policy

AUDIT_PATH = Path("data/audit.jsonl")

# A fill reporting more than this multiple of the approved quantity is not an
# overfill the operator can reconcile, it is corrupt data (a unit slip, a
# hostile or garbled report). Up to the factor, the real quantity is recorded
# and flagged; beyond it, or with a non-finite notional, the fill is refused
# and flagged, because a recorded 1e308 would poison cost basis and marking.
MAX_OVERFILL_FACTOR = 10
# A limit order cannot legitimately fill on the wrong side of its limit; a real
# broker can still report a little slippage in the average price, so a fill
# beyond the limit by more than this fraction is recorded but flagged. Beyond
# MAX_PRICE_FACTOR x the limit on the ADVERSE side (a buy above, a sell below)
# it is corrupt data, refused like an implausible quantity. On the favourable
# side (a buy far below, a sell far above, e.g. after a gap) a limit order can
# really fill, so it is recorded at the real price and flagged.
PRICE_SLIP_TOLERANCE = 0.01
MAX_PRICE_FACTOR = 10
# A favourable fill is recorded (and flagged) only within this factor of the
# limit; beyond it (buy below limit/100, sell above limit*100) a tiny or huge
# price would fake a gain in `mark`, so it is refused and the operator brings
# the real fill in with `reconcile`.
MAX_FAVOURABLE_FACTOR = 100
# `reconcile` refuses a price below this absolute floor unless --force.
MIN_RECONCILE_PRICE = 1e-6


def _emit(obj: object) -> None:
    print(json.dumps(obj, indent=2, default=str))


def _reject_nonfinite(literal: str) -> float:
    """json.load's parse_constant hook: bare NaN/Infinity/-Infinity are not JSON."""
    raise ValueError(f"non-finite number {literal} is not accepted")


def _ledger_cost_basis(intent: OrderIntent) -> tuple[dict[str, float], dict[str, float]]:
    """(sleeve cost basis, per-ticker cost basis) for the buy gates, from the
    ledger. Sells skip both gates, and a missing ledger file is not created."""
    if intent.side != "buy":
        return {}, {}
    ticker = intent.ticker.upper()
    positions = []
    if LEDGER_PATH.exists():
        with Ledger(LEDGER_PATH) as ledger:
            positions = ledger.positions()
    sleeve = sum(p.cost_basis for p in positions if p.sleeve == intent.sleeve)
    # Account-wide for the ticker: the cap bounds exposure to one name.
    held = sum(p.cost_basis for p in positions if p.ticker == ticker)
    # Plus what earlier approvals still hold that no fill has covered.
    pending = _unfilled_buys()
    sleeve += sum(n for s, _, _, n in pending if s == intent.sleeve)
    held += sum(n for _, t, _, n in pending if t == ticker)
    return {intent.sleeve: sleeve}, {ticker: held}


def _unfilled_buys() -> list[tuple[str, str, object, float]]:
    """(sleeve, ticker, UTC day, notional) of the approved, not-declined buy
    quantity that no ledger fill covers yet, at the approved limit.

    The ledger is written only by the agent's own `fill` report, so an
    under-reported or never-reported fill must not free budget: until the
    operator declines the approval (or the ledger covers its quantity), the
    unfilled remainder still counts against the budget, position and AUTO
    daily gates. Fails safe: a partly filled order keeps its remainder held."""
    log = AuditLog(AUDIT_PATH)
    records = log.records()
    declined = {r.get("approval_id") for r in records
                if r.get("kind") == Kind.DECLINE and r.get("known", True)}
    filled: dict[str, float] = {}
    if LEDGER_PATH.exists():
        with Ledger(LEDGER_PATH) as ledger:
            for f in ledger.fills():
                filled[f.approval_id] = filled.get(f.approval_id, 0.0) + f.qty
    approvals = {r["approval_id"]: r for r in records
                 if r.get("kind") == Kind.CHECK and r.get("approved")
                 and isinstance(r.get("approval_id"), str)}
    out = []
    for approval_id, rec in approvals.items():
        intent = rec.get("intent") or {}
        qty, limit = intent.get("qty"), _limit(intent)
        if (approval_id in declined or intent.get("side") != "buy" or not limit
                or not isinstance(qty, (int, float)) or isinstance(qty, bool)
                or not math.isfinite(qty)):
            continue
        remaining = qty - filled.get(approval_id, 0.0)
        if remaining <= 1e-9:
            continue
        try:
            day = datetime.fromisoformat(rec["ts"]).astimezone(UTC).date()
        except (KeyError, TypeError, ValueError):
            day = None
        out.append((intent.get("sleeve"), str(intent.get("ticker", "")).upper(),
                    day, remaining * limit))
    return out


_NOT_IN_LEDGER_FLAGS = ("refused", "implausible", "bad_approval_id")


def _landed_ledger_keys(records: list[dict]) -> set[str]:
    """Ledger keys of the fills the audit log says reached the ledger. A fill
    is audited only after the ledger write succeeds, and the ledger is
    append-only, so every one of these must still be there."""
    intent_keys = {r.get("fill_id"): r.get("ledger_key") for r in records
                   if r.get("kind") == Kind.EVENT and r.get("event") == "reconcile_intent"}
    keys: set[str] = set()
    for r in records:
        if (r.get("kind") == Kind.FILL and not r.get("orphan")
                and not any(r.get(f) for f in _NOT_IN_LEDGER_FLAGS)):
            keys.add(r.get("approval_id"))
        elif r.get("kind") == Kind.RECONCILE:
            # Operator reconcile: the row sits under the key its intent chose.
            keys.add(intent_keys.get(r.get("fill_id")))
    return {k for k in keys if isinstance(k, str)}


def _ledger_missing_fills() -> int:
    """How many audit-recorded fills are absent from the ledger (missing file,
    zero-byte, restored from an older backup, rows deleted). Cost basis comes
    from the ledger alone, so any such gap makes it untrustworthy. A fresh
    install has no recorded fills and gets 0. Residual: blind if the audit
    log is itself corrupted or deleted along with the ledger."""
    landed = _landed_ledger_keys(AuditLog(AUDIT_PATH).records())
    if not landed:
        return 0
    if not LEDGER_PATH.exists():
        return len(landed)
    with Ledger(LEDGER_PATH) as ledger:
        return len(landed - {f.approval_id for f in ledger.fills()})


def cmd_check(payload: dict) -> int:
    intent = OrderIntent(
        sleeve=payload["sleeve"], ticker=payload["ticker"], side=payload["side"],
        qty=payload["qty"], limit_price=payload["limit_price"],
        signal_refs=tuple(payload.get("signal_refs", [])),
        thesis=payload.get("thesis", ""),
        venue=payload.get("venue", "robinhood"),
        adv_shares=payload.get("adv_shares"),
    )
    # Cost basis feeds the budget and position gates, so it comes from the
    # ledger, never the caller: an agent reporting an empty basis would
    # otherwise see every buy pass. total_value and cash remain caller-supplied
    # (broker data Croupier cannot derive; see README "account").
    account = payload["account"]
    for key in ("sleeve_cost_basis", "position_cost_basis"):
        if key in account:
            print(f"warning: payload account.{key} is ignored; cost basis is "
                  "read from the ledger", file=sys.stderr)
    missing = _ledger_missing_fills() if intent.side == "buy" else 0
    if missing:
        reason = (f"{missing} recorded fill(s) are missing from the ledger "
                  "(deleted, truncated or restored from an older backup): cost "
                  "basis cannot be trusted; restore the current data/ledger.db")
        AuditLog(AUDIT_PATH).log_event("ledger_history_lost", {
            "sleeve": intent.sleeve, "ticker": intent.ticker, "missing": missing})
        _emit({"approved": False, "approval_id": None, "requires_confirm": False,
               "decisions": [{"gate": "ledger_integrity", "passed": False,
                              "reason": reason}]})
        return 1
    sleeve_cost_basis, position_cost_basis = _ledger_cost_basis(intent)
    # The caller's claim is kept for reconciliation (#32), never gated on.
    reported = ({k: account.get(k, {}) for k in
                 ("sleeve_cost_basis", "position_cost_basis")}
                if any(k in account for k in
                       ("sleeve_cost_basis", "position_cost_basis")) else None)
    snap = AccountSnapshot(
        total_value=account["total_value"],
        cash=account["cash"],
        sleeve_cost_basis=sleeve_cost_basis,
        position_cost_basis=position_cost_basis,
    )
    policy = load_full_policy()
    if payload.get("is_etf") and intent.ticker.upper() not in policy.config.etf_tickers:
        print("warning: payload is_etf is ignored; ETF status comes from "
              "policy etf_tickers", file=sys.stderr)
    # Held quantity comes from Croupier's own ledger, never from the agent's
    # snapshot: the whole point of the holdings gate is to catch an agent
    # that has miscounted its position, so its own count cannot be the
    # authority. Read for sells only — a buy does not need it, and opening
    # the ledger on every check would create data/ledger.db before the first
    # fill ever lands.
    held_qty = None
    if intent.side == "sell":
        with Ledger(LEDGER_PATH) as ledger:
            held_qty = next((p.qty for p in ledger.positions()
                             if p.sleeve == intent.sleeve
                             and p.ticker == intent.ticker.upper()), 0.0)
    # AUTO daily spend is likewise derived from the ledger (gross filled buys
    # today, UTC), never the caller's claim, plus the unfilled part of orders
    # approved today. Opened for AUTO sleeves only, so CONFIRM checks stay
    # side-effect free.
    if "auto_spent_today" in payload:
        print("warning: payload auto_spent_today is ignored; spend is read "
              "from the ledger", file=sys.stderr)
    auto_spent_today = 0.0
    sleeve_cfg = policy.config.sleeves.get(intent.sleeve)
    if sleeve_cfg is not None and sleeve_cfg.mode == Mode.AUTO:
        with Ledger(LEDGER_PATH) as ledger:
            auto_spent_today = ledger.buys_on(intent.sleeve, datetime.now(UTC).date())
        # Approved today but not (fully) filled still counts toward the cap.
        today = datetime.now(UTC).date()
        auto_spent_today += sum(n for s, _, d, n in _unfilled_buys()
                                if s == intent.sleeve and d == today)
    verdict = AuditLog(AUDIT_PATH).check_and_log(
        intent, policy.config, snap,
        auto_spent_today,
        # Never the caller's claim: the health `mark` actually observed.
        observed_health.load(),
        calendar=policy.catalysts,
        held_qty=held_qty,
        reported_cost_basis=reported,
    )
    _emit({
        "approved": verdict.approved,
        "approval_id": verdict.approval_id,
        "requires_confirm": verdict.requires_confirm,
        "decisions": [{"gate": d.gate, "passed": d.passed, "reason": d.reason}
                      for d in verdict.decisions],
    })
    return 0 if verdict.approved else 1


def cmd_fill(payload: dict) -> int:
    """Join a fill to its approval, then persist it to the ledger.

    A fill whose approval_id is unknown is an ungated trade: it is written to
    the audit log (never dropped — that is what the trail is for) but refused
    entry to the ledger, and the command exits non-zero.
    """
    log = AuditLog(AUDIT_PATH)
    approval_id = payload["approval_id"]
    ticker, side = payload["ticker"], payload["side"]
    qty, price = payload["qty"], payload["price"]
    if valid_approval_id(approval_id) is None:
        # Nothing can join to this id, and it must not be matched or hashed as
        # one. It still goes on the record, as text, with a handle to ack it by.
        log.log_fill(repr(approval_id), ticker, side, qty, price, orphan=True,
                     flags=("bad_approval_id",))
        _emit({"logged": True, "ledger": False, "error": (
            "approval_id must be a non-blank string; recorded as ORPHAN")})
        return 2
    try:
        if not isinstance(ticker, str) or not isinstance(side, str):
            raise ValueError("ticker and side must be text")
        require_finite(qty=qty, price=price)
        if qty <= 0 or price <= 0:
            raise ValueError("qty and price must be positive")
    except ValueError as exc:
        # Not a fill any approval could cover; never reaches the ledger, but
        # still goes on the record.
        log.log_fill(approval_id, ticker, side, qty, price, orphan=True)
        _emit({"logged": True, "ledger": False, "error": f"{exc}; recorded as ORPHAN"})
        return 2

    approval = log.find_approval(approval_id)
    if approval is None:
        log.log_fill(approval_id, ticker, side, qty, price, orphan=True)
        _emit({"logged": True, "ledger": False, "error": (
            f"no approved check found for approval_id {approval_id!r}: fill "
            "recorded in the audit log as an ORPHAN and refused by the ledger")})
        return 1

    intent = approval.get("intent", {})
    if intent.get("ticker", "").upper() != ticker.upper() or intent.get("side") != side:
        log.log_fill(approval_id, ticker, side, qty, price,
                     sleeve=intent.get("sleeve"), orphan=True)
        _emit({"logged": True, "ledger": False, "error": (
            f"fill {side} {ticker} does not match approval {approval_id} "
            f"({intent.get('side')} {intent.get('ticker')}); recorded as ORPHAN")})
        return 1

    sleeve = intent["sleeve"]
    fill = new_fill(approval_id, sleeve, ticker, side, qty, price)
    replay, sleeve_cost = _ledger_view(fill)
    if not replay:
        reason = _implausible(intent, qty, price, side, sleeve_cost)
        if reason:
            error = (f"implausible fill: {reason}; treated as corrupt data and NOT "
                     "recorded in the ledger. Stop and report to the operator; the "
                     "operator can bring a real fill in with `croupier reconcile`")
            return _refuse(log, fill, ("refused", "implausible"), error)
    with Ledger(LEDGER_PATH) as ledger:
        try:
            inserted = ledger.record_fill(fill)
        except LedgerConflict as exc:
            return _refuse(log, fill, ("refused",), str(exc))
    # The ledger must hold what really happened, so a discrepant fill is
    # recorded at its real quantity and flagged, never refused: refusing would
    # understate holdings (sells, marking, the drawdown halt).
    flags, warnings = _fill_flags(log, approval_id, intent, fill)
    if inserted:   # an identical replay is a harmless repeat: no second record
        log.log_fill(approval_id, ticker, side, qty, price, sleeve=sleeve, flags=flags)
    _emit({"logged": True, "ledger": True, "sleeve": sleeve,
           "new": inserted, "replay": not inserted,
           "warnings": warnings})
    return 1 if warnings else 0


def _ledger_view(fill) -> tuple[bool, float]:
    """(is this an identical replay of a recorded fill, sleeve cost basis).
    The sleeve total bounds every position in it. Does not create the ledger
    file if there is none."""
    if not LEDGER_PATH.exists():
        return False, 0.0
    with Ledger(LEDGER_PATH) as ledger:
        for f in ledger.fills():
            if (f.approval_id == fill.approval_id and f.sleeve == fill.sleeve
                    and f.ticker == fill.ticker and f.side == fill.side
                    and abs(f.qty - fill.qty) < 1e-9 and abs(f.price - fill.price) < 1e-9):
                return True, 0.0
        return False, sum(p.cost_basis for p in ledger.positions()
                          if p.sleeve == fill.sleeve)


def _implausible(intent: dict, qty: float, price: float, side: str,
                 sleeve_cost: float) -> str | None:
    """Why a fill cannot be a real execution of its approval, or None."""
    return (_non_finite(qty, price, side, sleeve_cost)
            or _out_of_band(intent, qty, price, side)
            or _too_favourable(intent, price, side))


def _non_finite(qty: float, price: float, side: str, sleeve_cost: float) -> str | None:
    """The checks no operator override may bypass."""
    if not math.isfinite(qty * price):
        return f"notional {qty:g} x {price:g} is not finite (cost basis would be corrupt)"
    notional = qty * price if side == "buy" else 0.0
    if not math.isfinite(sleeve_cost + notional):
        return "recording it would make the sleeve cost basis non-finite"
    return None


def _out_of_band(intent: dict, qty: float, price: float, side: str) -> str | None:
    """Quantity beyond the overfill factor, or a price on the adverse side."""
    approved_qty = intent.get("qty")
    if (isinstance(approved_qty, (int, float))
            and qty > _ceiling(MAX_OVERFILL_FACTOR * approved_qty)):
        return (f"qty {qty:g} is more than {MAX_OVERFILL_FACTOR}x the approved "
                f"qty {approved_qty:g}")
    limit = _limit(intent)
    if limit and side == "buy" and price > _ceiling(MAX_PRICE_FACTOR * limit):
        return (f"buy price {price:g} is more than {MAX_PRICE_FACTOR}x above the "
                f"approved limit {limit:g}")
    if limit and side == "sell" and price < limit / MAX_PRICE_FACTOR / (1 + 1e-9):
        return (f"sell price {price:g} is more than {MAX_PRICE_FACTOR}x below the "
                f"approved limit {limit:g}")
    return None


def _too_favourable(intent: dict, price: float, side: str) -> str | None:
    limit = _limit(intent)
    if limit and side == "buy" and price < limit / MAX_FAVOURABLE_FACTOR / (1 + 1e-9):
        return (f"buy price {price:g} is more than {MAX_FAVOURABLE_FACTOR}x below the "
                f"approved limit {limit:g}")
    if limit and side == "sell" and price > _ceiling(MAX_FAVOURABLE_FACTOR * limit):
        return (f"sell price {price:g} is more than {MAX_FAVOURABLE_FACTOR}x above the "
                f"approved limit {limit:g}")
    return None


def _ceiling(value: float) -> float:
    """Absorb float rounding so an exact Nx boundary is not refused (10*623.78
    is 6237.799999999999)."""
    return value * (1 + 1e-9)


def _limit(intent: dict) -> float | None:
    limit = intent.get("limit_price")
    ok = isinstance(limit, (int, float)) and not isinstance(limit, bool)
    return float(limit) if ok and math.isfinite(limit) and limit > 0 else None


def _refuse(log: AuditLog, fill, flags: tuple[str, ...], error: str) -> int:
    """Refuse a fill. Reporting the identical refused fill again is a replay:
    answer the same, but do not add a second Needs-action entry."""
    seen = any(
        r.get("kind") == Kind.FILL and r.get("refused")
        and r.get("approval_id") == fill.approval_id
        and r.get("ticker", "").upper() == fill.ticker and r.get("side") == fill.side
        and r.get("qty") == fill.qty and r.get("price") == fill.price
        for r in log.records())
    if not seen:
        log.log_fill(fill.approval_id, fill.ticker, fill.side, fill.qty, fill.price,
                     sleeve=fill.sleeve, flags=flags)
    _emit({"logged": not seen, "replay": seen, "ledger": False, "error": error})
    return 1


def _fill_flags(log: AuditLog, approval_id: str, intent: dict,
                fill) -> tuple[tuple[str, ...], list[str]]:
    flags, warnings = [], []
    qty, price = fill.qty, fill.price
    if any(r.get("kind") == Kind.DECLINE and r.get("approval_id") == approval_id
           for r in log.records()):
        flags.append("fill_after_decline")
        warnings.append(f"fill after decline: approval {approval_id} was declined "
                        "but the fill is real and is recorded")
    approved_qty = intent.get("qty", qty)
    if qty > approved_qty + 1e-9:
        flags.append("overfill")
        warnings.append(f"overfill: reported {qty:g} > approved {approved_qty:g}")
    limit = _limit(intent)
    if limit and fill.side == "buy" and price > limit * (1 + PRICE_SLIP_TOLERANCE) + 1e-9:
        flags.append("price_above_limit")
        warnings.append(f"price above limit: buy filled at {price:g}, limit {limit:g} "
                        f"(more than {PRICE_SLIP_TOLERANCE:.0%} slip)")
    if limit and fill.side == "sell" and price < limit * (1 - PRICE_SLIP_TOLERANCE) - 1e-9:
        flags.append("price_below_limit")
        warnings.append(f"price below limit: sell filled at {price:g}, limit {limit:g} "
                        f"(more than {PRICE_SLIP_TOLERANCE:.0%} slip)")
    if limit and ((fill.side == "buy" and price < limit / MAX_PRICE_FACTOR / (1 + 1e-9))
                  or (fill.side == "sell" and price > _ceiling(MAX_PRICE_FACTOR * limit))):
        flags.append("price_better_than_limit")
        warnings.append(f"price better than limit: {fill.side} filled at {price:g}, "
                        f"limit {limit:g} (over {MAX_PRICE_FACTOR}x in the operator's "
                        "favour); recorded at the real price")
    return tuple(flags), warnings


def cmd_decline(payload: dict) -> int:
    """Retire an approved CONFIRM-mode order that will not be placed.

    The operator said N (or never said Y). The approval stays in the audit
    log exactly as written; this appends the operator's answer after it so
    the journal stops listing the order as pending. Declining an approval_id
    the log has never seen is recorded anyway, flagged, and exits non-zero —
    an unknown id is more likely a typo than a real order, and a typo should
    not silently look like a decision.
    """
    log = AuditLog(AUDIT_PATH)
    approval_id = payload["approval_id"]
    if not isinstance(approval_id, str):
        approval_id = repr(approval_id)   # recorded as an unknown id, never hashed raw
    reason = str(payload.get("reason", "")).strip()
    if not reason:
        _emit({"logged": False, "error": "a decline needs a reason — it is part of the trail"})
        return 1

    approval = log.find_approval(approval_id)
    if approval is None or not approval.get("approved"):
        log.log_decline(approval_id, reason, known=False)
        _emit({"logged": True, "known": False, "error": (
            f"no approved check found for approval_id {approval_id!r}: "
            "decline recorded and flagged; nothing was pending under that id")})
        return 1

    if LEDGER_PATH.exists():
        with Ledger(LEDGER_PATH) as ledger:
            filled = any(f.approval_id == approval_id for f in ledger.fills())
        if filled:
            _emit({"logged": False, "error": (
                f"approval_id {approval_id!r} already has a fill in the ledger; "
                "a decline cannot undo it — reconcile with the operator")})
            return 1

    intent = approval.get("intent", {})
    log.log_decline(approval_id, reason)
    _emit({"logged": True, "known": True, "approval_id": approval_id,
           "sleeve": intent.get("sleeve"), "ticker": intent.get("ticker"),
           "side": intent.get("side"), "qty": intent.get("qty"),
           "reason": reason})
    return 0


def cmd_ack_fill(approval_id: str | None, handle: str | None, reason: str) -> int:
    """Acknowledge a flagged, refused or orphan fill so the journal stops
    listing it. This only silences the journal: it corrects nothing in the
    ledger, and the fill's own record stays in the trail unchanged."""
    from croupier.journal import needs_action
    reason = reason.strip()
    if not reason:
        _emit({"logged": False, "error": "an acknowledgement needs a reason"})
        return 1
    if (approval_id is None) == (handle is None):
        _emit({"logged": False, "error": "give exactly one of approval_id or --handle"})
        return 1
    log = AuditLog(AUDIT_PATH)
    issues = needs_action(log)
    if handle is not None:
        hit = [i for i in issues if i.handle == handle]
    else:
        approval_id = valid_approval_id(approval_id)
        hit = [i for i in issues if approval_id and i.match_id == approval_id]
    if not hit:
        _emit({"logged": False, "error": (
            f"no unresolved flagged fill for {handle or approval_id!r}")})
        return 1
    log.log_ack_fill(hit[0].match_id if handle is not None else approval_id,
                     reason, handle=handle)
    _emit({"logged": True, "reason": reason, "handle": handle,
           "approval_id": approval_id})
    return 0


def cmd_reconcile(handle: str, qty: float, price: float, reason: str,
                  force: bool = False) -> int:
    """Operator-only: record the operator-confirmed values of a REFUSED or
    ORPHAN fill (named by its fill_id) into the ledger, exactly once.

    Finite/positive values and a finite notional and sleeve cost basis are
    required always. ``force`` only lifts the plausibility bands (qty far over
    the approved or reported qty, an adverse price, a price below the floor).
    """
    from croupier.journal import needs_action
    reason = reason.strip()
    if not reason:
        _emit({"logged": False, "error": "a reconcile needs a reason"})
        return 1
    if not (math.isfinite(qty) and math.isfinite(price) and qty > 0 and price > 0):
        _emit({"logged": False, "error": "qty and price must be finite and positive"})
        return 1
    log = AuditLog(AUDIT_PATH)
    rec = next((r for r in log.records()
                if r.get("kind") == Kind.FILL and r.get("fill_id") == handle), None)
    if rec is None:
        _emit({"logged": False, "error": f"unknown fill handle {handle!r}"})
        return 1
    if not (rec.get("refused") or rec.get("orphan")):
        _emit({"logged": False, "error": (
            "only a refused or orphan fill can be reconciled; this one is already "
            "in the ledger (use ack-fill for a flagged fill)")})
        return 1
    if not any(i.handle == handle for i in needs_action(log)):
        _emit({"logged": False, "error": (
            f"fill {handle} was already acknowledged or reconciled")})
        return 1
    ticker, side = rec.get("ticker"), rec.get("side")
    sleeve = rec.get("sleeve")
    if not (isinstance(ticker, str) and side in ("buy", "sell")):
        _emit({"logged": False, "error": "the fill record has no usable ticker/side"})
        return 1
    if not isinstance(sleeve, str) or not sleeve:
        _emit({"logged": False, "error": (
            "the fill record names no sleeve, so the ledger cannot place it; "
            "resolve it with ack-fill and fix the position out of band")})
        return 1
    bad = _non_finite(qty, price, side, 0.0)
    if bad:
        _emit({"logged": False, "ledger": False, "error": f"{bad}; never forceable"})
        return 1
    approval_id = valid_approval_id(rec.get("approval_id"))
    approval = log.find_approval(approval_id) if approval_id else None
    problems = [] if force else _reconcile_band_problems(
        rec, (approval or {}).get("intent", {}), qty, price, side)
    if problems:
        _emit({"logged": False, "error": (
            "; ".join(problems) + "; if the operator has confirmed these "
            "values with the broker, repeat with --force")})
        return 1
    with _reconcile_lock(), Ledger(LEDGER_PATH) as ledger:
        intent_key = next((r.get("ledger_key") for r in log.records()
                           if r.get("kind") == Kind.EVENT and r.get("event") == "reconcile_intent"
                           and r.get("fill_id") == handle), None)
        held = {f.approval_id: f for f in ledger.fills()}
        if intent_key is not None:
            fill = new_fill(intent_key, sleeve, ticker, side, qty, price)
        else:
            # The original approval_id when free (a later re-report of that
            # approval then conflicts instead of double counting); otherwise a
            # key tied to this fill. Never an existing row: that is a
            # different fill, and matching it would silently merge the two.
            key = (approval_id if approval_id and approval_id not in held
                   else f"reconcile:{handle}")
            if key in held:
                _emit({"logged": False, "ledger": False, "error": (
                    f"ledger key {key!r} is already taken by another fill")})
                return 1
            fill = new_fill(key, sleeve, ticker, side, qty, price)
        # A row under the key this fill's own intent chose, with the same
        # values, is a re-run after a failed audit write: this fill, already in.
        replay = intent_key in held and _same_fill(held[intent_key], fill)
        if not replay:
            cost = sum(p.cost_basis for p in ledger.positions() if p.sleeve == sleeve)
            bad = _non_finite(qty, price, side, cost)
            if bad:
                _emit({"logged": False, "ledger": False, "error": f"{bad}; never forceable"})
                return 1
            if intent_key is None:   # audit before the ledger: a failed write aborts here
                log.log_event("reconcile_intent",
                              {"fill_id": handle, "ledger_key": fill.approval_id})
        try:
            inserted = ledger.record_fill(fill)
        except LedgerConflict as exc:
            _emit({"logged": False, "ledger": False, "error": str(exc)})
            return 1
        if not inserted and not replay:
            _emit({"logged": False, "ledger": False, "error": (
                "nothing was inserted and this is not provably a replay of this "
                "fill; the issue stays open")})
            return 1
    log.log_reconcile(handle, str(rec.get("approval_id")), sleeve, ticker.upper(),
                      side, qty, price, reason, rec.get("qty"), rec.get("price"), force,
                      inserted)
    _emit({"logged": True, "ledger": True, "inserted": inserted, "fill_id": handle,
           "sleeve": sleeve, "qty": qty, "price": price,
           "reported_qty": rec.get("qty"), "reported_price": rec.get("price"),
           "force": force, "reason": reason})
    return 0


@contextlib.contextmanager
def _reconcile_lock():
    """Serialise the read-pick-insert of concurrent reconciles: two operators
    on one fill must not both pick a key and insert (a double count). The
    intent records are read AFTER this is held, so the second run sees the
    first's intent and ledger row and replays instead."""
    path = LEDGER_PATH.parent / "reconcile.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _same_fill(a, b) -> bool:
    return (a.sleeve == b.sleeve and a.ticker == b.ticker and a.side == b.side
            and abs(a.qty - b.qty) < 1e-9 and abs(a.price - b.price) < 1e-9)


def _reconcile_band_problems(rec: dict, intent: dict, qty: float, price: float,
                             side: str) -> list[str]:
    problems = []
    for reason in (_out_of_band(intent, qty, price, side),
                   _too_favourable(intent, price, side)):
        if reason:
            problems.append(reason)
    reported = rec.get("qty")
    if (isinstance(reported, (int, float)) and not isinstance(reported, bool)
            and math.isfinite(reported) and reported > 0
            and qty > _ceiling(MAX_OVERFILL_FACTOR * reported)):
        problems.append(f"qty {qty:g} is more than {MAX_OVERFILL_FACTOR}x the "
                        f"reported qty {reported:g}")
    if price < MIN_RECONCILE_PRICE:
        problems.append(f"price {price:g} is below the {MIN_RECONCILE_PRICE:g} floor")
    return problems


def cmd_mark() -> int:
    """Mark every open position, advance equity curves, halt on drawdown."""
    policy = load_full_policy()
    with Ledger(LEDGER_PATH) as ledger:
        result = asyncio.run(mark_to_market(
            ledger, build_router(policy.schwab_token_path), policy.state,
            max_drawdown_pct=policy.max_sleeve_drawdown_pct,
            audit=AuditLog(AUDIT_PATH),
        ))
    new_halts = [m.sleeve for m in result.marks if m.halted_now]
    _emit({
        "as_of": result.as_of.isoformat(),
        "data_health": str(result.data_health),
        "max_sleeve_drawdown_pct": policy.max_sleeve_drawdown_pct,
        "sleeves": [{
            "sleeve": m.sleeve,
            "market_value": round(m.market_value, 2),
            "cost_basis": round(m.cost_basis, 2),
            "net_flow_today": round(m.net_flow, 2),
            "twr_index": round(m.point.twr_index, 6),
            "hwm_index": round(m.point.hwm_index, 6),
            "drawdown_pct": round(m.point.drawdown_pct, 2),
            "halted_now": m.halted_now,
            "unpriced_carried_at_cost": list(m.unpriced),
        } for m in result.marks],
        "new_halts": new_halts,
        "halted_sleeves": sorted(result.state.halts),
    })
    return 1 if new_halts else 0


def cmd_journal() -> int:
    """Render the day: auth, data health, sleeves vs ceilings, confirms, halts."""
    policy = load_full_policy()
    audit = AuditLog(AUDIT_PATH)
    with Ledger(LEDGER_PATH) as ledger:
        report = build_journal(
            policy, ledger, audit,
            # Not build_router(...).health() — a router built here and
            # never queried is optimistic by construction, so that call
            # always reported DEGRADED-or-better whenever a key was merely
            # configured. `mark` is the command that actually queries the
            # floor; this reads what it last saw.
            data_health=observed_health.load(),
        )
    text = render_journal(report)
    path = write_journal(report, text, JOURNAL_DIR)
    print(text)
    print(f"\n<!-- written to {path} -->")
    # Non-zero when the operator has something to act on, so a cron wrapper
    # can push on the exit code alone.
    return 1 if (report.pending or report.needs_action or report.halts
                      or report.auth.nag
                      or (report.recon is not None and not report.recon.ok)) else 0


def cmd_recon() -> int:
    """Compare the latest agent snapshot's cost basis with the ledger.
    Exit 1 on any discrepancy; 0 when matching or nothing to check yet."""
    from croupier.recon import reconcile_ledger
    audit = AuditLog(AUDIT_PATH)
    with Ledger(LEDGER_PATH) as ledger:
        report = reconcile_ledger(audit, ledger)
    _emit({"checked": report.checked, "ok": report.ok,
           "snapshot_ts": report.snapshot_ts,
           "discrepancies": [{"scope": d.scope, "key": d.key, "ledger": d.ledger,
                              "reported": d.reported} for d in report.discrepancies],
           "ledger_only": list(report.ledger_only),
           "reported_only": list(report.reported_only)})
    return 0 if report.ok else 1


def cmd_auth_status() -> int:
    from croupier.data.schwab import TokenState
    policy = load_full_policy()
    t = TokenState.load(policy.schwab_token_path)
    if t is None:
        _emit({"schwab": "no tokens", "action": "run initial browser auth"})
        return 1
    days = t.days_until_reauth(datetime.now(UTC))
    _emit({"schwab_reauth_in_days": round(days, 2),
           "expires_at": t.refresh_expires_at.isoformat(),
           "nag": days < 1.0})
    return 0 if days > 0 else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="croupier", description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check", help="gate an order intent (JSON on stdin)")
    sub.add_parser("fill", help="report a fill (JSON on stdin)")
    sub.add_parser("decline",
                   help="retire an approved order that will not be placed (JSON on stdin)")
    ack = sub.add_parser("ack-fill",
                         help="acknowledge a flagged/orphan fill after reconciling it")
    ack.add_argument("approval_id", nargs="?", default=None)
    ack.add_argument("--handle", default=None,
                     help="the fill_id shown in the journal, for a record with no usable id")
    ack.add_argument("--reason", default="")
    rec = sub.add_parser("reconcile", help=(
        "OPERATOR ONLY: record the confirmed values of a refused/orphan fill"))
    rec.add_argument("handle", help="the fill_id shown in the journal")
    rec.add_argument("--qty", type=float, required=True)
    rec.add_argument("--price", type=float, required=True)
    rec.add_argument("--reason", default="")
    rec.add_argument("--force", action="store_true",
                     help="lift the plausibility bands (never the finite checks)")
    sub.add_parser("mark", help="daily mark-to-market + drawdown halt")
    sub.add_parser("journal", help="render today's operator journal")
    sub.add_parser("recon", help="latest snapshot cost basis vs the ledger")
    sub.add_parser("auth-status", help="Schwab data-feed token health")
    args = parser.parse_args(argv if argv is not None else sys.argv[1:])

    if args.cmd == "ack-fill":
        return cmd_ack_fill(args.approval_id, args.handle, args.reason)
    if args.cmd == "reconcile":
        return cmd_reconcile(args.handle, args.qty, args.price, args.reason,
                             args.force)
    if args.cmd == "mark":
        return cmd_mark()
    if args.cmd == "journal":
        return cmd_journal()
    if args.cmd == "recon":
        return cmd_recon()
    if args.cmd == "auth-status":
        return cmd_auth_status()

    try:
        payload = json.load(sys.stdin, parse_constant=_reject_nonfinite)
    except (ValueError, RecursionError) as exc:
        _emit({"error": f"invalid JSON on stdin: {exc}"})
        return 2
    handler = {"check": cmd_check, "decline": cmd_decline}.get(args.cmd, cmd_fill)
    try:
        return handler(payload)
    except (ValueError, TypeError, OverflowError, RecursionError,
            sqlite3.IntegrityError) as exc:
        _emit({"error": f"invalid input: {exc}"})
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
