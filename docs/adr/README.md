# ADR index

One row per decision record; the file is the record, this is the map. Add a row when you add an
ADR (a test pins that every `docs/adr/NNNN-*.md` appears here). Numbers are reserved on
issue #4405 before a PR is opened. Status is `accepted`, `superseded by NNNN` (the record's own
Status line says so), or `amended by NNNN` (a later ADR narrows one clause and says "supersedes
(partial)").

## Operating model & docs

| ADR | Decision | Status |
|---|---|---|
| [0001](0001-operating-model-reset.md) | Operating-model reset — hobbyist proportionality replaces production doctrine | accepted |
| [0101](0101-proven-once-disclose-on-change.md) | Proven once, disclose on change — validity-proof gates stop parking working systems | amended by 0185, 0450 |
| [0199](0199-the-handoff-doc-corpus-is-deleted.md) | The HANDOFF doc corpus is deleted | accepted; its historical/research exclusion superseded by 0457 |
| [0226](0226-constrained-hardware-doctrine-push-dont-pull-no-spawns-one-interpreter.md) | Constrained-hardware doctrine — push don't pull, no spawns, one interpreter | accepted |
| [0227](0227-owner-rulings-the-prose-pass-surfaced.md) | Owner rulings the tuning prose pass surfaced with no ADR home | §9 amended by 0382; §§7–8 superseded by 0418; §10's site by 0426, its slope figure by 0446 |
| [0228](0228-rulings-carried-out-of-refactor-tuning-on-its-retirement.md) | Rulings carried out of REFACTOR-TUNING-2026-08 on its retirement | amended by 0230, 0369; §7's `measure_spec.py` citation superseded by 0380 |
| [0229](0229-the-bass-extension-plan-is-exempt-from-the-handoff-deletion.md) | The bass-extension plan is exempt from the HANDOFF deletion | superseded by 0304 |
| [0231](0231-four-rulings-that-lived-only-in-code-comments.md) | Four rulings that lived only in code comments are recorded here, and one boundary note | §5 superseded by 0259 |
| [0334](0334-the-repository-root-holds-only-entry-points-and-build-contracts.md) | The repository root holds only entry points and build contracts | accepted |
| [0347](0347-ci-tests-python-3-13-only.md) | CI tests Python 3.13 only | accepted |
| [0351](0351-a-source-scan-test-stays-only-with-a-non-negotiable-tie.md) | A source-scan test stays only with a non-negotiable or recurrence tie; the tied set is locked | amended by 0378 |
| [0369](0369-the-gating-v2-and-room-correction-regime-plans-are-archived.md) | The gating-v2 and room-correction regime plans are archived; D5's boost evidence lives in `room_limits.py` | accepted; its archive folder deleted by 0457; §2 superseded by 0461 |
| [0378](0378-lock-the-test-environment-recurrence-pin.md) | Lock the existing test-environment setup recurrence pin | accepted |
| [0453](0453-the-2026-12-08-cleanup-review-is-closed.md) | The 2026-12-08 clean-up review is closed: its owner rulings stand (chip AEC only, one input path, one echo-cancel reader, no wake corpus, Live kept with its talk-over cut on, dual Apple DAC trimmed, one web server, multiroom parked, cardioid untouched); open work lives on its `audit` tracking issue | accepted |

## Deploy, install & system

| ADR | Decision | Status |
|---|---|---|
| [0105](0105-each-speaker-derives-its-own-usb-subnet.md) | Each speaker derives its own USB /30 from its CPU serial | accepted |
| [0145](0145-remote-updates-stay-a-laptop-deploy.md) | Remote updates stay a laptop deploy | accepted |
| [0163](0163-installer-builds-run-the-inverse-of-the-audio-daemon-memory-policy.md) | Installer builds run the inverse of the audio-daemon memory policy | accepted |
| [0164](0164-a-pi-image-is-a-cached-versioned-input-to-the-installer-not-a-second-installer.md) | A Pi image is a cached, versioned input to the installer, not a second installer | superseded by 0348 |
| [0172](0172-full-a-b-install-generations-stay-deferred.md) | Full A-B install generations stay deferred | accepted |
| [0173](0173-post-deploy-health-is-surfaced-never-gating.md) | Post-deploy health is surfaced, never gating | accepted |
| [0174](0174-install-window-oom-kills-are-surfaced-not-gated.md) | Install-window OOM kills are surfaced, not gated | accepted |
| [0232](0232-studio-driver-stack-is-canonical-for-hifiberry-studio-silicon.md) | Studio driver stack is canonical for HiFiBerry Studio silicon | superseded by 0448 |
| [0234](0234-detected-hardware-is-used-automatically.md) | Detected hardware is used automatically; only undetectable hardware gets a toggle | amended by 0448 |
| [0235](0235-attached-hardware-one-owner-per-fact-and-no-facts-in-shell.md) | Attached hardware has one owner per fact, and the shell holds no hardware facts | accepted |
| [0241](0241-the-install-runs-as-a-transient-unit-and-the-deploy-exits-on-its-status.md) | The install runs as a transient unit and the deploy exits on its status | accepted |
| [0242](0242-post-deploy-health-is-the-core-doctor-run-in-a-transient-unit.md) | Post-deploy health is the core doctor, run in a transient unit | accepted |
| [0248](0248-post-deploy-health-gates-the-deploy.md) | Post-deploy health gates the deploy | accepted |
| [0252](0252-the-python-tree-publishes-from-a-staging-path.md) | The Python tree publishes from a staging path | accepted |
| [0315](0315-hardware-tier-and-direct-updates.md) | Hardware tier and direct updates | accepted |
| [0348](0348-the-installer-builds-from-source-on-stock-pi-os.md) | The installer builds from source on stock Pi OS; no prebuilt image or runtime bundle | accepted |
| [0363](0363-the-assistant-is-on-every-tier-and-wake-detection-is-the-only-tier-capability.md) | The assistant is on every tier; wake detection is the only tier capability | accepted |
| [0448](0448-the-dac8x-base-and-studio-driver-stacks-are-one-dac-family.md) | The DAC8x base and Studio driver stacks are one DAC family: the Studio row takes the base row's measured values and output identity (`family_id`, `output_identity_id`) and keeps its own recognition, overlay and 0 dB mixer pins; one hand-written overlay of the family runs the board with no conflict; a move between the overlays needs no re-proof | accepted |

## Audio path & output (ring/fanin/outputd/DAC)

| ADR | Decision | Status |
|---|---|---|
| [0100](0100-one-audio-transport.md) | One audio transport — the loopback route and its transition machinery are deleted | accepted |
| [0114](0114-a-jts-native-output-owner-not-pipewire.md) | A JTS-native output owner, not PipeWire — and not a fan-in content mirror | accepted |
| [0122](0122-an-endpoints-layer-a-crossover-runs-in-camilladsp-not-outputd.md) | An endpoint's Layer-A crossover runs in CamillaDSP, not in outputd | accepted |
| [0123](0123-an-active-leaders-crossover-runs-after-the-round-trip.md) | An active leader's crossover runs after the round-trip, in a second CamillaDSP | accepted |
| [0124](0124-one-rate-loop-and-the-summer-never-merges-with-the-reference-publisher.md) | One rate loop, and the summer never merges with the reference publisher | accepted |
| [0125](0125-leader-tts-and-the-follower-cue-inject-pre-crossover.md) | Leader TTS and the follower fail-closed cue inject pre-crossover | accepted |
| [0126](0126-a-subwoofer-crossover-executes-on-the-receiver.md) | A subwoofer's crossover executes on the receiver, on the one shared stereo stream | superseded by 0236 |
| [0141](0141-outputd-parks-out-of-band-rather-than-riding-its-restart-limit-to-a-reboot.md) | outputd parks out-of-band rather than riding its restart limit to a reboot | superseded by 0269 |
| [0169](0169-the-outputd-ordering-guard-compares-recorded-instants-not-computed-ages.md) | the outputd ordering guard compares recorded instants, not computed ages | accepted |
| [0175](0175-a-failed-camilla-recovery-parks-the-core-graph-once.md) | a failed Camilla recovery parks the core graph once | amended by 0264 |
| [0178](0178-every-shape-the-ring-cannot-serve-parks-under-its-own-name.md) | Every shape the ring cannot serve parks under its own name | amended by 0187 |
| [0184](0184-a-resolvable-width-with-no-armed-endpoint-signals-rather-than-parks.md) | A resolvable width with no armed endpoint signals, it does not park | accepted |
| [0186](0186-the-endpoint-gate-stays.md) | The endpoint gate stays | superseded by 0262 |
| [0189](0189-an-armed-endpoint-under-no-active-modes-discloses-on-non-composite-sinks.md) | An armed endpoint under no active modes discloses, on non-composite sinks | accepted |
| [0220](0220-the-dac-content-marker-is-served-and-its-contradiction-parks.md) | The dac-content marker is served, and its contradiction parks | amended by 0262 |
| [0236](0236-independent-subwoofers-are-deleted-a-dac-channel-sub-stays.md) | Independent subwoofers are deleted; a subwoofer on a DAC channel stays the active-speaker crossover's concern | accepted |
| [0261](0261-the-grouping-and-dac-content-rings-are-128-frame-16-slot-s16-and-governed.md) | The grouping and dac-content rings are 128-frame, 16-slot, S16, and governed | accepted |
| [0262](0262-the-fifo-leg-and-the-snd-aloop-pairing-gate-retire-without-a-metal-run.md) | The FIFO leg and the snd-aloop pairing gate retire without a metal run | amended by 0273 |
| [0264](0264-the-camilla-recovery-is-evidence-and-one-bounded-restart.md) | The Camilla recovery is evidence and one bounded restart | accepted |
| [0269](0269-the-outputd-failure-reconciler-parks-on-exit-78-and-rate-limits-one-pass-per-window.md) | The outputd failure reconciler parks on exit 78 and rate-limits one pass per window | superseded by 0409 |
| [0273](0273-a-graph-naming-the-retired-snd-aloop-lane-is-refused-not-preserved.md) | A graph naming the retired snd-aloop lane is refused, not preserved | accepted |
| [0281](0281-renderer-ingress-is-aloop-lanes-plus-usb-direct-capture.md) | Renderer ingress is snd-aloop lanes plus USB direct capture — nothing else | accepted |
| [0282](0282-the-pre-mix-lives-in-fan-in.md) | The pre-mix lives in fan-in, because CamillaDSP captures one device | accepted |
| [0409](0409-outputds-stop-hook-only-records-the-park.md) | outputd's stop hook only records the park: on exit 78 it writes the park record and runs or starts no reconcile pass (its inline pass could never write `/etc` inside outputd's sandbox) | accepted |

## Volume & hearing

