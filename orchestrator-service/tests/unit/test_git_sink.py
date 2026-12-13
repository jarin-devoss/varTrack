"""The git sink, against a bare repository on disk: one commit per environment, nothing written when nothing
changed or a file failed, the refusals that keep it where it belongs, and what it reads back."""
from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.parsers import loader
from app.pipeline import git_rules, rule_layers, stage_sync, transformer
from app.pipeline.destinations import destination_of
from app.pipeline.sinks import settings as sink_settings
from app.pipeline.sinks.git import GitSink
from app.pipeline.sinks.settings import Settings
from app.ui import ledger
from app.utils.enums.sync_mode import SyncMode
from app.utils.git import publish as publishing

SHA = "a" * 40


class Redis(dict):
    """What the sink asks of Redis: a lock, and the folder it wrote last."""

    def lock(self, *_args, **_kwargs):
        return SimpleNamespace(acquire=lambda: True, release=lambda: None)

    def set(self, key, value, **_kwargs):
        self[key] = value


def git(*args, cwd=None) -> str:
    return subprocess.run(["git", "-c", "user.name=Jane", "-c", "user.email=jane@example.com", *args], cwd=cwd,
                          check=True, capture_output=True, text=True, encoding="utf-8").stdout.strip()


class Repo:
    """A bare repository a deploy tool would read, with one commit on main."""

    def __init__(self, root: Path) -> None:
        self.bare = root / "deploy.git"
        self.url = self.bare.as_uri()
        git("init", "--quiet", "--bare", "--initial-branch=main", str(self.bare))
        self.by_hand({"README.md": "deploy\n"}, "first")

    def by_hand(self, files: dict[str, str], message: str, branch: str = "main", symlinks: dict[str, str] | None = None):
        work = self.bare.parent / f"work-{len(list(self.bare.parent.iterdir()))}"
        git("clone", "--quiet", self.url, str(work))
        if git("ls-remote", "--heads", self.url, branch):
            git("checkout", "--quiet", branch, cwd=work)
        else:
            git("checkout", "--quiet", "-b", branch, cwd=work)
        for name, text in files.items():
            (work / name).parent.mkdir(parents=True, exist_ok=True)
            (work / name).write_bytes(text.encode("utf-8"))
        git("add", "-A", cwd=work)
        for name, target in (symlinks or {}).items():
            blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=work, input=target.encode(), check=True,
                                  capture_output=True).stdout.decode().strip()
            git("update-index", "--add", "--cacheinfo", f"120000,{blob},{name}", cwd=work)
        git("commit", "--quiet", "-m", message, cwd=work)
        git("push", "--quiet", "origin", branch, cwd=work)

    def read(self, path: str, branch: str = "main") -> str | None:
        done = subprocess.run(["git", "--git-dir", str(self.bare), "show", f"{branch}:{path}"], capture_output=True)
        return done.stdout.decode("utf-8") if done.returncode == 0 else None

    def commits(self, branch: str = "main") -> int:
        return int(git("--git-dir", str(self.bare), "rev-list", "--count", branch))

    def branches(self) -> list[str]:
        return git("--git-dir", str(self.bare), "for-each-ref", "--format=%(refname:short)", "refs/heads").split()

    def message(self, branch: str = "main") -> str:
        return git("--git-dir", str(self.bare), "log", "-1", "--format=%an <%ae>%n%B", branch)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(git_rules, "SCHEMES", ("https", "file"))
    monkeypatch.setattr(publishing, "PAUSE_SECONDS", 0)
    monkeypatch.setattr(settings, "GIT_CACHE_DIR", str(tmp_path / "cache"))
    store = Redis()
    monkeypatch.setattr(ledger, "_redis", lambda: store)
    return Repo(tmp_path)


def _settings(repo, **fields):
    return Settings.of("git", "git-deploy", url=repo.url, **{"branch": "main", "base_path": "apps", "token": "t0k3n",
                                                             **fields})


def _rule(**options):
    return {"platform": "github", "datasource": "git-deploy", "repositories": ["acme/checkout"],
            "file_name": "values.yaml", "branch_map": {"main": "production", "develop": "staging"},
            "destination_template": "checkout/{env}", **options}


def _sink(repo, rule=None, **fields):
    return GitSink(settings=_settings(repo, **fields), rule_config=rule or _rule(), tenant_id="default")


