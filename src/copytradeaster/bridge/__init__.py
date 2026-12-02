"""Authenticated Signal Bridge receiver package (wire protocol, source, HTTP server)."""

from copytradeaster.bridge.protocol import (
    BRIDGE_SCHEMA_VERSION,
    MAX_EVENTS_PER_PAYLOAD,
    MAX_POSITIONS_PER_PAYLOAD,
    BridgeEventPayload,
    BridgeHeartbeatPayload,
    BridgeMasterStatePayload,
    BridgePositionPayload,
)
from copytradeaster.bridge.server import (
    DEFAULT_MAX_BODY_BYTES,
    HEALTH_PATH,
    HEARTBEAT_PATH,
    MASTER_STATE_PATH,
    SignalBridgeServer,
    create_bridge_app,
)
from copytradeaster.bridge.source import (
    BridgeApplyResult,
    BridgeHealthStatus,
    BridgeHeartbeatResult,
    BridgeSymbolAlias,
    SignalBridgeSource,
    parse_bridge_symbol_aliases,
)

__all__ = [
    "BRIDGE_SCHEMA_VERSION",
    "DEFAULT_MAX_BODY_BYTES",
    "HEALTH_PATH",
    "HEARTBEAT_PATH",
    "MASTER_STATE_PATH",
    "MAX_EVENTS_PER_PAYLOAD",
    "MAX_POSITIONS_PER_PAYLOAD",
    "BridgeApplyResult",
    "BridgeEventPayload",
    "BridgeHealthStatus",
    "BridgeHeartbeatPayload",
    "BridgeHeartbeatResult",
    "BridgeMasterStatePayload",
    "BridgePositionPayload",
    "BridgeSymbolAlias",
    "SignalBridgeServer",
    "SignalBridgeSource",
    "create_bridge_app",
    "parse_bridge_symbol_aliases",
]
