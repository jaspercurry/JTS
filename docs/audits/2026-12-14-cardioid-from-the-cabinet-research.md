# Cardioid from the cabinet: how to set up an active front-and-back cardioid speaker

| | |
|---|---|
| Date | 2026-12-14 |
| Kind | Research report. No code was changed. No sound was played. Nothing was measured. |
| Commit read | `origin/main` = `bce4f4942` |
| Question | How should JTS set up an active cardioid speaker with three channels per side (front woofer, identical rear woofer, tweeter), cardioid only from about 100 Hz to 400 Hz, from typed geometry where possible? |
| Decision that followed | [ADR-0479](../adr/0479-the-cardioid-is-computed-from-the-cabinet.md); the plan and its progress are on issue #6464. |

**How the work was done.** Three Opus readers read the web (theory, products, room practice) and three read
the code. The conductor wrote three numeric models: two point sources, the exact series for a source on a rigid
sphere, and a panel model of flow around a box (`scripts/cabinet-model/box-path.py`). Marks in the text:
THEORY (textbook), MODEL (this session's numerics, not measured), MFR (a maker's own page), REVIEW, FORUM.

**Where the decision differs from this report.** Recipe step 6 below adds a shared level EQ of +1 to +3 dB.
ADR-0479 leaves it out: the room round plays with the stage on and sees the real level.

## Size the cabinet, then steer the null

The rear woofer of a front-and-back cardioid must play **inverted, delayed by the path around the box, and slightly quieter as frequency rises**. That path is **not** the cone spacing. This session's box model gives **path = cabinet depth + 0.69 x √(4 x width x height / π)**, which is about 1.5 to 2 times the cabinet depth. The cabinet size also sets the top of the band: a 15 L box with its null straight behind gives a good cardioid up to about **340 Hz**, not 400 Hz. Toe-in can lift it to 400 Hz and more. Typed geometry gives a good start: this session's model expects the typed path to be within 5 to 10 %, and predicts a **median front-to-back ratio of about 16 to 19 dB** (the level in front divided by the level behind) in the ideal model. A microphone gives the last 10 dB or more. But the microphone take must be made **once per cabinet design, with the box away from walls**, not in the listening room. A front microphone in a room cannot read the rear path. Of the commercial products, only Genelec measures with a microphone. Dutch & Dutch asks for wall distances. Kii asks for a boundary trim. Buchardt asks you to pick a file. JTS today has the six-channel graph and a rear stage. But its seed recipe uses a delay that is only about one third of the needed value (0.6 x cone spacing instead of about 2 x cone spacing), has no all-pass on the front, boosts the rear when physics says to cut it, and works on one cabinet only. So a stereo cardioid cannot play on JTS today.

## Answer first: the recipe, and three limits

Terms used below. **Cardioid**: a heart-shaped pattern, loud in front, silent straight behind. **Null**: the direction of no sound. **All-pass**: a filter that changes phase (timing per frequency) but not level. **LR4**: a 4th-order Linkwitz-Riley crossover filter. **SBIR** (speaker boundary interference response): the dip in bass that the wall behind the speaker causes, because its reflection arrives out of phase. Labels: [THEORY] textbook math; [MODEL] this session's models (the box-path model `model/box_path.py`, and the sphere model `model/cardioid_check.py`, `model/cardioid_check2.py`); [MFR] a manufacturer claim; [REVIEW] an independent measurement or review; [FORUM] forum opinion.

