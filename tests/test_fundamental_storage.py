from datetime import date, datetime, timezone
from dataclasses import replace
from decimal import Decimal
import hashlib

import pytest

from swing_trader.fundamentals import (
    CriterionStatus,
    EPSBasis,
    EarningsSurpriseBatch,
    EarningsSurpriseObservation,
    EarningsSurprisePayload,
    FundamentalDataIssue,
    FundamentalCriterionResult,
    FundamentalFiling,
    FundamentalObservation,
    FundamentalPayload,
    FundamentalQuality,
    FundamentalScreenResult,
    SECCompanyData,
    SourceReference,
)
from swing_trader.storage import (
    FundamentalStorageError,
    SQLiteDatabase,
    SQLiteFundamentalRepository,
)


UTC = timezone.utc
CIK = "0000000001"
ORIGINAL_ACCESSION = "0000000001-24-000001"
AMENDMENT_ACCESSION = "0000000001-24-000002"


def make_payload(
    endpoint: str,
    content: str,
    retrieved_at: datetime = datetime(2024, 2, 1, 21, tzinfo=UTC),
) -> FundamentalPayload:
    return FundamentalPayload(
        cik=CIK,
        endpoint=endpoint,
        request_url=f"https://data.sec.gov/{endpoint}",
        retrieved_at=retrieved_at,
        payload_hash=hashlib.sha256(content.encode("utf-8")).hexdigest(),
        payload_json=content,
    )


def make_filing(
    accession: str = ORIGINAL_ACCESSION,
    *,
    form: str = "10-Q",
    filed: date = date(2024, 2, 1),
    accepted_at: datetime = datetime(2024, 2, 1, 21, tzinfo=UTC),
    payload_hash: str = "submissions-hash",
    retrieved_at: datetime = datetime(2024, 2, 1, 21, tzinfo=UTC),
) -> FundamentalFiling:
    return FundamentalFiling(
        cik=CIK,
        accession_number=accession,
        form=form,
        filing_date=filed,
        accepted_at=accepted_at,
        available_at=accepted_at,
        availability_method="accepted_at",
        period_of_report=date(2023, 12, 31),
        primary_document="filing.htm",
        is_amendment=form.endswith("/A"),
        retrieved_at=retrieved_at,
        source_payload_hash=payload_hash,
    )


def make_observation(
    accession: str = ORIGINAL_ACCESSION,
    *,
    value: str = "1.25",
    form: str = "10-Q",
    filed: date = date(2024, 2, 1),
    accepted_at: datetime = datetime(2024, 2, 1, 21, tzinfo=UTC),
    payload_hash: str = "facts-hash",
    retrieved_at: datetime = datetime(2024, 2, 1, 21, tzinfo=UTC),
) -> FundamentalObservation:
    return FundamentalObservation(
        cik=CIK,
        accession_number=accession,
        metric="eps",
        taxonomy="us-gaap",
        tag="EarningsPerShareDiluted",
        value=Decimal(value),
        unit="USD / shares",
        period_start=date(2023, 10, 1),
        period_end=date(2023, 12, 31),
        fiscal_year=2024,
        fiscal_period="Q1",
        form=form,
        filing_date=filed,
        accepted_at=accepted_at,
        available_at=accepted_at,
        availability_method="accepted_at",
        retrieved_at=retrieved_at,
        source_payload_hash=payload_hash,
        accounting_basis="us_gaap",
        eps_basis="diluted",
        quality=FundamentalQuality.VALID,
    )


