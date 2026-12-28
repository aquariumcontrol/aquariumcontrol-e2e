-- SPDX-License-Identifier: MIT
-- Copyright (c) 2026 Uwe Martin
--
-- Permission is hereby granted, free of charge, to any person obtaining a copy
-- of this software and associated documentation files (the "Software"), to deal
-- in the Software without restriction, including without limitation the rights
-- to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
-- copies of the Software, and to permit persons to whom the Software is
-- furnished to do so, subject to the following conditions:
--
-- The above copyright notice and this permission notice shall be included in all
-- copies or substantial portions of the Software.
--
-- THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
-- IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
-- FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
-- AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
-- LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
-- OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
-- SOFTWARE.

-- Deterministic initial state for Phase 2 closed-loop E2E tests.
-- Runs automatically after 01_aquarium.sql during MariaDB initialization.
-- Uses password_hash('password123', PASSWORD_DEFAULT) bcrypt hash for 'admin'.

INSERT INTO users (name, password)
VALUES ('admin', '$2y$10$S5o5abZLCeqKmX.VCuq/O.CZVN0iIx3y9mpYkyeLnc/Kl/.YsNvhG');

-- Default disjoint thermal setpoints (simulated water starts at 25.0 C):
-- Heating ON below 24.0 / OFF above 25.5; Ventilation OFF below 26.0 / ON above 27.0.
INSERT INTO heating_set_vals (heating_switch_off_temp, heating_switch_on_temp)
VALUES (25.5, 24.0);

INSERT INTO ventilation_set_vals (ventilation_switch_off_temp, ventilation_switch_on_temp)
VALUES (26.0, 27.0);

INSERT INTO balling_set_vals (pump_id, dosing_speed, dosing_volume, label)
VALUES (1, 0.5, 0.6, 'Ca'),
       (2, 0.5, 0.5, 'Mg');

-- Seed recent balling_log timestamps so scheduled dosing countdowns stay ~1h away
-- while manual execute_balling_profile commands trigger immediately.
INSERT INTO balling_log (timestamp, pump_id, dosing_volume, aborted)
VALUES (NOW(), 1, 0.6, 0),
       (NOW(), 2, 0.5, 0);

-- All actuator schedule limitations initially inactive (is_active = 0) so
-- closed-loop tests are deterministic regardless of wall-clock UTC time.
INSERT INTO schedule (schedule_type, start_time, stop_time, is_active)
VALUES ('balling', '08:00:00', '20:00:00', 0),
       ('refill', '09:00:00', '19:00:00', 0),
       ('ventilation', '10:00:00', '18:00:00', 0),
       ('heating', '11:15:00', '17:44:00', 0);

INSERT INTO heating_stats (
    date, energy, ambient_temp_average, ambient_temp_counter,
    water_temp_average, water_temp_counter, heating_control_runtime
) VALUES ('2025-11-25', 1.1, 22.0, 64000, 25.5, 65000, 72000);

-- Seed one baseline feed profile (feed_schedule is intentionally left empty so
-- no stale past schedule auto-triggers on startup).
INSERT INTO feed_profiles (
    profile_id, profile_name,
    pause_01_duration, pause_01_skimmer, pause_01_main_pump1, pause_01_main_pump2, pause_01_aux_pump1, pause_01_aux_pump2,
    feed_01_duration,  feed_01_skimmer,  feed_01_main_pump1,  feed_01_main_pump2,  feed_01_aux_pump1,  feed_01_aux_pump2
) VALUES (
    1, 'e2e_baseline',
    1, 0, 0, 0, 0, 0,
    1, 0, 1, 1, 0, 0
);
