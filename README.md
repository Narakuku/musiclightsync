# Music Light Sync

Home Assistant integration that syncs **Zigbee color bulbs** (on **ZHA** or **Zigbee2MQTT**) to whatever **Music Assistant** is playing. No Hue bridge, sync box or Wi-Fi bulbs needed.

```
Tidal ─► Music Assistant ──(audio, AirPlay 2)──► Bluesound Node ─► amp ─► speakers
              │
              │  Sendspin visualizer + color roles (no audio):
              │  beats/downbeats, onsets, loudness, spectrum, album-art palette,
              │  each timestamped to when it will be HEARD, sent 0.3–1.5 s early
              ▼
     Music Light Sync (this) ─► effect engine ─► Zigbee governor ─► ZHA or Zigbee2MQTT ─► bulbs
```

Music Assistant already analyzes the audio it decodes. This integration joins its Sendspin server (port 8927) as a **visualizer** player and receives that analysis ahead of the audio, so each Zigbee frame is sent early by the measured mesh delay and lands on the beat. Home Assistant never receives any audio.

## Requirements

- Home Assistant 2026.10 or later, with the Music Assistant integration (for the speaker's volume and track timing).
- Music Assistant 2.10.7 or later (Sendspin visualizer, color roles, beat analysis through Smart Fades).
- ZHA, or Zigbee2MQTT 2.14 or later through Home Assistant's MQTT integration. A room's bulbs must all be on ZHA, or all on the same Zigbee2MQTT instance.
- Color bulbs. Tested with:

  | Bulb | Model | Stack | Color sent as |
  |---|---|---|---|
  | Philips Hue White and Color Ambiance BR30 (R578096-4) | LCB002 | ZHA | CIE xy |
  | Philips Hue White and Color Ambiance A19 (562785) | LCA005 | ZHA | CIE xy |
  | Philips Hue White and Color Ambiance A19 (590851) | 9290022266 | ZHA | CIE xy |
  | Third Reality color bulb | 3RCB01057Z | ZHA | hue/saturation |
  | IKEA KAJPLATS bulb, color/white spectrum | KAJPLATS_CWS | Zigbee2MQTT | CIE xy |

  KAJPLATS bulbs are Matter over Thread out of the box, so they must first be switched to their hidden Zigbee mode by power cycling them 12 times, then paired with Zigbee2MQTT. They were tested in Zigbee mode only, not over Matter.

  Other ZHA or Zigbee2MQTT color lights can be added after a warning.

## Install

1. In HACS, open **⋮ → Custom repositories**, add this repository as an **Integration**, install **Music Light Sync** and restart Home Assistant.
2. **Settings → Devices & services → Add integration → Music Light Sync**. Each entry is one room:
   - **Room**: the area. **Host** / **Port** (first room only) are pre-filled from Music Assistant.
   - **Name** (`Music Sync - <Room>`, also the room's Music Assistant player) and **Lights**, pre-filled with the area's color lights. A light group helper is expanded in member order; for a Zigbee2MQTT group, pick its bulbs, not the group light.
3. Add more rooms with **Add entry**; change a room later with **⋮ → Reconfigure** (it keeps its player).
4. In Music Assistant, open **Settings → Players**. If the room's Status sensor reads *Waiting for approval in Music Assistant*, approve its player with the one-click allow option. The player only has visualizer and color roles: no microphone, no audio output.

Nothing needs to be set up in Zigbee2MQTT. A show sends many frames, so `advanced: log_level: warning` there keeps its log quiet.

## Daily use

Group a speaker with the rooms' light players in Music Assistant (open the speaker's group control and tick e.g. **Music Sync - Kitchen**), then play to the speaker. From an automation, `media_player.join` on the speaker with the light players as `group_members` does the same. Untick to stop.

| Path | How | Audio | Lights |
|---|---|---|---|
| **Synced** | Speaker grouped with light players | AirPlay 2, up to 24-bit/48 kHz | Beat-accurate effects |
| **Native hi-res** | Speaker alone | Full resolution | Left alone |

With the **Sync** switch on, a show:

1. records the bulbs' state and the entities to pause in `.storage`;
2. pauses those entities and switches the bulbs on in palette colors;
3. once the music has stopped for *Restore after* (10 s), puts every bulb back exactly as it was and resumes the paused entities. A bulb that was off also gets its own color back while staying off (ZCL "execute if off"), so it doesn't come on later in the show's last color.

If Home Assistant stops, the lights are handed back first; after a crash or power loss, at the next start. Unavailable bulbs are retried every minute.

## Effects

- **Party** (default), a lighting designer following club rules:
  - **Song structure** from loudness, bar by bar: *warm-up* → *groove* → *build* → *drop* → *peak* → *breakdown* → *outro*. Builds are one cool tone, dim and slow; a drop is an instant white hit with the biggest jump in color; the last 20 s fade back to amber and warm white.
  - **Groupings** from the room's layout: all, solos, pairs, 2-, 3- and center-vs-rest splits.
  - **Rhythms:** unison, call and response, canon, hold and play, chase, comet, bounce, sparkle, wave, swell, spotlight, build-up and impact. Looks change every 1–4 bars on a bar line, never the same twice in a row.
  - **Sections repeat within a song:** a second drop, build or breakdown replays the first one's colors and looks.
  - **Two colors per section**, leaning toward the album art (moody: blue, purple, violet; euphoric: cyan, magenta, green; high energy: red, amber; outro: amber, warm white). White is only for drops.
- **Beat breathe:** flashes on beats 1 and 3. Use it to calibrate latency.
- **Bar color shift:** every bulb changes palette color each bar.
- **Max reactive:** each bulb follows a frequency band, bass first.
- **Ambient palette:** album-art colors drift slowly; works without beat analysis.
- **Rotate:** palette shades travel round each row of the layout while brightness hits on beats 1 and 3. For every beat with 8 bulbs, raise the frame budget to 30.

| Lighting rule | How |
|---|---|
| Strobe 1–13 Hz, never 15–20 Hz | At most 10 hits/s per room, 8 per bulb |
| Sync to BPM | Hits land on beats or eighth notes |
| Low ambient, high contrast | 2–8 % floors between hits, up to 100 % in drops |
| Smooth dimming | Fades run in the bulb (ZCL transitions) |

**Volume and intensity.** The lights soften when the music is turned down, relative to the loudest recent volume of the speaker they follow (`following_speaker`). At half that volume there are no flashes and the swing roughly halves. **Intensity** (10–100 %) caps the swing: about 40 % for dinner, 100 % for a party.

**Several rooms** in one group share a show, per room's *When this room plays with other rooms* option:
- **Mirrored** (default): same section, colors and rhythm on the same beat, each room on its own bulbs.
- **House-wide:** one show across every room's bulbs from the floor plan, so a chase runs from room to room. Needs every bulb pinned; it also uses the fewest frames.
- **Independent:** the room's own show.

A room joining mid-song picks up the same step. Rooms on one coordinator (ZHA, or one Zigbee2MQTT instance) share its frame budget.

Expect 50–150 ms of jitter: Zigbee carries only 10–20 frames/s before the rest of the house suffers, so this can't match a Hue Sync Box's 25 Hz strobing.

## Options (Configure)

| Option | Default and notes |
|---|---|
| Bulb positions from | **Floor plan**: where each bulb is pinned on the `floorplan-positions` dashboard (a Manual room switches over once every bulb is pinned). **Manual**: the layout below. |
| Bulb layout (manual) | One `x, y` per bulb, 0–100 across and down seen from above, optionally prefixed by the bulb's name, entity id or number (`Kitchen bulb 1: 22, 29`). Without it the bulbs are a row. |
| Zigbee group | Recommended: a ZHA or Zigbee2MQTT group with exactly the room's bulbs, so whole-room changes take one multicast frame. |
| When this room plays with other rooms | Mirrored |
| Color format | Automatic: each bulb's native format. Force hue/saturation or CIE xy if bulbs don't match side by side. |
| Zigbee frame budget | 20 frames/s per network; the lowest value among its playing rooms applies, and it backs off on congestion. |
| Min. group spacing | 2 s; lower overfills the coordinator's broadcast table. |
| Min/Max brightness | 15 % / 100 % |
| Pause Adaptive Lighting during a show | On: Adaptive Lighting switches controlling the room's lights are paused and restored. |
| Pause during a show | Other automations that would fight the show. |
| Restore after | 10 s |

### Manual layout example

One line per bulb: `x, y`, from 0–100 across and down, as seen from above. Start a line with the bulb's name, entity id or number in the *Lights* list to tie it to a bulb. Lines without one fill the remaining bulbs in *Lights* order.

Dining room, four bulbs in a square, by entity id:

```
light.dinning_room_overhead_bulb_1: 22, 29
light.dinning_room_overhead_bulb_2: 76, 29
light.dinning_room_overhead_bulb_3: 76, 72
light.dinning_room_overhead_bulb_4: 22, 73
```

Kitchen, five bulbs in *Lights* order (1 top center, 2 left upper, 3 right middle, 4 left lower, 5 right bottom):

```
43, 13
22, 36
62, 48
23, 65
63, 81
```

## Entities

- `switch.<name>_sync`: arms the integration; off ends a show and restores the lights.
- `select.<name>_effect`: the effect.
- `number.<name>_latency_offset`: positive fires the lights earlier.
- `number.<name>_intensity`: 10–100 %.
- `sensor.<name>_status`: connection and show state, with attributes such as `bpm`, `pulse_source`, `zigbee_rtt_ms`, frame counters, `resting_bulbs`, `z2m_acknowledged` and the palette.

**Calibrating:** pick **Beat breathe**, play something with a clear kick, and adjust **Latency offset** in 20–30 ms steps until the peaks land on the kick. The Zigbee delay is already measured; the offset only covers the speaker side (mostly AirPlay buffering).

## Zigbee notes

- Each command is one ZCL frame (`move_to_level` or `move_to_color`) with the bulb doing the fade. Colors go out up to half a beat before their hit, and before brightness at the same moment.
- Frames that can't land within 150 ms of their beat are dropped, never played late. At most 6 are in flight at once.
- A bulb failing 4 frames in a row (e.g. off at the wall) is rested for 60 s. Keep smart bulbs powered (e.g. Inovelli *smart bulb mode*).
- ZHA: frames go straight to zigpy, falling back to `zha.issue_zigbee_*_command` if ZHA's internals change.
- Zigbee2MQTT: frames use the `raw` action of `bridge/request/action`, addressed from `bridge/devices`, and each is answered with the bulb's own reply. `z2m_acknowledged: false` means Zigbee2MQTT never answered.
- Bulbs report state back during a show, several times a second. To keep that out of history, add them to `recorder: exclude:`.

## Limitations

- Without Music Assistant's beats (Smart Fades), the integration builds a beat grid from onsets (`pulse_source: tempo`), without downbeats.
- ZCL transitions use 0.1 s steps.
- The native hi-res path gets album art only, no beats.
- Zigbee2MQTT doesn't check `raw` frames; the integration only sends the Level and Color Control frames it also sends on ZHA.

## Development

```
uv venv -p 3.14 .venv
uv pip install -p .venv/bin/python "pytest-homeassistant-custom-component>=0.13.375" "aiosendspin[server]==10.2.0" \
  zha==2.3.1 zha-quirks==2.3.0 aiousbwatcher==1.1.2 ha-silabs-firmware-client==0.3.0 universal-silabs-flasher==1.1.0 \
  serialx==1.11.0 aiohasupervisor==0.6.0 paho-mqtt==2.1.0 pillow
.venv/bin/python -m pytest
```

The extra pins are the requirements of Home Assistant's `zha` and `mqtt` integrations.

`tests/test_choreo.py` plays a simulated club track (intro, verse, build, drop, breakdown, build, drop, outro) at 90–174 BPM through the real engine. It checks the lighting rules: song structure, the two-color rule, white only on drops, strobe limits, on-grid hits, the frame budget, and gentle output at low volume and low intensity.

The integration test starts a real Sendspin server from the same `aiosendspin` version Music Assistant 2.10.7 uses. It approves the client, streams audio with a beat schedule, and checks that level ramps start on the beats, that the frame budget holds, and that the pre-show state is restored.
