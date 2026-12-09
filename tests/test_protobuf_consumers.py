# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Import-time compatibility smoke for the shared protobuf runtime."""

import subprocess
import sys



def test_all_protobuf_consumers_import_in_one_interpreter() -> None:
    """Catch namespace/runtime conflicts that isolated mocks cannot see."""
    script = "\n".join(
        (
            "import google.protobuf",
            "import onnxruntime",
            "import google.api_core",
            "import google.api.annotations_pb2",
            "import proto",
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


def test_google_generated_proto_and_proto_plus_round_trip() -> None:
    """Exercise serialization, not only imports, on both Google surfaces."""
    import proto
    from google.api import http_pb2

    http = http_pb2.Http()
    rule = http.rules.add()
    rule.selector = "jasper.test.Probe"
    rule.get = "/v1/probe"
    decoded_http = http_pb2.Http.FromString(http.SerializeToString())
    assert decoded_http.rules[0].selector == "jasper.test.Probe"
    assert decoded_http.rules[0].get == "/v1/probe"

    class Probe(proto.Message):
        value = proto.Field(proto.STRING, number=1)

    payload = Probe.serialize(Probe(value="ok"))
    assert Probe.deserialize(payload).value == "ok"
