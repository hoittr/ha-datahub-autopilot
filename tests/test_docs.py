"""The documentation, checked without Home Assistant (standard library only).

README.md is a short introduction: what the remote does, what it needs, the
basic safety rules and the install steps. HACS also shows it inside Home
Assistant, where a relative link or picture does not resolve. docs/*.md has
the detail. These tests keep the links alive, the safety rules where a reader
finds them, the first-use checklist whole, and every page to what the remote
does: no page reports on trials, and none claims more than it can. The texts
shown inside Home Assistant (strings.json, services.yaml) and the module
docstrings are held to the same.

Whether the quoted error texts match the code is checked where Home Assistant
is at hand: tests/ha/test_08_diagnostics_translations.py.
"""

from __future__ import annotations

import ast
import hashlib
import re
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
README = REPO / "README.md"
DOCS = REPO / "docs"
DOC_PAGES = sorted(DOCS.glob("*.md"))
EXAMPLES = sorted((REPO / "examples").glob("*.yaml"))
COMPONENT = REPO / "custom_components" / "datahub_autopilot"
MODULES = sorted(COMPONENT.glob("*.py"))
# what Home Assistant itself shows: the setup dialog, entity and service texts
UI_TEXTS = (COMPONENT / "strings.json", COMPONENT / "translations" / "en.json",
            COMPONENT / "services.yaml")
PACKAGE_SCRIPT = REPO / "scripts" / "package.sh"

PAGES = {"setup.md", "checklist.md", "safety.md", "dashboard.md", "reference.md",
         "troubleshooting.md", "upgrading.md", "changelog.md", "development.md"}

GITHUB = "https://github.com/hoittr/ha-datahub-autopilot/"
BLOB = GITHUB + "blob/master/"
WORKFLOW = GITHUB + "actions/workflows/"
RAW = "https://raw.githubusercontent.com/hoittr/ha-datahub-autopilot/master/"

FENCE = re.compile(r"^```.*?^```[^\n]*$", re.M | re.S)
INLINE_TARGET = re.compile(r"\]\(([^)\s]+)\)")
HTML_TARGET = re.compile(r'\b(?:src|href)="([^"]*)"')
DEFINITION = re.compile(r"^\[([^\]]+)\]:[ \t]*(\S+)[ \t]*$", re.M)
LABEL_USE = re.compile(r"\]\[([^\]]+)\]")
URL = re.compile(r"https?://[^\s<>\"'`)\]]+")
HEADING = re.compile(r"^#{1,6}[ \t]+(.*?)[ \t]*$", re.M)
ANCHOR = re.compile(r'<a name="([^"]+)"></a>')
# an error text as the pages quote it: *"…"*, in italics (not **"…"**, which is bold)
QUOTE = re.compile(r'(?<!\*)\*"([^"]+)"\*(?!\*)')


def prose(text: str) -> str:
    """A Markdown page without its fenced code blocks: nothing in them is a link."""
    return FENCE.sub("", text)


def targets(text: str) -> list[str]:
    """Every link and picture target of a page: inline, HTML and reference definitions."""
    text = prose(text)
    return (INLINE_TARGET.findall(text) + HTML_TARGET.findall(text)
            + [target for _, target in DEFINITION.findall(text)])


def slug(heading: str) -> str:
    """The fragment github.com gives a heading (one without an underscore: see anchors)."""
    kept = "".join(c for c in heading.lower() if c not in "*`_")
    kept = "".join(c for c in kept if c.isalnum() or c in " -")
    return kept.replace(" ", "-")


def anchors(path: Path) -> set[str]:
    """The fragments a Markdown file answers to: explicit anchors and heading slugs."""
    text = path.read_text()
    titles = HEADING.findall(prose(text))
    # slug() drops every underscore as emphasis markup; github.com keeps one that
    # is part of a name. With no underscore in a heading the two agree.
    assert not [title for title in titles if "_" in title], f"{path.name}: underscore in a heading"
    headings = [slug(title) for title in titles]
    # github.com numbers a repeated heading (-1, -2): a link would reach the first only
    assert len(headings) == len(set(headings)), f"{path.name}: two headings share a fragment"
    return set(ANCHOR.findall(text)) | set(headings)


def plain(text: str) -> str:
    """Text as it reads: no blockquote markers, no emphasis asterisks, one space."""
    lines = (re.sub(r"^> ?", "", line) for line in text.splitlines())
    return " ".join(" ".join(lines).replace("*", "").split())


def reads(text: str) -> str:
    """plain(), and no underscores either: _so_ is emphasis as well, and a pattern's
    word boundary does not see past one."""
    return " ".join(plain(text).replace("_", " ").split())


