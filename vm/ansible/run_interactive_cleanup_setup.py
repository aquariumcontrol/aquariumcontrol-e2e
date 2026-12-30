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

"""Drive interactive ``/usr/local/bin/aquariumcontrol_database_cleanup_setup.sh`` via pexpect."""

from __future__ import annotations

import argparse
import sys
import pexpect


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db-name", default="aquarium")
    args = parser.parse_args()

    child = pexpect.spawn(
        "/usr/local/bin/aquariumcontrol_database_cleanup_setup.sh",
        encoding="utf-8",
        timeout=120,
    )
    child.logfile_read = sys.stdout

    child.expect(r"Database Name \[.*\]:")
    child.sendline(args.db_name)
    child.expect(r"Database User \[root\]:")
    child.sendline("")
    child.expect(r"Database Password:")
    child.sendline("")
    child.expect(r"Success: MariaDB events have been created\.")
    child.expect(pexpect.EOF)
    child.close()

    if child.exitstatus != 0:
        print(
            f"ERROR: aquariumcontrol_database_cleanup_setup.sh exited with {child.exitstatus}",
            file=sys.stderr,
        )
        return child.exitstatus or 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
