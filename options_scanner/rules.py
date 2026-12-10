"""The position-management rules engine. Pure.

This module decides *what should happen* to an open position and nothing
else: it takes a `PositionState` and a bid, and returns a list of `Action`
intents. It never touches a broker, a clock, a database or Discord, which is
what makes the six price paths in the spec testable as plain data.

Two entry points, because the spec distinguishes a price event from a fill
event:

* `evaluate(state, bid, config)` -- quote-driven. Peak, trims, runner
  milestones, trail arming, trail ratchet, stop breach.
* `on_trim_fill(state, level_pct, config)` -- fill-driven. The breakeven stop
  is set when the first trim *fills*, not when it is signalled, because until
  it fills the contracts are still held.

`apply_action` is the single mutating function here, kept alongside the rules
so a test can advance a position without the position manager, the broker or
any I/O.

The rules mirror the advisor's published playstyle: sell half at +25%, another
quarter at +50%, move the stop to breakeven once trimmed, let the runner climb
75 -> 100 -> 150 -> 200 -> 500 -> 1000 -> 2000, and trail 60% below the peak
from +75% on.

In evaluation order:

1. **Peak** tracks the highest bid seen since entry.
2. **Trims** fire for every unfired rung the bid has reached, selling a
   fraction of the **original** position: 50% at +25%, 25% at +50%. A gap
   through both rungs fires each in order and still leaves the 25% runner.
3. **Runner levels** above the ladder sell nothing. They fire once each, so
   crossing one is a reportable milestone rather than a silent no-op.
4. **Breakeven** (on the first trim's fill) sets the stop to the actual entry
   fill. Before that the position has no stop at all.
5. **Trail arms** when the bid reaches the arming level.
6. **Trail** sets the stop to `peak * multiplier` -- 0.40 by default, i.e.
   60% below the peak, tightening to 0.55 above +200% and 0.70 above +500%.
   It is floored at the entry fill, so arming the trail can never install a
   stop that would book a loss.
4b. **Step stops** (when `stop_steps` is set) replace step 4: once the peak
   reaches a step's level the stop moves to that step's gain -- e.g. entry ->
   -35%, +25% -> breakeven, +75% -> +25%, +100% -> +50%. Price-driven, so a
   position too small to trim at a level still gets its stop.
6b. **Runner lock** (when `runner_lock_at_pct` is set): once the peak reaches
   it, a position whose runners outnumber its per-level sell by at least
   `runner_lock_min_over_sells` locks half its runners (rounded down) on their
   own stop, one level behind the price: +75% at +100%, +100% at +125%, ...
   The rest keep the normal stop. 7b checks that stop separately.
7. **Stop breach** requires the bid to sit at or below the stop for two
   consecutive quotes before exiting, so one bad tick on a wide 0DTE spread
   cannot flatten the position.

Worth knowing about rule 6: `peak * 0.40` sits *below* breakeven until the
peak reaches 2.5x entry (+150%). Between +75% and +150% the floor is doing all
the work and the trail is inert. That is what the guide describes, and it is
why the multiplier tightens at the high levels.

The stop only ever moves up. `apply_action` asserts it, so a rules bug that
tried to lower a stop would fail loudly rather than quietly give back profit.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Literal

from options_scanner.models import PositionState

# --- configuration ---------------------------------------------------------

# (level as whole percent, fraction of the *original* position to sell).
#
# The fractions are of the original size, not of the remainder, because that
# is what "sell half at +25%, another quarter at +50%" means: half, then a
# quarter, leaving a quarter to run. Measuring off the remainder would sell
# half then an eighth and leave three eighths.
#
# `trim_qty` still clamps every rung so the runner survives, which is what
# keeps the rule safe on a 2- or 3-contract position.
DEFAULT_TRIM_SCHEDULE: tuple[tuple[int, float], ...] = (
    (25, 0.50),
    (50, 0.25),
)

# Levels the runner climbs through after the ladder is done. Nothing is sold
# here -- each one is a milestone worth reporting, and crossing one can
# tighten the trail via DEFAULT_TRAIL_SCHEDULE.
DEFAULT_RUNNER_LEVELS: tuple[int, ...] = (75, 100, 150, 200, 500, 1000, 2000)

# (peak gain in whole percent at or above which it applies, multiplier of the
# peak). 0.40 is the guide's default: trail 60% below the peak. It tightens as
# the gain gets large, because handing back 60% of a +500% runner is a lot of
# money to give to noise.
DEFAULT_TRAIL_SCHEDULE: tuple[tuple[int, float], ...] = (
    (0, 0.40),
    (200, 0.55),
    (500, 0.70),
)


@dataclass(frozen=True)
class RulesConfig:
    trim_schedule: tuple[tuple[int, float], ...] = DEFAULT_TRIM_SCHEDULE

    # Levels above the ladder that sell nothing but are still reported once.
    runner_levels: tuple[int, ...] = DEFAULT_RUNNER_LEVELS

    # Also report the runner at every multiple of this step above the last
    # trim rung, with no upper end: 25 gives +75, +100, +125, +150, ... None
    # reports only runner_levels.
    runner_step_pct: int | None = None

    # The peak trail (rules 5 and 6). Off = it never arms, and the step
    # stops (or breakeven) are the only stop.
    trail_enabled: bool = True

    # The level at which the trailing stop starts working.
    trail_arm_pct: int = 75

    # How far below the peak the trail sits, as a multiplier of the peak,
    # banded by how far the position has run. See DEFAULT_TRAIL_SCHEDULE.
    trail_schedule: tuple[tuple[int, float], ...] = DEFAULT_TRAIL_SCHEDULE

    # The trim whose fill promotes the stop to breakeven. Unused when
    # stop_steps is set: the steps own the stop from the first level on.
    breakeven_after_level_pct: int = 25

    # Step stops: (level reached in whole percent, stop moves to this percent
    # gain). Driven by the price, not by a trim fill, so a position too small
    # to trim at a level still gets that level's stop. E.g.
    #   ((25, 0), (75, 25), (100, 50))
    # = breakeven at +25%, then the stop trails two levels behind the price
    # and holds at +50% above +100%. A step at level 0 is the initial stop,
    # set from entry: (0, -35) stops out at -35% until a later step lifts it.
    # Empty = the original breakeven-on-fill.
    stop_steps: tuple[tuple[int, float], ...] = ()

    # Consecutive quotes at or below the stop required to exit. 0DTE spreads
    # are wide enough that a single print through the stop is often noise.
    confirm_breaches: int = 2

    # Never trim the position below this. The runner is the whole point of
    # the ladder.
    min_runner_contracts: int = 1

    # How a trim's contract count is rounded. "up" (ceil) de-risks a small
    # position hardest but makes the runner count jump: at 16% a level, 7
    # contracts sell 2 each and keep 1. "nearest" (minimum 1) sells 1 each and
    # keeps 3. See trim_qty.
    trim_rounding: Literal["up", "nearest"] = "up"

    # The runner lock (None = off). Once the peak reaches runner_lock_at_pct,
    # a position whose runners outnumber its per-level sell by at least
    # runner_lock_min_over_sells locks half its runners (rounded down) on a
    # stop of their own that trails one level behind the price: the highest
    # runner_lock_step_pct step reached, less runner_lock_lag_pct. At 100/25/25
    # that is +75% at +100%, +100% at +125%, +125% at +150%, with no upper
    # end. The other runners keep the normal stop.
    runner_lock_at_pct: int | None = None
    runner_lock_lag_pct: int = 25
    runner_lock_step_pct: int = 25
    runner_lock_min_over_sells: int = 2

    def __post_init__(self) -> None:
        if not self.trim_schedule:
            raise ValueError("trim_schedule must not be empty")
        levels = [level for level, _ in self.trim_schedule]
        if levels != sorted(levels):
            raise ValueError(f"trim_schedule must be in ascending level order, got {levels}")
        if len(set(levels)) != len(levels):
            raise ValueError(f"trim_schedule has duplicate levels: {levels}")
        for level, fraction in self.trim_schedule:
            if level <= 0:
                raise ValueError(f"trim level must be a positive percent, got {level}")
            if not 0.0 <= fraction <= 1.0:
                raise ValueError(f"trim fraction for +{level}% must be in [0, 1], got {fraction}")

        runners = list(self.runner_levels)
        if runners != sorted(runners):
            raise ValueError(f"runner_levels must be in ascending order, got {runners}")
        if len(set(runners)) != len(runners):
            raise ValueError(f"runner_levels has duplicates: {runners}")
        # A level that is both a trim rung and a runner level would fire twice
        # in one ladder and the second one would find it already consumed.
        clash = sorted(set(runners) & set(levels))
        if clash:
            raise ValueError(f"levels appear in both trim_schedule and runner_levels: {clash}")
        for level in runners:
            if level <= 0:
                raise ValueError(f"runner level must be a positive percent, got {level}")

        if not self.trail_schedule:
            raise ValueError("trail_schedule must not be empty")
        thresholds = [t for t, _ in self.trail_schedule]
        if thresholds[0] != 0:
            raise ValueError(
                f"trail_schedule must start at a 0% threshold so every peak is covered, "
                f"got {thresholds[0]}"
            )
        if thresholds != sorted(thresholds):
            raise ValueError(f"trail_schedule must be in ascending threshold order, got {thresholds}")
        if len(set(thresholds)) != len(thresholds):
            raise ValueError(f"trail_schedule has duplicate thresholds: {thresholds}")
        multipliers = [m for _, m in self.trail_schedule]
        for threshold, multiplier in self.trail_schedule:
            if not 0.0 < multiplier < 1.0:
                # 1.0 would park the stop on the peak and exit on the first
                # tick down; 0.0 or less is not a stop at all.
                raise ValueError(
                    f"trail multiplier at +{threshold}% must be in (0, 1), got {multiplier}"
                )
        if multipliers != sorted(multipliers):
            raise ValueError(
                f"trail_schedule multipliers must not loosen as the gain grows, got {multipliers}"
            )

        step_levels = [level for level, _ in self.stop_steps]
        if step_levels != sorted(step_levels):
            raise ValueError(f"stop_steps must be in ascending level order, got {step_levels}")
        if len(set(step_levels)) != len(step_levels):
            raise ValueError(f"stop_steps has duplicate levels: {step_levels}")
        step_stops = [stop for _, stop in self.stop_steps]
        for level, stop in self.stop_steps:
            # 0 is the entry: a step there is the initial stop, e.g. (0, -35).
            if level < 0:
                raise ValueError(f"stop step level cannot be negative, got {level}")
            # At or above the level, the step would install a stop at or
            # above the bid that triggered it and sell on the next quote.
            if not -100.0 < stop < level:
                raise ValueError(
                    f"stop step at +{level}% must move the stop below +{level}% "
                    f"(and above -100%), got {stop}"
                )
        if step_stops != sorted(step_stops):
            raise ValueError(f"stop_steps must not loosen as the level rises, got {step_stops}")

        if self.runner_step_pct is not None and self.runner_step_pct <= 0:
            raise ValueError(f"runner_step_pct must be a positive percent, got {self.runner_step_pct}")

        if self.confirm_breaches < 1:
            raise ValueError(f"confirm_breaches must be at least 1, got {self.confirm_breaches}")
        if self.runner_lock_at_pct is not None:
            if self.runner_lock_at_pct <= 0:
                raise ValueError(f"runner_lock_at_pct must be a positive percent, got {self.runner_lock_at_pct}")
            if self.runner_lock_step_pct <= 0:
                raise ValueError(f"runner_lock_step_pct must be positive, got {self.runner_lock_step_pct}")
            # Zero would park the stop on the level that set it; the lock
            # would sell on the first tick down.
            if not 0 < self.runner_lock_lag_pct < self.runner_lock_at_pct + 100:
                raise ValueError(
                    f"runner_lock_lag_pct must be above 0 and keep the stop above -100%, "
                    f"got {self.runner_lock_lag_pct}"
                )
            if self.runner_lock_min_over_sells < 0:
                raise ValueError(
                    f"runner_lock_min_over_sells cannot be negative, got {self.runner_lock_min_over_sells}"
                )

        if self.trim_rounding not in ("up", "nearest"):
            raise ValueError(f"trim_rounding must be 'up' or 'nearest', got {self.trim_rounding!r}")
        if self.min_runner_contracts < 0:
            raise ValueError(f"min_runner_contracts cannot be negative, got {self.min_runner_contracts}")

    @property
    def ladder(self) -> tuple[tuple[int, float | None], ...]:
        """Every level the bid can cross, in ascending order.

        A trim rung carries its fraction; a runner level carries None, which
        is how `evaluate` tells "sell this fraction" from "report this and
        sell nothing".
        """
        rungs: list[tuple[int, float | None]] = [(level, fraction) for level, fraction in self.trim_schedule]
        rungs.extend((level, None) for level in self.runner_levels)
        return tuple(sorted(rungs, key=lambda rung: rung[0]))

    @property
    def all_levels(self) -> tuple[int, ...]:
        return tuple(level for level, _ in self.ladder)

    def _first_step(self) -> int:
        """The first stepped runner level: the first multiple of the step
        above the last trim rung, so the stepping never lands on a trim."""
        step = self.runner_step_pct or 0
        top = max(level for level, _ in self.trim_schedule)
        return (top // step + 1) * step

    def ladder_through(self, entry_fill: float, bid: float) -> list[tuple[int, float | None]]:
        """The ladder plus every stepped runner level the bid has reached.

        The stepped levels have no upper end, so they cannot live in the fixed
        `ladder` tuple; they are generated up to the current bid. Sorted and
        de-duplicated against the listed levels.
        """
        rungs: dict[int, float | None] = dict(self.ladder)
        if self.runner_step_pct:
            level = self._first_step()
            while bid >= level_price(entry_fill, level):
                rungs.setdefault(level, None)
                level += self.runner_step_pct
        return sorted(rungs.items())


# --- actions ---------------------------------------------------------------


@dataclass(frozen=True)
class UpdatePeak:
    """The bid set a new high. Emitted only when the peak actually advances."""

    price: float


@dataclass(frozen=True)
class Trim:
    """Sell `qty` because the bid reached +`level_pct`%. The caller may
    combine several of these into one order (spec section 4)."""

    level_pct: int
    qty: int
    trigger_price: float


@dataclass(frozen=True)
class RunnerLevel:
    """The runner crossed +`level_pct`%. Nothing is sold.

    Distinct from `Trim(qty=0)` so it can be reported: these are the levels
    the guide has the runner climbing through, and a milestone nobody can see
    is indistinguishable from the bot having stalled.
    """

    level_pct: int
    trigger_price: float


@dataclass(frozen=True)
class SetStop:
    price: float
    reason: Literal["breakeven", "trail"]
    # Set by a step stop, for the card: the level the price reached, and the
    # gain the new stop locks in. None for breakeven-on-fill and the peak trail.
    level_pct: int | None = None
    locks_pct: float | None = None


@dataclass(frozen=True)
class ArmTrail:
    """The trail is live from here on."""

    at_price: float


@dataclass(frozen=True)
class LockRunners:
    """The runner lock fired: `qty` of the `runners` held now trail one level
    behind the price on a stop of their own, starting at `stop_price`."""

    qty: int
    runners: int
    stop_price: float
    level_pct: int
    locks_pct: int


@dataclass(frozen=True)
class SetLockStop:
    """The locked runners' stop moved up one level."""

    price: float
    level_pct: int
    locks_pct: int