def section(text: str, heading: str) -> str:
    """From a second-level heading up to the next one."""
    start = text.index(f"\n{heading}\n") + 1
    return text[start:text.index("\n## ", start)]


def everything_said() -> dict[str, str]:
    """Every text of the repository a user reads about the remote, by name."""
    said = {page.name: page.read_text()
            for page in (README, *DOC_PAGES, *EXAMPLES, *UI_TEXTS, PACKAGE_SCRIPT)}
    for module in MODULES:
        said[f"{module.name} docstring"] = ast.get_docstring(ast.parse(module.read_text())) or ""
        assert said[f"{module.name} docstring"], module.name
    # README, nine pages, two examples, three UI texts, the packaging script,
    # and the docstring of each of the fourteen modules
    assert len(said) >= 30, sorted(said)
    return said


def assert_in_tree(path: Path, fragment: str, where: str) -> None:
    assert path.is_file(), f"{where}: no such file"
    assert REPO in path.resolve().parents, f"{where}: outside the repository"
    if fragment:
        assert path.suffix == ".md", f"{where}: a fragment into a file that is not Markdown"
        assert fragment in anchors(path), f"{where}: no heading or anchor #{fragment}"


def test_readme_has_no_relative_target() -> None:
    """HACS shows the README inside Home Assistant: only absolute targets and in-page
    anchors work there. And every reference label that is used is defined."""
    text = prose(README.read_text())
    found = targets(text)
    assert len(found) > 30, len(found)        # the patterns above still find the links
    for target in found:
        assert target.startswith(("https://", "#")), target
    defined = [label for label, _ in DEFINITION.findall(text)]
    assert len(defined) == len(set(defined)), "a reference label is defined twice"
    used = set(LABEL_USE.findall(text))
    assert used - set(defined) == set(), "used but not defined"
    assert set(defined) - used == set(), "defined but not used"
    # the screenshots: each from docs/images of this repository, each with its alt
    # text, and each a share of the page's width: side by side on a phone as well,
    # where a width in pixels stacks them into three screens of pictures
    pictures = re.findall(r"<img [^>]*>", text)
    assert len(pictures) >= 2, pictures
    for picture in pictures:
        assert f'src="{RAW}docs/images/' in picture, picture
        assert re.search(r'alt="[^"]{40,}"', picture), picture
    shares = [int(share) for share in re.findall(r'<img [^>]*\bwidth="(\d+)%"', text)]
    assert len(shares) == len(pictures) and sum(shares) <= 96, shares


# Where the README's links out of the tree lead. test_every_target_exists cannot
# follow them, so they are held to the letter here.
README_LINKS_OUT = {
    "releases": GITHUB + "releases",
    "issues": GITHUB + "issues",
    "badge-release": "https://img.shields.io/github/v/release/hoittr/ha-datahub-autopilot",
    "badge-hacs": "https://img.shields.io/badge/HACS-Custom-41BDF5.svg",
    "hacs": "https://hacs.xyz/",
    "badge-ha": "https://img.shields.io/badge/Home%20Assistant-2024.6%2B-blue.svg",
    "home-assistant": "https://www.home-assistant.io/",
    "badge-license": "https://img.shields.io/badge/License-MIT-green.svg",
    "signalk": "https://signalk.org/",
    "plugin": "https://github.com/SignalK/signalk-autopilot",
}
# The two buttons of the Install section: each opens the reader's own Home Assistant.
README_BUTTONS = (
    "(https://my.home-assistant.io/redirect/hacs_repository/"
    "?owner=hoittr&repository=ha-datahub-autopilot&category=integration)",
    "(https://my.home-assistant.io/redirect/config_flow_start/?domain=datahub_autopilot)",
)


def test_readme_links_out_of_the_tree_are_the_known_ones() -> None:
    text = README.read_text()
    defined = dict(DEFINITION.findall(prose(text)))
    outside = {label: target for label, target in defined.items()
               if not target.startswith((BLOB, RAW, WORKFLOW))}
    assert outside == README_LINKS_OUT, set(outside.items()) ^ set(README_LINKS_OUT.items())
    for button in README_BUTTONS:
        assert text.count(button) == 1, button
        assert button in section(text, "## Install"), button
    # and nothing else leaves the tree: the two buttons and their two pictures
    inline = INLINE_TARGET.findall(prose(text))
    assert len(inline) == 4 and all("my.home-assistant.io/" in target for target in inline), inline


