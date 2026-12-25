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
  3. **A phone raises the level only when its volume moves up during a connection, and only by that
     move.** The read and the first signal can lower the level, but not raise it or end a mute. The
     same holds for a move down. A new `PCM1` object, another phone, or Bluetooth becoming the
     active source starts a new first reading.
- **Consequences:**
  - One attenuator, one curve, one ramp: a Bluetooth phone at 50 % is as loud as AirPlay at 50 %.
    A phone that was below 100 % is louder than before at the same speaker level.
  - A phone sends its own level with no touch, often 100 %. That never makes the speaker louder.
  - The phone and the speaker can show different numbers until the phone goes below the speaker's
    level. Until then one press up adds one press: 15 % goes to 21 %, not to the phone's 100 %. A
    phone at 100 % must go down before it can go up.
  - A phone at 0 % mutes the speaker, as with AirPlay (ADR-0206).
  - During a measurement a phone's volume no longer changes the sound. It lands when the hold ends
    (ADR-0455).
  - A lost signal waits for the next move. After a read, the first step up only sets the baseline.
  - bluealsa keeps `SoftVolume=false` per phone in `/var/lib/bluealsa`. A rollback of the unit file
    alone leaves Bluetooth unscaled there, which `--volume=software` corrects.
  - Rejected: a 1 Hz read, which cannot tell a phone's message from the 100 % a new PCM starts at;
    and the phone's number at the first step up, which can add 43 dB.
