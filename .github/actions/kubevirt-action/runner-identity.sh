#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-or-later
#
# Copyright (c) 2026 Western Digital Corporation or its affiliates.

set -euo pipefail

# The authenticated workload service derives this identity from the runner pod.
exec python3 /ci/credentials/client.py uid
