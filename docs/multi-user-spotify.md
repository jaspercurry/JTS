# Multi-user Spotify on the speaker

How household members share one speaker with separate Spotify accounts:
the one-time setup, re-linking and the routing rule.

Spotify has no shared family token: every API call belongs to one account. So
the speaker keeps one OAuth refresh token for each household member, and picks
the account from **what is playing now**. shairport-sync gives the title of the
AirPlay track (MPRIS `xesam:title`); the account whose Spotify session plays
the same title gets the command.

## OAuth flow

The speaker uses **Authorization Code with PKCE**, which is made for clients
that cannot keep a secret. The user pastes only the Client ID; no Client
Secret is needed.

Spotify requires HTTPS for a redirect URI on any host that is not loopback. The
wizard offers two ways around the missing certificate.

### Bounce mode (default)

Spotify redirects to a static page that already has a real certificate:

```
https://jaspercurry.github.io/spotify-oauth-callback/?host=<JASPER_HOSTNAME>
```

The page is in a separate public repo (`jaspercurry/spotify-oauth-callback`).
It sends the browser on to
`http://<JASPER_HOSTNAME>/spotify/oauth-callback?code=…&state=…` over plain
HTTP. One page serves every hostname. When you rename the speaker's host, the
URI changes too, and you must register the new one in your Spotify Developer
App. `SPOTIFY_REDIRECT_URI` in `/etc/jasper/jasper.env` replaces the page with
one that you host.

If the browser cannot reach the speaker (cellular, other Wi-Fi, no mDNS), the
page shows the full speaker URL after a few seconds. Open it on a device that
is on the home network, or paste it on `/spotify/`.

### Manual paste mode

This mode uses no outside page. The redirect URI is the loopback exception that
Spotify still allows, `http://127.0.0.1:8888/callback`. The phone cannot reach
that address, so the browser shows "cannot connect"; the wizard says so before
it starts the flow. Copy the URL from the address bar and paste it into the
wizard, which takes the code and state out of it.

To change the mode, reset the credentials and choose the other mode.

### CSRF state

Each `/start` makes a random nonce: Spotify's `state` parameter, and the key of
a pending flow that lives for 10 minutes in memory. The callback must bring it
back; an unknown or expired nonce is rejected. The pending flow also holds the
PKCE pair, which spotipy's token cache does not keep.

## Setup, end-to-end

### 1. Spotify Developer App (one person, one time)

Create one app at https://developer.spotify.com/dashboard:

- Name: anything.
- Redirect URI: copy the one that the wizard shows for your mode.
- APIs: only "Web API".
- Save, then copy the **Client ID**.
- User Management: add the Spotify e-mail address of each household member.
  Development Mode allows up to 5 named users. More needs Extended Quota, which
  Spotify gives only to registered businesses.

### 2. Each household member links an account

On a phone or laptop on the home Wi-Fi:

1. Open `http://jts.local/spotify/`. It is plain HTTP.
2. Type a label for the account: letters, digits, `_` or `-`.
3. "Continue with Spotify", log in, agree. The browser comes back to the
   speaker; in manual mode, paste the URL. The account is now in the list.

### 3. Claim the speaker once, for "play X" from silence

To start music on the speaker itself, the account must be logged in to its
librespot. One account at a time can hold it. Open Spotify on a device on this
Wi-Fi, open the device picker and select the speaker once, or run
`bash scripts/claim-librespot.sh` from your laptop.

## Refresh-token revocation & recovery

Spotify can revoke a refresh token at any time, without notice. Known causes:

- a password change, or "Sign out everywhere" in the Spotify account settings
- a newer OAuth grant for the same user, app and scopes
- two refreshes of the same token at the same time
- long inactivity (not documented; the community reports about 60 days)

No API repairs a revoked token. The user must link the account again.

**What you see:**

- `/spotify/` shows a red "⚠ signed out" badge on the account. Its card is
  open and has a **Re-link *name*** button. This is the reliable sign, but it
  can come up to an hour late: the speaker learns of a revoked token only when
  it renews the hourly access token.
- A voice command does not always name the sign-out. For "play X", and for
  "next song" on Spotify Connect:
  - If no account worked when the daemon last built its clients, the answer is
    *"spotify signed *name* out. tell the user to re-link at
    http://jts.local/spotify."* It names every revoked account.
  - If another account worked, the command uses that account and does not
    mention the sign-out.
  - If the token was revoked after that and the command picks that account, the
    answer is *"Spotify is signed out. Link the account again on the speaker's
    Spotify page."*
- "Next song" or "pause" over AirPlay does not name the sign-out. A signed-out
  account matches no track, so the command goes to the sender. If the sender
  takes no remote control, the answer is *"the airplay sender isn't playing a
  track from any configured spotify account …"*.
- `journalctl -u jasper-voice` has
  `event=spotify.startup_empty statuses="[('jasper', 'revoked')]" setup_url=...`
  when no account worked at daemon start.
- Each failed account build logs `event=spotify.account_unavailable` at WARN,
  then `event=spotify.account_unavailable_suppressed` at DEBUG for a repeat of
  the same failure in the next 10 minutes.

**How recovery works.** Click Re-link and finish the OAuth flow. The wizard
overwrites the token file and restarts `jasper-voice`, `jasper-control` and
`jasper-mux`. If no account works, a daemon also builds its clients again at
the next "play X" or Spotify Connect command, at most every 30 seconds, so a
token file that changed some other way is picked up without a restart.

**Debugging "Spotify isn't working":**

1. Open `/spotify/`. A red card is the answer.
2. `sudo /opt/jasper/.venv/bin/jasper-doctor --probe --all | grep -i spotify`.
   "Spotify auth" names an account with no saved token; "Spotify Connect
   device" names a login that no longer works and an account that cannot see the
   speaker.
