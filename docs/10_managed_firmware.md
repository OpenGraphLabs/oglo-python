# Automatic firmware updates

**Firmware no longer rides on the SDK version.** Since `0.1.0rc8.dev4` the SDK
reads the current signed release from a fixed public URL at connect time, so a
new firmware reaches an installed SDK with nobody reinstalling anything. The
copy inside the wheel is the offline floor, not the ceiling.

The URL never changes:
`https://github.com/OpenGraphLabs/oglo-python/releases/download/firmware-current`.
A firmware release replaces the assets there, which is one command:
`python3 tools/publish_firmware_channel.py --bundle <signed golden dir>`.

Nothing about that URL is trusted. The bytes become a release only by verifying
the detached signature over the manifest against the public key compiled into
the SDK, and that key only exists in GCP KMS behind a protected workflow. A
hostile or broken channel can serve an older genuine release or nothing at all,
and both land on the bundled copy. Every failure, including no network, a moved
URL, a lying pointer or bytes that do not verify, falls back without raising.
The channel is consulted at most once per process with a 5 second timeout, so a
blackholed network delays nothing, and a machine that already fetched a newer
release keeps using it when offline rather than going backwards.

Preparation pins the selected signed version, application file hash and running
image hash for the entire attempt. The SDK checks the running image again after
reboot and uses the same target for recovery and inventory. A device already
running that image skips transfer. An older reviewed image or a previous release
verified by this installation can be an update source. A newer running version
is refused even if this installation has seen it before.

A verified journal from an earlier release allows a new preparation. A pending
attempt still requires its original target and policy. Keep that journal and
its original calibration snapshot until recovery finishes.

Automatic updates are **on by default** since `0.1.0rc8.dev3`. Installing puts a
compatible USB glove on the selected release before capture, with no flag to
remember. `--no-auto-firmware` installs without it, and
`python -m oglo firmware disable` turns it off afterwards; `firmware status`
reports which it is. On Windows the default simply does not engage, because the
feature needs macOS or Linux, and the install still succeeds. A BLE connect also
skips preparation rather than failing, since preparation needs USB: only a
policy you asked for, by argument or `OGLO_FIRMWARE_POLICY`, refuses a
transport.

The SDK uses **hardware and firmware compatibility**, not a lab-specific package
or a list of glove numbers. The common wheel includes the signed 0.9.25 application
and verifies the selected release's production signature and hashes before opening
a device. The SDK can download a newer signed release automatically. Normal use
requires no manual download, browser, login, serial registration or JSON editing.
Serial numbers identify the physical device and its saved evidence;
they do not decide which research lab is allowed to update it.

This is a development prerelease. The prior [Mac bench validation](validation/2026-09-23-managed-firmware.md)
covered one glove. Software CI is not physical Linux/pair/long-duration qualification.
See the [generic updater validation](validation/2026-09-23-compatible-firmware.md)
for the current measured scope.

## Install once