# Which contracts a breach or stop-out is about: "all" is the normal stop on
# everything held, "locked" the runner lock's own stop on its own contracts.
Tranche = Literal["all", "locked"]


@dataclass(frozen=True)
class Breach:
    """The bid is at or below the stop, but the confirmation window has not
    closed yet. Recorded rather than acted on."""

    count: int
    required: int
    bid: float
    tranche: Tranche = "all"


@dataclass(frozen=True)
class ClearBreach:
    """The bid recovered above the stop before the window closed."""

    tranche: Tranche = "all"


@dataclass(frozen=True)
class StopOut:
    """Confirmed. Sell at a marketable limit: everything remaining, or with
    tranche="locked" only the locked runners."""

    qty: int
    stop_price: float
    bid: float
    tranche: Tranche = "all"


Action = (
    UpdatePeak | Trim | RunnerLevel | SetStop | ArmTrail | LockRunners | SetLockStop
    | Breach | ClearBreach | StopOut
)


# --- price helpers ---------------------------------------------------------


def round_price(price: float) -> float:
    """Round to a cent. Applied to stop prices, which become order prices and
    so have to sit on a tick. The 1e-9 nudge keeps a value like 0.665 from
    landing on whichever side of the tick binary float happens to put it."""
    return round(price + 1e-9, 2)


