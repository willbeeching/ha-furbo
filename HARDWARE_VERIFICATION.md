# Hardware and live-service verification matrix

Behaviour that automated tests cannot prove, recorded against real hardware and
the live Furbo cloud. Negative results are kept deliberately.

| Date | Model / firmware | Area | Method | Expected | Observed |
| --- | --- | --- | --- | --- | --- |
| 2026-09-05 | FB0030 / 108 | Cloud login + MFA | Live login with emailed code | Token issued | Verified; MFA emailed on every login |
| 2026-09-05 | FB0030 / 108 | Device list | `/v2/account/{id}/device` | One camera returned | Verified |
| 2026-09-05 | FB0030 / 108 | Alert settings read | `/v5/device/alert-setting` | 40 flags + cooldowns | Verified |
| 2026-09-05 | FB0030 / 108 | Alert settings write | `/v5/device/alert-setting/update` (no-op to same value) | Value persists on re-read | Verified; unknown names rejected `12001` |
| 2026-09-05 | FB0030 / 108 | Subscription | `/v3/service/license` | Plan + days left | Verified |
| 2026-09-05 | FB0030 / 108 | Notable events | `pet-gpt.furbo.co/v1/calendar/notable-events/get` | Events with captions | Verified; host rate-limits repeat calls (~10s) with `80002` |
| 2026-09-05 | FB0030 / 108 | Daily summary | `.../daily-summary/get` | Written summary | Verified |
| 2026-09-05 | FB0030 / 108 | Activity report | `.../v2/calendar/activity-report/get` | Hourly counts per type | Verified (Barking, DogMoveAbove10Sec) |
| 2026-09-05 | FB0030 / 108 | Cloud treat toss | `/v3/account/control_device` | Proof a treat tossed | **Negative:** returns `Success` for any action string; not a proof, so not exposed |
| 2026-09-05 | FB0030 / 108 (lib 003.011) | Live video (P2P) | `furbo_p2p.py stream` on a LAN host (research branch) | H.264 frames | Verified: 1920x1080 at 25 fps for quality slot 0 after one 640x360 preview frame; slots 1 to 3 return 640x360 |
| 2026-09-05 | FB0030 / 108 | P2P state and controls | `furbo_p2p.py p2p-status` / `p2p-set` (research branch) | State read, volume set, pan, treat toss | Verified: V3 opcode set; volume reads back, pan moves and returns, one treat dispensed |
| n/a | n/a | Camera entity | Unit tests with a mocked stream URL | Stream source and snapshots via the stream | Tested; go2rtc feeding the entity not yet run end to end |
| 2026-09-05 | FB0030 / 108 | Talkback at P2P layer | `furbo_p2p.py talk` sending G.711 µ-law over the DTLS audio channel | Camera accepts audio frames | Verified at the P2P layer: camera accepts frames after `avServStartEx` (security mode 3) + `avServSetResendSize`. **Not** verified through the full browser -> go2rtc (PCMA) -> ffmpeg -> camera path. |
| 2026-09-06 | n/a (arm64 host) | Add-on image build | `docker build` of `furbo-bridge/` under colima | Image builds; pinned TUTK + go2rtc checksums verify | Verified; a deliberately wrong TUTK hash aborts the build |
| n/a | n/a | Bridge controls | Unit tests with a mocked bridge client; bridge HTTP layer tested against a fake session | Switch, number, select and button entities write through the bridge | Tested; the bridge process not yet run against the camera |
| n/a | n/a | Bridge API auth | Add-on test suite drives the real aiohttp app | Anonymous/wrong-token status, control and settings requests are rejected | Verified in tests: every endpoint returns 401 and reaches nothing without the token |
| 2026-12-23 | FB0030 / 108 (lib 003.021) | Pan, one press each way | Home Assistant pan buttons through add-on 1.3.16 (value 60, single packet), snapshots before and for 16 s after | Bounded step | Verified on the maintainer's unit: each press moved a few degrees, settled within about a second and stayed put, left and right, mid-range |
| 2026-12-23 | FB0030 / 108 (lib 003.021) | Pan, one press | Reported on #9 by another user, frame by frame | Bounded step | **Negative:** the value acts as a speed. 60 ran about 13.5 s to the end stop, 20 about a third as fast. Same firmware, library, feature sets and plan as the unit above, so nothing the cloud reports tells the two apart; add-on 1.3.17 stops every FB0030 one second after the step |
| 2026-12-23 | FB0030 / 108 (lib 003.021) | Pan with the stop 1.3.17 added | Add-on 1.3.18 on the maintainer's unit: one press left, then two right, snapshots after each; add-on log | Step unchanged, stop accepted | Verified: steps the same size as without the stop (about 20 px left, 30 px on the second right press; the first press after reversing moved less, as a reversal did before), no refusal logged for the stop after each press or the one sent at session start |
| 2026-12-23 | FB0030 / 108 (lib 003.021) | Pan with the stop, on a unit that runs on | Add-on 1.3.18, reported on #9 by the user whose unit ran to its end stop: 10 presses both ways, live picture | Moves about a second, then stops | Verified: each press moved the view about 19 to 23% of the frame width and stopped after 1.0 to 1.3 s; nothing ran on. A second press half a second after the first followed on, about 2 s in all |
| 2026-12-26 | FBC0035 / 056 | Pan, one press | Reported on #9 with add-on 1.3.19 and integration 1.8.4 | Stops by itself | **Negative:** the camera keeps turning to its end stop, in both directions. Add-on 1.3.20 gives it the FB0030's stop one second after the step |
| 2026-12-31 | FB0035 / 056 | Pan, one press | Reported on #32 with bridge 1.3.22 and integration 1.8.4, bridge log with NOTIFY_PAN | Stops by itself | **Negative:** each press ran to the end stop, ±1060 in the camera's own position reports; left took about 7 s end to end, right 23 to 28 s. No stop was sent, as FB0035 was not on the list. Add-on 1.3.23 sends every V3 camera but the MC0030 the stop one second after the step |
| 2026-12-31 | FB0035 / 056 | Pan, one press, with the stop one second after the step | Reported on #32 by the owner with add-on 1.3.23 | Moves briefly and stops | Verified: "It works". The owner asked for a shorter time, 0.5 s, for finer steps; not yet tried |
| 2026-12-28 | MC0010 / 120 (legacy P2P, no AuthKey) | Live video over LAN on a Wi-Fi mesh | Reported on #29 with bridge 1.3.16 standalone, packet captures on the bridge host | Continuous video | **Negative:** video froze for 9 to 37 s about every 30 s. The camera sent nothing during a freeze; each ended when it broadcast an ARP request for the bridge host. Broadcast ARP requests for the camera went unanswered while a session was open. A unicast ARP keep-alive every 2 s and a permanent neighbour entry on the host gave 182 s of continuous video. Network side; documented in the add-on's DOCS.md, not changed in the bridge |
| 2026-12-28 | MC0010 / 120 (legacy P2P) | Video start after IPCAM_STOP then IPCAM_START | Reported on #29: ten opens each, 4 s apart, waiting out a 409 from another viewer and timing the first video bytes. (The report's first figures, 1 in 5 and so on, counted those 409s as failures and were withdrawn.) | Video promptly | **Negative with the stop:** first video after 3.0 to 9.1 s, median 7.8 s, and 1 open in 10 hit the 8 s first-frame timeout. Without it: 1.7 to 2.0 s, 10 of 10. Add-on 1.3.22 sends legacy cameras the start alone; V3 cameras keep the stop |
| 2026-12-28 | MC0010 / 120 (legacy P2P) | Video start without the stop, including after a bridge restart mid-stream | Reported on #29 with the build at 1cbcb88 (later released in 1.3.22), standalone, ARP keep-alive running: 10 plain opens; 6 restarts mid-stream (3 `docker restart`, 3 `docker kill`), with the same test on unmodified 1.3.16 | Video on every open, no regression after an unclean exit | Verified: 10 of 10 plain opens gave video after 1.0 to 2.0 s, or 5.3 to 6.6 s when the open came about a second after another viewer's close. After a restart the first open gave no video and timed out at 8 s, the second worked, 6 of 6; 1.3.16 does the same (5 of 5), as does a restart with nobody watching (3 of 3), and an open about 45 s later is fine. So the camera gives no video for a short while after any new session; not caused by the change |
| 2026-12-28 | FB0025 / 409 (legacy P2P) | Live video over LAN on an eero mesh | Reported on #29 with bridge 1.3.20 standalone: gaps between buffer-clear log lines, ping from the bridge host | Continuous video | **Negative:** of 188 gaps, 68 were 30 to 34 s apart, with the same `-20012` stalls; pings to the camera lost 3 to 38% with delays up to 44 s while the router showed none. Restarting the camera, the bridge or the quality did not help; restarting the mesh node both devices used did, for at least three hours. Network side, as for the MC0010 above |

