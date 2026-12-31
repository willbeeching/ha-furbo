# Changelog

Release notes for the **Furbo integration**. HACS shows the matching section
when it offers an update, so every version that reaches users has an entry
here. The Furbo Bridge add-on has its own at
[`furbo-bridge/CHANGELOG.md`](furbo-bridge/CHANGELOG.md) and its own version
numbers: the two are released independently and their numbers do not line up.

## 1.8.6

- **No pan buttons on cameras that can't pan.** Older cameras (FB001,
  FB002, FB0025 and the Furbo Mini, MC0010) had Pan left and Pan right
  buttons that always failed, because the bridge can't pan them. They're
  gone from those cameras now, and the old entries are removed rather than
  left showing as unavailable. Every other button, and every camera that
  can pan, is unchanged.

## 1.8.5

- **New Pan position sensor (#32).** Shows where the camera last said it had
  panned to, as a number in the camera's own units: about -1060 to +1060 on
  an FB0035, for example. It needs Furbo Bridge 1.3.24 or later. The camera
  reports its position only when it moves, so the sensor is unknown until the
  first pan after the bridge connects, and it updates at the next poll rather
  than live. It's under the camera's diagnostic entities. Older cameras
  that can't pan (FB001, FB002, FB0025 and the Furbo Mini, MC0010) don't
  get it.
- **New Pan step time setting, per camera (#32).** How long one press of Pan
  left or right turns the camera before it's told to stop, from 0.2 to 2
  seconds, 1 by default. A shorter time gives a finer step on cameras that
  keep turning, such as the FB0035. On a camera that takes a fixed step by
  itself, such as some Furbo 360s, a time shorter than that step cuts it
  short. It's under the camera's configuration entities, is kept across
  restarts, and needs Furbo Bridge 1.3.24 or later (an older bridge ignores
  it). The Furbo Mini Cat (MC0030) doesn't get it, because the bridge times
  its pan itself, and nor do the older cameras that can't pan.

## 1.8.4

- **No more deprecation warning about the camera's device link.** Home
  Assistant 2026.11 made device information a dataclass, and the integration
  linked each camera to the account hub by setting a key on it the dict way,
  which Home Assistant now logs as deprecated and stops accepting in 2027.12.
  The link is now passed when the device information is created, which works
  the same on older and newer versions. Nothing changes in how devices appear.

## 1.8.3

- **Finding the Furbo Bridge add-on no longer raises a repair.** The
  integration asked the Supervisor for the add-on's address and token by
  calling it directly with `SUPERVISOR_TOKEN`. Home Assistant now flags that
  with a repair, and the route stops working in 2027.6. It goes through Home
  Assistant's own Supervisor client instead, and waits for the Supervisor
  integration to load first. Nothing changes in what is found or offered, and
  Container and Core installs still skip the lookup.

## 1.8.2

- **A bridge you run yourself now gets its stream URL filled in.** On Home
  Assistant Container or Core there is no Supervisor to find the add-on, so
  the Stream URL field stayed empty, and its hint showed `PASSWORD` without
  saying the password is derived from the bridge token
  ([#10](https://github.com/willbeeching/ha-furbo/issues/10)). When a camera
  has a bridge URL and token saved, **Configure** now asks that bridge which
  stream is the camera's and offers the URL with the password already worked
  out. A bridge that does not answer gets nothing offered, as before, rather
  than a guess. A stream URL you saved yourself is never replaced, and a
  discovered add-on still takes precedence.
- **Development dependencies brought up to date.** CI's GitHub Actions move to
  their current releases (checkout 7, setup-python 7, setup-uv 10, the Docker
  build actions 4 and 7, upload-artifact 7), and ruff, mypy and PyTurboJPEG
  in the lint and latest-test lanes to their latest versions. Nothing that
  runs in Home Assistant changed.

## 1.8.1

- **`furbo.get_events` no longer drops the event-name filter when every alert
  is switched off.** The default is built from the alerts your cameras have
  enabled, and with none enabled that list came out empty, which put the field
  back to absent and quietly restored the behaviour 1.8.0 exists to avoid.
  Turning alerts off stops new events being recorded; it does not remove the
  ones already there, and asking for a window in the past is a fair thing to do
  with them all off. The request now falls back to everything those cameras can
  report, and to the full vocabulary if their alerts are not known yet.
- **The two cat alert-frequency controls have names, options and icons.** 1.8.0
  gave `Meowing` and `CatActivity` a notification-frequency select each and no
  translations, so they appeared as `frequency_cat_activity` with raw option
  values. The test that was supposed to catch this only checked the alert
  existed, not that the control it implies was ever described; it now checks
  both, and fails when either is missing.

## 1.8.0

- **Cat cameras get their own alerts.** A Furbo cat camera (`FBC0030`,
  `MC0030`) does not report a subset of a dog camera's alerts, it reports a
  different vocabulary: `Meowing` where a dog barks, `CatActivity` where a dog
  moves, `CatSelfie`, `CatCrying`, `CatVomit` and the rest. This integration's
  alert list was built from one FB0030 and shipped as everybody's, so a cat
  camera owner got switches for the four keys the two lists happen to share
  and nothing at all for the other fifteen alerts their cameras have. All of
  them are now named, given icons and switchable. Refs #6.
- **`furbo.get_events` can be asked for a cat camera's events.** The action
  validated `event_names` against the alert switches' list, so every name an
  `FBC0030` actually uses was refused, and the UI's own picker did not offer
  them either. Event names are their own vocabulary, overlapping the alerts
  without either containing the other: `Run`, `Chew` and `FurboOnOff` are
  alerts the event list cannot filter by, and `Earthquake`, `AutoCalm` and
  `Fighting` are the other way round. The action now uses that list.
- **`furbo.get_events` sends the event names it did not used to.** The Furbo
  app never omits that field; it sends the account's enabled alerts on every
  request. Leaving it out returns events on some accounts and nothing at all
  on others, a difference invisible from the outside. When you do not name
  any, the enabled alerts for the cameras you asked about are sent, which is
  what the app does with information this integration already holds.
- Cat models are named rather than shown as raw product ids, and the everyday
  alerts enabled by default now include the cat equivalents, so a cat camera
  no longer arrives with every switch turned off.
- Tests now fail if the alert list, the translations, the icons and the
  action's picker stop agreeing with each other. Four hand-maintained copies
  of overlapping lists is how the above happened.

## 1.7.3

- **The debug line for `furbo.get_events` now includes the window it sent, by
  value.** Field names alone could not distinguish a build sending seconds
  from one sending microseconds, which is the difference between 1.7.1 and
  1.7.2 and therefore the first thing worth checking when the action returns
  nothing on one install while working on another. The window is the caller's
  own choice of times, not a secret. Everything else in that line stays names
  only. Refs #6.

## 1.7.2

- **`furbo.get_events` returns your events.** It had never returned any. The
  endpoint filters on an event's `Id`, which is a microsecond timestamp, so
  its window is in microseconds; this integration sent seconds. Every window
  therefore landed in January 1970, matched nothing, and came back as an
  empty list with no error at all, because the request was perfectly valid
  and simply selected no events.
  Found by reading the Furbo app's own request model after four rounds of
  guessing failed to. Reported and patiently retested throughout by
  @renaybbbb in #6.

## 1.7.1

- **`furbo.get_events` now records both sides of the exchange at debug level**,
  on every call rather than only when the response cannot be read. Field names
  only, never values.
  The action returns no events on two unrelated accounts while the request is
  accepted, the camera is recognised and the window makes no difference. An
  empty list with nothing wrong is the hard case: the only thing left to
  compare is which fields each side named, and until now nobody could see
  them. Refs #6.

## 1.7.0

- **The window on `furbo.get_events` is now optional.** Leave `start` and
  `end` out and you get the most recent events with no time filter at all;
  give one end alone for everything since, or until, a moment.
- Why this matters beyond convenience: the action still returns nothing on at
  least one account, and a window the cloud does not filter the way this
  integration expects is indistinguishable from a week with nothing in it.
  Both come back as an empty list. Asking with no window at all is the one
  call that separates them, and until now the action would not let you make
  it. Refs #6.

## 1.6.2

- **`furbo.get_events` stops reporting a response it cannot read as an empty
  day.** It stopped erroring in 1.5.1 and started returning nothing instead,
  because the response was read for a field named `Events` and an absent name
  produced an empty list, exactly as a quiet afternoon would. Those are
  different facts and an automation cannot act on the difference if both
  arrive as nothing, so a response with no `Events` list now fails, and says
  in the error which fields it did carry. Field names only: the values in that
  body are video links into your home.
  Reported in #6. This does not yet make the action return your events; it
  makes the reason visible so the request can be corrected.

## 1.6.1

- **Today's activity counts no longer start the day holding yesterday's.**
  The calendar is read at most hourly, and that hour was counted in elapsed
  time alone. A reading taken shortly before midnight therefore sat inside its
  hour well past midnight, serving yesterday's totals and summary under a name
  that says today. The cached figures now carry the date they counted, and
  midnight in your account's timezone ends it.
- A new day that cannot be fetched reads zero rather than yesterday's numbers.
  Carrying values over is right within a day and wrong across one. The hourly
  backoff is unaffected, so a rate-limited account still gets one attempt.
- **Signing back in around midnight no longer restores yesterday's counts.**
  The figures kept between fetches are now held with the date they counted,
  rather than read back off the last stored update. That stored update is only
  replaced when a whole refresh succeeds, so a refresh that read the calendar
  and then failed on something later left the previous day's numbers in place
  to be picked up and relabelled. A dead token also no longer spends the hour:
  it is not this host refusing us, so the refresh after renewal can ask
  again rather than sitting the hour out on nothing.
- **Signing back in through the add-on clears the add-on's warning.** The
  notice about it waiting for a verification code stayed up after a recovery
  that had visibly just worked, with nothing to press. A password sign-in
  still leaves it alone, because that says nothing about the add-on.

## 1.6.0

- **Signing in again no longer asks for your password and an emailed code.**
  When the Furbo Bridge add-on is set up and signed in to the same account,
  re-authentication now takes a current token from it and finishes without a
  form. The password prompt remains for anyone without the add-on, and for
  when it cannot answer.

  Why this matters more than it sounds. Furbo demands an emailed verification
  code for **every** password login on an account with two-step verification,
  including from a device it already knows, so a sign-in is the one step that
  can never be automated. Home Assistant was doing that login twice: once in
  the integration and once in the add-on, two separate sessions on one
  account, neither able to renew the other, each needing its own code when it
  lapsed. Now there is one, held by the add-on, and the integration follows it.
- A bridge signed in to a **different** Furbo account is refused and the
  password form is shown instead. Its token would authenticate, and every poll
  after it would read another account's cameras through entities and a device
  registry belonging to this one.

## 1.5.2

- **The calendar is asked for at most once an hour, instead of on every
  poll.** Its three calls go to a host that rate-limits repeat requests hard,
  which the code has said in a comment since the day it was written, and then
  it asked on every refresh anyway: better than thirty calls an hour at the
  default interval. Worse, a refusal was retried at the next poll, so a
  rate-limited account stayed rate-limited by the retrying. Found in a live
  log where that host answered `80002` on every single poll for seven hours.
  Today's counts do not change fast enough for any of that to be worth it.
- The hour is counted from the attempt rather than from a success, so being
  refused backs off too. This is what the Doggie Diary has always done; the
  calendar was simply never given the same treatment.

## 1.5.1

- **`furbo.get_events` did not work at all in 1.5.0.** Every call came back as
  `Furbo API error 400 (code 12001)`. The cloud requires the list of cameras
  and 1.5.0 treated it as optional, so a call that did not name one was
  refused. It now defaults to every camera on the account, and naming one
  still narrows it. Found by the reporter in #6 testing it the day it shipped.
- **Event names are checked before the call.** Furbo answers a name it does
  not recognise with the same bare `12001` it gives for a missing field, so a
  typo was indistinguishable from a bug. The field is now a dropdown of the
  names Furbo accepts.
- **`furbo.get_events` read a plain time in the wrong timezone.** A window
  written without an offset, which is how most people write one, was read in
  the timezone of the machine Home Assistant runs on rather than the timezone
  Home Assistant is set to. On a container those differ: asking for 19:00 from
  a London install fetched the clips from 20:00. Both ends of the window are
  now read as the local time the automation was written in.
- **A window with an offset on one end and not the other no longer fails.**
  Mixing the two raised an unhandled error instead of returning clips.
- The repair notice about the add-on waiting for a verification code is now
  cleared when the account is deleted. It was registered against the
  integration rather than the entry, so removing the account left a permanent
  warning about an add-on nothing was waiting on, with nothing to press.

## 1.5.0

- **New: two actions that hand back Furbo data for your own automations.**
  Asked for in #6, by someone who wants to build their own recap videos.
  - `furbo.get_events` returns the detected events in a window you choose,
    each with its own video clips and thumbnail. **The window is yours**, so
    unlike Furbo's own daily recap this is not limited to 07:00-19:00, and
    overnight activity is included if you ask for it.
  - `furbo.get_insight_report` returns the written daily report the app shows
    as a day's recap.

  Both return their answer to the caller rather than storing it. That is
  deliberate: an entity's attributes are written to the recorder, included in
  diagnostics downloads and pasted into issue reports, and neither of these
  has a fixed shape worth holding there. Your automation decides what to
  download, where to put it and how long to keep it, which is the part of
  "build my own recap" that is yours rather than the integration's.

  Downloading and keeping a clip library is deliberately not included. That is
  a media pipeline, not an integration, and these actions give an automation
  everything it needs to do it the way you want.

## 1.4.2

- **Home Assistant now tells you when the Furbo Bridge add-on needs a
  verification code.** The add-on cannot reach you, so when Furbo demands a
  code it can only say so into its own log, every thirty seconds, where nobody
  is looking. One installation sat like that for two days: the integration kept
  asking for a sign-in it could not explain, and the camera went down when its
  existing session finally dropped. A repair notice now appears with what to do,
  and clears by itself once the add-on can hand over a token again.

## 1.4.1

- **Signing in again no longer registers Home Assistant as a new device.**
  Furbo binds a `MobileId` per login and caps how many an account may hold, and
  reauthenticating minted a fresh one every time instead of reusing the one the
  entry already had. That spends the account's allowance on the same
  installation over and over, and something has to give way: the likely
  casualty is the Furbo Bridge add-on's own binding, which is exactly what
  leaves it unable to renew and asking for a verification code of its own.
  Reauth and reconfigure now reuse the identity the entry registered; a genuinely
  new entry still gets a new one.
- The login response's `DeviceBindingLimit` is logged by value at debug level,
  so how many bindings an account actually allows can be read rather than
  guessed at. The response carries no refresh token of any kind, which is now
  confirmed from a real login rather than assumed.

## 1.4.0

- **New: a Download Doggie Diary button** on the Furbo account device. Pressing
  it saves any of the week's daily timelapse videos that are not already on
  disk, into `furbo_diary` under Home Assistant's media folder, where they show
  up in the media browser and play in the UI. Point a daily automation at it and
  the videos arrive without the phone app, which is what #5 asked for.
  Days already saved are skipped, so pressing it twice costs nothing, and a day
  missed while Home Assistant was off is picked up on the next run because the
  report covers a rolling week.
  The report is read fresh on every press rather than reused: Furbo's links are
  presigned and expire, so they are worth having only at the moment they are
  used, and they never reach Home Assistant's stored state.
- Each account saves into its own folder under `furbo_diary`. Two accounts
  produce a video for the same date, and a shared folder would not merely mix
  them up: the second account's video would be skipped as already saved and
  never arrive.
- Camera actions serialize per camera rather than across the whole button
  platform, so a download cannot hold up a pan or a treat, and one camera's
  action no longer waits on another's.
- One diary download at a time per account. Two presses at once, a person and
  an automation say, would otherwise fetch the same day together and write the
  same partial file, and whichever finished first moved it out from under the
  other.

## 1.3.2

- **The Doggie Diary sensor stopped discarding the report it asked for.** The
  cloud answered with a real diary and the integration rejected it because
  `Weekday` arrives as a number where a string was expected. A sensor whose
  job is to describe an undocumented report has no business refusing one for
  holding a surprising type, so the diary's own fields now pass through as
  they arrive. Reported by the live response in #5.

## 1.3.1

- **The diary is asked for on the host that serves it.** 1.3.0 tried
  `product.furbo.co` and `pet-gpt.furbo.co`, and the diary is on neither. The
  Furbo app builds none of its hosts in, it reads them at startup from a
  config file, and that file names a third one: `event-handler.furbo.co`,
  which serves the app's unversioned endpoints. Refs #5.

## 1.3.0

- **New: a Doggie Diary days sensor** on the Furbo account device, under
  Diagnostic. It reports how many days the account's daily video report
  holds, which host answered and what each day carries, so the daily
  timelapse can be reached without the phone app. Asked for in #5.
  The signed links themselves are described, not included: they point at
  video of the inside of your home, and entity attributes are written to the
  recorder, included in diagnostics downloads and pasted into issue reports.
  It is fetched at most once an hour and follows the same option as the pet
  calendar, because both share a host that rate-limits repeat calls.

## 1.2.2

- **A camera switched off no longer loses its video until the add-on is
  restarted.** Reported in #2.
- The login response's field names are logged at debug level, for working out
  what the cloud actually returns.

## 1.2.1

- **Each camera streams its own video.** With more than one camera every
  camera entity pointed at the first one's stream. Reported in #1.
- **The integration asks the add-on again when it could not say which camera
  is which**, rather than settling for the wrong answer until the next
  restart.

## 1.2.0

Earlier releases are recorded in the
[commit history](https://github.com/willbeeching/ha-furbo/commits/main).