def test_every_target_exists() -> None:
    """Links into this repository name files, headings and anchors that exist."""
    checked = 0
    # absolute links, wherever they stand (also in a code block or a YAML comment)
    for page in (README, *DOC_PAGES, *EXAMPLES):
        for url in URL.findall(page.read_text()):
            url = url.rstrip(".,;:")
            where = f"{page.name}: {url}"
            if url.startswith((BLOB, RAW)):
                path, _, fragment = url.removeprefix(BLOB).removeprefix(RAW).partition("#")
                assert_in_tree(REPO / path, fragment, where)
                checked += 1
            elif url.startswith(WORKFLOW):
                workflow = url.removeprefix(WORKFLOW).removesuffix("/badge.svg")
                assert_in_tree(REPO / ".github" / "workflows" / workflow, "", where)
                checked += 1
    # in-page anchors of the README
    for target in targets(README.read_text()):
        if target.startswith("#"):
            assert_in_tree(README, target[1:], f"README.md: {target}")
            checked += 1
    # the docs pages are read on github.com: they link into the tree relatively
    assert {page.name for page in DOC_PAGES} == PAGES
    for page in DOC_PAGES:
        for target in targets(page.read_text()):
            where = f"docs/{page.name}: {target}"
            assert not target.startswith((BLOB, RAW)), f"{where}: make it relative"
            if target.startswith(("https://", "http://")):
                continue
            path, _, fragment = target.partition("#")
            assert_in_tree((page.parent / path) if path else page, fragment, where)
            checked += 1
    assert checked > 40, checked              # the patterns above still find the links


def test_readme_is_a_short_introduction() -> None:
    """The README says what the remote is and how to get it; the detail is in docs/."""
    text = README.read_text()
    # (the owner's limit: a visitor is given the plugin and the basic rules, no more)
    assert len(text.splitlines()) <= 190, len(text.splitlines())
    headings = re.findall(r"^## (.+)$", prose(text), re.M)
    assert headings == ["What you get", "How it works", "What you need", "Safety", "Install",
                        "If something looks wrong", "Documentation", "License"], headings
    # one row of the Documentation table for every page of docs/
    table = section(text, "## Documentation")
    rows = [line for line in table.splitlines() if line.startswith("| [")]
    assert len(rows) == len(PAGES), rows
    labels = {target.removeprefix(BLOB + "docs/"): label
              for label, target in DEFINITION.findall(text) if target.startswith(BLOB + "docs/")}
    assert set(labels) == PAGES, set(labels) ^ PAGES
    for name, label in labels.items():
        assert sum(f"][{label}]" in row.split("|")[1] for row in rows) == 1, name


# The one line on real use: where the remote is in use, and on what. No page says
# more than this about a boat, and none says what was or was not tried on it.
IN_USE = ("In use on the author's boat, at the dock and under way: Raymarine EV-1, ACU-400 "
          "and p70s, through a Victron Cerbo GX MK2 (Venus OS Large, Signal K server 2.37.0, "
          "signalk-autopilot 2.6.0).")

# Every sentence that names the author's boat or Home Assistant. Apart from the
# line above, each one says how something is set up there, and none how the
# remote did: a new sentence about that boat is a deliberate addition to this list.
AUTHORS_OWN = {
    "README.md": (IN_USE,),
    "setup.md": (
        'Where this page says "this stack" it means Signal K server 2.37.0 with '
        "signalk-autopilot 2.6.0, the versions on the author's boat.",
        "The author's MK2 has the Victron bus on `vecan0` and the Raymarine backbone on "
        "`vecan1`, through a second connection.",
        "The settings on the author's boat: pilot address 204, Act as the Raymarine p70 "
        "control head unticked, Enable Autopilot V2 API on, Signal K security off.",
        "On the author's Home Assistant 2026.12 a store panel called Marketplace stands in "
        "place of HACS: it lists this repository with its GitHub description and releases, "
        "and asks you to accept a risk warning once before it installs or updates anything.",
    ),
}


def test_the_authors_boat_is_named_for_its_setup_only() -> None:
    assert plain(section(README.read_text(), "## What you need")).endswith(IN_USE)
    # (any form of the word: the author's, the authors', its author)
    author = re.compile(r"\bauthor(?:s|'s|s')?\b", re.I)
    for name, text in everything_said().items():
        page = plain(text)
        allowed = AUTHORS_OWN.get(name, ())
        for sentence in allowed:
            assert len(author.findall(sentence)) == 1, sentence
            assert page.count(sentence) == 1, f"{name}: {sentence}"
        assert len(author.findall(page)) == len(allowed), f"{name}: {author.findall(page)}"
        own = re.search(r"\b(?:my|our|the (?:developer|maintainer)'s)(?: own)? (?:boat|pilot)\b",
                        page, re.I)
        assert not own, f"{name}: {own.group()}"


