# Candidate status

This development candidate includes USB streaming, JSONL recording with a
bounded storage worker and [managed firmware updates](10_managed_firmware.md).
Full fleet qualification remains open.

This checkout is `0.1.0rc8.dev9`, a build for evaluation. Find published packages on
[GitHub Releases](https://github.com/OpenGraphLabs/oglo-python/releases).
See the [changelog](../CHANGELOG.md) for changes and
[compatibility](06_compatibility.md) for supported versions.

## SDK update scope

This candidate introduces [SDK update notices and installation](sdk_updates.md).
Upgrade tests use isolated Python environments and simulated connections.
The earlier physical measurements below cover the recording fixes introduced
in the preceding release. They do not qualify this new update mechanism.

## Previous recording and USB validation

On one right-hand RDR-02 glove running 0.9.26 with CONFIG schema 6 on
macOS, the SDK preview callback ran at 18.91 Hz on the public dev6 build
and 249.88 Hz on the fixed candidate in consecutive 15-second CLEAN
recordings. The 99th percentile of callback intervals fell from 54.76 ms
to 4.77 ms. Process CPU time rose from 1.02 s to 1.78 s. Each run had zero
recorded sequence gaps. These measurements describe the callback, not a
display refresh rate.

A separate 12-second recording with the fixed candidate passed replay and
software reconnect. Across its two recordings, the fixed candidate saved
23,625 samples. Device drop and missed deadline counters did not increase.
The calibration recipe was unchanged. Firmware preparation was disabled.
These short tests used the candidate code before the release version change.
They do not qualify a pair, a cable unplug, long recordings or field use.

## Firmware status

The SDK bundles signed **0.9.25** firmware. Automatic preparation selects
a verified update target and refuses to downgrade a glove already running a
newer version. For example, when the selected target is 0.9.25, use
[SDK-only installation](../README.md#install) to collect from a glove on
0.9.26. The SDK release does not change the firmware channel.

See the [historical updater validation](validation/2026-09-23-compatible-firmware.md)
for the scope of the earlier physical update tests.

The firmware this SDK shipped through `0.1.0rc8.dev2` was the signed 0.9.17
application from `oglo-hardware` tag `fw/rdr02-tia/v0.9.17`. The
[cross-repository status](https://github.com/OpenGraphLabs/oglo-hardware/blob/main/docs/firmware-0.9.17-status.md)
separates the SDK, web test channel and factory rollout.

Earlier **rc7 NPZ** recordings with that firmware completed paired Linux/Mac
75-minute captures and a Pi recording with **8 h 59 min 33 s of continuous
overlap and zero observed sample loss**. The overnight first connection attempt
failed GET STATUS before recording; its strict nine-hour verdict remains FAIL.
See the [overnight results](validation/2026-09-22-overnight-results.md) and
[earlier experiment overview](validation/2026-09-22-experiment-overview.md).
These results do not qualify this checkout's newer JSONL recording/update path.

On 2026-09-25, a separate stock 0.9.16 R-00023 reproduced three USB receive
stalls without the SDK. The owner retained 0.9.16; no update or same-unit
0.9.17 comparison was performed. See [the controlled comparison](validation/2026-09-25-stock-0916-r00023.md).

The Mac bench unit L-00006 was updated through the USB application protocol from
its verified stock 0.9.16 image to the signed 0.9.17 image, with automatic reboot
and unchanged CONFIG/ZERO preservation fields. A repeat preparation skipped
writing. The initial readiness check incorrectly rejected transient TX retries;
that host-side interpretation was corrected to match the firmware and existing
recorder. Sequence loss and actual device drops remain failures.

A newly attached R-00025 also completed the migration using the installed common
package with no device list, policy or serial argument. Its 120.012-second
recording delivered tactile/IMU/magnetometer packets at 250.1/500.2/125.0 Hz with
zero counted loss, preserved CONFIG/ZERO and passed three software reopen cycles
without rewriting firmware. See the historical validation report above for exact
image hashes and evidence scope.

These are short Mac tests. Linux/Zed application-update recovery, two-hand long
recording and the research fleet are not qualified by these results.
The earlier rc6 75-minute Linux sample-loss report remains a failed run; integrating
a storage worker into JSONL recording does not retroactively make it pass.

Test each new deployment on its own host, gloves, cables, and disk. Keep the
firmware version and [acceptance report](07_acceptance.md) with the results.

## Evaluate the package

Use the [SDK-only installation](../README.md#install) to keep existing firmware.
To enable automatic firmware preparation, run the following in the Python
environment used by your collection program (macOS/Linux).

```bash
curl -fsSL https://github.com/OpenGraphLabs/oglo-python/releases/download/v0.1.0rc8.dev9/install.py | python -
```

The download/check/install steps below are an alternative for manually evaluating
CI artifacts; they do not enable automatic firmware preparation by themselves.

### 1. Download a build

Open a successful [CI run](https://github.com/OpenGraphLabs/oglo-python/actions/workflows/ci.yml)
for the commit you want to test. Under **Artifacts**, download
`oglo-<full-commit-sha>` and unzip it.

You need to sign in to GitHub. Artifacts expire after 90 days, so keep a local
copy. Older runs may not include the package-upload step.

```text
oglo-0.1.0rc8.dev9-py3-none-any.whl   SDK to install
oglo-0.1.0rc8.dev9.tar.gz            matching source, docs, and examples
install.py                          installer pinned to this wheel
handoff.json                        source commit and CI run
SHA256SUMS.txt                       file checksums
```

### 2. Check the files

In the unzipped directory, run the command for your system:

```bash
# Linux
sha256sum -c SHA256SUMS.txt

# macOS
shasum -a 256 -c SHA256SUMS.txt
```

On Windows PowerShell:

```powershell
Get-Content SHA256SUMS.txt | ForEach-Object {
    $expected, $file = $_ -split '  ', 2
    if ((Get-FileHash $file -Algorithm SHA256).Hash -ne $expected) {
        throw "Checksum mismatch: $file"
    }
}
```

All checks must pass. Check the commit in `handoff.json` too: different candidate
builds can have the same SDK version.

### 3. Install

```bash
python3 -m venv .venv
```

Activate it with `source .venv/bin/activate` on macOS/Linux, or
`.venv\Scripts\Activate.ps1` in Windows PowerShell. Then:

```bash
python -m pip install ./oglo-0.1.0rc8.dev9-py3-none-any.whl
python -c "import oglo; print(oglo.__version__)"
oglo --help
```

### 4. Open the matching examples

```bash
python -m tarfile -e oglo-0.1.0rc8.dev9.tar.gz .
cd oglo-0.1.0rc8.dev9
```

Follow the included README. Run examples from this extracted folder so they match
the installed wheel. [Replay](04_recording.md#reading-one-back) needs no hardware.

### 5. Test your setup

Run the [acceptance checks](07_acceptance.md). Use `--single` for one glove, and
test both together for a two-hand setup. Use the 75-minute test to check long
recording and device-clock rollover on the intended disk.

Passing software tests does not prove physical capture quality. BLE throughput,
hardware synchronization, and force calibration need separate validation.
