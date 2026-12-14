#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0
"""Low-frequency acoustic path between a front and a rear woofer on a rigid box (ADR-0479).

At low frequency (box small against the wavelength) the far field of a small source on a rigid
body has the phase of a free source moved to Phi(x_s), where Phi = U.x + phi is the potential of
steady flow past the body (reciprocity and the matched low-frequency expansion). On a sphere
Phi = 1.5 x, so the front-to-back path is 1.5 diameters. Here the flow past a box is solved with
a constant-strength source-panel method (the exterior Neumann problem). The result that the
speaker's recipe uses: path = depth + 0.69 x sqrt(4 x width x height / pi) for bookshelf shapes
(the column k
about 0.55 for a tower).

    .venv/bin/python scripts/cabinet-model/box-path.py          # 2 cm panels
    .venv/bin/python scripts/cabinet-model/box-path.py 0.015    # 1.5 cm panels, to check convergence
"""
import sys
import numpy as np


def box_panels(D, W, H, h):
    """Panels of a box centred at 0: depth D on x, width W on y, height H on z."""
    cent, norm, tang1, tang2, size = [], [], [], [], []
    dims = np.array([D, W, H])
    for axis in range(3):
        u, v = [a for a in range(3) if a != axis]
        nu, nv = max(2, round(dims[u] / h)), max(2, round(dims[v] / h))
        du, dv = dims[u] / nu, dims[v] / nv
        us = (np.arange(nu) + 0.5) * du - dims[u] / 2
        vs = (np.arange(nv) + 0.5) * dv - dims[v] / 2
        uu, vv = np.meshgrid(us, vs, indexing="ij")
        for sign in (+1, -1):
            c = np.zeros((uu.size, 3))
            c[:, axis] = sign * dims[axis] / 2
            c[:, u], c[:, v] = uu.ravel(), vv.ravel()
            n = np.zeros(3)
            n[axis] = sign
            t1 = np.zeros(3)
            t1[u] = 1
            t2 = np.zeros(3)
            t2[v] = 1
            cent.append(c)
            norm.append(np.tile(n, (uu.size, 1)))
            tang1.append(np.tile(t1, (uu.size, 1)))
            tang2.append(np.tile(t2, (uu.size, 1)))
            size.append(np.tile([du, dv], (uu.size, 1)))
    return map(np.vstack, (cent, norm, tang1, tang2, size))


def solve(D, W, H, h=0.02, sub=3):
    cent, norm, t1, t2, size = box_panels(D, W, H, h)
    n = len(cent)
    # sub-points on every panel for the quadrature
    offs = (np.arange(sub) + 0.5) / sub - 0.5
    ou, ov = np.meshgrid(offs, offs, indexing="ij")
    pts = (cent[:, None, :] + ou.ravel()[None, :, None] * size[:, 0, None, None] * t1[:, None, :]
           + ov.ravel()[None, :, None] * size[:, 1, None, None] * t2[:, None, :])   # (n, s, 3)
    w = (size[:, 0] * size[:, 1] / sub ** 2)                                         # weight per sub-point
    A = np.zeros((n, n))      # normal velocity at i from unit density on j
    P = np.zeros((n, n))      # potential at i from unit density on j
    for i in range(n):
        r = cent[i][None, None, :] - pts                 # (n, s, 3)
        d = np.linalg.norm(r, axis=2)
        d[i] = np.inf
        A[i] = (np.einsum("jsk,k->js", r, norm[i]) / d ** 3).sum(axis=1) * w / (4 * np.pi)
        P[i] = -(1.0 / d).sum(axis=1) * w / (4 * np.pi)
    a, b = size[:, 0], size[:, 1]
    self_int = 2 * (a * np.arcsinh(b / a) + b * np.arcsinh(a / b))   # integral of 1/r over the panel
    P[np.arange(n), np.arange(n)] = -self_int / (4 * np.pi)
    A[np.arange(n), np.arange(n)] = 0.5
    sigma = np.linalg.solve(A, -norm[:, 0])              # unit flow along +x (the depth axis)
    phi = P @ sigma
    area = a * b
    added_mass = float((phi * norm[:, 0] * area).sum() / (D * W * H))
    return cent, norm, phi, area, added_mass


def path(D, W, H, cone_d=0.13, z_front=0.0, z_rear=0.0, h=0.02):
    cent, norm, phi, area, am = solve(D, W, H, h)
    Phi = cent[:, 0] + phi

    def cone_mean(sign, z0):
        on = (norm[:, 0] == sign) & (np.hypot(cent[:, 1], cent[:, 2] - z0) <= cone_d / 2)
        return float((Phi[on] * area[on]).sum() / area[on].sum())

    return cone_mean(+1, z_front) - cone_mean(-1, z_rear), am


if __name__ == "__main__":
    h = float(sys.argv[1]) if len(sys.argv) > 1 else 0.02
    d, am = path(0.30, 0.30, 0.30, cone_d=0.04, h=h)
    print(f"check, cube 0.30 m: added-mass coefficient {am:.3f} (literature about 0.64-0.70); "
          f"centre-to-centre path {d:.3f} m = {d/0.30:.2f} x depth")
    print("\nbox D x W x H (m)        cone   path m   /depth  delay ms  k=(path-D)/baffle-dia  3a(equal sphere)")
    for D, W, H, cone in [(0.17, 0.17, 0.28, 0.11), (0.22, 0.20, 0.35, 0.13), (0.27, 0.23, 0.40, 0.16),
                          (0.33, 0.20, 0.35, 0.13), (0.30, 0.20, 0.90, 0.13), (0.15, 0.30, 0.45, 0.16),
                          (0.40, 0.20, 0.30, 0.13)]:
        d, am = path(D, W, H, cone_d=cone, h=h)
        bd = np.sqrt(4 * W * H / np.pi)
        a3 = 3 * (3 * D * W * H / (4 * np.pi)) ** (1 / 3)
        print(f"{D:.2f} x {W:.2f} x {H:.2f}      {cone:.2f}   {d:.3f}   {d/D:5.2f}   {1000*d/343:6.2f}      {(d-D)/bd:5.2f}"
              f"                {a3:.3f}")
    print("\nwoofer not at the centre of the face (0.22 x 0.20 x 0.35 box, cone 0.13 m):")
    for z in (0.0, 0.05, 0.09):
        d, _ = path(0.22, 0.20, 0.35, cone_d=0.13, z_front=-z, z_rear=-z, h=h)
        print(f"   both woofers {z*100:.0f} cm below centre: path {d:.3f} m, delay {1000*d/343:.2f} ms")
    d, _ = path(0.22, 0.20, 0.35, cone_d=0.13, z_front=-0.09, z_rear=0.09, h=h)
    print(f"   front 9 cm below, rear 9 cm above centre: path {d:.3f} m")