def test_readme_no_longer_presents_the_datahub_backend() -> None:
    """The legacy section was removed, with its comparison table and its Known
    issues: from the README, and not moved to a page of docs/ either."""
    # the README does not mention that backend at all, in any spelling (the
    # repository and the integration's domain keep its name)
    readme = README.read_text().lower()
    for name in ("ha-datahub-autopilot", "datahub_autopilot"):
        readme = readme.replace(name, "")
    for gone in ("datahub", "legacy", "predictwind", "track-mode", "track mode"):
        assert gone not in readme, gone
    for page in (README, *DOC_PAGES):
        text = page.read_text()
        for gone in ("Legacy: the DataHub Track-mode backend", "Known issues",
                     "legacy-the-datahub-track-mode-backend", "reported to PredictWind"):
            assert gone not in text, f"{page.name}: {gone}"
        # and no page has a section on it, or a list of known problems, under any title
        for heading in HEADING.findall(prose(text)):
            assert not re.search(r"datahub|legacy|predictwind|\bknown\b", heading, re.I), (
                f"{page.name}: {heading}")
    # nothing a user reads points at the section that is gone: not the setup
    # dialog, not a service description, not a module docstring
    for name, text in everything_said().items():
        assert "known issues" not in " ".join(text.lower().split()), name


# The two pages nobody reads at the helm: they point back to the README, and
# carry no helm warning.
NOT_FOR_THE_HELM = {"changelog.md", "development.md"}


def test_every_page_points_back_to_the_readme_and_the_safety_rules() -> None:
    """A page of docs/ is reached from a search engine as often as from the README."""
    assert NOT_FOR_THE_HELM < PAGES
    for page in DOC_PAGES:
        top = " ".join(page.read_text().split("\n## ")[0].split())
        assert "Part of the documentation of [Marine Autopilot Remote](../README.md)" in top, page
        rules = ("[short version](../README.md#safety)" if page.name == "safety.md"
                 else "[safety rules](safety.md)")
        warning = "When in doubt, press STANDBY on the p70 and steer by hand."
        for line in (rules, warning):
            assert (line in top) == (page.name not in NOT_FOR_THE_HELM), f"{page.name}: {line}"


# The basic rules. They stand in the README itself, in its Safety section and
# above the first install instruction: not only on a page of docs/, behind a link.
README_SAFETY_RULES = (
    "The remote sends real commands to the pilot that steers your boat. Treat it as you "
    "treat the p70:",
    "Someone must be able to reach STANDBY on the p70 at all times.",
    "The remote is one more keypad, not a replacement for the watch.",
    "The pilot does the steering.",
    "If Home Assistant, the Wi-Fi or Signal K stops, it keeps steering its locked heading",
    "a dead remote cannot stop it",
    "Steering switch off puts the pilot in STANDBY: the boat is hand-steering at once.",
    "On puts it in Auto, on the heading the boat has at that moment.",
    "one real course change, with no confirmation",
    "Unavailable means the remote cannot see the pilot. Go to the helm.",
    'Keep the Steering switch and the Standby button away from voice assistants, scenes and '
    '"turn off all" actions.',
    "First use at the dock, then in open water, in daylight, with sea room,",
)

# The README outside its Safety section: first aid, and the licence. (That the
# checklist and the troubleshooting page are to be saved or printed before leaving
# the dock is said where it is needed: on those two pages and in the last setup
# step. See SAFETY_RULES.)
README_FIRST_AID = (
    "When in doubt, go to the helm: press STANDBY on the p70 and steer by hand.",
    "MIT, provided without warranty",
)

# The seven install steps in short. Each can be done from the README alone; the
# setup page has the long form.
README_INSTALL = (
    "Coming from v1? Read [Upgrading from v1][upgrading] first.",
    "1. Check that Signal K sees the pilot:",
    '2. Install the plugin. In the Signal K Appstore, search for "autopilot" and install '
    "`@signalk/signalk-autopilot`. Restart Signal K and enable the plugin. Set type "
    "Raymarine NMEA2000 and the pilot's address (normally 204), and leave Act as the "
    "Raymarine p70 control head unticked.",
    "3. Install the integration through [HACS][hacs] as a custom repository, or unzip the "
    "zip from the [releases page][releases] into `config/custom_components/`. Restart "
    "Home Assistant.",
    "4. Add the integration. Backend Signal K, host `venus.local` or the Cerbo's IP, port "
    "`3000`. Keep the name Autopilot remote: the examples use its entity ids.",
    "5. Un-expose the Steering switch in Settings → Voice assistants → Expose.",
    "6. Add the dashboard.",
    "7. Try it at the dock with the [first-use checklist][checklist].",
)

