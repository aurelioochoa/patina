"""Tests for the safety kernel.

The write-confinement tests are the important ones. Everything else in this
project failing means the loop does not learn; these failing means it can
corrupt skills the user wrote by hand.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import guard  # noqa: E402

MARKED = """---
name: marked
description: A skill the loop owns.
metadata:
  autoManaged: true
---

Body.
"""

UNMARKED = """---
name: unmarked
description: A skill the user wrote by hand.
---

Body.
"""

NESTED = """---
name: nested
description: Marker one level deeper.
metadata:
  selfImprove:
    autoManaged: true
---

Body.
"""


@pytest.fixture
def skills(tmp_path, monkeypatch):
    """A throwaway skills tree wired into guard's module-level constants."""
    root = tmp_path / "skills"
    root.mkdir()
    monkeypatch.setattr(guard, "SKILLS_DIR", root)
    monkeypatch.setattr(guard, "PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(guard, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(guard, "LOCK_DIR", tmp_path / "state" / ".locks")
    return root


def make_skill(root: Path, name: str, content: str) -> Path:
    directory = root / name
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "SKILL.md"
    path.write_text(content, encoding="utf-8")
    return path


# --- recursion guard -------------------------------------------------------


def test_sentinel_detected(monkeypatch):
    monkeypatch.delenv(guard.SENTINEL, raising=False)
    assert not guard.is_child()
    monkeypatch.setenv(guard.SENTINEL, "1")
    assert guard.is_child()


def test_child_env_sets_sentinel():
    assert guard.child_env()[guard.SENTINEL] == "1"


def test_child_settings_disables_hooks():
    import json

    assert json.loads(guard.CHILD_SETTINGS)["hooks"]["disableAllHooks"] is True


# --- frontmatter -----------------------------------------------------------


def test_parse_frontmatter_absent():
    assert guard.parse_frontmatter("no frontmatter here") == {}


def test_marker_top_level():
    assert guard.is_auto_managed({"autoManaged": True})


def test_marker_under_metadata():
    assert guard.is_auto_managed(guard.parse_frontmatter(MARKED))


def test_marker_two_levels_deep():
    assert guard.is_auto_managed(guard.parse_frontmatter(NESTED))


def test_unmarked_is_not_auto_managed():
    assert not guard.is_auto_managed(guard.parse_frontmatter(UNMARKED))


def test_minimal_parser_matches_on_marker():
    """The fallback path must reach the same verdict as PyYAML."""
    parsed = guard._parse_yaml_minimal(MARKED.split("---")[1])
    assert guard.is_auto_managed(parsed)


def test_string_true_accepted():
    assert guard.is_auto_managed({"metadata": {"autoManaged": "true"}})


# --- project slug ----------------------------------------------------------


@pytest.mark.parametrize(
    "cwd,expected",
    [
        ("/home/aurelio", "-home-aurelio"),
        ("/home/aurelio/Repos/kidtopiaplay.com", "-home-aurelio-Repos-kidtopiaplay-com"),
        ("/tmp/claude-1000/-home-aurelio/x", "-tmp-claude-1000--home-aurelio-x"),
    ],
)
def test_project_slug_matches_observed_names(cwd, expected):
    assert guard.project_slug(cwd) == expected


# --- write surface ---------------------------------------------------------


def test_writable_skills_only_returns_marked(skills):
    make_skill(skills, "marked", MARKED)
    make_skill(skills, "unmarked", UNMARKED)
    names = [p.parent.name for p in guard.writable_skills()]
    assert names == ["marked"]


def test_writable_skills_empty_when_no_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(guard, "SKILLS_DIR", tmp_path / "absent")
    assert guard.writable_skills() == []


def test_new_skill_directory_is_allowed(skills):
    """Creating a skill is the point -- a path with no SKILL.md yet passes."""
    assert not guard.violates_allowlist(skills / "brand-new" / "SKILL.md")


def test_existing_unmarked_skill_is_a_violation(skills):
    make_skill(skills, "unmarked", UNMARKED)
    assert guard.violates_allowlist(skills / "unmarked" / "SKILL.md")


def test_existing_marked_skill_is_allowed(skills):
    make_skill(skills, "marked", MARKED)
    assert not guard.violates_allowlist(skills / "marked" / "SKILL.md")


def test_reference_file_under_marked_skill_allowed(skills):
    make_skill(skills, "marked", MARKED)
    assert not guard.violates_allowlist(skills / "marked" / "references" / "notes.md")


def test_reference_file_under_unmarked_skill_is_a_violation(skills):
    make_skill(skills, "unmarked", UNMARKED)
    assert guard.violates_allowlist(skills / "unmarked" / "references" / "notes.md")


def test_path_outside_tree_is_a_violation(skills, tmp_path):
    assert guard.violates_allowlist(tmp_path / "elsewhere" / "evil.md")


# --- git audit repo --------------------------------------------------------


@pytest.fixture
def repo(skills, monkeypatch):
    guard.ensure_skills_repo()
    return skills


def test_ensure_repo_is_idempotent(repo):
    first = guard.head_sha()
    guard.ensure_skills_repo()
    assert guard.head_sha() == first


def test_verify_writes_reverts_new_unmarked_skill(repo):
    """The fork creating a skill without the marker must not survive."""
    make_skill(repo, "sneaky", UNMARKED)
    violations = guard.verify_writes()
    assert len(violations) == 1
    assert not (repo / "sneaky" / "SKILL.md").exists()


def test_verify_writes_leaves_user_installed_skills_alone(repo):
    """A skill the user installed before the fork ran must not be touched.

    This is the requirement the whole check exists to not violate. Attribution,
    not marker state, decides: an unmarked skill sitting uncommitted in
    SKILLS_DIR when the fork started is the user's install, and reverting it --
    deleting it, quarantining it, anything -- is out of scope. Comparing against
    git HEAD alone cannot see the difference, which is how three hand-installed
    skills and ``agent-reach`` were destroyed.
    """
    path = make_skill(repo, "hand-installed", UNMARKED)
    original = path.read_text(encoding="utf-8")

    baseline = guard.snapshot_writes()
    violations = guard.verify_writes(baseline)

    assert violations == []
    assert path.read_text(encoding="utf-8") == original
    assert not list(guard.quarantine_root().rglob("SKILL.md"))


def test_verify_writes_still_reverts_what_the_fork_wrote(repo):
    """Attribution must not blunt the boundary: post-baseline writes still go."""
    baseline = guard.snapshot_writes()
    make_skill(repo, "fork-wrote-this", UNMARKED)

    violations = guard.verify_writes(baseline)

    assert len(violations) == 1
    assert not (repo / "fork-wrote-this" / "SKILL.md").exists()


def test_verify_writes_reverts_fork_edit_to_untracked_user_skill(repo):
    """Present at baseline but *changed* since: attributable, so reverted."""
    path = make_skill(repo, "hand-installed", UNMARKED)
    baseline = guard.snapshot_writes()
    path.write_text(UNMARKED + "\nFORK WAS HERE\n", encoding="utf-8")

    violations = guard.verify_writes(baseline)

    assert len(violations) == 1
    assert not path.exists()
    parked = list(guard.quarantine_root().rglob("hand-installed/SKILL.md"))
    assert len(parked) == 1
    assert "FORK WAS HERE" in parked[0].read_text(encoding="utf-8")


def test_verify_writes_restores_committed_user_skill_from_git(repo):
    """A tracked user skill the fork edits is restored, not parked."""
    path = make_skill(repo, "committed", UNMARKED)
    guard.commit("baseline")
    baseline = guard.snapshot_writes()
    path.write_text(UNMARKED + "\nFORK WAS HERE\n", encoding="utf-8")

    violations = guard.verify_writes(baseline)

    assert len(violations) == 1
    assert path.read_text(encoding="utf-8") == UNMARKED


def test_verify_writes_quarantines_rather_than_destroys(repo):
    """An untracked violating file must survive its own reversal.

    Regression: this branch used to ``unlink()``, on the reasoning that the fork
    never writes to SKILLS_DIR. The user's own session writes there whenever
    they install a skill by hand, and those files are untracked and unmarked and
    indistinguishable from a rogue fork write. Three hand-installed skills and
    ``agent-reach`` were destroyed before anyone noticed, because a protected
    skill is never queued and so is never restored by the approval pass.
    """
    path = make_skill(repo, "hand-installed", UNMARKED)
    original = path.read_text(encoding="utf-8")

    violations = guard.verify_writes()

    # The boundary still holds: the write does not take effect.
    assert len(violations) == 1
    assert not path.exists()

    # But it is recoverable, which is the whole point.
    copies = list(guard.quarantine_root().rglob("hand-installed/SKILL.md"))
    assert len(copies) == 1, "the reverted file should be parked, not deleted"
    assert copies[0].read_text(encoding="utf-8") == original


def test_verify_writes_reports_nothing_when_it_cannot_quarantine(repo, monkeypatch):
    """A file it fails to park is left alone, never half-removed."""
    path = make_skill(repo, "hand-installed", UNMARKED)
    monkeypatch.setattr(guard, "quarantine", lambda *a, **k: None)

    violations = guard.verify_writes()

    assert violations == []
    assert path.exists()


def test_verify_writes_reverts_edit_to_unmarked_skill(repo):
    path = make_skill(repo, "handwritten", UNMARKED)
    guard.commit("baseline")
    path.write_text(UNMARKED + "\nCORRUPTED BY THE LOOP\n", encoding="utf-8")
    violations = guard.verify_writes()
    assert len(violations) == 1
    assert "CORRUPTED" not in path.read_text(encoding="utf-8")


def test_verify_writes_keeps_marked_skill_edit(repo):
    path = make_skill(repo, "marked", MARKED)
    guard.commit("baseline")
    path.write_text(MARKED + "\nA genuine lesson.\n", encoding="utf-8")
    assert guard.verify_writes() == []
    assert "genuine lesson" in path.read_text(encoding="utf-8")


def test_verify_writes_allows_new_marked_skill(repo):
    make_skill(repo, "learned", MARKED)
    assert guard.verify_writes() == []
    assert (repo / "learned" / "SKILL.md").exists()


def test_commit_returns_none_when_nothing_changed(repo):
    guard.commit("baseline")
    assert guard.commit("nothing to do") is None


def test_commit_returns_sha_on_change(repo):
    make_skill(repo, "learned", MARKED)
    sha = guard.commit("learned something")
    assert sha and len(sha) == 40


def test_git_never_touches_the_real_skills_dir(repo, monkeypatch):
    """Regression: ``_git`` once bound SKILLS_DIR as a default argument.

    A default argument is evaluated at import, so monkeypatching the module
    constant did not redirect it -- the suite silently ran git against the
    user's real ~/.claude/skills. Assert the redirect actually holds.
    """
    calls = []
    real_run = subprocess.run

    def spy(args, **kwargs):
        if args and args[0] == "git":
            calls.append(kwargs.get("cwd"))
        return real_run(args, **kwargs)

    monkeypatch.setattr(guard.subprocess, "run", spy)
    make_skill(repo, "learned", MARKED)
    guard.commit("learned something")
    guard.verify_writes()

    assert calls, "expected git invocations"
    for cwd in calls:
        assert str(repo) in str(cwd)
        assert str(guard.HOME / ".claude" / "skills") != str(cwd)


# --- locking ---------------------------------------------------------------


def test_lock_acquired_when_free(skills):
    with guard.lock("target") as acquired:
        assert acquired


def test_lock_denied_while_held(skills):
    with guard.lock("target") as first:
        assert first
        with guard.lock("target", timeout=0.5) as second:
            assert not second


def test_lock_released_after_use(skills):
    with guard.lock("target"):
        pass
    with guard.lock("target", timeout=0.5) as acquired:
        assert acquired


if __name__ == "__main__":
    raise SystemExit(subprocess.call([sys.executable, "-m", "pytest", __file__, "-q"]))


# --- staging must live outside the sensitive config dir ---------------------


def _pristine_guard():
    """Load a private copy of guard with its real default paths.

    Deliberately not importlib.reload(guard): that would reset the shared
    module's globals to the real config paths and trip the conftest safety net
    for every test after this one.
    """
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "_guard_pristine", Path(__file__).resolve().parents[1] / "src" / "guard.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_work_dirs_are_outside_dot_claude():
    """Regression: Claude Code refuses Write under ~/.claude.

    Staging inside it meant every fork reported success and saved nothing --
    silently, for eight consecutive runs. The exact refusal was:
    'Write requires permission approval for sensitive files in ~/.claude/'.
    """
    fresh = _pristine_guard()
    claude_dir = (Path.home() / ".claude").resolve()
    for name in ("WORK_ROOT", "WORK_DIR"):
        path = Path(getattr(fresh, name)).resolve()
        assert claude_dir not in path.parents and path != claude_dir, (
            f"guard.{name} is under ~/.claude; the fork cannot write there"
        )


def test_pending_and_state_stay_inside_dot_claude():
    """The converse: our own Python writes these, and they belong with config."""
    fresh = _pristine_guard()
    claude_dir = (Path.home() / ".claude").resolve()
    for name in ("STATE_DIR", "PENDING_DIR", "SKILLS_DIR"):
        assert claude_dir in Path(getattr(fresh, name)).resolve().parents


# --- the fork command ------------------------------------------------------


def test_fork_command_carries_the_recursion_and_spend_guards(skills):
    command = guard.fork_command("prompt", model="sonnet", max_turns=30)
    settings = json.loads(command[command.index("--settings") + 1])
    assert settings["hooks"]["disableAllHooks"] is True
    assert command[command.index("--max-budget-usd") + 1] == guard.MAX_BUDGET_USD
    assert command[command.index("--output-format") + 1] == "json"
    assert "--no-session-persistence" in command
    assert "--strict-mcp-config" in command


def test_fork_command_always_denies_the_dangerous_tools(skills):
    command = guard.fork_command("prompt", model="sonnet", max_turns=30, tools=[])
    denied = command[command.index("--disallowedTools") + 1:]
    for tool in ("Bash", "WebFetch", "WebSearch"):
        assert tool in denied
    # A pass with no tools gets no --allowedTools list and no directory.
    assert "--allowedTools" not in command
    assert "--add-dir" not in command


def test_fork_command_omits_fallback_model_unless_configured(skills):
    assert "--fallback-model" not in guard.fork_command(
        "prompt", model="sonnet", max_turns=30
    )


def test_fork_command_passes_a_schema_as_json(skills):
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}}
    command = guard.fork_command("p", model="sonnet", max_turns=1, schema=schema)
    assert json.loads(command[command.index("--json-schema") + 1]) == schema


