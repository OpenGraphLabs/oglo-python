# Update the Python SDK

This feature is for researchers who use `import oglo` in their own programs. It
updates the Python package in the running environment. Glove firmware, recording
files and [managed firmware settings](10_managed_firmware.md) are separate.

## First installation

SDKs through `0.1.0rc8.dev8` have no SDK updater. Install the new wheel once
in each research environment. Use a project virtual environment with pip.
For a source checkout or editable installation, continue using version control.

To start from an IDE or notebook, close any running experiments. Save the
[release installer](https://github.com/OpenGraphLabs/oglo-python/releases/download/v0.1.0rc8.dev9/install.py)
as `install_oglo.py` next to your script or notebook. Run this once in the
environment you use for capture.

```python
import install_oglo
install_oglo.main(["--no-auto-firmware"])
```

Restart Python or the notebook kernel. You can remove `install_oglo.py`.
The flag leaves existing firmware settings unchanged. See also the
[shell installer](../README.md#install) and
[wheel instructions](08_candidate_status.md#evaluate-the-package).

## Normal use

Keep your existing script. Importing oglo does not start any update work.
After a successful `connect()` or `connect_pair()`, a background check can
print a short notice to standard error. It never waits for a reply. With the
default setting, the SDK you started with stays installed.

After saving the experiment and closing every glove, run this in the same
Python environment. In a notebook, use a separate cell.

```python
import oglo
oglo.update()
```

The call returns the installed version, including when no upgrade is needed.
Restart the interpreter or notebook kernel after a change. Do not reload
individual modules. Other running programs using that environment should
restart before their next experiment too.

## Choose a mode

Use one of the following in Python. Settings persist per user and Python
environment. Check the effective mode with `oglo.get_update_mode()`.

| Call | Behavior |
| --- | --- |
| `oglo.set_update_mode("notify")` | Default. Show a notice once per new version. |
| `oglo.set_update_mode("off")` | No background checks or automatic installs. Explicit `oglo.update()` still works. |
| `oglo.set_update_mode("auto")` | Opt in to installation at Python exit after a successful connection in a virtual or Conda environment. |

For an offline machine, set `OGLO_SDK_UPDATES=off` before launching Python.
It overrides preferences and blocks explicit SDK downloads as well. It has
no effect on the firmware channel. To reproduce a study, pin oglo in your
project's environment file, leave automatic installation off and record
`oglo.__version__` with each run.

A normal check runs at most once per process. Successful checks are cached
for 24 hours per environment. Very short scripts can exit before a notice
arrives. A failed or interrupted check can retry in another process. An
offline check never prevents a connection. Explicit `oglo.update()` checks
immediately and raises `oglo.SDKUpdateError` on failure.

## What gets installed

The updater checks a small [release index](../sdk-releases.json) from the
public OpenGraphLabs/oglo-python main branch. It selects a newer release for
the running Python version. Stable installations skip prereleases. Development
installations may receive newer prereleases or a stable version. The index and
public GitHub release must agree on the SHA-256 of the exact OGLO wheel.
These checks rely on HTTPS and the repository's publishing permissions.

The SDK validates the wheel and its requirements and tests importing it
in a fresh interpreter. Installation uses this interpreter's pip with the
local wheel, package indexes disabled and no dependency changes. Missing
dependencies, an editable installation, an unsupported environment or a
mismatch between the loaded and installed SDK prevent replacement.

An open glove or active `oglo.record()` in this or another process using
this SDK installation blocks upgrades. Close the device, including both
members of a pair, before upgrading. An idle but connected glove still counts.
Automatic installation waits until interpreter exit, rechecks the release
and skips a busy environment. The check and installation can delay exit.
An interrupted process or a kernel killed by its host may not
run exit handlers. A subsequent session can retry. The lock cannot coordinate
external package managers, older SDKs or other device clients.

To go back to a known version, install its exact wheel from
[GitHub Releases](https://github.com/OpenGraphLabs/oglo-python/releases) in a
fresh project environment. Keep version control or a lock file for your
dependencies.
