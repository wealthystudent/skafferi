# SPDX-License-Identifier: Apache-2.0

"""Structured Reason codes emitted by pure domain modules."""

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from types import MappingProxyType
from typing import Final

from skafferi.identity.money import Money
from skafferi.identity.quantity import Measure, Quantity

REASON_CODE_RE: Final = re.compile(r"^[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*$")

type ReasonParam = str | int | bool | date | datetime | Money | Quantity | Measure


@dataclass(frozen=True, slots=True)
class Reason:
    code: str
    params: Mapping[str, ReasonParam] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not REASON_CODE_RE.fullmatch(self.code):
            raise ValueError(f"Invalid Reason code: {self.code!r}")
        if not isinstance(self.params, MappingProxyType):
            object.__setattr__(self, "params", MappingProxyType(dict(self.params)))