# What the README promises a visitor. Each is a statement about what the remote
# does, and each is true of the code: reference.md says the same at length.
README_CLAIMS = (
    "send Raymarine's own course keys, with no confirmation prompt on the p70.",
    "Auto and Standby from your phone, also without a prompt.",
    "The Standby button stays available even when the remote cannot see the pilot.",
    "Data more than 10 s old is never shown as current: the pilot's state and locked "
    "heading go unavailable.",
    "If a Signal K server, for most people a Cerbo GX, is already on your NMEA 2000 "
    "backbone, there is no gateway to add.",
    "The pilot's own state, live. Standby, Auto, Wind vane or Track, locked heading, boat "
    "heading, SOG, and rudder angle if you have a rudder reference.",
    "Six services (`adjust_heading`, `set_heading`, `engage`, `disengage`, `tack`, "
    "`advance_waypoint`) and two events.",
    "No route needed. The pilot runs in its normal Auto mode: no route, no navigation data, "
    "no GPS fix.",
    "A Raymarine Evolution autopilot (EV-1 course computer) and its p70 or p70s control head.",
    "A [Signal K server][signalk] on the same NMEA 2000 backbone.",
    "The [signalk-autopilot][plugin] plugin on that server.",
    "Home Assistant 2024.6 or newer on the boat network.",
)

# Each of these is a rule somebody at the helm relies on, on the page where a
# reader looks for it. The README's Safety section ends with a link to the first.
SAFETY_RULES = {
    "safety.md": (
        "This integration commands a machine that physically moves your rudder.",
        "Someone must be able to reach STANDBY on the p70 at all times.",
        "a convenience layer, not a substitute for a watch",
        "a dead remote cannot stop the pilot either",
        "turning the Steering switch OFF puts the pilot in STANDBY",
        "it takes the helm on the heading the boat has at that moment",
        "Keep the Steering switch away from voice assistants and bulk actions.",
        "Nudges are bounded; `set_heading` is not.",
        "a bear-away, possibly a gybe",
        "how far the pilot turns is up to the pilot: know what yours does before you call `tack`",
        "means the key was sent, not that the pilot turned.",
        "A disengage is OK only when the pilot itself has reported Standby after the command.",
        "cannot be recalled and can still be carried out, also after the Standby",
        "Old data is never shown as current.",
        "nobody is steering. Go to the helm.",
        "When the switch is unavailable, use the Standby button.",
        "dockside first, then open water, daylight, sea room",
        "go through the checklist on your boat before you rely on the remote",
        # the numbers and the sides inside the rules above
        "A nudge button is one ±1° or ±10° keypress.",
        "The Target heading dial accepts at most 30° per entry",
        "The `set_heading` service has no limit: any course, however large the turn, at once.",
        "`adjust_heading` takes up to ±180°",
        '`port` sends the -1 and -10 keys together (Raymarine\'s "tack to port"), `starboard` '
        "the +1 and +10 keys.",
        "When the pilot's data is more than 10 s old, the Steering switch, Pilot state and "
        "Locked heading go unavailable",
        "a ±1° nudge before a ±10°",
    ),
    "checklist.md": (
        "stop at the first step that does not behave as described: press STANDBY on the p70 "
        "and steer by hand",
        "keep clear of the wheel and keep each spell in Auto short",
        "If nothing happens, do not call it again: tack from the p70.",
        "Save or print this page and [Troubleshooting](troubleshooting.md) before you leave "
        "the dock",
        # (every step is held word for word as well: test_checklist_steps_are_word_for_word)
        "do not use the remote, report it",
        "rises by exactly 1, with no prompt",
        "Only then +10 and −10.",
        "port buttons turn the bow to port",
        "try one of more than 30° on the dial: it must be refused",
        "knowing the pilot's AutoTack angle",
    ),
    "setup.md": (
        "Read [Upgrading from v1](upgrading.md) before you add Signal K.",
        "remove the fuse",
        "Leave Act as the Raymarine p70 control head (WARNING: unknown consequences) unticked",
        "These checks only read: nothing is sent to the pilot during setup.",
        "Un-expose `switch.autopilot_remote_steering`",
        "one real course change, with no confirmation",
        "save or print the checklist and [Troubleshooting](troubleshooting.md) before you leave",
    ),
    "dashboard.md": (
        "one real course change, with no confirmation",
        "A pilot that loses power fires no disengaged event.",
        "In automations, scripts and voice commands call the services, not the entities.",
        "Do not expose the Steering switch or the Standby button to a voice assistant",
    ),
    "reference.md": (
        "a bear-away, possibly a gybe",
        '`port` sends the -1 and -10 keys together (Raymarine\'s "tack to port"), `starboard` '
        "the +1 and +10 keys.",
        "At most 30° per entry from the locked heading shown",
        "A pilot that loses power fires no disengaged event.",
    ),
    # first aid: with the link down Standby is still tried, and an error is not
    # the end of a command
    "troubleshooting.md": (
        "The Standby button and `disengage` still try to send Standby",
        "cannot be recalled: it is carried out when that recovers",
        "the request can also arrive late from Home Assistant's own side",
        "A key that Signal K had already received can still be carried out.",
        "Read the locked heading before sending anything else.",
        "After a tack, do not call it again: tack from the p70.",
        "Save or print this page before you leave the dock",
    ),
    "upgrading.md": (
        "that automation would hand you the helm unasked",
    ),
}