def company_data(
    *,
    filings: tuple[FundamentalFiling, ...] | None = None,
    observations: tuple[FundamentalObservation, ...] | None = None,
    issues: tuple[FundamentalDataIssue, ...] = (),
    complete: bool = True,
    payloads: tuple[FundamentalPayload, ...] | None = None,
) -> SECCompanyData:
    if payloads is None:
        payloads = (
            make_payload("submissions", '{"cik":"0000000001","filings":[]}'),
            make_payload("companyfacts", '{"cik":"0000000001","facts":{}}'),
        )
    submissions_hash = payloads[0].payload_hash
    facts_payload = next(
        (payload for payload in payloads if payload.endpoint == "companyfacts"),
        payloads[-1],
    )
    facts_hash = facts_payload.payload_hash
    if filings is None:
        filings = (make_filing(payload_hash=submissions_hash),)
    if observations is None:
        observations = (make_observation(payload_hash=facts_hash),)
    return SECCompanyData(
        cik=CIK,
        company_name="Example Issuer",
        filings=filings,
        observations=observations,
        payloads=payloads,
        issues=issues,
        complete=complete,
    )


def create_repository(tmp_path) -> SQLiteFundamentalRepository:
    database = SQLiteDatabase(f"sqlite:///{tmp_path / 'fundamentals.sqlite'}")
    return SQLiteFundamentalRepository(database)


def test_filing_observation_and_raw_payload_round_trip_with_deduplication(
    tmp_path,
) -> None:
    repository = create_repository(tmp_path)
    record = company_data(
        issues=(
            FundamentalDataIssue(
                code="unsupported_fact_unit",
                message="Unsupported unit.",
                tag="Revenues",
                source_payload_hash=None,
            ),
        )
    )

    first = repository.persist_company_data(record)
    second = repository.persist_company_data(record)

    assert (first.inserted_payloads, first.inserted_filings, first.inserted_observations) == (
        2,
        1,
        1,
    )
    assert (second.existing_payloads, second.existing_filings, second.existing_observations) == (
        2,
        1,
        1,
    )
    assert second.inserted_payloads == 0
    filings = repository.get_filings(
        CIK, datetime(2024, 3, 1, tzinfo=UTC)
    )
    observations = repository.get_observations(
        CIK, datetime(2024, 3, 1, tzinfo=UTC), metric="eps"
    )
    assert len(filings) == len(observations) == 1
    assert filings[0].accession_number == ORIGINAL_ACCESSION
    assert filings[0].accepted_at == datetime(2024, 2, 1, 21, tzinfo=UTC)
    assert observations[0].value == Decimal("1.25")
    assert observations[0].unit == "USD / shares"
    assert observations[0].accounting_basis == "us_gaap"
    assert observations[0].eps_basis == "diluted"
    assert observations[0].source_payload_hash == record.payloads[1].payload_hash
    assert len(repository.get_payloads(CIK)) == 2
    assert repository.get_issues(CIK)[0].code == "unsupported_fact_unit"


def test_amendments_are_separate_and_excluded_before_their_availability(tmp_path) -> None:
    repository = create_repository(tmp_path)
    payloads = (
        make_payload("submissions", '{"submission":"original"}'),
        make_payload(
            "submissions_archive",
            '{"submission":"amendment"}',
            datetime(2024, 5, 1, 15, tzinfo=UTC),
        ),
        make_payload("companyfacts", '{"facts":"both versions"}'),
    )
    original = make_filing(
        payload_hash=payloads[0].payload_hash,
    )
    amendment_time = datetime(2024, 5, 1, 15, tzinfo=UTC)
    amendment = make_filing(
        AMENDMENT_ACCESSION,
        form="10-Q/A",
        filed=date(2024, 5, 1),
        accepted_at=amendment_time,
        payload_hash=payloads[1].payload_hash,
        retrieved_at=amendment_time,
    )
    original_observation = make_observation(payload_hash=payloads[2].payload_hash)
    amendment_observation = make_observation(
        AMENDMENT_ACCESSION,
        value="1.10",
        form="10-Q/A",
        filed=date(2024, 5, 1),
        accepted_at=amendment_time,
        payload_hash=payloads[2].payload_hash,
        retrieved_at=amendment_time,
    )
    record = company_data(
        filings=(original, amendment),
        observations=(original_observation, amendment_observation),
        payloads=payloads,
    )
    repository.persist_company_data(record)

    before_amendment = datetime(2024, 4, 30, 23, 59, tzinfo=UTC)
    after_amendment = datetime(2024, 5, 2, tzinfo=UTC)
    assert [
        item.accession_number for item in repository.get_filings(CIK, before_amendment)
    ] == [ORIGINAL_ACCESSION]
    assert [
        item.accession_number
        for item in repository.get_observations(CIK, before_amendment)
    ] == [ORIGINAL_ACCESSION]
    later_filings = repository.get_filings(CIK, after_amendment)
    later_observations = repository.get_observations(CIK, after_amendment)
    assert {item.accession_number for item in later_filings} == {
        ORIGINAL_ACCESSION,
        AMENDMENT_ACCESSION,
    }
    assert {item.accession_number for item in later_observations} == {
        ORIGINAL_ACCESSION,
        AMENDMENT_ACCESSION,
    }
    assert next(item for item in later_filings if item.is_amendment).form == "10-Q/A"


