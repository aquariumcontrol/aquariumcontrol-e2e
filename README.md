# aquariumcontrol-e2e

Cross-repository end-to-end (E2E) test harness for the AquariumControl ecosystem.

## Phase 1: Client-to-Database Closed Loop

Exercises the production Kotlin Multiplatform `:shared` networking, DTO,
authentication, and validation code (shared by `aquariumcontrol-android` and
`aquariumcontrol-ios`) on the JVM against the live PHP REST API
(`aquariumcontrol-api`) backed by a fresh MariaDB instance initialized from
`aquariumcontrol-database/aquarium.sql`.

```text
KMP :shared (:e2eTest, JVM + Ktor CIO)
   ──HTTP/BasicAuth──▶ Apache/PHP (../aquariumcontrol-api) + static RAM-disk fixture
   ──SQL─────────────▶ MariaDB 11 (../aquariumcontrol-database/aquarium.sql)
```

## Phase 2: Full Closed Loop with Rust Core & Physics Simulator

Extends the Docker Compose stack with a live Linux `core` container running
`aquarium_control` (simulator mode) and `aquarium_test_server` (TCP 35000
physics & Controllino emulator), sharing both the Linux POSIX message queue
namespace (`ipc: shareable` / `ipc: "service:core"`, `/dev/mqueue/aquarium_control.6UXp`),
the live `/var/local/aquarium-ctrl` telemetry volume, and the compiled
`aquarium_client` binary with the Apache/PHP container.

```text
KMP :shared (:e2ePhase2Test, JVM + Ktor CIO)
   ──HTTP/BasicAuth──▶ Apache/PHP + real aquarium_client (../aquariumcontrol-api)
                          ├── POSIX MQ (/dev/mqueue/aquarium_control.6UXp)
                          ├── Shared RAM-disk (/var/local/aquarium-ctrl)
                          └── SQL (mysqli) ──▶ MariaDB 11 (aquarium.sql)
                                                  ▲
   aquarium_test_server (TCP 35000) ◀──TCP──▶ aquarium_control (simulator mode)
```

### Quick Start

Prerequisites: sibling checkouts of `aquariumcontrol-core`,
`aquariumcontrol-database`, `aquariumcontrol-api`, and
`aquariumcontrol-android`, plus Docker (Compose v2) and JDK 21.

```bash
cd aquariumcontrol-e2e

# Phase 1 only (~25s, no Rust build required)
./scripts/run_phase1.sh

# Phase 2 only (full closed-loop with Rust core + simulator + POSIX MQ)
./scripts/run_phase2.sh

# Combined Phase 1 + Phase 2 (writes both JUnit XML reports to build/test-results/)
./scripts/run_all.sh
```

### Recording Results in `aquariumcontrol-doc`

```bash
cd ../aquariumcontrol-doc
.venv/bin/python scripts/record_test_results.py \
  --repo e2e \
  --junit ../aquariumcontrol-e2e/build/test-results \
  --environment "Docker MariaDB 11 + php:8.2-apache + aquarium_control/simulator + KMP JVM" \
  --runner "./scripts/run_all.sh"
make strict
```
