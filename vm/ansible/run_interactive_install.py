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

"""Drive ``apt-get install -y <deb>`` on the guest and answer DEBIAN/postinst prompts."""

from __future__ import annotations

import argparse
import os
import sys
import pexpect


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--deb", required=True)
    parser.add_argument("--db-name", default="aquarium")
    parser.add_argument("--db-user", default="aquarium")
    parser.add_argument("--db-pass", default="4w4umx7AzdAwCXi7")
    args = parser.parse_args()

    env = os.environ.copy()
    # Keep dependency packages (apache2, mariadb, tzdata) non-interactive while
    # our DEBIAN/postinst bash `read -p` prompts remain interactive for pexpect.
    env["DEBIAN_FRONTEND"] = "noninteractive"

    child = pexpect.spawn(
        "apt-get",
        ["install", "-y", args.deb],
        env=env,
        encoding="utf-8",
        timeout=900,
    )
    child.logfile_read = sys.stdout

    # Answer DEBIAN/postinst interactive database prompts in order
    idx = child.expect(
        [
            r"Does the aquarium database already exist\? \[y/N\]:",
            pexpect.EOF,
        ]
    )
    if idx == 0:
        child.sendline("n")
        child.expect(r"Database Name \[.*\]:")
        child.sendline(args.db_name)
        child.expect(r"Database User \[.*\]:")
        child.sendline(args.db_user)
        child.expect(r"Database Password \[.*\]:")
        child.sendline(args.db_pass)
        child.expect(pexpect.EOF)

    child.close()
    if child.exitstatus != 0:
        print(f"ERROR: apt-get install exited with status {child.exitstatus}", file=sys.stderr)
        return child.exitstatus or 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
