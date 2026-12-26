# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Hardware-free behaviour tests for the secret-compartment posture check."""
from __future__ import annotations

import grp
import os
from dataclasses import replace
from pathlib import Path

import pytest

from jasper.local_sources import spotify_accounts as accounts
from jasper.tools import google_creds
from jasper.cli.doctor import _shared, privsep
from jasper.cli.doctor import secret_compartments as sc
from jasper.cli.doctor.secret_compartments import COMPARTMENTS
from tests.install_surface import create_service_users
from tests.systemd_unit_helpers import value_for, values_for


def _ident(uid: int, gids, user: str) -> sc._Identity:
    return sc._Identity(uid=uid, gids=frozenset(gids), user=user)


def _comp(directory: Path, *files: str, group: str = "jasper-secrets") -> sc.SecretCompartment:
    return sc.SecretCompartment(
        group=group,
        directory=str(directory),
        member_units=("jasper-voice", "jasper-web"),
        files=tuple(str(directory / f) for f in files),
    )


def _group_name(st: os.stat_result) -> str:
    """The host's tmp group stands in for the compartment group."""
    return grp.getgrgid(st.st_gid).gr_name


def _mk_dir(path: Path, mode: int) -> os.stat_result:
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, mode)
    return path.stat()


def _mk_file(path: Path, mode: int) -> os.stat_result:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("SECRET-VALUE-NEVER-IN-OUTPUT")
    os.chmod(path, mode)
    return path.stat()


def test_file_over_exposed_world_bit(tmp_path: Path):
    st = _mk_file(tmp_path / "voice_keys.env", 0o644)  # o+r
    # No non-members, yet the world bit alone is over-exposure.
    assert sc._file_over_exposed_to(st, []) == ["world"]


def test_file_over_exposed_to_nonmember_sharing_broad_group(tmp_path: Path):
    """A secret back in a broad group such as jasper is readable by a non-member."""
    st = _mk_file(tmp_path / "voice_keys.env", 0o640)
    nonmember = _ident(999_999, {st.st_gid}, "jasper-input")  # shares the file group
    assert "jasper-input" in sc._file_over_exposed_to(st, [nonmember])


def test_file_not_exposed_when_group_is_compartment_only(tmp_path: Path):
    st = _mk_file(tmp_path / "voice_keys.env", 0o640)
    nonmember = _ident(999_999, {777_777}, "jasper-input")
    assert sc._file_over_exposed_to(st, [nonmember]) == []


def test_file_unreadable_by_member_on_0600(tmp_path: Path):
    st = _mk_file(tmp_path / "voice_keys.env", 0o600)
    member = _ident(999_999, {st.st_gid}, "jasper-web")  # shares group but 0600
    assert sc._file_unreadable_by(st, [member]) == ["jasper-web"]


def test_file_readable_by_member_on_0640(tmp_path: Path):
    st = _mk_file(tmp_path / "voice_keys.env", 0o640)
    member = _ident(999_999, {st.st_gid}, "jasper-web")
    assert sc._file_unreadable_by(st, [member]) == []


def test_absent_dir_is_skipped_not_configured(tmp_path: Path):
    comp = _comp(tmp_path / "jasper-secrets", "voice_keys.env")
    result = sc._classify_compartment(
        "secret compartment: jasper-secrets", comp, members=[], non_members=[]
    )
    assert result.status == "skipped"
    assert result.reason == sc.REASON_COMPARTMENT_ABSENT


@pytest.mark.parametrize("users", [
    ["jasper-voice"],
    ["jasper-web", "jasper-voice", "jasper-web"],
], ids=["single-member", "shared-unix-user"])
def test_happy_path_passes(tmp_path: Path, users):
    d = tmp_path / "jasper-secrets"
    dir_st = _mk_dir(d, 0o2770)
    _mk_file(d / "voice_keys.env", 0o640)
    comp = _comp(d, "voice_keys.env", "google_credentials.env", group=_group_name(dir_st))
    members = [_ident(100 + users.index(user), {dir_st.st_gid}, user) for user in users]
    nonmember = _ident(888_888, {777_777}, "jasper-input")
    # macOS sandboxes clear setgid on chmod; supply the intended mode to the classifier.
    dir_st = os.stat_result((dir_st.st_mode | 0o2000, *dir_st[1:]))
    result = sc._classify_compartment(
        "secret compartment: jasper-secrets", comp, members, [nonmember],
        stat_fn=lambda path: dir_st if path == str(d) else os.stat(path),
    )
    assert result.status == "ok", result.detail
    assert result.reason == ""


