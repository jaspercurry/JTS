# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

import subprocess
import sys


def test_all_protobuf_consumers_import_in_one_interpreter() -> None:
    """Catch namespace/runtime conflicts that isolated mocks cannot see."""
    script = "\n".join(
        (
            "import google.protobuf",
            "import onnxruntime",
            "from google import genai",
            "from google.transit import gtfs_realtime_pb2",
        )
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