| ADR | Decision | Status |
|---|---|---|
| [0004](0004-duck-release-algebra-and-reference.md) | The duck release algebra — `min(reference, current + own depth)`, and the reference is a reader | amended by 0375 |
| [0121](0121-preference-boosts-boost-room-boosts-are-compensated.md) | Preference boosts boost; room-correction boosts are headroom-compensated | room rule superseded by 0385 (active path) and 0399 (passive path) |
| [0176](0176-the-airplay-sender-slider-is-not-a-control-surface.md) | The AirPlay sender slider is not a control surface — AirPlay 2 took the back-channel away | accepted |
| [0177](0177-duck-ownership-is-asked-of-the-owner-never-inferred-from-a-db-gap.md) | Duck ownership is asked of the owner, never inferred from a dB gap | superseded by 0376 |
| [0206](0206-the-airplay-sender-slider-is-an-inbound-control-surface.md) | The AirPlay sender slider is an inbound control surface — shairport's volume hook drives the master fader | accepted |
| [0211](0211-a-live-eq-edit-ducks-only-when-camilladsp-rebuilds.md) | A live EQ edit ducks only when CamillaDSP rebuilds | accepted |
| [0213](0213-the-reconciler-asks-the-dsp-writer-lock-before-it-corrects-the-fader.md) | The reconciler asks the DSP writer lock before it corrects the fader | amended by 0368, 0375 |
| [0313](0313-the-camilla-controller-refuses-a-graph-that-breaks-the-hearing-ceiling.md) | The CamillaController refuses a graph that breaks the hearing ceiling | accepted; its unreadable-path clause superseded by 0452 |
| [0368](0368-the-volume-floor-audition-holds-the-dsp-writer-lock.md) | The volume-floor audition holds the DSP writer lock, so the reconciler has no quiet carve-out | accepted; decision 3 amended by 0455 |
| [0375](0375-the-volume-owner-arbitrates-levels-only.md) | The volume owner arbitrates levels only; the graph-swap duck stays outside it | accepted |
| [0376](0376-nothing-locks-camilla-during-a-voice-session.md) | Nothing locks Camilla during a voice session, so there is no duck lock to ask about | accepted; its session hold superseded by 0455 |
| [0399](0399-the-passive-stereo-prefix-charges-the-room-chains-netted-peak.md) | The passive stereo prefix charges the room chain's netted peak: `room_headroom` is `headroom_charge_db` of the louder room chain's peak, read numpy-free by the one Peaking-cascade function the room-off rise also reads, and the charge rule moves to `jasper/platform/biquad.py` | accepted |
| [0452](0452-the-path-door-refuses-a-graph-file-it-cannot-read.md) | The path door refuses a graph file it cannot read: `set_config_file_path` and `dsp_apply`'s apply gate refuse a graph file they cannot read or decode with `VolumeLimitViolation` code `volume_limit_missing`, because CamillaDSP runs as root and could load a file the door never checked | accepted |

## Local sources & renderers

| ADR | Decision | Status |
|---|---|---|
| [0107](0107-usb-gadget-audio-has-one-capture-pipeline.md) | USB gadget audio has one capture pipeline, and no hidden fallback | amended by 0281 |
| [0108](0108-a-latency-claim-is-earned-by-a-measured-artifact.md) | A low-latency route claim is earned by a measured artifact, never by configuration | amended by 0185 |
| [0109](0109-the-combo-host-clock-servo-observes-resampler-correction.md) | The combo host-clock servo observes resampler correction, not gadget fill | amended by 0250, 0314 |
| [0118](0118-the-airplay-latency-offset-is-derived-never-hand-set.md) | The AirPlay backend latency offset is derived from the live chain, never hand-set | accepted |
| [0119](0119-dlna-is-the-phone-casting-surface.md) | DLNA/UPnP is the phone-casting surface; Google Cast is closed | accepted |
| [0147](0147-one-source-coordinator-with-three-appliers-no-lifecycle-daemon.md) | The local-source lifecycle is one coordinator with three appliers — no resident daemon, no plugin API | accepted |
| [0148](0148-every-source-unit-re-reads-canonical-intent-at-its-own-start-boundary.md) | Every source-owned unit re-reads canonical intent at its own start boundary; derived enablement is never household preference | superseded by 0221 |
| [0149](0149-a-blocking-unit-start-client-waits-past-pid-1s-legal-maximum.md) | A blocking unit-start client waits past PID 1's legal maximum, not a generic ceiling | accepted |
| [0150](0150-source-adapters-hint-the-mux-reconciler-decides.md) | Source adapters hint; the mux reconciler decides | accepted |
| [0151](0151-a-new-source-is-camilla-master-until-it-proves-an-observable-volume-surface.md) | A new source is Camilla-master until it proves an observable volume surface | accepted |
| [0185](0185-latency-is-monitored-and-adapted-never-certified.md) | Latency is monitored and adapted, never certified | accepted; its "Measured, on demand" bullet superseded by 0453 |
| [0191](0191-usb-transport-is-not-gated-on-derived-state.md) | USB transport is not gated on derived state | accepted |
| [0205](0205-the-airplay-offset-ledger-is-four-terms-not-three.md) | The AirPlay offset ledger is four terms, not three | amended by 0266 |
| [0221](0221-source-start-gates-are-marker-files-published-by-the-coordinator.md) | Source start gates are marker files published by the coordinator | accepted |
| [0250](0250-the-host-clock-dll-block-is-deleted-not-ticked.md) | The host-clock `dll` block is deleted, not ticked | accepted |
| [0314](0314-the-host-clock-has-one-correction-observable.md) | The host clock has one correction observable | accepted |
| [0254](0254-runtime-buffers-are-bounded-and-drop-and-count.md) | Runtime buffers are bounded and drop-and-count | amended by 0266 |
| [0266](0266-fan-in-publishes-only-evidence-that-has-a-reader.md) | Fan-in publishes only evidence that has a reader | accepted |
| [0275](0275-usb-buffer-motion-is-separate-from-clock-correction.md) | USB buffer motion is separate from clock correction | amended by 0276 |
| [0276](0276-usb-buffer-acquisition-overlaps-the-timing-check.md) | USB buffer acquisition overlaps the timing check | accepted |
| [0279](0279-airplay-session-release-belongs-to-source-takeover.md) | AirPlay session release belongs to source takeover | accepted |

## Multiroom & grouping

| ADR | Decision | Status |
|---|---|---|
| [0110](0110-buy-the-sync-engine-one-stream-leader-bakes.md) | Buy the sync engine — one stereo stream, leader bakes, receivers pick a channel | accepted |
| [0111](0111-one-fixed-leader-no-election.md) | One fixed, config-declared leader per bond — no election | accepted |
| [0112](0112-assistant-audio-never-rides-the-synced-stream.md) | Assistant audio never rides the synced stream; a bonded member mixes its own, post-round-trip | accepted |
| [0113](0113-the-leader-self-loop-is-never-a-single-point-of-failure.md) | The leader's self-loop is never a single point of failure for its own music | accepted |
| [0218](0218-rate-adjust-follows-the-sink.md) | `enable_rate_adjust` follows the sink, not grouping membership | accepted |

## Voice loop & providers

