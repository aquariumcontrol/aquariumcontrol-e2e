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

## Virtualized Raspberry Pi 4B Deployment Test (Stage 1)

Boots a real local **Raspberry Pi OS (64-bit Trixie)** image inside
`qemu-system-aarch64 -M raspi4b` on macOS or Linux, runs an **Ansible**
deployment playbook (`vm/ansible/deploy_stage1.yml`) to configure the OS and
install a user-provided ARM64 `.deb` package, runs both interactive database
setup scripts via `pexpect`, and verifies the deployed system and live Apache
webserver/REST API from the host (without starting `aquarium_control.service`
yet — Stage 2 will add external hardware mocks and run the controller).

### Prerequisites (Local Only — Gitignored)

1. **Host tools:**
   - macOS: `brew install qemu xz`
   - Debian/Ubuntu: `sudo apt install qemu-system-arm qemu-utils xz-utils openssh-client python3-venv`
2. **Raspberry Pi OS Trixie ARM64 image:** place your local `.img` or `.img.xz`
   file inside `aquariumcontrol-e2e/images/` (e.g.
   `images/2026-12-07-raspios-trixie-arm64.img.xz`). The original file is never
   modified; a cached base copy + per-run `qcow2` overlay are created under
   `build/vm/`.
3. **AquariumControl ARM64 Debian package:** place your built `.deb` inside
   `aquariumcontrol-e2e/packages/` (e.g.
   `packages/aquarium-control_1.0.1_arm64.deb`). You can also override either
   path with `--image` / `--deb` or `RPI_IMAGE_PATH` / `RPI_DEB_PATH`.

### Running Stage 1

```bash
cd aquariumcontrol-e2e

# Automated deployment verification (boots VM, deploys via Ansible, runs pytest, shuts down)
./scripts/run_rpi_stage1.sh

# Keep the virtual Raspberry Pi running afterwards to explore the webserver at http://localhost:18082/
./scripts/run_rpi_stage1.sh --keep-alive

# Expose webserver on your LAN (e.g. to connect Android/iOS apps during --keep-alive)
./scripts/run_rpi_stage1.sh --bind-host 0.0.0.0 --keep-alive
```

While running (or during `--keep-alive`), the Dynamic Webpage is reachable at
`http://localhost:18082/` (test credentials: `demo` / `demo1234`), and JUnit XML
results are written to `build/test-results/TEST-rpi-stage1-deployment.xml`.

## Virtualized Raspberry Pi 4B Closed-Loop Hardware Test (Stage 2)

Builds on Stage 1 by deploying `aquarium_hw_mock.service` (`vm/hw_mock/aquarium_hw_mockd.py`)
and compiling the lightweight `LD_PRELOAD` interposer (`vm/hw_mock/libaquarium_hw_mock.c`)
natively on the virtual Raspberry Pi 4B so the **unmodified production ARM64
`aquarium_control` binary** runs in hardware mode (`use_simulator = false`)
against controllable virtual peripherals:

- **I2C (Atlas Scientific OEM)** — water temperature (`0x66`), pH (`0x63`),
  and conductivity (`0x64`) via shared-memory `/run/aquarium-hw-mock/i2c_state.bin`
- **1-Wire (DS18B20)** — water and ambient temperature sysfs `w1_slave` files
  under `/run/aquarium-hw-mock/w1/`
- **GPIO 20 (Tank Level Switch)** — memory-mapped BCM2711 `GPLEV0` register via
  `/run/aquarium-hw-mock/gpiomem.bin` (`reverse_gpio_logic = true`)
- **Controllino Mega Serial (`/dev/ttyACM0`)** — PTY implementing the exact
  8-byte XOR-checksummed protocol (`S`, `U`, `P`, `G`, `H`, `C`, `E`)
- **DHT22** — disabled (unsupported in the virtualized test environment)

### Running Stage 2

```bash
cd aquariumcontrol-e2e

# Automated Stage 1 + Stage 2 closed-loop hardware test
./scripts/run_rpi_stage2.sh

# Keep the virtual Raspberry Pi running with live control daemon + HW mock HTTP API
./scripts/run_rpi_stage2.sh --keep-alive
```

During `--keep-alive`, you can inspect live Controllino relay states and inject
sensor values from the host on port `19100` while watching the Dynamic Webpage
at `http://localhost:18082/` react in real time:

```bash
# Inspect all virtual hardware states & Controllino relays
curl http://localhost:19100/state

# Drop water temperature to 22.0 °C (triggers Heater relay on Controllino)
curl -X POST http://localhost:19100/i2c \
  -H 'Content-Type: application/json' -d '{"water_temp": 22.0}'

# Raise water temperature to 28.5 °C (triggers Ventilation relay on Controllino)
curl -X POST http://localhost:19100/i2c \
  -H 'Content-Type: application/json' -d '{"water_temp": 28.5}'

# Pull GPIO 20 tank level switch LOW (triggers Refill pump relay on Controllino)
curl -X POST http://localhost:19100/gpio/tank_level \
  -H 'Content-Type: application/json' -d '{"high": false}'
```
