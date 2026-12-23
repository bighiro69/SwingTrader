from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal

import pytest

from swing_trader.fundamentals.calculations import (
    calculate_earnings_surprise_criterion,
    calculate_sec_criteria,
)
from swing_trader.fundamentals.models import (
    CriterionStatus,
    EPSBasis,
    EarningsSurpriseObservation,
    FundamentalObservation,
    FundamentalQuality,
)
from swing_trader.screening.engine import FundamentalScreeningEngine


UTC = timezone.utc
AS_OF = datetime(2026, 3, 5, tzinfo=UTC)
_sequence = 0


def make_observation(
    metric: str,
    tag: str,
    value: str,
    start: date | None,
    end: date,
    *,
    form: str = "10-Q",
    basis: str | None = None,
    quality: FundamentalQuality = FundamentalQuality.VALID,
    quality_issues: tuple[str, ...] = (),
    available_at: datetime | None = None,
    taxonomy: str = "us-gaap",
    unit: str | None = None,
) -> FundamentalObservation:
    global _sequence
    _sequence += 1
    available = available_at or datetime.combine(end + timedelta(days=60), time(16), UTC)
    if available > AS_OF:
        available = AS_OF - timedelta(minutes=1)
    return FundamentalObservation(
        cik="0000000001",
        accession_number=f"0000000001-26-{_sequence:06}",
        metric=metric,
        taxonomy=taxonomy,
        tag=tag,
        value=Decimal(value),
        unit=unit
        or ("USD / shares" if metric == "eps" else "USD"),
        period_start=start,
        period_end=end,
        fiscal_year=end.year,
        fiscal_period=None,
        form=form,
        filing_date=end + timedelta(days=60),
        accepted_at=available,
        available_at=available,
        availability_method="accepted_at",
        retrieved_at=available + timedelta(minutes=1),
        source_payload_hash=f"payload-{_sequence}",
        accounting_basis="us_gaap",
        eps_basis=basis if metric == "eps" else None,
        quality=quality,
        quality_issues=quality_issues,
    )


def make_screen_data() -> list[FundamentalObservation]:
    records: list[FundamentalObservation] = []
    eps_by_quarter = {
        (2024, 1): "0.70",
        (2024, 2): "0.80",
        (2024, 3): "0.90",
        (2024, 4): "1.00",
        (2025, 1): "0.80",
        (2025, 2): "1.00",
        (2025, 3): "1.08",
        (2025, 4): "1.25",
    }
    revenue_ytd = {
        (2024, 1): "100",
        (2024, 2): "210",
        (2024, 3): "330",
        (2024, 4): "460",
        (2025, 1): "120",
        (2025, 2): "240",
        (2025, 3): "375",
        (2025, 4): "531",
    }
    for (year, quarter), value in eps_by_quarter.items():
        start_month = 1 + (quarter - 1) * 3
        start = date(year, start_month, 1)
        end_month = start_month + 2
        end = date(year, end_month, 1)
        if end_month == 12:
            end = date(year, 12, 31)
        else:
            end = date(year, end_month + 1, 1) - timedelta(days=1)
        records.append(
            make_observation(
                "eps",
                "EarningsPerShareDiluted",
                value,
                start,
                end,
                basis="diluted",
            )
        )
        records.append(
            make_observation(
                "revenue",
                "Revenues",
                revenue_ytd[(year, quarter)],
                date(year, 1, 1),
                end,
                form="10-K" if quarter == 4 else "10-Q",
            )
        )

    for year, value in ((2024, "4"), (2025, "5")):
        end = date(year, 12, 31)
        records.append(
            make_observation(
                "eps",
                "EarningsPerShareDiluted",
                value,
                date(year, 1, 1),
                end,
                form="10-K",
                basis="diluted",
            )
        )
        records.append(
            make_observation(
                "net_income",
                "NetIncomeLoss",
                "50" if year == 2024 else "68",
                date(year, 1, 1),
                end,
                form="10-K",
            )
        )
    records.extend(
        (
            make_observation(
                "stockholders_equity",
                "StockholdersEquity",
                "300",
                None,
                date(2024, 12, 31),
                form="10-K",
            ),
            make_observation(
                "stockholders_equity",
                "StockholdersEquity",
                "500",
                None,
                date(2025, 12, 31),
                form="10-K",
            ),
        )
    )
    return records