def level_price(entry_fill: float, level_pct: int) -> float:
    """The bid at which +`level_pct`% is reached, measured from the actual
    entry fill -- never from the advisor's quoted entry.

    Deliberately *not* rounded to a cent. Bids arrive in cents, so rounding
    0.475 * 1.25 = 0.59375 down to 0.59 would fire the +25% trim at a real
    gain of +24.2%. Comparing against the exact threshold means the level
    fires only once the gain has genuinely been reached (here, at 0.60).
    Callers format this for display; they must not round it for comparison.
    """
    return entry_fill * (1.0 + level_pct / 100.0)


def trail_multiplier(
    entry_fill: float,
    peak_bid: float,
    schedule: tuple[tuple[int, float], ...] = DEFAULT_TRAIL_SCHEDULE,
) -> float:
    """The fraction of the peak the stop sits at, for the band the peak gain
    falls in. The highest threshold at or below the gain wins.

    The band boundary is tested with `level_price`, exactly as the ladder
    tests its rungs, so "the peak has reached +200%" means one thing in this
    module rather than two. Comparing a divided-out gain percent against the
    threshold instead would disagree with the ladder by a tick at the
    boundary -- enough for the stop to tighten before the card that explains
    why it tightened.
    """
    multiplier = schedule[0][1]
    for threshold, candidate in schedule:
        if peak_bid >= level_price(entry_fill, threshold):
            multiplier = candidate
        else:
            break
    return multiplier


