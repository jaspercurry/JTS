# Privacy

JTS is a household LAN speaker, not a cloud service. It sends no analytics
or telemetry to the project, and nothing goes to a project-run server. It does
talk to outside services: the voice provider you pick, the integrations you
set up, and a few public data services. The list below names each one. It
covers what JTS sends; it does not cover the operating system's own
background traffic.

## What Leaves The Device

### When the feature is set up or in use

| Service | What is sent | When | How to stop it |
| --- | --- | --- | --- |
| Voice provider (Google Gemini, OpenAI, OpenAI Live or xAI Grok) | Microphone audio of each voice turn; tool results; a system prompt with the local time and time zone, the saved weather location name, the linked Google account labels and the speaker's hostname | After a provider is chosen, on each wake | Pause the voice assistant, or choose no provider |
| The same provider's text-to-speech | The text of the spoken cues, which can name the speaker's hostname | When a cue sound is missing for the current voice (install, voice-daemon start) | Choose no provider; cues fall back to a local chime |
| The same provider's model list | The provider API key | Only when you press the refresh-models button on `/assistant/voice/` | Do not press it |
| Open-Meteo (`geocoding-api.open-meteo.com`, `api.open-meteo.com`) | A place name you ask about; the coordinates of that place or of the saved location | When you ask about weather | Turn off the Weather pack at `/assistant/tools/` |
| OpenStreetMap Nominatim, then Komoot Photon as a fallback | The address you type | Only when you submit an address on `/assistant/weather/` | Enter coordinates by hand instead |
| Google Routes | The saved home coordinates, the destination you say, your Routes API key | When you ask for travel time, after you save a key on `/assistant/transit/` and a location on `/assistant/weather/` | Remove the key |
| NYC transit: Subway Now, MTA feeds, MTA BusTime, Citi Bike | Subway: the station id. Bus: your BusTime key and the saved coordinates. Citi Bike: nothing about you (public feeds) | When you ask, after you set up transit | Clear the transit setup, or turn off the pack at `/assistant/tools/` |
| Spotify Web API | Search text and playback commands for the linked account | After you link a Spotify account at `/spotify/` | Remove the account |
| Spotify Connect (librespot) | What any Spotify Connect device sends: the account and stream of the phone that plays to the speaker | On by default as a playback source | Turn Spotify off at `/sources/` |
| Google Gmail and Calendar | Read-only API calls; your account name and e-mail at link time | After you link a Google account at `/assistant/google/` | Remove the account |
| Home Assistant | The command text you say, and your Home Assistant token | After you set it up at `/assistant/ha/`; it goes to the address you enter | Remove the setup |
| GitHub (firmware) | A plain download | Only when you start an XVF3800 microphone firmware update | Do not start it |
| Dayton Audio or miniDSP | The measurement microphone's model and serial number | Only when an operator runs `jts-tune setup mic fetch` | Upload the calibration file instead |

A saved location is the coordinates, rounded to 3 decimal places (about
110 m), plus the place name the geocoder returned. For a street address that
name can be the full address. The voice provider can see the name in tool
results.

The OAuth bounce pages: Google and Spotify do not accept a `.local` name or a
LAN address as an OAuth redirect. So, by default, they send your browser to a
static page on `jaspercurry.github.io` (`google-oauth-callback/` or
`spotify-oauth-callback/`). That page sends the browser on to the speaker.
The page's URL carries the speaker's hostname, the one-time authorization
code and the flow's `state` value, so GitHub's servers see them. The code
alone cannot be redeemed: the PKCE verifier that it needs stays in the
speaker's memory. The pages' source is in their own public repositories,
not in this one. To avoid them, use Spotify's "manual" mode on `/spotify/`,
or set `GOOGLE_REDIRECT_URI` / `SPOTIFY_REDIRECT_URI` in
`/etc/jasper/jasper.env` to a page you host (and register that URI with the
provider).

### Install time only

The installer downloads Debian packages with `apt`, Python packages from
PyPI, Rust crates from crates.io (checked by the lock file), pinned release
archives from GitHub (checked by SHA-256), and the wake word models. The web
pages load no scripts, fonts or images from other sites. The installer masks
the distribution's daily `apt` timers, so the speaker does not update itself
in the background.

### Laptop and operator tools

Tools the owner runs send data only when run. One example:
`scripts/make-wake-test-track.sh` sends the test phrase text to OpenAI
text-to-speech.

### The voice turn in detail

After the wake word fires, the live voice turn sends microphone audio from the
wake interaction, including up to about 0.6 seconds of audio captured
immediately before the wake word fired, to the configured voice provider
selected by `JASPER_VOICE_PROVIDER` in `/var/lib/jasper/voice_provider.env`
(`gemini`, `openai`, `openai_live`, or `grok`). That provider performs the realtime
speech-to-speech turn.

Gemini, OpenAI and Grok close the conversation as soon as playback drains.
OpenAI Live (`openai_live`) streams the admitted microphone during the active conversation, including pauses
and assistant speech, waits up to five seconds for an answer to start after each
user utterance, and holds it open for a follow-up after playback drains (two
seconds by default; `JASPER_FOLLOWUP_TIMEOUT_SEC=0` skips this follow-up wait);
its session closes when JTS ends that conversation. The closing chirp marks listening ending.

Voice tools may also send tool results back to that same voice provider so it
can answer the question. For example, Gmail and Calendar tools are read-only
against Google, but matched message or event content can be included in the
tool result that the voice provider sees. Home Assistant responses can also be
included when the household enables that integration.