def test_incomplete_response_and_naive_as_of_are_rejected(tmp_path) -> None:
    repository = create_repository(tmp_path)
    with pytest.raises(FundamentalStorageError, match="Incomplete SEC"):
        repository.persist_company_data(company_data(complete=False))

    with pytest.raises(ValueError, match="timezone-aware"):
        repository.get_filings(CIK, datetime(2024, 3, 1))


def _surprise_batch(
    *,
    retrieved_at: datetime = datetime(2025, 2, 1, 21, tzinfo=UTC),
    actual: str = "1.25",
) -> EarningsSurpriseBatch:
    content = f'[{{"period":"2024-12-31","actual":{actual},"estimate":1.2}}]'
    payload = EarningsSurprisePayload(
        symbol="TEST",
        endpoint="/stock/earnings",
        request_url="https://finnhub.io/api/v1/stock/earnings",
        retrieved_at=retrieved_at,
        payload_hash=hashlib.sha256(content.encode()).hexdigest(),
        payload_json=content,
    )
    observation = EarningsSurpriseObservation(
        symbol="TEST",
        reporting_period=date(2024, 12, 31),
        fiscal_year=2024,
        fiscal_quarter=4,
        actual_eps=Decimal(actual),
        consensus_eps=Decimal("1.2"),
        eps_basis=EPSBasis.UNKNOWN,
        reported_at=None,
        publicly_available_at=None,
        retrieved_at=retrieved_at,
        provider="finnhub",
        source_endpoint="/stock/earnings",
        source_payload_hash=payload.payload_hash,
        point_in_time_supported=False,
        quality=FundamentalQuality.INDETERMINATE,
        quality_issues=("EPS basis and public availability are not verified.",),
    )
    return EarningsSurpriseBatch(
        symbol="TEST",
        observations=(observation,),
        payload=payload,
    )


def test_earnings_surprises_are_append_only_deduplicated_and_retrieved_as_of(
    tmp_path,
) -> None:
    repository = create_repository(tmp_path)
    original = _surprise_batch()
    amendment = _surprise_batch(
        retrieved_at=datetime(2025, 3, 1, 21, tzinfo=UTC),
        actual="1.30",
    )

    first = repository.persist_earnings_surprise_batch(original)
    duplicate = repository.persist_earnings_surprise_batch(original)
    repository.persist_earnings_surprise_batch(amendment)

    assert first.inserted_payloads == first.inserted_observations == 1
    assert duplicate.existing_payloads == duplicate.existing_observations == 1
    before_update = repository.get_earnings_surprises(
        "TEST", datetime(2025, 2, 15, tzinfo=UTC)
    )
    after_update = repository.get_earnings_surprises(
        "TEST", datetime(2025, 3, 15, tzinfo=UTC)
    )
    assert len(before_update) == len(after_update) == 1
    assert before_update[0].actual_eps == Decimal("1.25")
    assert after_update[0].actual_eps == Decimal("1.30")
    assert before_update[0].quality is FundamentalQuality.INDETERMINATE


