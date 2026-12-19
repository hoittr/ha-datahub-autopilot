# Development

Running the tests, how the documentation is tested, and releasing.

Part of the documentation of [Marine Autopilot Remote](../README.md).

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
generator to the original implementation. Neither suite talks to a boat.

## Documentation tests

The documentation is tested like the code.

`tests/test_docs.py` needs nothing but pytest and runs with the pure unit
tests. It checks that:

- the README has no relative link or picture, and every reference label it
  uses is defined. HACS shows the README inside Home Assistant, where a
  relative target does not resolve. Its links out of the repository and its
  two install buttons are held to the letter (`README_LINKS_OUT`,
  `README_BUTTONS`), and its pictures have a width in per cent, so that they
  stay side by side on a phone;
- every link and picture that points into this repository, from `README.md`,
  `docs/*.md` or `examples/*.yaml`, names a file that exists, and every
  `#fragment` a heading or an anchor that exists;
- the README stays a short introduction: its eight sections in their order, at
  most 190 lines, one row of the Documentation table for every page of
  `docs/`, no mention of the DataHub backend, and what it says the remote does
  (`README_CLAIMS`). No page has a section on that backend;
- every page of `docs/` opens with a line that points back to the README, and
  every page but this one and the changelog with a pointer to the safety
  rules;
- the basic safety rules are in the README itself, in its Safety section,
  above the first install instruction and button (`README_SAFETY_RULES`), the
  seven install steps are there in short (`README_INSTALL`), and every rule of
  the longer list is on the page it belongs to (`SAFETY_RULES`:
  `docs/safety.md`, the checklist, the setup page and so on);
- `docs/checklist.md` has its CAUTION box and its twelve steps in order, the
  README links to it from Safety and from the last install step, and the steps
  are held word for word by two hashes: an edit to a step is made
  deliberately, and the hash with it;
- no page, example, module docstring or text shown in Home Assistant
  (`strings.json`, `services.yaml`) reports on trials or over-claims. The
  phrases are two fixed lists in the test file, `STATUS_WORDING` and
  `OVERCLAIMS`. The documentation says what the remote does, and a third
  list, `AUTHORS_OWN`, holds every sentence that names a particular boat's
  setup;
- every error text quoted in the README, in the checklist or in the safety
  rules is also in `docs/troubleshooting.md`.

Two tests in `tests/ha/test_08_diagnostics_translations.py` need Home
Assistant:

- `test_docs_quote_the_errors_as_the_code_words_them` takes error messages
  from the integration's own code (the refusals, the timeouts, the withdrawn
  requests) and looks for each, character for character, in
  `docs/troubleshooting.md`. The answer to a Standby that a silent pilot does
  not confirm is also looked for in the checklist and the reference. Every
  text that any page quotes, in italics and double quotes, must be a text of
  the code: one of those messages, a string of the source or of
  `strings.json`, or an f-string of the source with its values filled in. It
  also forbids every page to say that a command which was given up on can no
  longer arrive.
- `test_wording_claims_only_what_is_known` checks that the README and
  `docs/setup.md` name the plugin the way the Signal K Appstore and the plugin
  configuration list it, and that the setup dialog, the `advance_waypoint`
  description and the module docstrings say what the integration does and no
  more, and point at no section of the README that is gone.

## Releasing

- The README's links and pictures point at `master`, so merge to `master`
  before publishing a release.
- github.com shows the README of `master`. HACS shows the README of the
  version that is installed, or of the latest release when none is: a change
  to the README reaches HACS with the next release.
- Publishing a GitHub release attaches `datahub_autopilot-<tag>.zip` to it
  (`.github/workflows/release.yaml`).
- `scripts/package.sh` builds such a zip locally into `dist/`.