def test_readme_keeps_the_basic_safety_rules() -> None:
    text = README.read_text()
    safety = plain(section(text, "## Safety"))
    for rule in README_SAFETY_RULES:
        assert plain(rule) in safety, rule
    readme = plain(text)
    for rule in (*README_FIRST_AID, *README_CLAIMS):
        assert plain(rule) in readme, rule
    # short: a list a skipper reads, with a link to the rules in full
    bullets = [line for line in section(text, "## Safety").splitlines() if line.startswith("- ")]
    assert 5 <= len(bullets) <= 7, len(bullets)
    assert "[Safety][safety]" in section(text, "## Safety")
    assert f"[safety]: {BLOB}docs/safety.md\n" in text
    assert "safety" in anchors(README)        # README.md#safety, which docs/safety.md links to
    # and the section stands above the first install instruction and button:
    # nothing above it is a numbered step or names where anything is installed
    start = text.index("\n## Safety\n")
    assert start < text.index("\n## Install\n")
    for install in ("my.home-assistant.io", "Appstore", "releases page", "Add the integration",
                    "as a custom repository", "custom_components", "Restart"):
        assert start < text.index(install), install
    assert not re.search(r"^\d+\. ", text[:start], re.M)


def test_readme_install_steps_are_whole() -> None:
    """Seven numbered steps, each one doable from the README, the v1 notice above them."""
    install = section(README.read_text(), "## Install")
    assert [int(number) for number in re.findall(r"^(\d+)\. ", install, re.M)] == list(range(1, 8))
    flat = plain(install)
    order = [flat.index(plain(step)) for step in README_INSTALL]
    assert order == sorted(order), order


def test_every_safety_rule_is_on_its_page() -> None:
    assert set(SAFETY_RULES) <= PAGES
    for name, rules in SAFETY_RULES.items():
        page = plain((DOCS / name).read_text())
        for rule in rules:
            assert plain(rule) in page, f"{name}: {rule}"


def test_first_use_checklist_is_whole() -> None:
    """Twelve steps, six at the dock and six under way, below the CAUTION box."""
    text = (DOCS / "checklist.md").read_text()
    assert text.startswith("# First-use checklist\n")
    assert ("[!CAUTION] Keep a hand near the p70, and stop at the first step that does not "
            "behave as described: press STANDBY on the p70 and steer by hand.") in plain(text)
    assert [int(number) for number in re.findall(r"^(\d+)\. ", text, re.M)] == list(range(1, 13))
    order = [text.index(mark) for mark in (
        "> [!CAUTION]", "Developer tools → Actions", "**At the dock**", "\n1. ", "\n6. ",
        "**Under way, with sea room, in daylight:**", "\n7. ", "\n12. ", "open an issue",
    )]
    assert order == sorted(order), order
    for step in (
        "1. Pilot in Standby.",
        "2. Press **Auto on the p70**.",
        "3. Press **Standby on the p70**",
        "4. Turn the **Steering switch on in HA**",
        "5. In Auto, press **+1** in HA",
        "6. Back in Standby, switch the pilot's power off",
        "7. Engage from HA and repeat step 5",
        "8. Call `set_heading` for a course 10-20° off the present one",
        "9. When heading roughly north anyway, call `set_heading` with `heading: 0`",
        "10. Select **Wind vane** and **Track** on the p70 in turn",
        "11. **Tack last**, in Wind vane mode, crew ready",
        "12. Disengage from HA with a hand on the wheel",
    ):
        assert f"\n{step}" in text, step
    # the README sends the reader here twice: from Safety and from the last install step
    readme = README.read_text()
    assert f"[checklist]: {BLOB}docs/checklist.md\n" in readme
    for heading in ("## Safety", "## Install"):
        assert "[first-use checklist][checklist]" in section(readme, heading), heading


