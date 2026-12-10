# Contributing

Use [Issues](https://github.com/spikked27/AOSmith-BLE/issues) for reproducible bugs,
model compatibility reports and feature requests. Include the heater model,
firmware and integration/Home Assistant versions. Redact personal information
from logs and diagnostics; never post PINs or pairing credentials.

For code changes, install `requirements-test.txt`, follow the Bluetooth/USB
requirements setup in `.github/workflows/tests.yml`, and run:

```sh
ruff check .
ruff format --check .
pytest -q
python scripts/build_release.py
```

Add focused regressions for protocol or lifecycle changes. Use captured, redacted
frames or a simulated peripheral; mark hardware assumptions explicitly. Keep
writes serialized, preserve original backups, and never replay a write to resolve
an ambiguous acknowledgement. Ordinary polling must not change heater settings.
The sole automatic-write exception is ClockGuard: a missed value-changing tariff
transition with fresh before/after evidence, verified device schedule and fresh
eligibility checks. Preserve its one-attempt-per-episode and 24-hour durable limits;
never use the non-ticking clock readback to trigger correction.

Pull requests should explain the user-facing change, validation and model coverage.
Do not include proprietary app binaries, raw private diagnostics or credentials.

## Release channels

Keep local experiments in a local checkout until the maintainer approves sharing them.
Use the `beta` branch for opt-in prereleases and `latest` for confirmed full releases.
For an approved beta, set the version to `X.Y.Zb1` (increment the beta number for
each build) and update the release notes. After the candidate passes CI and the
maintainer confirms hardware testing, promote the reviewed changes to `latest`
with a stable `X.Y.Z` version.

In GitHub Actions, run **Tests** on the intended release branch and enter the exact
manifest version. A push or pull request runs checks only. A successful manual run
publishes a beta as a prerelease, or marks the confirmed stable version Latest.
The home test installation opts in using the AO Smith **Pre-release** switch.
