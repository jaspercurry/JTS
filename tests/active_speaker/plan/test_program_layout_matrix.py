# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace

import pytest
import yaml

from jasper.active_speaker.run.stops import LevelPolicy, request_for_preset
from jasper.active_speaker.graph.branch_chain import confirmed_protection_sections
from jasper.active_speaker.declaration.commission_preset import resolve_commission_preset
from jasper.active_speaker.plan.spec import branch_channels_for
from jasper.active_speaker.plan.stimuli import SessionExcitation
from jasper.active_speaker.declaration.excitation_limits import (
    effective_sweep_duration_limit_s, resolve_driver_excitation_ceilings,
)
from jasper.active_speaker.tune.compile import (
    MeasurementGraphProfile, compile_tuning_graph, emit_measurement_graph,
    measurement_graph_evidence,
)
from jasper.active_speaker.plan.programs import (
    RUNNABLE_PROGRAMS, available_presets, near_field_drivers, offered_here, prescription_sections,
    programs_for_topology, run_preset, trial_preset,
)
from jasper.active_speaker.run.schedule import prepare_plan_captures
from jasper.active_speaker.run.preflight import preflight
from jasper.active_speaker.declaration.preset import ActiveSpeakerPreset, required_driver_roles
from jasper.active_speaker.capture.admission import readmit_program_from_wav, readmit_summed_program_from_wav
from jasper.audio_measurement.stimulus.program import BASE_STIMULUS_PEAK_DBFS, RoleBand, write_program_wav
from jasper.web.correction_run_host import compose_plan_program
from tests.active_speaker.declaration.test_active_speaker_excitation_safety_plan import _profile_and_targets as _three_way_safety
from tests.active_speaker.declaration.test_active_speaker_profile import _three_way_preset, _two_way_preset
from tests.active_speaker.capture.test_active_speaker_program_admission import _profile_and_targets
from tests.active_speaker.tune.test_crossover_v2_tuning_scope import _trial_candidate
from tests.active_speaker.run.test_preflight import ready_facts
from tests.active_speaker.graph.test_rear_output_foundation import _rear_document, _rear_pair

LAYOUTS = ('one_way_passive', 'two_way_active', 'three_way_active', 'cardioid')
# Every preset at every layout it offers.
ROWS = {f'{preset_id} {layout}': run_preset(preset_id, layout)
        for preset_id in available_presets() if run_preset(preset_id).purpose in RUNNABLE_PROGRAMS
        for layout in run_preset(preset_id).layouts}
LEVEL_DB = -23.0
SENSITIVITIES = {'woofer': 84.0, 'tweeter': 109.2, 'mid': 90.0, 'full_range': 87.0}
_REAR = {'rear/express', 'rear/seat', 'rear/pair'}
PLAN_REFUSALS = {
    layout: {row: 'walk_branch_pair_undeclared' for row in ROWS if row.split()[0] in presets}
    for layout, presets in {
        'one_way_passive': {'branches/express', 'front_rear/express', *_REAR},
        'two_way_active': {'front_rear/express', *_REAR},
        'three_way_active': {'branches/express', 'front_rear/express', *_REAR},
        'cardioid': set(),
    }.items()
}
# Three-way per-driver programs refuse at plan time (#5396).
PLAN_REFUSALS['three_way_active'].update({row: 'walk_layout_unsupported_for_per_driver_programs' for row in ROWS
                                          if row.split()[0] in ('speaker/mark', 'tournament/express')})