def trail_stop_price(
    entry_fill: float,
    peak_bid: float,
    schedule: tuple[tuple[int, float], ...] = DEFAULT_TRAIL_SCHEDULE,
) -> float:
    """Trail below the peak: `peak * multiplier`, floored at the entry fill.

    The floor matters. At the default 0.40 the raw trail sits below entry
    until the peak reaches 2.5x entry, so without it, arming the trail at
    +75% would install a stop that books a loss on a position that is up 75%.
    Flooring it means the stop is `max(breakeven, 60% below the peak)` -- the
    trail takes over only once it is genuinely worth more than breakeven.
    """
    multiplier = trail_multiplier(entry_fill, peak_bid, schedule)
    return round_price(max(peak_bid * multiplier, entry_fill))


def trim_qty(
    original_qty: int,
    remaining: int,
    fraction: float,
    min_runner: int,
    rounding: Literal["up", "nearest"] = "up",
) -> int:
    """How many contracts one trim sells.

    The fraction is of `original_qty` -- the size that actually filled -- so
    the two rungs sell half and a quarter of the position and leave a quarter
    running, rather than compounding down the remainder.

    Rounded **up**, so a small position still de-risks: at 2 contracts a
    quarter is 0.5, and rounding down would mean a position that never trims
    and therefore never earns its breakeven stop. Clamped against `remaining`
    so at least `min_runner` contracts always survive -- that clamp, not the
    rounding, is what stops the ladder from closing the position.

    `rounding="nearest"` rounds half up instead, with a minimum of 1 so a
    small position still trims: 7 x 0.16 = 1.12 sells 1 rather than 2, and
    13 x 0.16 = 2.08 sells 2 rather than 3, keeping more runners.
    """
    if fraction <= 0.0 or remaining <= min_runner:
        return 0
    exact = original_qty * fraction
    if rounding == "nearest":
        # floor(x + 0.5), not round(): Python's round() is banker's rounding.
        # The 1e-9 keeps a float like 2.4999999 from landing on the wrong side.
        wanted = max(1, math.floor(exact + 0.5 + 1e-9))
    else:
        wanted = math.ceil(exact)
    return max(0, min(wanted, remaining - min_runner))


