# orbitd local API

`orbitd` (the desktop daemon) owns all connections to phones. Frontends (tray applet, CLI,
Linux MPRIS bridge, future GNOME/KDE widgets) talk to it over a local Unix socket.

## Socket

- `$ORBIT_SOCKET` if set, else
- Linux: `$XDG_RUNTIME_DIR/orbit/orbitd.sock` (fallback `~/.local/state/orbit/orbitd.sock`)
- macOS: `~/Library/Application Support/orbit/orbitd.sock`

Created with mode `0600`.

## Wire format

Newline-delimited JSON, one object per line, UTF-8.

```
-> {"id": 1, "method": "devices.list", "params": {}}
<- {"id": 1, "result": [...]}
<- {"id": 2, "error": {"code": "not_found", "message": "unknown device"}}
<- {"event": "activities.changed", "data": {...}}          (after "subscribe")
```

## Methods

| method | params | result |
|---|---|---|
| `status` | - | `{"version": "...", "name": "<this computer>", "deviceId": "...", "lan": "off" \| "starting" \| "browsing" \| "unavailable", "lanError": string \| null, "ble": "off" \| "starting" \| "scanning" \| "unavailable", "bleError": string \| null, "update": Update \| null}` - `lan` is mDNS discovery: `"unavailable"` (e.g. UDP 5353 cannot be bound; `lanError` says why) is retried every 10 s, while BLE and manual addresses keep working. BLE `"unavailable"` (Bluetooth off, no adapter or no permission; `bleError` says why) is retried with backoff up to every 5 s; switching Bluetooth off while scanning also makes it `"unavailable"` until it is back on |
| `subscribe` | - | `true`; the connection then also receives events (below), starting with one of each |
| `devices.list` | - | `[Device]` |
| `devices.connect` | `{"id"}` or `{"host", "port"}` | `{"id": "<deviceId>"}` once the handshake completes (pairing may follow); always the real 32-hex id, also when `id` was provisional. An already connected device's session is first checked (it must answer within 4 s, else it is replaced). Answers within 12 s (else `timeout`, listing the addresses that failed) |
| `devices.disconnect` | `{"id"}` | `true`; also stops a `"reconnecting"` device from reconnecting, including a connection attempt already under way |
| `devices.forget` | `{"id"}` | `true` - unpairs (sends `unpair` if connected) and removes all stored data |
| `pairing.list` | - | `[Pairing]` |
| `pairing.respond` | `{"session", "accept": bool}` | `true` |
| `activities.list` | - | `[DeviceActivity]` |
| `activities.action` | `{"device", "activity", "action", "value"?}` | `{"ok": bool, "error"?: string}`; answers within 12 s (below) |
| `art.get` | `{"device", "key"}` | `{"mime", "data"}` (b64) |
| `audio.start` | `{"id"}` | `true` once the phone was asked to stream its sound to this computer: the device's `audio` is `asking` by then, and shows what comes of it. `failed` when `audio` is null |
| `audio.stop` | `{"id"}` | `true`, also when nothing was streaming |
| `update.check` | - | looks for a release now: the version of a newer one (also a dismissed one), else null. `failed` when GitHub cannot be reached, or orbitd is not the installed copy (a git checkout) |
| `update.install` | - | `true` once the update has started; follow it in `status`. orbitd restarts on the way, so this connection drops. `not_found` when there is no newer version, `failed` as above or when an update is under way |
| `update.dismiss` | - | `true`; `status` hides this version until there is a newer one |

Error codes: `bad_request`, `not_found`, `not_connected`, `not_paired`, `timeout`,
`failed`.

Every call answers within 30 s (else `timeout`, "orbitd gave up after 30 s"); a client
timeout should be longer than that, or than the method's own bound.

`activities.action` answers within 12 s. On a `"reconnecting"` device it first waits up to
5 s for the session to come back; after the computer wakes from sleep it waits until the
session has proved alive (or was replaced). An action is re-sent on a new session only if the
phone cannot have received the whole message (part of it never left this computer; the old
connection is then reset so that it cannot arrive later), so a toggle is never applied twice.
A session that neither answers an action nor is still sending data 5 s later is dropped.
Errors:
- `not_connected` `"reconnecting"`: the session was not back within 5 s; not sent;
- `not_connected` `"phone offline"` (or the device's `problem`): the device is `"offline"`; not sent;
- `failed` `"connection lost after the action was sent; it may have been applied"`;
- `timeout` `"phone did not respond; it may still be applied"`: no `action_result` within the
  bound.

Both "may" errors come only once the action's expiry has passed (PROTOCOL.md 5.2), so a phone
that enforces it does not apply the action after the answer.
A phone that receives the action after its expiry answers
`{"ok": false, "error": "the action reached the phone too late and was not applied"}`.
Other `ok: false` answers carry the phone's own `error`.

## Connecting

orbitd keeps every paired device connected that was not disconnected with `devices.disconnect`.
It tries the device's LAN addresses (the one that last worked first, then the advertised ones:
IPv4, routable IPv6, link-local IPv6) a quarter second apart, without waiting for each to time
out, and BLE 2 s after (at once when every LAN address failed within the last minute); the first
session wins. After a session that carried the phone's snapshot it reconnects at once; failed
attempts back off up to 2 s while the device is `"reconnecting"`, up to 5 s for 5 minutes, then
up to 30 s. A re-announcement over mDNS, a BLE advertisement after a gap, a change of this
computer's network interfaces and waking from sleep each retry at once. Sessions are checked
(a `ping` that must draw an answer within a few seconds) when the network changes, when the
phone announces new addresses, and when the computer wakes, with the activities shown as
`"stale"` until the check passes.

