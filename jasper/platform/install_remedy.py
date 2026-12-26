# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The words that tell a person to install the software again.

A run of install.sh by hand writes a build manifest without a commit, and the next
deploy then cannot see that it is older than the installed build.
"""

# For an operator: doctor rows, logs and install output.
REDEPLOY = "redeploy (bash scripts/deploy-to-pi.sh)"
# For a household page, which names no script.
INSTALL_AGAIN = "Install the software again from your computer"