@pytest.fixture(scope='module', params=LAYOUTS)
def speaker(request, tmp_path_factory):
    name = request.param
    if name == 'three_way_active':
        topology, safety, targets = _three_way_safety(
            mode='active_3_way', woofer_peak=0, mid_peak=0, tweeter_peak=None,
            hard_band=[40, 20000], measurement_band=[60, 10000], sensitivities=SENSITIVITIES,
        )
        targets = {role: target['target_fingerprint'] for role, target in targets.items()}
        preset = ActiveSpeakerPreset.from_mapping(_three_way_preset('mono'))
    else:
        layout, cardioid = name.partition('-')[2] or 'mono', name.startswith('cardioid')
        topology, safety, targets = _profile_and_targets(
            rear=cardioid, passive=name.startswith('one_way'), layout=layout,
            woofer_floor=40, woofer_measurement_floor=60, woofer_highpass=40,
            woofer_upper=20000 if name == 'one_way_passive' else 4000, max_sweep_duration_s=4,
            tweeter_peak=None, sensitivities=SENSITIVITIES,
        )
        preset = (_rear_pair(layout)[0] if cardioid else resolve_commission_preset(topology, None)
                  if name.startswith('one_way') else ActiveSpeakerPreset.from_mapping(_two_way_preset(layout)))
    roles = required_driver_roles(preset.way_count)
    target_bands, caps, durations = {}, {}, {}
    for target, fingerprint in targets.items():
        target_bands[target], caps[target] = resolve_driver_excitation_ceilings(
            safety, fingerprint,
        )
        durations[target] = effective_sweep_duration_limit_s(safety, fingerprint)
    bands = [RoleBand(role, channel, target_bands[role]) for channel, role in enumerate(roles)]
    profile = MeasurementGraphProfile(
        preset, topology, {role: channel for channel, role in enumerate(roles)}, 'hw:CARD=DAC8x,DEV=0',
        protection_sections_by_role=confirmed_protection_sections(safety, targets),
    )
    candidate = _trial_candidate(SimpleNamespace(preset=_rear_pair('mono')[0]))
    candidate = replace(candidate, source_preset=preset,
                        role_attenuations_db={role: 0 if i == 0 else -3 for i, role in enumerate(roles)},
                        linearization={roles[0]: candidate.linearization['woofer']}, blend_correction=(),
                        rear_calibration=_rear_document() if name.startswith('cardioid') else {})
    excitation = SessionExcitation(tuple(bands), caps, LEVEL_DB,
                                   preset.crossover_regions[0].fc_hz if preset.crossover_regions else None, durations,
                                   target_bands=target_bands)
    return SimpleNamespace(
        name=name, topology=topology, safety_profile=safety, role_targets=targets, profile=profile,
        candidate=candidate, roles_bands=tuple(bands), graphs={}, rendered={}, admitted={}, directory=tmp_path_factory.mktemp(name),
        conductor=SimpleNamespace(excitation=excitation, gain_plan_db=dict.fromkeys(roles, BASE_STIMULUS_PEAK_DBFS),
                                  set_program=lambda *args: None),
    )


def _outcome(speaker, selected, candidates, mover=None, side='', safety_profile=None, sides=None):
    """``sides`` overrides each take's side as (emitted graph, admission)."""
    request = request_for_preset(
        selected, mover=mover or selected.mover or 'human', level=LevelPolicy(level_db=LEVEL_DB), candidates=candidates,
        targets=near_field_drivers(speaker.topology, side), side=side,
    )
    report = preflight(request, ready_facts(
        request, candidates={speaker.candidate.fingerprint: speaker.candidate},
        declared_target_ids=tuple(speaker.role_targets), roles_bands=speaker.roles_bands,
    ))
    if report.blocking:
        return {('plan_refused', issue.code) for issue in report.issues if issue.blocking}
    captures = prepare_plan_captures(report.plan, roles_bands=speaker.roles_bands)
    assert captures
    failures = set()
    for capture in captures:
        spec, stage = capture.spec, 'compose'
        try:
            program = compose_plan_program(speaker.conductor, spec, None)
            stage = 'graph'
            branches = branch_channels_for(spec)
            graph_side, admit_side = sides or (spec.side, spec.side)
            key = (spec.graph_scope, tuple(sorted(branches.items())), graph_side)
            if key not in speaker.graphs:
                speaker.graphs[key] = (
                    emit_measurement_graph(speaker.profile, branches or None, graph_side)
                    if spec.graph_scope == 'drivers' else
                    compile_tuning_graph(speaker.profile, speaker.candidate, scope=spec.graph_scope,
                                         branch_channels=branches or None, side=graph_side)
                )
            stage = 'render'
            if program.stimulus_id not in speaker.rendered:
                wav = speaker.directory / f'{program.stimulus_id}.wav'
                write_program_wav(wav, program)
                speaker.rendered[program.stimulus_id] = wav
            stage = 'admit'
            kwargs = dict(topology=speaker.topology, safety_profile=safety_profile or speaker.safety_profile,
                          role_targets=speaker.role_targets, session_volume_db=LEVEL_DB, side=admit_side)
            wav = speaker.rendered[program.stimulus_id]
            admission = (readmit_program_from_wav(program, wav, graph_yaml=speaker.graphs[key], **kwargs)
                         if spec.graph_scope == 'drivers' else
                         readmit_summed_program_from_wav(program, wav, graph_yaml=speaker.graphs[key],
                             graph_evidence=measurement_graph_evidence(scope=spec.graph_scope, candidate=speaker.candidate),
                             **kwargs))
            speaker.admitted[key] = admission
            if not admission.allowed:
                failures.add(('admit_refused', tuple(code.value for code in admission.refusals),
                              spec.program_phase, spec.graph_scope))
        except Exception as exc:  # noqa: BLE001 - pin every take's failure stage, type/code, phase and scope
            failures.add((f'{stage}_error', getattr(exc, 'code', type(exc).__name__),
                          spec.program_phase, spec.graph_scope))
    return failures or {('pass',)}


