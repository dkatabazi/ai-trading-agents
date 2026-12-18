# Plugin architecture foundation

This document describes the initial plugin contracts. The platform remains a
read-only market-intelligence and simulation application. Twelve Data and all
future market-data adapters supply data only; the initial execution contract is
simulation-only.

## Plugin manifest

`src/market_intelligence/plugins.py` defines the versioned Pydantic
`PluginManifest`. Manifests identify a plugin and declare its category, semantic
version, plugin API version, compatible core minor version, capabilities,
required inputs, outputs, permissions, dependencies, publisher, and isolation
boundary. Agent output is parsed into `AgentAssessmentOutput` and then
`SpecialistFinding` before it can be considered by team deliberation.

Agent permissions are limited to reading market/features and submitting an
assessment. Risk-policy modification and execution permissions are not valid
agent permissions. Enabling a plugin validates API/core compatibility and
requires each declared dependency to be enabled. Registry registration,
activation, deactivation, and removal produce `PluginAuditEvent` records. A
host may supply an audit sink; durable audit storage is a later integration.

`AgentPluginRegistry` does not import Python modules, install packages, or load
uploaded code. First-party trusted adapters can run in-process. Third-party
manifests require the host-owned `IsolatedAgentAdapter`; its transport must
communicate with a separately sandboxed process. The current repository does
not launch or manage that process, so third-party execution is not enabled by
default.

Each enabled agent call has a timeout and isolated output/error handling. A
failed call yields an `unavailable` result with a non-sensitive error code and
marks plugin health unhealthy; other plugin calls still complete. Logs contain
plugin identity and error class only, not plugin exception text. Callers must
make unavailable findings visible and must not turn them into votes.

## Connectivity interfaces

Market data continues to use the existing read-only `MarketDataProvider`
protocol in `providers.py`, with candle validation performed by
`MarketDataService`. Account information has a separate read-only
`AccountInformationProvider` contract. The execution boundary is a separate
`SimulatedExecutionProvider` with only `submit_simulated_order`; it has no
live-order method. Connector manifests are validated against category-specific
permissions by `validate_connector_manifest`.

Future MetaTrader 4/5, OANDA, Interactive Brokers, or other adapters should
implement these contracts behind dedicated adapters. Data and account
connectivity must not imply execution permission. A future live-execution
subsystem requires a separate authorization and audit design and is outside
this foundation. No such adapter, order API, or broker connection is included.

## Current limits and extension path

The registry is an in-memory foundation and is not yet wired to API or UI
administration. It accepts adapter instances supplied by trusted application
configuration; it is not a plugin marketplace. The current market-data
provider remains selected by application configuration. To add a first-party
agent, implement `AgentPlugin`, declare its manifest, register it explicitly,
and include contract tests for compatibility, permissions, input requirements,
timeouts, errors, and malformed output. Third-party implementations must be
hosted out of process and may only communicate through the isolated transport.