def _write(sink, text="replicas: 3\n", file_path="values.yaml", env="production", secret_fields=()):
    parsed = loader.load(text, file_path)
    flat = transformer._flatten(parsed)
    return flat, sink.write(flat_data=flat, data=transformer.file_shape(parsed, flat, {}), source_text=text,
                            sync_mode=SyncMode.GIT_UPSERT_ALL, datasource="git-deploy", env=env, repo="acme/checkout",
                            branch="main", commit_sha=SHA, file_path=file_path, secret_fields=secret_fields)


def _sync(repo, text="replicas: 3\n", env="production", rule=None, **fields):
    sink = _sink(repo, rule, **fields)
    _write(sink, text, env=env)
    return sink.commit(env)


PATH = "apps/checkout/production/values.yaml"


# ── one commit ───────────────────────────────────────────────────────────────

def test_the_first_sync_commits_the_file_as_it_is_in_git_and_says_where_it_came_from(repo):
    text = "# keep me\nreplicas: 3\nenabled: false\n"
    assert _sync(repo, text)
    assert repo.read(PATH) == text
    assert repo.message().splitlines()[:2] == [
        "varTrack <vartrack@localhost>", "varTrack: github/git-deploy production from acme/checkout@aaaaaaa"]
    assert f"Vartrack-Source: acme/checkout@{SHA}" in repo.message()
    assert "Vartrack-Rule: github/git-deploy\nVartrack-Tenant: default" in repo.message()


def test_nothing_is_written_until_commit_and_nothing_at_all_when_nothing_changed(repo):
    sink = _sink(repo)
    _write(sink)
    assert repo.commits() == 1
    assert sink.commit("production") and repo.commits() == 2
    assert _sync(repo) is None and repo.commits() == 2


def test_the_files_of_one_environment_are_one_commit(repo):
    sink = _sink(repo, _rule(file_path_map={"production": "a.yaml"}, file_name=None))
    _write(sink, "a: 1\n", "a.yaml")
    _write(sink, "b: 2\n", "b.yaml")
    sink.commit("production")
    assert repo.commits() == 2
    assert repo.read("apps/checkout/production/a.yaml") and repo.read("apps/checkout/production/b.yaml")


def test_the_author_the_message_and_the_body_are_the_datasources(repo):
    _sync(repo, author_name="Deploy Bot", author_email="bot@acme.example", commit_body="[skip ci]",
          commit_message="chore({env}): {source} by {rule} for {tenant}")
    assert repo.message().splitlines()[:4] == [
        "Deploy Bot <bot@acme.example>",
        "chore(production): acme/checkout@aaaaaaa by github/git-deploy for default", "", "[skip ci]"]


def test_file_format_converts_the_file_and_names_it(repo):
    _sync(repo, rule=_rule(file_format="tfvars"))
    assert repo.read("apps/checkout/production/values.tfvars") == "replicas = 3\n"


# ── pushing ──────────────────────────────────────────────────────────────────

def test_a_push_the_branch_moved_under_is_made_again_on_the_new_tip(repo, monkeypatch):
    real, moved = publishing._commit, []

    def commit_then_someone_else_pushes(*args, **kwargs):
        made = real(*args, **kwargs)
        if not moved:
            moved.append(True)
            repo.by_hand({"other.txt": "x\n"}, "someone else")
        return made

    monkeypatch.setattr(publishing, "_commit", commit_then_someone_else_pushes)
    assert _sync(repo)
    assert repo.read(PATH) == "replicas: 3\n" and repo.read("other.txt") == "x\n"


def test_a_branch_that_keeps_moving_fails_after_five_pushes(repo, monkeypatch):
    real, tries = publishing._commit, []

    def commit_then_someone_else_pushes(*args, **kwargs):
        made = real(*args, **kwargs)
        tries.append(made)
        repo.by_hand({"other.txt": f"{len(tries)}\n"}, "someone else")
        return made

    monkeypatch.setattr(publishing, "_commit", commit_then_someone_else_pushes)
    with pytest.raises(publishing.PublishError, match="kept moving: 5 pushes"):
        _sync(repo)
    assert len(tries) == 5 and repo.read(PATH) is None


@pytest.mark.parametrize("said,why", [
    ("GH006: Protected branch update failed", "the branch is protected"),
    ("commits must have verified signatures", "requires signed commits"),
    ("The requested URL returned error: 403", "may not write"),
    ("something odd", "a hook on the server declined"),
])
def test_a_refusal_that_is_not_a_moved_branch_fails_at_once_with_its_reason(repo, monkeypatch, said, why):
    hook = repo.bare / "hooks" / "pre-receive"
    hook.write_bytes(f"#!/bin/sh\necho '{said}' >&2\nexit 1\n".encode())
    hook.chmod(0o755)
    tries = []
    real = publishing._commit
    monkeypatch.setattr(publishing, "_commit", lambda *a, **k: tries.append(1) or real(*a, **k))
    with pytest.raises(publishing.PublishError, match=why) as refused:
        _sync(repo)
    assert len(tries) == 1 and "t0k3n" not in str(refused.value)


