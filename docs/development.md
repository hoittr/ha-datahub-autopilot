# Development

Running the tests, how the documentation is tested, and releasing.

Part of the documentation of [Marine Autopilot Remote](../README.md). The safety
rules are in the README: [read them first](../README.md#safety). When in doubt,
press STANDBY on the p70 and steer by hand.

## Running the tests

```bash
# Pure unit tests (NMEA generator, Signal K conversion helpers): pytest only
python3 -m pytest tests/ -q --ignore=tests/ha

# The integration inside a real Home Assistant core, against fake Signal K and
# DataHub servers on 127.0.0.1 (about 9 minutes). requirements-test.txt is
# Home Assistant 2026.12 on Python 3.14, through Home Assistant's own test
# plugin, pytest-homeassistant. CI also runs 2026.10, 2025.4 (Python 3.13) and
# 2024.6, the minimum (Python 3.12), through the older
# pytest-homeassistant-custom-component, and whatever Home Assistant is
# newest, unpinned (only the weekly run fails on that one).
pip install -r requirements-test.txt
python3 -m pytest tests/ha -q
```

The pure suite includes a golden differential test locking the legacy NMEA
generator to the original field-tested implementation. Neither suite talks to a
boat.

## Documentation tests

The documentation is tested like the code.

`tests/test_docs.py` needs nothing but pytest and runs with the pure unit
tests. It checks that:

- the README has no relative link or picture, and every reference label it
  uses is defined. HACS shows the README inside Home Assistant, where a
  relative target does not resolve;
- every link and picture that points into this repository, from `README.md`,
  `docs/*.md` or `examples/*.yaml`, names a file that exists, and every
  `#fragment` a heading or an anchor that exists;
- a fixed list of safety sentences is in `README.md` itself, not only behind a
  link, and the safety section stands above the first install instruction;
- the Field status section names the date, the version and the steps that were
  run, and no page, example or module docstring carries one of a fixed list of
  over-claims;
- the dockside steps of the commissioning checklist are word for word the
  steps that were run on 2026-12-18. An edit to them needs a new run, or a
  status that says which wording was run;
- every error text quoted under "If something looks wrong" in the README is
  also in `docs/troubleshooting.md`.

Two tests in `tests/ha/test_08_diagnostics_translations.py` need Home
Assistant:

- `test_readme_quotes_the_errors_as_the_code_words_them` takes error messages
  from the integration's own code (the refusals, the timeouts, the withdrawn
  requests) and looks for each, character for character, in
  `docs/troubleshooting.md`. It also forbids every page to say that a command
  which was given up on can no longer arrive.
- `test_wording_claims_only_what_is_known` checks that the README and
  `docs/setup.md` name the plugin the way the Signal K Appstore and the plugin
  configuration list it, and that the setup dialog, the `advance_waypoint`
  description and the module docstring claim no more than is known.

## Releasing

- The README's links and pictures point at `master`, so merge to `master`
  before publishing a release.
- Publishing a GitHub release attaches `datahub_autopilot-<tag>.zip` to it
  (`.github/workflows/release.yaml`).
- `scripts/package.sh` builds such a zip locally into `dist/`.
