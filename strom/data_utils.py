"""Time-series assembly with strict data integrity (audit issue 34).

**Canonical internal timezone is UTC.** Unix epoch timestamps are parsed
with ``utc=True`` (epochs are UTC by definition; the old code localized
them as Madrid time, shifting results by 1-2 hours around DST). All indexes
are converted to UTC, which keeps timestamps unique and monotonic across
DST transitions.

Weather and prices are normalized **independently**:

* weather: time interpolation and bounded edge holds. Every filled point is
  within ``weather_max_gap`` of a real observation;
* prices: published step prices with bounded forward-fill. Control-interval
  costs integrate the market intervals they cover; missing publication
  beyond the fill tolerance raises :class:`~strom.errors.CoverageError`.

Input data is never mutated in place.
"""

from __future__ import annotations

import logging

import pandas as pd

from .api_utils import get_price_series, get_weather_data
from .errors import CoverageError

logger = logging.getLogger(__name__)

CANONICAL_TZ = "UTC"

TEMPERATURE_COLUMN = "ExteriorTemperature"
PRICE_COLUMN = "Price"


def _to_utc(series: pd.Series, name: str) -> pd.Series:
    """Validate a tz-aware Series and return a UTC copy (input untouched)."""
    if not isinstance(series, pd.Series):
        raise ValueError(f"{name} data must be a pandas Series.")
    if len(series) == 0:
        raise ValueError(f"{name} data is empty.")
    index = series.index
    if not isinstance(index, pd.DatetimeIndex) or index.tz is None:
        raise ValueError(
            f"{name} timestamps must be timezone-aware; UTC is the "
            "canonical internal timezone."
        )
    out = series.copy()
    out.index = index.tz_convert(CANONICAL_TZ)
    if out.index.has_duplicates:
        n = int(out.index.duplicated().sum())
        raise ValueError(
            f"{name} data contains {n} duplicated interval(s) after UTC "
            "conversion; aggregate or drop duplicates first."
        )
    return out.sort_index()


def align_weather(weather: pd.Series,
                  target_index: pd.DatetimeIndex,
                  max_gap: pd.Timedelta = pd.Timedelta(hours=3)) -> pd.Series:
    """Place weather observations on ``target_index`` (UTC).

    Interpolate between observations and hold the nearest observation at
    either edge. Every filled point must be within ``max_gap`` of a real
    observation; more distant intervals raise :class:`CoverageError`.
    """
    source = _to_utc(weather, "weather")
    observations = source.dropna()
    combined = observations.index.union(target_index).sort_values()
    out = observations.reindex(combined).interpolate(
        method="time", limit_direction="both"
    ).reindex(target_index)
    nearest = observations.index.get_indexer(target_index, method="nearest")
    if len(observations):
        distance = abs(target_index - observations.index[nearest])
        out = out.where(distance <= max_gap)
    missing = out.index[out.isna()]
    if len(missing):
        raise CoverageError(
            f"Weather data has no observation within {max_gap} of interval "
            f"starting {missing.min()} (and {len(missing) - 1} more); "
            "refusing to fill from distant observations."
        )
    out.name = weather.name
    return out


def align_prices(prices: pd.Series,
                 target_index: pd.DatetimeIndex,
                 max_fill: pd.Timedelta = pd.Timedelta(hours=1)) -> pd.Series:
    """Place published prices on ``target_index`` (UTC).

    Prices are matched to their exact market interval; intervals with no
    published price are forward-filled at most ``max_fill`` into the past
    (i.e. the previous market interval is reused briefly, never averaged or
    interpolated). Longer outages raise :class:`CoverageError`.
    """
    source = _to_utc(prices, "price").dropna()
    out = source.reindex(target_index, method="ffill", tolerance=max_fill)
    missing = out.index[out.isna()]
    if len(missing):
        raise CoverageError(
            f"No electricity price was published for interval starting "
            f"{missing.min()} (and {len(missing) - 1} more) and the fill "
            f"tolerance is {max_fill}; refusing to optimize against "
            "invented prices."
        )
    out.name = prices.name
    return out


def interval_price(
    prices: pd.Series, start: pd.Timestamp, seconds: float,
    max_fill: pd.Timedelta = pd.Timedelta(hours=1),
) -> float:
    """Time-weighted published price over a physical control interval."""
    if not 0 < seconds < float("inf"):
        raise ValueError("The price interval must be finite and positive.")
    end = start + pd.Timedelta(seconds=seconds)
    boundaries = prices.index[(prices.index > start) & (prices.index < end)]
    boundaries = pd.DatetimeIndex([start, *boundaries, end])
    values = align_prices(prices, boundaries[:-1], max_fill)
    # Validate the end of every market span, including gaps inside the interval.
    align_prices(prices, boundaries[1:] - pd.Timedelta(nanoseconds=1), max_fill)
    durations = (boundaries[1:] - boundaries[:-1]).total_seconds().to_numpy()
    return float((values.to_numpy() * durations).sum() / seconds)