def planned_trims(original_qty: int, config: RulesConfig) -> tuple[int, ...]:
    """What each trim rung sells on a position of `original_qty`, if every
    rung fires and fills. Pure; the same trim_qty the ladder uses."""
    remaining = original_qty
    sells: list[int] = []
    for _, fraction in config.trim_schedule:
        qty = trim_qty(original_qty, remaining, fraction, config.min_runner_contracts, config.trim_rounding)
        sells.append(qty)
        remaining -= qty
    return tuple(sells)


def runner_lock_qty(original_qty: int, runners: int, config: RulesConfig) -> int:
    """How many of `runners` the lock takes: half, rounded down, when the
    runners outnumber the per-level sell by at least
    runner_lock_min_over_sells. 0 means the size does not qualify.

    With 16% a level, rounded to nearest: 9 contracts sell 1 a level and keep
    5 runners, so 2 lock. 16 sell 3 and keep 4 -- only 1 more -- so none do.
    """
    if config.runner_lock_at_pct is None or runners <= 0:
        return 0
    per_level = max(planned_trims(original_qty, config), default=0)
    if per_level <= 0 or runners - per_level < config.runner_lock_min_over_sells:
        return 0
    return runners // 2


def initial_stop(entry_fill: float, config: RulesConfig) -> SetStop | None:
    """The level-0 step stop, set from the entry fill -- e.g. (0, -35) is a
    stop at 65% of the fill. None when no level-0 step is configured.

    The same price `evaluate` arrives at on the first quote, so a position
    created with this stop already set produces no second "initial" card.
    """
    for level, locks in config.stop_steps:
        if level == 0:
            return SetStop(
                price=round_price(level_price(entry_fill, locks)),
                reason="breakeven" if locks == 0 else "trail",
                level_pct=0,
                locks_pct=locks,
            )
    return None


def runner_lock_level(entry_fill: float, peak_bid: float, config: RulesConfig) -> tuple[int, int, float] | None:
    """(level reached, level the stop locks, stop price) for the locked
    runners, or None below the lock's first level. The level is the highest
    step the peak has reached, so a gap moves the stop once, to the top."""
    first = config.runner_lock_at_pct
    if first is None or peak_bid < level_price(entry_fill, first):
        return None
    level = first
    while peak_bid >= level_price(entry_fill, level + config.runner_lock_step_pct):
        level += config.runner_lock_step_pct
    locks = level - config.runner_lock_lag_pct
    return level, locks, round_price(level_price(entry_fill, locks))


# --- the rules -------------------------------------------------------------


