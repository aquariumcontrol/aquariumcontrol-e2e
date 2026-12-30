#!/usr/bin/env python3

# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Uwe Martin
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.

"""Drive interactive ``/usr/local/bin/aquariumcontrol_database_setup.sh`` via pexpect."""

from __future__ import annotations

import argparse
import sys
import pexpect


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--web-user", default="demo")
    parser.add_argument("--web-pass", default="demo1234")
    args = parser.parse_args()

    child = pexpect.spawn(
        "/usr/local/bin/aquariumcontrol_database_setup.sh",
        encoding="utf-8",
        timeout=120,
    )
    child.logfile_read = sys.stdout

    # 1. Database credentials (root with empty password via local socket)
    child.expect(r"Database User \[root\]:")
    child.sendline("")
    child.expect(r"Database Password:")
    child.sendline("")
    child.expect(r"Connection successful\.")

    # 2. User setup
    child.expect(r"Do you wish to configure users\? \[y/n\]:")
    child.sendline("y")
    child.expect(r"Do you want to ERASE all existing user data\? \[y/n\]:")
    child.sendline("y")
    child.expect(r"Do you wish to add a new user\? \[y/n\]:")
    child.sendline("y")
    child.expect(r"Enter username \(a-z and 0-9 only\):")
    child.sendline(args.web_user)
    child.expect(rf"Enter password for {args.web_user}:")
    child.sendline(args.web_pass)
    child.expect(r"Do you wish to add a new user\? \[y/n\]:")
    child.sendline("n")

    # 3. Balling dosing pumps 1..3 (skip pump 4)
    child.expect(r"Do you wish to configure Balling Dosing pumps\? \[y/n\]:")
    child.sendline("y")
    child.expect(r"Do you want to ERASE all existing dosing configuration\? \[y/n\]:")
    child.sendline("y")

    pumps = [
        (1, "KH", "5", "4"),
        (2, "Mg", "3", "2"),
        (3, "Ca", "6", "5"),
    ]
    for pid, label, speed, vol in pumps:
        child.expect(rf"Do you want to configure Pump {pid}\? \[y/n\]:")
        child.sendline("y")
        child.expect(r"Enter Label \(max 10 chars\):")
        child.sendline(label)
        child.expect(r"Enter Dosing Speed \(ml/sec\):")
        child.sendline(speed)
        child.expect(r"Enter Dosing Volume \(ml\):")
        child.sendline(vol)

    child.expect(r"Do you want to configure Pump 4\? \[y/n\]:")
    child.sendline("n")

    # 4. Heating set values
    child.expect(r"Do you wish to configure Heating Set Values\? \[y/n\]:")
    child.sendline("y")
    idx = child.expect([
        r"Existing heating data found\. Erase it\? \[y/n\]:",
        r"Enter Heating Switch ON Temp",
    ])
    if idx == 0:
        child.sendline("y")
        child.expect(r"Enter Heating Switch ON Temp")
    child.sendline("24.0")
    child.expect(r"Enter Heating Switch OFF Temp")
    child.sendline("25.5")

    # 5. Ventilation set values
    child.expect(r"Do you wish to configure Ventilation Set Values\? \[y/n\]:")
    child.sendline("y")
    idx = child.expect([
        r"Existing ventilation data found\. Erase it\? \[y/n\]:",
        r"Enter Ventilation Switch ON Temp",
    ])
    if idx == 0:
        child.sendline("y")
        child.expect(r"Enter Ventilation Switch ON Temp")
    child.sendline("27.0")
    child.expect(r"Enter Ventilation Switch OFF Temp")
    child.sendline("26.0")

    # 6. Default actuator schedule
    child.expect(r"Do you wish to setup the default actuator schedule\? \[y/n\]:")
    child.sendline("y")
    idx = child.expect([
        r"Existing schedule data found\. Erase it\? \[y/n\]:",
        r"Database setup complete\.",
    ])
    if idx == 0:
        child.sendline("y")
        child.expect(r"Database setup complete\.")
    child.expect(pexpect.EOF)
    child.close()

    if child.exitstatus != 0:
        print(f"ERROR: aquariumcontrol_database_setup.sh exited with {child.exitstatus}", file=sys.stderr)
        return child.exitstatus or 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
