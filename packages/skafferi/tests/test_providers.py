# SPDX-License-Identifier: Apache-2.0

"""Tests for skafferi.providers protocols, FQDN validation, and entry-point registry."""

from importlib.metadata import EntryPoint
from types import SimpleNamespace

import pytest

from skafferi.identity.ids import StoreKey, StoreKind
from skafferi.providers import (
    ENTRY_POINT_GROUP,
    PROVIDER_API_VERSION,
    ProviderApiMismatch,
    ProviderCapability,
    ProviderContext,
    ProviderHandle,
    ProviderLoadError,
    StoreDescriptor,
    available,
    load,
    validate_fqdn_host,
)
from skafferi.providers import registry as provider_registry


class _FakeEntryPoint:
    def __init__(
        self,
        name: str,
        target: object,
        *,
        dist_name: str = "fake-pkg",
        load_log: list[str] | None = None,
    ) -> None:
        self.name = name
        self.value = f"{dist_name}:provider"
        self.group = ENTRY_POINT_GROUP
        self.dist = SimpleNamespace(name=dist_name)
        self._target = target
        self._load_log = load_log

    def load(self) -> object:
        if self._load_log is not None:
            self._load_log.append(self.name)
        return self._target


def _make_descriptor(
    store_key: str = "demo_store",
    kind: StoreKind = StoreKind.CART_STORE,
) -> StoreDescriptor:
    return StoreDescriptor(
        store_key=StoreKey(store_key),
        kind=kind,
        display_name="Demo Store",
        currency="NOK",
        country_code="NO",
        locale="nb",
        capabilities=frozenset({ProviderCapability.CATALOG}),
        image_hosts=frozenset({"images.example.invalid"}),
        link_hosts=frozenset({"store.example.invalid"}),
        cart_url="https://store.example.invalid/cart/",
    )


class _DummyFactory:
    def __init__(self, *, api_version: int, descriptor: StoreDescriptor) -> None:
        self.api_version = api_version
        self.descriptor = descriptor

    def __call__(self, ctx: ProviderContext, /) -> ProviderHandle:
        raise NotImplementedError


@pytest.mark.parametrize(
    "valid_host",
    [
        "oda.com",
        "images.oda.com",
        "a-1.b-2.example.invalid",
    ],
)
def test_validate_fqdn_host_accepts_valid(valid_host: str) -> None:
    assert validate_fqdn_host(valid_host) == valid_host


@pytest.mark.parametrize(
    "invalid_host",
    [
        "",
        "localhost",
        "sub.localhost",
        "*.oda.com",
        "127.0.0.1",
        "10.0.0.1",
        "93.184.216.34",
        "::1",
        "[::1]",
        "Oda.com",
        "https://oda.com",
        "oda.com:443",
        "oda.com/path",
        "-bad.example.invalid",
        "bad-.example.invalid",
    ],
)
def test_validate_fqdn_host_rejects_invalid(invalid_host: str) -> None:
    with pytest.raises(
        ValueError,
        match=r"Invalid FQDN|normalized lowercase FQDN|localhost|IP address",
    ):
        validate_fqdn_host(invalid_host)


def test_store_descriptor_cart_url_validation() -> None:
    with pytest.raises(ValueError, match="https"):
        StoreDescriptor(
            store_key=StoreKey("demo_store"),
            kind=StoreKind.CART_STORE,
            display_name="Demo",
            currency="NOK",
            country_code="NO",
            locale="nb",
            capabilities=frozenset({ProviderCapability.CART}),
            image_hosts=frozenset(),
            link_hosts=frozenset({"store.example.invalid"}),
            cart_url="http://store.example.invalid/cart/",
        )

    with pytest.raises(ValueError, match="link_hosts"):
        StoreDescriptor(
            store_key=StoreKey("demo_store"),
            kind=StoreKind.CART_STORE,
            display_name="Demo",
            currency="NOK",
            country_code="NO",
            locale="nb",
            capabilities=frozenset({ProviderCapability.CART}),
            image_hosts=frozenset(),
            link_hosts=frozenset({"store.example.invalid"}),
            cart_url="https://other.example.invalid/cart/",
        )


def test_available_lists_names_without_importing(monkeypatch: pytest.MonkeyPatch) -> None:
    load_log: list[str] = []
    eps = [
        _FakeEntryPoint("kassal", object(), load_log=load_log),
        _FakeEntryPoint("oda", object(), load_log=load_log),
    ]
    monkeypatch.setattr(provider_registry, "_discover_entry_points", lambda: tuple(eps))

    names = available()
    assert names == ("kassal", "oda")
    assert load_log == []


def test_load_only_imports_requested_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    load_log: list[str] = []
    alpha = _DummyFactory(api_version=PROVIDER_API_VERSION, descriptor=_make_descriptor("alpha"))
    beta = _DummyFactory(api_version=PROVIDER_API_VERSION, descriptor=_make_descriptor("beta"))
    eps = [
        _FakeEntryPoint("alpha", alpha, load_log=load_log),
        _FakeEntryPoint("beta", beta, load_log=load_log),
    ]
    monkeypatch.setattr(provider_registry, "_discover_entry_points", lambda: tuple(eps))

    factory = load("beta")
    assert factory is beta
    assert load_log == ["beta"]