3. `journalctl -u jasper-voice | grep -E "event=spotify|router:"`.

## How routing actually works

When you say "next song", "previous", "pause" or "resume":

1. The source is mux's answer for what the speaker plays: `airplay`, `spotify`
   (Connect), `bluetooth`, `usbsink` or `none`. The raw renderer probes answer
   only when mux cannot.
2. For **AirPlay**, `Router.resolve_for_transport(client_name, mpris_title)`
   takes the sender's name and the track title from shairport-sync:
   - It fetches `current_playback.item.name` of every account in parallel.
   - The account whose normalized title equals the AirPlay title wins.
   - If more than one matches, the one with `is_playing=True` wins, then the
     default account.
   - The answer is kept until the track or the sender changes, for at most
     1 hour.
3. If an account matched, the command goes to that account's active device
   through the Web API. The sound keeps coming over AirPlay.
4. If no account matched (Apple Music, a podcast app, a browser tab), the
   command goes to the sender through shairport-sync's MPRIS
   `Next/Previous/Pause/Play` (DACP), when the sender offers remote control.
5. If it does not, the assistant tells the user to use the controls on their
   device or to link their account.

**Spotify Connect** has no AirPlay title to match, so the first account with
`is_playing=True` gets the command, then the default account. A **Bluetooth**
phone gets the command over AVRCP. A **USB** host takes no command: the
assistant says to use the computer.

**After a pause** nothing plays, so "resume" goes to the last source that
started:

- **Spotify Connect**: the account that still has its session on this speaker.
  An account that moved to another device is left alone.
- **AirPlay**: steps 2 to 4, but the Web API gets the command only while the
  matched account's active device is a computer, a phone or a tablet. If not, the
  command goes to the sender.
- **USB**: the assistant says to use the computer.

The answer is *"Nothing is playing."* when no such account is left, when the
AirPlay sender takes no command, when the last source was Bluetooth, and when
that source is turned off.

## What gets routed where

| Voice command | AirPlay is active | Spotify Connect, or nothing plays |
|---|---|---|
| "Next song" / "Previous" / "Pause" / "Resume" | the matched account's Web API, else DACP | Connect: the playing account's Web API. Nothing plays: "Resume" starts the paused Spotify or AirPlay source again, the others say that nothing plays |
| "Play [song]" | the matched account's active device, so the AirPlay stream continues; no match: the playing account, else the default, and AirPlay stops | the playing account, else the default, on the speaker's librespot |
| "What's playing?" | the matched account's title and artist, else the AirPlay metadata | the playing account's title and artist |

## Verifying a route landed correctly

```
journalctl -u jasper-voice -n 50 | grep -E "router:"
```

You see one of these:

- `router: sender='Mac Studio' title='Hey Jude' → account=jasper (probed 2 accounts in 140ms, 1 title-match, 1 playing)`
- `router: sender='iPhone' title='Hey Jude' → no match (probed 2 accounts in 140ms: 2 data, 0 none)`
- `router: account jasper reports is_playing=true` (no AirPlay title)
- `router: falling back to default account jasper`

To read the AirPlay state directly:

```
# Sender ClientName
dbus-send --system --print-reply \
    --dest=org.gnome.ShairportSync /org/gnome/ShairportSync \
    org.freedesktop.DBus.Properties.Get \
    string:org.gnome.ShairportSync.RemoteControl string:ClientName

# Current track (xesam:title is the title that the router matches)
dbus-send --system --print-reply \
    --dest=org.mpris.MediaPlayer2.ShairportSync /org/mpris/MediaPlayer2 \
    org.freedesktop.DBus.Properties.Get \
    string:org.mpris.MediaPlayer2.Player string:Metadata
```

## Why iOS Spotify needs the Web API path (not just DACP)

shairport-sync can send Next/Previous/Pause/Play to an AirPlay sender with
DACP. Since iOS 17.4, iOS does not send the DACP-ID and Active-Remote headers
in AirPlay 2 mode, for any app. shairport-sync's maintainer calls it a
"permanent change at Apple's end"
([issue #1822](https://github.com/mikebrady/shairport-sync/issues/1822)). HomePods
use Apple's closed MRP protocol instead, which shairport-sync does not have.

The title match and the Web API are therefore the only way to control Spotify
on iOS from the speaker. DACP stays as the fallback for senders that still
offer it.

## Adding / removing accounts

On `http://jts.local/spotify/`:

- **Add**: type a label and link the account.
- **Remove account**: deletes the token file and the registry entry.
- **Set default**: the account for "play X" and for Spotify Connect commands
  when no account matches or plays.
- **Custom playlists**: add a playlist by URL that the Web API hides, such as
  Discover Weekly.

An account change restarts `jasper-voice`, `jasper-control` and `jasper-mux`; a
playlist change restarts `jasper-voice`.

## Files

On the speaker, in the integration-secret compartment:

```
/var/lib/jasper-intsecrets/spotify_credentials.env      SPOTIFY_CLIENT_ID + SPOTIFY_OAUTH_MODE
/var/lib/jasper-intsecrets/spotify/accounts.json        accounts, default, custom playlists
/var/lib/jasper-intsecrets/spotify/caches/<name>.json   one OAuth token cache per account
```

In the repo:

```
jasper/web/spotify_setup.py               the wizard (/spotify/)
jasper/local_sources/spotify_accounts.py  account registry and token cache
jasper/local_sources/spotify_router.py    account choice: resolve_for_transport, active
jasper/local_sources/spotify_routing.py   device choice for "play X", title normalizing
jasper/tools/transport.py                 next / previous / pause / resume / now playing
jasper/tools/spotify.py                   play and queue tools
```
