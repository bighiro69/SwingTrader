from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Iterable, Sequence

from swing_trader.fundamentals.models import (
    CriterionStatus,
    EPSBasis,
    EarningsSurpriseObservation,
    FundamentalCriterionResult,
    FundamentalObservation,
    FundamentalQuality,
    SourceReference,
)


_QUARTER_MIN_DAYS = 70
_QUARTER_MAX_DAYS = 110
_YEAR_MIN_DAYS = 350
_YEAR_MAX_DAYS = 380
_EPS_TAG = "EarningsPerShareDiluted"
_REVENUE_TAGS = (
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "Revenues",
    "SalesRevenueNet",
)


@dataclass(frozen=True)
class _PeriodAmount:
    start: date
    end: date
    tag: str
    unit: str
    amount: Decimal | None
    sources: tuple[FundamentalObservation, ...]
    issue: str | None = None

    @property
    def days(self) -> int:
        return (self.end - self.start).days + 1


def calculate_sec_criteria(
    observations: Sequence[FundamentalObservation],
    as_of: datetime,
) -> tuple[FundamentalCriterionResult, ...]:
    if as_of.tzinfo is None or as_of.utcoffset() is None:
        raise ValueError("as_of must be timezone-aware")

    eps_quarters = _quarter_series(
        observations,
        metric="eps",
        tag=_EPS_TAG,
        as_of=as_of,
        allow_ytd=False,
        expected_units={"USD / shares", "USD/shares"},
        required_eps_basis="diluted",
    )
    latest_eps = _latest_period(eps_quarters)
    previous_eps = _previous_quarter(latest_eps, eps_quarters) if latest_eps else None
    latest_eps_growth, latest_eps_prior = _yoy_growth(latest_eps, eps_quarters)
    previous_eps_growth, previous_eps_prior = _yoy_growth(previous_eps, eps_quarters)

    eps_growth_result = _threshold_result(
        "quarterly_eps_growth_yoy",
        latest_eps_growth,
        Decimal("25"),
        "Percentage growth = (latest direct quarterly diluted GAAP EPS / same-period prior-fiscal-year EPS - 1) × 100. EPS is never derived by subtracting YTD values.",
        _refs(latest_eps, latest_eps_prior),
        "Latest reported EPS period is unavailable or lacks a compatible positive prior-year EPS period.",
    )

    revenue_tag, revenue_issue = _select_revenue_tag(
        observations,
        latest_eps,
        as_of,
    )
    revenue_series = (
        _quarter_series(
            observations,
            metric="revenue",
            tag=revenue_tag,
            as_of=as_of,
            allow_ytd=True,
            expected_units={"USD"},
            required_eps_basis=None,
        )
        if revenue_tag
        else ()
    )
    latest_revenue = _period_for_interval(revenue_series, latest_eps)
    latest_revenue_growth, latest_revenue_prior = _yoy_growth(
        latest_revenue, revenue_series
    )
    revenue_growth_result = _threshold_result(
        "quarterly_revenue_growth_yoy",
        latest_revenue_growth,
        Decimal("20"),
        "Percentage growth = (latest standalone quarterly revenue / same-period prior-fiscal-year revenue - 1) × 100. Standalone revenue may be derived by subtracting adjacent same-tag, same-unit YTD flows.",
        _refs(latest_revenue, latest_revenue_prior),
        revenue_issue
        or "Latest-quarter revenue or a compatible positive prior-year period is unavailable.",
    )

    annual_eps_growth, annual_eps_current, annual_eps_prior = _annual_eps_growth(
        observations, as_of
    )
    annual_eps_result = _threshold_result(
        "annual_eps_growth",
        annual_eps_growth,
        Decimal("25"),
        "Percentage growth = (latest completed 10-K fiscal-year diluted GAAP EPS / preceding completed fiscal-year EPS - 1) × 100. Only directly reported annual EPS periods are used.",
        _refs(annual_eps_current, annual_eps_prior),
        "Two comparable completed 10-K annual diluted GAAP EPS periods are unavailable.",
    )

    roe, net_income, beginning_equity, ending_equity, roe_issue = _return_on_equity(
        observations, as_of
    )
    roe_sources = _refs(net_income, beginning_equity, ending_equity)
    roe_result = _threshold_result(
        "roe",
        roe,
        Decimal("17"),
        "ROE = latest completed 10-K fiscal-year GAAP net income / average stockholders' equity at the fiscal-year beginning and end × 100. Negative or near-zero average equity is indeterminate.",
        roe_sources,
        roe_issue or "Comparable annual net income and both fiscal-year-end equity balances are unavailable.",
    )

    if latest_eps_growth is None or previous_eps_growth is None:
        acceleration = None
        acceleration_reason = (
            "Latest and preceding-quarter EPS year-over-year growth values are both required."
        )
    else:
        acceleration = latest_eps_growth - previous_eps_growth
        acceleration_reason = "Latest quarterly EPS growth does not exceed the previous quarter's growth."
    acceleration_result = _threshold_result(
        "eps_growth_acceleration",
        acceleration,
        Decimal("0"),
        "Acceleration = latest-quarter EPS YoY growth - immediately preceding fiscal-quarter EPS YoY growth; pass only when the difference is positive.",
        _refs(
            latest_eps,
            latest_eps_prior,
            previous_eps,
            previous_eps_prior,
        ),
        acceleration_reason,
        strictly_greater=True,
    )

    consistency_values = (
        latest_eps_growth,
        latest_revenue_growth,
        previous_eps_growth,
    )
    previous_revenue = _period_for_interval(revenue_series, previous_eps)
    previous_revenue_growth, previous_revenue_prior = _yoy_growth(
        previous_revenue, revenue_series
    )
    consistency_values = (*consistency_values, previous_revenue_growth)
    consistency_sources = _refs(
        latest_eps,
        latest_eps_prior,
        latest_revenue,
        latest_revenue_prior,
        previous_eps,
        previous_eps_prior,
        previous_revenue,
        previous_revenue_prior,
    )
    consistency_result = _positive_consistency_result(
        consistency_values,
        consistency_sources,
        revenue_issue,
    )

    return (
        eps_growth_result,
        revenue_growth_result,
        annual_eps_result,
        roe_result,
        acceleration_result,
        consistency_result,
    )