def evaluate(state: PositionState, bid: float, config: RulesConfig | None = None) -> list[Action]:
    """Decide what one quote implies. Pure: returns intents, mutates nothing.

    Deliberately takes no clock. Time-based behaviour (the near-close warning,
    and the forced exit if it is ever enabled) belongs to the position
    manager, which owns the market calendar; keeping it out of here is what
    makes a price path reproducible as a plain list of bids.
    """
    config = config or RulesConfig()
    actions: list[Action] = []

    if state.closed or state.remaining_qty <= 0 or bid <= 0:
        return actions

    # 1. Peak. Read from a local, since later rules in this same call must
    #    see the updated peak -- a gap that sets a new high should trail off
    #    that high immediately, not one quote later.
    peak = state.peak_bid
    if bid > peak:
        peak = bid
        actions.append(UpdatePeak(price=bid))

    # 2/3. The ladder. Trim rungs sell a fraction of the original size;
    #      runner levels above them sell nothing and are reported instead.
    #      A gap through several levels fires each one in ascending order.
    remaining = state.remaining_qty
    for level_pct, fraction in config.ladder_through(state.entry_fill, bid):
        if level_pct in state.fired_levels:
            continue
        if bid < level_price(state.entry_fill, level_pct):
            continue
        if fraction is None:
            actions.append(RunnerLevel(level_pct=level_pct, trigger_price=bid))
            continue
        qty = trim_qty(
            state.original_qty, remaining, fraction, config.min_runner_contracts, config.trim_rounding
        )
        if qty > 0:
            actions.append(Trim(level_pct=level_pct, qty=qty, trigger_price=bid))
            remaining -= qty
        else:
            # The level is still consumed. A position already down to its
            # runner means "nothing to sell here", not "try again on the
            # next tick".
            actions.append(Trim(level_pct=level_pct, qty=0, trigger_price=bid))

    # 4. Breakeven is not here -- it is driven by the trim's fill, in
    #    on_trim_fill(). Until those contracts actually sell, we still hold
    #    them, and a stop premised on a fill that never happened would be a
    #    lie about how protected the position is.

    # 4b. Step stops. The highest step the peak has reached sets the stop;
    #     a gap through several steps moves it once, to the highest. Driven
    #     by the price rather than a fill, so a 1-contract position that
    #     never trims is still protected. Each step's stop sits below its
    #     own level (validated), so this cannot install a stop above the bid
    #     that reached it.
    stop = state.stop_price
    #     A level-0 step (the initial stop) is reached from entry, whatever
    #     the peak: a position that only ever goes down must still get it.
    reached = [
        (level, locks) for level, locks in config.stop_steps
        if level == 0 or peak >= level_price(state.entry_fill, level)
    ]
    if reached:
        level, locks = reached[-1]
        candidate = round_price(level_price(state.entry_fill, locks))
        if stop is None or candidate > stop:
            stop = candidate
            actions.append(
                SetStop(
                    price=candidate,
                    reason="breakeven" if locks == 0 else "trail",
                    level_pct=level,
                    locks_pct=locks,
                )
            )

    # 5. Arm the trail.
    armed = state.trail_armed and config.trail_enabled
    if (
        config.trail_enabled
        and not armed
        and bid >= level_price(state.entry_fill, config.trail_arm_pct)
    ):
        armed = True
        actions.append(ArmTrail(at_price=bid))

    # 6. Ratchet the trail. Only ever upward. The candidate is floored at the
    #    entry fill inside trail_stop_price, so this cannot install a losing
    #    stop on a winning position.
    if armed:
        candidate = trail_stop_price(state.entry_fill, peak, config.trail_schedule)
        if stop is None or candidate > stop:
            stop = candidate
            actions.append(SetStop(price=candidate, reason="trail"))

    # 6b. The runner lock. Fires once, the first time the peak reaches its
    #     level on a position that qualifies, counting the runners left after
    #     this quote's trims. After that the locked runners' stop ratchets up
    #     one level at a time, only ever upward.
    lock_qty = state.lock_qty
    lock_stop = state.lock_stop
    lock = runner_lock_level(state.entry_fill, peak, config)
    if lock is not None:
        level, locks, candidate = lock
        if not state.lock_armed:
            qty = runner_lock_qty(state.original_qty, remaining, config)
            if qty > 0:
                lock_qty, lock_stop = qty, candidate
                actions.append(
                    LockRunners(
                        qty=qty, runners=remaining, stop_price=candidate,
                        level_pct=level, locks_pct=locks,
                    )
                )
        elif lock_qty > 0 and (lock_stop is None or candidate > lock_stop):
            lock_stop = candidate
            actions.append(SetLockStop(price=candidate, level_pct=level, locks_pct=locks))

    # 7. Stop breach, with confirmation. Checked last: a bid cannot be both
    #    at a trim level and under the stop, because the stop never exceeds
    #    breakeven until the trail arms, and the trail only arms once every
    #    lower level has already fired. A step stop sits below the level that
    #    set it, and every trim at or below the peak has already fired, so the
    #    same holds with steps.
    stopped_out = False
    if stop is not None and bid <= stop:
        count = state.consecutive_breaches + 1
        if count >= config.confirm_breaches:
            actions.append(StopOut(qty=state.remaining_qty, stop_price=stop, bid=bid))
            stopped_out = True
        else:
            actions.append(Breach(count=count, required=config.confirm_breaches, bid=bid))
    elif state.consecutive_breaches:
        actions.append(ClearBreach())

    # 7b. The locked runners' own stop, with its own confirmation count. It
    #     sits above the normal stop, so it usually trips first and the other
    #     runners carry on. When the normal stop trips too, its StopOut
    #     already sells everything, the locked runners included.
    if not stopped_out and lock_qty > 0 and lock_stop is not None:
        if bid <= lock_stop:
            count = state.lock_breaches + 1
            if count >= config.confirm_breaches:
                actions.append(
                    StopOut(qty=min(lock_qty, state.remaining_qty), stop_price=lock_stop, bid=bid, tranche="locked")
                )
            else:
                actions.append(
                    Breach(count=count, required=config.confirm_breaches, bid=bid, tranche="locked")
                )
        elif state.lock_breaches:
            actions.append(ClearBreach(tranche="locked"))

    return actions


