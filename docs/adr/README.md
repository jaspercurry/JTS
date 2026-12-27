# ADR index

One row per decision record; the file is the record, this is the map. Add a row when you add an
ADR (a test pins that every `docs/adr/NNNN-*.md` appears here). The Decision cell is the title of
the record, word for word; only a record that bundles rulings adds one short clause of topics.
Numbers are reserved on issue #4405 before a PR is opened. Status is `accepted`, `superseded by
NNNN` (the record's own Status line says so), or `amended by NNNN` (a later ADR narrows one clause
and says "supersedes (partial)").

Read **In force** for the rule today: records not superseded in full, grouped by subject; a
status of `amended by` or `superseded` for a clause names the later record to read with it. The
last group lists, by number, each record superseded in full or whose subject left the tree, with
what replaced or deleted it. The record's own Status line stays the source; it seldom names a
later record, so check the later records' Status lines too.

## In force

### Operating model & docs

| ADR | Decision | Status |
|---|---|---|
| [0001](0001-operating-model-reset.md) | Operating-model reset — hobbyist proportionality replaces production doctrine | accepted |
| [0101](0101-proven-once-disclose-on-change.md) | Proven once, disclose on change — validity-proof gates stop parking working systems | amended by 0185, 0450 |
| [0199](0199-the-handoff-doc-corpus-is-deleted.md) | The HANDOFF doc corpus is deleted | accepted; its historical/research exclusion superseded by 0457 |
| [0226](0226-constrained-hardware-doctrine-push-dont-pull-no-spawns-one-interpreter.md) | Constrained-hardware doctrine — push don't pull, no spawns, one interpreter | accepted |
| [0227](0227-owner-rulings-the-prose-pass-surfaced.md) | Owner rulings the tuning prose pass surfaced with no ADR home: what may refuse, headroom cost, prediction threshold, driver protection, the `RecordStore` seam | §6's site, the VERIFY tracking comparison, is deleted; §9 amended by 0382; §§7–8 superseded by 0418; §10's site by 0426, its slope figure by 0446; §11 by 0504 |
| [0228](0228-rulings-carried-out-of-refactor-tuning-on-its-retirement.md) | Rulings carried out of REFACTOR-TUNING-2026-08 on its retirement: four verbs, banked phase, an old path dies at once, loud stubs, any mover, jts3 is a test box | amended by 0230, 0369, 0507, 0522; §7's `measure_spec.py` citation superseded by 0380 |
| [0231](0231-four-rulings-that-lived-only-in-code-comments.md) | Four rulings that lived only in code comments are recorded here, and one boundary note: capture-source split, a refusal holds the incumbent, stimulus enters pre-DSP, declared level | §5 superseded by 0259 |
| [0284](0284-audits-are-frozen-reports-and-issues-are-the-ledger.md) | Audits are frozen reports; issues are the ledger | decision 1 amended by 0528 |
| [0334](0334-the-repository-root-holds-only-entry-points-and-build-contracts.md) | The repository root holds only entry points and build contracts | accepted |
| [0347](0347-ci-tests-python-3-13-only.md) | CI tests Python 3.13 only | accepted; the routing-policy preflight is gone: `pytest` and the static gates run side by side |
| [0351](0351-a-source-scan-test-stays-only-with-a-non-negotiable-tie.md) | A source-scan test stays only with a non-negotiable tie | amended by 0378 |
| [0369](0369-the-gating-v2-and-room-correction-regime-plans-are-archived.md) | The gating-v2 and room-correction regime plans are archived | accepted; its archive folder deleted by 0457; §2 superseded by 0461 |
| [0378](0378-lock-the-test-environment-recurrence-pin.md) | Lock the test-environment recurrence pin | accepted |
| [0453](0453-the-2026-12-08-cleanup-review-is-closed.md) | The 2026-12-08 clean-up review is closed | accepted; ruling 7 superseded by 0500 |
| [0457](0457-the-historical-and-research-doc-folders-are-deleted.md) | The historical and research doc folders are deleted | accepted; its tag for a future archive narrowed by 0528 |
| [0489](0489-a-package-is-a-subject-and-web-control-and-cli-are-shells.md) | A package is a subject; `web`, `control` and `cli` are shells | accepted; amended by 0494, 0522; its `cues` line replaced by 0496 |
| [0493](0493-the-measurement-window-is-its-own-package.md) | The measurement window is its own package | accepted; extends 0489 |
| [0494](0494-a-package-init-file-holds-a-docstring-and-nothing-else.md) | A package init file holds a docstring and nothing else | amended by 0522; amends 0489 |
| [0495](0495-the-leaf-grouping-facts-are-their-own-package.md) | The leaf grouping facts are their own package | accepted; extends 0489 |
| [0496](0496-the-cue-package-lives-inside-the-voice-package.md) | The cue package lives inside the voice package | accepted; extends 0489 |
| [0500](0500-the-owner-rulings-of-2026-12-20.md) | The owner's rulings of 2026-12-20: dual-dongle output, lab probes and old clips deleted; one wake fallback; one-time install steps | accepted; its `JASPER_OUTPUTD_SINK` line superseded by 0518 |
| [0508](0508-the-owner-rulings-of-2026-12-25.md) | The owner's rulings of 2026-12-25: the active lane arms only on the DAC of its saved layout; the validation ladder is deleted | accepted |
| [0522](0522-the-tuning-engine-is-folders-that-follow-the-work.md) | The tuning engine is folders that follow the work, and the layers contract ranks each one | accepted; supersedes 0489 point 8 |
| [0528](0528-an-audit-report-leaves-the-tree-when-nothing-cites-it.md) | An audit report leaves the tree when nothing cites it | accepted |

### Deploy, install & system

| ADR | Decision | Status |
|---|---|---|
| [0105](0105-each-speaker-derives-its-own-usb-subnet.md) | Each speaker derives its own USB /30 from its CPU serial | accepted |
| [0145](0145-remote-updates-stay-a-laptop-deploy.md) | Remote updates stay a laptop deploy | accepted |
| [0163](0163-installer-builds-run-the-inverse-of-the-audio-daemon-memory-policy.md) | Installer builds run the inverse of the audio-daemon memory policy | accepted |
| [0172](0172-full-a-b-install-generations-stay-deferred.md) | Full A-B install generations stay deferred | accepted |
| [0174](0174-install-window-oom-kills-are-surfaced-not-gated.md) | Install-window OOM kills are surfaced, not gated | accepted |
| [0234](0234-detected-hardware-is-used-automatically.md) | Detected hardware is used automatically; only undetectable hardware gets a toggle | amended by 0448 |
| [0235](0235-attached-hardware-one-owner-per-fact-and-no-facts-in-shell.md) | Attached hardware has one owner per fact, and the shell holds no hardware facts | R6's mechanism sentence superseded by 0239; the `dual_apple` sink value superseded by 0500 |
| [0241](0241-the-install-runs-as-a-transient-unit-and-the-deploy-exits-on-its-status.md) | The install runs as a transient unit and the deploy exits on its status | accepted |
| [0242](0242-post-deploy-health-is-the-core-doctor-run-in-a-transient-unit.md) | Post-deploy health is the core doctor, run in a transient unit | amended by 0488; decision 1's precondition and the wrapper half of decision 4 superseded, and decision 3 corrected, by 0248 |
| [0248](0248-post-deploy-health-gates-the-deploy.md) | Post-deploy health gates the deploy | accepted |
| [0252](0252-the-python-tree-publishes-from-a-staging-path.md) | The Python tree publishes from a staging path | accepted |
| [0315](0315-hardware-tier-and-direct-updates.md) | Hardware tier and direct updates | accepted |
| [0348](0348-the-installer-builds-from-source-on-stock-pi-os.md) | The installer builds from source on stock Pi OS | accepted |
| [0363](0363-the-assistant-is-on-every-tier-and-wake-detection-is-the-only-tier-capability.md) | The assistant is on every tier; wake detection is the only tier capability | accepted |
| [0448](0448-the-dac8x-base-and-studio-driver-stacks-are-one-dac-family.md) | The DAC8x base and Studio driver stacks are one DAC family | accepted |
| [0487](0487-one-resiliency-protocol.md) | One resiliency protocol: systemd restarts, one sweep retries, a park is deliberate | accepted; supersedes 0267 and parts of 0146, 0175, 0264; decision 2 amended by 0491 and 0501; decision 3's default values amended by 0492; decision 4's list extended by 0501; decision 7 applied to outputd by 0527 |
| [0491](0491-the-aec-bridge-parks-with-the-voice-cue.md) | the AEC bridge parks with the voice cue, and a park's cue is owed until it plays | accepted; amends 0487 decision 2 |
| [0499](0499-a-park-cue-waits-for-a-measurement-hold.md) | A park cue waits for a measurement hold | accepted; adds one rule to 0491 |
| [0492](0492-the-default-restart-class-takes-the-values-the-units-use.md) | The default restart class takes the values the units already use | accepted; amends 0487 decision 3 |
| [0501](0501-a-clean-stop-of-the-core-audio-units-is-started-again.md) | A clean stop of CamillaDSP or outputd is started again | accepted; amends 0487 decisions 2 and 4; while no DAC is recognized, the sweep also asks for the hardware pass, whose own check skips it when nothing moved |
| [0527](0527-outputd-has-one-park-record.md) | outputd has one park record, and its start gate is an empty marker | accepted; supersedes (partial) 0409 |

### Audio path & output (ring/fanin/outputd/DAC)

| ADR | Decision | Status |
|---|---|---|
| [0100](0100-one-audio-transport.md) | One audio transport — the loopback route and its transition machinery are deleted | accepted; its composite-on-ring promise superseded by 0500 |
| [0114](0114-a-jts-native-output-owner-not-pipewire.md) | A JTS-native output owner, not PipeWire — and not a fan-in content mirror | accepted |
| [0122](0122-an-endpoints-layer-a-crossover-runs-in-camilladsp-not-outputd.md) | An endpoint's Layer-A crossover runs in CamillaDSP, not in outputd | accepted |
| [0123](0123-an-active-leaders-crossover-runs-after-the-round-trip.md) | An active leader's crossover runs after the round-trip, in a second CamillaDSP | accepted |
| [0124](0124-one-rate-loop-and-the-summer-never-merges-with-the-reference-publisher.md) | One rate loop, and the summer never merges with the reference publisher | accepted |
| [0125](0125-leader-tts-and-the-follower-cue-inject-pre-crossover.md) | Leader TTS and the follower fail-closed cue inject pre-crossover | accepted |
| [0169](0169-the-outputd-ordering-guard-compares-recorded-instants-not-computed-ages.md) | the outputd ordering guard compares recorded instants, not computed ages | accepted |
| [0175](0175-a-failed-camilla-recovery-parks-the-core-graph-once.md) | a failed Camilla recovery parks the core graph once | amended by 0264; its park superseded by 0487 |
| [0178](0178-every-shape-the-ring-cannot-serve-parks-under-its-own-name.md) | Every shape the ring cannot serve parks under its own name | amended by 0187; the `passive_stereo_composite` class superseded by 0500, the bonded-lane row by 0518; its endpoint marker is the active lane key by 0529 |
| [0184](0184-a-resolvable-width-with-no-armed-endpoint-signals-rather-than-parks.md) | A resolvable width with no armed endpoint signals, it does not park | accepted; its staged-anchor arm is gone (0504), and so is the unattended pass that tried this box; its endpoint marker is the active lane key by 0529 |
| [0189](0189-an-armed-endpoint-under-no-active-modes-discloses-on-non-composite-sinks.md) | An armed endpoint under no active modes discloses, on non-composite sinks | accepted; its composite exclusion superseded by 0500; its endpoint marker is the active lane key by 0529 |
| [0220](0220-the-dac-content-marker-is-served-and-its-contradiction-parks.md) | The dac-content marker is served, and its contradiction parks | amended by 0262; the contradiction's park class superseded by 0518 |
| [0236](0236-independent-subwoofers-are-deleted-a-dac-channel-sub-stays.md) | Independent subwoofers are deleted; a subwoofer on a DAC channel stays the active-speaker crossover's concern | accepted |
| [0261](0261-the-grouping-and-dac-content-rings-are-128-frame-16-slot-s16-and-governed.md) | the grouping and dac-content rings are 128-frame, 16-slot, S16, and governed | partly superseded by 0490 |
| [0490](0490-outputds-period-is-the-ring-slot.md) | outputd's period is the ring slot, not a setting | accepted; supersedes part of 0261 |
| [0262](0262-the-fifo-leg-and-the-snd-aloop-pairing-gate-retire-without-a-metal-run.md) | The FIFO leg and the snd-aloop pairing gate retire without a metal run | amended by 0273 |
| [0264](0264-the-camilla-recovery-is-evidence-and-one-bounded-restart.md) | The Camilla recovery is evidence and one bounded restart | its park superseded by 0487; the evidence capture stands |
| [0273](0273-a-graph-naming-the-retired-snd-aloop-lane-is-refused-not-preserved.md) | A graph naming the retired snd-aloop lane is refused, not preserved | accepted |
| [0281](0281-renderer-ingress-is-aloop-lanes-plus-usb-direct-capture.md) | Renderer ingress is snd-aloop lanes plus USB direct capture — nothing else | accepted |
| [0521](0521-fan-in-steers-each-loopback-lane-to-the-dac-rate.md) | Fan-in steers the clock of each loopback lane to the DAC rate | accepted |
| [0282](0282-the-pre-mix-lives-in-fan-in.md) | The pre-mix lives in fan-in, because CamillaDSP captures one device | accepted; the dual Apple profile superseded by 0500 |
| [0409](0409-outputds-stop-hook-only-records-the-park.md) | outputd's stop hook only records the park | accepted; the record is an empty marker by 0527 |
| [0497](0497-the-ring-protocol-keeps-its-two-implementations-until-it-next-changes.md) | The ring protocol keeps its two implementations until it next changes | accepted |
| [0504](0504-the-parked-graph-is-the-only-silent-boot-graph.md) | The parked graph is the only silent boot graph | accepted |
| [0518](0518-one-legal-content-format-is-a-constant.md) | One legal content format is a constant | accepted; its ring-path doctor line superseded by 0529 |
| [0526](0526-one-assistant-mixer-serves-both-audio-daemons.md) | One assistant mixer serves both audio daemons | accepted; the learned level it names is deleted by 0525 |
| [0529](0529-one-key-arms-outputds-active-ring.md) | One key arms outputd's active ring | accepted |

### Volume & hearing

| ADR | Decision | Status |
|---|---|---|
| [0004](0004-duck-release-algebra-and-reference.md) | The duck release algebra — `min(reference, current + own depth)`, and the reference is a reader | amended by 0375 |
| [0121](0121-preference-boosts-boost-room-boosts-are-compensated.md) | Preference boosts boost; room-correction boosts are headroom-compensated | room rule superseded by 0385 (active path) and 0399 (passive path) |
| [0176](0176-the-airplay-sender-slider-is-not-a-control-surface.md) | The AirPlay sender slider is not a control surface — AirPlay 2 took the back-channel away | inbound half superseded by 0206 |
| [0206](0206-the-airplay-sender-slider-is-an-inbound-control-surface.md) | The AirPlay sender slider is an inbound control surface — shairport's volume hook drives the master fader | accepted |
| [0211](0211-a-live-eq-edit-ducks-only-when-camilladsp-rebuilds.md) | A live EQ edit ducks only when CamillaDSP rebuilds | its "a curve preset change still ducks" consequence superseded by 0216 |
| [0213](0213-the-reconciler-asks-the-dsp-writer-lock-before-it-corrects-the-fader.md) | The reconciler asks the DSP writer lock before it corrects the fader | amended by 0368, 0375 |
| [0313](0313-the-camilla-controller-refuses-a-graph-that-breaks-the-hearing-ceiling.md) | The CamillaController refuses a graph that breaks the hearing ceiling | accepted; its unreadable-path clause superseded by 0452 |
| [0368](0368-the-volume-floor-audition-holds-the-dsp-writer-lock.md) | The volume-floor audition holds the DSP writer lock, so the reconciler has no quiet carve-out | accepted; decision 3 amended by 0455; the task that plays the tone holds the lock itself, so the lock thread of decision 2 is gone |
| [0375](0375-the-volume-owner-arbitrates-levels-only.md) | The volume owner arbitrates levels only; the graph-swap duck stays outside it | accepted |
| [0376](0376-nothing-locks-camilla-during-a-voice-session.md) | Nothing locks Camilla during a voice session, so there is no duck lock to ask about | accepted; its session hold superseded by 0455 |
| [0399](0399-the-passive-stereo-prefix-charges-the-room-chains-netted-peak.md) | The passive stereo prefix charges the room chain's netted peak | accepted |
| [0452](0452-the-path-door-refuses-a-graph-file-it-cannot-read.md) | The path door refuses a graph file it cannot read | accepted |
| [0455](0455-jasper-mux-owns-music-volume-convergence.md) | jasper-mux owns music-volume convergence | accepted |
| [0503](0503-bluetooth-volume-is-applied-by-the-one-master-fader.md) | Bluetooth volume is applied by the one master fader | accepted |
| [0513](0513-jasper-mux-owns-the-usb-volume-slider.md) | jasper-mux owns the USB volume slider | accepted |
| [0525](0525-the-assistant-level-is-a-fixed-curve.md) | The assistant level is a fixed curve; nothing is learned | accepted |

### Local sources & renderers

| ADR | Decision | Status |
|---|---|---|
| [0107](0107-usb-gadget-audio-has-one-capture-pipeline.md) | USB gadget audio has one capture pipeline, and no hidden fallback | amended by 0281; its lane mute superseded by 0514 |
| [0109](0109-the-combo-host-clock-servo-observes-resampler-correction.md) | The combo host-clock servo observes resampler correction, not gadget fill | amended by 0250, 0314, 0516, 0523 |
| [0118](0118-the-airplay-latency-offset-is-derived-never-hand-set.md) | The AirPlay backend latency offset is derived from the live chain, never hand-set | accepted |
| [0119](0119-dlna-is-the-phone-casting-surface.md) | DLNA/UPnP is the phone-casting surface; Google Cast is closed | accepted |
| [0147](0147-one-source-coordinator-with-three-appliers-no-lifecycle-daemon.md) | The local-source lifecycle is one coordinator with three appliers — no resident daemon, no plugin API | accepted |
| [0149](0149-a-blocking-unit-start-client-waits-past-pid-1s-legal-maximum.md) | A blocking unit-start client waits past PID 1's legal maximum, not a generic ceiling | accepted |
| [0150](0150-source-adapters-hint-the-mux-reconciler-decides.md) | Source adapters hint; the mux reconciler decides | accepted |
| [0151](0151-a-new-source-is-camilla-master-until-it-proves-an-observable-volume-surface.md) | A new source is Camilla-master until it proves an observable volume surface | accepted; its Bluetooth row superseded by 0503, its `/state.audio.volume_policy` surface by 0512 |
| [0185](0185-latency-is-monitored-and-adapted-never-certified.md) | Latency is monitored and adapted, never certified | accepted; its "Measured, on demand" bullet superseded by 0453, its validation-artifact line by 0508 |
| [0191](0191-usb-transport-is-not-gated-on-derived-state.md) | USB transport is not gated on derived state | accepted |
| [0205](0205-the-airplay-offset-ledger-is-four-terms-not-three.md) | The AirPlay offset ledger is four terms, not three | amended by 0266, 0524; its `jasper-pipe-probe` validation path superseded by 0500 |
| [0214](0214-a-raised-cushion-target-is-a-declared-window-not-a-measurement.md) | A raised cushion target is a declared window, not a measurement | amended by 0250, 0275; its DECAY_SNAP consequence superseded by 0272 |
| [0221](0221-source-start-gates-are-marker-files-published-by-the-coordinator.md) | Source start gates are marker files published by the coordinator | accepted |
| [0250](0250-the-host-clock-dll-block-is-deleted-not-ticked.md) | The host-clock `dll` block is deleted, not ticked | accepted |
| [0314](0314-the-host-clock-has-one-correction-observable.md) | The host clock has one correction observable | amended by 0523 |
| [0516](0516-the-usb-clock-servo-has-one-clamped-accumulator.md) | The USB clock servo has one clamped accumulator | amended by 0523 |
| [0254](0254-runtime-buffers-are-bounded-and-drop-and-count.md) | Runtime buffers are bounded and drop-and-count | amended by 0266, 0517 |
| [0517](0517-audio-threads-log-to-a-non-blocking-stderr.md) | Audio threads log to a non-blocking stderr | accepted |
| [0266](0266-fan-in-publishes-only-evidence-that-has-a-reader.md) | Fan-in publishes only evidence that has a reader | accepted |
| [0272](0272-the-decay-snap-lever-is-removed-so-the-cushion-hold-is-not-hardware-provable.md) | The DECAY_SNAP lever is removed, so the cushion hold is not hardware-provable | accepted |
| [0275](0275-usb-buffer-motion-is-separate-from-clock-correction.md) | USB buffer motion is separate from clock correction | amended by 0276 |
| [0276](0276-usb-buffer-acquisition-overlaps-the-timing-check.md) | USB buffer acquisition overlaps the timing check | amended by 0523 |
| [0279](0279-airplay-session-release-belongs-to-source-takeover.md) | AirPlay session release belongs to source takeover | accepted |
| [0514](0514-the-usb-lane-has-no-mute.md) | The USB lane has no mute; SELECT silences it | accepted |
| [0523](0523-the-closed-loop-alone-decides-about-a-usb-host-clock.md) | The closed loop alone decides about a USB host clock | accepted |
| [0524](0524-the-airplay-offset-counts-the-source-lane.md) | The AirPlay offset counts the source lane | accepted |

### Multiroom & grouping

| ADR | Decision | Status |
|---|---|---|
| [0110](0110-buy-the-sync-engine-one-stream-leader-bakes.md) | Buy the sync engine — one stereo stream, leader bakes, receivers pick a channel | accepted |
| [0111](0111-one-fixed-leader-no-election.md) | One fixed, config-declared leader per bond — no election | accepted |
| [0112](0112-assistant-audio-never-rides-the-synced-stream.md) | Assistant audio never rides the synced stream; a bonded member mixes its own, post-round-trip | accepted |
| [0113](0113-the-leader-self-loop-is-never-a-single-point-of-failure.md) | The leader's self-loop is never a single point of failure for its own music | accepted |
| [0218](0218-rate-adjust-follows-the-sink.md) | `enable_rate_adjust` follows the sink, not grouping membership | accepted |

### Voice loop & providers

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
| [0160](0160-the-model-catalog-is-curated-metadata-not-a-runtime-allow-list.md) | The model catalog is curated metadata, not a runtime allow-list | amended by 0532 |
| [0161](0161-an-unpriced-model-costs-zero-and-says-so.md) | An unpriced model costs zero and says so — a rate is never inferred | accepted |
| [0162](0162-the-pre-response-idle-anchor-stays-turn-open.md) | The pre-response idle anchor stays turn-open; a new endpointer derives its own bound instead | accepted |
| [0166](0166-a-resumption-handle-is-dropped-on-the-first-failure.md) | A session-resumption handle is dropped on the first failure of any kind | accepted |
| [0167](0167-each-transit-network-is-its-own-provider-module.md) | Each transit network is its own provider module | its `CityPack` registration rule superseded by 0459 |
| [0168](0168-voice-model-rates-are-entered-by-hand-never-fetched.md) | Voice-model rates are entered by hand, never fetched | accepted |
| [0215](0215-a-broken-cloud-connection-is-announced-once-and-only-when-a-human-must-act.md) | A broken cloud connection is announced once, and only when a human must act | its redaction paragraph superseded by 0243 |
| [0238](0238-the-first-provider-connect-is-one-attempt-and-every-retry-is-the-supervisors.md) | The first provider connect is one attempt, and every retry is the supervisor's | accepted |
| [0290](0290-followup-windows-belong-to-the-voice-host.md) | Follow-up windows belong to the voice host | amended by 0292, 0320 |
| [0291](0291-research-feature-deleted.md) | The background research feature is deleted | accepted |
| [0292](0292-followup-windows-are-provider-owned.md) | Follow-up windows are provider-owned | accepted |
| [0293](0293-the-no-provider-park-is-owned-by-the-voice-daemon.md) | The no-provider park is owned by the voice daemon | accepted |
| [0294](0294-interruptible-seam-is-exclusive-to-host-reconciled-adapters.md) | The Interruptible seam is exclusive to host-reconciled adapters | accepted; amended by 0456 stage 2 (#6370) |
| [0320](0320-live-hangup-is-one-silence-window.md) | Live hang-up is one silence window | amended by 0321 |
| [0321](0321-live-first-answer-wait-is-separate-from-followup.md) | Live first-answer wait is separate from follow-up | accepted |
| [0333](0333-live-followup-counts-from-audible-playout.md) | Live follow-up counts from audible playout | accepted |
| [0337](0337-conversation-history-is-local-opt-in-native-text.md) | Conversation history is local, opt-in native text | accepted |
| [0338](0338-tools-share-one-boundary-and-defer-untrusted-distribution.md) | Tools share one boundary and defer untrusted distribution | its `CityPack` clause superseded by 0459 |
| [0456](0456-live-talk-over-is-measured-before-it-flushes.md) | Live talk-over is measured before it flushes | accepted; decision 5's gate amended by 0453 |
| [0459](0459-transit-has-one-enablement-owner.md) | Transit has one enablement owner | accepted |
| [0532](0532-the-voice-gate-reads-the-provider-key-not-a-generated-list.md) | The voice gate reads the provider key, not a generated list | accepted; amends 0160 |

### Wake, mic & AEC

| ADR | Decision | Status |
|---|---|---|
| [0102](0102-mic-transport-is-udp-localhost.md) | The bridge→voice microphone transport is UDP localhost, not a second snd-aloop card | accepted; the address is the constant `127.0.0.1:9876`, not a setting |
| [0106](0106-a-verification-artifact-is-never-migrated-in-place.md) | A verification artifact's identity is never migrated in place — a changed edge re-measures | amended by 0190, 0448 |
| [0127](0127-wake-arbitration-is-hubless-and-costs-a-solo-speaker-nothing.md) | Wake arbitration is hubless, and costs a solo speaker nothing | its transport split narrowed by 0246; its concede rule amended by 0531 |
| [0128](0128-peering-fails-open-so-arbitration-can-never-silence-a-speaker.md) | Peering fails open, so arbitration can never silence a speaker | accepted |
| [0130](0130-nothing-gets-veto-power-upstream-of-the-wake-or-gate.md) | Nothing gets veto power upstream of the wake OR-gate | accepted |
| [0133](0133-wake-event-rows-are-permanent-and-the-audio-is-a-small-ring.md) | Wake-event rows are permanent; the wake-event audio is a small ring | accepted |
| [0134](0134-wake-labelling-is-post-hoc-never-real-time.md) | Wake labelling is post-hoc, never real-time | accepted |
| [0138](0138-household-audio-leaves-the-house-only-on-explicit-consent.md) | Household audio leaves the house only on explicit consent | accepted |
| [0139](0139-the-voice-input-gate-is-one-reconciler-owned-negative-marker.md) | The voice-input gate is one reconciler-owned negative marker | accepted |
| [0140](0140-a-missing-microphone-degrades-aec-never-output.md) | A missing microphone degrades AEC, never output | accepted |
| [0142](0142-the-ble-connection-event-reservation-is-re-requested-never-watched.md) | The BLE connection-event reservation is re-requested, never watched | accepted |
| [0152](0152-local-silero-on-the-aec-stream-is-the-endpointer-server-vad-stays-off.md) | Local Silero on the AEC stream is the endpointer; provider server VAD stays off | its "knob remains for experiments" clause superseded by 0244 |
| [0153](0153-failure-cues-are-pre-rendered-and-content-addressed-never-streamed.md) | Failure cues are pre-rendered and content-addressed on disk, never streamed at play time | accepted |
| [0154](0154-reactive-cues-never-cool-down-proactive-cues-are-rate-limited.md) | Reactive cues never cool down; proactive cues are rate-limited | amended by 0215 |
| [0190](0190-chip-aec-identity-keys-only-physics.md) | Chip-AEC alignment identity compares only physics | amended by 0223 |
| [0217](0217-a-streambox-runs-the-assistant-only-while-a-mic-bearing-remote-is-paired.md) | A streambox runs the assistant only while a mic-bearing remote is paired | decision 5 superseded by 0242; amended by 0363, 0372 |
| [0223](0223-a-moved-reference-queue-is-what-k-absorbs.md) | A moved reference queue is what K absorbs, not a staleness signal | accepted |
| [0224](0224-the-aec-bridge-starts-on-a-reconciler-published-ready-marker.md) | The AEC bridge starts on a reconciler-published ready marker | RestartSec superseded by 0267 |
| [0239](0239-the-voice-daemon-not-jasper-control-plays-the-mic-loss-cue-at-shutdown.md) | The voice daemon plays the mic-loss cue at shutdown; jasper-control has no player | the cue superseded by 0340; amended by 0240 |
| [0240](0240-mic-absence-reason-is-a-code-vocabulary.md) | The voice-input-absent marker's `reason=` is a closed code vocabulary; `detail=` carries the prose | accepted |
| [0244](0244-the-server-vad-path-is-deleted-not-kept-as-a-knob.md) | The server-VAD path is deleted, not kept as a knob | amended by 0294 |
| [0246](0246-arbitration-is-the-whole-of-peering.md) | Arbitration is the whole of peering | accepted; its wire-version rule amended by 0531 |
| [0340](0340-microphone-absence-is-silent.md) | Microphone absence is silent | accepted |
| [0450](0450-the-xvf3800-chip-is-the-only-echo-canceller.md) | The XVF3800 chip is the only echo canceller | accepted |
| [0458](0458-there-is-one-audio-input-path.md) | There is one audio input path | accepted |
| [0531](0531-every-speaker-that-hears-the-wake-enters-the-ranking.md) | Every speaker that hears the wake enters the ranking | accepted; amends 0127 |

### Control plane, state & observability

| ADR | Decision | Status |
|---|---|---|
| [0103](0103-config-apply-restarts-clear-the-flap-counter.md) | A deliberate config-apply restart clears `NRestarts`, and that erasure is accepted | accepted |
| [0104](0104-per-daemon-memory-caps-stay-deferred.md) | Per-daemon memory caps and systemd-oomd stay deferred until a named trigger fires | accepted |
| [0143](0143-observability-has-three-planes-and-debug-verbosity-is-additive-only.md) | Observability has three planes, and debug verbosity is additive only | accepted |
| [0144](0144-diagnostics-leave-the-box-over-ssh-not-over-the-lan.md) | Diagnostics leave the box over SSH, not over the LAN | accepted |
| [0146](0146-userspace-liveness-is-two-software-layers-and-three-deferred-dials.md) | Userspace liveness is two software layers, and three deferred dials | its reboot ladder superseded by 0487; `SystemSupervisor` stands |
| [0225](0225-accessory-bridges-share-one-interpreter.md) | Accessory bridges share one interpreter | amended by 0372 |
| [0233](0233-one-reader-per-fact-two-surfaces-one-doctor.md) | One reader per fact, two surfaces, one doctor | rule 2 `/state` superseded by 0270, rule 3 amended by 0270 |
| [0243](0243-a-secret-is-replaced-whole-by-one-redactor-per-language.md) | A secret is replaced whole, by one redactor per language | accepted |
| [0245](0245-state-audio-graph-section-deleted.md) | `/state.audio_graph` section deleted | accepted |
| [0251](0251-jasper-control-parks-on-a-bind-failure.md) | jasper-control parks on a bind failure instead of rebooting the box | its exit-78 handler removed by 0487 |
| [0270](0270-state-is-the-daemons-posture-and-a-health-fact-is-a-snapshot.md) | `/state` is the daemon's posture, and a health fact is a snapshot | accepted |
| [0349](0349-jasper-heal-is-deleted.md) | jasper-heal is deleted | accepted |
| [0350](0350-agents-change-settings-through-the-owner-function-and-jasper-settings.md) | Agents change settings through the owner function and jasper-settings | accepted |
| [0372](0372-a-remote-mic-is-armed-only-after-its-adapter-runs.md) | A remote mic is armed only after its adapter runs | accepted |
| [0451](0451-the-lan-is-the-trust-boundary.md) | The LAN is the trust boundary; the control-token gate is deleted | accepted |
| [0488](0488-the-doctors-report-is-a-contract.md) | The doctor's report is a contract: evidence, cause first, one owner per verdict | accepted; extends 0233, 0270; amends 0242 |
| [0512](0512-state-carries-no-volume-policy-block.md) | `/state` carries no volume-policy block | accepted |
| [0515](0515-the-home-assistant-status-is-probed-inside-jasper-control.md) | The Home Assistant status is probed inside jasper-control | accepted |

### Web & UI

| ADR | Decision | Status |
|---|---|---|
| [0120](0120-one-management-frontend-gated-by-capability.md) | One management frontend for every install profile, gated by capability | accepted |
| [0187](0187-park-presentation-is-the-system-screen-only.md) | Park presentation is the system screen, not a banner | accepted |
| [0253](0253-web-ia-manifest-and-url-policy.md) | Web IA — manifest ownership, hub scope, and URL-move policy | §7 amended by 0268; §3 amended by 0520 |
| [0268](0268-the-conf-parity-exception-set-lives-in-the-test.md) | The conf-parity exception set lives in the test | accepted |
| [0520](0520-one-web-server-picks-the-page-by-its-public-path.md) | One web server picks the page by its public path | accepted |

### Tuning & measurement

#### Speaker: crossover, drivers, active speaker, voicing, baffle

| ADR | Decision | Status |
|---|---|---|
| [0207](0207-tier-1-prescription-bounds-demote-a-cut-is-the-prescribers-to-spend.md) | Tier-1 prescription bounds demote — a cut is the prescriber's to spend | amended by 0367; §3 emitter count lockstep and blend filter-outside-region bar superseded by 0461 |
| [0210](0210-polarity-has-two-frames-and-one-conversion-owner.md) | Polarity has two frames, and one conversion owner | accepted |
| [0212](0212-way-1-reuses-the-existing-layers-it-does-not-fork-them.md) | Way-1 reuses the existing layers; it does not fork them | base-trim refusal and journal line superseded by 0418; the `full_range` level figure by 0486 |
| [0216](0216-curve-slots-are-fixed-so-a-quiet-save-takes-the-live-edit-path.md) | Curve slots are fixed, so a quiet save takes the live-edit path | its moved-`Gain` hold-back superseded by 0219 |
| [0258](0258-the-topology-vocabulary-is-sides-by-driver-roles-and-cardioid-is-a-variant-of-the-bass-role.md) | The topology vocabulary is sides × driver roles, and cardioid is a variant of the bass role | rule 3's per-side room set amended by 0467; its measured-once wording narrowed by 0316 |
| [0263](0263-a-ring-ended-camilladsp-graph-takes-the-ring-geometry.md) | A ring-ended CamillaDSP graph takes the ring geometry | accepted |
| [0283](0283-camilladsp-starts-only-on-a-graph-proved-against-its-own-topology.md) | CamillaDSP starts only on a graph proved against its own topology | amended by 0349 |
| [0302](0302-the-speaker-program-is-explicit.md) | The Speaker program is explicit | its pair-tolerance sentence superseded by 0341 |
| [0323](0323-speaker-setup-binds-by-driver-computes-on-read.md) | Speaker setup binds a pasted reply by driver, computes the safety profile on read, and builds the crossover preview on request | accepted; §2 amended by 0485 for the role `full_range`, its provenance badges by 0519 |
| [0330](0330-speaker-setup-resolves-inputs-on-the-server.md) | The server resolves speaker setup inputs | role-only legacy authority superseded by 0379 |
| [0339](0339-declared-topology-and-observed-hardware-have-separate-owners.md) | Declared topology and observed hardware have separate owners | accepted |
| [0367](0367-a-drivers-declared-band-bounds-a-boost-and-discloses-a-cut.md) | A driver's declared band bounds a boost; a cut outside it is admitted and disclosed | partly superseded by 0374, 0385, 0461 |
| [0374](0374-every-prescribed-filter-sits-inside-the-evaluators-domain.md) | Every prescribed filter, in band or not, sits inside the evaluator's domain | accepted |
| [0377](0377-a-retired-preset-id-refuses-as-an-unknown-preset.md) | A retired preset id is not kept; it refuses as an unknown preset | accepted |
| [0379](0379-a-stored-driver-declaration-in-a-retired-shape-refuses-by-its-field.md) | A stored driver declaration in a retired shape refuses by its field | amended by 0519 for keys with no reader; on a normal speaker, which has no driver cards, the rows of another layout wait for that layout |
| [0382](0382-a-tweeters-cap-is-declared-or-derived-else-the-plan-refuses-by-name.md) | A tweeter's cap is declared or derived, else the plan refuses by name | accepted; the full-range figure superseded by 0486 |
| [0384](0384-the-speaker-is-its-declared-components.md) | The speaker is its declared components | accepted; §4's sealed-cabinet check superseded by 0519 |
| [0388](0388-a-declared-geometry-that-carries-front-wall-m-refuses-by-that-field.md) | A declared rig geometry that carries `front_wall_m` refuses by that field | accepted |
| [0402](0402-the-blend-band-is-the-crossovers-own-overlap-band.md) | The blend band is the crossover's own overlap band | §1 partly superseded by 0461 (the band advises, under `advisory_thresholds`) |
| [0426](0426-the-program-graph-has-one-shape.md) | The program graph has one shape | accepted; its protection-slope refusal superseded by 0446 |
| [0444](0444-a-speaker-trial-is-optional-and-plays-its-whole-candidate.md) | A speaker trial is optional, and it plays its whole candidate | accepted; §2's default-preview clause amended by 0449 |
| [0446](0446-a-declared-tweeter-protection-slope-discloses-the-corner-still-refuses.md) | A declared tweeter protection slope discloses; the corner still refuses | accepted |
| [0447](0447-the-applied-source-names-no-declaration-hash.md) | The applied source names no declaration hash | accepted |
| [0449](0449-a-speaker-change-applies-without-a-preview-by-default.md) | A speaker change applies without a preview by default | accepted |
| [0462](0462-the-protection-floor-is-judged-on-what-the-boosts-do-below-it.md) | The protection floor is judged on what the boosts do below it | accepted; rule 1 amended by 0472; rule 7 amended by 0476 |
| [0464](0464-driver-timing-has-one-estimator.md) | Driver timing has one estimator: the fit of the measured sum | accepted |
| [0465](0465-a-tuning-calls-base-is-the-applied-tune-else-the-declared-tune.md) | A tuning call's base is the applied tune, else the declared tune | accepted; an applied tune that does not load, or that was made for other drivers or another layout, is no base: `apply --reset all` leaves it |
| [0466](0466-driver-level-trims-have-one-solver-and-the-solver-never-writes.md) | Driver level trims have one solver, and the solver never writes | accepted |
| [0469](0469-the-first-speaker-round-prices-the-crossover-corner.md) | The first speaker round prices the crossover corner | accepted; decision 1 amended by 0475 |
| [0470](0470-a-roles-minimum-crossover-slope-is-the-steepest-that-any-of-its-targets-declares.md) | A role's minimum crossover slope is the steepest that any of its targets declares | accepted |
| [0471](0471-the-crossover-floor-is-the-hard-limit-the-tweeters-band-edge-is-an-advisory.md) | The crossover floor is the hard limit; the tweeter's band edge is an advisory | accepted; rules 1 and 5 amended by 0476 |
| [0472](0472-a-boost-below-a-drivers-band-edge-is-an-advisory.md) | A boost below a driver's band edge is an advisory; below a declared protection floor it is refused | accepted; rule 3 amended by 0473; rule 6 amended by 0476 |
| [0473](0473-the-protection-floors-gain-test-measures-from-the-declared-floor.md) | The protection floor's gain test measures from the declared floor | accepted |
| [0474](0474-the-driver-fit-fits-at-the-corner-the-tune-will-have.md) | The driver fit fits at the corner the tune will have | accepted |
| [0475](0475-the-corner-table-prices-the-tune-that-the-driver-fit-would-make-at-each-corner.md) | The corner table prices the tune that the driver fit would make at each corner | accepted |
| [0476](0476-the-protection-floor-judges-boosts-with-todays-declared-floor.md) | The protection floor judges a tune's boosts with today's declared floor, at the desk and again before sound | accepted; amended by 0477 |
| [0485](0485-a-full-range-side-of-a-speaker-needs-no-driver-declaration.md) | A full-range side of a speaker needs no driver declaration | accepted; a speaker with one full-range output and no subwoofer gets no program yet: its tuned graph would have one channel, and the ring takes two or more |
| [0502](0502-the-driver-limiters-clip-hard-at-the-same-ceiling.md) | The driver limiters clip hard at the same ceiling | accepted |
| [0519](0519-a-declaration-key-with-no-reader-is-dropped-on-read.md) | A declaration key with no reader is dropped on read | accepted |

#### Room and bass: room correction, bass extension, boundary

| ADR | Decision | Status |
|---|---|---|
| [0256](0256-the-room-ceiling-follows-the-applied-tunes-trusted-floor-and-room-correction-is-per-cabinet.md) | The room ceiling follows the applied tune's trusted floor, and room correction is per cabinet | §4 seat default amended by 0260, §2 cut cap amended by 0343, §2 trend amended by 0421; §4 superseded by 0461 |
| [0257](0257-bass-extension-resumes-rebased-on-wired-capture-and-validated-in-room-below-the-ceiling.md) | Bass extension resumes, rebased on wired capture and validated in-room below the ceiling | §1 amended by 0259, §3 superseded by 0260 |
| [0259](0259-room-correction-and-bass-extension-are-layers-of-the-one-tuning-toolbox.md) | Room correction and bass extension are layers of the one tuning toolbox | §4 amended by 0265, §1 superseded by 0303 |
| [0260](0260-poses-are-flexible-and-categorized-and-bass-extension-has-no-nearfield-rung.md) | Poses are flexible and categorized, and bass extension has no nearfield rung | amended by 0277, 0278, 0360; §4 superseded by 0366; §3's seat fit and protection ladder superseded in part by 0429; §3's rung clauses superseded by 0431 |
| [0286](0286-installation-context-guides-bass-trials.md) | Installation context guides bass trials | accepted |
| [0287](0287-native-bass-range-is-not-a-driver-limit.md) | Native bass range is not a driver limit | accepted |
| [0303](0303-a-trial-plays-the-candidate-as-composed.md) | A trial plays the candidate as composed; the layer order is speaker → room → bass; the composer owns inherit/clear semantics | accepted; line 19 superseded in part by 0436 (a rear trial plays bass and room off) |
| [0312](0312-the-ladder-has-no-rebuild-to-compare.md) | The ladder has no rebuild to compare | accepted |
| [0317](0317-wall-placement-starts-at-the-cabinet-back.md) | Wall placement starts at the cabinet back | `front_wall_m` reading superseded by 0388; the advisory-only front distance amended by 0427; line 27's no-gap-to-delay rule superseded by 0425 |
| [0343](0343-the-room-cut-floor-is-a-disclosure-not-a-refusal.md) | The room cut floor is a disclosure, not a refusal | accepted; §3 superseded by 0461 |
| [0352](0352-the-shaped-bass-boost-is-a-linkwitz-transform-reached-through-the-loudness-delta.md) | The shaped bass boost is a Linkwitz transform reached through the Loudness delta | amended by 0359; its owed live ladder superseded by 0431; §1 partly superseded by 0461 (the descriptor keeps only the bounds that refuse; its taste ranges advise at the bass door) |
| [0359](0359-the-bass-boost-plays-at-every-volume-and-gives-way-only-near-clip.md) | The bass boost plays at every volume and gives way only near clip | §1's plain shelf, §3's loading of a stored ADR-0352 section and the downgrade advice superseded by 0381 |
| [0381](0381-a-stored-bass-section-in-the-adr-0352-form-refuses-by-its-field.md) | A stored bass section in the ADR-0352 form refuses by its field | accepted |
| [0398](0398-the-bass-alignment-fit-reads-a-woofers-near-field-curve.md) | The bass alignment fit reads a woofer's near-field curve | §1 amended by 0419 |
| [0401](0401-predicted-topology-corners-get-a-shortlist-order.md) | Predicted topology corners get a shortlist order | accepted |
| [0419](0419-the-bass-alignment-fit-reads-only-trusted-bins.md) | The bass alignment fit reads only trusted bins | accepted |
| [0421](0421-bass-has-a-preview-model-the-in-room-preview-adds-the-composed-boost.md) | Bass has a preview model: the in-room preview adds the composed boost | accepted |
| [0424](0424-the-applied-speaker-tune-carries-its-woofers-trusted-floor.md) | The applied speaker tune carries its woofer's trusted floor | accepted |
| [0427](0427-the-derived-gate-floor-counts-the-declared-wall-behind-the-speaker.md) | The derived gate floor counts the declared wall behind the speaker | accepted |
| [0429](0429-one-in-room-program-the-room-round-plays-with-bass-and-room-off.md) | One in-room program: the room round plays with bass and room off | accepted; §1's `bass/axis` rule and its bass-run clauses superseded by 0431 |
| [0431](0431-the-bass-level-ladder-is-retired.md) | The bass level ladder is retired | accepted |
| [0441](0441-bass-added-after-room-is-a-design-on-the-in-room-set-and-a-trial.md) | Bass added after room is a design on the in-room set and a trial | accepted |
| [0445](0445-room-is-done-when-it-is-applied-trial-or-not.md) | Room is done when it is applied, trial or not | accepted |
| [0467](0467-a-speaker-with-two-sides-gets-one-room-correction-for-both.md) | A speaker with two sides gets one room correction for both | accepted |

#### Cardioid

| ADR | Decision | Status |
|---|---|---|
| [0316](0316-rear-woofer-outputs-have-a-physical-variant-identity.md) | Rear woofer outputs have a physical variant identity | accepted |
| [0318](0318-rear-calibration-separates-acoustic-targets-from-electrical-settings.md) | Rear calibration separates acoustic targets from electrical settings | lines 22–23's no-inference rule and the diagnostic seed superseded by 0425; the acoustic-targets case, FIR, front chain, boundary filters, common delay and handoff metadata superseded by 0480; "one document, one cabinet; stereo has two documents" superseded by 0481; `subsample` on the compiled path amended by 0322 |
| [0322](0322-rear-calibration-is-a-candidate-section.md) | Rear calibration is a candidate section, spliced ahead of the role chain | headroom amended by 0324; `fir` and wall-gap limits superseded by 0480; room-band overlap disclosure retired under 0479; soft-clip wording amended by 0502 |
| [0324](0324-cardioid-headroom-is-the-stages-evaluated-peak.md) | The cardioid headroom charge is the stage's evaluated peak | charge decision superseded by 0385; soft-clip wording amended by 0502; the charge of the front chain superseded by 0480 |
| [0325](0325-rear-program-compares-measured-symptoms-and-previews-by-superposition.md) | The rear program compares measured symptoms and previews by superposition | §3's composed pair candidate superseded by 0386; §2's headroom-change figure by 0396 |
| [0326](0326-rear-stage-may-boost-within-the-headroom-charge.md) | A rear-stage filter may boost, bounded, because the headroom charge pays for it | rear-weight sentence amended by 0327; the `headroom_charge_db` disclosure superseded by 0396; soft-clip wording amended by 0502; the charge of the front chain superseded by 0480 |
| [0327](0327-rear-weight-is-a-boost-on-both-rear-branches.md) | The rear weight is a boost on both rear branches, never front attenuation | accepted |
| [0329](0329-cardioid-on-off-is-an-audition-layer.md) | Cardioid on/off is an audition layer | the level match's `+ relative_charge` term superseded by 0396 |
| [0335](0335-dynamic-bass-reduction-is-common-across-the-cardioid-pair.md) | Dynamic bass reduction is common across the cardioid pair | accepted |
| [0336](0336-the-seat-trial-judges-rear-and-room-from-the-same-seat-takes.md) | The seat trial judges rear and room from the same seat takes | amended by 0383; its no-rank rule amended by 0401 (predicted corners); its `rear/seat` purposes and room-fit consequence superseded by 0436 |
| [0353](0353-the-cabinet-model-is-an-optional-laptop-aid.md) | The cabinet model is an optional laptop-side aid | accepted |
| [0386](0386-a-rear-pair-take-clears-the-rear-layer-at-the-door.md) | A rear pair take clears the rear layer at the door | accepted |
| [0396](0396-one-reporter-of-a-rear-sections-charge.md) | One reporter of a rear section's charge | accepted |
| [0425](0425-the-rear-seed-is-computed-from-the-declared-geometry.md) | The rear seed is computed from the declared geometry | accepted; §6's muted-reference sentence superseded by 0436; §4 and §5 amended by 0438; superseded by 0479 |
| [0436](0436-the-cardioid-default-one-pair-take-then-one-seat-trial-against-the-rear-off-base.md) | The cardioid default: one pair take, then one seat trial against the rear-off base | accepted; the `rear_behind` entry of `rear/pair` superseded by 0498; §4's rear-off base on a first build superseded by 0509 |
| [0438](0438-the-computed-rear-seed-at-its-bands-edges.md) | The computed rear seed at its band's edges | decisions 1 and 2 (the seed's gaps) superseded by 0479; decision 3 in force |
| [0479](0479-the-cardioid-is-computed-from-the-cabinet.md) | The cardioid is computed from the cabinet | accepted |
| [0480](0480-the-rear-document-holds-only-what-the-stage-plays.md) | The rear document holds only what the stage plays | accepted |
| [0481](0481-one-rear-document-drives-the-rear-stage-of-every-side.md) | One rear document drives the rear stage of every side | accepted |
| [0483](0483-rear-off-is-the-same-rear-document-muted-and-charged-as-if-it-plays.md) | Rear off is the same rear document, muted, and it is charged as if it plays | accepted |
| [0498](0498-the-registry-offers-no-pose-0-1-m-behind-the-cabinet.md) | The registry offers no pose 0.1 m behind the cabinet | accepted |
| [0509](0509-save-to-speaker-plays-the-computed-cardioid.md) | "Save to speaker" plays the computed cardioid when the cabinet sizes are known | accepted |

#### Measurement: captures, sweeps, microphones, calibration, the engine and its records

| ADR | Decision | Status |
|---|---|---|
| [0002](0002-measure-again-discriminator.md) | "Would measuring again plausibly fix it?" separates a capture defect from a description of the world | its alignment-trust-floor refusal superseded by 0180 |
| [0003](0003-prediction-gate-frame.md) | A gate's two terms must be the same instrument at the same position — the prediction gate's frame | accepted |
| [0005](0005-fader-bound-asymmetric-record-point.md) | A fader position tracked across a fallible write is a LOWER BOUND, recorded on an asymmetric point | accepted |
| [0007](0007-refuse-dont-mislead-when-begins-are-gated.md) | Refuse, don't mislead — a gated session never prompts a pose its mover cannot reach | accepted |
| [0008](0008-every-begin-is-gated-no-release-order-coupling.md) | Every begin is gated, including the on-axis ones — and a gated shape may not introduce release-order coupling | amended by 0534: the hold also measures the ceiling of the run |
| [0009](0009-measurement-volume-hold-is-not-gated-on-observation.md) | The measurement-volume hold is the safety ledger's integrity, not forensics — it is never gated on a diagnostics flag | accepted |
| [0010](0010-candidate-build-commits-nothing.md) | A candidate build commits nothing — and the accountability gate lives outside the builder | accepted |
| [0011](0011-prescription-is-never-inherited.md) | A prescription is one round's explicit instruction — never inherited, and validated against its own round's corner | accepted |
| [0012](0012-design-axis-is-a-member-of-the-walk.md) | The design axis is a MEMBER of the post-apply walk, not just the anchor in front of it | accepted |
| [0013](0013-poses-are-absolute-and-the-actor-is-the-microphone.md) | Every prompted pose is ABSOLUTE, measured from the mark — and the actor is the microphone | accepted |
| [0015](0015-only-an-accepted-verdict-grades-the-round.md) | Only an accepted verdict grades the round — a session ending on a terminal rejection writes no receipt | accepted |
| [0016](0016-reference-mark-is-an-identity-not-a-coordinate.md) | The reference mark is a stable identity, not a coordinate — and it has exactly one owner | accepted; no record carries the mark and nothing compares two of them, so its constant is deleted |
| [0017](0017-retention-keeps-the-raw-capture.md) | Position retention keeps the RAW capture, never a derived summary — and the fail-soft boundary sits at the caller | accepted |
| [0019](0019-declared-metadata-gap-never-refuses-a-session.md) | A declared-metadata gap on an optional surface never refuses the session — it degrades to the default | accepted |
| [0179](0179-the-tuning-engines-seams-are-async-and-a-release-completes-before-cancellation-propagates.md) | The tuning engine's seams are async, and a release completes before cancellation propagates | accepted; amended by 0510 |
| [0180](0180-the-alignment-trust-floor-discloses-it-does-not-refuse.md) | The alignment trust floor discloses; it stopped refusing at the nanny burn-down | accepted |
| [0188](0188-wired-first-measurement-relay-parked.md) | Wired-first measurement; relay parked | §§2–3 superseded by 0222, §1 amended by 0296 |
| [0192](0192-the-campaign-is-the-validation.md) | The campaign is the validation | §3 superseded in part by 0360; §2 superseded by 0416; its repeat-floor authority superseded by 0341 |
| [0193](0193-the-audition-door-is-a-runtime-only-swap.md) | The audition door is a runtime-only swap | accepted |
| [0194](0194-the-flat-spec-frame-and-its-ceiling.md) | The flat-spec reference is the low-mid band, and the graded ceiling follows the microphone | accepted; the grade and its ceiling superseded by 0505 |
| [0198](0198-the-unwired-engine-verb-half-is-deleted.md) | The unwired engine verb half is deleted | ledger lines superseded by 0410; amended by 0510 |
| [0200](0200-the-measurement-toolbox-is-microphone-only.md) | The measurement toolbox is microphone-only | point 3 amended by 0360 |
| [0201](0201-fdw-stays-out-of-the-correction-path-funded-as-diagnostic-evidence.md) | FDW stays out of the correction path; funded as diagnostic evidence | accepted |
| [0202](0202-audibility-weighted-co-metrics-beside-the-band-grade.md) | Audibility-weighted co-metrics beside the band grade | decisions 1 and 2 superseded by 0505 |
| [0203](0203-the-incumbent-tune-retires-recommissioning-is-structure-first.md) | The incumbent tune retires; recommissioning is structure-first | its timing step superseded by 0319 |
| [0204](0204-per-tool-contracts-live-in-the-tool-the-operator-surface-is-tiered.md) | Per-tool contracts live in the tool; the operator surface is tiered | §1-§2 amended by 0393; §3-§4 superseded by 0460; §3 also by 0463 |
| [0219](0219-a-durable-save-that-moves-only-a-trim-writes-in-place.md) | A durable save that moves only a trim writes in place | accepted |
| [0222](0222-the-relay-is-deleted-the-wired-microphone-is-the-only-capture-path.md) | The relay is deleted; the wired microphone on jts.local is the only capture path | amended by 0255 |
| [0230](0230-the-summed-graph-commissioning-lane-is-deleted.md) | The summed-graph commissioning lane is deleted | accepted |
| [0237](0237-a-tuning-tools-stdout-is-its-answer.md) | A tuning tool's stdout is its answer | amended by 0356 |
| [0255](0255-every-product-measures-through-the-wired-microphone.md) | Every product measures through the wired microphone | accepted |
| [0277](0277-the-seat-cloud-adds-eleven-positions-without-renaming-saved-cubes.md) | The seat cloud adds eleven positions without renaming saved cubes | amended by 0366 |
| [0274](0274-frequency-charts-share-display-preparation.md) | Frequency charts share display preparation | accepted |
| [0265](0265-the-mic-calibration-door-is-a-cli-verb-and-the-daemons-root-mounted-routes-are-gone.md) | The mic calibration door is a CLI verb; the daemon's root-mounted routes are gone | accepted |
| [0278](0278-measurement-purpose-is-independent-of-position.md) | Measurement purpose is independent of position | amended by 0360 |
| [0285](0285-wake-detection-is-off-for-the-whole-measurement-hold.md) | Wake detection is off for the whole measurement hold | amended by 0305 |
| [0288](0288-the-v1-commissioning-lane-is-deleted.md) | The v1 commissioning lane is deleted | accepted |
| [0296](0296-one-executor-lives-in-the-daemon.md) | One executor lives in the daemon; every mover is a client of one gate | `jasper-measure` paragraph superseded by 0342 |
| [0297](0297-the-plan-is-posted-in-the-run-body.md) | The plan is posted in the run body; the staged spool is deleted | accepted |
| [0298](0298-tiers-and-stages-retire.md) | Tiers and stages retire; the program registry is the only pose vocabulary | amended by 0366 |
| [0299](0299-one-evidence-manifest-per-run.md) | One evidence manifest per run, written by the executor | per-take content list superseded by 0395, its capabilities by 0530 |
| [0300](0300-one-fault-registry.md) | One fault registry: code, household copy, next action, retriable | accepted |
| [0301](0301-an-intact-trial-capture-is-the-measured-requirement.md) | The listening flag retires; an intact trial capture is the measured requirement; verification is advice | accepted |
| [0305](0305-the-measurement-hold-spans-a-whole-run.md) | The measurement hold spans a whole run from the mover's join | accepted |
| [0309](0309-the-level-statistic-is-the-loudest-half-second.md) | The level statistic is the loudest half-second | accepted |
| [0311](0311-a-run-plays-at-one-session-level.md) | A run plays at one session level | accepted; its one session level superseded by 0403 §4 and 0423 §1 |
| [0319](0319-timing-measured-once-with-confidence.md) | Timing is measured once with confidence | reset rule amended by 0345 |
| [0328](0328-the-measurement-band-is-the-audio-band.md) | The measurement band is the audio band; the only protective band edge is a high-frequency driver's floor | accepted |
| [0331](0331-applied-tune-reads-use-the-saved-artifact.md) | Applied tune reads use the saved artifact | EQ status dry-run superseded by 0332 |
| [0332](0332-eq-status-checks-inputs-without-building-dsp.md) | EQ status checks inputs without building DSP | accepted |
| [0341](0341-fit-repeat-spread-comes-from-the-rounds-mark-pairs.md) | Fit repeat spread comes from the round's mark pairs | accepted; supersedes repeat-floor authority in 0192 and 0302 |
| [0342](0342-one-measurement-path.md) | One measurement path; `jasper-measure` is retired | accepted |
| [0344](0344-every-round-view-answer-carries-one-envelope.md) | Every round-view answer carries one envelope | §1's home and scope and §4's `ANSWER_SCHEMAS` clause superseded by 0387; §3 amended by 0389 for the `jasper-round` action verbs |
| [0345](0345-a-timing-reading-that-is-not-comparable-never-asks-for-a-reset.md) | A timing reading that is not comparable never asks for a reset | §1's rear-headroom fold superseded by 0385; its `entry_grade` note by 0390 |
| [0346](0346-analysis-views-never-write-a-rounds-evidence.md) | Analysis views never write a round's evidence | §3 superseded by 0371; its rejected bank-time H2/H3 reading superseded by 0394 |
| [0354](0354-every-take-keeps-its-measured-impulses.md) | Every take keeps its measured impulses | §3 amended by 0397 |
| [0355](0355-take-views-read-the-way-rew-reads-traces.md) | Take views read the way REW reads traces | amended by 0358; §1 amended by 0397 |
| [0356](0356-a-views-artifact-is-a-file.md) | A view's artifact is a file | accepted |
| [0357](0357-the-decay-view-reads-reverberation-from-the-kept-impulse.md) | The decay view reads reverberation from the kept impulse | accepted |
| [0358](0358-one-level-rule-for-b-versus-a.md) | One level rule for "B vs A" | accepted; its `bass-compare` reader superseded by 0431 |
| [0360](0360-near-field-driver-takes-are-reference-evidence-one-driver-per-pose.md) | Near-field driver takes are reference evidence, one driver per pose | amended by 0362, 0398; §1, §3 and §5's key superseded by 0366; the status line's named splice hole superseded by 0380; the stereo pair's offer amended by 0482 |
| [0361](0361-a-near-field-take-levels-itself-to-80-db-at-the-microphone.md) | A near-field take levels itself to 80 dB at the microphone | §3 amended by 0364, §2 superseded by 0365, §1 amended by 0403 |
| [0362](0362-the-near-field-rows-take-each-woofer-at-15-and-30-mm.md) | The near-field rows take each woofer at 15 and 30 mm, with no re-seat | accepted |
| [0364](0364-a-takes-level-is-read-from-its-located-sweeps-in-their-band.md) | A take's level is read from its located sweeps, in their band | accepted; §1 amended for probes by 0442 |
| [0365](0365-a-drivers-pose-finds-its-level-with-a-probe.md) | A driver's pose finds its level with a probe | §1 amended by 0405; §3 and its log line amended by 0411; §3 amended by 0422, 0442 |
| [0366](0366-one-pose-model-a-level-found-at-the-pose-and-a-band-stated-from-it.md) | One pose model, a level found at the pose, and a band stated from it | §6's retired-id and retired-layout keeping superseded by 0377; §3 amended by 0400; §2 amended by 0403; §2's bass ladder and §6's `bass/axis` row superseded by 0431; §6's `rear/pair` row superseded by 0436; the `rear_behind` layout superseded by 0498 |
| [0370](0370-each-run-purpose-declares-what-it-plays-and-a-bass-run-plays-with-room-off.md) | Each run purpose declares what it plays; a bass run plays with room off | §1's rear row amended by 0386, §5's rise formula superseded by 0385, §5 superseded by 0413, §1's base rule superseded in part by 0429; §1's bass row superseded by 0431; §5's bass lift superseded by 0432; §1's rear row superseded in part by 0436 |
| [0371](0371-a-rounds-evidence-packet-is-built-once-when-it-is-banked.md) | A round's evidence packet is built once, when it is banked | §2's rebuild of a banked round with no stored packet and §3's old-round fingerprint superseded by 0383 |
| [0373](0373-a-room-bass-or-rear-take-banks-its-analysed-curves-on-its-record.md) | A room, bass or rear take banks its analysed curves on its record | §1-§3 superseded by 0383; §4's measurements page says it in words, and its data keeps the code |
| [0380](0380-the-capability-stub-table-is-gone.md) | The capability stub table is gone; an analysis gap is tracked where its work is planned | accepted |
| [0383](0383-one-take-record-for-every-purpose.md) | One take record for every purpose | §3 and §7 superseded by 0395; §4's removal condition amended by 0395; the round-gate room ceiling superseded by 0400; its three-occurrence MEASURE consequence amended by 0434 |
| [0385](0385-the-program-charge-is-the-emitted-graphs-peak-with-one-margin.md) | The program charge is the emitted graph's peak, with one margin | accepted; §5 superseded by 0413; the charge of a muted rear stage amended by 0483 |
| [0387](0387-the-tuning-clis-answer-through-one-envelope.md) | The tuning CLIs answer through one envelope | amended by 0389; §1 superseded by 0460 |
| [0389](0389-the-jasper-round-action-verbs-answer-through-the-envelope.md) | The jasper-round action verbs answer through the envelope | accepted; §4 superseded in part by 0413; §3's `levels` superseded by 0431 |
| [0390](0390-there-is-no-discrete-before.md) | There is no discrete "before" | accepted |
| [0391](0391-one-comparand-rule.md) | One comparand rule | accepted; §1's ladder clause and its `bass-compare` reader superseded by 0431 |
| [0392](0392-classify-features-reads-each-kept-takes-impulse.md) | classify-features reads each kept take's impulse | §4's `classification_no_admissible_captures` superseded by 0404 |
| [0393](0393-a-tools-catalog-row-is-the-source-of-its-help-and-its-menu-line.md) | A tool's catalog row is the source of its help and its menu line | accepted; §4 and §6 superseded by 0460 |
| [0394](0394-the-distortion-reading-banks-at-capture-on-the-take.md) | The distortion reading banks at capture, on the take | accepted |
| [0395](0395-the-run-manifest-keeps-pointers.md) | The run manifest keeps pointers; each reader joins the records it reads | accepted; §8's ladder stop and its merged ladder manifest superseded by 0431 |
| [0397](0397-the-take-views-read-only-records.md) | The take views read only records | accepted; §1 amended by 0511 |
| [0400](0400-the-window-follows-the-pose-not-the-purpose.md) | The window follows the pose, not the purpose | the fallback room ceiling superseded by 0424 |
| [0403](0403-one-level-solver-at-every-pose-no-saved-volume.md) | One level solver at every pose; no saved volume | §3 amended by 0405, 0406 and 0407; §4 amended by 0408 and superseded in part by 0423; its bass ladder sentences superseded by 0431; §4's first-seat bound on a run's fader superseded by 0432 |
| [0404](0404-one-code-for-a-round-with-no-take-a-view-can-read.md) | One code for a round with no take a view can read | accepted |
| [0405](0405-every-level-probe-starts-at-minus-60-dbfs-at-the-output.md) | Every level probe starts at −60 dBFS at the output | accepted; §2 superseded in part by 0413 and 0431 |
| [0406](0406-a-close-set-is-one-candidate-graph.md) | A close set is one candidate graph | amended by 0408 |
| [0407](0407-a-branch-played-alone-plays-at-its-own-probes-level.md) | A branch played alone plays at its own probe's level | accepted |
| [0408](0408-over-a-timing-take-each-candidate-graph-probes-its-own-graph.md) | Over a timing take, each candidate graph probes its own graph | accepted; §1 extended by 0423; §3 superseded in part by 0413, 0423, 0431 and 0432; its stimulus-shape consequence amended by 0435 |
| [0410](0410-the-conductor-keeps-no-history-that-nothing-reads.md) | The conductor keeps no history that nothing reads | status-block line superseded by 0414 |
| [0411](0411-a-probe-solves-from-its-highest-step-never-a-step-over-its-loudest-reading.md) | A probe solves from its highest step, never a step over its loudest reading | §2 and Consequences corrected by 0412 |
| [0412](0412-adr-0411s-bound-is-relative-to-the-reading-it-keeps.md) | ADR-0411's bound is relative to the reading it keeps | accepted; §3's lost-frames clause amended by 0443 |
| [0413](0413-one-resolver-the-door-resolves-every-run-request.md) | One resolver: the door resolves every run request | accepted; §3's premise restated by 0429 and 0436 |
| [0414](0414-the-measurement-stepper-reads-the-live-state.md) | The measurement stepper reads the live state | accepted; §3's lock amended by 0533 |
| [0415](0415-the-verify-pilot-transfer-gate-is-gone.md) | The VERIFY pilot-transfer gate is gone | accepted |
| [0416](0416-the-measurement-overlays-go.md) | The measurement overlays go | accepted |
| [0417](0417-the-courtesy-prelude-announces-each-run-once.md) | The courtesy prelude announces each run once | accepted; §2's ladder clause superseded by 0431; §4's set key amended by 0433; §2's last sentence amended by 0440 |
| [0418](0418-the-measured-base-trim-record-goes.md) | The measured base-trim record goes | accepted; its Consequences' crossover-preview-fingerprint sentence superseded by 0447 |
| [0420](0420-a-round-goes-stale-only-when-a-layer-under-it-changes.md) | A round goes stale only when a layer under it changes | accepted; §5's "or bass" superseded in part by 0429; its rear-take consequence superseded by 0436; §3 amended by 0437 |
| [0422](0422-a-placement-gets-two-extra-takes-and-a-probe-at-its-ceiling-stops.md) | A placement gets two extra takes, and a probe at its ceiling stops | accepted; §1's operator-share sentence superseded by 0439; §2 amended by 0443 for a probe with a frame fault |
| [0423](0423-each-candidate-graphs-summed-set-levels-itself-at-every-spot.md) | Each candidate graph's summed set levels itself, at every spot | accepted; §2 and its bass ladder consequences superseded by 0431 |
| [0428](0428-a-placement-stops-after-two-attempts-with-the-same-fault-and-reading.md) | A placement stops after two attempts with the same fault and reading | accepted |
| [0430](0430-features-that-move-with-angle-stay-uncorrected.md) | Features that move with angle stay uncorrected | accepted; its five-pose consequence amended by 0435 |
| [0432](0432-rule-a-goes-no-run-cuts-a-shared-fader-by-a-declared-reserve.md) | Rule A goes: no run cuts a shared fader by a declared reserve | accepted |
| [0433](0433-a-passing-measure-take-is-kept-and-its-raise-rides-the-next-take.md) | A passing MEASURE take is kept, and its raise rides the next take | accepted; §3 and §5 amended by 0435 |
| [0434](0434-sweeps-per-take-are-a-preset-field.md) | Sweeps per take are a preset field | accepted; §4's sizing clause amended by 0440 |
| [0435](0435-the-express-speaker-layout-is-six-spots-with-one-sweep-off-the-mark.md) | The express speaker layout is six spots, with one sweep per driver off the mark | accepted |
| [0437](0437-a-rounds-staleness-is-judged-per-set.md) | A round's staleness is judged per set | accepted; §4's `upstream_changed` reading and the room-without-a-trial consequences superseded by 0445 |
| [0439](0439-the-per-pose-retry-cap-is-one-number.md) | The per-pose retry cap is one number | accepted |
| [0440](0440-a-capture-plan-entry-states-no-duration.md) | A capture-plan entry states no duration | accepted |
| [0442](0442-a-level-probe-reads-each-burst-it-heard-at-its-anchor.md) | A level probe reads each burst it heard at its anchor | accepted; its Consequences' frame-loss clause amended by 0443 |
| [0443](0443-a-take-whose-frame-ledger-names-lost-frames-is-never-levelled.md) | A take whose frame ledger names lost frames is never levelled | accepted; its `drift_baselines_disagree` arm superseded by 0506 |
| [0454](0454-the-measurement-gate-ends-at-the-declared-first-bounce.md) | The measurement gate ends at the declared first bounce | accepted |
| [0460](0460-the-agent-reaches-tuning-through-one-cli-and-one-skill.md) | The agent reaches tuning through one CLI and one Agent Skill | §8 amended by 0463 |
| [0461](0461-tuning-code-refuses-for-three-reasons-only.md) | Tuning code refuses for three reasons only | accepted |
| [0463](0463-the-skill-is-the-tuning-agents-reading-order.md) | The Skill is the tuning agent's reading order; `jts-tune docs` is its door on the speaker | accepted |
| [0468](0468-the-contract-that-schema-prints-is-the-contract-that-check-judges.md) | The contract that `schema` prints is the contract that `check` judges | accepted; rule 2 superseded by 0471 where a minimum crossover is declared |
| [0477](0477-a-measurement-session-does-not-open-when-one-roles-outputs-differ-in-protection-numbers.md) | A measurement session does not open when the outputs of one driver role would be played with different protection numbers | accepted |
| [0478](0478-the-admission-of-a-whole-speaker-take-judges-each-output-against-its-own-numbers.md) | The admission of a take that plays the whole speaker judges each output against its own numbers | accepted |
| [0482](0482-a-take-can-name-one-side.md) | A take can name one side | accepted; decisions 2 and 3 amended by 0484 |
| [0484](0484-a-takes-side-resolves-to-physical-outputs-from-the-topology-alone.md) | A take's side resolves to physical outputs from the topology alone | accepted |
| [0486](0486-the-microphone-finds-the-level-of-a-measurement-on-a-full-range-side.md) | The microphone finds the level of a measurement on a full-range side | accepted |
| [0505](0505-no-flatness-grade-is-computed.md) | No flatness grade is computed | accepted |
| [0506](0506-the-recorder-has-one-frame-count.md) | The recorder has one frame count | accepted |
| [0507](0507-a-banked-magnitude-is-the-twelfth-octave-mean.md) | A banked magnitude is the 1/12-octave mean | accepted |
| [0510](0510-one-owner-holds-the-fader-and-the-graph-during-a-measurement.md) | One owner holds the fader and the graph during a measurement | accepted; amends 0179 and 0198 |
| [0511](0511-a-take-banks-its-impulse-one-time.md) | A take banks its impulse one time | accepted; amends 0397 |
| [0530](0530-a-take-verdict-has-no-capabilities-list-and-no-delay-check.md) | A take verdict has no capabilities list and no delay check | accepted; amends 0299 |
| [0533](0533-the-run-state-has-one-lock-in-one-process.md) | The run state has one lock, in one process | accepted; amends 0414 |
| [0534](0534-the-placement-gate-holds-the-time-limit-of-a-run.md) | The placement gate holds the time limit of a run | accepted; amends 0008 |


## Superseded, or its subject deleted

| ADR | Decision | Status |
|---|---|---|
| [0006](0006-staged-walk-refuses-the-open.md) | A staged request the session cannot honour refuses the open — it never degrades to a different session | superseded by 0297 |
| [0014](0014-speculative-work-may-never-apply.md) | Speculative background work may never apply — and its failure is a non-event, never a capture failure | subject deleted by f63778f59 |
| [0018](0018-bass-extension-stays-parked.md) | `jasper/bass_extension/` stays PARKED — neither wired up nor deleted | superseded by 0257 |
| [0108](0108-a-latency-claim-is-earned-by-a-measured-artifact.md) | A low-latency route claim is earned by a measured artifact, never by configuration | superseded by 0185 |
| [0126](0126-a-subwoofer-crossover-executes-on-the-receiver.md) | A subwoofer's crossover executes on the receiver, on the one shared stereo stream | superseded by 0236 |
| [0129](0129-wake-models-are-trained-per-leg-against-the-chain-they-run-on.md) | Wake models are trained per leg, against the chain that leg runs on | training tools deleted, 0453 ruling 4; one wake leg since e5d3f47ff |
| [0131](0131-the-wake-training-experiment-commits-its-revert-bars-in-advance.md) | The wake-training experiment commits its revert bars in advance | training tools deleted, 0453 ruling 4 |
| [0132](0132-the-wake-or-gate-fires-now-and-the-false-positive-cost-is-measured.md) | The wake OR-gate fires now; the false-positive cost is measured, not pre-empted | one wake leg since e5d3f47ff |
| [0135](0135-corpus-quality-analysis-ranks-for-review-it-never-rejects-a-clip.md) | Corpus quality analysis ranks clips for review; it never rejects one | corpus tools deleted, 0453 ruling 4 |
| [0136](0136-waveform-fusion-must-beat-score-fusion-before-it-is-a-candidate.md) | Waveform fusion must beat score fusion before it is a candidate | training tools deleted, 0453 ruling 4 |
| [0137](0137-wake-training-data-prep-is-a-chain-of-hash-bound-stages-none-of-which-trains.md) | Wake-training data prep is a chain of hash-bound stages, none of which trains | training tools deleted, 0453 ruling 4 |
| [0141](0141-outputd-parks-out-of-band-rather-than-riding-its-restart-limit-to-a-reboot.md) | outputd parks out-of-band rather than riding its restart limit to a reboot | superseded by 0269 |
| [0148](0148-every-source-unit-re-reads-canonical-intent-at-its-own-start-boundary.md) | Every source-owned unit re-reads canonical intent at its own start boundary; derived enablement is never household preference | superseded by 0221 |
| [0164](0164-a-pi-image-is-a-cached-versioned-input-to-the-installer-not-a-second-installer.md) | A Pi image is a cached, versioned input to the installer, not a second installer | superseded by 0348 |
| [0165](0165-the-active-voice-provider-lives-in-one-file-and-unconfigured-parks.md) | The active voice provider lives in exactly one file, has no default, and an unconfigured speaker parks | superseded by 0293 |
| [0170](0170-a-selectable-audio-input-profile-owns-its-whole-wake-leg-set.md) | A selectable audio-input profile owns its whole wake-leg set | superseded by 0458 |
| [0171](0171-rarely-viewed-dashboard-probes-run-in-short-lived-child-processes.md) | Rarely-viewed dashboard probes run in short-lived child processes | superseded by 0515 |
| [0173](0173-post-deploy-health-is-surfaced-never-gating.md) | Post-deploy health is surfaced, never gating | superseded by 0248 |
| [0177](0177-duck-ownership-is-asked-of-the-owner-never-inferred-from-a-db-gap.md) | Duck ownership is asked of the owner, never inferred from a dB gap | superseded by 0376 |
| [0181](0181-the-ripple-disclosure-corpus-is-thirteen-captures-counted-once.md) | The ripple disclosure's corpus is thirteen captures, counted in one place | constant deleted by 795ec1aa1 |
| [0182](0182-the-verify-pilot-transfer-ceiling-rests-on-one-clean-session.md) | The VERIFY pilot-transfer ceiling rests on one clean multi-attempt session | superseded by 0415 |
| [0183](0183-the-verify-repeat-floor-is-twice-a-measured-consecutive-pair-p95.md) | The VERIFY repeat floor is twice a measured consecutive-pair p95 | constant deleted by 81f8ca12e; the consecutive-attempts idea is in 0428 |
| [0186](0186-the-endpoint-gate-stays.md) | The endpoint gate stays | superseded by 0262 |
| [0195](0195-a-rebuild-that-knows-less-is-not-a-supersede.md) | A rebuild that knows less is not a supersede | superseded by 0312 |
| [0196](0196-the-commissioning-record-read-path-takes-no-lock.md) | The commissioning record's read path takes no lock, and says what it found | superseded by 0288 |
| [0197](0197-the-commissioning-capture-stack-is-deleted.md) | The commissioning capture stack is deleted | superseded by 0288 |
| [0208](0208-the-correction-observable-subtracts-the-cushion-decay-demand.md) | The correction observable subtracts the cushion-decay demand | superseded by 0275 |
| [0209](0209-the-quieter-direction-relaxer-follows-the-claim-not-the-verdict-name.md) | The quieter-direction relaxer follows the claim, not the verdict name | subject deleted by 6e063e9f7 |
| [0229](0229-the-bass-extension-plan-is-exempt-from-the-handoff-deletion.md) | The bass-extension plan is exempt from the HANDOFF deletion | superseded by 0304 |
| [0232](0232-studio-driver-stack-is-canonical-for-hifiberry-studio-silicon.md) | Studio driver stack is canonical for HiFiBerry Studio silicon | superseded by 0448 |
| [0267](0267-the-aec-bridge-restart-ladder-matches-controls.md) | The AEC bridge's restart ladder matches control's | superseded by 0487 |
| [0269](0269-the-outputd-failure-reconciler-parks-on-exit-78-and-rate-limits-one-pass-per-window.md) | The outputd failure reconciler parks on exit 78 and rate-limits one pass per window | superseded by 0409 |
| [0271](0271-jasper-heal-is-a-control-supervisor-that-observes-before-it-acts.md) | jasper-heal is a control supervisor that observes before it acts | superseded by 0349 |
| [0304](0304-the-bass-level-axis-is-fixed-level-windows.md) | The bass level axis is fixed-level windows inside one run; canonical pose sets belong to each program and mover | superseded by 0311 |
| [0306](0306-one-auto-level-tool-levels-a-session-once.md) | One auto-level tool levels a session once | superseded by 0403 |
| [0307](0307-only-a-measured-excess-boost-acts.md) | Only a measured excess-boost finding acts | subject deleted by d469d6e06 |
| [0308](0308-the-leveling-verb-levels-with-the-measurement-sweep.md) | The leveling verb levels with the measurement sweep | tool deleted, 0403 §5 |
| [0310](0310-leveling-converges-on-two-in-band-readings.md) | Leveling converges on two consecutive in-band readings | tool deleted, 0403 §5 |
