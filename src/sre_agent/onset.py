"""When did a failure begin: worked out from a service's history, whichever platform recorded it (ADR-0008).

The model never sees the history, only what is concluded from it: a day of samples would not fit its context."""

from dataclasses import dataclass
from datetime import datetime, timedelta

from sre_agent.report import Onset

# The baseline is read this long before the Alert, or before the failure when that came first.
BASELINE_BEFORE = timedelta(minutes=5)
# What happens later than this after the Alert started did not cause it; a cause can show up one sample late.
ONSET_SLACK = timedelta(minutes=1)


@dataclass(frozen=True)
class History:
    """What a metrics platform recorded about one service, oldest first."""

    up: list[tuple[datetime, bool]]  # each sample: did the service answer
    starts: list[datetime]  # when each process that was seen had started

    def up_at(self, at: datetime) -> bool | None:
        """The last sample of the five minutes before; None when there is none."""
        return next((up for t, up in reversed(self.up) if at - BASELINE_BEFORE < t <= at), None)

    def restarts(self, after: datetime, until: datetime) -> list[datetime]:
        return [s for s in self.starts[1:] if after < s <= until]  # the first one seen replaced nothing


@dataclass(frozen=True)
class OnsetLimits:
    """People set these per service in the configuration; the model cannot."""

    same_incident_gap_min: float = 15  # failures closer together than this are one incident
    lookback_min: float = 60  # an incident older than this at the Alert is not what the Alert is about

    def __post_init__(self):
        for name, value in vars(self).items():
            if isinstance(value, bool) or not isinstance(value, int | float) or not value > 0:
                raise ValueError(f"onset: {name} must be a number of minutes above 0, not {value!r}")

    @property
    def gap(self) -> timedelta:
        return timedelta(minutes=self.same_incident_gap_min)

    @property
    def lookback(self) -> timedelta:
        return timedelta(minutes=self.lookback_min)


def _outages(history: History, ended_at: datetime | None, until: datetime) -> list[tuple[datetime, datetime]]:
    """Every stretch the service was failing, from missing answers, restarts and its last exit."""
    # a start after a pause in the recording is no failure; slack, as clocks differ and a sample can look older than its process
    found = [(s, s) for s in history.starts[1:] if history.up_at(s - ONSET_SLACK) is not None] + ([(ended_at, ended_at)] if ended_at else [])
    down_since = None
    for at, up in history.up:
        if not up:
            down_since = down_since or at
        elif down_since:
            found.append((down_since, at))
            down_since = None
    if down_since:
        found.append((down_since, until))
    merged: list[tuple[datetime, datetime]] = []
    for begin, end in sorted(o for o in found if o[0] <= until):
        # one exit shows up as an exit, missing answers and a new process, a few seconds apart
        if merged and begin <= merged[-1][1] + ONSET_SLACK:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((begin, end))
    return merged


def date_event(history: History | None, alert_start: datetime, latest: datetime, limits: OnsetLimits, at: datetime) -> tuple[Onset, datetime | None]:
    """When something that happens once, like a clean stop, happened: at its own time, whatever failed around it."""
    if at < alert_start - limits.lookback:
        return "long before the Alert", at
    if at > latest:
        return "after the Alert", at
    if not history or not history.up or _answered_since(history, alert_start, at):
        return "unknown", None
    if not any(up for _, up in history.up):
        return "same before the Alert", None
    before = history.up_at(baseline_at(alert_start, at))
    return ("unknown" if before is None else "new" if before else "same before the Alert"), at


def _answered_since(history: History, alert_start: datetime, ended_at: datetime) -> bool:
    """Something else has answered for this service since it went down."""
    last_at, last_up = history.up[-1]
    return last_up and ended_at < alert_start - ONSET_SLACK and last_at > ended_at + ONSET_SLACK


def find_onset(history: History | None, alert_start: datetime, latest: datetime, limits: OnsetLimits,
               ended_at: datetime | None = None, running: bool = True, looping: bool = False) -> tuple[Onset, datetime | None]:
    """When the incident behind the service's last crash or restart began, and what that means for the Alert.

    ended_at is its last exit when the platform knows it; looping: it was restarted before that exit too.
    latest is the last instant that can still explain the Alert."""
    if ended_at and ended_at < alert_start - limits.lookback:
        return "long before the Alert", ended_at
    outages = _outages(history, ended_at, latest) if history else []
    if ended_at and ended_at > latest and not (looping and outages and outages[-1][1] >= latest - limits.gap):
        # of a loop only the last exit is known, and the first may have caused the Alert
        return ("unknown", None) if looping else ("after the Alert", ended_at)
    if not history or not history.up or not outages:
        return "unknown", None
    if not any(up for _, up in history.up):
        return "same before the Alert", None
    if not running and ended_at and _answered_since(history, alert_start, ended_at):
        return "unknown", None
    first = len(outages) - 1
    while first and outages[first][0] - outages[first - 1][1] <= limits.gap:
        first -= 1
    began = outages[first][0]
    if began < alert_start - limits.lookback:
        return "long before the Alert", began
    recovered = running or (ended_at and ended_at > latest)  # then the last exit is not one of these outages
    if recovered and first == len(outages) - 1 and outages[first][1] <= alert_start - BASELINE_BEFORE:
        return "same before the Alert", began  # one restart, and it was fine again before the Alert
    before = history.up_at(baseline_at(alert_start, began))
    return ("new" if before else "unknown"), began


def baseline_at(alert_start: datetime, began: datetime | None) -> datetime:
    """Just before the failure, whenever the Alert fired: an instant tied to the Alert can fall in an earlier failure."""
    return began - ONSET_SLACK if began else alert_start - BASELINE_BEFORE