def on_trim_fill(
    state: PositionState,
    level_pct: int,
    config: RulesConfig | None = None,
) -> list[Action]:
    """Decide what a filled trim implies. Pure.

    Only one thing today: the first trim filling promotes the stop to the
    actual entry fill, which is the moment the trade stops being able to lose
    money. `>=` rather than `==` so a gap that fills the +25% and +50% trims
    in one combined order still promotes, and so does a position whose first
    trim was a later rung.
    """
    config = config or RulesConfig()
    if state.closed:
        return []
    if config.stop_steps:
        return []  # the step stops already moved it, on the price
    if level_pct < config.breakeven_after_level_pct:
        return []
    breakeven = round_price(state.entry_fill)
    if state.stop_price is not None and state.stop_price >= breakeven:
        return []  # the trail already guarantees more than breakeven
    return [SetStop(price=breakeven, reason="breakeven")]


# --- state advancement -----------------------------------------------------


def apply_action(state: PositionState, action: Action) -> None:
    """Fold one action into `state`. The only mutating function in this
    module, used by the position manager and by the price-path tests.

    Note that `Trim` here reduces the remaining quantity, which models a
    filled trim. The live position manager applies it when the fill arrives,
    not when the intent is produced.
    """
    if isinstance(action, UpdatePeak):
        state.peak_bid = max(state.peak_bid, action.price)

    elif isinstance(action, Trim):
        state.fired_levels = state.fired_levels | {action.level_pct}
        if action.qty:
            if action.qty > state.remaining_qty:
                raise ValueError(
                    f"trim of {action.qty} exceeds the {state.remaining_qty} contracts held"
                )
            state.remaining_qty -= action.qty

    elif isinstance(action, RunnerLevel):
        # Consumed exactly like a trim rung, so the milestone is reported once
        # rather than on every quote above it.
        state.fired_levels = state.fired_levels | {action.level_pct}

    elif isinstance(action, SetStop):
        if state.stop_price is not None and action.price < state.stop_price:
            raise ValueError(
                f"stop would move down from {state.stop_price} to {action.price}; "
                "the effective stop must never decrease"
            )
        state.stop_price = action.price
        state.stop_reason = action.reason

    elif isinstance(action, ArmTrail):
        state.trail_armed = True

    elif isinstance(action, LockRunners):
        state.lock_armed = True
        state.lock_qty = min(action.qty, state.remaining_qty)
        state.lock_stop = action.stop_price
        state.lock_breaches = 0

    elif isinstance(action, SetLockStop):
        if state.lock_stop is not None and action.price < state.lock_stop:
            raise ValueError(
                f"lock stop would move down from {state.lock_stop} to {action.price}; "
                "the effective stop must never decrease"
            )
        state.lock_stop = action.price

    elif isinstance(action, Breach):
        if action.tranche == "locked":
            state.lock_breaches = action.count
        else:
            state.consecutive_breaches = action.count

    elif isinstance(action, ClearBreach):
        if action.tranche == "locked":
            state.lock_breaches = 0
        else:
            state.consecutive_breaches = 0

    elif isinstance(action, StopOut):
        if action.qty > state.remaining_qty:
            raise ValueError(
                f"stop-out of {action.qty} exceeds the {state.remaining_qty} contracts held"
            )
        state.remaining_qty -= action.qty
        if action.tranche == "locked":
            state.lock_qty = max(0, state.lock_qty - action.qty)
            state.lock_breaches = 0
        else:
            state.consecutive_breaches = 0
        # Whatever sold, the lock can never hold more than is left.
        state.lock_qty = min(state.lock_qty, state.remaining_qty)
        if state.lock_qty == 0:
            state.lock_stop = None
            state.lock_breaches = 0
        if state.remaining_qty <= 0:
            state.closed = True

    else:  # pragma: no cover - exhaustive over Action
        raise TypeError(f"unknown action {action!r}")


