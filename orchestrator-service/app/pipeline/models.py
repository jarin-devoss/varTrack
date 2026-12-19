from __future__ import annotations
from dataclasses import dataclass, field
from typing import Any, Literal

@dataclass
class PayloadContext:
    """Output of Stage 1 — everything extracted from the raw webhook."""
    platform:       str
    repo_url:       str
    ref:            str
    branch:         str
    commit_sha:     str
    tag:            str | None
    pr_number:      str | None
    rule_config:    dict
    parsed_payload: dict   # the raw parsed JSON — needed by file_collector strategy 3
    # This run is a dry run: whatever started it (the UI's Dry run, `vt sync --dry-run`, the dry-run webhook) said
    # so. A rule has no say in it. @secret values are fetched and masked in the report; nothing is written.
    dry_run:        bool = False
    # What started the sync (ledger.TRIGGER_HEADER: webhook, git_poll, self_heal, ui, cli).
    trigger:        str = ""
    # The commit the push named, when a newer one of its branch is applied instead (pipeline/newest_commit.py);
    # commit_sha is then the applied one. "" when the pushed commit is the one applied.
    pushed_sha:     str = ""

@dataclass
class ETLFile:
    """One transformed file produced by Stage 2."""
    file_path:     str
    env:           str
    flat_data:     dict[str, str]
    root_key:      str
    # ok      checked against a schema, and passed
    # warn    checked, failed, and the rule is not strict_validation: the file is synced anyway
    # failed  checked, failed, strict_validation (the file is not synced; it is reported as an error)
    # none    no schema checked it (none found, "none" mapped, or the cue program is not installed)
    validation:    Literal["ok", "warn", "failed", "none"] = "ok"
    error:         str = ""
    # Which schema checked it: its path in the tenant's schema repository (or "none"), where the choice came
    # from (schema_map[N], file, name, default, none), and a note when the file's own $schema was overridden or ignored.
    schema:        str = "none"
    schema_source: str = "none"
    schema_note:   str = ""
    # Fields annotated @logger() in the CUE schema — change-log is emitted for
    # these keys on every write.  Empty frozenset when no schema or no @logger.
    logger_fields: frozenset[str] = field(default_factory=frozenset)
    # Fields annotated @secret() — used by change_logger to mask values in logs.
    secret_fields: frozenset[str] = field(default_factory=frozenset)
    # The file in the shape it parsed to — a tree for JSON, YAML, TOML …, flat
    # keys for .env / .properties — with flat_data's renames and secrets. For
    # sinks that store the file as one document (update_strategy DOCUMENT, FILE).
    data:          Any = None
    # The file as it is in Git, for a sink that stores the file in its own format: it writes this back as it is when
    # nothing changed the file (no environment slice, root_key, secret or rename), and renders `data` otherwise.
    source_text:   str = ""

@dataclass
class ETLResult:
    """Output of Stage 2 — all transformed files."""
    files:   list[ETLFile] = field(default_factory=list)
    skipped: list[str]     = field(default_factory=list)  # empty / parse-fail / no match
    # Distinguishes "legitimately skipped" (empty file, root_key not found,
    # validation failed) from "errored" (unexpected exception during parse/transform).
    # A non-empty errors list signals the task layer to fail or alert.
    errors:  list[str]     = field(default_factory=list)  # unexpected exceptions
    # Why each file in `errors` could not be processed: the exception, in words. An error
    # with no reason is a failure nobody can act on.
    error_reasons: dict[str, str] = field(default_factory=dict)
    # Files no environment of the rule takes (a push to a branch it does not map, a file its file_path_map does not
    # list): skipped, never written to an environment nobody named. {file: why}.
    unfed: dict[str, str] = field(default_factory=dict)
    # The commit of the tenant's schema repository these files were validated against ("" when the
    # tenant has none): a task reports it, so a sync that ran on old schemas shows which ones.
    schema_commit: str = ""

    def failure(self, file_path: str) -> str:
        return self.error_reasons.get(file_path) or "could not be processed"

@dataclass
class SyncResult:
    """One file's sync outcome from Stage 3."""
    file_path: str
    env:       str
    # partial      written, and left written: a later file of the sync failed and this sink cannot take
    #              the write back (the error says so); the next sync or self-heal writes the desired state
    # rolled_back  written, then restored because a later file of the sync failed
    status:    Literal["ok", "empty", "validation_failed", "error", "skipped", "aborted", "partial", "rolled_back"]
    sync_mode: str = ""
    written:   int = 0
    # Keys a smart repair found already as Git has them and did not write.
    unchanged: int = 0
    # Said when the write ran as GIT_UPSERT_ALL because the store could not be read (sync_mode says so too).
    sync_note: str = ""
    # Said when the file was not written because its environment waits for another (rule.after): what the other lacks.
    waiting:   str = ""
    # What the sink says the UI's event list should hold of this file: [{"reason": "DatabaseAdopted", "message": ...}].
    events:    list[dict[str, str]] = field(default_factory=list)
    pruned:    int = 0
    error:     str = ""
    # The error is one trying again can get past: the sink could not be reached (push_attempts).
    transient: bool = False
    root_key:  str = ""
    # What checked the file (ETLFile.validation, schema, schema_source, schema_note), so a task's result says which
    # schema, at the task's schema_commit, checked each file, or that none did.
    validation:    str = ""
    schema:        str = ""
    schema_source: str = ""
    schema_note:   str = ""
    # Documents the sink removed because the datasource's update_strategy
    # changed since this file was last written (the strategy now in use is
    # replaced_by), so a change of shape is never silent.
    replaced:    int = 0
    replaced_by: str = ""
    # Where this file's keys went (stage_sync.key_space_id): recorded with the
    # target so a later prune of another target can tell whose keys these are.
    # Empty when the sink does not delete single keys.
    key_space:   str = ""
    # Prune's finding for the environment, on its last file: the other targets
    # that hold keys in the same key space (None: prune did not run).
    shared_with: list[str] | None = None
    # Prune runs once per environment, after all its files are written: its
    # outcome is on the last file of the environment.
    #   prune_pending      keys it could not delete (the next sync retries
    #                      them); None when prune did not run
    #   prune_skipped      stale keys left alone because something changed them
    #                      outside varTrack
    #   prune_error        why the delete failed; the writes stand
    prune_pending:      list[str] | None = None
    prune_skipped:      list[str] = field(default_factory=list)
    prune_error:        str = ""
    # Files the rule no longer reads for this environment, let go by this (complete) sync, on its last file.
    # Each: {"entry": the ledger's key, "file", "keys": every key it wrote, "left": those still in the sink,
    # "pruned": those deleted, "document": its document was deleted}. None when none was let go.
    let_go:             list[dict] | None = None
