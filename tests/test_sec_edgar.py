from datetime import datetime, timezone
import hashlib
import json
import ssl
from urllib.error import URLError
from unittest.mock import MagicMock, Mock

import pytest

from swing_trader.config import Settings
import swing_trader.data.sec_edgar as sec_edgar_module
from swing_trader.data.sec_edgar import (
    SECAPIError,
    SECConfigurationError,
    SECConnectionError,
    SECEDGARClient,
    SECResponseError,
)
from swing_trader.fundamentals import FundamentalQuality
from swing_trader.storage import SQLiteDatabase, SQLiteFundamentalRepository


UTC = timezone.utc
CIK = 320193
CIK_PADDED = "0000320193"


def json_bytes(value: object) -> bytes:
    return json.dumps(value, separators=(",", ":")).encode("utf-8")


def submissions(
    *,
    accession: str = "0000320193-24-000001",
    form: str = "10-Q",
    filing_date: str = "2024-05-03",
    accepted_at: str | None = "2024-05-03T20:00:00.000Z",
    files: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    recent: dict[str, object] = {
        "accessionNumber": [accession],
        "form": [form],
        "filingDate": [filing_date],
        "reportDate": ["2024-03-30"],
        "primaryDocument": ["report.htm"],
    }
    if accepted_at is not None:
        recent["acceptanceDateTime"] = [accepted_at]
    return {
        "cik": CIK,
        "name": "Example Issuer",
        "filings": {"recent": recent, "files": files or []},
    }


def fact(
    accession: str = "0000320193-24-000001",
    *,
    filed: str = "2024-05-03",
    form: str = "10-Q",
    start: str = "2024-01-01",
    end: str = "2024-03-30",
    value: object = 1.25,
    fiscal_year: int = 2024,
    fiscal_period: str = "Q1",
) -> dict[str, object]:
    return {
        "accn": accession,
        "fy": fiscal_year,
        "fp": fiscal_period,
        "form": form,
        "filed": filed,
        "start": start,
        "end": end,
        "val": value,
        "frame": "CY2024Q1",
    }


def company_facts(
    *,
    eps_facts: list[dict[str, object]] | None = None,
    revenue_units: dict[str, list[dict[str, object]]] | None = None,
    net_income_facts: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    eps_values = eps_facts if eps_facts is not None else [fact()]
    revenue_values = revenue_units if revenue_units is not None else {"USD": [fact(value=100)]}
    net_income_values = net_income_facts if net_income_facts is not None else [fact(value=20)]
    return {
        "cik": CIK,
        "entityName": "Example Issuer",
        "facts": {
            "us-gaap": {
                "EarningsPerShareDiluted": {
                    "units": {"USD / shares": eps_values},
                },
                "Revenues": {
                    "units": revenue_values,
                },
                "NetIncomeLoss": {
                    "units": {"USD": net_income_values},
                },
            }
        },
    }


def make_client(transport: Mock) -> SECEDGARClient:
    return SECEDGARClient(
        settings=Settings(sec_user_agent="SwingTrader tests contact@example.com"),
        transport=transport,
        min_request_interval=0,
    )


def test_default_transport_uses_a_verified_certifi_context(monkeypatch) -> None:
    response = MagicMock()
    response.__enter__.return_value.read.return_value = b"{}"
    urlopen = Mock(return_value=response)
    monkeypatch.setattr(sec_edgar_module, "urlopen", urlopen)

    transport = sec_edgar_module._UrllibJSONTransport()
    result = transport.get(
        "https://data.sec.gov/submissions/CIK0000320193.json",
        {"User-Agent": "SwingTrader tests contact@example.com"},
        10,
    )

    context = urlopen.call_args.kwargs["context"]
    assert result == b"{}"
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname
    assert context.cert_store_stats()["x509_ca"] > 0


def test_connection_errors_include_endpoint_and_safe_cause(caplog) -> None:
    transport = Mock()
    transport.get.side_effect = URLError(
        ssl.SSLCertVerificationError(1, "local test certificate detail")
    )
    client = make_client(transport)

    with pytest.raises(SECConnectionError) as error:
        client.get_company_data(CIK_PADDED)

    assert "endpoint submissions" in str(error.value)
    assert "TLS certificate verification failed" in str(error.value)
    assert "contact@example.com" not in caplog.text
    assert "local test certificate detail" not in caplog.text


def test_fetches_submissions_and_companyfacts_with_provenance() -> None:
    transport = Mock()
    transport.get.side_effect = [
        json_bytes(submissions()),
        json_bytes(company_facts()),
    ]
    client = make_client(transport)

    data = client.get_company_data(str(CIK))

    assert data.cik == CIK_PADDED
    assert data.company_name == "Example Issuer"
    assert data.complete
    assert len(data.payloads) == 2
    assert len(data.filings) == 1
    filing = data.filings[0]
    assert filing.accession_number == "0000320193-24-000001"
    assert filing.accepted_at == datetime(2024, 5, 3, 20, tzinfo=UTC)
    assert filing.available_at == filing.accepted_at
    assert filing.availability_method == "accepted_at"
    assert len(data.observations) == 3
    eps = next(item for item in data.observations if item.metric == "eps")
    assert eps.tag == "EarningsPerShareDiluted"
    assert eps.accounting_basis == "us_gaap"
    assert eps.eps_basis == "diluted"
    assert eps.value.as_tuple().digits == (1, 2, 5)
    assert all(item.source_payload_hash == data.payloads[-1].payload_hash for item in data.observations)

    request = transport.get.call_args_list[0]
    assert request.args[0] == (
        "https://data.sec.gov/submissions/CIK0000320193.json"
    )
    assert request.args[1]["User-Agent"] == "SwingTrader tests contact@example.com"


def test_fetches_submission_archives_and_uses_next_session_fallback() -> None:
    archived_filing = {
        "accessionNumber": ["0000320193-23-000001"],
        "form": ["10-K/A"],
        "filingDate": ["2024-01-05"],
        "reportDate": ["2023-09-30"],
        "primaryDocument": ["annual-amendment.htm"],
    }
    transport = Mock()
    transport.get.side_effect = [
        json_bytes(
            submissions(
                files=[{"name": "CIK0000320193-submissions-001.json"}]
            )
        ),
        json_bytes(archived_filing),
        json_bytes(
            company_facts(
                eps_facts=[
                    fact(
                        accession="0000320193-24-000001",
                        filed="2024-05-03",
                    )
                ]
            )
        ),
    ]

    data = make_client(transport).get_company_data(CIK_PADDED)

    assert len(data.filings) == 2
    amendment = next(item for item in data.filings if item.is_amendment)
    assert amendment.accession_number == "0000320193-23-000001"
    assert amendment.accepted_at is None
    assert amendment.availability_method == "next_session_fallback"
    assert amendment.available_at == datetime(2024, 1, 8, 14, 30, tzinfo=UTC)


def test_archive_filename_cik_must_match_requested_company() -> None:
    transport = Mock()
    transport.get.return_value = json_bytes(
        submissions(files=[{"name": "CIK0000000002-submissions-001.json"}])
    )

    with pytest.raises(SECResponseError, match="filename CIK"):
        make_client(transport).get_company_data(CIK_PADDED)

    assert transport.get.call_count == 1


def test_missing_archive_metadata_returns_partial_data_with_issue() -> None:
    response = submissions()
    del response["filings"]["files"]
    transport = Mock()
    transport.get.side_effect = [
        json_bytes(response),
        json_bytes(company_facts()),
    ]

    data = make_client(transport).get_company_data(CIK_PADDED)

    assert not data.complete
    assert len(data.filings) == 1
    assert len(data.observations) == 3
    assert any(issue.code == "missing_archive_metadata" for issue in data.issues)


def test_invalid_required_filing_row_returns_partial_data() -> None:
    response = submissions()
    recent = response["filings"]["recent"]
    recent.update(
        {
            "accessionNumber": [
                "0000320193-24-000001",
                "0000320193-24-000002",
            ],
            "form": ["10-Q", "10-Q"],
            "filingDate": ["2024-05-03", "not-a-date"],
            "acceptanceDateTime": [
                "2024-05-03T20:00:00.000Z",
                "2024-05-06T20:00:00.000Z",
            ],
            "reportDate": ["2024-03-30", "2024-03-30"],
            "primaryDocument": ["report.htm", "report-2.htm"],
        }
    )
    transport = Mock()
    transport.get.side_effect = [
        json_bytes(response),
        json_bytes(company_facts()),
    ]

    data = make_client(transport).get_company_data(CIK_PADDED)

    assert not data.complete
    assert [filing.accession_number for filing in data.filings] == [
        "0000320193-24-000001"
    ]
    assert any(issue.code == "invalid_filing_record" for issue in data.issues)


def test_mismatched_acceptance_array_is_discarded_instead_of_indexed() -> None:
    response = submissions()
    recent = response["filings"]["recent"]
    recent.update(
        {
            "accessionNumber": [
                "0000320193-24-000001",
                "0000320193-24-000002",
                "0000320193-24-000003",
            ],
            "form": ["10-Q", "10-Q", "10-Q"],
            "filingDate": ["2024-05-03", "2024-05-06", "2024-05-07"],
            "acceptanceDateTime": [
                "2024-05-03T20:00:00.000Z",
                "2024-05-07T20:00:00.000Z",
            ],
            "reportDate": ["2024-03-30"] * 3,
            "primaryDocument": ["one.htm", "two.htm", "three.htm"],
        }
    )
    transport = Mock()
    transport.get.side_effect = [
        json_bytes(response),
        json_bytes(company_facts()),
    ]

    data = make_client(transport).get_company_data(CIK_PADDED)

    assert [filing.accepted_at for filing in data.filings] == [None, None, None]
    assert [filing.available_at for filing in data.filings] == [
        datetime(2024, 5, 6, 13, 30, tzinfo=UTC),
        datetime(2024, 5, 7, 13, 30, tzinfo=UTC),
        datetime(2024, 5, 8, 13, 30, tzinfo=UTC),
    ]
    assert any(
        issue.code == "optional_filing_array_incomplete"
        and "acceptanceDateTime" in issue.message
        for issue in data.issues
    )


def test_extra_acceptance_timestamp_is_discarded() -> None:
    response = submissions()
    response["filings"]["recent"]["acceptanceDateTime"] = [
        "2024-05-03T20:00:00.000Z",
        "2024-05-04T20:00:00.000Z",
    ]
    transport = Mock()
    transport.get.side_effect = [
        json_bytes(response),
        json_bytes(company_facts()),
    ]

    data = make_client(transport).get_company_data(CIK_PADDED)

    assert data.filings[0].accepted_at is None
    assert data.filings[0].available_at == datetime(2024, 5, 6, 13, 30, tzinfo=UTC)


@pytest.mark.parametrize(
    ("filing_date", "expected_open"),
    [
        ("2025-03-07", datetime(2025, 3, 10, 13, 30, tzinfo=UTC)),
        ("2024-11-01", datetime(2024, 11, 4, 14, 30, tzinfo=UTC)),
    ],
)
def test_next_session_fallback_tracks_dst_boundaries(
    filing_date: str,
    expected_open: datetime,
) -> None:
    transport = Mock()
    transport.get.side_effect = [
        json_bytes(submissions(filing_date=filing_date, accepted_at=None)),
        json_bytes(company_facts()),
    ]

    data = make_client(transport).get_company_data(CIK_PADDED)

    assert data.filings[0].available_at == expected_open


def test_unmatched_fact_accession_is_not_normalized_and_is_reported(tmp_path) -> None:
    transport = Mock()
    transport.get.side_effect = [
        json_bytes(submissions()),
        json_bytes(
            company_facts(
                eps_facts=[fact(accession="0000320193-24-999999")]
            )
        ),
    ]

    data = make_client(transport).get_company_data(CIK_PADDED)
    assert data.complete
    assert all(item.accession_number != "0000320193-24-999999" for item in data.observations)
    assert any(
        issue.code == "unmatched_filing_accession"
        and issue.accession_number == "0000320193-24-999999"
        for issue in data.issues
    )
    repository = SQLiteFundamentalRepository(SQLiteDatabase(f"sqlite:///{tmp_path / 'fundamentals.db'}"))
    repository.persist_company_data(data)
    assert all(item.accession_number != "0000320193-24-999999"
        for item in repository.get_observations(CIK_PADDED, datetime(2025, 1, 1, tzinfo=UTC)))
    assert len(repository.get_payloads(CIK_PADDED)) == 2


def test_fact_filing_metadata_mismatch_is_indeterminate_but_bound_to_submission(tmp_path) -> None:
    transport = Mock()
    transport.get.side_effect = [json_bytes(submissions()), json_bytes(company_facts(
        eps_facts=[fact(form="10-K", filed="2024-05-02")] ))]
    data = make_client(transport).get_company_data(CIK_PADDED)
    observation = data.observations[0]
    assert observation.form == "10-Q"
    assert observation.filing_date.isoformat() == "2024-05-03"
    assert observation.quality is FundamentalQuality.INDETERMINATE
    assert any("Fact form does not match" in issue for issue in observation.quality_issues)
    assert any("Fact filing date does not match" in issue for issue in observation.quality_issues)
    repository = SQLiteFundamentalRepository(SQLiteDatabase(f"sqlite:///{tmp_path / 'mismatch.db'}"))
    repository.persist_company_data(data)
    stored = repository.get_observations(CIK_PADDED, datetime(2025, 1, 1, tzinfo=UTC))
    assert any(item.quality is FundamentalQuality.INDETERMINATE for item in stored)


def test_duplicate_submission_accession_keeps_verified_metadata_and_payload_provenance() -> None:
    response = submissions(files=[{"name": "CIK0000320193-submissions-001.json"}])
    duplicate = {"accessionNumber": ["0000320193-24-000001"], "form": ["10-Q"],
        "filingDate": ["2024-05-03"], "acceptanceDateTime": ["2024-05-03T20:00:00.000Z"],
        "reportDate": ["2024-03-30"], "primaryDocument": ["report.htm"]}
    transport = Mock()
    transport.get.side_effect = [json_bytes(response), json_bytes(duplicate), json_bytes(company_facts())]
    data = make_client(transport).get_company_data(CIK_PADDED)
    assert len(data.filings) == 1
    assert len(data.observations) == 3
    assert len(data.payloads) == 3


def test_retrieval_timestamps_are_captured_for_each_response(monkeypatch) -> None:
    import swing_trader.data.sec_edgar as sec_edgar_module

    retrieval_times = iter(
        [
            datetime(2024, 5, 3, 20, 0, tzinfo=UTC),
            datetime(2024, 5, 3, 20, 1, tzinfo=UTC),
        ]
    )

    class ControlledDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = next(retrieval_times)
            return value.astimezone(tz) if tz is not None else value.replace(tzinfo=None)

    monkeypatch.setattr(sec_edgar_module, "datetime", ControlledDatetime)
    transport = Mock()
    transport.get.side_effect = [
        json_bytes(submissions()),
        json_bytes(company_facts()),
    ]

    data = make_client(transport).get_company_data(CIK_PADDED)

    assert [payload.retrieved_at for payload in data.payloads] == [
        datetime(2024, 5, 3, 20, 0, tzinfo=UTC),
        datetime(2024, 5, 3, 20, 1, tzinfo=UTC),
    ]
    assert data.filings[0].retrieved_at == data.payloads[0].retrieved_at
    assert all(
        observation.retrieved_at == data.payloads[1].retrieved_at
        for observation in data.observations
    )


def test_incompatible_eps_units_and_invalid_periods_are_flagged() -> None:
    invalid_period = fact(start="2024-04-01", end="2024-03-30", value=100)
    basic_eps = fact(value=2.0)
    wrong_unit_facts = company_facts(
        eps_facts=[],
        revenue_units={"EUR": [fact(value=100)]},
        net_income_facts=[invalid_period],
    )
    wrong_unit_facts["facts"]["us-gaap"]["EarningsPerShareBasic"] = {
        "units": {"USD / shares": [basic_eps]}
    }
    transport = Mock()
    transport.get.side_effect = [
        json_bytes(submissions()),
        json_bytes(wrong_unit_facts),
    ]

    result = make_client(transport).get_company_data(CIK_PADDED)

    basic = next(item for item in result.observations if item.tag == "EarningsPerShareBasic")
    assert basic.quality is FundamentalQuality.INDETERMINATE
    assert basic.eps_basis == "basic"
    assert any(issue.code == "unsupported_fact_unit" for issue in result.issues)
    assert any(issue.code == "invalid_financial_observation" for issue in result.issues)
    assert not any(item.metric == "revenue" for item in result.observations)
    assert not any(item.metric == "net_income" for item in result.observations)


def test_invalid_acceptance_timestamp_uses_conservative_availability() -> None:
    transport = Mock()
    transport.get.side_effect = [
        json_bytes(submissions(accepted_at="not-a-timestamp")),
        json_bytes(company_facts()),
    ]

    data = make_client(transport).get_company_data(CIK_PADDED)

    assert data.filings[0].accepted_at is None
    assert data.filings[0].available_at == datetime(2024, 5, 6, 13, 30, tzinfo=UTC)
    assert any(issue.code == "invalid_acceptance_timestamp" for issue in data.issues)


def test_missing_user_agent_is_rejected_without_a_request() -> None:
    transport = Mock()

    with pytest.raises(SECConfigurationError, match="SEC_USER_AGENT"):
        SECEDGARClient(settings=Settings(sec_user_agent=""), transport=transport)

    transport.get.assert_not_called()


def test_api_failure_and_incomplete_responses_fail_explicitly() -> None:
    transport = Mock()
    transport.get.side_effect = SECAPIError("mock HTTP 403")
    with pytest.raises(SECAPIError):
        make_client(transport).get_company_data(CIK_PADDED)

    transport = Mock()
    transport.get.return_value = json_bytes({"cik": CIK, "name": "Example Issuer"})
    with pytest.raises(SECResponseError, match="filings metadata"):
        make_client(transport).get_company_data(CIK_PADDED)

    transport = Mock()
    transport.get.side_effect = [
        json_bytes(submissions()),
        json_bytes({"cik": CIK, "entityName": "Example Issuer"}),
    ]
    with pytest.raises(SECResponseError, match="facts object"):
        make_client(transport).get_company_data(CIK_PADDED)


def test_missing_us_gaap_taxonomy_is_reported_without_observations() -> None:
    transport = Mock()
    transport.get.side_effect = [
        json_bytes(submissions()),
        json_bytes(
            {
                "cik": CIK,
                "entityName": "Example Issuer",
                "facts": {"ifrs-full": {}},
            }
        ),
    ]

    data = make_client(transport).get_company_data(CIK_PADDED)

    assert data.observations == ()
    assert any(issue.code == "us_gaap_unavailable" for issue in data.issues)


def test_payload_hash_matches_exact_response_body() -> None:
    body = json_bytes(submissions())
    transport = Mock()
    transport.get.side_effect = [body, json_bytes(company_facts())]

    data = make_client(transport).get_company_data(CIK_PADDED)

    assert data.payloads[0].payload_hash == hashlib.sha256(body).hexdigest()