def test_a_missing_push_branch_is_made_from_the_branch_and_then_added_to(repo):
    assert _sync(repo, push_branch="vartrack/{env}")
    assert repo.branches() == ["main", "vartrack/production"]
    assert repo.read(PATH) is None and repo.read(PATH, "vartrack/production") == "replicas: 3\n"
    _sync(repo, "replicas: 4\n", push_branch="vartrack/{env}")
    assert repo.commits("vartrack/production") == 3


def test_a_branch_that_does_not_exist_is_an_error(repo):
    with pytest.raises(publishing.PublishError, match="nope"):
        _sync(repo, branch="nope")


# ── where it may write ───────────────────────────────────────────────────────

@pytest.mark.parametrize("base,template,why", [
    ("", "", "never the repository's root"),
    ("apps", "../../etc/{env}", "must not have '..'"),
    ("apps", "/{env}", "must be a relative path"),
    ("C:/apps", "{env}", "must be a relative path"),
    (".github", "workflows/{env}", "nothing is written under .github"),
    ("apps", "{env}/.git", "nothing is written under .git"),
    ("apps", "{repo}/{env}", "may use {env} and {tenant} only"),
])
def test_a_folder_that_leaves_base_path_or_is_reserved_refuses_the_rule(repo, base, template, why):
    with pytest.raises(ValueError, match=why.replace("{", r"\{").replace("}", r"\}")):
        _sink(repo, _rule(destination_template=template), base_path=base)


@pytest.mark.parametrize("name", [".gitlab-ci.yml", ".gitattributes"])
def test_a_file_a_ci_system_or_git_reads_is_never_written(repo, name):
    sink = _sink(repo, _rule(file_name=name), base_path="apps")
    with pytest.raises(ValueError, match="nothing is written under"):
        _write(sink, "a: 1\n", name)


def test_an_environments_name_is_one_folder(repo):
    sink = _sink(repo, _rule(branch_as_env=True, branch_map=None))
    assert sink._folder("feature/x") == "apps/checkout/feature_x" and sink._folder("..") == "apps/checkout/_"


@pytest.mark.parametrize("link", ["apps/checkout", PATH])
def test_a_symbolic_link_of_the_repository_is_never_written_through(repo, link):
    repo.by_hand({"elsewhere/x": "x\n"}, "a link", symlinks={link: "../elsewhere"})
    with pytest.raises(publishing.PublishError, match="symbolic link"):
        _sync(repo)


@pytest.mark.parametrize("fields,why", [
    ({"url": "http://git.example/acme/deploy.git"}, "must be https"),
    ({"url": "ssh://git@git.example/acme/deploy.git"}, "must be https"),
    ({"url": "https://user:pw@git.example/acme/deploy.git"}, "must not hold a user name"),
    ({"commit_message": "{env} {author}"}, "and nothing else"),
    ({"commit_message": "{env.__class__}"}, "and nothing else"),
    ({"commit_message": "{env"}, "commit_message"),
    ({"branch": "a..b"}, "not a branch name"),
])
def test_settings_that_are_not_safe_refuse_the_rule(repo, fields, why):
    with pytest.raises(ValueError, match=why):
        GitSink(settings=Settings.of("git", "git-deploy", **{"url": repo.url, "branch": "main", "token": "t", **fields}),
                rule_config=_rule())


def test_plain_http_is_allowed_only_with_insecure_skip_verify(repo):
    fields = {"url": "http://git.example/acme/deploy.git", "branch": "main", "token": "t"}
    with pytest.raises(ValueError, match="must be https"):
        GitSink(settings=Settings.of("git", **fields), rule_config=_rule())
    GitSink(settings=Settings.of("git", **fields, insecure_skip_verify=True), rule_config=_rule())


def test_without_a_token_of_its_own_the_datasource_is_refused(repo):
    with pytest.raises(ValueError, match="no token"):
        GitSink(settings=Settings.of("git", url=repo.url, branch="main"), rule_config=_rule())