## What Stays On The Device

Wake-event telemetry is always on. It lives under
`/var/lib/jasper/wake-events/`, including
`wake-events.sqlite3` plus per-event WAVs. Audio is an oldest-first ring capped
by `JASPER_WAKE_EVENTS_MAX_AUDIO_BYTES` (default 128 MiB). SQLite rows remain; WAV
paths are marked rolled off when audio is pruned, and a row whose audio is gone
is deleted at the first voice-daemon start after it turns a year old.

Spend accounting lives in `/var/lib/jasper/usage.db` by default
(`JASPER_USAGE_DB`). It stores provider usage, token counts, estimated cost,
and time-billed connection intervals. It does not store speech audio or
transcripts.

Audio troubleshooting history lives in
`/var/lib/jasper/audio_health_incidents.json`. It is a local-only ring capped
at 20 incident records. Its allowlisted health evidence contains no audio,
speech transcripts, or track metadata.

System logs stay in journald on the speaker unless an operator exports them,
for example with `scripts/fetch-pi-logs.sh`. OpenAI transcript events log
metadata such as character counts, not transcript text; that keeps both normal
INFO logs and flight-recorder DEBUG dumps free of household utterances.
Content-bearing tool payload previews for Gmail, Calendar, and Home Assistant
are redacted at INFO, and Home Assistant's natural-language tool argument is
also redacted.

## Conversation History

Capture is **default-off**. The household can enable it or clear all saved
turns at `/assistant/chat/`. This is a shared LAN history, not a per-member
account or a text-chat input. Turning capture off does not delete saved rows.

The wizard writes `JASPER_CONVERSATION_CAPTURE` in
`/var/lib/jasper/conversation_history.env`. The capture writer reads this file
fresh for each write; the file overrides the process setting. Capture is skipped
when the turn is marked voice-assistant-paused. This control does not stop the
cloud voice service from receiving audio during an otherwise active turn.

History uses `/var/lib/jasper/conversation_history.db`
(`JASPER_CONVERSATION_HISTORY_DB`), separate from `usage.db` and wake-event
storage. Each row contains an id, UTC timestamp, provider, nullable perceived
user transcript, nullable assistant transcript, optional JSON data, and a
nullable usage-session id. The perceived command is what speech recognition
heard, not a verified account of what was said. The reserved `tool_calls_json`
column is currently null in production writes; tool arguments are not saved
there. This database stores no audio.

Text comes from the active provider's native events; history adds no separate
speech-to-text pass. OpenAI and Grok use the shared transcript path. Gemini
requests input and output transcription and also records a `voice_turn` marker,
a transcript-availability flag, and tool names when present. OpenAI Live stores
user/assistant transcript deltas with start/end times and voice-usage data in
addition to the text. Missing provider text stays null; a turn can contain only
metadata. The page displays that absence instead of inventing a transcript.

Rows stay on the speaker; history has no upload or cloud-sync path. People on
the trusted household LAN can read them through the page and
`/assistant/chat/data.json`. The JSON response (`schema_version: 1`) contains
capture/store status, retention settings, statistics, and newest-first turns.
It accepts a `since` timestamp and a `limit` (default 50, capped at 200).
Provider/session and JSON fields are included in these rows; the page is not
an access-control boundary. See the trust boundary below.

After each successful capture write, retention removes rows older than
30 days and keeps at most 500 rows by default. Configure these limits with
`JASPER_CONVERSATION_HISTORY_RETENTION_DAYS` and
`JASPER_CONVERSATION_HISTORY_MAX_ROWS`; blank or zero disables the respective
limit. Pruning is write-triggered, not a background expiry timer. Store or
pruning failures are reported without blocking the voice turn, so retention
is best effort. Clear-all deletes the stored rows; there is no per-row delete
control in the UI. Capture does not put transcript text in system logs.

Implementation: [store and settings](../jasper/voice/conversation_history.py),
[capture writer](../jasper/voice/conversation_capture.py), and
[web/API](../jasper/web/chat_setup.py). The design decision is
[ADR-0337](adr/0337-conversation-history-is-local-opt-in-native-text.md).

## Voice Assistant Pause and USB Microphone Scope

The dashboard's **Voice assistant** Pause control persists its legacy internal
flag at `/var/lib/jasper/mic_mute.env`. When paused, the normal wake/audio legs
do not feed a voice turn, wake-event telemetry records the paused state instead
of treating it like an ordinary listening event.

Pause is not a hardware-wide microphone mute. If the household has explicitly
enabled **Use JTS as a computer microphone** on `/assistant/wake/`, that independent
switch is the sole end-user authority for the USB export and audio continues
while the voice assistant is paused. The USB microphone preference is off by
default; when it is on, live room audio leaves the Pi only across the physically
connected USB cable and is consumed by whichever computer app opens that input.
The adjacent source selector normally follows JTS voice but can explicitly
export a supported XVF's raw physical microphone for comparison, without echo
cancellation. That raw choice changes only the USB cable export; it does not
change voice, wake, or cloud-provider routing.

Voice-assistant pause also does not cover every operator-initiated measurement
path. Room correction and active-speaker sweep flows are explicit
setup/calibration actions that use the measurement mic after the operator
starts them.

## Trust Boundary

The management surface is designed for a trusted household LAN and is not a
multi-user authenticated web app. Local setup pages and controls are meant to
be used by people who already control the speaker and network. See
[SECURITY.md](../SECURITY.md) for the current threat model, reporting path, and
known LAN-trust limitations.