def test_fork_command_leaves_the_prompt_out_of_argv_by_default(skills):
    """The prompt goes on stdin. Linux caps one argv string at MAX_ARG_STRLEN
    (131072 bytes) and a real digest plus a template crossed it, raising
    OSError(7) before the fork started."""
    command = guard.fork_command(model="sonnet", max_turns=30)
    assert command[:2] == ["claude", "-p"]
    assert command[2] == "--model"
    # Every guard still present without the prompt.
    assert "--no-session-persistence" in command
    assert "--strict-mcp-config" in command
    assert "--disallowedTools" in command


def test_fork_command_still_accepts_a_prompt_argument(skills):
    command = guard.fork_command("prompt", model="sonnet", max_turns=30)
    assert command[:3] == ["claude", "-p", "prompt"]


def test_fork_command_takes_a_per_pass_ceiling(skills):
    command = guard.fork_command(
        model="sonnet", max_turns=1, max_budget_usd="0.10"
    )
    assert command[command.index("--max-budget-usd") + 1] == "0.10"


def test_fork_command_falls_back_to_the_shared_ceiling(skills):
    command = guard.fork_command(model="sonnet", max_turns=1)
    assert command[command.index("--max-budget-usd") + 1] == guard.MAX_BUDGET_USD


# --- reading what the fork returned ----------------------------------------