def _screen_result(
    *,
    as_of: datetime,
    evaluated_at: datetime,
    status: CriterionStatus = CriterionStatus.PASS,
) -> FundamentalScreenResult:
    names = (
        "quarterly_eps_growth_yoy",
        "quarterly_revenue_growth_yoy",
        "annual_eps_growth",
        "roe",
        "eps_growth_acceleration",
        "two_consecutive_quarters_growth",
        "earnings_surprises",
    )
    criteria = tuple(
        FundamentalCriterionResult(
            name=name,
            status=status,
            value=Decimal("25"),
            threshold=Decimal("25"),
            source_references=(
                SourceReference(
                    provider="sec_edgar",
                    source_id=ORIGINAL_ACCESSION,
                    metric="eps",
                    tag="EarningsPerShareDiluted",
                    value=Decimal("1.25"),
                    unit="USD / shares",
                    period_start=date(2023, 10, 1),
                    period_end=date(2023, 12, 31),
                    available_at=as_of,
                ),
            ),
            calculation_method="Fixture calculation.",
            explanation="Fixture explanation.",
        )
        for name in names
    )
    return FundamentalScreenResult(
        cik=CIK,
        symbol="TEST",
        as_of=as_of,
        evaluated_at=evaluated_at,
        criteria=criteria,
    )


def test_screen_calculations_round_trip_and_qualified_candidates_are_point_in_time(
    tmp_path,
) -> None:
    repository = create_repository(tmp_path)
    first_time = datetime(2025, 2, 1, 22, tzinfo=UTC)
    first = _screen_result(as_of=first_time, evaluated_at=first_time)
    repository.persist_screen_result(first)
    repository.persist_screen_result(first)

    before_evaluation = datetime(2025, 2, 1, 21, 59, tzinfo=UTC)
    assert repository.get_screen_result(CIK, before_evaluation) is None
    assert repository.get_qualified_candidates(before_evaluation) == ()
    restored = repository.get_screen_result(CIK, first_time)
    assert restored == first
    assert repository.get_qualified_candidates(first_time) == (first,)

    later_time = datetime(2025, 2, 2, 22, tzinfo=UTC)
    later_failure = _screen_result(
        as_of=later_time,
        evaluated_at=later_time,
        status=CriterionStatus.FAIL,
    )
    repository.persist_screen_result(later_failure)
    assert repository.get_qualified_candidates(first_time) == (first,)
    assert repository.get_qualified_candidates(later_time) == ()


def test_conflicting_accession_rolls_back_new_payloads(tmp_path) -> None:
    repository = create_repository(tmp_path)
    original = company_data()
    repository.persist_company_data(original)
    new_payload = make_payload(
        "submissions",
        '{"changed":"payload"}',
        datetime(2024, 3, 1, tzinfo=UTC),
    )
    conflict = make_filing(
        form="10-Q/A",
        payload_hash=new_payload.payload_hash,
        retrieved_at=datetime(2024, 3, 1, tzinfo=UTC),
    )

    with pytest.raises(FundamentalStorageError, match="Conflicting filing metadata"):
        repository.persist_company_data(
            company_data(
                filings=(conflict,),
                observations=(),
                payloads=(new_payload,),
            )
        )

    assert len(repository.get_payloads(CIK)) == 2
    assert [item.form for item in repository.get_filings(CIK, datetime(2024, 4, 1, tzinfo=UTC))] == [
        "10-Q"
    ]