@pytest.mark.parametrize('row', ROWS)
def test_every_program_on_every_layout(speaker, row):
    if ROWS[row].purpose == 'rear':
        assert ('rear' in programs_for_topology(speaker.topology)) == (speaker.name == 'cardioid')
    code = PLAN_REFUSALS[speaker.name].get(row)
    selected, fingerprint = ROWS[row], speaker.candidate.fingerprint
    candidates = ((fingerprint,) if selected.regime == 'branches' else
                  ('base', fingerprint) if selected.purpose == 'rear' else ())
    assert _outcome(speaker, selected, candidates) == ({('plan_refused', code)} if code else {('pass',)})


@pytest.mark.parametrize('speaker,presets', [
    ('two_way_active-stereo', {'branches/express', 'room/seat', 'speaker/mark', 'tournament/express'}),
    ('one_way_passive-stereo', {'room/seat'}),
    ('cardioid-stereo', {'branches/express', 'front_rear/express', 'rear/express', 'rear/pair', 'rear/seat',
                         'room/seat', 'speaker/mark', 'tournament/express'}),
], indirect=['speaker'])
def test_a_speaker_with_two_sides_plays_every_take_it_is_offered(speaker, presets):
    """Each take that plays the whole speaker is admitted output by output (ADR-0478); a stereo
    cardioid plays the rear stage of both sides (ADR-0481)."""
    programs, drivers = programs_for_topology(speaker.topology), near_field_drivers(speaker.topology)
    offered = [run_preset(preset_id) for preset_id in available_presets()
               if offered_here(run_preset(preset_id), programs=programs, targets=drivers)]
    assert {selected.preset for selected in offered} == presets
    fingerprint = speaker.candidate.fingerprint
    for selected in offered:
        candidates = ((fingerprint,) if selected.regime == 'branches' else
                      ('base', fingerprint) if selected.purpose == 'rear' else ())
        assert _outcome(speaker, selected, candidates) == {('pass',)}, selected.preset


@pytest.mark.parametrize('speaker', ['cardioid'], indirect=True)
@pytest.mark.parametrize('mover,trials', [
    (None, {'speaker': ('speaker/mark', 'speaker_mark'), 'rear': ('rear/seat', 'seat_express'),
            'bass': ('room/seat', 'seat_express'), 'room': ('room/seat', 'seat_express')}),
    ('arm', {'speaker': ('speaker/mark', 'speaker_mark'), 'rear': ('rear/express', 'rear_express'),
             'bass': ('room/seat', 'room_quick'), 'room': ('room/seat', 'room_quick')}),
    ('human', {'speaker': ('speaker/mark', 'speaker_mark'), 'rear': ('rear/seat', 'seat_express'),
               'bass': ('room/seat', 'seat_express'), 'room': ('room/seat', 'seat_express')}),
], ids=('default', 'arm', 'human'))
@pytest.mark.parametrize('program', RUNNABLE_PROGRAMS)
def test_a_document_trials_its_own_program_through_the_composer(speaker, program, mover, trials):
    """A document of each program trials base against it at that program's layout for the mover (#5632);
    a bass document trials on the in-room round (ADR-0429)."""
    selected = trial_preset(prescription_sections(program), mover)
    assert selected is not None and (selected.preset, selected.layout) == trials[program]
    assert _outcome(speaker, selected, ('base', speaker.candidate.fingerprint), mover) == {('pass',)}