1. **Find the effective path d_eff with the box rule.** Use the outside cabinet depth D, width W and height H. Calculate the baffle-equivalent diameter √(4WH / π) (the diameter of a circle with the same area as the front panel). Then **d_eff = D + 0.69 x √(4WH / π)**. For a tall tower, use 0.55 in place of 0.69 [MODEL, `model/box_path.py`]. Typical values: 8 L (0.17 x 0.17 x 0.28 m) gives 0.34 m. 15 L (0.22 x 0.20 x 0.35 m) gives 0.42 m. 25 L gives 0.50 m. Cross-check: the equal-volume sphere rule d_eff = 3a, with a = (3V / 4π)^(1/3), reads about 8 to 11 % long for bookshelf boxes and more for towers.
2. **Find the null direction from toe-in.** The wall bounce that reaches the seat leaves the box at θ* = 180° − (toe-in + seat angle). The seat angle is the angle of the seat from the wall normal at the speaker. Set the pattern factor r = cos(toe-in + seat angle). Box straight, seat on axis: r = 1 (cardioid). Stereo triangle, no toe-in: r = 0.87. Toed in to the seat: r = 0.5 [MODEL, first principles; no published source].
3. **Set the rear delay** τ = r x d_eff / c, with c = 343 m/s. For a 15 L box with r = 1, τ = 1.23 ms. If your crossover adds group delay (time delay inside the filter) to the rear only, subtract it, or better, put the same filters on the front (step 5).
4. **Build the rear woofer's drive as two branches.** Rear = LR4 low-pass at the hand-over corner, in phase (bass, both woofers push together) **minus** LR4 high-pass at the same corner x delay τ x a level shade. The shade is one low-pass or high-shelf corner that makes the rear fall to about −0.8 dB at 200 Hz and −2.7 dB at 400 Hz (15 L box) [MODEL; the theory notes give the same sign of slope]. Add a top fade (for example LR4 low-pass near 400 Hz) so the rear stops above the band. Typical corner: 100 Hz.
5. **Put the all-pass twin on the front woofer and the tweeter.** This all-pass equals LR4 low-pass + LR4 high-pass at the hand-over corner. Without it, the model gives a **backward cardioid at 100–150 Hz** (−6 dB front-to-back at 150 Hz) [MODEL].
6. **Add a shared level EQ** before the split to the drivers: about **+1 to +3 dB from 80 Hz to 250 Hz**. This makes up the gradient loss (the level the pair loses when the woofers partly cancel) [MODEL]. Above the band the cardioid gain goes away, so check the front-only level there.
7. **Place the box with the back panel 0.1 m to 0.4 m from the wall** (box centre at most about 0.5 m). Farther out, the SBIR dip falls below the hand-over and the cardioid cannot reach it, unless you lower the corner and pay in headroom [MODEL; agrees with D&D's 10–50 cm and Sigberg's ~10 cm advice ([Sound On Sound](https://www.soundonsound.com/reviews/dutch-dutch-8c); [Sigberg Manta manual](https://cdn.shopify.com/s/files/1/0284/1427/9783/files/SIGBERG_AUDIO_MANTA_USER_MANUAL-2023-PRELIMINARY.pdf))].
8. **Optional, once per cabinet design: measure the pair.** Put the box 1 m or more from all walls (or outdoors). Measure each woofer alone with a microphone on the rear axis and on the front axis, 0.5–1 m away. Keep the idle woofer's amplifier on and muted. Calculate the real T (rear sound / front sound of one woofer) and fit delay, level and shade to it. Then all speakers of that design use the same filter.
9. **Per room, after the cardioid works:** do room correction at the seat with cuts only. Do not boost into dips.

**Limit 1: the cabinet sets the top of the band.** The pair falls back to one-woofer level near c / (1.2 d_eff (1 + r)) [MODEL]. For r = 1 that is **about 423 Hz (8 L) and 338 Hz (15 L)**. A full 100–400 Hz cardioid with the null straight behind needs a path of about **0.36 m or less**, roughly an 8 to 10 L box. A 15 L box reaches about 340 Hz, or 400 Hz and more with toe-in (r = 0.5 lifts the 15 L top to about 450 Hz).

**Limit 2: the cardioid costs headroom.** Below c / (4 d_eff) the pair loses 6 dB per octave compared with the two woofers in phase [THEORY]. With d = 0.25 m the cost at 100 Hz is about 7 dB; with d_eff near 0.5 m it is much less, but the band top falls. Near a wall the omni woofer also gets up to +6 dB boundary gain that the cardioid does not get.

**Limit 3: only the wall behind gets help.** A front/back pair does nothing for the floor, the ceiling, or the room modes (the standing waves of the room). It cuts side-wall sound by about 6 dB only [THEORY]. In small rooms, modes dominate up to 150–300 Hz.

## The physics: two sources, one delay, and a box in the way

### Two inverted sources make the whole first-order family

**[THEORY]** Put two point sources a distance d apart. Invert the rear one and delay it by τ. Far away, the pattern is p(θ) ∝ r + cos θ, with r = τc/d. The value of r selects the pattern. **r = 1 gives a cardioid**: null at 180°, directivity index (DI, the gain of the front direction over the average of all directions) 4.8 dB. r = 0.577 gives a supercardioid: null at 125°, −11.4 dB behind, DI 5.7 dB. r = 1/3 gives a hypercardioid: null at 109.5°, −6 dB behind, DI 6.0 dB. r = 0 gives a dipole (figure-8). Sound On Sound states the same DI and rear values for microphones ([Sound On Sound](https://www.soundonsound.com/node/4923745)). Boone and Ouweltjes describe the same family as a monopole plus a dipole ([AES abstract](https://www.aes.org/e-lib/browse.cfm?elib=7842)). Only the cardioid sends no sound straight back. So it is the best choice for a wall directly behind. The supercardioid and hypercardioid win only on total room power, by about 1 dB.

On the rear axis the exact sum is 2|sin(ω(τ − d/c)/2)|. This is zero at every frequency when τ = d/c. So in free space the rear null is broadband. **On the front axis the sum is 2|sin(ωd/c)|** compared with one woofer: +6 dB at c/(4d), a null at c/(2d), and a 6 dB per octave fall below c/(4d). This is the gradient loss. A forum source states the same 6 dB per octave loss for all dipole and cardioid woofers ([diyAudio](https://www.diyaudio.com/community/goto/post?id=7142035)).

### The box makes the path longer and the rear quieter

**[THEORY and MODEL]** The front woofer's sound must bend around the cabinet to reach the rear. On a rigid sphere at low frequency, this path is 3a, which is 1.5 times the diameter. Kuhn found this for the time gap between two ears on a head, and by reciprocity it holds for two sources on opposite sides of a sphere ([Hartmann & Macaulay 2014](https://www.frontiersin.org/articles/10.3389/fnins.2014.00034/full)). This session's sphere model (`model/cardioid_check.py`, an exact series for a sphere with the cabinet's volume) gives the same 3a. It also finds that the path stays within about 3 % from 80 Hz to 300 Hz, and shortens by 5 to 8 % at 400 to 500 Hz. And it finds that the rear sound gets weaker as frequency rises: −0.8 dB at 200 Hz and −2.7 dB at 400 Hz for 15 L. The theory notes reach the same direction of slope from the PA practice that the rear box "gains a lead" with frequency ([Precision Audio Services](https://www.precisionaudioservices.com/blog/understanding-2-element-cardioid-subwooferarrays)). PA practice also says the wrap-around path is longer than a tape-measure distance, so analyzer delays beat tape delays (same source).

**[MODEL] A real box needs its own rule.** A later model (`model/box_path.py`) solves the low-frequency flow around a rectangular box with a panel method (it splits the box surface into small patches) and averages over each cone. It reproduces 1.5 diameters for a sphere, and the known added-mass value for a cube, within 2 %. Its result is the **box rule: path = depth + k x √(4 x width x height / π)**, with **k = 0.69** for bookshelf shapes (within about 3 %) and k near **0.55** for a tall tower. The woofer position on the panel matters little: moving both woofers 9 cm below the centre of a 0.20 x 0.35 m panel shortens the path by 5 %.

| Box depth x width x height | Volume | Box-rule path | Delay path/c | Sphere rule 3a | Cone-spacing delay (depth/c) |
|---|---|---|---|---|---|
| 0.17 x 0.17 x 0.28 m | 8 L | 0.338 m | 0.99 ms | 0.374 m (+11 %) | 0.50 ms |
| 0.22 x 0.20 x 0.35 m | 15 L | 0.423 m | 1.23 ms | 0.463 m (+9 %) | 0.64 ms |
| 0.27 x 0.23 x 0.40 m | 25 L | 0.502 m | 1.46 ms | 0.543 m (+8 %) | 0.79 ms |
| 0.33 x 0.20 x 0.35 m (deep) | 23 L | 0.538 m | 1.57 ms | 0.530 m (−1 %) | 0.96 ms |
| 0.30 x 0.20 x 0.90 m (tower) | 54 L | 0.558 m | 1.63 ms | 0.703 m (+26 %) | 0.87 ms |

Source: [MODEL] `model/box_path.py`. So the path is about **1.5 to 2 times the cabinet depth**, and the sphere rule reads about 8 to 11 % long for bookshelf boxes and more for towers. Use the sphere rule only as a cross-check. No measurement has confirmed the box rule yet. The theory notes, written before the box model, estimate a ±20–30 % error for any geometry guess.

**Note on the sphere tables.** The front-to-back ratios, the band-top table, the tolerance figures and the wall-dip table below came from the sphere scripts (`model/cardioid_check.py`, `model/cardioid_check2.py`), with the sphere of equal volume. For a real 15 L box the true path is about 9 % shorter, so **their frequencies sit about 9 % low**. The conclusions do not change. Where the box model gives its own numbers, this report shows those.

**The delay error matters most.** In the model, a delay set from the cabinet depth (0.22 m) gives only **9, 7, 6 and 4 dB** front-to-back at 150, 200, 250 and 300 Hz. A delay from the model's own path (3a/c on the sphere) with flat level gives **18, 32, 21 and 14 dB**. Adding one fitted level-shade corner gives **16, 27, 40 and 37 dB** [MODEL, sphere; frequencies about 9 % low for a real box].

### The band needs three regions and an all-pass twin

**[MFR]** Real products use three regions: both woofers in phase below the band, cardioid in the band, and front-only above. Kii's designer says the woofer pairs are "operated as a cardioid between 50-250Hz" and fully in phase below 50 Hz (search excerpt, page blocked) ([Stereophile](https://stereophile.com/content/kii-audio-seven-active-loudspeaker-system-bruno-putzeys-explains)). Backman's 2003 paper uses omni at low frequency and gradient above, to keep the low-frequency dynamic range (abstract only) ([AES](https://aes.org/publications/elibrary-page/?id=12401)). **[FORUM]** A diyAudio poster puts the useful width of a two-element cardioid at "2 to 2 1/2 octaves" ([diyAudio](https://www.diyaudio.com/community/threads/active-multi-driver-cardioid-speaker.346806/)). The 100–400 Hz goal is two octaves, so it is at that edge.

One fixed polarity cannot be in phase below the band and inverted inside it. So the rear drive must be the sum of an in-phase low-pass branch and an inverted, delayed high-pass branch. These two LR4 branches together add a phase turn. The front woofer must carry the same phase turn (the all-pass twin). Then the only phase difference between front and rear is the cabinet path. The theory notes and the model agree on this point. **Without the twin, the model predicts a backward cardioid at 100–150 Hz** [MODEL]. At the hand-over the rear drive falls by about 8 dB at 100 Hz, so the pair acts as one woofer there. The on-axis level stays between +2.9 and +5.3 dB compared with one woofer [MODEL].

### The band top and the headroom cost pull in opposite directions

The on-axis level of the pair is about 2 sin(πf d_eff (1 + r)/c) compared with one woofer [THEORY, MODEL]. A large d_eff gives more bass output in the band but a lower top. A small d_eff gives a higher top but a larger loss at 100 Hz.

| Cabinet | Top, r = 1 (null 180°) | Top, r = 0.87 (null 150°) | Top, r = 0.5 (null 120°) |
|---|---|---|---|
| 8 L (path 0.338 m) | 423 Hz | 452 Hz | 564 Hz |
| 15 L (path 0.423 m) | 338 Hz | 361 Hz | 450 Hz |
| 25 L (path 0.502 m) | 285 Hz | 304 Hz | 380 Hz |

Source: [MODEL] top = c / (1.2 x path x (1 + r)), with the box-rule path (`model/box_path.py`; the formula is from `model/cardioid_check2.py`). "Top" means the level falls back to one woofer. A straight-back null to 400 Hz needs a path of about **0.36 m or less**, roughly an 8 to 10 L box. The theory notes use a stricter rule: keep the band below about 0.6 x c/(2d), where the sum is still about +5 dB. For the 15 L path of 0.423 m that rule gives about 245 Hz. Both rules agree on the main point: **with the true path, a 15 L or larger box cannot hold a straight-back null to 400 Hz; toe-in or a smaller box can.** The difference is only how much level loss you accept at the top.

**[THEORY]** The headroom cost against the two woofers in phase is 6 dB minus the pair gain. With d = 0.25 m it is 7.1 dB at 100 Hz and 12.9 dB at 50 Hz. Below the box resonance, cone travel (excursion) scales with drive, so a 7 dB boost means 2.2 times the excursion. **[MFR]** Kii's designer is quoted that a lower cardioid corner "eats into headroom rather quickly" ([Sound On Sound](https://www.soundonsound.com/reviews/kii-audio-three-bxt)).

### Accuracy: why each dB and each degree counts

**[THEORY]** With a level error g and a phase error φ, the rear residual is |1 − g e^{jφ}| compared with one woofer. A 0.5 dB error leaves −24.5 dB. A 1 dB error leaves −18.3 dB. A 5° error leaves −21.2 dB. A 10° error leaves −15.2 dB. For d = 0.25 m at 100 Hz, a 20 dB front-to-back ratio needs level within 0.74 dB **and** phase within 5° (141 µs). **[MODEL, sphere]** Over 120–400 Hz with the fitted filter, a path error of ±10 % gives a median of 16–19 dB. ±20 % gives 12–15 dB. A rear level error of 2 dB gives 15–18 dB. **[MFR, REVIEW]** PA subwoofer arrays reach about 14–16 dB in one measured test, and makers claim 15–17 dB ([QSC](https://blogs.qsc.com/live-sound/?p=683)). Rejection is best exactly at 180° and falls fast to the sides ([Precision Audio Services](https://www.precisionaudioservices.com/blog/understanding-2-element-cardioid-subwooferarrays)).

### The wall, the dip, and why 10 to 15 dB is enough

**[THEORY]** By the image-source method (treat the wall as a mirror with a copy of the speaker behind it), the wall's echo on the front axis equals the speaker's rear output, delayed by 2D/c. An omni speaker gets a dip at f = c/(4D). For D = 0.2–0.86 m, the dip falls between 100 Hz and 400 Hz ([GIK Acoustics](https://gikacoustics.com/speaker-boundary-interference-response-sbir/)). GIK estimates dips of −5 to −12 dB (vendor rule of thumb). A residual rear level R dB down leaves a ripple of about **+2.4/−3.3 dB at R = 10, +1.4/−1.7 dB at R = 15, and +0.8/−0.9 dB at R = 20**. So the benefit saturates: past about 15 dB, each extra 5 dB buys less than 1 dB of dip depth. **[REVIEW]** Tape Op measured a 72 Hz null of 30 dB with two conventional monitors at 4 ft from the wall, and only 5 dB with the Kii Three in the same place ([Tape Op](https://tapeop.com/reviews/gear/120/kii-three-active-monitors)). This includes room-mode effects, and the review does not name which speaker gave 30 dB.

**[MODEL, sphere]** The wall distance does **not** change the cancellation filter. It only chooses the hand-over corner and the placement advice. With a 100 Hz corner, the worst dip is −0.7 dB at 0.25 m (box centre), −1.9 dB at 0.35 m, −4.3 dB at 0.45 m, −6.6 dB at 0.60 m and −12.4 dB at 0.80 m. At 0.80 m the dip (107 Hz) sits in the in-phase bass band, where the cardioid is off. **[MFR]** Dutch & Dutch's designer gives the same logic: at 40 cm "the first boundary dip will be at 215 Hz" (search excerpt) ([Audiophile Style](https://audiophilestyle.com/ca/reviews/dutch-dutch-8c-loudspeaker-review-r739/?&page=5)). A D&D source on diyAudio reports an on-axis null at 85 cm (search excerpt) ([diyAudio](https://www.diyaudio.com/community/goto/post?id=5891305)).

**Disagreement.** The theory notes warn that a very close wall (0.1 m) changes the rear woofer's loading and the wrap-around path, so a free-space calibration may not hold in place. The model uses a rigid mirror and point sources, so it cannot see that near-field effect. Neither side has a measurement. The safe step: calibrate in free space, then check at the seat that the SBIR dip is gone.

### One shared chamber changes the woofer tuning

**[THEORY, no product source]** If both woofers share one sealed chamber, the air spring acts only on the **sum** of the two cone motions. In phase, each woofer sees half the box, as normal. Inverted, the cones move the same way in space, so the net air change is small. The air spring mostly goes away in the cardioid band. At 100 Hz with τ = 0.73 ms, the spring acts at only 46 % of the single-woofer level. So excursion per volt rises in the cardioid band. Separate chambers keep each woofer's tuning fixed. **[MFR]** Kii's four woofers share one sealed box, and the DSP models the crosstalk ([Sound On Sound](https://www.soundonsound.com/reviews/kii-audio-three)). Genelec's W371A uses one sealed and one ported woofer, so its chambers are separate ([Genelec](https://www.genelec.com/w371)). Measurement rule: measure each woofer with the other amplifier on and muted. Then the passive motion of the idle cone stays part of the data.

## What typed geometry gives, and what a microphone must give

### Geometry gives the structure and a good starting point

From typed values you can calculate these items. **Polarity** of the cancellation branch: inverted, always. **Delay**: τ = r x path / c, with the box rule path = depth + 0.69 x √(4 x width x height / π) [MODEL]. **Level shade**: the slope of T from the sphere model. **Pattern factor r**: from toe-in and seat angle. **Band top**: from d_eff and r. **Hand-over corner and placement advice**: from the distance between the box and the wall. **Expected dip depth**: from the wall distance and the listening distance. Driver positions matter little: in the box model, woofers 9 cm below the panel centre shorten the path by only 5 % [MODEL]. No published source gives a correction for off-centre drivers.

Geometry cannot give these items. **Driver-to-driver mismatch**: "identical" woofers usually differ by about 0.5–1 dB and several degrees near resonance (general practice; no data sheet tolerance was found). **The true path of a rectangular box**: the sphere is a model. **The effect of a shared chamber.** **Amplifier and DAC latency differences**: 100 µs is 34 mm of path.

### Where the model and the literature agree and disagree about the microphone

| Question | Literature and practice | This session's model | Verdict |
|---|---|---|---|
| Is the delay cone spacing / c? | No: the path wraps around; measure ([Precision Audio Services](https://www.precisionaudioservices.com/blog/understanding-2-element-cardioid-subwooferarrays)) | No: box rule, about 1.5 to 2 x cabinet depth (sphere rule 3a reads 8–11 % long) | **Agree** |
| What does geometry alone give? | 6–12 dB, a pattern somewhere between hyper and cardioid (theory notes, from a ±20–30 % path error) | The typed box-rule path is expected within about 5–10 % for a plain box (model only; no measurement confirms it yet). The tolerance results turn that into a **median front/back ratio of about 16–19 dB** over 120–400 Hz in the ideal model; 20 % error gives 12–15 dB | **Disagree on degree.** The model assumes its own box rule is right, and ideal drivers. The literature notes do not trust any geometry guess to better than 20–30 %, which gives 6–12 dB. |
| Is a microphone needed? | Yes, for 15–20 dB. All DIY and PA sources tune the delay and level on a rear-axis microphone ([AVNirvana](https://www.avnirvana.com/threads/cardioid-rear-driver-setup.12335/latest)) | Yes, for more than about 15 dB | **Agree** |
| Where to measure? | Rear axis, 0.5–1 m, outdoors or with the speaker in the room's open space; or turn the box 180° and compare | Once per cabinet design, box 1 m or more from walls. In-room front readings are biased: true 1.35 ms reads as 2.07–3.48 ms with a wall 0.3–0.5 m behind | **Agree** that it must be clear of walls. **Model adds** that it is a per-design job, not a per-room job. |
| Does the wall change the filter? | A close wall can change T; "nearby reflecting surfaces degrade rejection" ([QSC](https://blogs.qsc.com/live-sound/?p=683)) | No; the wall sets only the hand-over corner | **Disagree.** Untested either way. |

My reading: **typed geometry is enough for a useful cardioid of 10 to 15 dB or more** (16–19 dB in the ideal model, less with real driver mismatch), which removes most of the SBIR dip. A microphone take, made **once per cabinet design and away from walls**, makes the result reliable and deeper. A microphone at the seat is useful only for room correction and for a check. It cannot set the cardioid filters. The theory notes and the old JTS data agree on one more point. A search for "the flattest response in front" often finds a backward cardioid, because front-only data cannot see behind the box.

**[Derived, no source]** A quick check with one microphone: measure in front, then turn the box 180° and measure again at the same place. The ratio is the front-to-back ratio. A true cardioid also shows the 6 dB per octave fall in front below c/(4d). An in-phase "fill" does not.

## What commercial cardioid speakers ask the user

None of the reference products asks for cabinet data, because the maker fixes the cardioid filters in the factory. The user input only adjusts for the room. This supports the model's split: the cancellation filter belongs to the cabinet design, the room inputs belong to placement and bass level.

| Product | How it makes the cardioid | Claimed band | What the user gives | How the speaker uses it |
|---|---|---|---|---|
| Dutch & Dutch 8c | **Passive** side vents on the mid driver; two rear woofers below 100 Hz work **with** the wall, not against it | 100 Hz up to the 1.25 kHz crossover | Front-wall and side-wall distance in cm, from a drop-down | Room-matching EQ for the wall gain and dip; 24-band parametric EQ on top |
| Kii Three | DSP; four woofers (two side, two rear) in one sealed box | Sources differ: 50–80 Hz to about 1 kHz | Boundary trim, Free to Corner, 14 or 16 steps; Contour trim | Bass-level trim only; the cardioid filters are fixed |
| Buchardt A700 / A700 MK2 | DSP; two rear and three front woofers | Cardioid tuning: crossovers 100, 250, 2800 Hz | Pick a tuning file on a USB stick | No number; one file adds bass back for far-from-wall use |
| Genelec W371A | DSP; two woofers (one sealed, one ported), "null steering" | Not stated | A calibration microphone; GLM software measures | Sets level, delay, room EQ and mode from the measurement |
| Mesanovic CDM65 | DSP; two side woofers | 150 Hz up | Firmware choice of cardioid or standard | No setup input |
| Sigberg Manta | Not documented in the manual | Not stated | Place about 10 cm from the wall; presets | No wall parameter |

Sources: D&D ([Sound On Sound](https://www.soundonsound.com/reviews/dutch-dutch-8c); [Audiophile Style, search excerpt](https://audiophilestyle.com/ca/reviews/dutch-dutch-8c-loudspeaker-review-r739/?&page=5)); Kii ([Sound On Sound](https://www.soundonsound.com/reviews/kii-audio-three); [What Hi-Fi](https://www.whathifi.com/reviews/kii-audio-three)); Buchardt ([Erin's Audio Corner](https://erinsaudiocorner.com/loudspeakers/buchardt_a700/); [SpeakerDecision](https://speakerdecision.com/review/Buchardt-A700-MK2)); Genelec ([Genelec](https://www.genelec.com/w371); [Genelec support](https://support.genelec.com/hc/en-us/articles/20656675133330-What-are-the-calibration-modes-for-W371A-and-8381A)); Mesanovic ([Sound On Sound](https://www.soundonsound.com/reviews/mesanovic-cdm65)); Sigberg ([manual](https://cdn.shopify.com/s/files/1/0284/1427/9783/files/SIGBERG_AUDIO_MANTA_USER_MANUAL-2023-PRELIMINARY.pdf)).

Two facts change the framing of the question. First, **the Dutch & Dutch 8c is not a front/rear woofer cardioid.** Its cardioid is a passive midrange from 100 Hz up. Its rear woofers play below 100 Hz and act as one source with the wall. Second, **Kii uses side and rear woofers, not a front/back pair.** So it also cuts side-wall sound, which a front/back pair cannot do well. The JTS layout (one front and one rear woofer) is closest to the Buchardt and Genelec designs. "Buchardt A400" was not found as a product. The closest match is the A700 MK2 cardioid tuning.

**[MFR]** Placement advice agrees across makers: D&D says 10–50 cm from the rear wall (its manual says 10–80 cm); Sigberg says about 10 cm, with 10–50 cm "may work well"; Kii says at least 8 cm. Two [REVIEW] notes matter. D&D reviewers found that changing the distance setting changed the measured result, and they still added REW correction on top. Erin found the Buchardt cardioid tuning removes a lot of bass at about 70 cm from the wall.

**Thin data.** No maker publishes its cardioid delay, filter values, or rear rejection in dB. The HiFi+ claim of "about 20 dB" for the 8c has no band ([HiFi+](https://hifiplus.com/articles/dutch-dutch-8c-stand-mount-loudspeaker/)). A [FORUM] poster says nobody beats about 10 dB wideband ([diyAudio](https://www.diyaudio.com/community/goto/post?id=6912501)). Many manuals and review pages (Stereophile, Genelec support details, Kii's own pages) blocked automated reads, so some facts above come from search excerpts only.

## How the cardioid stage fits with the other layers

The order follows from what each layer assumes. **[Reasoning, partly sourced]**

**Driver linearization comes first, per driver.** The cardioid math assumes the front and rear woofers give the same response for the same drive. So each woofer gets its own EQ (from a near-field take, with the microphone close to the cone) before the cardioid stage sees it. The [FORUM] procedure on AVNirvana says the same: EQ the rear driver first, then set delay and polarity ([AVNirvana](https://www.avnirvana.com/threads/cardioid-rear-driver-setup.12335/latest)).

**The crossover and the cardioid stage must share one phase plan.** The rear's two branches (in-phase bass and inverted cancellation) form their own crossover. The front woofer and the tweeter need the all-pass twin, so their timing matches the rear's. The tweeter crossover must stay above the band top. Kii uses LR4 filters in DSP ([Sound On Sound](https://www.soundonsound.com/reviews/kii-audio-three)). The rear woofer also needs a top fade so it stops above the band.

**A shared level EQ restores the on-axis level.** It goes before the split to the drivers, so both woofers get it. Fit it on the front-axis sum after the rear filter is fixed. Never trim the rear filter to flatten the front. That move trades away the null.

**Room correction comes after, and it cuts only.** It must see the final speaker at the seat. Kii lets the user turn its phase correction off while the cardioid stays on, which shows the two are separate stages ([Tape Op](https://tapeop.com/reviews/gear/120/kii-three-active-monitors)). GIK says SBIR dips "cannot be fixed by EQ" (vendor claim) ([GIK Acoustics](https://gikacoustics.com/speaker-boundary-interference-response-sbir/)). A dip is cancellation. A boost costs excursion and moves with the head. After a working cardioid, the remaining SBIR dip is small anyway.

**Bass extension stacks on top of the gradient loss.** Below the band both woofers play in phase, so there is no gradient loss there. But if the hand-over corner moves down to reach a far wall's dip, the loss grows by 6 dB per octave below c/(4d). A boost such as a Linkwitz transform (a filter that moves a sealed box's low-frequency roll-off down) then adds to it. Put the high-pass filter and the limiter before the amplifiers, and set the excursion limit per woofer. No source gives a cardioid-specific bass boost practice.

**Latency.** The cardioid itself needs only about 1–2 ms of delay. Commercial "exact" modes add much more for phase correction: about 30 ms for D&D and about 90 ms for Kii. Their low-latency modes keep the cardioid ([Sound On Sound](https://www.soundonsound.com/reviews/dutch-dutch-8c); [Sound On Sound](https://www.soundonsound.com/reviews/kii-audio-three)).

## What this means for JTS today

These facts come from a read of `origin/main` bce4f4942 recorded in the notes. They are not from a fresh read.

**The graph has the right slots, but in a different order.** JTS declares six outputs for a stereo cardioid (left and right x woofer, tweeter, rear woofer). Only the HiFiBerry DAC8x has six or more outputs. The rear stage is one block placed right after the split to the drivers, **before** the crossover, driver EQ, delay, limiter and protection. It has a front chain, a rear bass branch, a rear cancellation branch, a common delay and boundary filters. The rear woofer gets the same woofer crossover, EQ and limiter as the front woofer. So the per-driver EQ runs after the cardioid stage, not before. That is acceptable only while the two woofers stay matched, because the same EQ goes on both. The tweeter gets only the common delay. **It gets no all-pass twin.**

**The seed recipe disagrees with the physics in four places.** The seed (`rear_seed.py`, ADR-0425) uses these values.

| Item | JTS seed | Model and theory | Effect |
|---|---|---|---|
| Delay | 0.6 x cone spacing / c, minus the low-pass group delay | r x path / c, box rule (about 1.5–2 x cabinet depth for r = 1) | Far too short. A depth-based delay gives only 4–9 dB in the model. |
| Front all-pass twin | None (front chain empty) | LR4 low-pass + high-pass at the hand-over, on front woofer and tweeter | Backward cardioid near the hand-over |
| Rear level | Boosts the rear by the amount it reads low at a front microphone | Rear must fall with frequency (shade); a front microphone in a room cannot read T | Wrong sign of trim, from a biased reading |
| High-pass corner | c / (6D), from front panel to wall | Hand-over chosen for placement; wall does not set the cancellation filter | Couples the filter to the room by mistake |

**ADR-0425 itself records that the seed sends more sound backward than forward at 160–230 Hz.** That matches the model's prediction for a short delay with no all-pass twin. The low-pass at c / (4 x cone spacing) also uses cone spacing, so it sets the band top too high for the true path.

**Other gaps.** Three designers exist: the seed, `rear_fit.py` (it needs an "acoustic targets" file that no code writes), and a desk script that needs an outside boundary-element tool. The measured front/rear arrival gap from the pair take is calculated but not used. No code makes up the gradient loss. No code declares or models a shared chamber. The agent Skill text and the seed give two different recipes. The rear-stage code is **mono only**: on a stereo cardioid both rear woofers stay muted. Every take that plays the whole speaker refuses a two-sided speaker (`program_target_not_mapped`). The setup asks for gap behind the box, cabinet depth, toe-in and rear spacing, one value per device. It does not ask for cabinet width and height, driver positions, seat angle or chamber type.

**The old jts3 data support the model's warning about room readings.** On the destroyed jts3 cabinet, superposition of the two woofers held to 0.05 dB. So a summed response can be predicted from two separate takes. Rear-on against rear-off filled 4–8 dB of a 10–14 dB hole near 130 Hz. But each woofer alone showed that hole too: it was mostly the room's modes, not the wall bounce. And the "flattest in front" search found backward cardioids.

**The old jts3 delay reading agrees with the box model in range.** That cabinet was measured in a room at **1.5 to 1.67 ms**. ADR-0425 records its cone spacing as 0.33 m (an earlier note said about 0.22 m; the sources disagree). The box model gives **1.57 ms for a 0.33 x 0.20 x 0.35 m box** [MODEL]. The cabinet's outside width and height are not known here, and the room take is not clean (see the microphone section). So this is agreement in range, not proof.

**What to change, in order of payoff.** First, replace the seed with the model's recipe: delay from the box-rule path, an all-pass twin on the front woofer and tweeter, a falling rear shade, the corner chosen from placement. Second, ask for cabinet width and height, seat angle, and chamber type, so the setup can calculate the path, r and the band top. Third, converge the three designers on one. The pair take should feed it, made once per cabinet design away from walls, and the take should replace the sphere's T. Fourth, add the shared gradient-loss EQ. Fifth, lift the mono-only rule, so a stereo pair on a DAC8x can play its rear woofers. Each step after the first has a clear test: the model gives front-to-back numbers to compare with a turned-box measurement.

## Conclusion

The core finding is a split of jobs. **The cancellation filter belongs to the cabinet, and the room belongs to placement.** The commercial products already work this way: none asks the user for cabinet data, and their room inputs only trim bass or choose a file. For JTS this means the costly measurement is not a per-room ritual. It is a one-time take per cabinet design, made away from walls. Typed width, height, depth and toe-in can carry a new speaker to a useful 10–15 dB until that take exists. The model and the literature disagree mainly on how far geometry alone can go. The test that settles it is cheap: one turned-box measurement on the new jts3 cabinet when it exists.

The second finding changes the goal itself. "Cardioid from 100 Hz to 400 Hz" fights the cabinet. With the true wrap-around path, a 15 L box holds a straight-back null only to about 340 Hz; a straight-back null to 400 Hz needs a box of about 8 to 10 L. The way to reach 400 Hz is to aim the null where the wall echo really leaves the box, toward 120–150° for a toed-in speaker. This choice comes from toe-in, a value JTS already asks for. Sources were thin on the hardest points: no maker publishes delays or rejection numbers, the key papers (Olson, Boone and Ouweltjes, Backman, Ferekidis) were readable only as abstracts, and many review pages blocked automated reads. So the box-rule and sphere numbers stay a model until a real box confirms them.
