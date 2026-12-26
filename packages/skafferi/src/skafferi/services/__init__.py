# SPDX-License-Identifier: Apache-2.0

"""Unified application service layer shared by CLI, MCP, and scheduler runtime."""

from skafferi.services.cart import CartService, ProviderCartGateway
from skafferi.services.container import ServiceContainer, build_services
from skafferi.services.guards import ServiceError, ServiceGuards, TurnLock
from skafferi.services.ingestion import (
    EnrichmentBatchSummary,
    attach_durable_transport_guards,
    ingest_receipt_bundle_file,
    ingest_receipt_detail,
    make_capability_probe_gate,
    run_enrichment_batch,
)
from skafferi.services.inventory import InventoryService
from skafferi.services.meals import MealsService
from skafferi.services.notify_gate import (
    GateOutcome,
    NotifyGate,
    make_notify_tag,
    render_client_thread_link,
    validate_provider_link,
)
from skafferi.services.presence import CalendarSyncSummary, PresenceService
from skafferi.services.retro import RetroService

__all__ = [
    "CalendarSyncSummary",
    "CartService",
    "EnrichmentBatchSummary",
    "GateOutcome",
    "InventoryService",
    "MealsService",
    "NotifyGate",
    "PresenceService",
    "ProviderCartGateway",
    "RetroService",
    "ServiceContainer",
    "ServiceError",
    "ServiceGuards",
    "TurnLock",
    "attach_durable_transport_guards",
    "build_services",
    "ingest_receipt_bundle_file",
    "ingest_receipt_detail",
    "make_capability_probe_gate",
    "make_notify_tag",
    "render_client_thread_link",
    "run_enrichment_batch",
    "validate_provider_link",
]