@pytest.mark.parametrize('speaker', ['cardioid-stereo'], indirect=True)
@pytest.mark.parametrize('program', ['rear/pair', 'nearfield/each'])
@pytest.mark.parametrize('side,muted', [('left', None), ('right', None), ('left', 'right'), ('right', 'right')])
def test_a_take_of_one_side_plays_that_cabinet_alone_on_its_own_numbers(speaker, program, side, muted):
    """ADR-0482: a take that names a side routes that cabinet's woofers alone, parks every other output,
    and is admitted on the numbers of the outputs that play. ``muted`` sets one side's woofer caps far
    under the take: only that side's takes are refused."""
    assert near_field_drivers(speaker.topology) == ()
    assert near_field_drivers(speaker.topology, side) == ('tweeter', 'woofer', 'woofer:rear')
    safety = deepcopy(speaker.safety_profile)
    for target in safety['targets']:
        if target['role'] == 'woofer' and target['speaker_group_id'] == muted:
            target['level_duration_limits']['max_effective_peak_dbfs'] = -150.0
    fingerprint = speaker.candidate.fingerprint
    outcome = _outcome(speaker, run_preset(program), (fingerprint,) if program == 'rear/pair' else (),
                       side=side, safety_profile=safety)
    assert (outcome == {('pass',)}) is (side != muted)
    cabinet = {'left': {0, 4}, 'right': {2, 5}}[side]
    played = {key: {entry['dest'] for entry in yaml.safe_load(text)['mixers']['split_active_2way']['mapping']
                    if entry['sources']} for key, text in speaker.graphs.items() if key[2] == side}
    assert played and all(outputs and outputs <= cabinet for outputs in played.values())
    if program == 'rear/pair' and side != muted:
        judged = {segment.role for key, admission in speaker.admitted.items() if key[0] == 'candidate_branches'
                  and key[2] == side for segment in admission.segments}
        assert judged == {f'{side}:woofer', f'{side}:woofer:rear'}


@pytest.mark.parametrize('speaker', ['cardioid-stereo'], indirect=True)
def test_a_take_of_one_side_plays_the_topologys_cabinet_whatever_the_preset_calls_it(speaker):
    """ADR-0484: with the preset's sides swapped against the topology, a right take still plays the
    topology's right cabinet and is admitted on its numbers. (A pair take there stops earlier, on the
    candidate's speaker identity.)"""
    raw = speaker.profile.preset.to_dict()
    for output in raw['channel_map']['outputs']:
        output['side'] = {'left': 'right', 'right': 'left'}[output['side']]
    swapped = SimpleNamespace(**{**vars(speaker), 'graphs': {}, 'admitted': {}, 'profile': replace(
        speaker.profile, preset=ActiveSpeakerPreset.from_mapping(raw))})
    assert _outcome(swapped, run_preset('nearfield/each'), (), side='right') == {('pass',)}
    played = set().union(*({entry['dest'] for entry in yaml.safe_load(text)['mixers']['split_active_2way']['mapping']
                            if entry['sources']} for text in swapped.graphs.values()))
    assert played == {2, 5}


@pytest.mark.parametrize('speaker', ['cardioid-stereo'], indirect=True)
@pytest.mark.parametrize('program', ['rear/pair', 'nearfield/each'])
@pytest.mark.parametrize('sides,code', [(('left', 'right'), 'program_graph_not_proven'),
                                        (('center', 'center'), 'program_target_not_mapped')])
def test_the_admission_refuses_a_take_whose_graph_does_not_play_its_side(speaker, program, sides, code):
    """ADR-0484: a graph that plays the other cabinet is not proven for the take, and a side the
    topology lacks maps no target, on the drivers and on the branches path."""
    fresh = SimpleNamespace(**{**vars(speaker), 'graphs': {}, 'admitted': {}})
    fingerprint = speaker.candidate.fingerprint
    outcome = _outcome(fresh, run_preset(program), (fingerprint,) if program == 'rear/pair' else (),
                       side='left', sides=sides)
    assert {failure[1] for failure in outcome} == {(code,)}
