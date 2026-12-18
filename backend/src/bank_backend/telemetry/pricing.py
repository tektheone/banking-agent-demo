"""Model price table and cost arithmetic.

Prices live in ``model_prices.toml`` (dated and versioned). Costs are computed with
``Decimal`` so the arithmetic is exact; usage is stored as integer nano-USD.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

DEFAULT_PRICES_FILE = Path(__file__).with_name("model_prices.toml")
_MILLION = Decimal(1_000_000)
_NANO = Decimal(1_000_000_000)
# A dated snapshot of a priced model: "<model>-2025-11-13" or "<model>-20251113".
_SNAPSHOT_SUFFIX = re.compile(r"-(\d{4}-\d{2}-\d{2}|\d{8})")


@dataclass(frozen=True)
class ModelPrice:
    input_per_mtok: Decimal
    output_per_mtok: Decimal


@dataclass(frozen=True)
class Cost:
    input_usd: Decimal
    output_usd: Decimal

    @property
    def total_usd(self) -> Decimal:
        return self.input_usd + self.output_usd

    @property
    def total_nano_usd(self) -> int:
        return int((self.total_usd * _NANO).to_integral_value(ROUND_HALF_UP))


@dataclass(frozen=True)
class PriceTable:
    version: str
    as_of: str
    currency: str
    models: Mapping[str, ModelPrice]

    def lookup(self, model: str) -> ModelPrice | None:
        if model in self.models:
            return self.models[model]
        for known in sorted(self.models, key=len, reverse=True):
            if model.startswith(known) and _SNAPSHOT_SUFFIX.fullmatch(model[len(known) :]):
                return self.models[known]
        return None

    def cost(self, model: str, input_tokens: int, output_tokens: int) -> Cost | None:
        """The cost of one call, or ``None`` if the model has no price."""
        price = self.lookup(model)
        if price is None:
            return None
        return Cost(
            input_usd=Decimal(input_tokens) * price.input_per_mtok / _MILLION,
            output_usd=Decimal(output_tokens) * price.output_per_mtok / _MILLION,
        )


def load_price_table(path: str | Path | None = None) -> PriceTable:
    raw = tomllib.loads(Path(path or DEFAULT_PRICES_FILE).read_text())
    models = {
        name: ModelPrice(Decimal(str(entry["input"])), Decimal(str(entry["output"])))
        for name, entry in raw["models"].items()
    }
    return PriceTable(str(raw["version"]), str(raw["as_of"]), str(raw.get("currency", "USD")), models)