@pytest.mark.parametrize("repositories", [[], ["acme/*"], ["acme/checkout", "acme/payments"]])
def test_a_git_rule_names_exactly_one_repository(repo, repositories):
    with pytest.raises(ValueError, match="exactly one repository"):
        _sink(repo, _rule(repositories=repositories))


def test_environments_need_a_folder_or_a_branch_each(repo):
    with pytest.raises(ValueError, match="several environments"):
        _sink(repo, _rule(destination_template="checkout"))
    _sink(repo, _rule(destination_template="checkout"), branch="env/{env}")
    with pytest.raises(ValueError, match="several environments"):      # what is written is the push branch
        _sink(repo, _rule(destination_template="checkout"), branch="env/{env}", push_branch="review")


# ── rules against each other ─────────────────────────────────────────────────

def _bundle(*rules, url="https://git.example"):
    return {"platforms": [{"github": {"endpoint": url}}], "rules": list(rules)}


@pytest.fixture
def declared(monkeypatch):
    """config.cue with a git datasource; returns a function that sets its rules."""
    deploy = Settings.of("git", "git-deploy", url="https://git.example/acme/deploy.git", branch="main", token="t")
    monkeypatch.setattr(sink_settings, "for_rule",
                        lambda rule, datasource=None: deploy if str(datasource or "").startswith("git") else
                        Settings.of("redis"))
    return lambda *rules: monkeypatch.setattr(rule_layers, "_bundle", lambda: _bundle(*rules))


def test_a_rule_that_reads_the_repository_written_to_refuses_the_git_rule(declared):
    reader = {"platform": "github", "datasource": "redis", "repositories": ["acme/*"], "branch_map": {"main": "p"}}
    declared(reader, _rule())
    assert "rule github/redis reads" in rule_layers.refusal(_rule())


def test_a_rule_that_reads_another_branch_of_it_does_not(declared):
    reader = {"platform": "github", "datasource": "redis", "repositories": ["acme/deploy"], "branch_map": {"next": "p"}}
    declared(reader, _rule())
    assert rule_layers.refusal(_rule()) == ""


def test_two_rules_that_write_one_folder_are_refused_naming_each_other(declared):
    other = _rule(datasource="git-other", repositories=["acme/payments"], branch_map={"main": "production"},
                  destination_template="checkout/production")
    declared(_rule(), other)
    assert "rules github/git-deploy and github/git-other write the same folder" in rule_layers.refusal(_rule())
    assert "rules github/git-other and github/git-deploy write the same folder" in rule_layers.refusal(other)


def test_two_rules_with_folders_of_their_own_are_loaded(declared):
    other = _rule(datasource="git-other", repositories=["acme/payments"], destination_template="payments/{env}")
    declared(_rule(), other)
    assert rule_layers.refusal(_rule()) == "" and rule_layers.refusal(other) == ""


def test_the_destination_a_tenant_is_allowed_names_the_repository_branch_and_folder(repo):
    assert destination_of("git-deploy", _rule(), "default", "production", _settings(repo)) == (
        f"{repo.url}@main:{PATH.rsplit('/', 1)[0]}")


# ── secrets ──────────────────────────────────────────────────────────────────

def test_a_secret_field_of_the_schema_that_the_file_does_not_hold_refuses_nothing(repo):
    sink = _sink(repo)
    _, result = _write(sink, "replicas: 3\n", secret_fields=frozenset({"db.password"}))
    assert result["written"] == 1 and sink.commit("production")


def test_a_file_with_a_secret_is_refused_naming_the_field(repo):
    sink = _sink(repo)
    with pytest.raises(ValueError, match="db.password.*does not commit a secret"):
        _write(sink, "db:\n  password: s3cret\n", secret_fields=frozenset({"db.password"}))
    assert sink.commit("production") is None and repo.commits() == 1


# ── drift, prune, and edits by people ────────────────────────────────────────

def test_what_was_committed_reads_back_without_drift_and_a_hand_edit_names_its_author(repo):
    sink = _sink(repo)
    flat, _ = _write(sink, "replicas: 3\nenabled: false\n")
    sink.commit("production")
    assert sink.read_values(list(flat), "git-deploy", "production") == flat
    assert sink.drift_note("production") == ""

    repo.by_hand({PATH: "replicas: 9\nenabled: false\n"}, "scale by hand")
    assert sink.read_values(list(flat), "git-deploy", "production")["replicas"] == "9"
    assert sink.drift_note("production").startswith("last changed by Jane in ")


