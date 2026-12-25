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
  3. **A move of the phone's volume within one connection moves the speaker by the same number of
     points, up and down, with a floor of 1 %. Only a phone at 0 % mutes.** The first reading of a
     connection can lower the level to the phone's number, but never raises it and never ends a mute.
     The read and the first signal are both first readings. A new `PCM1` object, another phone, or
     Bluetooth becoming the active source starts again. On a muted speaker only a move up ends the
     mute; other readings lower the level that the mute restores.
- **Consequences:**
  - One attenuator and one curve, the same as AirPlay's. A phone that was below 100 % is louder than
    before at the same speaker level.
  - No series of readings raises the level by more than the phone's own move up. A phone that
    connects at 100 % must go down before it can go up.
  - The speaker can be at its 1 % floor while the phone still shows a high number: 30 % gets there
    when the phone goes from 100 % to 71 %. Presses down then change nothing until 0 % mutes. A press
    up counts from 1 %: the phone to 50 % and back takes the speaker to 51 %, never past the phone.
  - During a measurement only a phone at 0 % changes the sound. The rest lands when the hold ends.
  - A lost signal waits for the next move. After a read, the first press can do nothing.
  - bluealsa keeps `SoftVolume=false` per phone. After a rollback, `--volume=software` corrects it.
  - Rejected: a 1 Hz read, which cannot tell a phone's message from the 100 % a new PCM starts at;
    and the phone's number at the first step up, which can add 43 dB.