@dataclass(frozen=True)
class AveragedDown:
    """What an average-down changed, for the card that reports it."""

    old_entry: float
    new_entry: float
    held_qty: int
    added_qty: int
    new_qty: int
    cleared_stop: float | None


def average_into(state: PositionState, added_qty: int, added_price: float) -> AveragedDown:
    """Merge a buy into a position already held. Mutates `state`.

    IBKR keeps one position per contract, so buying more of a held contract
    is one bigger position, and the bot has to manage it as one. The rule is
    the advisor's own ("Trim Targets (new avg)"): re-base on the new average.

    * entry  -- the weighted average over the contracts still HELD plus the
      ones added. Contracts already sold are realized and stay out of it.
    * ladder -- starts over. The fractions apply to the new total, and no
      level has fired yet against the new entry.
    * stop   -- cleared. An average-down is treated as a normal buy, and a
      normal buy has no stop until its first trim fills. Kept, a break-even
      stop from the old entry would usually sit above the price being added
      at, and would sell the whole enlarged position on the next quote.
    * peak and trail reset to the add, as for any new entry.

    This is the one deliberate exception to "the stop never moves down".
    It is the trader's explicit instruction rather than anything the rules
    engine decides, which is why it lives outside apply_action.
    """
    if state.closed or state.remaining_qty <= 0:
        raise ValueError("cannot average into a closed position; open a new one instead")
    if added_qty <= 0 or added_price <= 0:
        raise ValueError(f"an average-down needs a positive quantity and price, got {added_qty} @ {added_price}")

    held = state.remaining_qty
    total = held + added_qty
    old_entry = state.entry_fill
    cleared = state.stop_price

    state.entry_fill = (held * old_entry + added_qty * added_price) / total
    state.original_qty = total
    state.remaining_qty = total
    state.fired_levels = frozenset()
    state.peak_bid = added_price
    state.trail_armed = False
    state.lock_armed = False
    state.lock_qty = 0
    state.lock_stop = None
    state.lock_breaches = 0
    state.stop_price = None
    state.stop_reason = None
    state.consecutive_breaches = 0

    return AveragedDown(
        old_entry=old_entry,
        new_entry=state.entry_fill,
        held_qty=held,
        added_qty=added_qty,
        new_qty=total,
        cleared_stop=cleared,
    )


def next_level(state: PositionState, config: RulesConfig | None = None) -> tuple[int, float] | None:
    """The next unfired level and its price, for `!status`. None once the
    whole ladder -- trims and runner levels alike -- is exhausted, which with
    a runner step never happens: there is always another step."""
    config = config or RulesConfig()
    candidates = [level for level in config.all_levels if level not in state.fired_levels]
    if config.runner_step_pct:
        level = config._first_step()
        while level in state.fired_levels:
            level += config.runner_step_pct
        candidates.append(level)
    if not candidates:
        return None
    level_pct = min(candidates)
    return level_pct, level_price(state.entry_fill, level_pct)


__all__ = [
    "AveragedDown",
    "DEFAULT_RUNNER_LEVELS",
    "DEFAULT_TRAIL_SCHEDULE",
    "DEFAULT_TRIM_SCHEDULE",
    "Action",
    "ArmTrail",
    "Breach",
    "ClearBreach",
    "RulesConfig",
    "RunnerLevel",
    "SetStop",
    "StopOut",
    "Trim",
    "LockRunners",
    "SetLockStop",
    "Tranche",
    "UpdatePeak",
    "apply_action",
    "average_into",
    "evaluate",
    "initial_stop",
    "level_price",
    "next_level",
    "on_trim_fill",
    "planned_trims",
    "runner_lock_level",
    "runner_lock_qty",
    "round_price",
    "trail_multiplier",
    "trail_stop_price",
    "trim_qty",
]