def test_world_readable_file_fails_over_exposure(tmp_path: Path):
    d = tmp_path / "jasper-secrets"
    _mk_dir(d, 0o2770)
    _mk_file(d / "voice_keys.env", 0o644)  # o+r — the confidentiality regression
    comp = _comp(d, "voice_keys.env")
    member = _ident(999_999, {d.stat().st_gid}, "jasper-voice")
    result = sc._classify_compartment(
        "secret compartment: jasper-secrets", comp, [member], []
    )
    assert result.status == "fail", result.detail
    assert result.reason == sc.REASON_COMPARTMENT_EXPOSED_AND_UNAVAILABLE


def test_broad_group_file_fails_over_exposure(tmp_path: Path):
    """Even at 0640: privsep's one-sided 'readable' check would PASS this."""
    d = tmp_path / "jasper-secrets"
    _mk_dir(d, 0o2770)
    f_st = _mk_file(d / "voice_keys.env", 0o640)
    comp = _comp(d, "voice_keys.env")
    member = _ident(999_999, {f_st.st_gid}, "jasper-voice")
    nonmember = _ident(888_888, {f_st.st_gid}, "jasper-input")  # shares file group
    result = sc._classify_compartment(
        "secret compartment: jasper-secrets", comp, [member], [nonmember]
    )
    assert result.status == "fail", result.detail
    assert result.reason == sc.REASON_COMPARTMENT_OVER_EXPOSED


def test_unreadable_secret_warns_availability(tmp_path: Path):
    d = tmp_path / "jasper-secrets"
    _mk_dir(d, 0o2770)
    _mk_file(d / "voice_keys.env", 0o600)  # owner-only; member can't read
    comp = _comp(d, "voice_keys.env")
    member = _ident(999_999, {d.stat().st_gid}, "jasper-web")  # not owner
    result = sc._classify_compartment(
        "secret compartment: jasper-secrets", comp, [member], []
    )
    assert result.status == "warn", result.detail
    assert result.reason == sc.REASON_COMPARTMENT_UNDER_AVAILABLE


def test_fail_outranks_warn(tmp_path: Path):
    d = tmp_path / "jasper-secrets"
    _mk_dir(d, 0o2770)
    _mk_file(d / "voice_keys.env", 0o644)  # over-exposed
    _mk_file(d / "google_credentials.env", 0o600)  # unreadable by member
    comp = _comp(d, "voice_keys.env", "google_credentials.env")
    member = _ident(999_999, {d.stat().st_gid}, "jasper-web")
    result = sc._classify_compartment(
        "secret compartment: jasper-secrets", comp, [member], []
    )
    assert result.status == "fail", result.detail
    assert result.reason == sc.REASON_COMPARTMENT_EXPOSED_AND_UNAVAILABLE


def test_dir_missing_setgid_warns(tmp_path: Path):
    d = tmp_path / "jasper-secrets"
    dir_st = _mk_dir(d, 0o0770)  # correct group, but setgid lost
    comp = _comp(d)  # no files
    member = _ident(999_999, {dir_st.st_gid}, "jasper-voice")
    result = sc._classify_compartment(
        "secret compartment: jasper-secrets", comp, [member], []
    )
    assert result.status == "warn", result.detail
    assert result.reason == sc.REASON_COMPARTMENT_UNDER_AVAILABLE


def test_dir_world_traversable_fails(tmp_path: Path):
    d = tmp_path / "jasper-secrets"
    _mk_dir(d, 0o2775)  # o+rx — anyone can traverse + reach a secret
    comp = _comp(d)
    result = sc._classify_compartment(
        "secret compartment: jasper-secrets", comp, members=[], non_members=[]
    )
    assert result.status == "fail", result.detail
    assert result.reason == sc.REASON_COMPARTMENT_OVER_EXPOSED


def test_dir_traversable_by_nonmember_fails(tmp_path: Path):
    d = tmp_path / "jasper-secrets"
    dir_st = _mk_dir(d, 0o2770)
    comp = _comp(d)
    nonmember = _ident(888_888, {dir_st.st_gid}, "jasper-input")  # shares dir group
    result = sc._classify_compartment(
        "secret compartment: jasper-secrets", comp, members=[], non_members=[nonmember]
    )
    assert result.status == "fail", result.detail
    assert result.reason == sc.REASON_COMPARTMENT_OVER_EXPOSED