## Still to verify on real hardware or a live account

- The stop after a pan step on the FBC0035 (add-on 1.3.20): that one press
  moves it for about a second and then stops.
- Token lifetime and the reauth flow firing on a genuinely expired token.
- Alert switch toggling actually changing camera behaviour (only echo verified).
- Multiple cameras on one account (only single-camera verified).
- A camera leaving the account (stale-device handling).
- The camera entity playing a real go2rtc stream produced by the bridge.
- RTSP authentication end to end (the camera entity playing the password-
  protected stream over the network).
- The talkback path through a real browser: HA dashboard microphone -> go2rtc
  (PCMA) -> `talk.sh` -> the camera speaker, over HTTPS.
- The bridge's HTTP API (`furbo_p2p.py serve`) against the camera, including
  a control session alongside go2rtc's video session.
- The full add-on running under a real Home Assistant Supervisor (auto-discovery
  and end-to-end streaming into the camera entity), as opposed to the image
  building and the API/auth layers, which are verified above.


## Test lanes

Automated tests run in two lanes, defined by the two requirements files:

| Lane | Requirements file | Home Assistant | Python |
| --- | --- | --- | --- |
| min | `requirements-test-min.txt` | 2025.2.0 (oldest supported) | 3.13 |
| latest | `requirements-test-latest.txt` | current release | 3.14 |

Both run the same suite. Results are recorded by the CI workflow on each
commit, not in this file. To run a lane locally:

```sh
uv venv --python 3.13 && uv pip install -r requirements-test-min.txt
uv run pytest tests --cov=custom_components.furbo --cov-report=xml
uv run python scripts/check_coverage.py coverage.xml
```

The network boundary in the tests is mocked with Home Assistant's own
`aioclient_mock`, which follows each lane's aiohttp version. The
`DeviceInfo.via_device_id` path introduced in Home Assistant 2026.9 is covered
by a unit test that forces that branch, so it is exercised on both lanes.