def calculate_earnings_surprise_criterion(
    observations: Sequence[EarningsSurpriseObservation],
    as_of: datetime,
) -> FundamentalCriterionResult:
    if as_of.tzinfo is None or as_of.utcoffset() is None:
        raise ValueError("as_of must be timezone-aware")

    available = [
        item
        for item in observations
        if item.reporting_period <= as_of.date()
        and item.retrieved_at <= as_of
        and (
            not item.point_in_time_supported
            or (
                item.publicly_available_at is not None
                and item.publicly_available_at <= as_of
                and item.reported_at is not None
                and item.reported_at <= as_of
            )
        )
    ]
    latest_by_period: dict[date, EarningsSurpriseObservation] = {}
    conflicting_periods: set[date] = set()
    for item in sorted(available, key=lambda value: value.retrieved_at):
        prior = latest_by_period.get(item.reporting_period)
        if prior is not None and (
            prior.actual_eps != item.actual_eps
            or prior.consensus_eps != item.consensus_eps
            or prior.eps_basis != item.eps_basis
        ):
            conflicting_periods.add(item.reporting_period)
        latest_by_period[item.reporting_period] = item
    latest = sorted(
        latest_by_period.values(),
        key=lambda item: item.reporting_period,
        reverse=True,
    )[:4]

    references = tuple(
        reference
        for item in latest
        for reference in (
            SourceReference(
                provider=item.provider,
                source_id=item.source_payload_hash,
                metric="earnings_surprise_actual_eps",
                tag=None,
                value=item.actual_eps,
                unit="EPS",
                period_start=None,
                period_end=item.reporting_period,
                available_at=item.publicly_available_at,
            ),
            SourceReference(
                provider=item.provider,
                source_id=item.source_payload_hash,
                metric="earnings_surprise_consensus_eps",
                tag=None,
                value=item.consensus_eps,
                unit="EPS",
                period_start=None,
                period_end=item.reporting_period,
                available_at=item.publicly_available_at,
            ),
        )
    )
    threshold = Decimal("3")
    if len(latest) < 4:
        return FundamentalCriterionResult(
            name="earnings_surprises",
            status=CriterionStatus.INDETERMINATE,
            value=Decimal(
                sum(
                    item.actual_eps > item.consensus_eps
                    for item in latest
                    if _is_verified_surprise(item)
                )
            ),
            threshold=threshold,
            source_references=references,
            calculation_method=(
                "Count verified GAAP diluted EPS beats among the latest four reported "
                "quarters; a beat requires actual EPS strictly greater than consensus."
            ),
            explanation="Four distinct reported quarters are not available as of the requested timestamp.",
        )

    verified = [
        item for item in latest if _is_verified_surprise(item)
    ]
    beats = sum(item.actual_eps > item.consensus_eps for item in verified)
    unknown_count = 4 - len(verified)
    if any(item.reporting_period in conflicting_periods for item in latest):
        status = CriterionStatus.INDETERMINATE
        explanation = "Conflicting Finnhub observations exist for at least one reported quarter."
    elif beats >= 3 and unknown_count == 0:
        status = CriterionStatus.PASS
        explanation = f"{beats} of the latest four verified quarters beat EPS consensus."
    elif beats + unknown_count < 3:
        status = CriterionStatus.FAIL
        explanation = f"At most {beats + unknown_count} of the latest four quarters can be verified beats."
    else:
        status = CriterionStatus.INDETERMINATE
        explanation = (
            "At least one of the latest four earnings observations lacks verified "
            "GAAP diluted EPS basis or point-in-time availability."
        )
    return FundamentalCriterionResult(
        name="earnings_surprises",
        status=status,
        value=Decimal(beats),
        threshold=threshold,
        source_references=references,
        calculation_method=(
            "Count verified GAAP diluted EPS beats among the latest four reported "
            "quarters; a beat requires actual EPS strictly greater than consensus."
        ),
        explanation=explanation,
    )