## Types

```jsonc
// Device
{"id": "...", "name": "Pixel 8", "platform": "android",
 "paired": true, "connected": true,
 "state": "connected" | "reconnecting" | "offline",
 "transport": "lan" | "ble" | null,
 "address": "192.168.1.20:47820" | null,
 "discovered": ["lan", "ble"],            // currently seen by discovery
 "provisional": false,
 "audio": {"state": "off" | "asking" | "on",  // null while the phone's sound cannot be streamed here
           "problem": null,                 // why the last stream ended or failed, for the user;
                                            // null if a user stopped it, and from the next start on
           "silentApp": null},              // an app playing on the phone that forbids capturing its
                                            // sound, so nothing of it is heard here
 "problem": null}                         // or why it cannot be used as it is, for the user, e.g.
                                          // its address now answers as another device (a reset or
                                          // reinstalled phone; pairing it again under the same name
                                          // removes this entry), the phone unpaired this computer, or
                                          // its manually entered address has not answered for 30 s.

// state: "reconnecting" for up to 15 s after a paired device's session dropped while orbitd
// keeps trying to get it back ("connected" is false); its last activities stay listed with
// "stale": true meanwhile. "offline" otherwise when not connected.

// audio: null unless the device is connected over the LAN and its Orbit app can stream sound.
// "asking": the phone waits for its user to allow the stream. orbitd plays the sound itself, on the
// computer's default output. The phone can also start a stream.

// Provisional devices: an unpaired phone seen only via BLE advertises just the first 8 bytes
// of its deviceId (PROTOCOL.md 1.2). It is listed with
//   "id": the 16-hex-char prefix, "provisional": true, "paired": false, "connected": false,
//   "platform": "", "discovered": ["ble"],
//   "name": the advertised local name, else "Orbit device <first 4 hex chars>".
// devices.connect {"id": "<prefix>"} connects over BLE and fails ("failed") unless the
// responder's real id starts with the prefix. As soon as the real id is known (handshake, or
// the same device appearing via mDNS) the provisional entry disappears from devices.changed and
// the device is listed under its real id; follow it via the devices.connect result or the
// pairing's deviceId. Paired devices are never provisional.

// Update: null when there is nothing newer, when it was dismissed, and in a git checkout
{"version": "0.3.0",
 "state": "available" | "downloading" | "installing" | "restarting" | "failed",
 "error": null}                           // why it failed, for the user; "version" in status still runs
// No event announces it: read status again (the applet does so with its heartbeat). orbitd looks for
// releases at its start and about once a day.

// Pairing (a session waiting for the user's confirmation)
{"session": "<opaque>", "deviceId": "...", "name": "Pixel 8", "sas": "042917",
 "localAccepted": false, "remoteAccepted": true}

// DeviceActivity = protocol Activity + "device", with every timestamp converted to the
// local clock (epoch ms):
//   updatedMs, chrono.baseMs  -> local clock
//   media.positionAtMs        -> local time at which media.positionMs was valid
// When the local clock is stepped, these follow it.
// "stale": true from the moment the session dropped (the device is "reconnecting") until the
// reconnected phone's snapshot replaces them; if the device does not come back within the
// grace period they are removed. Also true after the computer wakes from sleep, until the
// session proved alive.
// "iconKey" / "artKey" are listed only once orbitd holds that art (it may follow the activity,
// PROTOCOL.md 5.3), so art.get on a listed key succeeds; activities.changed fires again when
// late art arrives.
{"device": "<deviceId>", "id": "...", "kind": "media", ..., "stale": false}
```

## Events

| event | data |
|---|---|
| `devices.changed` | `{"devices": [Device]}` |
| `pairing.changed` | `{"pairings": [Pairing]}` |
| `activities.changed` | `{"activities": [DeviceActivity]}` |
