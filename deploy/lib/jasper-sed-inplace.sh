#!/bin/sh

# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

# Sourced, never executed. The `#!/bin/sh` makes the linter hold the body to POSIX.

# sed_inplace FILE EXPRESSION...
#
# For edits that are not key operations. KEY=VALUE writes belong to
# deploy/lib/jasper-env-file.sh, whose quoting and mode rules differ.
#
# The one spelling that GNU and BSD sed read alike: GNU takes the backup suffix ATTACHED to
# `-i`, BSD takes the NEXT ARGUMENT, so a bare `-i` makes BSD read the program as the suffix
# (#3021). Both keep the owner, group and mode of the file.
sed_inplace() {
    _sed_inplace_file="$1"
    shift
    # The status of a failed edit, not of `rm`. sed leaves no backup in that case.
    sed -i.bak "$@" "$_sed_inplace_file" || return $?
    rm -f "${_sed_inplace_file}.bak"
}
