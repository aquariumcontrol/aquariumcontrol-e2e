# aquariumcontrol-e2e

Cross-repository end-to-end (E2E) test harness for the AquariumControl ecosystem.

## Phase 1: Client-to-Database Closed Loop

Exercises the production Kotlin Multiplatform `:shared` networking, DTO,
authentication, and validation code (shared by `aquariumcontrol-android` and
`aquariumcontrol-ios`) on the JVM against the live PHP REST API
(`aquariumcontrol-api`) backed by a fresh MariaDB instance initialized from
`aquariumcontrol-database/aquarium.sql`.

```text
KMP :shared (JVM + Ktor CIO)
   ──HTTP/BasicAuth──▶ Apache/PHP (../aquariumcontrol-api)
   ──SQL─────────────▶ MariaDB (../aquariumcontrol-database/aquarium.sql)
```

### Quick Start

Prerequisites: sibling checkouts of `aquariumcontrol-database`,
`aquariumcontrol-api`, and `aquariumcontrol-android`, plus Docker and JDK 21.

```bash
cd aquariumcontrol-e2e
./scripts/run_phase1.sh
```

The script boots the isolated Docker Compose stack on `127.0.0.1:18080`,
resets the test database, runs `./gradlew :shared:e2eTest` in
`../aquariumcontrol-android`, copies the JUnit XML report to
`build/test-results/`, and tears down the containers on exit.

### Recording Results in `aquariumcontrol-doc`

```bash
cd ../aquariumcontrol-doc
.venv/bin/python scripts/record_test_results.py \
  --repo e2e \
  --junit ../aquariumcontrol-e2e/build/test-results \
  --runner "./scripts/run_phase1.sh"
make strict
```