def test_glob_files_classified(tmp_path: Path):
    """A glob (the google/tokens/*.json shape) flags only the over-exposed member."""
    d = tmp_path / "jasper-secrets"
    _mk_dir(d, 0o2770)
    tokens = d / "google" / "tokens"
    _mk_file(tokens / "ok.json", 0o640)
    _mk_file(tokens / "leaked.json", 0o644)
    comp = sc.SecretCompartment(
        group="jasper-secrets",
        directory=str(d),
        member_units=("jasper-voice",),
        files=(str(tokens / "*.json"),),
    )
    member = _ident(999_999, {d.stat().st_gid}, "jasper-voice")
    result = sc._classify_compartment(
        "secret compartment: jasper-secrets", comp, [member], []
    )
    assert result.status == "fail", result.detail
    assert result.reason == sc.REASON_COMPARTMENT_EXPOSED_AND_UNAVAILABLE


def test_many_exposed_files_fail(tmp_path: Path):
    d = tmp_path / "jasper-secrets"
    _mk_dir(d, 0o2770)
    names = []
    for i in range(9):
        fn = f"f{i}.env"
        _mk_file(d / fn, 0o644)
        names.append(fn)
    comp = _comp(d, *names)
    result = sc._classify_compartment(
        "secret compartment: jasper-secrets", comp, members=[], non_members=[]
    )
    assert result.status == "fail"
    assert result.reason == sc.REASON_COMPARTMENT_EXPOSED_AND_UNAVAILABLE


def test_reports_never_contain_the_secret_value(tmp_path: Path):
    """Strictly secret-free: the file body must never reach the detail string."""
    d = tmp_path / "jasper-secrets"
    _mk_dir(d, 0o2770)
    _mk_file(d / "voice_keys.env", 0o644)
    comp = _comp(d, "voice_keys.env")
    result = sc._classify_compartment(
        "secret compartment: jasper-secrets", comp, members=[], non_members=[]
    )
    assert result.status == "fail"
    assert result.reason == sc.REASON_COMPARTMENT_EXPOSED_AND_UNAVAILABLE
    assert "SECRET-VALUE-NEVER-IN-OUTPUT" not in result.detail


def test_decorated_checks_skip_without_systemctl(monkeypatch):
    monkeypatch.setattr(sc.privsep, "unit_runtime_identity", lambda unit: None)
    for fn in (
        sc.check_jasper_secrets_compartment,
        sc.check_jasper_intsecrets_compartment,
    ):
        result = fn()
        assert result.status == "skipped"
        assert result.reason == _shared.REASON_SYSTEMCTL_UNAVAILABLE


def test_decorated_checks_skip_absent_compartment(monkeypatch):
    """The real compartment dirs do not exist on the test host."""
    monkeypatch.setattr(sc, "_systemctl_available", lambda: True)
    monkeypatch.setattr(
        sc,
        "_resolve_unit",
        lambda unit: sc._Identity(uid=12345, gids=frozenset({54321}), user=unit),
    )
    for fn in (
        sc.check_jasper_secrets_compartment,
        sc.check_jasper_intsecrets_compartment,
    ):
        result = fn()
        assert result.status == "skipped"
        assert result.reason == sc.REASON_COMPARTMENT_ABSENT


# COMPARTMENTS names the member daemons by hand, and every other Tier-A unit counts as a
# non-member, so a unit edit must not desync it.
ROOT = Path(__file__).resolve().parents[2]

# A third compartment must be a conscious edit here.
_EXPECTED_COMPARTMENT_GROUPS = frozenset({"jasper-secrets", "jasper-intsecrets"})

# privsep owns the list of Tier-A non-root daemons: one universe for both checks.
_TIER_A_UNIT_FILE = {s.unit: s.unit_file for s in privsep.MANIFEST}


def _supp_groups(unit_file: Path) -> set[str]:
    """systemd unions the ``SupplementaryGroups=`` lines of a unit."""
    return set(values_for(unit_file.read_text(), "SupplementaryGroups"))


def _user(unit_file: Path) -> str:
    return value_for(unit_file.read_text(), "User") or ""


def _effective_compartment_groups_by_user() -> dict[str, set[str]]:
    """Compartment groups a Unix user effectively carries."""

    out: dict[str, set[str]] = {}
    for rel in _TIER_A_UNIT_FILE.values():
        unit_file = ROOT / rel
        user = _user(unit_file)
        if not user or user == "root":
            continue
        out.setdefault(user, set()).update(
            _EXPECTED_COMPARTMENT_GROUPS & _supp_groups(unit_file)
        )
    return out


def _effective_supp_groups(unit_file: Path) -> set[str]:
    direct = _supp_groups(unit_file)
    inherited = _effective_compartment_groups_by_user().get(_user(unit_file), set())
    return direct | inherited


def test_compartments_cover_exactly_the_two_phase4_groups():
    assert {c.group for c in COMPARTMENTS} == _EXPECTED_COMPARTMENT_GROUPS


def test_compartment_groups_are_created_by_install():
    _, created, _ = create_service_users()
    assert _EXPECTED_COMPARTMENT_GROUPS <= created