def _is_verified_surprise(item: EarningsSurpriseObservation) -> bool:
    return (
        item.quality is FundamentalQuality.VALID
        and item.eps_basis is EPSBasis.GAAP_DILUTED
        and item.point_in_time_supported
        and item.publicly_available_at is not None
        and item.reported_at is not None
        and item.actual_eps is not None
        and item.consensus_eps is not None
    )


def _quarter_series(
    observations: Sequence[FundamentalObservation],
    *,
    metric: str,
    tag: str,
    as_of: datetime,
    allow_ytd: bool,
    expected_units: set[str],
    required_eps_basis: str | None,
) -> tuple[_PeriodAmount, ...]:
    relevant = [
        observation
        for observation in observations
        if observation.metric == metric
        and observation.tag == tag
        and observation.period_start is not None
        and observation.available_at <= as_of
    ]
    periods = _effective_periods(
        relevant,
        expected_units=expected_units,
        required_eps_basis=required_eps_basis,
    )
    direct = {
        (period.start, period.end): period
        for period in periods
        if _QUARTER_MIN_DAYS <= period.days <= _QUARTER_MAX_DAYS
    }
    if not allow_ytd:
        return tuple(sorted(direct.values(), key=lambda period: period.end))

    cumulative = [
        period
        for period in periods
        if _QUARTER_MAX_DAYS < period.days <= 400
        and (period.days <= 330 or any(source.form.upper().startswith("10-K") for source in period.sources))
    ]
    by_start: dict[date, list[_PeriodAmount]] = defaultdict(list)
    for period in cumulative:
        by_start[period.start].append(period)

    derived: dict[tuple[date, date], _PeriodAmount] = {}
    for same_start in by_start.values():
        ordered = sorted(same_start, key=lambda period: period.end)
        for current in ordered:
            preceding = [
                prior
                for prior in ordered
                if 70 <= (current.end - prior.end).days <= 110
                and prior.end < current.end
            ]
            if not preceding:
                continue
            prior = max(preceding, key=lambda period: period.end)
            quarter_start = prior.end + timedelta(days=1)
            days = (current.end - quarter_start).days + 1
            if not _QUARTER_MIN_DAYS <= days <= _QUARTER_MAX_DAYS:
                continue
            key = (quarter_start, current.end)
            if key in direct:
                continue
            issue = current.issue or prior.issue
            amount = None
            if issue is None and current.amount is not None and prior.amount is not None:
                amount = current.amount - prior.amount
            elif issue is None:
                issue = "YTD source value is unavailable."
            derived[key] = _PeriodAmount(
                start=quarter_start,
                end=current.end,
                tag=tag,
                unit=current.unit,
                amount=amount,
                sources=(*prior.sources, *current.sources),
                issue=issue,
            )
    return tuple(
        sorted(
            {**direct, **derived}.values(),
            key=lambda period: (period.end, period.start),
        )
    )


