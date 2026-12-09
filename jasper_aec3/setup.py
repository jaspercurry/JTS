# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Build the WebRTC AEC3 pybind11 extension `jasper_aec3._aec3`.

It links against Debian Trixie's apt-installed
`libwebrtc-audio-processing-1` (v1.3-3); deploy/install.sh installs
`libwebrtc-audio-processing-dev`, `pkg-config` and `build-essential` first.
"""
from __future__ import annotations

import shlex
import subprocess

from pybind11.setup_helpers import Pybind11Extension, build_ext
from setuptools import setup


BINDING_COMPILE_ARGS = ["-O0", "-g0"]
"""Compile policy for the tiny pybind glue translation unit.

The WebRTC DSP implementation is already built separately; this file mostly
marshals Python calls into that library. Keeping the wrapper at -O0 and
stripping debug info materially reduces cc1plus peak pressure on 1 GB Pi
deploys.
"""


def _pkg_config(*flags: str, pkg: str = "webrtc-audio-processing-1") -> list[str]:
    out = subprocess.check_output(
        ["pkg-config", *flags, pkg], text=True
    ).strip()
    return shlex.split(out)


def _build_extension() -> Pybind11Extension:
    cflags = _pkg_config("--cflags")
    libs = _pkg_config("--libs")
    include_dirs = [a[2:] for a in cflags if a.startswith("-I")]
    extra_compile_args = [a for a in cflags if not a.startswith("-I")]
    library_dirs = [a[2:] for a in libs if a.startswith("-L")]
    libraries = [a[2:] for a in libs if a.startswith("-l")]
    extra_link_args = [
        a for a in libs if not (a.startswith("-L") or a.startswith("-l"))
    ]
    return Pybind11Extension(
        "jasper_aec3._aec3",
        sources=["src/aec3_binding.cpp"],
        depends=["src/process_10ms.h"],
        include_dirs=include_dirs,
        library_dirs=library_dirs,
        libraries=libraries,
        extra_compile_args=extra_compile_args + BINDING_COMPILE_ARGS,
        extra_link_args=extra_link_args,
        cxx_std=17,
    )


setup(ext_modules=[_build_extension()], cmdclass={"build_ext": build_ext})