Use [SDK-only installation](../README.md#install) in a fresh environment
to keep the firmware already on your gloves. If the selected target is
0.9.25, managed preparation refuses a glove running 0.9.26. It will not
downgrade it. The `--no-auto-firmware` installer flag leaves existing settings
alone. For an environment previously set up for automatic updates, check
`python -m oglo firmware status` and use `python -m oglo firmware disable`
to turn them off. An explicit `OGLO_FIRMWARE_POLICY` must be unset separately.

Use **the Python environment that runs your collection program**. The public release
installer verifies the exact wheel checksum, installs the common SDK and firmware
extra, then enables automatic updates in that environment:

```sh
curl -fsSL https://github.com/OpenGraphLabs/oglo-python/releases/download/v0.1.0rc8.dev9/install.py | python -
```

The command requires Python 3.10+, pip, HTTPS access to GitHub and the package index,
and macOS or Linux. Activate your existing project environment first. Installing in
an unrelated Python environment does not upgrade your collection program. Linux USB
permissions must already allow that user to open the glove; the installer does not
change system permissions or install as root. No glove needs to be connected during
installation and installation itself never flashes a glove.

For an offline wheel or an existing SDK install:

```sh
python -m pip install './oglo-0.1.0rc8.dev9-py3-none-any.whl[firmware]'
python -m oglo firmware enable
```

`firmware status` shows the selected release in `target_firmware` and the offline
copy in `bundled_firmware`. With updates disabled and no policy override, the
target is `null`. Checking an enabled policy can contact the signed channel. It
does not connect to a glove. The bench check uses the same selected release by
default and accepts an explicit `--expect` version.

`enable` validates the selected firmware and saves a setting for the current user
and Python environment. It does not require a device inventory or environment
variable. A plain SDK install leaves automatic firmware writes off.

```sh
python -m oglo firmware status
python -m oglo firmware disable
```

## Use your existing collection code

```python
import oglo
left, right = oglo.connect_pair()
```

Before returning the gloves, the SDK discovers their identities, locks their USB
connections, checks both selected devices, updates them sequentially if needed,
waits for automatic reboot and verifies the running image, preserved settings and
calibration, and basic packet delivery. Progress appears on stderr. If either hand
fails, no usable pair is returned. This preparation takes time even when the update
is skipped; it is not an instantaneous connection.

A new compatible glove is handled when it is first used. All 40 devices do not need
to be attached at installation. Already updated gloves are checked without rewriting
the image. Multiple attached pairs require explicit selection:

```python
left, right = oglo.connect_pair(serials=("OGLO-L-00001", "OGLO-R-00001"))
```

These serials select a pair for that call; they are not an update allowlist.
For one call, `firmware_policy=True` enables the same bundled compatibility rules;
`firmware_policy=False` disables preparation for that call, including recursive
connections. `oglo info`, `oglo doctor` and `oglo acceptance` skip firmware
preparation even if automatic updates are enabled for ordinary recording. An
unfinished firmware journal still blocks ordinary capture until it is resolved.
Windows retains normal SDK support, but automatic firmware updates are not supported.

## Gloves the automatic update cannot reach

The table below lists the exact running images bundled or recognized at build
time. Preparation also checks the selected image and the verified release
history of this installation.
A glove on older firmware, or one that enumerates as the ESP32-S3 bootloader
(`303a:1001`), is restored with `oglo recover` instead. That command writes the same
signed application through the ROM bootloader and preserves the NVS partition. See
[troubleshooting](05_troubleshooting.md#glove-shows-as-303a1001-or-its-firmware-is-too-old-to-update).

## Compatibility and failure handling

The bundled migration is limited to **RDR02_FLEX5_REV_D_TIA**, schema 6, application
update protocol 1, the production signing key and the following exact images:

| Image | SHA-256 |
| --- | --- |
| Allowed 0.9.16 running image | `b1c53157df9fc259a64ebe8a2c0454d916d2c2ccac163f083335496234345897` |
| Allowed 0.9.17 running image | `eddf0ca99dcd929e202464d2a9c311923e895bee95fd7aa0c5dd7ec013a01615` |
| Allowed 0.9.18 running image | `f83f4e5b8e706d7b53868b5537c5afb9549c9cf95c23a03be86182de2b31bdb1` |
| Bundled 0.9.25 application file | `3e9d2f1e3c8d085c19ffd345f2f34572f7c5ce65164d2c3b9ef52148ca408d63` |
| Bundled 0.9.25 running image | `d024e7296cec141ce1f02fbcdbd787895bb2da6fa2ad4808d80c174b85e6bbb4` |

0.9.17 joined the accepted source images on 2026-10-04 because it became the
field release on 2026-10-03: accepting only 0.9.16 would refuse exactly the
up-to-date gloves. Each entry remains an exact running image, never a version
string on its own.

0.9.18 changes the IMU sample rate and nothing else. Through 0.9.17 the
ICM-42688-P ran at ODR 200 Hz while the firmware polled it every 2 ms, so the
500 Hz IMU stream carried 200 Hz of information and three of every five packets
repeated the previous sample. Packet format, packet rates, schema, tactile and
magnetometer behaviour are unchanged, so recordings and host code need no
change. **Its evidence is one bench unit in one session:** no unit has run the
signed image, and no fleet or field measurement has run on it. See
[0.9.18 IMU ODR](https://github.com/OpenGraphLabs/oglo-hardware/blob/main/docs/firmware-0.9.18-imu-odr.md).

Unknown hardware, source hashes, update contracts or same-version alternative
images are rejected before firmware writes. There is no `latest` lookup, downgrade,
BLE update or assumption that a version string identifies the executable image.

- All selected devices pass preflight before the first update starts. Logical/USB
  identity mismatches and ambiguous pairs fail. A selected logical serial may require
  briefly reading CONFIG from other attached OGLO candidates to identify the target;
  no firmware is written to those other candidates.
- CONFIG and the full GET ZERO response are backed up before BEGIN and compared
  after reboot. No NVS erase or recalibration occurs. Preservation covers exposed
  CONFIG/ZERO fields, not every byte of flash or unexposed settings.
- Interrupted updates keep a durable original backup. Recovery waits 65 seconds
  without opening the port before discovery or other commands, because 0.9.16 can
  interpret text commands as binary update data. There are no blind chunk retries,
  repeated COMMIT or text ABORT commands after ambiguous writes. This wait does not
  repair a wedged USB endpoint; physical reconnection may still be necessary.
- USB I/O runs in a subprocess with absolute deadlines. Physical device leases
  remain held across reboot and handoff; unrelated sessions cannot borrow them.
  OS tty exclusion is best effort against noncooperating drivers or other users.
- Readiness checks three seconds of **packet delivery**, gaps and counters. It does
  not measure fresh sensor-value rates, force accuracy or long-term reliability.
  Retained-frame `tag_short_writes` retries are diagnostic, while actual dropped
  frames, sequence loss, new deadline misses and unhealthy status fail readiness.
- A `needs_attention` preservation failure is never automatically cleared. Keep
  the original journal for investigation; do not delete it to bypass a failure.

## Explicit preparation and saved observations

### Using og-skill, SyncField or another collector

Those collectors have their own OGLO transport. Installing this SDK or enabling
its automatic setting does not make their existing adapters call the updater.
For a supervised update, stop the collector and other glove apps first,
then use this SDK as a separate preparation tool on macOS/Linux:

```sh
curl -fsSL https://github.com/OpenGraphLabs/oglo-python/releases/download/v0.1.0rc8.dev9/install.py | python -
python -m oglo firmware prepare --serial OGLO-L-00001 --serial OGLO-R-00001
```

Replace the example serials with the actual intended pair. With
`--no-auto-firmware`, installation does not enable future automatic writes, and
`firmware prepare` explicitly authorizes a single preparation call. Wait for successful
completion and retain its evidence before restarting the original collector.
Preparation can reject an unhealthy or unknown device; it is not a repair for an
unresponsive USB endpoint. Do not run preparation concurrently with recording.

The SDK stores its own local update journal. It does not activate hardware-ops
`field`/`manufacturing` tracks or automatically write the remote installation
ledger. If that ledger is required, use the approved operations reconciliation
procedure with the actual running-image evidence. The
[current release status](https://github.com/OpenGraphLabs/oglo-hardware/blob/main/docs/firmware-0.9.17-status.md)
lists the tested combinations and remaining checks.

### Explicit commands

```sh
python -m oglo firmware prepare
python -m oglo firmware prepare --watch
python -m oglo firmware inventory
```

Explicit preparation works without enabling future automatic updates. Watch mode
handles newly attached USB devices individually and tries each attachment once.
Replug a failed glove before retrying. Use `--serial` with one-shot preparation;
compatibility watch discovers all attached gloves and does not accept `--serial`.

Inventory contains **observed devices only**, not a complete fleet manifest or live
health result. An empty history is not success, and two successes do not imply that
40 devices completed. Exports from compatible rules can be reconciled using
`firmware inventory --merge other-host.json`; the newest observation wins, including
failures. Imported history never changes trusted recovery state or bypasses the next
live check.

State lives in `$OGLO_STATE_DIR`, otherwise `$XDG_STATE_HOME/oglo` or
`~/.local/state/oglo` on Mac/Linux. Enabling is scoped to `sys.prefix`; device locks
and journals remain shared across environments of the same user. Do not give
concurrent applications separate state roots. Evidence includes phase logs, original
snapshots and final results. Recordings retain actual running hash, physical identity,
compatibility-rule hash, SDK version and verification timestamp.

Legacy `--policy` / `OGLO_FIRMWARE_POLICY` device lists remain readable for existing
controlled deployments and recovery. They are optional and are not created by the
installer. Unset `OGLO_FIRMWARE_POLICY` before enabling the generic path; an old
pending update may need its original policy to finish recovery first.