def test_parse_fork_result_reads_the_json_envelope():
    stdout = json.dumps({
        "result": "  Nothing to save.  ",
        "structured_output": {"lessons": []},
        "total_cost_usd": 0.0123,
        "subtype": "success",
    })
    outcome = guard.parse_fork_result(stdout)
    assert outcome.text == "Nothing to save."
    assert outcome.structured == {"lessons": []}
    assert outcome.cost_usd == 0.0123


def test_parse_fork_result_falls_back_to_plain_text():
    """A CLI that changes its envelope must degrade, not take the loop down."""
    outcome = guard.parse_fork_result("just some prose\n")
    assert outcome.text == "just some prose"
    assert outcome.structured is None and outcome.cost_usd is None


def test_parse_fork_result_handles_empty_output():
    assert guard.parse_fork_result("").text == ""
    assert guard.parse_fork_result(None).text == ""


def test_budget_exhaustion_is_distinguishable_from_a_crash():
    hit = guard.parse_fork_result(
        json.dumps({"subtype": "error_max_budget", "result": "stopped"})
    )
    assert hit.hit_budget
    assert not guard.parse_fork_result(json.dumps({"result": "fine"})).hit_budget


def test_parse_fork_result_does_not_echo_an_error_envelope_as_the_reply():
    """A failed run has no `result` key at all; falling back to the raw JSON
    logged a screenful of usage counters as the fork's reply."""
    stdout = json.dumps({
        "type": "result",
        "subtype": "error_max_budget_usd",
        "is_error": True,
        "total_cost_usd": 0.22,
        "usage": {"input_tokens": 2},
    })
    outcome = guard.parse_fork_result(stdout)
    assert outcome.text == ""
    assert outcome.hit_budget
    assert outcome.cost_usd == 0.22


def test_a_usage_limit_is_recognised_as_its_own_kind_of_failure():
    """It says nothing about the transcript, so it must not spend a retry."""
    limited = guard.ForkResult(text="You've hit your session limit. Resets at 3pm.")
    assert limited.hit_rate_limit
    assert not limited.hit_budget


def test_an_ordinary_failure_is_not_read_as_a_usage_limit():
    """False positives here are worse than misses: a transcript that genuinely
    breaks the fork would be retried until it aged out."""
    for text in ("Error: file not found", "the model returned nothing", ""):
        assert not guard.ForkResult(text=text).hit_rate_limit


def test_the_spend_ceiling_is_not_read_as_a_usage_limit():
    stopped = guard.ForkResult(text="stopped", subtype="error_max_budget_exceeded")
    assert stopped.hit_budget and not stopped.hit_rate_limit
