# Lambda Provisioned Concurrency on Alias: Deployment & Rollback Behavior

**Date:** 2026-03-16
**Region:** ap-northeast-2

---

## Overview

This document summarizes the observed behavior of AWS Lambda's Provisioned Concurrency (PC) when it is attached to an alias, specifically during version deployments and rollbacks. Two scenarios were tested: a healthy deployment (new version initializes normally) and a stuck deployment (new version's init phase hangs indefinitely).

---

## How It Works: The Alias + PC Model

When PC is configured on an alias rather than a fixed version, Lambda automatically re-initializes PC whenever the alias is pointed to a new version. No additional `put-provisioned-concurrency-config` call is needed — the PC configuration follows the alias.

---

## Scenario 1: Normal Deployment (Healthy New Version)

### What happens

When the alias is updated to point to a new version whose init completes normally, Lambda manages traffic in four distinct phases:

| Phase | PC Status | RoutingConfig | Traffic |
|-------|-----------|---------------|---------|
| Immediately after alias update | IN_PROGRESS | `{"old_ver": 1.0}` | 100% → old version |
| Init still in progress | IN_PROGRESS | `{"old_ver": 1.0}` | 100% → old version |
| New version PC allocated, cutting over | IN_PROGRESS | `{"old_ver": 0.0}` | Shifting to new version |
| New version PC fully ready | READY | `null` | 100% → new version |

The entire transition completed in approximately **20 seconds** in testing.

### Key observations

- **Zero downtime.** The old version continues serving 100% of traffic until the new version's PC is fully ready.
- **`RoutingConfig` is managed automatically by Lambda.** The operator never writes to it directly; it reflects the internal state of the ongoing cutover.
- **`{"old_ver": 0.0}` is a meaningful intermediate signal.** It appears only when the new version's PC has successfully allocated the requested concurrency and Lambda is in the process of completing the traffic shift. Its absence during a prolonged IN_PROGRESS state is an indicator that init has not progressed at all.

---

## Scenario 2: Stuck Deployment (Init Hangs Indefinitely)

This scenario simulates a version whose init phase blocks for the entire function timeout (900 seconds) — modeling a deadlock, unresponsive dependency, or similar pathology. The PC status never transitions out of `IN_PROGRESS`.

### What happens

| Phase | PC Status | Allocated | RoutingConfig | Traffic |
|-------|-----------|-----------|---------------|---------|
| After alias update to bad version | IN_PROGRESS | 0 | `{"old_ver": 1.0}` | 100% → old version |
| Minutes later (still stuck) | IN_PROGRESS | 0 | `{"old_ver": 1.0}` | 100% → old version |
| … indefinitely | IN_PROGRESS | 0 | `{"old_ver": 1.0}` | 100% → old version |

### Key observations

- **Function availability is unaffected.** Because Lambda keeps `{"old_ver": 1.0}` in the RoutingConfig, all invocations continue to land on the old, healthy version. No cold starts, no errors.
- **PC never allocates.** `AllocatedProvisionedConcurrentExecutions` stays at 0. The `{"old_ver": 0.0}` intermediate phase never appears, which distinguishes this from a slow-but-progressing init.
- **The system is in a degraded-but-stable state.** Traffic is safe, but the deployment is stalled. The operator must act.

---

## Rollback

### Procedure

Rolling back means updating the alias back to the previous healthy version. Because Lambda automatically placed the old version in `AdditionalVersionWeights` when the bad deployment started, the old version identifier is now present in both the main `FunctionVersion` field (as the target) and in `RoutingConfig`. This causes a conflict: attempting to set a version as the main version while it already exists in `RoutingConfig` results in an `InvalidParameterValueException`.

The correct rollback call must **simultaneously** set the target version and clear `RoutingConfig`. Failing to do so results in an error.

### What happens after rollback

| Timing | PC Status | RoutingConfig | Traffic |
|--------|-----------|---------------|---------|
| Rollback command completes | READY | `null` | 100% → old version |

- **PC is immediately READY.** Lambda detects that the target version's PC containers are still alive and healthy — it reuses them directly rather than reinitializing. Recovery is near-instantaneous (observed: ready on the first poll after the rollback command).
- **No cold starts.** Invocations resume hitting pre-warmed PC containers.
- **RoutingConfig clears immediately.** There is no gradual transition; the rollback is atomic from a traffic perspective.

---

## RoutingConfig as a Deployment Health Signal

| RoutingConfig State | Meaning |
|---------------------|---------|
| `null` | Stable: no deployment in progress (or pre-deployment) |
| `{"old_ver": 1.0}` | Deployment in progress; old version serving all traffic |
| `{"old_ver": 0.0}` | Deployment succeeding; new version PC ready, traffic shifting |
| `{"old_ver": 1.0}` for a prolonged period with `Allocated = 0` | Deployment stuck; new version init is not progressing — consider rollback |

---

## Summary

- Attaching PC to an alias gives Lambda enough information to provide **zero-downtime deployments and rollbacks** automatically.
- During any deployment, the old version remains live until the new version's PC is confirmed ready — the operator's function is never exposed to a partially-initialized version.
- A stuck init is operationally safe in the short term (traffic is unaffected) but requires manual intervention to resolve, since PC will never transition to READY on its own.
- Rollback is fast and safe, but **must explicitly clear `RoutingConfig`** to avoid a conflict error — and once executed, recovery is nearly immediate thanks to container reuse.