def make_surprises(*, beats: int = 3) -> tuple[EarningsSurpriseObservation, ...]:
    records = []
    for quarter in range(4):
        period = date(2025, 12, 31) - timedelta(days=quarter * 91)
        records.append(
            EarningsSurpriseObservation(
                symbol="TEST",
                reporting_period=period,
                fiscal_year=2025,
                fiscal_quarter=4 - quarter,
                actual_eps=Decimal("1.1") if quarter < beats else Decimal("0.9"),
                consensus_eps=Decimal("1"),
                eps_basis=EPSBasis.GAAP_DILUTED,
                reported_at=AS_OF - timedelta(days=3 + quarter),
                publicly_available_at=AS_OF - timedelta(days=3 + quarter),
                retrieved_at=AS_OF - timedelta(days=2),
                provider="fixture",
                source_endpoint="/fixture/earnings",
                source_payload_hash=f"hash-{quarter}",
                point_in_time_supported=True,
                quality=FundamentalQuality.VALID,
            )
        )
    return tuple(records)


def criterion(results, name: str):
    return next(result for result in results if result.name == name)


def test_sec_calculations_match_threshold_boundaries_and_use_revenue_ytd() -> None:
    results = calculate_sec_criteria(make_screen_data(), AS_OF)
    by_name = {result.name: result for result in results}

    assert by_name["quarterly_eps_growth_yoy"].status is CriterionStatus.PASS
    assert by_name["quarterly_eps_growth_yoy"].value == Decimal("25.00")
    assert by_name["quarterly_revenue_growth_yoy"].status is CriterionStatus.PASS
    assert by_name["quarterly_revenue_growth_yoy"].value == Decimal("20")
    assert by_name["annual_eps_growth"].status is CriterionStatus.PASS
    assert by_name["annual_eps_growth"].value == Decimal("25.00")
    assert by_name["roe"].status is CriterionStatus.PASS
    assert by_name["roe"].value == Decimal("17.00")
    assert by_name["eps_growth_acceleration"].status is CriterionStatus.PASS
    assert by_name["eps_growth_acceleration"].value == Decimal("5.00")
    assert by_name["two_consecutive_quarters_growth"].status is CriterionStatus.PASS


def test_eps_ytd_values_are_never_subtracted_to_create_a_quarter() -> None:
    observations = make_screen_data()
    observations = [
        item
        for item in observations
        if not (
            item.metric == "eps"
            and item.period_start == date(2025, 10, 1)
            and item.period_end == date(2025, 12, 31)
        )
    ]
    observations.append(
        make_observation(
            "eps",
            "EarningsPerShareDiluted",
            "4.13",
            date(2025, 1, 1),
            date(2025, 12, 31),
            form="10-K",
            basis="diluted",
        )
    )

    result = criterion(calculate_sec_criteria(observations, AS_OF), "quarterly_eps_growth_yoy")

    assert result.status is CriterionStatus.FAIL
    assert result.value == Decimal("20.0")
    assert all(source.period_end != date(2025, 12, 31) for source in result.source_references)


def test_acceleration_requires_strict_improvement_and_missing_basis_is_indeterminate() -> None:
    observations = make_screen_data()
    latest = next(
        item
        for item in observations
        if item.metric == "eps" and item.period_start == date(2025, 10, 1)
    )
    observations[observations.index(latest)] = replace(latest, value=Decimal("1.20"))
    results = calculate_sec_criteria(observations, AS_OF)
    assert criterion(results, "eps_growth_acceleration").status is CriterionStatus.FAIL
    assert criterion(results, "eps_growth_acceleration").value == Decimal("0")

    latest_record = next(
        item
        for item in observations
        if item.metric == "eps" and item.period_start == date(2025, 10, 1)
    )
    observations[observations.index(latest_record)] = replace(
        latest_record,
        eps_basis="basic",
    )
    result = criterion(calculate_sec_criteria(observations, AS_OF), "quarterly_eps_growth_yoy")
    assert result.status is CriterionStatus.INDETERMINATE


