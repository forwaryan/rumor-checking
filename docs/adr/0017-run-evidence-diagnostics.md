# 0017 — Run-scoped evidence diagnostics

- Status: Proposed
- Date: 2026-12-14
- Owners: project maintainers

## Context

A report can omit a source both when a completion tries to cite an index-only entry and when it never refers to the entry. Restoring a completed run skips live events. Detailed events can contain private inputs.

## Decision

Keep the server-issued `run_id` private. Add a bounded, optional observation to the existing `complete` event. A read-only child of the run endpoint projects that event and existing reservation counters through [a typed allowlist](../../contracts/analysis_run_diagnostics.schema.json). Use only the current worker's observations. Join to report positions before storage and discard transient keys. Keep report, cache and replay inputs unchanged.

Use the fields shared by the search result and its report projection to distinguish hits at the same URL. Snapshot IDs can be absent on retrieval hits. If several observed candidates or report positions share the projection, return unknown per-hit states and null lookup counts. Preserve the aggregate counters. Fetch observations cover the Agent tool only. Supplemental links can be read separately.

## Consequences

No new identifier, database migration, telemetry export, model call or event cursor. The same gateway permissions and retention apply. Missing observations stay unknown. A resumed worker cannot reconstruct earlier attempts. A diagnostic failure must leave the run outcome intact.

## Alternatives considered

Exposing full progress events would also return sensitive details. Optional span files have separate availability and retention. A second journal would need separate ownership and cleanup.

## Revisit when

Revisit if per-claim or pre-resume attribution is needed, or before supporting external sharing. An external support reference needs an authorization design independent of the private report link.