def test_checklist_steps_are_word_for_word() -> None:
    """The twelve steps, down to the word.

    A reader follows them with a hand near the p70: what a step tells them to
    press, and what it tells them to expect, is not to change by accident. An
    edit to a step is made deliberately, and then the hash with it. (The steps
    at the dock have the wording they have had since v2.1.0.)
    """
    text = (DOCS / "checklist.md").read_text()
    dock, under_way, end = (text.index(mark) for mark in (
        "**At the dock**", "**Under way, with sea room, in daylight:**",
        "If a step does not behave as described,",
    ))
    at_the_dock = " ".join(text[dock:under_way].split())
    assert at_the_dock.startswith("**At the dock** (in Auto the pilot moves the rudder")
    assert "6. Back in Standby, switch the pilot's power off" in at_the_dock
    assert "7. " not in at_the_dock
    assert hashlib.sha256(at_the_dock.encode()).hexdigest() == (
        "d59b3653374bf6e75c695a8259ccea84dcaed09e651b299788df54a2e55ce0d7"
    ), "steps 1 to 6 changed"
    at_sea = " ".join(text[under_way:end].split())
    assert at_sea.startswith("**Under way, with sea room, in daylight:** 7. Engage from HA")
    assert at_sea.endswith("12. Disengage from HA with a hand on the wheel: the helm is free "
                           "at once and HA reports no error.")
    assert hashlib.sha256(at_sea.encode()).hexdigest() == (
        "3c6b60a6c3401a0ac8c0e2d5b7bba39c6abdc90e922d94327ac1748e41653436"
    ), "steps 7 to 12 changed"


# Reports on trials: what was, or was not, tried, run or seen on a boat. The pages
# say what the remote does. Each pattern is narrow enough to leave alone the error
# texts that are quoted word for word and the instructions of the checklist: see
# STAYS_SAYABLE.
STATUS_WORDING = tuple(re.compile(pattern, re.I) for pattern in (
    r"\bfield status\b",
    r"\bnot yet (?:been )?(?:tried|tested|run|seen|checked|verified|observed|commanded)\b",
    r"\b(?:has|have|was|were) not (?:yet )?been "
    r"(?:tried|tested|run|seen|checked|verified|observed)\b",
    r"\bnot (?:tried|tested|checked|verified|observed|seen)\b",
    r"\bwhat (?:has been|was) seen\b",
    r"\bseen on that (?:pilot|boat)\b",
    r"\ban expectation\b",
    r"\bnot an observation\b",
    r"\bnone expected\b",
    r"\b(?:untested|unverified)\b",
    r"\bstill (?:needs|to be (?:tried|tested|run|checked|verified|confirmed))\b",
    r"\bso far\b",
    r"\bon one boat\b",
    r"\bthe one stack\b",
    r"\bdockside (?:steps|checks|only)\b",
    r"\bat the dock only\b",
    r"\b(?:was|were) run on\b",
    r"\bhas (?:only )?run (?:on|at)\b",
    r"\ba real (?:pilot|boat)\b",
    r"\btested (?:on|at|path)\b",
    r"\bfield[- ]tested\b",
    r"\b(?:never|yet to be|only) (?:been )?(?:tried|tested|run|seen|checked|verified)\b",
    r"\bsea[- ]trials?\b",
    r"\b(?:remains?|still|yet) (?:to be done|to do|outstanding)\b",
    r"\b(?:was|were|been) (?:verified|checked|tried|tested|observed) "
    r"(?:end[- ]to[- ]end |only )?(?:on|at|under)\b",
))

# What the pages and the module docstrings used to say and, from "Only tried at
# the dock." on, what one could say to the same effect. Every pattern above must
# catch one of these, and every one of these must be caught: that keeps the list
# honest.
USED_TO_SAY = (
    "Read Field status and Safety before you install it.",
    "It has not yet been tried under way.",
    "Not yet tried under way.",
    "Wind vane and Track have not yet been seen on a real pilot.",
    "its sensor in Home Assistant was not checked.",
    "Steps 7 to 12 have not been run on a real pilot yet",
    "what they describe is what is expected, not what has been seen",
    "Seen on that pilot, at the dock:",
    "is an expectation from the plugin's source",
    "Raymarine's p70 manual, not an observation",
    "Confirmation prompts: None expected",
    "(from reading the code; not tried)",
    "Not tried: any other autopilot, control head or Signal K hardware.",
    "and what it does in Auto rather than Wind vane mode) has not been verified",
    "an effect on the p70 that is unverified",
    "still needs a trial under way",
    "still to be confirmed",
    "the Signal K backend has so far run",
    "None seen at the dock for Auto, Standby and ±1/±10, on one boat",
    "The one stack it has run on (at the dock)",
    "the dockside steps of the checklist have been run",
    "the dockside checks were",
    "the Signal K backend has run at the dock only",
    "The dockside steps were run on v2.1.0.",
    "the Signal K backend has run on one stack",
    "not yet commanded a real pilot",
    "The tested path is a Victron Cerbo GX",
    "the original field-tested implementation",
    "Ported from the field-tested streamer.py",
    "that was verified end-to-end on the boat",
    "Only tried at the dock.",
    "It has yet to be tried under way.",
    "Tack has never been tried.",
    "The sea trial is still outstanding.",
    "Steps 7 to 12 remain to be done.",
    "(not yet tried under way)",
)

