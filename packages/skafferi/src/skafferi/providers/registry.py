# SPDX-License-Identifier: Apache-2.0

"""Entry-point provider discovery and strict validation registry."""

from importlib.metadata import EntryPoint, entry_points
from typing import Final, Literal, Protocol, runtime_checkable

from skafferi.identity.ids import StoreKind, validate_store_key
from skafferi.providers.context import ProviderContext, ProviderHandle
from skafferi.providers.errors import ProviderApiMismatch, ProviderLoadError
from skafferi.providers.protocols import StoreDescriptor

ENTRY_POINT_GROUP: Final[str] = "skafferi.providers"
PROVIDER_API_VERSION: Final[int] = 1

ProviderKind = Literal["cart_store", "receipt_source", "enricher", "fixture"]


@runtime_checkable
class ProviderFactory(Protocol):
    api_version: int
    descriptor: StoreDescriptor

    def __call__(self, ctx: ProviderContext, /) -> ProviderHandle: ...


def _discover_entry_points() -> tuple[EntryPoint, ...]:
    return tuple(entry_points(group=ENTRY_POINT_GROUP))


def available() -> tuple[str, ...]:
    """Return sorted provider entry-point names without importing any provider code."""
    return tuple(sorted({ep.name for ep in _discover_entry_points()}))


def load(name: str, *, allow_fixture: bool = False) -> ProviderFactory:
    """Import and validate exactly one named provider entry point."""
    try:
        validate_store_key(name)
    except ValueError as exc:
        raise ProviderLoadError(f"Invalid provider store key {name!r}: {exc}") from exc

    matches = [ep for ep in _discover_entry_points() if ep.name == name]
    if not matches:
        raise ProviderLoadError(f"Provider {name!r} is not installed")

    if len(matches) > 1:
        dists = sorted(ep.dist.name if ep.dist is not None else ep.value for ep in matches)
        raise ProviderLoadError(
            f"Duplicate provider entry point {name!r} declared by: {', '.join(dists)}"
        )

    ep = matches[0]
    try:
        loaded: object = ep.load()
    except Exception as exc:
        raise ProviderLoadError(f"Failed to import provider {name!r}: {exc}") from exc

    found_version = getattr(loaded, "api_version", None)
    if not isinstance(found_version, int) or isinstance(found_version, bool):
        raise ProviderLoadError(f"Provider {name!r} missing integer api_version attribute")
    if found_version != PROVIDER_API_VERSION:
        raise ProviderApiMismatch(name, found_version, PROVIDER_API_VERSION)

    if not isinstance(loaded, ProviderFactory):
        raise ProviderLoadError(f"Provider {name!r} does not implement ProviderFactory protocol")

    descriptor = loaded.descriptor
    if not isinstance(descriptor, StoreDescriptor):
        raise ProviderLoadError(f"Provider {name!r} descriptor must be a StoreDescriptor instance")

    if descriptor.store_key != name:
        raise ProviderLoadError(
            f"Provider entry point {name!r} does not match descriptor.store_key "
            f"{descriptor.store_key!r}"
        )

    if descriptor.kind is StoreKind.FIXTURE and not allow_fixture:
        raise ProviderLoadError(
            f"Fixture provider {name!r} requires explicit opt-in (allow_fixture=True)"
        )

    return loaded