def _effective_periods(
    observations: Sequence[FundamentalObservation],
    *,
    expected_units: set[str],
    required_eps_basis: str | None,
) -> tuple[_PeriodAmount, ...]:
    grouped: dict[tuple[date, date], list[FundamentalObservation]] = defaultdict(list)
    for observation in observations:
        if observation.period_start is not None:
            grouped[(observation.period_start, observation.period_end)].append(observation)

    result: list[_PeriodAmount] = []
    for (period_start, period_end), versions in grouped.items():
        latest_time = max(item.available_at for item in versions)
        latest = [item for item in versions if item.available_at == latest_time]
        units = {item.unit for item in latest}
        values = {item.value for item in latest}
        taxonomies = {item.taxonomy for item in latest}
        accounting_bases = {item.accounting_basis for item in latest}
        eps_bases = {item.eps_basis for item in latest}
        source = max(latest, key=lambda item: item.accession_number)
        issue: str | None = None
        if len(units) > 1:
            issue = "Latest observations for this period use incompatible units."
        elif len(values) > 1:
            issue = "Conflicting latest values exist for this period."
        elif len(taxonomies) != 1 or taxonomies != {"us-gaap"}:
            issue = "Latest observation taxonomy is not unambiguously US GAAP."
        elif len(accounting_bases) != 1 or accounting_bases != {"us_gaap"}:
            issue = "Observation is not identified as US GAAP."
        elif required_eps_basis is not None and eps_bases != {required_eps_basis}:
            issue = "Observation is not diluted GAAP EPS."
        elif any(item.quality is not FundamentalQuality.VALID for item in latest):
            issue = "; ".join(
                issue
                for item in latest
                for issue in item.quality_issues
            ) or "Latest observation is indeterminate."
        elif source.unit not in expected_units:
            issue = f"Unsupported unit {source.unit!r}."
        result.append(
            _PeriodAmount(
                start=period_start,
                end=period_end,
                tag=source.tag,
                unit=source.unit,
                amount=None if issue else source.value,
                sources=tuple(latest),
                issue=issue,
            )
        )
    return tuple(result)


def _latest_period(periods: Sequence[_PeriodAmount]) -> _PeriodAmount | None:
    if not periods:
        return None
    latest_end = max(period.end for period in periods)
    latest = [period for period in periods if period.end == latest_end]
    if len(latest) > 1:
        unique_intervals = {(period.start, period.end) for period in latest}
        if len(unique_intervals) > 1:
            return _PeriodAmount(
                start=min(period.start for period in latest),
                end=latest_end,
                tag=latest[0].tag,
                unit=latest[0].unit,
                amount=None,
                sources=tuple(source for period in latest for source in period.sources),
                issue="Multiple direct-quarter intervals share the latest end date.",
            )
    return max(latest, key=lambda period: period.start)


def _previous_quarter(
    current: _PeriodAmount | None,
    periods: Sequence[_PeriodAmount],
) -> _PeriodAmount | None:
    if current is None:
        return None
    candidates = [
        period
        for period in periods
        if period.end < current.end
        and period.end + timedelta(days=1) == current.start
        and _QUARTER_MIN_DAYS <= period.days <= _QUARTER_MAX_DAYS
    ]
    return max(candidates, key=lambda period: period.end) if candidates else None