def _align_pair(temp_series: pd.Series,
                price_series: pd.Series,
                target: pd.DatetimeIndex,
                weather_max_gap: pd.Timedelta,
                price_max_fill: pd.Timedelta) -> pd.DataFrame:
    """Align both sources to ``target`` and join them (inputs untouched)."""
    aligned_temp = align_weather(temp_series, target, weather_max_gap)
    aligned_price = align_prices(price_series, target, price_max_fill)
    df = pd.concat([aligned_temp, aligned_price], axis=1)
    df.columns = [TEMPERATURE_COLUMN, PRICE_COLUMN]
    return df


def join_data(temp_series: pd.Series,
              price_series: pd.Series,
              *,
              freq: str = "1h",
              weather_max_gap: pd.Timedelta = pd.Timedelta(hours=3),
              price_max_fill: pd.Timedelta = pd.Timedelta(hours=1)) -> pd.DataFrame:
    """Merge weather and price series on a UTC grid.

    Both inputs are converted to UTC, placed on a regular ``freq`` grid over
    the union of their spans and normalized independently (see
    :func:`align_weather` / :func:`align_prices`). Inputs are not mutated.
    """
    temp = _to_utc(temp_series, "weather")
    price = _to_utc(price_series, "price")

    start = min(temp.index.min(), price.index.min()).floor(freq)
    end = max(temp.index.max(), price.index.max()).ceil(freq)
    target = pd.date_range(start, end, freq=freq, tz=CANONICAL_TZ)
    return _align_pair(temp, price, target, weather_max_gap, price_max_fill)


def get_temp_price_df(
    weather: pd.Series | None = None,
    prices: pd.Series | None = None,
    *,
    horizon_hours: int = 24,
    zone: str = "ES",
    city: str = "Barcelona, ES",
    now: pd.Timestamp | None = None,
    weather_api_key: str | None = None,
    price_api_key: str | None = None,
    weather_max_gap: pd.Timedelta = pd.Timedelta(hours=3),
    price_max_fill: pd.Timedelta = pd.Timedelta(hours=1),
    freq: str = "1h",
) -> pd.DataFrame:
    """Fetch (or accept injected) weather and prices for the control horizon.

    The first interval begins now, at the configured control frequency.
    The requested horizon is capped at the end of published market data;
    at least two complete control intervals are needed for optimization.
    Gaps within that horizon still fail validation.
    """
    if horizon_hours < 1:
        raise ValueError(
            f"horizon_hours must be >= 1, got {horizon_hours!r}."
        )
    requested_now = now
    now = now if now is not None else pd.Timestamp.now(tz=CANONICAL_TZ)
    step = pd.to_timedelta(freq)
    if pd.isna(step) or step <= pd.Timedelta(0):
        raise ValueError("The control frequency must be positive.")
    periods = int(pd.Timedelta(hours=horizon_hours) / step)
    if periods < 1 or (periods < 2 and horizon_hours > 1):
        raise CoverageError("The horizon must contain at least two control intervals.")
    if weather is None:
        weather = get_weather_data(city=city, api_key=weather_api_key)
    if prices is None:
        prices = get_price_series(zone=zone, start=now.floor("h") - pd.Timedelta(hours=1),
                                  end=now + pd.Timedelta(hours=horizon_hours) + step,
                                  api_key=price_api_key)
    start = requested_now if requested_now is not None else pd.Timestamp.now(tz=CANONICAL_TZ)
    target = pd.date_range(start, periods=periods, freq=freq, tz=CANONICAL_TZ)
    market = _to_utc(prices, "price")
    # A publication ends after its last market interval, not one arbitrary
    # fill-tolerance beyond its last timestamp. Infer cadence from the source
    # rather than the (possibly much longer) control interval.
    market_step = market.index.to_series().diff().dropna().median()
    if pd.isna(market_step):
        market_step = price_max_fill
    market_step = min(market_step, price_max_fill)
    published_end = market.index[-1] + market_step
    covered = target[target + step <= published_end]
    minimum_periods = 1 if horizon_hours == 1 else 2
    if len(covered) < minimum_periods:
        raise CoverageError(
            "Published electricity prices do not cover enough complete "
            "control intervals; try again after the next publication."
        )
    if len(covered) < len(target):
        logger.warning(
            "Shortening the forecast horizon to %s complete intervals; "
            "electricity prices are only published through %s.",
            len(covered), published_end,
        )
    target = covered
    aligned_weather = align_weather(weather, target, weather_max_gap)
    aligned_price = pd.Series(
        [interval_price(market, stamp, step.total_seconds(), price_max_fill) for stamp in target],
        index=target, name=PRICE_COLUMN,
    )
    df = pd.concat([aligned_weather.rename(TEMPERATURE_COLUMN), aligned_price], axis=1)
    df.index.name = "Timestamp"
    # A dict, because pandas compares attrs with == when combining frames.
    df.attrs["market_prices"] = market.to_dict()
    return df
