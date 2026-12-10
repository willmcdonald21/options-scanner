"""What happens when a message appears in the alerts channel.

All of the decision-making lives here, behind a plain async method that takes
primitives and returns a reaction plus a list of notifications. `discord_bot`
is then a thin adapter that knows about Discord and nothing about trading,
which is what makes the whole alert path testable without a connection.

Order of business for one paste, and the reasoning behind it:

1. **Mark it seen first.** The alerts channel gets no text from the bot, only
   a reaction, so the reaction is the only evidence a paste was picked up.
2. **Deduplicate on the message id**, from the database rather than memory, so
   a restart cannot re-trade yesterday's alerts.
3. **Split into cards**, and report a paste that yields none -- a dropped
   paste and an unreadable paste look identical otherwise.
4. **Parse and validate** each card. Anything invalid is reported with its
   specific reason and never traded.
5. **Risk gate**, which can only ever refuse to open.
6. **Size from our own config**, never the advisor's contract count.
7. **Confirm the contract exists** before ordering, so a mis-parsed strike
   fails loudly instead of becoming a silently different contract.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime

from options_scanner.broker.base import Broker, BrokerError, Quote
from options_scanner.config import Mode, Settings
from options_scanner.contracts import build_spec
from options_scanner.execution import execute_entry
from options_scanner.market_hours import now_et, today_et
from options_scanner.models import EntryAlert, InfoAlert, PositionState, RejectedAlert
from options_scanner.notifier import (
    REACTION_PLACED,
    REACTION_RECEIVED,
    REACTION_REJECTED,
    REACTION_SKIPPED,
    Notification,
    alert_duplicate,
    alert_informational,
    alert_parsed,
    alert_rejected,
    alert_skipped,
    averaged_down,
    entry_filled,
    entry_unfilled,
    error as error_note,
    money,
    partial_fill,
    unreadable_paste,
    would_place_entry,
)
from options_scanner.parser import parse_card, parse_simple_alert
from options_scanner.risk import RiskGate
from options_scanner.rules import apply_action, average_into, initial_stop, level_price
from options_scanner.sizing import (
    Budget,
    affords_one_contract,
    compute_contracts,
    position_cost,
    sizing_note,
    trade_budget,
)
from options_scanner.storage import (
    STATUS_ACCEPTED,
    STATUS_DUPLICATE,
    STATUS_INFO,
    STATUS_REJECTED,
    STATUS_SKIPPED,
    Storage,
)
from options_scanner.text_import import parse_cards

logger = logging.getLogger("options_scanner.pipeline")

# Which reaction wins when one paste contains several cards. An accepted entry
# is the most important thing to surface; a plain acknowledgement the least.
_REACTION_PRECEDENCE = [REACTION_PLACED, REACTION_REJECTED, REACTION_SKIPPED, REACTION_RECEIVED]


@dataclass
class Handled:
    """The outcome of one pasted message."""

    reactions: list[str] = field(default_factory=list)
    notifications: list[Notification] = field(default_factory=list)
    accepted: list[EntryAlert] = field(default_factory=list)

    def add(self, reaction: str, *notes: Notification) -> None:
        if reaction not in self.reactions:
            self.reactions.append(reaction)
        self.notifications.extend(notes)

    @property
    def final_reaction(self) -> str:
        for candidate in _REACTION_PRECEDENCE:
            if candidate in self.reactions:
                return candidate
        return REACTION_RECEIVED


class AlertPipeline:
    def __init__(
        self,
        settings: Settings,
        storage: Storage,
        risk: RiskGate,
        broker: Broker | None = None,
        manager=None,
    ):
        self.settings = settings
        self.storage = storage
        self.risk = risk
        self.broker = broker
        # The PositionManager, once an entry fills. Optional so the dry-run
        # path and the parser tests need no loop at all.
        self.manager = manager

    @property
    def dry_run(self) -> bool:
        return self.settings.mode is Mode.DRY_RUN

    async def handle_paste(
        self,
        *,
        message_id: int,
        channel_id: int,
        author_id: int,
        text: str,
        jump_url: str | None = None,
        moment: datetime | None = None,
        trading_day: date | None = None,
    ) -> Handled:
        """Process one message from the alerts channel. Never raises."""
        moment = moment or now_et()
        trading_day = trading_day or today_et()
        result = Handled()

        if self.storage.alert_seen(message_id):
            logger.info("message %s already processed; ignoring", message_id)
            result.add(
                REACTION_RECEIVED,
                alert_duplicate(
                    detail=f"Message {message_id} was already processed, so nothing was re-traded.",
                    jump_url=jump_url,
                ),
            )
            return result

        self.storage.bump_day(trading_day, alerts_received=1)

        # The second analyst's one-line format: `QQQ 718P 1.99`. Tried first
        # because it is strict -- the whole message must match -- so it cannot
        # swallow a card, and a card's title never matches it.
        simple = parse_simple_alert(text, message_id=message_id, today=trading_day)
        if simple is not None:
            try:
                await self._route(
                    parsed=simple,
                    card_id=message_id,
                    channel_id=channel_id,
                    author_id=author_id,
                    raw_text=text,
                    jump_url=jump_url,
                    moment=moment,
                    trading_day=trading_day,
                    result=result,
                )
            except Exception as exc:
                logger.exception("failed handling one-line alert %s", message_id)
                self.storage.record_alert(
                    message_id=message_id,
                    channel_id=channel_id,
                    author_id=author_id,
                    raw_text=text,
                    jump_url=jump_url,
                    status=STATUS_REJECTED,
                    reason=f"internal error: {exc}",
                )
                result.add(
                    REACTION_REJECTED,
                    error_note(
                        title="Error handling alert",
                        detail=f"{type(exc).__name__}: {exc}\nNothing was traded.",
                        jump_url=jump_url,
                    ),
                )
            return result

        cards = parse_cards(text, reference_date=moment)

        if not cards:
            self.storage.record_alert(
                message_id=message_id,
                channel_id=channel_id,
                author_id=author_id,
                raw_text=text,
                jump_url=jump_url,
                status=STATUS_REJECTED,
                reason="no alert card found in the paste",
            )
            self.storage.bump_day(trading_day, alerts_rejected=1)
            result.add(REACTION_REJECTED, unreadable_paste(preview=text, jump_url=jump_url))
            return result

        for index, card in enumerate(cards):
            # One Discord message can hold several cards, and every alert row
            # needs its own id. Add rather than multiply: multiplying a
            # snowflake overflows SQLite's signed 64-bit INTEGER, while adding
            # a small index cannot, and a collision with a real snowflake
            # would need two messages in the same millisecond.
            card_id = message_id + index
            card.message_id = card_id
            try:
                await self._handle_card(
                    card_id=card_id,
                    channel_id=channel_id,
                    author_id=author_id,
                    raw_text=text,
                    jump_url=jump_url,
                    card=card,
                    moment=moment,
                    trading_day=trading_day,
                    result=result,
                )
            except Exception as exc:  # one bad card must not abort the rest
                logger.exception("failed handling card %s of message %s", index, message_id)
                self.storage.record_alert(
                    message_id=card_id,
                    channel_id=channel_id,
                    author_id=author_id,
                    raw_text=text,
                    jump_url=jump_url,
                    status=STATUS_REJECTED,
                    reason=f"internal error: {exc}",
                )
                result.add(
                    REACTION_REJECTED,
                    error_note(
                        title="Error handling alert",
                        detail=f"{type(exc).__name__}: {exc}\nNothing was traded for this card.",
                        jump_url=jump_url,
                    ),
                )

        return result

    async def _handle_card(
        self,
        *,
        card_id: int,
        channel_id: int,
        author_id: int,
        raw_text: str,
        jump_url: str | None,
        card,
        moment: datetime,
        trading_day: date,
        result: Handled,
    ) -> None:
        await self._route(
            parsed=parse_card(card, today=trading_day),
            card_id=card_id,
            channel_id=channel_id,
            author_id=author_id,
            raw_text=raw_text,
            jump_url=jump_url,
            moment=moment,
            trading_day=trading_day,
            result=result,
        )

    async def _route(
        self,
        *,
        parsed,
        card_id: int,
        channel_id: int,
        author_id: int,
        raw_text: str,
        jump_url: str | None,
        moment: datetime,
        trading_day: date,
        result: Handled,
    ) -> None:
        """Act on one parse result, whichever format it came from."""

        def record(status: str, reason: str | None = None, alert: EntryAlert | None = None) -> None:
            self.storage.record_alert(
                message_id=card_id,
                channel_id=channel_id,
                author_id=author_id,
                raw_text=raw_text,
                jump_url=jump_url,
                status=status,
                reason=reason,
                alert=alert,
            )

        if isinstance(parsed, RejectedAlert):
            record(STATUS_REJECTED, f"{parsed.reason.value}: {parsed.detail}")
            self.storage.bump_day(trading_day, alerts_rejected=1)
            result.add(
                REACTION_REJECTED,
                alert_rejected(
                    reason=parsed.reason.value,
                    detail=parsed.detail,
                    raw_title=parsed.raw_title,
                    jump_url=jump_url,
                ),
            )
            return

        if isinstance(parsed, InfoAlert):
            record(STATUS_INFO, f"{parsed.kind}: {parsed.detail}")
            result.add(
                REACTION_RECEIVED,
                alert_informational(
                    kind=parsed.kind,
                    raw_title=parsed.raw_title,
                    detail=parsed.detail or "Recognized but not actionable.",
                    jump_url=jump_url,
                ),
            )
            return

        await self._handle_entry(
            alert=parsed,
            record=record,
            jump_url=jump_url,
            moment=moment,
            trading_day=trading_day,
            result=result,
        )

    async def _handle_entry(
        self,
        *,
        alert: EntryAlert,
        record,
        jump_url: str | None,
        moment: datetime,
        trading_day: date,
        result: Handled,
    ) -> None:
        spec = build_spec(alert.option)
        settings = self.settings

        decision = self.risk.check_entry(
            spec.occ_symbol,
            alert.entry_price,
            moment=moment,
            trading_day=trading_day,
            adding=alert.average_down,
        )
        if not decision.allowed:
            status = STATUS_DUPLICATE if decision.reason.value == "duplicate_alert" else STATUS_SKIPPED
            record(status, f"{decision.reason.value}: {decision.detail}")
            self.storage.bump_day(trading_day, alerts_skipped=1)
            result.add(
                REACTION_SKIPPED,
                alert_skipped(
                    reason=decision.reason.value,
                    detail=decision.detail,
                    jump_url=jump_url,
                    option=alert.option,
                    today=trading_day,
                ),
            )
            return

        # A pasted alert should not wait out the reconnect schedule: Gateway
        # may already be back, and the trader is waiting on this one.
        if self.broker is not None and not self.broker.is_connected:
            if self.manager is not None:
                await self.manager.ensure_connected()
            else:
                try:
                    await self.broker.connect()
                except Exception as exc:
                    logger.warning("on-demand connect failed: %s", exc)

        # The contract must exist before anything is ordered. A mis-parsed
        # strike or a wrong trading class has to fail here, not become a
        # silently different contract at the broker.
        if self.broker is not None:
            try:
                if not await self.broker.get_option_chain(spec):
                    record(STATUS_REJECTED, f"contract not found at broker: {spec.occ_symbol}")
                    self.storage.bump_day(trading_day, alerts_rejected=1)
                    result.add(
                        REACTION_REJECTED,
                        alert_rejected(
                            reason="contract_not_found",
                            detail=(
                                f"`{spec.occ_symbol}` was not found in the option chain "
                                f"({spec.trading_class} on {spec.exchange}). Nothing was ordered."
                            ),
                            raw_title=alert.raw_title,
                            jump_url=jump_url,
                        ),
                    )
                    return
            except BrokerError as exc:
                record(STATUS_SKIPPED, f"chain lookup failed: {exc}")
                self.storage.bump_day(trading_day, alerts_skipped=1)
                result.add(
                    REACTION_SKIPPED,
                    error_note(
                        title="Could not verify the contract",
                        detail=f"{exc}\nNothing was ordered.",
                        jump_url=jump_url,
                    ),
                )
                return

        quote = await self._quote(spec)
        ask = quote.ask if quote is not None and quote.ask and quote.ask > 0 else None

        # A one-line alert may name no price (`TSLA 397.5C`). That is an order
        # to buy at market whatever the ask: no slippage cap, no check against
        # an alert price, because there is none. The ask is all there is to
        # size from, so without one -- in dry run too -- nothing is ordered.
        price_given = alert.entry_price is not None
        if price_given:
            reference_price = alert.entry_price
            cap_price: float | None = reference_price * (1 + settings.entry.max_slippage_pct / 100.0)
        else:
            if ask is None:
                detail = (
                    "the alert names no price and there is no live ask, so there is "
                    "nothing to size a market order from. Nothing was ordered."
                )
                record(STATUS_SKIPPED, f"no_ask: {detail}")
                self.storage.bump_day(trading_day, alerts_skipped=1)
                result.add(
                    REACTION_SKIPPED,
                    alert_skipped(
                        reason="no_ask", detail=detail, jump_url=jump_url,
                        option=alert.option, today=trading_day,
                    ),
                )
                return
            reference_price = ask
            cap_price = None

        max_price = settings.risk.max_contract_price
        if max_price is not None:
            if reference_price > max_price:
                detail = (
                    f"entry is {reference_price:.2f}, above the {max_price:.2f} per-contract "
                    "limit. Nothing was ordered."
                )
                record(STATUS_SKIPPED, f"contract_too_expensive: {detail}")
                self.storage.bump_day(trading_day, alerts_skipped=1)
                result.add(
                    REACTION_SKIPPED,
                    alert_skipped(
                        reason="contract_too_expensive", detail=detail, jump_url=jump_url,
                        option=alert.option, today=trading_day,
                    ),
                )
                return
            # The limit is on what we could PAY, not only on the quoted entry:
            # a $2.95 alert's slippage cap would otherwise allow an ask of $3.25.
            cap_price = max_price if cap_price is None else min(cap_price, max_price)

        # With no trim targets -- a one-line alert, or a card whose ladder was
        # missing -- nothing has checked that the entry price was read right
        # or that this is the contract meant, so the live market does. Dry run
        # has no broker and sends nothing, so there is nothing to check there.
        # An alert that names no price has nothing to check: it buys at market.
        if price_given and not alert.trim_targets and self.broker is not None:
            floor_pct = settings.entry.max_ask_below_alert_pct
            floor = reference_price * (1 - floor_pct / 100.0)
            mismatch = None
            if ask is None:
                mismatch = (
                    "no live ask for this contract, so the alert price cannot be checked "
                    "against the market. Nothing was ordered."
                )
            elif ask < floor:
                hint = (
                    " (a one-line alert means today's contract unless it names a date)"
                    if alert.source == "simple" else ""
                )
                mismatch = (
                    f"the alert says {reference_price:.2f} but the contract asks {ask:.2f}, "
                    f"more than {floor_pct:.0f}% below. With no trim targets to confirm the "
                    f"price, that is usually a typo or a different contract than meant{hint}. "
                    "Nothing was ordered."
                )
            if mismatch:
                record(STATUS_SKIPPED, f"price_mismatch: {mismatch}")
                self.storage.bump_day(trading_day, alerts_skipped=1)
                result.add(
                    REACTION_SKIPPED,
                    alert_skipped(
                        reason="price_mismatch", detail=mismatch, jump_url=jump_url,
                        option=alert.option, today=trading_day,
                    ),
                )
                return

        # Entries are market orders, so the ask is the only thing standing
        # between the alert price and whatever the book charges. No ask, no
        # order: there is nothing to hold it against. Dry run sends nothing,
        # so a missing quote does not block it.
        if not self.dry_run and self.broker is not None and ask is None:
            detail = (
                "no live ask for this contract, so a market order could fill at any "
                "price. Nothing was ordered."
            )
            record(STATUS_SKIPPED, f"no_ask: {detail}")
            self.storage.bump_day(trading_day, alerts_skipped=1)
            result.add(
                REACTION_SKIPPED,
                alert_skipped(
                    reason="no_ask", detail=detail, jump_url=jump_url,
                    option=alert.option, today=trading_day,
                ),
            )
            return

        # No cap means no price was given: buy at whatever the market asks.
        if ask is not None and cap_price is not None and settings.entry.skip_if_ask_above_cap:
            if ask > cap_price:
                if max_price is not None and cap_price >= max_price:
                    why = f"the {max_price:.2f} per-contract limit"
                else:
                    why = (
                        f"the slippage cap of {cap_price:.3f} "
                        f"({settings.entry.max_slippage_pct:.0f}% over the {reference_price:.3f} "
                        "alert entry)"
                    )
                detail = (
                    f"ask is {ask:.3f}, above {why}. "
                    "The move went without us; not chasing."
                )
                record(STATUS_SKIPPED, f"ask_above_cap: {detail}")
                self.storage.bump_day(trading_day, alerts_skipped=1)
                result.add(
                    REACTION_SKIPPED,
                    alert_skipped(
                        reason="ask_above_cap", detail=detail, jump_url=jump_url,
                        option=alert.option, today=trading_day,
                    ),
                )
                return

        # Our own size, from our own account. The advisor's contract count
        # reflects their account and is recorded for the audit trail only.
        sized = await self._trade_budget(alert.tier)
        if sized is None:
            detail = (
                "could not read account equity, and the unit is a percent of it. "
                "Sizing off a guess is how one bad read becomes a position nobody "
                "intended; nothing was ordered."
            )
            record(STATUS_SKIPPED, f"equity_unavailable: {detail}")
            self.storage.bump_day(trading_day, alerts_skipped=1)
            result.add(
                REACTION_SKIPPED,
                alert_skipped(
                    reason="equity_unavailable", detail=detail, jump_url=jump_url,
                    option=alert.option, today=trading_day,
                ),
            )
            return
        budget, equity_is_assumed = sized
        cap_usd = budget.cap_usd
        # A market order pays the ask, so size off it when it is above the
        # alert, or the budget is overspent by up to the whole slippage cap.
        sizing_price = max(reference_price, ask) if ask is not None else reference_price
        self.risk.observe_equity(budget.sizing_equity)
        size_note = sizing_note(
            equity=budget.real_equity,
            unit_pct=settings.risk.unit_pct_of_account,
            tier=alert.tier,
            cap_usd=cap_usd,
            equity_is_assumed=equity_is_assumed,
            basis=budget.basis,
            small_account_budget_usd=budget.base_usd,
            sized_as=budget.sizing_equity,
        )

        if not affords_one_contract(cap_usd, sizing_price):
            # compute_contracts would floor this up to one contract. On a small
            # account that is not "slightly over budget": a super lotto's $75
            # becomes a $295 position, four times the intended risk.
            detail = (
                f"one contract costs {money(sizing_price * 100)} but this "
                f"trade's budget is {money(cap_usd)}. {size_note}. Nothing was ordered."
            )
            record(STATUS_SKIPPED, f"budget_too_small: {detail}")
            self.storage.bump_day(trading_day, alerts_skipped=1)
            result.add(
                REACTION_SKIPPED,
                alert_skipped(
                    reason="budget_too_small", detail=detail, jump_url=jump_url,
                    option=alert.option, today=trading_day,
                ),
            )
            return

        contracts = compute_contracts(
            sizing_price,
            cap_usd,
            max_contracts=settings.risk.max_contracts_per_trade,
        )
        cost = position_cost(contracts, sizing_price)

        ladder = [
            (level, level_price(reference_price, level))
            for level, pct in settings.trim.schedule
            if pct > 0
        ]

        parsed_note = alert_parsed(
            option=alert.option,
            occ_symbol=spec.occ_symbol,
            entry_price=alert.entry_price,
            advisor_contracts=alert.advisor_contracts,
            our_contracts=contracts,
            cost=cost,
            jump_url=jump_url,
            levels=ladder,
            sizing_note=size_note,
            average_down=alert.average_down,
            today=trading_day,
        )

        if self.dry_run:
            record(STATUS_ACCEPTED, "dry run: would have ordered", alert=alert)
            self.risk.record_entry(trading_day)
            self.storage.record_order(
                occ_symbol=spec.occ_symbol,
                intent="ENTRY",
                side="BUY",
                qty=contracts,
                status="DRY_RUN",
                alert_message_id=alert.message_id,
                order_type="MKT",
                detail="dry run; market order not sent to the broker",
            )
            result.accepted.append(alert)
            result.add(
                REACTION_PLACED,
                parsed_note,
                would_place_entry(
                    option=alert.option,
                    qty=contracts,
                    cap_price=cap_price,
                    timeout_seconds=settings.entry.fill_timeout_seconds,
                    jump_url=jump_url,
                    today=trading_day,
                ),
            )
            return

        if self.broker is None:
            record(STATUS_SKIPPED, "no broker configured")
            result.add(
                REACTION_SKIPPED,
                error_note(
                    title="No broker configured",
                    detail=f"`{spec.occ_symbol}` passed every check but there is no broker to order through.",
                    jump_url=jump_url,
                ),
            )
            return

        # No PARSED card outside dry run: the BUY or NO FILL card that follows
        # says the same thing, and the two together read as a double post.

        # Claim the alert before the slow part, and before the order row that
        # references it. The order can take up to its timeout, and the fingerprint
        # has to be on record for that whole window or a second paste during it
        # would be ordered as well.
        record(STATUS_ACCEPTED, "entry order working", alert=alert)

        order_id = self.storage.record_order(
            occ_symbol=spec.occ_symbol,
            intent="ENTRY",
            side="BUY",
            qty=contracts,
            status="PENDING",
            alert_message_id=alert.message_id,
            order_type="MKT",
        )

        outcome = await execute_entry(
            self.broker,
            spec,
            contracts,
            timeout_seconds=settings.entry.fill_timeout_seconds,
        )
        self.storage.update_order(
            order_id,
            status=outcome.status,
            filled_qty=outcome.filled_qty,
            avg_fill_price=outcome.avg_price,
            detail=outcome.detail,
        )

        if not outcome.any_fill:
            record(STATUS_SKIPPED, f"entry not filled: {outcome.detail}")
            result.add(
                REACTION_SKIPPED,
                entry_unfilled(
                    option=alert.option,
                    qty=contracts,
                    detail=outcome.detail,
                    timeout_seconds=settings.entry.fill_timeout_seconds,
                    jump_url=jump_url,
                    today=trading_day,
                ),
            )
            return

        # Everything from here measures against the fill we actually got, never
        # the advisor's quoted entry or our own requested quantity.
        fill_price = outcome.avg_price or reference_price
        filled = outcome.filled_qty

        if not outcome.is_filled:
            result.add(
                REACTION_PLACED,
                partial_fill(
                    option=alert.option,
                    filled=filled,
                    requested=contracts,
                    fill_price=fill_price,
                    jump_url=jump_url,
                    today=trading_day,
                ),
            )

        if alert.average_down and self._merge_into_held(
            alert=alert,
            spec=spec,
            filled=filled,
            fill_price=fill_price,
            order_id=order_id,
            record=record,
            jump_url=jump_url,
            size_note=size_note,
            trading_day=trading_day,
            result=result,
        ):
            return

        state = PositionState(
            option=alert.option,
            entry_fill=fill_price,
            original_qty=filled,
            remaining_qty=filled,
            peak_bid=fill_price,
        )
        # The initial stop is set with the fill, not on the first poll: it is
        # on the record from the moment the position exists, and it rides on
        # the BUY card rather than following it as a card of its own.
        stop = initial_stop(fill_price, settings.rules())
        if stop is not None:
            apply_action(state, stop)
        position_id = self.storage.create_position(alert.message_id, state)
        self.storage.update_order(order_id, detail=f"position {position_id}")

        record(STATUS_ACCEPTED, f"filled {filled} @ {fill_price:.3f}", alert=alert)
        self.risk.record_entry(trading_day)
        result.accepted.append(alert)

        if self.manager is not None:
            self.manager.track(position_id, state, jump_url=jump_url)

        result.add(
            REACTION_PLACED,
            entry_filled(
                option=alert.option,
                qty=filled,
                fill_price=fill_price,
                cost=filled * fill_price * 100,
                jump_url=jump_url,
                # Our ladder, recomputed off the fill we actually got -- not
                # the one the card advertised off the advisor's entry.
                levels=[
                    (level, level_price(fill_price, level))
                    for level, pct in settings.trim.schedule
                    if pct > 0
                ],
                sizing_note=size_note,
                today=trading_day,
                advisor_entry=alert.entry_price,
                stop_price=state.stop_price,
                stop_pct=stop.locks_pct if stop is not None else None,
            ),
        )

    def _merge_into_held(
        self,
        *,
        alert: EntryAlert,
        spec,
        filled: int,
        fill_price: float,
        order_id: int,
        record,
        jump_url: str | None,
        size_note: str,
        trading_day: date,
        result: Handled,
    ) -> bool:
        """Fold an average-down's fill into the position already held in the
        same contract. Returns False when nothing is held -- including when the
        held position closed while this order was working -- and the caller
        then opens a new position as for any other buy.

        No awaits in here: the position manager polls the same state object,
        so the merge has to land in one step between its polls.
        """
        managed = self.manager.managed.get(spec.occ_symbol) if self.manager is not None else None
        if managed is not None and not managed.state.closed and managed.state.remaining_qty > 0:
            position_id, state, realized = managed.position_id, managed.state, managed.realized
        else:
            held = self.storage.position_for_symbol(spec.occ_symbol)
            if held is None:
                return False
            position_id, state = held
            if state.closed or state.remaining_qty <= 0:
                return False
            realized = self.storage.position_realized(position_id)

        change = average_into(state, filled, fill_price)
        self.storage.save_position(position_id, state, realized)
        self.storage.update_order(order_id, detail=f"average-down into position {position_id}")

        record(
            STATUS_ACCEPTED,
            f"averaged down: +{filled} @ {fill_price:.3f} -> {change.new_qty} @ {change.new_entry:.3f}",
            alert=alert,
        )
        self.risk.record_entry(trading_day)
        result.accepted.append(alert)

        if self.manager is not None and managed is None:
            self.manager.track(position_id, state, jump_url=jump_url)

        result.add(
            REACTION_PLACED,
            averaged_down(
                option=alert.option,
                added_qty=filled,
                fill_price=fill_price,
                held_qty=change.held_qty,
                old_entry=change.old_entry,
                new_qty=change.new_qty,
                new_entry=change.new_entry,
                cleared_stop=change.cleared_stop,
                levels=[
                    (level, level_price(change.new_entry, level))
                    for level, pct in self.settings.trim.schedule
                    if pct > 0
                ],
                jump_url=jump_url,
                sizing_note=size_note,
                today=trading_day,
            ),
        )
        return True

    async def _trade_budget(self, tier: str) -> tuple[Budget, bool] | None:
        """The budget for one trade, and whether the equity behind it was
        assumed.

        None means the equity read failed and the caller must skip the alert.
        With the unit expressed as a percent of equity, a failed read has no
        safe default: falling back to a configured number would size a live
        trade off a stale guess.

        dry_run is the one case where an assumed equity is correct -- it has no
        broker at all -- and the flag is what makes the card say so.
        """
        if self.broker is None:
            return self._budget_from(self.settings.risk.fallback_equity, tier), True

        try:
            snapshot = await self.broker.get_account()
        except BrokerError as exc:
            logger.warning("account equity lookup failed: %s", exc)
            return None

        equity = getattr(snapshot, "net_liquidation", 0.0) or 0.0
        if equity <= 0:
            # A zero net liquidation is a failed read, not an empty account:
            # IBKR reports it that way before the account summary arrives.
            logger.warning("account equity read as %r; refusing to size off it", equity)
            return None

        return self._budget_from(equity, tier), False

    def _budget_from(self, equity: float, tier: str) -> Budget:
        risk = self.settings.risk
        return trade_budget(
            equity,
            tier,
            unit_pct=risk.unit_pct_of_account,
            small_account_below=risk.small_account_below,
            small_account_budget_usd=risk.small_account_budget_usd,
            small_account_budget_pct=risk.small_account_budget_pct,
            lotto_multiplier=risk.lotto_multiplier,
            super_lotto_multiplier=risk.super_lotto_multiplier,
            ceiling_usd=risk.max_usd_per_trade,
            max_sizing_equity=self.settings.sizing_cap(),
        )

    async def _quote(self, spec) -> Quote | None:
        """Best-effort quote. A failure here is not fatal in dry run, where the
        alert's own entry price is the reference anyway."""
        if self.broker is None:
            return None
        try:
            return await self.broker.get_quote(spec)
        except BrokerError as exc:
            logger.warning("quote lookup failed for %s: %s", spec.occ_symbol, exc)
            return None