def _prior_year_period(
    current: _PeriodAmount | None,
    periods: Sequence[_PeriodAmount],
) -> _PeriodAmount | None:
    if current is None:
        return None
    candidates: list[tuple[int, _PeriodAmount]] = []
    for period in periods:
        if period.end >= current.end or not _QUARTER_MIN_DAYS <= period.days <= _QUARTER_MAX_DAYS:
            continue
        end_lag = (current.end - period.end).days
        start_lag = (current.start - period.start).days
        if (
            _YEAR_MIN_DAYS <= end_lag <= _YEAR_MAX_DAYS
            and _YEAR_MIN_DAYS <= start_lag <= _YEAR_MAX_DAYS
            and abs(current.days - period.days) <= 10
        ):
            candidates.append((abs(end_lag - 365), period))
    if not candidates:
        return None
    best_distance = min(distance for distance, _ in candidates)
    best = [period for distance, period in candidates if distance == best_distance]
    return best[0] if len(best) == 1 else None


def _yoy_growth(
    current: _PeriodAmount | None,
    periods: Sequence[_PeriodAmount],
) -> tuple[Decimal | None, _PeriodAmount | None]:
    if current is None or current.amount is None:
        return None, None
    prior = _prior_year_period(current, periods)
    if prior is None or prior.amount is None or prior.amount <= 0:
        return None, prior
    return ((current.amount / prior.amount) - Decimal("1")) * Decimal("100"), prior


def _select_revenue_tag(
    observations: Sequence[FundamentalObservation],
    latest_eps: _PeriodAmount | None,
    as_of: datetime,
) -> tuple[str | None, str | None]:
    if latest_eps is None:
        return None, "Latest direct-quarter EPS period is unavailable."
    tags = sorted(
        {
            item.tag
            for item in observations
            if item.metric == "revenue"
            and item.tag in _REVENUE_TAGS
            and item.available_at <= as_of
        }
    )
    candidates: list[str] = []
    for tag in tags:
        series = _quarter_series(
            observations,
            metric="revenue",
            tag=tag,
            as_of=as_of,
            allow_ytd=True,
            expected_units={"USD"},
            required_eps_basis=None,
        )
        current = _period_for_interval(series, latest_eps)
        if current is not None:
            candidates.append(tag)
    if len(candidates) == 1:
        return candidates[0], None
    if len(candidates) > 1:
        return None, "Multiple revenue concepts report the latest quarter; the concept is ambiguous."
    return None, "No supported revenue concept covers the latest EPS quarter."


def _period_for_interval(
    periods: Sequence[_PeriodAmount],
    reference: _PeriodAmount | None,
) -> _PeriodAmount | None:
    if reference is None:
        return None
    matches = [
        period
        for period in periods
        if period.start == reference.start and period.end == reference.end
    ]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        return _PeriodAmount(
            start=reference.start,
            end=reference.end,
            tag=matches[0].tag,
            unit=matches[0].unit,
            amount=None,
            sources=tuple(source for period in matches for source in period.sources),
            issue="Multiple revenue periods match the latest EPS interval.",
        )
    return None


def _annual_eps_growth(
    observations: Sequence[FundamentalObservation],
    as_of: datetime,
) -> tuple[Decimal | None, _PeriodAmount | None, _PeriodAmount | None]:
    annual_periods = _annual_series(
        observations,
        metric="eps",
        tag=_EPS_TAG,
        as_of=as_of,
        expected_units={"USD / shares", "USD/shares"},
        required_eps_basis="diluted",
    )
    current = _latest_period(annual_periods)
    prior = _prior_annual_period(current, annual_periods)
    if current is None or current.amount is None or prior is None or prior.amount is None or prior.amount <= 0:
        return None, current, prior
    growth = ((current.amount / prior.amount) - Decimal("1")) * Decimal("100")
    return growth, current, prior


def _annual_series(
    observations: Sequence[FundamentalObservation],
    *,
    metric: str,
    tag: str,
    as_of: datetime,
    expected_units: set[str],
    required_eps_basis: str | None,
) -> tuple[_PeriodAmount, ...]:
    relevant = [
        observation
        for observation in observations
        if observation.metric == metric
        and observation.tag == tag
        and observation.available_at <= as_of
        and observation.period_start is not None
        and observation.form.upper().startswith("10-K")
    ]
    periods = _effective_periods(
        relevant,
        expected_units=expected_units,
        required_eps_basis=required_eps_basis,
    )
    return tuple(
        period
        for period in periods
        if 330 <= period.days <= 400
    )