| ADR | Decision | Status |
|---|---|---|
| [0115](0115-provider-truncation-is-driven-by-the-playout-ledger.md) | Provider truncation is driven by the local playout ledger | accepted |
| [0116](0116-smart-home-relays-through-has-conversation-api.md) | Smart-home control relays through Home Assistant's conversation API, not MCP | accepted |
| [0117](0117-consequential-actions-confirm-only-inside-the-taint-window.md) | A consequential Home Assistant action confirms only inside the untrusted-content window | accepted |
| [0155](0155-per-tool-conditional-rules-live-in-the-tool-description.md) | Per-tool conditional rules live in the tool's model-facing description, never in the system prompt | accepted |
| [0156](0156-the-gemini-system-instruction-token-ceiling-is-folklore.md) | The ~500-token Gemini system-instruction ceiling is folklore — trim for adherence and cost, never for resumption | accepted |
| [0157](0157-untrusted-tool-text-is-fenced-and-consequential-actions-are-confirmed.md) | Untrusted tool-result text is fenced and consequential actions are confirmed — two layers, neither sufficient alone | accepted |
| [0158](0158-per-provider-prompt-divergence-is-a-shared-base-plus-an-additive-delta.md) | Per-provider prompt divergence is a shared base plus an additive delta, never separate prompts | accepted |
| [0159](0159-a-provider-failure-never-falls-back-to-another-provider.md) | A provider failure never falls back to another provider — the speaker says it cannot reach the cloud and stays put | accepted |
| [0160](0160-the-model-catalog-is-curated-metadata-not-a-runtime-allow-list.md) | The model catalog is curated metadata, not a runtime allow-list | accepted |
| [0161](0161-an-unpriced-model-costs-zero-and-says-so.md) | An unpriced model costs zero and says so — a rate is never inferred | accepted |
| [0162](0162-the-pre-response-idle-anchor-stays-turn-open.md) | The pre-response idle anchor stays turn-open; a new endpointer derives its own bound instead | accepted |
| [0165](0165-the-active-voice-provider-lives-in-one-file-and-unconfigured-parks.md) | The active voice provider lives in exactly one file, has no default, and an unconfigured speaker parks | superseded by 0293 |
| [0166](0166-a-resumption-handle-is-dropped-on-the-first-failure.md) | A session-resumption handle is dropped on the first failure of any kind | accepted |
| [0167](0167-each-transit-network-is-its-own-provider-module.md) | Each transit network is its own provider module | accepted |
| [0168](0168-voice-model-rates-are-entered-by-hand-never-fetched.md) | Voice-model rates are entered by hand, never fetched | accepted |
| [0215](0215-a-broken-cloud-connection-is-announced-once-and-only-when-a-human-must-act.md) | A broken cloud connection is announced once, and only when a human must act | accepted |
| [0238](0238-the-first-provider-connect-is-one-attempt-and-every-retry-is-the-supervisors.md) | The first provider connect is one attempt, and every retry is the supervisor's | accepted |
| [0290](0290-followup-windows-belong-to-the-voice-host.md) | Follow-up windows belong to the voice host | amended by 0292, 0320 |
| [0291](0291-research-feature-deleted.md) | The background research feature is deleted — the provider model answers, and searches natively | accepted |
| [0292](0292-followup-windows-are-provider-owned.md) | Follow-up windows are provider-owned | accepted |
| [0293](0293-the-no-provider-park-is-owned-by-the-voice-daemon.md) | The no-provider park is owned by the voice daemon — jasper-aec-reconcile no longer disables jasper-voice on that axis | accepted |
| [0294](0294-interruptible-seam-is-exclusive-to-host-reconciled-adapters.md) | The `Interruptible` seam is exclusive to host-reconciled adapters | accepted; amended by 0456 stage 2 (#6370) |

## Wake, mic & AEC

| ADR | Decision | Status |
|---|---|---|
| [0102](0102-mic-transport-is-udp-localhost.md) | The bridge→voice microphone transport is UDP localhost, not a second snd-aloop card | accepted |
| [0106](0106-a-verification-artifact-is-never-migrated-in-place.md) | A verification artifact's identity is never migrated in place — a changed edge re-measures | amended by 0190, 0448 |
| [0127](0127-wake-arbitration-is-hubless-and-costs-a-solo-speaker-nothing.md) | Wake arbitration is hubless, and costs a solo speaker nothing | accepted |
| [0128](0128-peering-fails-open-so-arbitration-can-never-silence-a-speaker.md) | Peering fails open, so arbitration can never silence a speaker | accepted |
| [0129](0129-wake-models-are-trained-per-leg-against-the-chain-they-run-on.md) | Wake models are trained per leg, against the chain that leg runs on | accepted |
| [0130](0130-nothing-gets-veto-power-upstream-of-the-wake-or-gate.md) | Nothing gets veto power upstream of the wake OR-gate | accepted |
| [0131](0131-the-wake-training-experiment-commits-its-revert-bars-in-advance.md) | The wake-training experiment commits its revert bars in advance | accepted |
| [0132](0132-the-wake-or-gate-fires-now-and-the-false-positive-cost-is-measured.md) | The wake OR-gate fires now; the false-positive cost is measured, not pre-empted | amended by 0450; partly superseded by 0458 |
| [0133](0133-wake-event-rows-are-permanent-and-the-audio-is-a-small-ring.md) | Wake-event rows are permanent; the wake-event audio is a small ring | accepted |
| [0134](0134-wake-labelling-is-post-hoc-never-real-time.md) | Wake labelling is post-hoc, never real-time | accepted |
| [0135](0135-corpus-quality-analysis-ranks-for-review-it-never-rejects-a-clip.md) | Corpus quality analysis ranks clips for review; it never rejects one | accepted |
| [0136](0136-waveform-fusion-must-beat-score-fusion-before-it-is-a-candidate.md) | Waveform fusion must beat score fusion before it is a candidate | accepted |
| [0137](0137-wake-training-data-prep-is-a-chain-of-hash-bound-stages-none-of-which-trains.md) | Wake-training data prep is a chain of hash-bound stages, none of which trains | accepted |
| [0138](0138-household-audio-leaves-the-house-only-on-explicit-consent.md) | Household audio leaves the house only on explicit consent | accepted |
| [0139](0139-the-voice-input-gate-is-one-reconciler-owned-negative-marker.md) | The voice-input gate is one reconciler-owned negative marker | accepted |
| [0140](0140-a-missing-microphone-degrades-aec-never-output.md) | A missing microphone degrades AEC, never output | accepted |
| [0142](0142-the-ble-connection-event-reservation-is-re-requested-never-watched.md) | The BLE connection-event reservation is re-requested, never watched | accepted |
| [0152](0152-local-silero-on-the-aec-stream-is-the-endpointer-server-vad-stays-off.md) | Local Silero on the AEC stream is the endpointer; provider server VAD stays off | accepted |
| [0153](0153-failure-cues-are-pre-rendered-and-content-addressed-never-streamed.md) | Failure cues are pre-rendered and content-addressed on disk, never streamed at play time | accepted |
| [0154](0154-reactive-cues-never-cool-down-proactive-cues-are-rate-limited.md) | Reactive cues never cool down; proactive cues are rate-limited | amended by 0215 |
| [0170](0170-a-selectable-audio-input-profile-owns-its-whole-wake-leg-set.md) | A selectable audio-input profile owns its whole wake-leg set | superseded by 0458 |
| [0190](0190-chip-aec-identity-keys-only-physics.md) | Chip-AEC alignment identity compares only physics | amended by 0223 |
| [0217](0217-a-streambox-runs-the-assistant-only-while-a-mic-bearing-remote-is-paired.md) | A streambox runs the assistant only while a mic-bearing remote is paired | amended by 0363, 0372 |
| [0223](0223-a-moved-reference-queue-is-what-k-absorbs.md) | A moved reference queue is what K absorbs, not a staleness signal | accepted |
| [0224](0224-the-aec-bridge-starts-on-a-reconciler-published-ready-marker.md) | The AEC bridge starts on a reconciler-published ready marker | RestartSec superseded by 0267 |
| [0239](0239-the-voice-daemon-not-jasper-control-plays-the-mic-loss-cue-at-shutdown.md) | The voice daemon plays the mic-loss cue at shutdown; jasper-control has no player | amended by 0240 |
| [0240](0240-mic-absence-reason-is-a-code-vocabulary.md) | The voice-input-absent marker's `reason=` is a closed code vocabulary; `detail=` carries the prose | accepted |
| [0244](0244-the-server-vad-path-is-deleted-not-kept-as-a-knob.md) | The server-VAD path is deleted, not kept as a knob | amended by 0294 |
| [0246](0246-arbitration-is-the-whole-of-peering.md) | Arbitration is the whole of peering | accepted |
| [0267](0267-the-aec-bridge-restart-ladder-matches-controls.md) | The AEC bridge's restart ladder matches control's | accepted |
| [0450](0450-the-xvf3800-chip-is-the-only-echo-canceller.md) | The XVF3800 chip is the only echo canceller: any 6-channel XVF with a beam plan runs chip AEC whatever the output DAC; K is banked, else shipped, else the default delay, disclosed `disclosed_stale`; an unproven delay is never a park and never another engine; a chip fault with the mic present and any other mic run direct, disclosed | accepted |

## Control plane, state & observability

| ADR | Decision | Status |
|---|---|---|
| [0103](0103-config-apply-restarts-clear-the-flap-counter.md) | A deliberate config-apply restart clears `NRestarts`, and that erasure is accepted | accepted |
| [0104](0104-per-daemon-memory-caps-stay-deferred.md) | Per-daemon memory caps and systemd-oomd stay deferred until a named trigger fires | accepted |
| [0143](0143-observability-has-three-planes-and-debug-verbosity-is-additive-only.md) | Observability has three planes, and debug verbosity is additive only | accepted |
| [0144](0144-diagnostics-leave-the-box-over-ssh-not-over-the-lan.md) | Diagnostics leave the box over SSH, not over the LAN | accepted |
| [0146](0146-userspace-liveness-is-two-software-layers-and-three-deferred-dials.md) | Userspace liveness is two software layers, and three deferred dials | accepted |
| [0225](0225-accessory-bridges-share-one-interpreter.md) | Accessory bridges share one interpreter | amended by 0372 |
| [0233](0233-one-reader-per-fact-two-surfaces-one-doctor.md) | One reader per fact, two surfaces, one doctor | rule 2 `/state` superseded by 0270, rule 3 amended by 0270 |
| [0243](0243-a-secret-is-replaced-whole-by-one-redactor-per-language.md) | A secret is replaced whole, by one redactor per language | accepted |
| [0245](0245-state-audio-graph-section-deleted.md) | `/state.audio_graph` section deleted | accepted |
| [0251](0251-jasper-control-parks-on-a-bind-failure.md) | jasper-control parks on a bind failure instead of rebooting the box | accepted |
| [0270](0270-state-is-the-daemons-posture-and-a-health-fact-is-a-snapshot.md) | `/state` is the daemon's posture, and a health fact is a snapshot | accepted |
| [0271](0271-jasper-heal-is-a-control-supervisor-that-observes-before-it-acts.md) | jasper-heal is a control supervisor that observes before it acts | superseded by 0349 |
| [0349](0349-jasper-heal-is-deleted.md) | jasper-heal is deleted | accepted |
| [0350](0350-agents-change-settings-through-the-owner-function-and-jasper-settings.md) | Agents change settings through the owner function and `jasper-settings` | accepted |
| [0372](0372-a-remote-mic-is-armed-only-after-its-adapter-runs.md) | A remote mic is armed only after its adapter runs | accepted |
| [0451](0451-the-lan-is-the-trust-boundary.md) | The LAN is the trust boundary: no login, no control token; the Host / Origin / Fetch-Metadata guard and wizard CSRF stay, and a paired speaker's `/grouping/set` keeps the household credential | accepted |

## Web & UI

| ADR | Decision | Status |
|---|---|---|
| [0120](0120-one-management-frontend-gated-by-capability.md) | One management frontend for every install profile, gated by capability | accepted |
| [0171](0171-rarely-viewed-dashboard-probes-run-in-short-lived-child-processes.md) | Rarely-viewed dashboard probes run in short-lived child processes | accepted |
| [0187](0187-park-presentation-is-the-system-screen-only.md) | Park presentation is the system screen, not a banner | accepted |
| [0253](0253-web-ia-manifest-and-url-policy.md) | Web IA — manifest ownership, hub scope, and URL-move policy | §7 amended by 0268 |
| [0268](0268-the-conf-parity-exception-set-lives-in-the-test.md) | The conf-parity exception set lives in the test | accepted |

## Tuning & measurement

| ADR | Decision | Status |
|---|---|---|
| [0002](0002-measure-again-discriminator.md) | "Would measuring again plausibly fix it?" separates a capture defect from a description of the world | accepted |
| [0003](0003-prediction-gate-frame.md) | A gate's two terms must be the same instrument at the same position — the prediction gate's frame | accepted |
| [0005](0005-fader-bound-asymmetric-record-point.md) | A fader position tracked across a fallible write is a LOWER BOUND, recorded on an asymmetric point | accepted |
| [0006](0006-staged-walk-refuses-the-open.md) | A staged request the session cannot honour refuses the open — it never degrades to a different session | superseded by 0297 |
| [0007](0007-refuse-dont-mislead-when-begins-are-gated.md) | Refuse, don't mislead — a gated session never prompts a pose its mover cannot reach | accepted |
| [0008](0008-every-begin-is-gated-no-release-order-coupling.md) | Every begin is gated, including the on-axis ones — and a gated shape may not introduce release-order coupling | accepted |
| [0009](0009-measurement-volume-hold-is-not-gated-on-observation.md) | The measurement-volume hold is the safety ledger's integrity, not forensics — it is never gated on a diagnostics flag | accepted |
| [0010](0010-candidate-build-commits-nothing.md) | A candidate build commits nothing — and the accountability gate lives outside the builder | accepted |
| [0011](0011-prescription-is-never-inherited.md) | A prescription is one round's explicit instruction — never inherited, and validated against its own round's corner | accepted |
| [0012](0012-design-axis-is-a-member-of-the-walk.md) | The design axis is a MEMBER of the post-apply walk, not just the anchor in front of it | accepted |
| [0013](0013-poses-are-absolute-and-the-actor-is-the-microphone.md) | Every prompted pose is ABSOLUTE, measured from the mark — and the actor is the microphone | accepted |
| [0014](0014-speculative-work-may-never-apply.md) | Speculative background work may never apply — and its failure is a non-event, never a capture failure | accepted |
| [0015](0015-only-an-accepted-verdict-grades-the-round.md) | Only an accepted verdict grades the round — a session ending on a terminal rejection writes no receipt | accepted |
| [0016](0016-reference-mark-is-an-identity-not-a-coordinate.md) | The reference mark is a stable identity, not a coordinate — and it has exactly one owner | accepted |
| [0017](0017-retention-keeps-the-raw-capture.md) | Position retention keeps the RAW capture, never a derived summary — and the fail-soft boundary sits at the caller | accepted |
| [0018](0018-bass-extension-stays-parked.md) | `jasper/bass_extension/` stays PARKED — neither wired up nor deleted | superseded by 0257 |
| [0019](0019-declared-metadata-gap-never-refuses-a-session.md) | A declared-metadata gap on an optional surface never refuses the session — it degrades to the default | accepted |
| [0179](0179-the-tuning-engines-seams-are-async-and-a-release-completes-before-cancellation-propagates.md) | The tuning engine's seams are async, and a release completes before cancellation propagates | accepted |
| [0180](0180-the-alignment-trust-floor-discloses-it-does-not-refuse.md) | The alignment trust floor discloses; it stopped refusing at the nanny burn-down | accepted |
| [0181](0181-the-ripple-disclosure-corpus-is-thirteen-captures-counted-once.md) | The ripple disclosure's corpus is thirteen captures, counted in one place | accepted |
| [0182](0182-the-verify-pilot-transfer-ceiling-rests-on-one-clean-session.md) | The VERIFY pilot-transfer ceiling rests on one clean multi-attempt session | superseded by 0415 |
| [0183](0183-the-verify-repeat-floor-is-twice-a-measured-consecutive-pair-p95.md) | The VERIFY repeat floor is twice a measured consecutive-pair p95 | accepted |
| [0188](0188-wired-first-measurement-relay-parked.md) | Wired-first measurement; relay parked | §§2–3 superseded by 0222, §1 amended by 0296 |
| [0192](0192-the-campaign-is-the-validation.md) | The campaign is the validation | §3 superseded in part by 0360; §2 superseded by 0416 |
| [0193](0193-the-audition-door-is-a-runtime-only-swap.md) | The audition door is a runtime-only swap | accepted |
| [0194](0194-the-flat-spec-frame-and-its-ceiling.md) | The flat-spec reference is the low-mid band, and the graded ceiling follows the microphone | accepted |
| [0195](0195-a-rebuild-that-knows-less-is-not-a-supersede.md) | A rebuild that knows less is not a supersede | superseded by 0312 |
| [0196](0196-the-commissioning-record-read-path-takes-no-lock.md) | The commissioning record's read path takes no lock, and says what it found | superseded by 0288 |
| [0197](0197-the-commissioning-capture-stack-is-deleted.md) | The commissioning capture stack is deleted | superseded by 0288 |
| [0198](0198-the-unwired-engine-verb-half-is-deleted.md) | The unwired engine verb half is deleted | ledger lines superseded by 0410 |
| [0200](0200-the-measurement-toolbox-is-microphone-only.md) | The measurement toolbox is microphone-only | point 3 amended by 0360 |
| [0201](0201-fdw-stays-out-of-the-correction-path-funded-as-diagnostic-evidence.md) | FDW stays out of the correction path; funded as diagnostic evidence | accepted |
| [0202](0202-audibility-weighted-co-metrics-beside-the-band-grade.md) | Audibility-weighted co-metrics beside the band grade | accepted |
| [0203](0203-the-incumbent-tune-retires-recommissioning-is-structure-first.md) | The incumbent tune retires; recommissioning is structure-first | accepted |
| [0204](0204-per-tool-contracts-live-in-the-tool-the-operator-surface-is-tiered.md) | Per-tool contracts live in the tool; the operator surface is tiered | §1-§2 amended by 0393; §3-§4 superseded by 0460; §3 also by 0463 |
| [0207](0207-tier-1-prescription-bounds-demote-a-cut-is-the-prescribers-to-spend.md) | Tier-1 prescription bounds demote — a cut is the prescriber's to spend | amended by 0367; §3 emitter count lockstep and blend filter-outside-region bar superseded by 0461 |
| [0208](0208-the-correction-observable-subtracts-the-cushion-decay-demand.md) | The correction observable subtracts the cushion-decay demand | superseded by 0275 |
| [0209](0209-the-quieter-direction-relaxer-follows-the-claim-not-the-verdict-name.md) | The quieter-direction relaxer follows the claim, not the verdict name | accepted |
| [0210](0210-polarity-has-two-frames-and-one-conversion-owner.md) | Polarity has two frames, and one conversion owner | accepted |
| [0212](0212-way-1-reuses-the-existing-layers-it-does-not-fork-them.md) | Way-1 reuses the existing layers; it does not fork them | base-trim refusal and journal line superseded by 0418 |
| [0214](0214-a-raised-cushion-target-is-a-declared-window-not-a-measurement.md) | A raised cushion target is a declared window, not a measurement | amended by 0250, 0275, superseded by 0272 |
| [0216](0216-curve-slots-are-fixed-so-a-quiet-save-takes-the-live-edit-path.md) | Curve slots are fixed, so a quiet save takes the live-edit path | accepted |
| [0219](0219-a-durable-save-that-moves-only-a-trim-writes-in-place.md) | A durable save that moves only a trim writes in place | accepted |
| [0222](0222-the-relay-is-deleted-the-wired-microphone-is-the-only-capture-path.md) | The relay is deleted; the wired microphone on jts.local is the only capture path | amended by 0255 |
| [0230](0230-the-summed-graph-commissioning-lane-is-deleted.md) | The summed-graph commissioning lane is deleted | accepted |
| [0237](0237-a-tuning-tools-stdout-is-its-answer.md) | A tuning tool's stdout is its answer | amended by 0356 |
| [0255](0255-every-product-measures-through-the-wired-microphone.md) | Every product measures through the wired microphone | accepted |
| [0256](0256-the-room-ceiling-follows-the-applied-tunes-trusted-floor-and-room-correction-is-per-cabinet.md) | The room ceiling follows the applied tune's trusted floor, and room correction is per cabinet | §4 seat default amended by 0260, §2 cut cap amended by 0343, §2 trend amended by 0421; §4 superseded by 0461 |
| [0257](0257-bass-extension-resumes-rebased-on-wired-capture-and-validated-in-room-below-the-ceiling.md) | Bass extension resumes, rebased on wired capture and validated in-room below the ceiling | §1 amended by 0259, §3 superseded by 0260 |
| [0258](0258-the-topology-vocabulary-is-sides-by-driver-roles-and-cardioid-is-a-variant-of-the-bass-role.md) | The topology vocabulary is sides × driver roles, and cardioid is a variant of the bass role | accepted |
| [0259](0259-room-correction-and-bass-extension-are-layers-of-the-one-tuning-toolbox.md) | Room correction and bass extension are layers of the one tuning toolbox | §4 amended by 0265, §1 superseded by 0303 |
| [0260](0260-poses-are-flexible-and-categorized-and-bass-extension-has-no-nearfield-rung.md) | Poses are flexible and categorized, and bass extension has no nearfield rung | amended by 0277, 0278, 0360; §4 superseded by 0366; §3's seat fit and protection ladder superseded in part by 0429; §3's rung clauses superseded by 0431 |
| [0277](0277-the-seat-cloud-adds-eleven-positions-without-renaming-saved-cubes.md) | The seat cloud adds eleven positions without renaming saved cubes | amended by 0366 |
| [0263](0263-a-ring-ended-camilladsp-graph-takes-the-ring-geometry.md) | A ring-ended CamillaDSP graph takes the ring geometry | accepted |
| [0274](0274-frequency-charts-share-display-preparation.md) | Frequency charts share display preparation | accepted |
| [0265](0265-the-mic-calibration-door-is-a-cli-verb-and-the-daemons-root-mounted-routes-are-gone.md) | The mic calibration door is a CLI verb; the daemon's root-mounted routes are gone | accepted |
| [0278](0278-measurement-purpose-is-independent-of-position.md) | Measurement purpose is independent of position | amended by 0360 |
| [0272](0272-the-decay-snap-lever-is-removed-so-the-cushion-hold-is-not-hardware-provable.md) | The DECAY_SNAP lever is removed, so the cushion hold is not hardware-provable | accepted |
| [0283](0283-camilladsp-starts-only-on-a-graph-proved-against-its-own-topology.md) | CamillaDSP starts only on a graph proved against its own topology | amended by 0349 |
| [0284](0284-audits-are-frozen-reports-and-issues-are-the-ledger.md) | Audits are frozen reports; issues are the ledger | accepted |
| [0285](0285-wake-detection-is-off-for-the-whole-measurement-hold.md) | Wake detection is off for the whole measurement hold | amended by 0305 |
| [0286](0286-installation-context-guides-bass-trials.md) | Installation context guides bass trials | accepted |
| [0287](0287-native-bass-range-is-not-a-driver-limit.md) | Native bass range is not a driver limit | accepted |
| [0288](0288-the-v1-commissioning-lane-is-deleted.md) | The v1 commissioning lane is deleted | accepted |
| [0296](0296-one-executor-lives-in-the-daemon.md) | One executor lives in the daemon; every mover is a client of one gate | `jasper-measure` paragraph superseded by 0342 |
| [0297](0297-the-plan-is-posted-in-the-run-body.md) | The plan is posted in the run body; the staged spool is deleted | accepted |
| [0298](0298-tiers-and-stages-retire.md) | Tiers and stages retire; the program registry is the only pose vocabulary | amended by 0366 |
| [0299](0299-one-evidence-manifest-per-run.md) | One evidence manifest per run, written by the executor | per-take content list superseded by 0395 |
| [0300](0300-one-fault-registry.md) | One fault registry: code, household copy, next action, retriable | accepted |
| [0301](0301-an-intact-trial-capture-is-the-measured-requirement.md) | The listening flag retires; an intact trial capture is the measured requirement; verification is advice | accepted |
| [0302](0302-the-speaker-program-is-explicit.md) | The Speaker program is explicit | accepted |
| [0303](0303-a-trial-plays-the-candidate-as-composed.md) | A trial plays the candidate as composed; the layer order is speaker → room → bass; the composer owns inherit/clear semantics | accepted; line 19 superseded in part by 0436 (a rear trial plays bass and room off) |
| [0304](0304-the-bass-level-axis-is-fixed-level-windows.md) | Level windows | superseded by 0311 |
| [0305](0305-the-measurement-hold-spans-a-whole-run.md) | The measurement hold spans a whole run from the mover's join | accepted |
| [0306](0306-one-auto-level-tool-levels-a-session-once.md) | One auto-level tool levels a session once | superseded by 0403 |
| [0307](0307-only-a-measured-excess-boost-acts.md) | Only a measured excess-boost finding acts | accepted |
| [0308](0308-the-leveling-verb-levels-with-the-measurement-sweep.md) | The leveling verb levels with the measurement sweep | amended by 0309, 0310 |
| [0309](0309-the-level-statistic-is-the-loudest-half-second.md) | The level statistic is the loudest half-second | accepted |
| [0310](0310-leveling-converges-on-two-in-band-readings.md) | Leveling converges on two consecutive in-band readings | accepted |
| [0311](0311-a-run-plays-at-one-session-level.md) | One run, one level | accepted |
| [0312](0312-the-ladder-has-no-rebuild-to-compare.md) | The ladder has no rebuild to compare | accepted |
| [0316](0316-rear-woofer-outputs-have-a-physical-variant-identity.md) | Rear woofer outputs have a physical variant identity | accepted |
| [0317](0317-wall-placement-starts-at-the-cabinet-back.md) | Wall placement starts at the cabinet back | `front_wall_m` reading superseded by 0388; the advisory-only front distance amended by 0427; line 27's no-gap-to-delay rule superseded by 0425 |
| [0318](0318-rear-calibration-separates-acoustic-targets-from-electrical-settings.md) | Rear calibration separates acoustic targets from electrical settings | lines 22–23's no-inference rule and the diagnostic seed superseded by 0425 |
| [0319](0319-timing-measured-once-with-confidence.md) | Timing is measured once with confidence | reset rule amended by 0345 |
| [0320](0320-live-hangup-is-one-silence-window.md) | Live hang-up is one silence window | amended by 0321 |
| [0321](0321-live-first-answer-wait-is-separate-from-followup.md) | Live first-answer wait is separate from follow-up | accepted |
| [0322](0322-rear-calibration-is-a-candidate-section.md) | Rear calibration is a candidate section, spliced ahead of the role chain | headroom amended by 0324 |
| [0323](0323-speaker-setup-binds-by-driver-computes-on-read.md) | Speaker setup binds a pasted reply by driver, computes the safety profile on read, and builds the crossover preview on request | accepted |
| [0324](0324-cardioid-headroom-is-the-stages-evaluated-peak.md) | The cardioid headroom charge is the stage's evaluated peak | charge decision superseded by 0385 |
| [0325](0325-rear-program-compares-measured-symptoms-and-previews-by-superposition.md) | The rear program compares measured symptoms and previews by superposition | §3's composed pair candidate superseded by 0386; §2's headroom-change figure by 0396 |
| [0326](0326-rear-stage-may-boost-within-the-headroom-charge.md) | The rear stage may boost, bounded, because the headroom charge pays for it | rear-weight sentence amended by 0327; the `headroom_charge_db` disclosure superseded by 0396 |
| [0327](0327-rear-weight-is-a-boost-on-both-rear-branches.md) | The rear weight is a boost on both rear branches, never front attenuation | accepted |
| [0328](0328-the-measurement-band-is-the-audio-band.md) | The measurement band is the audio band; the only protective band edge is a high-frequency driver's floor | accepted |
| [0329](0329-cardioid-on-off-is-an-audition-layer.md) | Cardioid on/off for listening is an audition layer: the rear mutes in the running graph only, switched in place, loudness-matched by attenuation only | the level match's `+ relative_charge` term superseded by 0396 |
| [0330](0330-speaker-setup-resolves-inputs-on-the-server.md) | The server resolves speaker setup inputs | role-only legacy authority superseded by 0379 |
| [0331](0331-applied-tune-reads-use-the-saved-artifact.md) | Applied tune reads use the saved artifact | EQ status dry-run superseded by 0332 |
| [0332](0332-eq-status-checks-inputs-without-building-dsp.md) | EQ status checks inputs without building DSP | accepted |
| [0333](0333-live-followup-counts-from-audible-playout.md) | Live follow-up counts from audible playout | accepted |
| [0335](0335-dynamic-bass-reduction-is-common-across-the-cardioid-pair.md) | Dynamic-bass reduction is common across a cardioid pair: one detector on the front lane, one gain on both lanes | accepted |
| [0336](0336-the-seat-trial-judges-rear-and-room-from-the-same-seat-takes.md) | The seat trial judges rear and room from the same seat takes | amended by 0383; its no-rank rule amended by 0401 (predicted corners); its `rear/seat` purposes and room-fit consequence superseded by 0436 |
| [0337](0337-conversation-history-is-local-opt-in-native-text.md) | Conversation history is local, opt-in native text | accepted |
| [0338](0338-tools-share-one-boundary-and-defer-untrusted-distribution.md) | Tools share one boundary and defer untrusted distribution | accepted |
| [0339](0339-declared-topology-and-observed-hardware-have-separate-owners.md) | Declared topology and observed hardware have separate owners | accepted |
| [0340](0340-microphone-absence-is-silent.md) | Microphone absence is silent | accepted |
| [0341](0341-fit-repeat-spread-comes-from-the-rounds-mark-pairs.md) | Fit repeat spread comes from the round's mark pairs | accepted; supersedes repeat-floor authority in 0192 and 0302 |
| [0342](0342-one-measurement-path.md) | One measurement path; `jasper-measure` is retired | accepted |
| [0343](0343-the-room-cut-floor-is-a-disclosure-not-a-refusal.md) | The room cut floor is a disclosure, not a refusal: a cut past the spread-derived floor carries `cut_beyond_spread_db` | accepted; §3 superseded by 0461 |
| [0344](0344-every-round-view-answer-carries-one-envelope.md) | Every round-view answer carries one envelope: `view`, `schema`, `subject` and `parameters` | §1's home and scope and §4's `ANSWER_SCHEMAS` clause superseded by 0387; §3 amended by 0389 for the `jasper-round` action verbs |
| [0345](0345-a-timing-reading-that-is-not-comparable-never-asks-for-a-reset.md) | A timing reading that is not comparable never asks for a reset; the timing take plays the front drivers only | §1's rear-headroom fold superseded by 0385; its `entry_grade` note by 0390 |
| [0346](0346-analysis-views-never-write-a-rounds-evidence.md) | Analysis views never write a round's evidence: `packet_fingerprint` skips `derived_views` | §3 superseded by 0371; its rejected bank-time H2/H3 reading superseded by 0394 |
| [0352](0352-the-shaped-bass-boost-is-a-linkwitz-transform-reached-through-the-loudness-delta.md) | The shaped bass boost is a Linkwitz transform reached through the Loudness delta: a fixed delta-path stage, the native taper and compressor | amended by 0359; its owed live ladder superseded by 0431; §1 partly superseded by 0461 (the descriptor keeps only the bounds that refuse; its taste ranges advise at the bass door) |
| [0353](0353-the-cabinet-model-is-an-optional-laptop-aid.md) | The cabinet model (near-field takes x a Boundary Lab solve) is an optional laptop-side aid; it reaches the speaker only as a prescription document | accepted |
| [0354](0354-every-take-keeps-its-measured-impulses.md) | Every take keeps its measured impulses: one `.npz` per take beside its recording, read before any rebuild | §3 amended by 0397 |
| [0355](0355-take-views-read-the-way-rew-reads-traces.md) | Take views read the way REW reads traces: `impulse`, `group-delay` and `compare`; magnitude compares across recordings, timing only within one | amended by 0358; §1 amended by 0397 |
| [0356](0356-a-views-artifact-is-a-file.md) | A view's artifact is a file: `--out -` is retired; depth on demand is reading the `out` path the answer names | accepted |
| [0357](0357-the-decay-view-reads-reverberation-from-the-kept-impulse.md) | The decay view reads reverberation from the kept impulse: EDT, T20 and T30 per octave, each only where the band's range above its noise carries it | accepted |
| [0358](0358-one-level-rule-for-b-versus-a.md) | One level rule for "B vs A": the median of the per-bin difference, owned by `series_stats.curve_difference` | accepted; its `bass-compare` reader superseded by 0431 |
| [0359](0359-the-bass-boost-plays-at-every-volume-and-gives-way-only-near-clip.md) | The bass boost plays at every volume: one native biquad per lane, and the compressor gives way only near the amp's clip point | §1's plain shelf, §3's loading of a stored ADR-0352 section and the downgrade advice superseded by 0381 |
| [0360](0360-near-field-driver-takes-are-reference-evidence-one-driver-per-pose.md) | Near-field driver takes are reference evidence: a reference near-field pose names the one driver it plays, alone, within 100 mm of the cone | amended by 0362, 0398; §1, §3 and §5's key superseded by 0366; the status line's named splice hole superseded by 0380 |
| [0361](0361-a-near-field-take-levels-itself-to-80-db-at-the-microphone.md) | A near-field take levels itself to 80 dB at the microphone, in its digital gain under the seat-equivalent level | §3 amended by 0364, §2 superseded by 0365, §1 amended by 0403 |
| [0362](0362-the-near-field-rows-take-each-woofer-at-15-and-30-mm.md) | The near-field rows take each woofer at 15 and 30 mm, with no re-seat | accepted |
| [0364](0364-a-takes-level-is-read-from-its-located-sweeps-in-their-band.md) | A take's level is read from its located sweeps in their band, over the room before its pilots; a level retake aims 1 dB under the target | accepted; §1 amended for probes by 0442 |
| [0365](0365-a-drivers-pose-finds-its-level-with-a-probe.md) | A driver's pose finds its level with a probe: a rising staircase of short sweeps, stopped at the ramp bound under the SPL stop, solves its take's gain | §1 amended by 0405; §3 and its log line amended by 0411; §3 amended by 0422, 0442 |
| [0366](0366-one-pose-model-a-level-found-at-the-pose-and-a-band-stated-from-it.md) | One pose model (kind, distance, angle or seat offset, optional driver), a level found at each pose by one solver, and a trusted band stated from the pose; registry rows become presets over named layouts | §6's retired-id and retired-layout keeping superseded by 0377; §3 amended by 0400; §2 amended by 0403; §2's bass ladder and §6's `bass/axis` row superseded by 0431; §6's `rear/pair` row superseded by 0436 |
| [0367](0367-a-drivers-declared-band-bounds-a-boost-and-discloses-a-cut.md) | A driver's declared band bounds a boost; a cut outside it is admitted and disclosed on the receipt | partly superseded by 0374, 0385, 0461 |
| [0374](0374-every-prescribed-filter-sits-inside-the-evaluators-domain.md) | Every prescribed filter, cut or boost, in band or not, sits inside the evaluator's domain (1-23,995.2 Hz) | accepted |
| [0370](0370-each-run-purpose-declares-what-it-plays-and-a-bass-run-plays-with-room-off.md) | Each run purpose declares on its program row which applied layers its takes clear; a bass run plays with room off and its base with bass off, the door derives the played graph and banks nothing measurement-only, and preflight folds the room-off rise into the opener | §1's rear row amended by 0386, §5's rise formula superseded by 0385, §5 superseded by 0413, §1's base rule superseded in part by 0429; §1's bass row superseded by 0431; §5's bass lift superseded by 0432; §1's rear row superseded in part by 0436 |
| [0371](0371-a-rounds-evidence-packet-is-built-once-when-it-is-banked.md) | A round's evidence packet is built once, when it is banked: readers load `packet.json`'s `evidence`, and its stored `packet_fingerprint` never moves | §2's rebuild of a banked round with no stored packet and §3's old-round fingerprint superseded by 0383 |
| [0373](0373-a-room-bass-or-rear-take-banks-its-analysed-curves-on-its-record.md) | A room, bass or rear take banks its analysed curves on its record: the frequency, room and rear views read them instead of decoding its recording, and a measurement with none says `take_curves_not_banked` | §1-§3 superseded by 0383 |
| [0377](0377-a-retired-preset-id-refuses-as-an-unknown-preset.md) | A retired preset id is not kept: it refuses as an unknown preset, and a layout no preset offers is deleted | accepted |
| [0379](0379-a-stored-driver-declaration-in-a-retired-shape-refuses-by-its-field.md) | A stored driver declaration in a retired shape refuses by its field and names its fix; every row names its physical output, and nothing binds by role | accepted |
| [0380](0380-the-capability-stub-table-is-gone.md) | The capability stub table is gone: every mic-only capture regime plays and banks, and an analysis gap is tracked on the ticket that plans its work | accepted |
| [0381](0381-a-stored-bass-section-in-the-adr-0352-form-refuses-by-its-field.md) | A stored bass section in the ADR-0352 form refuses by its field: only the ADR-0359 form loads, and the old `Lowshelf` boost and its model are gone | accepted |
| [0382](0382-a-tweeters-cap-is-declared-or-derived-else-the-plan-refuses-by-name.md) | A tweeter's cap is declared or derived, else the plan refuses by name (`driver_sensitivity_undeclared`); a stored class default is a declaration | accepted |
| [0383](0383-one-take-record-for-every-purpose.md) | One take record for every purpose: every take banks its curves, each naming its window, and its analysis; the run manifest copies them, no reader decodes a take for them, and a banked round with no stored packet refuses | §3 and §7 superseded by 0395; §4's removal condition amended by 0395; the round-gate room ceiling superseded by 0400; its three-occurrence MEASURE consequence amended by 0434 |
| [0384](0384-the-speaker-is-its-declared-components.md) | The speaker is its declared components: no per-speaker measurement profile, and each declared driver fact resolves by measurement target, manual over research; a driver's size is its own `radiating_diameter_mm` | accepted |
| [0385](0385-the-program-charge-is-the-emitted-graphs-peak-with-one-margin.md) | The program charge is the emitted graph's netted peak plus one 1.0 dB margin: every series stage nets, preference EQ and dynamic bass do not, one ε decides the charge and the proof, and timing and the room-off rise read the same charge | accepted; §5 superseded by 0413 |
| [0386](0386-a-rear-pair-take-clears-the-rear-layer-at-the-door.md) | A rear pair take clears the rear layer at the door: the rear row declares it, the pair plays the applied base with no candidate named, and nothing is composed or banked | accepted |
| [0387](0387-the-tuning-clis-answer-through-one-envelope.md) | The tuning CLIs answer through one envelope: `jasper-round-views`, `jasper-round list\|show` and the prescriber answer through `_refusal.answer`, no success answer has a top-level `status`, and `schema` alone names an artifact's shape | amended by 0389; §1 superseded by 0460 |
| [0388](0388-a-declared-geometry-that-carries-front-wall-m-refuses-by-that-field.md) | A declared rig geometry that carries `front_wall_m` refuses by that field and names `jasper-declare-geometry set` as the fix; the front wall comes only from the cabinet-back gap, depth and toe-in | accepted |
| [0389](0389-the-jasper-round-action-verbs-answer-through-the-envelope.md) | The `jasper-round` action verbs answer through ADR-0387's envelope: their `parameters` are the resolved plan's values, a blocking dry run is a refusal record, and `status` names the wizard's state `state` | accepted; §4 superseded in part by 0413; §3's `levels` superseded by 0431 |
| [0390](0390-there-is-no-discrete-before.md) | There is no discrete "before": no take, packet block, state copy, view or page series is kept as a round's "before", a comparison with an earlier take uses #5737 P6's comparand rule, and the ADR-0319 timing take stays | accepted |
| [0391](0391-one-comparand-rule.md) | One comparand rule: a take's comparand is its round's base take at its place, preferring its own run, else the newest selected take banked earlier with the same place, drivers and graph scope; `round_inputs.comparand` owns it, the same-round A/B decides, and every comparison discloses `compare_capture_basis` | accepted; §1's ladder clause and its `bass-compare` reader superseded by 0431 |
| [0392](0392-classify-features-reads-each-kept-takes-impulse.md) | `classify-features` reads each kept speaker take's record and the impulse it keeps, on the take's own clock: no recording or program is opened or deconvolved, each decay floor is read before the arrival, and a kept take missing its band or impulse refuses by that field | §4's `classification_no_admissible_captures` superseded by 0404 |
| [0393](0393-a-tools-catalog-row-is-the-source-of-its-help-and-its-menu-line.md) | A tool's catalog row is the source of its help and its menu line: one row per tool an agent can call states its question, needs, reads, programs, argv and answer fields, and `jasper-round-views catalog` lists them | accepted; §4 and §6 superseded by 0460 |
| [0394](0394-the-distortion-reading-banks-at-capture-on-the-take.md) | The distortion reading banks at capture, on the take: each per-driver take banks its roles' pooled H2/H3 rows or a coded gap, and `distortion` reads the records, opens no recording, and no capture ring is kept | accepted |
| [0395](0395-the-run-manifest-keeps-pointers.md) | The run manifest keeps pointers: a take row is `{take_id, record_id, selected}`, each reader joins only the records it reads, the record banks `pose_index`, `stimulus_ordinal` and `level.alignment`, the manifest names its `preset`, and a row with no `record_id` refuses `take_curves_not_banked` by that field | accepted; §8's ladder stop and its merged ladder manifest superseded by 0431 |
| [0396](0396-one-reporter-of-a-rear-sections-charge.md) | One reporter of a rear section's charge: the rear views report none, the preview's `change_db` is the plain change at one headroom, and `judge --preview` composes the document on its base and answers `program_charge_db` | accepted |
| [0397](0397-the-take-views-read-only-records.md) | The take views read only records: a role's impulse is the one its take kept, else its branch diagnostic's, and no recording or program is opened; a take that kept no impulse refuses `take_curves_not_banked` by field and role, and a MEASURE take's summed read refuses `round_role_not_recorded` | accepted |
| [0398](0398-the-bass-alignment-fit-reads-a-woofers-near-field-curve.md) | The bass alignment fit reads a woofer's near-field curve: `jasper-round-views bass-alignment` answers the Linkwitz transform's source from each woofer's near-field curve, or a bass take with `--take`; it is advisory, and no tuning-purpose reader admits a near-field take | §1 amended by 0419 |
| [0400](0400-the-window-follows-the-pose-not-the-purpose.md) | The window follows the pose, not the purpose: only a seat pose or a driver within 100 mm is read ungated, the host decides it from each take's pose in every phase, each program's readers name their window, the band is banked per curve, and `room_sweep`, `room_sets`, `SEAT_EXEMPT`, the purpose-keyed sweep band and the gated-overlay decode are deleted; the room ceiling is ADR-0256 rule 1's disclosed fallback | the fallback room ceiling superseded by 0424 |
| [0401](0401-predicted-topology-corners-get-a-shortlist-order.md) | Predicted topology corners get a shortlist order: a `judge --preview --vary` grid that moves the corner gives each forecast one flatness figure over one shared band (the lowest corner ÷ 2 to the highest × 2, inside the trusted band) and ranks the rows by its rms; the same-round trial decides | accepted |
| [0402](0402-the-blend-band-is-the-crossovers-own-overlap-band.md) | The blend band is the crossover's own overlap band: the blend contract's `bounds.band_hz` is the candidate's Fc ÷ 2 to Fc × 2, clipped to the gated trusted band of every kept far MEASURE take, not the round receipt's band (no writer since #5862); a candidate with no crossover region still says `region_unavailable` | §1 partly superseded by 0461 (the band advises, under `advisory_thresholds`) |
| [0403](0403-one-level-solver-at-every-pose-no-saved-volume.md) | One level solver at every pose; no saved volume: `pose_level` and `AngleStop.level` are the one rule the composer and the executor read; a driverless summed set closer than the mark probes once and is turned down to 80 ± 2 dB; every run levels itself at its first spot (−60 dBFS start, 74 ± 2 dB at a first seat spot) and the saved session volume, its engine and page, and the seat-equivalent cap go | §3 amended by 0405, 0406 and 0407; §4 amended by 0408 and superseded in part by 0423; its bass ladder sentences superseded by 0431; §4's first-seat bound on a run's fader superseded by 0432 |
| [0404](0404-one-code-for-a-round-with-no-take-a-view-can-read.md) | One code for a round with no take a view can read: `no_admissible_captures` is the one code for a round that holds no take the asking view can read, the classifier's `classification_no_admissible_captures` goes, and the code has one registry row with one next action | accepted |
| [0405](0405-every-level-probe-starts-at-minus-60-dbfs-at-the-output.md) | Every level probe starts at −60 dBFS at the output (a driver's pose, a close set, a branch set and a run's first spot), rising at most 6 dB a burst; a plan template cannot state `level_ladder_dbfs` when any stop levels itself | accepted; §2 superseded in part by 0413 and 0431 |
| [0406](0406-a-close-set-is-one-candidate-graph.md) | A close set is one candidate graph: a driverless summed set closer than the mark levels each candidate graph by that graph's own first take, whose repeats and lateral poses carry its level; a branch set's candidates still share its drivers-graph probes | amended by 0408 |
| [0407](0407-a-branch-played-alone-plays-at-its-own-probes-level.md) | A branch played alone plays at its own probe's level: each branch-alone segment of a branch take plays at the level its own probe solved, under the tightest (cap − reserve) of the take's two branches, the ceiling admission checks each channel against; only the summed segment plays 6 dB under the lower level, under the take's ceiling; a branch set is one placement, so each placement probes what it plays; a retake moves each segment from what it played, a raise never over its own probe's level | accepted |
| [0408](0408-over-a-timing-take-each-candidate-graph-probes-its-own-graph.md) | Over a timing take, each candidate graph probes its own graph: the timing take finds the run's fader, each candidate graph's summed takes are a set levelled by that graph's own first take, rule A's timing branch and the reads that fed it go, and a branch take's sum plays under every driver's cap less its bass reserve | accepted; §1 extended by 0423; §3 superseded in part by 0413, 0423, 0431 and 0432; its stimulus-shape consequence amended by 0435 |
| [0410](0410-the-conductor-keeps-no-history-that-nothing-reads.md) | The conductor keeps no history that nothing reads: the controllability ledger and its status block, the model-error store, and the way-back pointer with its Undo stash are deleted; the status `crossover_v2` block keeps the four fields the envelope reads | status-block line superseded by 0414 |
| [0411](0411-a-probe-solves-from-its-highest-step-never-a-step-over-its-loudest-reading.md) | A probe solves from its highest step, never a step over its loudest reading: after its stop, a probe solves from the highest step left, which must stand 10 dB over its floor, never more than one probe step (6 dB) above what its loudest reading solves; a stopped probe leaves out only the burst it was playing as it stopped; the log names the reading that set the gain | §2 and Consequences corrected by 0412 |
| [0412](0412-adr-0411s-bound-is-relative-to-the-reading-it-keeps.md) | ADR-0411's bound is relative to the reading it keeps: a probe solves never more than one probe step above what the loudest reading it keeps solves; against the true level the risk equals ADR-0365 §3's; a late finish or lost capture frames can keep the cut burst's reading at a cost under one step; a loud room sound in a lower step costs more on the quiet side | accepted; §3's lost-frames clause amended by 0443 |
| [0413](0413-one-resolver-the-door-resolves-every-run-request.md) | One resolver: the door resolves every run request: `jasper-round run` and `trial` post a request, as the page does, and the session door resolves, admits and stages it; `--dry-run` resolves locally with the same code and posts nothing; `--plan`, the plan wire format, the CLI's arm-fact pre-refusal and rule A's room-off rise go | accepted; §3's premise restated by 0429 and 0436 |
| [0414](0414-the-measurement-stepper-reads-the-live-state.md) | The measurement stepper reads the live state: its steps come from the setup state and the live capture status, and its last step is "Done"; an applied tune changes no step; no stored journey, stored `applied` flag or round receipt remains, and Start Over deletes the state file under its lock | accepted |
| [0415](0415-the-verify-pilot-transfer-gate-is-gone.md) | The VERIFY pilot-transfer gate is gone: no take is refused as `verify_level_shift` or `verify_inconclusive`; the `pilot_transfer_prior` and `measure_gate_window_ms` branches of `capture_dispatch.py` and the two registry rows are deleted, and the evidence ADR-0182 quotes stays in that ADR | accepted |
| [0416](0416-the-measurement-overlays-go.md) | The measurement overlays go: a `MeasureSpec` states no polarity flip, delay or level match, the session installs each take's graph with none and the program emitter takes none; a take's record drops the four keys that were always constant, and a delay or a polarity flip is measured as a candidate | accepted |
| [0417](0417-the-courtesy-prelude-announces-each-run-once.md) | The courtesy prelude announces each run once: a run's first take plays it and a level probe never does, so a run that opens on a probe plays it on the take that follows; `capture_plan.announce_run` marks that take, the run that finds the fader applies it, and no phase list remains | accepted; §2's ladder clause superseded by 0431; §4's set key amended by 0433; §2's last sentence amended by 0440 |
| [0418](0418-the-measured-base-trim-record-goes.md) | The measured base-trim record goes: an apply no longer writes or clears a trim record; `driver_base_trim.py`, its path override and its event are deleted, the applied profile keeps its own trims, and a record file left on a speaker stays unread | accepted; its Consequences' crossover-preview-fingerprint sentence superseded by 0447 |
| [0419](0419-the-bass-alignment-fit-reads-only-trusted-bins.md) | The bass alignment fit reads only trusted bins: a bin's band must clear the bass view's 20 dB SNR floor (`--take` from its bass reading, the near-field fit from its view's band rows), the curve and the model are smoothed alike at 1/3 octave, and a band left with fewer than three qualified bins refuses `coverage_short` | accepted |
| [0420](0420-a-round-goes-stale-only-when-a-layer-under-it-changes.md) | A round goes stale only when a layer under it changes: the applied identity names each layer by its fingerprint and a packet banks them; a round stays current while each changed layer lies above its program or every kept take played it cleared; a preference EQ save stales nothing; room is next with `upstream_changed` when its latest round went stale through a layer under it | accepted; §5's "or bass" superseded in part by 0429; its rear-take consequence superseded by 0436; §3 amended by 0437 |
| [0421](0421-bass-has-a-preview-model-the-in-room-preview-adds-the-composed-boost.md) | Bass has a preview model: `judge --preview` adds the composed bass's expected boost and the composed room set to one round's seat median; a joint document's room admission reads the median with its bass boost, judged bass first; a median whose takes played a layer added to it refuses `room_median_played_layer` | accepted |
| [0422](0422-a-placement-gets-two-extra-takes-and-a-probe-at-its-ceiling-stops.md) | A placement gets two extra takes, and a probe at its ceiling stops: one cap of two charged plays after a placement's free first, of every charge but a replay; a level probe its SPL watch did not stop, with no reading it trusts or no burst located, stops the run as `level_unreachable`; one the watch stopped still asks for the microphone again | accepted; §1's operator-share sentence superseded by 0439; §2 amended by 0443 for a probe with a frame fault |
| [0423](0423-each-candidate-graphs-summed-set-levels-itself-at-every-spot.md) | Each candidate graph's summed set levels itself, at every spot: in every run a candidate graph's summed takes are one set, whose first take probes that graph and lands at its run level (74 ± 2 dB at a seat, 80 ± 2 dB at a bearing) and whose other spots carry it; the bass ladder keeps one fader until #6227 A5; readers that compare two graphs compare the stimulus's shape | accepted; §2 and its bass ladder consequences superseded by 0431 |
| [0424](0424-the-applied-speaker-tune-carries-its-woofers-trusted-floor.md) | The applied speaker tune carries its woofer's trusted floor: a composed candidate whose document names a speaker section banks `exclusion_evidence.trusted_floor_hz`, the highest trusted floor of a gated woofer curve over the kept speaker MEASURE takes of the round it was judged on; a room-, bass- or rear-only document keeps its base's; the apply persists it in the snapshot, and `room_ceiling` reads it (source `applied_candidate`), else the disclosed 350 Hz fallback | accepted |
| [0425](0425-the-rear-seed-is-computed-from-the-declared-geometry.md) | The rear seed is computed from the declared geometry: the contract's rear seed is an inverted cancellation branch with a Linkwitz-Riley high-pass at c/(6D) and a Butterworth low-pass at c/(4d), delayed 0.6·d/c net of that low-pass at the band centre, an in-phase bass branch below it, and one flat trim from the pair take's level gap at the mark (0 dB without one); it ships unmuted, and an undeclared spacing or placement is a named gap, never a default | accepted; §6's muted-reference sentence superseded by 0436; §4 and §5 amended by 0438 |
| [0426](0426-the-program-graph-has-one-shape.md) | The program graph has one shape: the program emitter always takes the confirmed driver protection; the unprotected shape (target crossover, region polarity) and its crossover high-pass floor check go | accepted; its protection-slope refusal superseded by 0446 |
| [0427](0427-the-derived-gate-floor-counts-the-declared-wall-behind-the-speaker.md) | The derived gate floor counts the declared wall behind the speaker: the first bounce is the earliest declared image-source path (floor, ceiling, the wall behind the speaker from the derived front distance, the nearest side wall), with the microphone on the toed axis; a jts3-like placement moves the floor from 751 Hz to 860 Hz | accepted |
| [0428](0428-a-placement-stops-after-two-attempts-with-the-same-fault-and-reading.md) | A placement stops after two attempts with the same fault and reading: a take refused for a retake at its own level, with the fault of the placement's last such refusal and a reading (`level_db_spl`, else `peak_dbfs`) within `SAME_POSE_DRIFT_DB` of it, spends the placement as a spent cap does; a level retake, a kept take or a take with no reading starts a new pair, and a replay keeps it | accepted |
| [0429](0429-one-in-room-program-the-room-round-plays-with-bass-and-room-off.md) | One in-room program: the room round plays with bass and room off: `room/seat`'s base clears the bass and room layers (`base_clears`), its one seat set files the room views and the bass view and counts for both programs, and a bass, a joint or a `"bass": {}` document trials on it, not on the bass ladder; bass is an option inside the in-room program, so the next-program pointer never asks for it and a bass change never points at room again | accepted; §1's `bass/axis` rule and its bass-run clauses superseded by 0431 |
| [0430](0430-features-that-move-with-angle-stay-uncorrected.md) | Features that move with angle stay uncorrected: the speaker fit runs the position-variance classifier on its own bells against the role's design poses; a `position_variant` feature's walk span goes to `CloudFitTerms.excluded_bands_hz` and `FitVocabulary.boost_excluded_bands_hz` for one refit and is disclosed as `boost_evidence.excluded_bands_hz`; below six deep positions nothing changes | accepted; its five-pose consequence amended by 0435 |
| [0431](0431-the-bass-level-ladder-is-retired.md) | The bass level ladder is retired: `bass/axis`, its `bass_axis` layout, the ladder's runner, tables, comparison, stimulus and the `bass-compare` and `bass-fit-table` views go; a take carries one level, `--program bass` refuses as an unknown preset, and the in-room round measures bass | accepted |
| [0432](0432-rule-a-goes-no-run-cuts-a-shared-fader-by-a-declared-reserve.md) | Rule A goes: no run cuts a shared fader by a declared reserve: `preflight.run_margins`, its bass lift and rear-woofer sum, the facts that fed only them, and `plan_run`'s cut of the fader a run's probe finds (the other-graph backoff and the 76 dB first-seat bound) go, with the unprobed-take refusal only the ladder reached; a run holds the fader its probe solves, and the preflight report drops `rung_admission` | accepted |
| [0433](0433-a-passing-measure-take-is-kept-and-its-raise-rides-the-next-take.md) | A passing MEASURE take is kept, and its raise rides the next take: a MEASURE take short only of alignment SNR is accepted off the mark, asking no raise, or at the mark when a later MEASURE take plays there, and the web host rearms the session's gain plan from every MEASURE verdict that names a raise; the last take at the mark (`contracts.on_design_axis`) is retaken as before when its raise can lift it to its floor, and kept when its caps hold the raise under its shortfall; run-manifest sets key on the stimulus's shape (ADR-0408's `SHAPE_FIELDS`), each row keeping its own level, while the level-drift reference keeps the level-bearing `stimulus_id` | accepted; §3 and §5 amended by 0435 |
| [0434](0434-sweeps-per-take-are-a-preset-field.md) | Sweeps per take are a preset field: a preset row states `sweeps_per_take`, a pose may state its own, and the default, 3, lives once in `audio_measurement.excitation`; the count rides each stop's `MeasureSpec` to the composers, so the preview and the dry run's price count what plays; `MEASURE_REPEAT_COUNT`, repeated summed passes and their analysis, and the executor's held host effects go | accepted; §4's sizing clause amended by 0440 |
| [0435](0435-the-express-speaker-layout-is-six-spots-with-one-sweep-off-the-mark.md) | The express speaker layout is six spots, with one sweep per driver off the mark: `baseline_express` plays the mark twice at its preset's count and five spots once at one sweep per driver (20° left and right, 30° right, 10° below and above), six positions for ADR-0430's angle reader; a MEASURE take's stimulus shape leaves out its repeated cycles, so a spot shares its driver's set; the fit refuses a take short of its three-sweep floor as `fit_too_few_sweeps`, and the packet carries that refusal | accepted |
| [0436](0436-the-cardioid-default-one-pair-take-then-one-seat-trial-against-the-rear-off-base.md) | The cardioid default: one pair take, then one seat trial against the rear-off base: `rear/pair` at the mark, once, is the rear program's first plan on the page, the CLI and the copied prompt; every rear take plays bass and room off, so the chosen `rear/seat` set, which files the rear, room and bass views, is the in-room base; a set that plays no rear stage or states it muted is the rear-off reference, and rear off is applied when it wins; a document with bass or room trials on the in-room round; a first-build cardioid run is 7 takes and 11 sweep slots | accepted |
| [0437](0437-a-rounds-staleness-is-judged-per-set.md) | A round's staleness is judged per set: each set a view reads banks the layer fingerprints it played (the applied tune's for the run's base, and for a candidate's set those an apply of the candidate would record); a round is judged by a current set first, then one whose takes played the program's own layer cleared, which `set_id` names when it is current; `upstream_changed` reads the stack the round was banked on (`base_stale_by`); a current round comes before a newer stale one; when room is next and its round names a set, the action and the room prompt design on that set and trial | accepted; §4's `upstream_changed` reading and the room-without-a-trial consequences superseded by 0445 |
| [0438](0438-the-computed-rear-seed-at-its-bands-edges.md) | The computed rear seed at its band's edges: a front panel at or nearer the wall than 2d/3 empties the cancellation band, so the contract's seed is the gap `rear_seed_band_empty`; a null `level_gap_db` names why in `level_gap_reason` (`no_pair_take`, `no_pair_row_in_band`); a pair view reads its arrival gap on the applied rear band only when it is at least `ARRIVAL_GAP_MIN_BAND_HZ` (200 Hz) wide, else on `ARRIVAL_GAP_BAND_HZ` | accepted |
| [0439](0439-the-per-pose-retry-cap-is-one-number.md) | The per-pose retry cap is one number: a run request carries no `retries_per_pose` share; `MAX_EXTRA_ATTEMPTS_PER_POSITION` is the one cap | accepted |
| [0440](0440-a-capture-plan-entry-states-no-duration.md) | A capture-plan entry states no duration: the recorder sizes each take's window from the program it plays; the per-entry sizing compositions go | accepted |
| [0441](0441-bass-added-after-room-is-a-design-on-the-in-room-set-and-a-trial.md) | Bass added after room is a design on the in-room set and a trial: a complete tune's pointer names the in-room round and seat set, and the bass prompt designs on it with `--round`/`--set` and trials, unless the speaker, the seats or the microphone moved; the room prompt does so only when room is next | accepted |
| [0442](0442-a-level-probe-reads-each-burst-it-heard-at-its-anchor.md) | A level probe reads each burst it heard at its anchor: a burst is heard when its best match within 30 ms of its staircase anchor, above 200 Hz, is at least 3 times its best match 0.1 to 0.5 s away (`burst_presence`); a heard burst is read at its anchor, and a probe that read none is a take not heard (`locate_failed`); other programs keep the locate-confidence gates | accepted; its Consequences' frame-loss clause amended by 0443 |
| [0443](0443-a-take-whose-frame-ledger-names-lost-frames-is-never-levelled.md) | A take whose frame ledger names lost frames is never levelled: its recording is judged, and the existing refusal (`capture_overrun` or `drift_baselines_disagree`, `retake_same`, no gain) decides, for a level probe and for every other take that levels itself; such a probe no longer stops the run as `level_unreachable` | accepted |
| [0444](0444-a-speaker-trial-is-optional-and-plays-its-whole-candidate.md) | A speaker trial is optional, and it plays its whole candidate: the default setup fits and applies the speaker after its preview with no trial, and a speaker trial, when asked for, plays each candidate with the applied rear, bass and room layers on, the one exception to doctrine §1a | accepted; §2's default-preview clause amended by 0449 |
| [0445](0445-room-is-done-when-it-is-applied-trial-or-not.md) | Room is done when it is applied, trial or not: a layer under room that changed since room's latest round was banked flags room with `upstream_changed`, unless the room layer changed since too and the round still names a current set; the rule reads no order (stated limit) | accepted |
| [0446](0446-a-declared-tweeter-protection-slope-discloses-the-corner-still-refuses.md) | A declared tweeter protection slope discloses; the corner still refuses: the program emitter plays the declared tweeter protection high-pass as declared, and a slope under `PROTECTION_SLOPE_FLOOR_DB_PER_OCTAVE` (24 dB/octave) logs `tweeter_hp_slope_below_commissioning_floor` instead of refusing; a corner under 400 Hz still refuses; `PROGRAM_PROTECTIVE_HP_MIN_SLOPE_DB_PER_OCTAVE` goes | accepted |
| [0447](0447-the-applied-source-names-no-declaration-hash.md) | The applied source names no declaration hash: `source.crossover_preview_fingerprint` goes, with the frozen `measurements_updated_at` and `measurement_summary_fingerprint`; every graph input stays in the identity through the snapshot, topology, protection and candidate fingerprints; every applied identity moves once, and a measured apply that rewrites the declared crossover no longer reads stale | accepted |
| [0449](0449-a-speaker-change-applies-without-a-preview-by-default.md) | A speaker change applies without a preview by default: the default setup fits the speaker from the `speaker/mark` round and applies it with no preview and no trial, because a speaker `judge --preview` needs woofer, tweeter and sum in one take and a `speaker/mark` round refuses `round_role_not_recorded`; a preview needs a `branches/express` take, asked for like a trial | accepted |
| [0454](0454-the-measurement-gate-ends-at-the-declared-first-bounce.md) | The measurement gate ends at the declared first bounce: the gate window is the search bound (the declared geometry's first bounce, or 7 ms with no room declared); the reflection detector, its ledger and the gate disclosure are deleted; a gapped capture is the capture-overrun fault's concern | accepted |
| [0455](0455-jasper-mux-owns-music-volume-convergence.md) | jasper-mux owns music-volume convergence: mux runs the one volume observer and the boot restore, and hands Camilla the idle level when a push-mode winner stops; the voice-side observer, its transition path and the voice-session gate go; a `held` measurement hold stops the reconciler in both directions, an `unreadable` one stops only a raise | accepted |
| [0456](0456-live-talk-over-is-measured-before-it-flushes.md) | Live talk-over is measured before it flushes: the host's detector arms a Live turn, the turn confirms when its own output is quiet within 1.5 s (`TALKOVER_CONFIRM_SEC`), in either order, and `barge.live_talkover` logs each arm; stage 1 cuts and counts nothing; stage 2 (later, once the logs show the arm is trusted) flushes the held audio through the existing interrupt path and counts it | accepted; decision 5's gate amended by 0453 |
| [0457](0457-the-historical-and-research-doc-folders-are-deleted.md) | The historical and research doc folders are deleted: `docs/historical/` and `docs/research/` leave HEAD, the tag `archive/docs-historical-research-2026-12-09` keeps them, and a future archive goes to a tag, not a folder | accepted |
| [0458](0458-there-is-one-audio-input-path.md) | There is one audio input path: the reconciler picks chip AEC or direct from the hardware alone and never reads `aec_mode.env`; the profile choice, `custom`, `JASPER_AEC_MODE=disabled` and the extra 150°/210° wake beams go; both chip beams stay in the plan; supersedes ADR-0170 and part of ADR-0132 | accepted |
| [0459](0459-transit-has-one-enablement-owner.md) | Transit has one enablement owner: a configured provider is enabled and the `nyc-transit` tool pack at `/tools/` is the one off switch; `CityPack` and `JASPER_TRANSIT_CITIES` go | accepted |
| [0460](0460-the-agent-reaches-tuning-through-one-cli-and-one-skill.md) | The agent reaches tuning through one CLI and one Agent Skill: `jts-tune` is the only tuning program, with about 14 verbs and no alias for an old name; answers are compact JSON that aim below 2,000 tokens and carry a `next` call; ids take a unique prefix; a refusal names a number and a call; one Agent Skill in `jasper/skills/jts-tuning/` holds the judgment; the reading order goes; supersedes ADR-0204 §3-§4, ADR-0393 §4 and §6, and ADR-0387 §1 | §8 amended by 0463 |
| [0461](0461-tuning-code-refuses-for-three-reasons-only.md) | Tuning code refuses for three reasons only: shape, a hard limit, or integrity; every other rule is an advisory `{code, section, at, value, limit, unit}` in the section receipt's `advisories`, keeps its code, is checked once at its door, and the contract publishes its threshold under `advisory_thresholds`; the room door is converted first; supersedes part of ADR-0343, ADR-0369 and ADR-0256 | accepted |
| [0462](0462-the-protection-floor-is-judged-on-what-the-boosts-do-below-it.md) | The protection floor is judged on what the boosts do below it: two tests, the old corner test and a second on the boosts alone, at most 0.5 dB anywhere half an octave below the declared floor (the fit engine's `SIGNIFICANT_GAIN_DB` and `STOPBAND_GAIN_MARGIN_OCTAVES`), refused as `driver_gain_below_protection_floor`; cuts do not count; the floors argument is required; a role's band is the band all its targets share | accepted |
| [0463](0463-the-skill-is-the-tuning-agents-reading-order.md) | The Skill is the tuning agent's reading order: the know-how lives in `jasper/skills/jts-tuning/` (judgment only; flags stay in `--help`, rules and limits in `schema`), `jts-tune docs` lists its pages and `docs <name>` prints one as the file holds it, the copied prompt names the speaker and two calls, and `status` lists no documents; supersedes ADR-0204 §3 and amends ADR-0460 §8 | accepted |
| [0464](0464-driver-timing-has-one-estimator.md) | Driver timing has one estimator: the fit of the measured sum to the predicted sum; its band is the crossover's overlap band cut to where each compared capture is trusted (no fixed band), it keeps each repeat's delay and polarity, and it runs beside a saved timing too; the GCC-PHAT estimate is its seed, the flattest-sum search is deleted, and with no summed capture the timing needs a measurement | accepted |
| [0465](0465-a-tuning-calls-base-is-the-applied-tune-else-the-declared-tune.md) | A tuning call's base is the applied tune, else the declared tune: one rule (`--base`, else the applied tune, else the declared tune) and one owner that runs, documents, `apply --reset` and `status` read; `status` names the base's source; a round measured on the declared tune stays current when that tune is saved or applied | accepted |
| [0466](0466-driver-level-trims-have-one-solver-and-the-solver-never-writes.md) | Driver level trims have one solver, and the solver never writes: the branch solver applied after the driver fit is the only measured trim code shows; the ripple polish goes, and the take's forecast reads the branch solver; `jts-tune fit driver` proposes trims with their take-to-take spread and writes pins only when the brief asks (`trims: "solve"`); declared gains stay the seed | accepted |
