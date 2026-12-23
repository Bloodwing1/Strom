"""Time-series integrity tests (audit issue 34).

Synthetic series only: DST spring-forward and fall-back, duplicate and
missing intervals, negative prices, misaligned source frequencies, and
non-mutation of inputs. Everything is UTC-canonical; no network.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from strom.data_utils import (
    PRICE_COLUMN,
    TEMPERATURE_COLUMN,
    align_prices,
    align_weather,
    get_temp_price_df,
    interval_price,
    join_data,
)
from strom.errors import CoverageError

H = pd.Timedelta(hours=1)


def utc_range(start, periods):
    return pd.date_range(start, periods=periods, freq="h", tz="UTC")


def weather_series(index, temp=10.0):
    return pd.Series(np.full(len(index), temp), index=index,
                     name=TEMPERATURE_COLUMN)


def price_series(index, price=0.10):
    return pd.Series(np.full(len(index), price), index=index,
                     name=PRICE_COLUMN)


class TestUtcCanonical:
    def test_naive_input_rejected(self):
        naive = pd.Series([1.0], index=pd.DatetimeIndex(["2025-01-01"]))
        with pytest.raises(ValueError, match="timezone-aware"):
            align_weather(naive, utc_range("2025-01-01", 2))

    def test_duplicate_intervals_rejected(self):
        index = utc_range("2025-01-01", 3)
        dup = pd.concat([price_series(index), price_series(index[:1])])
        with pytest.raises(ValueError, match="duplicated"):
            align_prices(dup, index)

    def test_market_time_fall_back_stays_unique_in_utc(self):
        # 2025-10-26: Madrid repeats 02:00-03:00 local (25-hour day).
        market = pd.date_range("2025-10-26 00:00", periods=25, freq="h",
                               tz="Europe/Madrid")
        prices = price_series(market)
        utc = prices.copy()
        utc.index = market.tz_convert("UTC")
        assert utc.index.is_unique and utc.index.is_monotonic_increasing
        aligned = align_prices(utc, utc_range("2025-10-26", 24))
        assert aligned.index.is_unique

    def test_spring_forward_gap_is_covered_by_bounded_fill(self):
        # 2025-03-30: Madrid skips 02:00-03:00 local (23-hour day). The UTC
        # day still has 24 hourly intervals, one of which no market interval
        # covers; bounded fill (1h) bridges exactly that hour.
        market = pd.date_range("2025-03-30 00:00", periods=23, freq="h",
                               tz="Europe/Madrid")
        utc = price_series(market)
        utc.index = market.tz_convert("UTC")
        target = utc_range("2025-03-29 23:00", 24)
        aligned = align_prices(utc, target)
        assert not aligned.isna().any()


class TestPriceIntegrity:
    def test_averaging_cannot_hide_an_outage_inside_an_interval(self):
        index = utc_range("2025-01-01", 4)
        prices = pd.Series([.1, .3, .4], index=index[[0, 2, 3]])
        with pytest.raises(CoverageError):
            interval_price(prices, index[0], 4 * 3600)

    def test_control_starts_now_and_costs_include_crossed_market_intervals(self):
        now = pd.Timestamp("2025-01-01 12:20", tz="UTC")
        index = utc_range("2025-01-01 12:00", 4)
        result = get_temp_price_df(
            weather_series(index),
            pd.Series([.1, .2, .3, .4], index=index),
            now=now, horizon_hours=2,
        )
        assert result.index[0] == now
        assert result.Price.tolist() == pytest.approx([
            (.1 * 40 + .2 * 20) / 60, (.2 * 40 + .3 * 20) / 60,
        ])

    def test_fifteen_minute_prices_reach_the_fifteen_minute_optimizer(self):
        from strom.optimization_utils import House, find_heating_output

        now = pd.Timestamp("2025-01-01 12:00", tz="UTC")
        index = pd.date_range(now, periods=8, freq="15min")
        result = get_temp_price_df(
            weather_series(index, temp=18.),
            pd.Series([.1, .2, .3, .4] * 2, index=index),
            now=now, horizon_hours=2, freq="15min",
        )
        schedule = find_heating_output(result, House(freq="15min"), "optimal")
        assert schedule.Price.tolist() == pytest.approx([.11, .21, .31, .41] * 2)
        assert schedule.index[0] == now

    def test_exact_interval_alignment_no_interpolation(self):
        index = utc_range("2025-01-01", 4)
        prices = pd.Series([0.10, 0.20, 0.30, 0.40], index=index,
                           name=PRICE_COLUMN)
        target = utc_range("2025-01-01", 4)
        aligned = align_prices(prices, target)
        assert aligned.tolist() == [0.10, 0.20, 0.30, 0.40]

    def test_bounded_fill_within_tolerance(self):
        index = utc_range("2025-01-01", 4)
        prices = pd.Series([0.10, 0.20, np.nan, 0.40], index=index,
                           name=PRICE_COLUMN).dropna()
        aligned = align_prices(prices, index, max_fill=H)
        assert aligned.isna().sum() == 0
        assert aligned.iloc[2] == 0.20  # previous interval reused once

    def test_gap_beyond_tolerance_raises(self):
        index = utc_range("2025-01-01", 5)
        prices = pd.Series([0.10, 0.20, np.nan, np.nan, 0.50],
                           index=index, name=PRICE_COLUMN).dropna()
        with pytest.raises(CoverageError, match="No electricity price"):
            align_prices(prices, index, max_fill=H)

    def test_unpublished_horizon_raises(self):
        index = utc_range("2025-01-01", 2)
        prices = price_series(index)
        target = utc_range("2025-01-02", 4)
        with pytest.raises(CoverageError):
            align_prices(prices, target)

    def test_negative_prices_preserved(self):
        index = utc_range("2025-01-01", 3)
        prices = pd.Series([-0.05, -0.02, 0.01], index=index,
                           name=PRICE_COLUMN)
        aligned = align_prices(prices, index)
        assert aligned.tolist() == [-0.05, -0.02, 0.01]

    def test_half_hourly_source_aligns_to_hourly(self):
        # Misaligned source frequency: 30min market intervals.
        half_hourly = pd.date_range("2025-01-01", periods=8, freq="30min",
                                    tz="UTC")
        prices = pd.Series([0.10, 0.12, 0.14, 0.16, 0.18, 0.20, 0.22, 0.24],
                           index=half_hourly, name=PRICE_COLUMN)
        aligned = align_prices(prices, utc_range("2025-01-01", 4),
                               max_fill=H)
        # Each hourly interval starts exactly on a market interval.
        assert aligned.tolist() == [0.10, 0.14, 0.18, 0.22]

    def test_half_hourly_gap_uses_bounded_fill(self):
        half_hourly = pd.date_range("2025-01-01", periods=8, freq="30min",
                                    tz="UTC")
        prices = pd.Series([0.10, 0.12, 0.14, 0.16, 0.18, 0.20, 0.22, 0.24],
                           index=half_hourly, name=PRICE_COLUMN)
        # Drop the 01:30 half interval; 01:00-02:00 has one missing bucket.
        prices = prices.drop(pd.Timestamp("2025-01-01 01:30", tz="UTC"))
        aligned = align_prices(prices, utc_range("2025-01-01", 4),
                               max_fill=pd.Timedelta(minutes=30))
        assert aligned.tolist() == [0.10, 0.14, 0.18, 0.22]


class TestWeatherIntegrity:
    @pytest.mark.parametrize("hour", [2, 3, 4])
    def test_full_forecast_covers_all_default_horizon_phases(self, hour):
        observations = pd.date_range("2025-01-01", periods=40, freq="3h", tz="UTC")
        weather = weather_series(observations)
        prices = price_series(utc_range("2025-01-01", 120))
        now = pd.Timestamp(f"2025-01-01 {hour:02d}:20", tz="UTC")
        result = get_temp_price_df(weather, prices, now=now)
        assert len(result) == 24
        assert result[TEMPERATURE_COLUMN].eq(10).all()

    def test_forecast_beginning_after_the_target_is_bounded(self):
        observations = pd.date_range("2025-01-01 03:00", periods=4, freq="3h", tz="UTC")
        result = align_weather(weather_series(observations), utc_range("2025-01-01 01:00", 6))
        assert result.eq(10).all()
        with pytest.raises(CoverageError):
            align_weather(weather_series(observations), utc_range("2024-12-31 23:00", 6))

    def test_non_grid_observations_remain_interpolation_anchors(self):
        observations = pd.date_range("2025-01-01 00:30", periods=2, freq="3h", tz="UTC")
        source = pd.Series([10., 16.], index=observations)
        result = align_weather(source, utc_range("2025-01-01 01:00", 3))
        assert result.tolist() == pytest.approx([11., 13., 15.])

    def test_bounded_linear_interpolation(self):
        obs = pd.date_range("2025-01-01", periods=3, freq="2h", tz="UTC")
        temp = pd.Series([10.0, 14.0, 18.0], index=obs,
                         name=TEMPERATURE_COLUMN)
        target = utc_range("2025-01-01", 5)
        aligned = align_weather(temp, target)
        assert aligned.iloc[1] == pytest.approx(12.0)  # midpoint of segment
        assert not aligned.isna().any()

    def test_gap_beyond_max_gap_raises(self):
        obs = pd.date_range("2025-01-01", periods=2, freq="6h", tz="UTC")
        temp = pd.Series([10.0, 20.0], index=obs, name=TEMPERATURE_COLUMN)
        target = utc_range("2025-01-01", 7)
        with pytest.raises(CoverageError, match="no observation within"):
            align_weather(temp, target, max_gap=H)

    def test_three_hourly_forecast_interpolates_to_hourly(self):
        obs = pd.date_range("2025-01-01", periods=4, freq="3h", tz="UTC")
        temp = pd.Series([10.0, 13.0, 16.0, 19.0], index=obs,
                         name=TEMPERATURE_COLUMN)
        target = utc_range("2025-01-01", 10)
        aligned = align_weather(temp, target)
        assert not aligned.isna().any()
        assert aligned.iloc[1] == pytest.approx(11.0)

    def test_fill_respects_documented_max_gap(self):
        # Observations 4h apart leave 3 missing hourly points; the farthest
        # fill (the midpoint) is 2h from a real observation, inside max_gap.
        obs = pd.DatetimeIndex(
            ["2025-01-01 00:00", "2025-01-01 04:00"], tz="UTC")
        temp = pd.Series([8.0, 12.0], index=obs, name=TEMPERATURE_COLUMN)
        aligned = align_weather(temp, utc_range("2025-01-01", 5), max_gap=3 * H)
        assert not aligned.isna().any()
        assert aligned.iloc[2] == pytest.approx(10.0)

    def test_gap_beyond_documented_max_gap_raises(self):
        # Observations 8h apart leave 7 missing hourly points; the farthest
        # fill is 4h from a real observation, beyond max_gap=3h.
        obs = pd.DatetimeIndex(
            ["2025-01-01 00:00", "2025-01-01 08:00"], tz="UTC")
        temp = pd.Series([8.0, 12.0], index=obs, name=TEMPERATURE_COLUMN)
        with pytest.raises(CoverageError, match="no observation within"):
            align_weather(temp, utc_range("2025-01-01", 9), max_gap=3 * H)


class TestJoinAndHorizon:
    def test_join_data_normalizes_independently(self):
        temp_index = utc_range("2025-01-01", 6)
        price_index = utc_range("2025-01-01", 6)
        df = join_data(weather_series(temp_index), price_series(price_index))
        assert list(df.columns) == [TEMPERATURE_COLUMN, PRICE_COLUMN]
        assert str(df.index.tz) == "UTC"
        assert df.index.is_unique and df.index.is_monotonic_increasing
        assert not df.isna().values.any()

    def test_inputs_are_not_mutated(self):
        temp_index = pd.date_range("2025-01-01", periods=4, freq="3h",
                                   tz="UTC")
        price_index = utc_range("2025-01-01", 10)
        temp = weather_series(temp_index, temp=5.0)
        prices = price_series(price_index)
        temp_before = temp.copy()
        prices_before = prices.copy()
        join_data(temp, prices)
        pd.testing.assert_series_equal(temp, temp_before)
        pd.testing.assert_series_equal(prices, prices_before)

    def test_get_temp_price_df_with_injected_sources(self):
        now = pd.Timestamp("2025-01-01 13:20", tz="UTC")
        weather = weather_series(utc_range("2025-01-01 12:00", 30))
        prices = price_series(utc_range("2025-01-01 12:00", 30))
        df = get_temp_price_df(weather=weather, prices=prices, now=now,
                               horizon_hours=24)
        assert len(df) == 24
        assert df.index[0] == now
        assert str(df.index.tz) == "UTC"
        assert not df.isna().values.any()

    @pytest.mark.parametrize("market_freq", ["h", "15min"])
    def test_unpublished_tail_shortens_horizon_without_inventing_prices(self, market_freq, caplog):
        now = pd.Timestamp("2025-01-01 06:20", tz="UTC")
        weather = weather_series(utc_range("2025-01-01", 48))
        market = pd.date_range(now.floor("D"), now.floor("D") + 24 * H,
                               freq=market_freq, inclusive="left")
        df = get_temp_price_df(weather, price_series(market), now=now)
        assert len(df) == 17
        assert df.index[0] == now
        assert df.index[-1] + H <= now.floor("D") + 24 * H
        assert "Shortening" in caplog.text

    def test_frames_from_different_days_can_be_combined(self):
        first, second = (
            get_temp_price_df(
                weather_series(utc_range(day, 48)), price_series(utc_range(day, 48)),
                now=pd.Timestamp(day, tz="UTC"),
            )
            for day in ("2025-01-01", "2025-01-02")
        )
        assert len(pd.concat([first, second])) == 48
        assert len(first.join(second, rsuffix="_next")) == 24

    def test_get_temp_price_df_rejects_insufficient_published_intervals(self):
        now = pd.Timestamp("2025-01-01 13:20", tz="UTC")
        weather = weather_series(utc_range("2025-01-01 12:00", 30))
        prices = price_series(utc_range("2025-01-01 12:00", 3))
        with pytest.raises(CoverageError, match="enough complete"):
            get_temp_price_df(weather=weather, prices=prices, now=now)

    def test_shortened_horizon_still_rejects_internal_outage(self):
        now = pd.Timestamp("2025-01-01 06:00", tz="UTC")
        weather = weather_series(utc_range("2025-01-01", 48))
        prices = price_series(utc_range("2025-01-01", 24))
        prices = prices.drop(prices.index[10:12])
        with pytest.raises(CoverageError, match="No electricity price"):
            get_temp_price_df(weather, prices, now=now)

    def test_single_interval_horizon_aligns_without_crashing(self):
        now = pd.Timestamp("2025-01-01 13:20", tz="UTC")
        weather = weather_series(utc_range("2025-01-01 12:00", 3))
        prices = price_series(utc_range("2025-01-01 12:00", 3))
        df = get_temp_price_df(weather=weather, prices=prices, now=now,
                               horizon_hours=1)
        assert len(df) == 1
        assert df.index[0] == now

    def test_non_positive_horizon_rejected(self):
        with pytest.raises(ValueError, match="horizon_hours"):
            get_temp_price_df(horizon_hours=0)
