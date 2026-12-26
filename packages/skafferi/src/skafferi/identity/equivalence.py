# SPDX-License-Identifier: Apache-2.0

"""Conservative item equivalence evidence and isolated similarity methods."""

from enum import StrEnum

from skafferi.identity.gtin import Gtin
from skafferi.identity.quantity import Dimension


class EquivalenceEvidence(StrEnum):
    GTIN = "gtin"
    LINEAGE = "lineage"
    HUMAN = "human"


class SimilarityMethod(StrEnum):
    CONCEPT = "concept"
    KIND_TOKENS = "kind_tokens"
    PROVIDER_ALT = "provider_alt"
    NAME_OVERLAP = "name_overlap"


def can_link_by_gtin(
    gtin_a: Gtin | None,
    gtin_b: Gtin | None,
    dim_a: Dimension | None = None,
    dim_b: Dimension | None = None,
) -> bool:
    """True iff two SKUs share a non-restricted GTIN-14 and compatible Quantity dimension."""
    if gtin_a is None or gtin_b is None:
        return False
    if gtin_a.is_restricted_circulation or gtin_b.is_restricted_circulation:
        return False
    if gtin_a.gtin14 != gtin_b.gtin14:
        return False
    return not (dim_a is not None and dim_b is not None and dim_a is not dim_b)