def test_load_rejects_api_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    bad = _DummyFactory(api_version=99, descriptor=_make_descriptor("alpha"))
    eps = [_FakeEntryPoint("alpha", bad)]
    monkeypatch.setattr(provider_registry, "_discover_entry_points", lambda: tuple(eps))

    with pytest.raises(ProviderApiMismatch) as exc_info:
        load("alpha")
    assert exc_info.value.found == 99
    assert exc_info.value.expected == PROVIDER_API_VERSION


def test_load_rejects_duplicate_entry_points(monkeypatch: pytest.MonkeyPatch) -> None:
    fac = _DummyFactory(api_version=PROVIDER_API_VERSION, descriptor=_make_descriptor("alpha"))
    eps = [
        _FakeEntryPoint("alpha", fac, dist_name="dist-one"),
        _FakeEntryPoint("alpha", fac, dist_name="dist-two"),
    ]
    monkeypatch.setattr(provider_registry, "_discover_entry_points", lambda: tuple(eps))

    with pytest.raises(ProviderLoadError, match=r"dist-one.*dist-two"):
        load("alpha")


def test_load_rejects_mismatched_store_key_and_reserved_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fac = _DummyFactory(api_version=PROVIDER_API_VERSION, descriptor=_make_descriptor("other"))
    eps = [_FakeEntryPoint("alpha", fac)]
    monkeypatch.setattr(provider_registry, "_discover_entry_points", lambda: tuple(eps))

    with pytest.raises(ProviderLoadError, match="store_key"):
        load("alpha")

    with pytest.raises(ProviderLoadError, match="Invalid provider store key"):
        load("own")


def test_load_requires_explicit_opt_in_for_fixture(monkeypatch: pytest.MonkeyPatch) -> None:
    fixture_desc = StoreDescriptor(
        store_key=StoreKey("fixture"),
        kind=StoreKind.FIXTURE,
        display_name="Fixture Store",
        currency="NOK",
        country_code="NO",
        locale="nb",
        capabilities=frozenset({ProviderCapability.CATALOG}),
        image_hosts=frozenset(),
        link_hosts=frozenset(),
        cart_url=None,
    )
    fac = _DummyFactory(api_version=PROVIDER_API_VERSION, descriptor=fixture_desc)
    eps = [_FakeEntryPoint("fixture", fac)]
    monkeypatch.setattr(provider_registry, "_discover_entry_points", lambda: tuple(eps))

    with pytest.raises(ProviderLoadError, match="allow_fixture"):
        load("fixture")

    loaded = load("fixture", allow_fixture=True)
    assert loaded is fac


def test_workspace_entry_points_discovered() -> None:
    names = available()
    assert "oda" in names
    assert "kassal" in names
    assert isinstance(EntryPoint, type)


def test_store_descriptor_and_provider_handle_validation() -> None:
    with pytest.raises(ValueError, match="currency"):
        StoreDescriptor(
            store_key=StoreKey("demo_store"),
            kind=StoreKind.CART_STORE,
            display_name="Demo",
            currency="nok",
            country_code="NO",
            locale="nb",
            capabilities=frozenset(),
            image_hosts=frozenset(),
            link_hosts=frozenset(),
            cart_url=None,
        )
    with pytest.raises(ValueError, match="country_code"):
        StoreDescriptor(
            store_key=StoreKey("demo_store"),
            kind=StoreKind.CART_STORE,
            display_name="Demo",
            currency="NOK",
            country_code="NOR",
            locale="nb",
            capabilities=frozenset(),
            image_hosts=frozenset(),
            link_hosts=frozenset(),
            cart_url=None,
        )
    with pytest.raises(ValueError, match="Invalid regex"):
        StoreDescriptor(
            store_key=StoreKey("demo_store"),
            kind=StoreKind.CART_STORE,
            display_name="Demo",
            currency="NOK",
            country_code="NO",
            locale="nb",
            capabilities=frozenset(),
            image_hosts=frozenset(),
            link_hosts=frozenset(),
            cart_url=None,
            forbidden_paths=("[unclosed",),
        )

    desc = _make_descriptor("demo_store")
    with pytest.raises(ValueError, match="catalog"):
        ProviderHandle(
            descriptor=desc,
            category_mapper=object(),  # type: ignore[arg-type]
            pack_units={},
            image_hosts=desc.image_hosts,
            link_hosts=desc.link_hosts,
        )
    with pytest.raises(TypeError, match="Catalog"):
        ProviderHandle(
            descriptor=desc,
            category_mapper=object(),  # type: ignore[arg-type]
            pack_units={},
            image_hosts=desc.image_hosts,
            link_hosts=desc.link_hosts,
            catalog=object(),  # type: ignore[arg-type]
        )
