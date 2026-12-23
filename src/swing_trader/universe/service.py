from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from swing_trader.fundamentals.models import CriterionStatus
from swing_trader.universe.models import (
    AlpacaAssetRecord,
    MarketCapCategory,
    SecurityClassification,
    UniverseCheck,
    UniverseEligibility,
    UniverseRules,
)


class UniverseEligibilityEvaluator:
    def __init__(self, rules: UniverseRules | None = None) -> None:
        self.rules = rules or UniverseRules()

    def evaluate(
        self,
        asset: AlpacaAssetRecord | None,
        classification: SecurityClassification | None,
        *,
        price: Decimal | None,
        average_daily_dollar_volume: Decimal | None,
        as_of: datetime,
        symbol: str | None = None,
    ) -> UniverseEligibility:
        if as_of.tzinfo is None or as_of.utcoffset() is None:
            raise ValueError("as_of must be timezone-aware")
        symbol = asset.symbol.upper() if asset is not None else (
            classification.symbol.upper()
            if classification
            else symbol.strip().upper()
            if symbol
            else "UNKNOWN"
        )
        checks: list[UniverseCheck] = []
        if asset is None:
            checks.append(
                UniverseCheck(
                    "asset_listing",
                    CriterionStatus.INDETERMINATE,
                    None,
                    "active Alpaca US-equity asset",
                    "No Alpaca asset record is available for this symbol.",
                )
            )
        else:
            if asset.retrieved_at > as_of:
                checks.append(
                    UniverseCheck(
                        "asset_listing",
                        CriterionStatus.INDETERMINATE,
                        asset.retrieved_at.isoformat(),
                        "listing data available by as_of",
                        "Alpaca asset metadata was retrieved after the requested as-of timestamp.",
                    )
                )
            else:
                checks.extend(
                    (
                        self._boolean_check(
                            "asset_class",
                            asset.asset_class == "us_equity"
                            if asset.asset_class is not None
                            else None,
                            True,
                            asset.asset_class,
                        ),
                        self._boolean_check(
                            "active_status",
                            asset.status == "active" if asset.status is not None else None,
                            True,
                            asset.status,
                        ),
                        self._boolean_check(
                            "tradable",
                            asset.tradable,
                            True,
                            asset.tradable,
                        ),
                        self._exchange_check(asset.exchange),
                    )
                )

        checks.extend(
            (
                self._numeric_check(
                    "share_price",
                    price,
                    self.rules.min_share_price,
                    "Current completed-session close must meet the configured minimum.",
                ),
                self._numeric_check(
                    "average_daily_dollar_volume",
                    average_daily_dollar_volume,
                    self.rules.min_average_daily_dollar_volume,
                    f"Average close × volume over {self.rules.dollar_volume_window} "
                    "completed sessions must meet the configured minimum.",
                ),
            )
        )
        checks.extend(self._classification_checks(classification, as_of))
        statuses = {check.status for check in checks}
        status = (
            CriterionStatus.FAIL
            if CriterionStatus.FAIL in statuses
            else CriterionStatus.INDETERMINATE
            if CriterionStatus.INDETERMINATE in statuses
            else CriterionStatus.PASS
        )
        failed = [check.name for check in checks if check.status is CriterionStatus.FAIL]
        unknown = [
            check.name
            for check in checks
            if check.status is CriterionStatus.INDETERMINATE
        ]
        explanation = (
            "All required listing, classification, price, and liquidity checks passed."
            if status is CriterionStatus.PASS
            else "Failed universe checks: " + ", ".join(failed)
            if failed
            else "Indeterminate universe checks: " + ", ".join(unknown)
        )
        usable_classification = (
            classification
            if classification is not None
            and classification.verified
            and classification.available_at is not None
            and classification.available_at <= as_of
            else None
        )
        return UniverseEligibility(
            symbol=symbol,
            status=status,
            checks=tuple(checks),
            market_cap_category=(
                usable_classification.market_cap_category
                if usable_classification
                else MarketCapCategory.UNKNOWN
            ),
            industry=usable_classification.industry if usable_classification else None,
            classification_provider=(
                usable_classification.provider if usable_classification else None
            ),
            classification_source_id=(
                usable_classification.source_id if usable_classification else None
            ),
            explanation=explanation,
        )

    def _classification_checks(
        self,
        classification: SecurityClassification | None,
        as_of: datetime,
    ) -> tuple[UniverseCheck, ...]:
        if classification is None:
            return (
                UniverseCheck(
                    "security_classification",
                    CriterionStatus.INDETERMINATE,
                    None,
                    "confirmed individual stock; not ETF, OTC, or leveraged",
                    "Alpaca asset metadata does not establish security type, ETF, or leverage classification.",
                ),
            )
        if classification.available_at is None or classification.available_at > as_of:
            return (
                UniverseCheck(
                    "security_classification",
                    CriterionStatus.INDETERMINATE,
                    classification.provider,
                    "classification available by as_of",
                    "Security classification is missing a public availability timestamp or is future-dated.",
                ),
            )

        checks = [
            self._boolean_check(
                "individual_stock",
                classification.individual_stock,
                True,
                classification.individual_stock,
            ),
            self._boolean_check(
                "exclude_etf",
                None
                if classification.is_etf is None
                else not classification.is_etf,
                True,
                classification.is_etf,
            ),
            self._boolean_check(
                "exclude_otc",
                None if classification.is_otc is None else not classification.is_otc,
                True,
                classification.is_otc,
            ),
            self._boolean_check(
                "exclude_leveraged",
                None
                if classification.is_leveraged is None
                else not classification.is_leveraged,
                True,
                classification.is_leveraged,
            ),
        ]
        if not classification.provider or not classification.source_id:
            checks.append(
                UniverseCheck(
                    "classification_source",
                    CriterionStatus.INDETERMINATE,
                    classification.provider,
                    "identified provider and source record",
                    "Classification values lack provider or source-record provenance.",
                )
            )
        return tuple(checks)

    def _exchange_check(self, exchange: str | None) -> UniverseCheck:
        if exchange is None:
            return UniverseCheck(
                "exchange",
                CriterionStatus.INDETERMINATE,
                None,
                tuple(sorted(self.rules.allowed_exchanges)),
                "Exchange is unavailable; listing eligibility cannot be confirmed.",
            )
        normalized = exchange.strip().upper()
        return UniverseCheck(
            "exchange",
            CriterionStatus.PASS
            if normalized in self.rules.allowed_exchanges
            else CriterionStatus.FAIL,
            normalized,
            tuple(sorted(self.rules.allowed_exchanges)),
            (
                "Listed on an allowed exchange."
                if normalized in self.rules.allowed_exchanges
                else "OTC or other non-configured exchanges are excluded."
            ),
        )

    @staticmethod
    def _boolean_check(
        name: str,
        value: bool | None,
        required: bool,
        original_value: object,
    ) -> UniverseCheck:
        status = (
            CriterionStatus.INDETERMINATE
            if value is None
            else CriterionStatus.PASS
            if value is required
            else CriterionStatus.FAIL
        )
        explanation = (
            "Required attribute is confirmed."
            if status is CriterionStatus.PASS
            else "Required attribute is explicitly contradicted."
            if status is CriterionStatus.FAIL
            else "Required attribute is unavailable."
        )
        return UniverseCheck(name, status, original_value, required, explanation)

    @staticmethod
    def _numeric_check(
        name: str,
        value: Decimal | None,
        threshold: Decimal,
        explanation: str,
    ) -> UniverseCheck:
        if value is None:
            status = CriterionStatus.INDETERMINATE
        else:
            status = (
                CriterionStatus.PASS
                if value >= threshold
                else CriterionStatus.FAIL
            )
        return UniverseCheck(name, status, value, threshold, explanation)