# What must stay sayable: error texts of the code, instructions to the reader,
# and the README's one line on real use.
STAYS_SAYABLE = (
    "was sent to the pilot but not yet confirmed",
    "Standby was sent but is NOT confirmed: Signal K has no live data from the pilot, "
    "check the p70",
    "the pilot has not reported since the command",
    "Note which way round the pilot turns.",
    'The form says "No EV-1 Found" on this stack: expected, not an error',
    "dockside first, then open water, daylight, sea room",
    "First trials: dockside first",
    "steps 1 to 6 at the dock, with a hand near the p70, then steps 7 to 12 under way",
    IN_USE,
    "Neither suite talks to a boat.",
    "The documentation is tested like the code.",
    "so they can be unit tested standalone and diffed against the original script",
    "Screenshots from a simulated pilot.",
    "Only then +10 and −10.",
    "Only with no remote loaded at all is it an error.",
    "MIT, provided without warranty",
)

# Claims no page may make of a machine that moves a rudder.
OVERCLAIMS = tuple(re.compile(pattern, re.I) for pattern in (
    r"\b(?:fully|well|thoroughly|extensively|heavily|sea|battle)[- ]tested\b",
    r"\btested (?:under way|at sea|in anger)\b",
    r"\bproven\b",
    r"\bsafe\b",
    r"\bguarantee\w*\b",
    r"\b(?:works?|worked|passed|passes) (?:as described |as written |flawlessly |perfectly )?"
    r"on (?:the author's|my|our|a real) (?:boat|pilot)\b",
))

# What each of them is there for.
WOULD_OVERCLAIM = (
    "fully tested", "Fully-tested.", "Thoroughly tested.", "It is sea-tested.",
    "Tested under way.", "tested at sea", "It is proven.", "safe to use", "guaranteed",
    "no guarantee", "It guarantees nothing.",
    "Tack and set heading work as described on the author's boat.",
    "All twelve steps of the checklist passed on the author's boat.",
)


def test_no_page_reports_on_trials() -> None:
    """Nothing a user reads says what was, or was not, tried on a boat."""
    for pattern in STATUS_WORDING:
        assert any(pattern.search(said) for said in USED_TO_SAY), pattern.pattern
    for said in USED_TO_SAY:
        assert any(pattern.search(said) for pattern in STATUS_WORDING), said
    for said in STAYS_SAYABLE:
        for pattern in (*STATUS_WORDING, *OVERCLAIMS):
            assert not pattern.search(said), f"{said}: {pattern.pattern}"
    # (emphasis does not hide a phrase: _Not yet tried_ reads like Not yet tried)
    assert any(pattern.search(reads("_Not yet tried_ under way.")) for pattern in STATUS_WORDING)
    for name, text in everything_said().items():
        flat = reads(text)
        for pattern in STATUS_WORDING:
            found = pattern.search(flat)
            assert not found, f"{name}: {flat[max(0, found.start() - 60):found.end() + 40]}"


def test_no_page_overclaims() -> None:
    for pattern in OVERCLAIMS:
        assert any(pattern.search(said) for said in WOULD_OVERCLAIM), pattern.pattern
    for said in WOULD_OVERCLAIM:
        assert any(pattern.search(said) for pattern in OVERCLAIMS), said
    # (the safety rules themselves are none of these)
    assert not any(pattern.search("Safety: the safety rules in full") for pattern in OVERCLAIMS)
    for name, text in everything_said().items():
        flat = reads(text)
        for pattern in OVERCLAIMS:
            found = pattern.search(flat)
            assert not found, f"{name}: {flat[max(0, found.start() - 60):found.end() + 40]}"


def test_quoted_errors_come_from_the_troubleshooting_page() -> None:
    """The troubleshooting page is checked against the code, text by text. An error
    that the README, the checklist or the safety rules quote must be found there,
    as it is quoted: around an ellipsis, each part of it."""
    page = " ".join((DOCS / "troubleshooting.md").read_text().split())
    counted = {}
    for source in (README, DOCS / "checklist.md", DOCS / "safety.md"):
        quotes = QUOTE.findall(" ".join(source.read_text().split()))
        counted[source.name] = len(quotes)
        for quote in quotes:
            parts = [part.strip() for part in quote.split("…") if part.strip()]
            assert parts, f"{source.name}: {quote}"
            for part in parts:
                assert part in page, f"{source.name}: {part}"
    # the pattern still finds the quotes: seven in the checklist, one in the rules.
    # (The README quotes none today; one that is added is held to the same.)
    assert counted["checklist.md"] == 7 and counted["safety.md"] == 1, counted