def test_changed_fact_under_same_accession_is_rejected_without_point_in_time_leak(
    tmp_path,
) -> None:
    repository = create_repository(tmp_path)
    original = company_data()
    repository.persist_company_data(original)
    refreshed_facts = make_payload(
        "companyfacts",
        '{"updated":"fact value"}',
        datetime(2024, 3, 1, tzinfo=UTC),
    )
    later_observation = make_observation(
        value="9.99",
        payload_hash=refreshed_facts.payload_hash,
        retrieved_at=refreshed_facts.retrieved_at,
    )

    with pytest.raises(FundamentalStorageError, match="Conflicting values"):
        repository.persist_company_data(
            company_data(
                filings=original.filings,
                observations=(later_observation,),
                payloads=(*original.payloads, refreshed_facts),
            )
        )

    earlier = repository.get_observations(
        CIK, datetime(2024, 2, 2, tzinfo=UTC), metric="eps"
    )
    later = repository.get_observations(
        CIK, datetime(2024, 4, 1, tzinfo=UTC), metric="eps"
    )
    assert [item.value for item in earlier] == [Decimal("1.25")]
    assert [item.value for item in later] == [Decimal("1.25")]
    assert len(repository.get_payloads(CIK)) == 2


def test_observation_without_matching_filing_is_rejected_transactionally(
    tmp_path,
) -> None:
    repository = create_repository(tmp_path)
    record = company_data(filings=())

    with pytest.raises(FundamentalStorageError, match="no persisted filing"):
        repository.persist_company_data(record)

    assert repository.get_payloads(CIK) == ()
    assert repository.get_filings(CIK, datetime(2024, 3, 1, tzinfo=UTC)) == ()
    assert repository.get_observations(CIK, datetime(2024, 3, 1, tzinfo=UTC)) == ()


@pytest.mark.parametrize(
    "observation_changes",
    [
        {
            "accepted_at": datetime(2024, 2, 2, 21, tzinfo=UTC),
            "available_at": datetime(2024, 2, 2, 21, tzinfo=UTC),
        },
        {"available_at": datetime(2024, 2, 2, 21, tzinfo=UTC)},
        {"form": "10-K"},
        {"filing_date": date(2024, 2, 2)},
        {
            "accepted_at": None,
            "availability_method": "next_session_fallback",
            "available_at": datetime(2024, 2, 5, 14, 30, tzinfo=UTC),
        },
    ],
)
def test_observation_filing_availability_mismatch_is_rejected_transactionally(
    tmp_path,
    observation_changes,
) -> None:
    repository = create_repository(tmp_path)
    original = company_data()
    inconsistent_observation = replace(
        original.observations[0],
        **observation_changes,
    )
    record = company_data(
        filings=original.filings,
        observations=(inconsistent_observation,),
        payloads=original.payloads,
    )

    with pytest.raises(FundamentalStorageError, match="metadata do not match"):
        repository.persist_company_data(record)

    assert repository.get_payloads(CIK) == ()
    assert repository.get_filings(CIK, datetime(2024, 3, 1, tzinfo=UTC)) == ()
    assert repository.get_observations(CIK, datetime(2024, 3, 1, tzinfo=UTC)) == ()


def test_invalid_observation_period_is_rejected() -> None:
    with pytest.raises(ValueError, match="period_start"):
        FundamentalObservation(
            cik=CIK,
            accession_number=ORIGINAL_ACCESSION,
            metric="revenue",
            taxonomy="us-gaap",
            tag="Revenues",
            value=Decimal("100"),
            unit="USD",
            period_start=date(2024, 2, 1),
            period_end=date(2024, 1, 1),
            fiscal_year=2024,
            fiscal_period="Q1",
            form="10-Q",
            filing_date=date(2024, 2, 1),
            accepted_at=datetime(2024, 2, 1, 21, tzinfo=UTC),
            available_at=datetime(2024, 2, 1, 21, tzinfo=UTC),
            availability_method="accepted_at",
            retrieved_at=datetime(2024, 2, 1, 21, tzinfo=UTC),
            source_payload_hash="facts-hash",
            accounting_basis="us_gaap",
            eps_basis=None,
        )