def _prior_annual_period(
    current: _PeriodAmount | None,
    periods: Sequence[_PeriodAmount],
) -> _PeriodAmount | None:
    if current is None:
        return None
    candidates = []
    for period in periods:
        if period.end >= current.end:
            continue
        lag = (current.end - period.end).days
        if (
            _YEAR_MIN_DAYS <= lag <= _YEAR_MAX_DAYS
            and _YEAR_MIN_DAYS <= (current.start - period.start).days <= _YEAR_MAX_DAYS
            and abs(current.days - period.days) <= 10
        ):
            candidates.append((abs(lag - 365), period))
    if not candidates:
        return None
    best_distance = min(distance for distance, _ in candidates)
    best = [period for distance, period in candidates if distance == best_distance]
    return best[0] if len(best) == 1 else None


def _return_on_equity(
    observations: Sequence[FundamentalObservation],
    as_of: datetime,
) -> tuple[
    Decimal | None,
    _PeriodAmount | None,
    _PeriodAmount | None,
    _PeriodAmount | None,
    str | None,
]:
    annual_income = _annual_series(
        observations,
        metric="net_income",
        tag="NetIncomeLoss",
        as_of=as_of,
        expected_units={"USD"},
        required_eps_basis=None,
    )
    income = _latest_period(annual_income)
    if income is None or income.amount is None:
        return None, income, None, None, "Latest completed annual GAAP net income is unavailable."

    equity_periods = _instant_series(
        observations,
        metric="stockholders_equity",
        tag="StockholdersEquity",
        as_of=as_of,
    )
    beginning_date = income.start - timedelta(days=1)
    beginning = _instant_for_date(equity_periods, beginning_date)
    ending = _instant_for_date(equity_periods, income.end)
    if beginning is None or ending is None or beginning.amount is None or ending.amount is None:
        return None, income, beginning, ending, "Beginning or ending fiscal-year stockholders' equity is unavailable."

    average_equity = (beginning.amount + ending.amount) / Decimal("2")
    near_zero = max(
        Decimal("1"),
        max(abs(beginning.amount), abs(ending.amount)) * Decimal("0.000001"),
    )
    if average_equity <= 0 or abs(average_equity) <= near_zero:
        return None, income, beginning, ending, "Average stockholders' equity is negative or near zero."
    return income.amount / average_equity * Decimal("100"), income, beginning, ending, None


def _instant_series(
    observations: Sequence[FundamentalObservation],
    *,
    metric: str,
    tag: str,
    as_of: datetime,
) -> tuple[_PeriodAmount, ...]:
    relevant = [
        observation
        for observation in observations
        if observation.metric == metric
        and observation.tag == tag
        and observation.period_start is None
        and observation.available_at <= as_of
    ]
    grouped: dict[date, list[FundamentalObservation]] = defaultdict(list)
    for observation in relevant:
        grouped[observation.period_end].append(observation)
    periods: list[_PeriodAmount] = []
    for period_end, versions in grouped.items():
        latest_time = max(item.available_at for item in versions)
        latest = [item for item in versions if item.available_at == latest_time]
        source = max(latest, key=lambda item: item.accession_number)
        issue = None
        if len({item.value for item in latest}) > 1 or len({item.unit for item in latest}) > 1:
            issue = "Conflicting latest stockholders' equity observations."
        elif {item.taxonomy for item in latest} != {"us-gaap"}:
            issue = "Stockholders' equity taxonomy is not unambiguously US GAAP."
        elif {item.accounting_basis for item in latest} != {"us_gaap"} or source.unit != "USD":
            issue = "Stockholders' equity is not comparable US-GAAP USD data."
        elif any(item.quality is not FundamentalQuality.VALID for item in latest):
            issue = "; ".join(
                issue
                for item in latest
                for issue in item.quality_issues
            ) or "Latest equity observation is indeterminate."
        periods.append(
            _PeriodAmount(
                start=period_end,
                end=period_end,
                tag=tag,
                unit=source.unit,
                amount=None if issue else source.value,
                sources=tuple(latest),
                issue=issue,
            )
        )
    return tuple(periods)