def test_members_mirror_the_units_supplementary_groups():
    for comp in COMPARTMENTS:
        from_units = {
            unit
            for unit, rel in _TIER_A_UNIT_FILE.items()
            if comp.group in _effective_supp_groups(ROOT / rel)
        }
        assert set(comp.member_units) == from_units, (
            f"{comp.group}: manifest members {sorted(comp.member_units)} but the "
            f"units with effective access are {sorted(from_units)} — update "
            "secret_compartments.COMPARTMENTS to match the unit files."
        )


def test_members_are_real_tier_a_units():
    for comp in COMPARTMENTS:
        for unit in comp.member_units:
            assert unit in _TIER_A_UNIT_FILE, (
                f"{comp.group} member {unit} is not a Tier-A non-root daemon"
            )


def test_no_unit_joins_a_compartment_group_without_membership():
    """Every deploy unit counts, not only the Tier-A ones."""
    members_by_group = {c.group: set(c.member_units) for c in COMPARTMENTS}
    offenders: list[str] = []
    for unit_file in sorted(ROOT.glob("deploy/**/*.service")):
        user = _user(unit_file)
        if not user or user == "root":
            continue
        supp = _effective_supp_groups(unit_file)
        for group in _EXPECTED_COMPARTMENT_GROUPS & supp:
            if unit_file.stem not in members_by_group[group]:
                offenders.append(f"{unit_file.stem} -> {group}")
    assert not offenders, (
        "unit(s) declare a compartment group but are not listed as members: "
        f"{sorted(offenders)}. Add them to secret_compartments.COMPARTMENTS "
        "(and confirm they should hold the secret)."
    )


def test_secret_files_live_under_their_compartment_dir(monkeypatch):
    for var in (
        "JASPER_SPOTIFY_ACCOUNTS_PATH",
        "JASPER_GOOGLE_ACCOUNTS_PATH",
    ):
        monkeypatch.delenv(var, raising=False)
    for comp in COMPARTMENTS:
        prefix = comp.directory.rstrip("/") + "/"
        for path, _ in comp.resolved_files():
            assert path.startswith(prefix), (
                f"{comp.group}: secret file {path} is outside the compartment dir "
                f"{comp.directory}"
            )


@pytest.mark.parametrize(
    ("group", "overrides", "shadowed_defaults", "expected_globs"),
    [
        pytest.param(
            "jasper-intsecrets",
            {"JASPER_SPOTIFY_ACCOUNTS_PATH": "spotify-accounts[1].json"},
            (accounts.DEFAULT_REGISTRY_PATH,),
            [f"{accounts.DEFAULT_CACHE_DIR}/*.json"],
            id="spotify",
        ),
        pytest.param(
            "jasper-secrets",
            {"JASPER_GOOGLE_ACCOUNTS_PATH": "google-accounts.json"},
            (google_creds.DEFAULT_REGISTRY_PATH,),
            [f"{google_creds.DEFAULT_TOKEN_DIR}/*.json"],
            id="google",
        ),
    ],
)
def test_audited_paths_follow_the_env_overrides(
    tmp_path, monkeypatch, group, overrides, shadowed_defaults, expected_globs,
):
    """The audit must stat the files that the box uses: a registry written under an
    override lands outside the setgid compartment dir, the exposure that this check
    exists to catch."""
    overridden = {}
    for var, name in overrides.items():
        overridden[var] = str(tmp_path / name)
        monkeypatch.setenv(var, overridden[var])
    d = tmp_path / group
    dir_st = _mk_dir(d, 0o2770)
    comp = replace(
        next(c for c in COMPARTMENTS if c.group == group), directory=str(d),
    )
    statted: list[str] = []
    globbed: list[str] = []

    def _stat(path: str) -> os.stat_result:
        statted.append(path)
        return dir_st

    def _glob(pattern: str) -> list[str]:
        globbed.append(pattern)
        return []

    sc._classify_compartment(
        f"secret compartment: {group}", comp, [], [], stat_fn=_stat, glob_fn=_glob,
    )
    assert set(overridden.values()) <= set(statted)
    assert set(statted).isdisjoint(shadowed_defaults)
    # A literal pattern still globs; a resolver's path never does.
    assert globbed == expected_globs


def test_member_units_are_non_root():
    """Root reads everything, so a root member would make the availability check
    vacuous."""
    for comp in COMPARTMENTS:
        for unit in comp.member_units:
            user = _user(ROOT / _TIER_A_UNIT_FILE[unit])
            assert user.startswith("jasper-"), (
                f"{comp.group} member {unit} canonical unit is not non-root "
                f"(User={user!r})"
            )