def test_files_a_person_keeps_in_the_folder_are_not_read(repo):
    repo.by_hand({"apps/checkout/production/application.yaml": "replicas: 99\nkind: Application\n"}, "by hand")
    sink = _sink(repo)
    _write(sink)
    sink.commit("production")
    assert sink.read_values(["replicas", "kind"], "git-deploy", "production") == {"replicas": "3"}


def test_prune_deletes_what_varTrack_wrote_and_nothing_a_person_changed(repo):
    old = _rule(file_name="old.yaml")
    sink = _sink(repo, old)
    _write(sink, "x: 1\n", "old.yaml")
    sink.commit("production")

    now = _sink(repo)             # the rule reads values.yaml now
    assert now.read_values(["x"], "git-deploy", "production") == {"x": "1"}
    assert now.delete_file_data("git-deploy", "production", "old.yaml") == 1
    _write(now)
    now.commit("production")
    assert repo.read("apps/checkout/production/old.yaml") is None and repo.read(PATH)

    assert now.delete_file_data("git-deploy", "production", "never-written.yaml") == 0
    repo.by_hand({PATH: "replicas: 1\n"}, "by hand")
    with pytest.raises(ValueError, match="changed by Jane"):
        now.delete_file_data("git-deploy", "production", "values.yaml")


def test_a_changed_destination_template_leaves_the_old_folder_and_says_so(repo):
    _sync(repo)
    sink = _sink(repo, _rule(destination_template="shop/{env}"))
    _write(sink)
    sink.commit("production")
    assert repo.read(PATH) and repo.read("apps/shop/production/values.yaml")
    assert sink.notes["production"].startswith("the files under apps/checkout/production are left in place")


# ── in a sync ────────────────────────────────────────────────────────────────

def _run(repo, monkeypatch, files, errors=()):
    from app.pipeline import sinks
    from app.pipeline.models import ETLFile, ETLResult

    rule = _rule(sync_mode="GIT_UPSERT_ALL")
    monkeypatch.setattr(sinks, "create_sink", lambda **_: _sink(repo, rule))
    monkeypatch.setattr(sink_settings, "for_rule", lambda *_a, **_k: _settings(repo))
    etl_files = []
    for path, env, text, secrets in files:
        parsed = loader.load(text, path)
        flat = transformer._flatten(parsed)
        etl_files.append(ETLFile(file_path=path, env=env, flat_data=flat, source_text=text, root_key="",
                                 data=transformer.file_shape(parsed, flat, {}), secret_fields=frozenset(secrets)))
    ctx = SimpleNamespace(rule_config=rule, repo_url="acme/checkout", branch="main", commit_sha=SHA, trigger="")
    return stage_sync.run_stage_sync(ctx, ETLResult(files=etl_files, errors=list(errors)), "git-deploy", "default", 1)


def test_a_sync_of_two_environments_is_two_commits(repo, monkeypatch):
    results = _run(repo, monkeypatch, [("values.yaml", "production", "a: 1\n", ()),
                                       ("values.yaml", "staging", "a: 2\n", ())])
    assert [(r.status, r.written) for r in results] == [("ok", 1), ("ok", 1)] and repo.commits() == 3


def test_a_sync_that_changes_nothing_says_so(repo, monkeypatch):
    files = [("values.yaml", "production", "a: 1\n", ())]
    _run(repo, monkeypatch, files)
    result, = _run(repo, monkeypatch, files)
    assert (result.status, result.written, result.unchanged) == ("ok", 0, 1) and repo.commits() == 2


def test_a_file_that_fails_pushes_nothing(repo, monkeypatch):
    results = _run(repo, monkeypatch, [("values.yaml", "production", "a: 1\n", ()),
                                       ("values.yaml", "staging", "a: 2\n", ("a",))])
    assert [r.status for r in results] == ["rolled_back", "error"] and repo.commits() == 1
    assert results[0].error.startswith("not committed: values.yaml failed")


def test_a_file_that_failed_before_the_sync_pushes_nothing(repo, monkeypatch):
    results = _run(repo, monkeypatch, [("values.yaml", "production", "a: 1\n", ())], errors=["broken.yaml"])
    assert results[0].status == "rolled_back" and repo.commits() == 1


def test_a_commit_that_fails_marks_every_file_of_the_sync(repo, monkeypatch):
    hook = repo.bare / "hooks" / "pre-receive"
    hook.write_bytes(b"#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    results = _run(repo, monkeypatch, [("values.yaml", "production", "a: 1\n", ()),
                                       ("values.yaml", "staging", "a: 2\n", ())])
    assert [r.status for r in results] == ["error", "rolled_back"]
    assert "a hook on the server declined" in results[0].error