def _instant_for_date(
    periods: Sequence[_PeriodAmount],
    target: date,
) -> _PeriodAmount | None:
    matches = [period for period in periods if period.end == target]
    return matches[0] if len(matches) == 1 else None


def _threshold_result(
    name: str,
    value: Decimal | None,
    threshold: Decimal,
    method: str,
    sources: tuple[SourceReference, ...],
    missing_reason: str,
    *,
    strictly_greater: bool = False,
) -> FundamentalCriterionResult:
    if value is None:
        return FundamentalCriterionResult(
            name=name,
            status=CriterionStatus.INDETERMINATE,
            value=None,
            threshold=threshold,
            source_references=sources,
            calculation_method=method,
            explanation=missing_reason,
        )
    passes = value > threshold if strictly_greater else value >= threshold
    return FundamentalCriterionResult(
        name=name,
        status=CriterionStatus.PASS if passes else CriterionStatus.FAIL,
        value=value,
        threshold=threshold,
        source_references=sources,
        calculation_method=method,
        explanation=(
            f"Calculated value {value}% meets the required threshold {threshold}%."
            if passes
            else f"Calculated value {value}% does not meet the required threshold {threshold}%."
        ),
    )


def _positive_consistency_result(
    values: Sequence[Decimal | None],
    sources: tuple[SourceReference, ...],
    revenue_issue: str | None,
) -> FundamentalCriterionResult:
    method = (
        "Both latest consecutive fiscal quarters must have positive YoY diluted GAAP EPS "
        "growth and positive YoY revenue growth; revenue may use same-concept YTD differences."
    )
    known_nonpositive = any(value is not None and value <= 0 for value in values)
    if known_nonpositive:
        return FundamentalCriterionResult(
            name="two_consecutive_quarters_growth",
            status=CriterionStatus.FAIL,
            value=None,
            threshold=Decimal("0"),
            source_references=sources,
            calculation_method=method,
            explanation="At least one of the latest two quarters has non-positive EPS or revenue growth.",
        )
    if any(value is None for value in values):
        explanation = revenue_issue or (
            "Growth for both metrics is unavailable for each of the latest two consecutive quarters."
        )
        return FundamentalCriterionResult(
            name="two_consecutive_quarters_growth",
            status=CriterionStatus.INDETERMINATE,
            value=None,
            threshold=Decimal("0"),
            source_references=sources,
            calculation_method=method,
            explanation=explanation,
        )
    return FundamentalCriterionResult(
        name="two_consecutive_quarters_growth",
        status=CriterionStatus.PASS,
        value=min(value for value in values if value is not None),
        threshold=Decimal("0"),
        source_references=sources,
        calculation_method=method,
        explanation="EPS and revenue growth were positive in both latest consecutive quarters.",
    )


def _refs(*periods: _PeriodAmount | None) -> tuple[SourceReference, ...]:
    observations = (
        source
        for period in periods
        if period is not None
        for source in period.sources
    )
    return _references(observations)


def _references(
    sources: Iterable[FundamentalObservation | _PeriodAmount | None],
) -> tuple[SourceReference, ...]:
    observations: list[FundamentalObservation] = []
    for source in sources:
        if source is None:
            continue
        if isinstance(source, _PeriodAmount):
            observations.extend(source.sources)
        else:
            observations.append(source)
    unique: dict[tuple[str, str, str, date, date], SourceReference] = {}
    for observation in observations:
        key = (
            observation.accession_number,
            observation.tag,
            observation.metric,
            observation.period_start or observation.period_end,
            observation.period_end,
        )
        unique[key] = SourceReference(
            provider="sec_edgar",
            source_id=observation.accession_number,
            metric=observation.metric,
            tag=observation.tag,
            value=observation.value,
            unit=observation.unit,
            period_start=observation.period_start,
            period_end=observation.period_end,
            available_at=observation.available_at,
        )
    return tuple(unique.values())


