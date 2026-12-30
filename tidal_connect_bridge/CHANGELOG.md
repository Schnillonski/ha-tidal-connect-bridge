# Changelog

## 0.11.0
- Next, previous, pause and play pressed on a speaker or in Music Assistant can reach Tidal. This also needs a Music Assistant whose AirPlay Receiver passes the buttons on, and no released version does that yet. Until then nothing changes.

## 0.10.0
- Stop in Home Assistant now ends the Tidal connection instead of only pausing Tidal: the app lets go of the device. Stop in Music Assistant still pauses.

## 0.9.0
- New option `group_volume`: turn it off to let the volume from the Tidal app change only the chosen player, not the other players of its group.
- Fixed: next to another add-on with its own mDNS service (for example a print server), the add-on kept renaming itself on the network, and its devices came and went in the Tidal app.

## 0.8.0
New:
- Runs on amd64 (x86_64) and on 64-bit-only ARM machines, with the Tidal program under emulation.
- The sidebar page has a drop-down for all players at once and offers to set up Music Assistant's AirPlay Receiver.
- A pause in Tidal shows as a pause in Music Assistant (2.11 or newer) and Home Assistant.
- Song length and position are shown.
- Volume and mute from the Tidal app apply to the whole group.
- Renaming a player in Music Assistant renames its Tidal device.
- `ma_url` may point to another machine.

Fixed:
- A failed request to Music Assistant could remove other players from its AirPlay Receiver.
- Switching in Tidal from a speaker to a group with that speaker stopped the music, and music the add-on didn't start could be stopped.
- Changing the selection paused Tidal on other players.
- The first moment of a song was cut off.
- For 10 minutes after a reboot, a pause didn't stop the player.
- Devices are set up as soon as Music Assistant is there when it starts later than the add-on.
- VBAN Receivers were created twice when Music Assistant was still loading.
- Media buttons no longer reach Tidal while the player plays something else.
- Errors when saving stay visible on the page.
- The Tidal program no longer gets the add-on's access tokens, and its image is pinned to a fixed version.

## 0.7.0
- First public release.
- Uses only the device certificate that comes with the Tidal Connect image; the `certificate` option is gone.

## 0.6.0
- Home Assistant's media buttons (next, previous, pause, play) control Tidal while Tidal plays on that player. Needs the new Home Assistant API permission.
- Each song is no longer reported twice.

## 0.5.x
- Audio goes through Music Assistant's AirPlay Receiver, so song title, artist, album and cover art show in Music Assistant and Home Assistant.
- Reconnects when the AirPlay Receiver restarts; recovers when someone else takes over the Tidal device.
- `audio_route: vban` keeps the older VBAN path.

## 0.4.0
- Volume sync between the Tidal app and Music Assistant; stopping the player in Music Assistant pauses Tidal.

## 0.3.x
- Sidebar page: switch any Music Assistant player or group on as its own Tidal Connect device.
