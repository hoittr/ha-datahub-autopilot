"""The documentation, checked without Home Assistant (standard library only).

README.md is the path from nothing to a commissioned remote. HACS also shows
it inside Home Assistant, where a relative link or picture does not resolve.
docs/*.md is the reference. These tests keep the links alive, the safety rules
in the README itself, the field status as it is, and the dockside steps of the
checklist as they were run.

Whether the quoted error texts match the code is checked where Home Assistant
is at hand: tests/ha/test_08_diagnostics_translations.py.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
README = REPO / "README.md"
DOC_PAGES = sorted((REPO / "docs").glob("*.md"))
EXAMPLES = sorted((REPO / "examples").glob("*.yaml"))
INIT = REPO / "custom_components" / "datahub_autopilot" / "__init__.py"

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


def section(text: str, heading: str) -> str:
    """From a second-level heading up to the next one."""
    start = text.index(f"\n{heading}\n") + 1
    return text[start:text.index("\n## ", start)]


def docstring() -> str:
    return INIT.read_text().split('"""')[1]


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
    pages = {page.name for page in DOC_PAGES}
    assert pages >= {"setup.md", "dashboard.md", "reference.md", "troubleshooting.md",
                     "changelog.md", "development.md"}, pages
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


# Each of these is a rule somebody at the helm relies on. It must stand in the
# README itself: not only on a docs page, behind a link.
SAFETY_RULES = (
    "This integration commands a machine that physically moves your rudder.",
    "Someone must be able to reach STANDBY on the p70 at all times.",
    "a convenience layer, not a substitute for a watch",
    "a dead remote cannot stop the pilot either",
    "turning the Steering switch OFF puts the pilot in STANDBY",
    "Keep the Steering switch away from voice assistants and bulk actions.",
    "Nudges are bounded; `set_heading` is not.",
    "a bear-away, possibly a gybe",
    "means the key was sent, not that the pilot turned.",
    "A disengage is OK only when the pilot itself has reported Standby after the command.",
    "cannot be recalled and can still be carried out, also after the Standby",
    "Old data is never shown as current.",
    "nobody is steering. Go to the helm.",
    "When the switch is unavailable, use the Standby button.",
    "dockside first, then open water, daylight, sea room",
    "is an expectation from the plugin's source and Raymarine's p70 manual, not an observation",
    "stop at the first step that does not behave as described: press STANDBY on the p70 "
    "and steer by hand",
    "keep clear of the wheel and keep each spell in Auto short",
    "If nothing happens, do not call it again: tack from the p70.",
    "remove the fuse",
    "Leave Act as the Raymarine p70 control head (WARNING: unknown consequences) unticked",
    "These checks only read: nothing is sent to the pilot during setup.",
    "one real course change, with no confirmation",
    "A pilot that loses power fires no disengaged event.",
    # first aid, read under way where the troubleshooting page may be out of reach:
    # with the link down Standby is still tried, and an error is not the end of a command
    "The Standby button and `disengage` still try to send Standby",
    "cannot be recalled: it is carried out when that recovers",
    "the request can also arrive late from Home Assistant's own side",
    "A key that Signal K had already received can still be carried out.",
    "Read the locked heading before sending anything else.",
    "that automation would hand you the helm unasked",
    "treat this backend as experimental",
    "No warranty: you are sending steering commands to a boat.",
)


def test_readme_keeps_every_safety_rule() -> None:
    readme = plain(README.read_text())
    for rule in SAFETY_RULES:
        assert plain(rule) in readme, rule
    # and the full section stands above the first install instruction and button
    text = README.read_text()
    safety = text.index('<a name="safety"></a>')
    assert safety < text.index("\n## Quick start\n")
    for install in ("my.home-assistant.io", "Custom repositories", "config/custom_components"):
        assert safety < text.index(install), install


# What the documentation may not say about a real pilot. The first five are what
# it said before the dockside steps were run; the rest claim more than was done.
OVERCLAIMS = (
    "not yet commanded a real pilot",
    "not yet confirmed on a real pilot",
    "has not been run against a real pilot yet",
    "still to be confirmed on a real pilot",
    "None expected",
    "tested at sea",
    "fully tested",
    "sea-tested",
)


def test_field_status_is_stated_as_it_is() -> None:
    """Dockside steps 1 to 6, on one boat, with v2.1.0, on 2026-12-18. Nothing under way."""
    status = section(README.read_text(), "## Field status")
    for fact in ("2026-12-18", "v2.1.0", "1 to 6", "7 to 12"):
        assert fact in status, fact
    assert "not yet tried under way" in plain(status).lower()
    said = {page.name: page.read_text() for page in (README, *DOC_PAGES, *EXAMPLES)}
    said["__init__.py docstring"] = docstring()
    assert len(said) >= 10, sorted(said)      # README, six pages, two examples, docstring
    for name, text in said.items():
        flat = plain(text).lower()
        for claim in OVERCLAIMS:
            assert claim.lower() not in flat, f"{name}: {claim}"
        # ("field-tested 2026-08" in the legacy heading is neither of these)
        for word in (r"\bproven\b", r"\bsafe\b"):
            assert not re.search(word, flat), f"{name}: {word}"


def test_dockside_steps_are_the_steps_that_were_run() -> None:
    """The field status says the dockside steps behaved "as the checklist describes".

    These are the steps as they were run on 2026-12-18, down to the word. An
    edit to them needs a new run on a real pilot, or a field status that says
    which wording was run: do not just update the hash.
    """
    text = README.read_text()
    start = text.index("**At the dock**")
    end = text.index("**Under way, with sea room, in daylight:**")
    steps = " ".join(text[start:end].split())
    assert steps.startswith("**At the dock** (in Auto the pilot moves the rudder")
    assert "6. Back in Standby, switch the pilot's power off" in steps and "7. " not in steps
    assert hashlib.sha256(steps.encode()).hexdigest() == (
        "d59b3653374bf6e75c695a8259ccea84dcaed09e651b299788df54a2e55ce0d7"
    )


def test_readme_first_aid_quotes_come_from_the_troubleshooting_page() -> None:
    """The README's short table quotes errors; the troubleshooting page is checked
    against the code, so every quote must be found there."""
    aid = " ".join(section(README.read_text(), "## If something looks wrong").split())
    quotes = re.findall(r'\*"(.+?)"\*', aid)
    assert len(quotes) >= 3, quotes
    page = " ".join((REPO / "docs" / "troubleshooting.md").read_text().split())
    for quote in quotes:
        assert quote in page, quote
