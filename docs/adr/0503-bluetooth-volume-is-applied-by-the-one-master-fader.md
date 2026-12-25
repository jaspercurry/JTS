# ADR-0503: Bluetooth volume is applied by the one master fader

- **Date:** 2026-12-25
- **Status:** Accepted. Supersedes the Bluetooth row of the table in
  [ADR-0151](0151-a-new-source-is-camilla-master-until-it-proves-an-observable-volume-surface.md);
  its rule stands.
- **Context:** Bluetooth was `VolumeMode.PUSH`. Both the write and the read named
  `org.bluez.MediaTransport1` on the `org.bluealsa` bus name, and bluez-alsa 4.3.1 exports only
  `PCM1`, `RFCOMM1` and `Manager1` there. So no write and no read ever worked: CamillaDSP held the
  guard level, and bluealsa applied the phone's volume a second time, in 16 bits without dither.
  A push that works would be worse. It opens CamillaDSP to 0 dB and leaves bluealsa's own curve:
  -10 dB at 50 %, where every other source is at -25 dB.
- **Decision:**
  1. Bluetooth is `CAMILLA_MASTER`. `bluealsa-aplay --volume=none` passes the samples unscaled, and
     CamillaDSP applies the level. JTS never writes the phone's volume.
  2. The phone's volume comes from the `PropertiesChanged` signal of `org.bluealsa.PCM1`. Channel 1
     (the high byte of `Volume`) is read, because a mono PCM leaves the low byte 0; bit 7 is
     bluealsa's own mute. Until a connection's first signal, one read of BlueZ's
     `MediaTransport1.Volume` stands in: BlueZ keeps each phone's last level, and a phone that comes
     back at that level causes no signal from BlueZ or bluealsa.
  3. **The phone's volume scales the level that a person set on the speaker:
     `level = round(base * phone / 100)`, all in percent.** `base` is the speaker's level with the
     phone at 100 %. A connection's first reading sets it, and so does the next reading after
     someone set the speaker by voice, the web page or a remote: `base = min(100, level * 100 /
     phone)`, with the phone's volume that was in force while that level was set. If that was 0 %,
     `base` is the level itself, or 20 % if the level is 0 % too. The formula runs only at a first
     reading and when the phone's percentage changes.
  4. A new `PCM1` object, another phone or Bluetooth becoming active starts with a first reading. So
     does a first signal above BlueZ's copy, unless that copy was 0 %: a phone can send its own
     level with no touch. A first reading can lower the level, never raise it.
  5. On a muted speaker, a first reading or a move down keeps the mute and scales the level that the
     mute restores. A move up ends the mute.
- **Consequences:**
  - One attenuator, and AirPlay's curve. A phone below 100 % is louder than before at the same level.
  - The phone takes the speaker no higher than `base`, and a phone's mute and unmute end where they
    started. With the phone at 100 %, only voice, the page or a remote goes higher.
  - A phone that connects low leaves a high `base`: speaker 30 %, phone 20 % gives 20 %, and that
    phone at 100 % gives 100 %.
  - A level that someone sets above the phone's percentage stands until the phone moves. The next
    press up then lowers it: speaker 60 %, phone from 50 % to 56 % gives 56 %.
  - A speaker that someone set to 0 %, or that a phone left at 0 %, stays silent for a phone above
    0 %. Voice, the page or a remote ends that.
  - A restart of jasper-mux forgets `base`; the next first reading sets it again.
  - BlueZ answers 100 % until it has a phone's level. If that level comes after the read, the
    speaker goes down with it.
  - During a measurement only a phone at 0 % changes the sound. The rest lands when the hold ends.
  - A lost signal waits for the next move.
  - bluealsa keeps `SoftVolume=false` per phone. After a rollback, `--volume=software` corrects it.
  - Rejected: a 1 Hz read, which cannot tell a phone's message from the 100 % a new PCM starts at;
    the phone's number as the level, which can add 43 dB; and a move by the phone's own points,
    which needs a floor and does not come back to where it started.