def test_negative_or_near_zero_average_equity_makes_roe_indeterminate() -> None:
    observations = [
        item
        for item in make_screen_data()
        if item.metric != "stockholders_equity"
    ]
    observations.extend(
        (
            make_observation(
                "stockholders_equity", "StockholdersEquity", "-100", None, date(2024, 12, 31)
            ),
            make_observation(
                "stockholders_equity", "StockholdersEquity", "-50", None, date(2025, 12, 31)
            ),
        )
    )
    assert criterion(calculate_sec_criteria(observations, AS_OF), "roe").status is CriterionStatus.INDETERMINATE

    near_zero = [
        item
        for item in make_screen_data()
        if item.metric != "stockholders_equity"
    ]
    near_zero.extend(
        (
            make_observation(
                "stockholders_equity",
                "StockholdersEquity",
                "1000000000",
                None,
                date(2024, 12, 31),
            ),
            make_observation(
                "stockholders_equity",
                "StockholdersEquity",
                "-999999000",
                None,
                date(2025, 12, 31),
            ),
        )
    )
    assert criterion(calculate_sec_criteria(near_zero, AS_OF), "roe").status is CriterionStatus.INDETERMINATE


def test_later_amendment_does_not_change_earlier_as_of_screen() -> None:
    observations = make_screen_data()
    original = next(
        item
        for item in observations
        if item.metric == "eps" and item.period_start == date(2025, 10, 1)
    )
    amendment_time = datetime(2026, 3, 10, 16, tzinfo=UTC)
    observations.append(
        replace(
            original,
            accession_number="0000000001-26-999999",
            value=Decimal("0.5"),
            form="10-K/A",
            filing_date=date(2026, 3, 10),
            accepted_at=amendment_time,
            available_at=amendment_time,
            retrieved_at=amendment_time,
            source_payload_hash="amendment-payload",
        )
    )

    before = criterion(calculate_sec_criteria(observations, AS_OF), "quarterly_eps_growth_yoy")
    after = criterion(
        calculate_sec_criteria(
            observations,
            datetime(2026, 3, 11, tzinfo=UTC),
        ),
        "quarterly_eps_growth_yoy",
    )

    assert before.status is CriterionStatus.PASS
    assert after.status is CriterionStatus.FAIL


def test_screen_requires_all_criteria_and_verified_surprises() -> None:
    engine = FundamentalScreeningEngine()
    qualified = engine.evaluate(
        "1",
        "TEST",
        make_screen_data(),
        make_surprises(beats=3),
        AS_OF,
        evaluated_at=AS_OF,
    )
    assert qualified.qualifies
    with pytest.raises(ValueError, match="every required criterion"):
        replace(qualified, criteria=qualified.criteria[:-1])

    insufficient_beats = engine.evaluate(
        "1",
        "TEST",
        make_screen_data(),
        make_surprises(beats=2),
        AS_OF,
        evaluated_at=AS_OF,
    )
    assert not insufficient_beats.qualifies
    assert criterion(insufficient_beats.criteria, "earnings_surprises").status is CriterionStatus.FAIL

    unsupported = tuple(
        replace(
            item,
            eps_basis=EPSBasis.UNKNOWN,
            point_in_time_supported=False,
            publicly_available_at=None,
            reported_at=None,
            quality=FundamentalQuality.INDETERMINATE,
            quality_issues=("Provider does not verify basis or availability.",),
        )
        for item in make_surprises()
    )
    result = engine.evaluate("1", "TEST", make_screen_data(), unsupported, AS_OF)
    assert criterion(result.criteria, "earnings_surprises").status is CriterionStatus.INDETERMINATE
    assert not result.qualifies

    equality_records = list(make_surprises(beats=3))
    equality_records[0] = replace(
        equality_records[0],
        actual_eps=equality_records[0].consensus_eps,
    )
    equality_surprise = calculate_earnings_surprise_criterion(equality_records, AS_OF)
    assert equality_surprise.status is CriterionStatus.FAIL
    assert equality_surprise.value == Decimal("2")

    future_records = tuple(
        replace(
            item,
            publicly_available_at=AS_OF + timedelta(minutes=1),
            reported_at=AS_OF + timedelta(minutes=1),
        )
        for item in make_surprises()
    )
    future_surprise = calculate_earnings_surprise_criterion(future_records, AS_OF)
    assert future_surprise.status is CriterionStatus.INDETERMINATE
