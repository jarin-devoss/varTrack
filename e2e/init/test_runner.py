#!/usr/bin/env python3
"""
VarTrack E2E Test Runner
========================
Runs 31 test suites across 11 sink configurations (MongoDB document,
MongoDB file, ZooKeeper slash, Redis hash, Redis string, Linux server,
S3/MinIO) plus CUE schema validation, HashiCorp Vault secret injection,
dual-datasource @secret suites, self-heal drift correction, forged and unsigned
calls refused, dry-run verification, branch_map, structured prune, task status
polling, schema_map, a file that holds the settings of every environment, a rule that stops reading a file, and a
file that keeps its format or takes another (every format, on S3 and over SSH), and sync limits and the order commits are
written in (one sync at a time on a limited datasource, and an older commit never over a newer one), and database
schemas synced from Git (Postgres, MySQL and MongoDB: what runs once, what is refused, what is healed).

Every suite waits for the task it started (GET /v1/tasks/{id}), never for the clock, and asserts what the
task itself reports: its state, the files it synced, and the commit of the tenant's schema repository it
validated against. A suite that cannot pass is a bug to fix, not to retry: the run exits 1 when any suite
fails, and CI reads benchmark.json (31 suites, 0 failed, 0 skipped).

Outputs a benchmark JSON report to /results/benchmark.json.

Usage:
    python3 test_runner.py [--settings-dir /e2e/schemas/settings]
                           [--results-dir /results]
                           [--orchestrator http://orchestrator-api:8000]
                           [--gitea http://gitea:3000]
"""

import argparse
import base64
import json
import os
import re
import sys
import threading
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import requests

# ── optional sink clients ─────────────────────────────────────────────────────
try:
    from pymongo import MongoClient
    HAS_MONGO = True
except ImportError:
    HAS_MONGO = False

try:
    import redis as redis_lib
    HAS_REDIS = True
except ImportError:
    HAS_REDIS = False

try:
    from kazoo.client import KazooClient
    HAS_ZK = True
except ImportError:
    HAS_ZK = False

try:
    import boto3
    from botocore.config import Config as BotoConfig
    HAS_BOTO = True
except ImportError:
    HAS_BOTO = False

try:
    import paramiko
    HAS_SSH = True
except ImportError:
    HAS_SSH = False

try:
    import psycopg
    import pymysql
    HAS_SQL = True
except ImportError:
    HAS_SQL = False

# ── constants ─────────────────────────────────────────────────────────────────
GITEA_ORG = "vartrack-demo"
DEMO_TENANT = "demo"          # the tenant config.cue declares: the demo's repositories are its own
CONFIG_REPO = "demo-configs"
SCHEMA_REPO = "schemas"
CONFIG_FILE = "app-settings.yaml"
CONFIG_LOCAL = "/e2e/configs/app-settings.yaml"
# The ceiling on how long a suite waits for a task it started. A task finishes in well under a second;
# this only turns a hung one into a failed run. E2E_TIMEOUT (seconds) overrides it.
E2E_TIMEOUT = max(1, min(int(os.environ.get("E2E_TIMEOUT", "60")), 300))


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

class colour:
    RED    = "\033[0;31m"
    GREEN  = "\033[0;32m"
    YELLOW = "\033[1;33m"
    BLUE   = "\033[0;34m"
    CYAN   = "\033[0;36m"
    BOLD   = "\033[1m"
    NC     = "\033[0m"

def log(msg: str) -> None:
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"{colour.BLUE}[{ts}]{colour.NC} {msg}")

def ok(msg: str) -> None:
    print(f"{colour.GREEN}  ✓{colour.NC} {msg}")

def _exc_type(exc: BaseException) -> str:
    """Return only the exception class name — never the message (which may contain secrets)."""
    return type(exc).__name__

_REDACT_URL_CREDS = re.compile(r'(://[^:@/\s]+:)[^@/\s]+(@)', re.IGNORECASE)
_REDACT_KV = re.compile(r'((?:password|secret|token|key|passwd)\s*[=:]\s*)\S+', re.IGNORECASE)

def _redact(text: object) -> str:
    """Strip credential-like patterns from a string before printing: URL passwords, key=value secrets,
    every bearer grant and the demo's own INTERNAL_AUTH_SECRET."""
    import grant
    text = str(text)
    text = _REDACT_URL_CREDS.sub(r'\1***\2', text)
    text = _REDACT_KV.sub(r'\1***', text)
    return grant.redact(text)

def hand_back(folder: Path) -> None:
    """Give everything the runner wrote under *folder* to the folder's own owner. The runner is root in its container, and a folder
    bind-mounted from a Linux host would otherwise be left holding files only root can remove (Docker Desktop hides this). Whoever owns
    the mounted folder, the person who started the stack, owns what is in it; nothing to set up, and nothing to do when it is already so."""
    try:
        owner = folder.stat()
        for path in [folder, *folder.rglob("*")]:
            if path.lstat().st_uid != owner.st_uid or path.lstat().st_gid != owner.st_gid:
                os.chown(path, owner.st_uid, owner.st_gid, follow_symlinks=False)
    except (OSError, AttributeError) as exc:      # AttributeError: os.chown does not exist where this is not a container on Linux
        warn(f"could not hand {folder} back to its owner: {_exc_type(exc)}")


def warn(msg: str) -> None:
    print(f"{colour.YELLOW}  ⚠{colour.NC} {_redact(msg)}")

def err(msg: str) -> None:
    print(f"{colour.RED}  ✗{colour.NC} {_redact(msg)}")

def banner(title: str) -> None:
    bar = "═" * 50
    print(f"\n{colour.BOLD}{colour.CYAN}╔{bar}╗{colour.NC}")
    print(f"{colour.BOLD}{colour.CYAN}║  {title:<48}║{colour.NC}")
    print(f"{colour.BOLD}{colour.CYAN}╚{bar}╝{colour.NC}\n")


# ─────────────────────────────────────────────────────────────────────────────
# Gitea helpers
# ─────────────────────────────────────────────────────────────────────────────

class GiteaClient:
    def __init__(self, base_url: str, user: str, password: str) -> None:
        self.base = base_url.rstrip("/")
        self.auth = (user, password)

    def _api(self, method: str, path: str, **kwargs) -> requests.Response:
        url = f"{self.base}/api/v1{path}"
        return requests.request(method, url, auth=self.auth, timeout=15, **kwargs)

    def push_file(self, repo: str, filepath: str, content: bytes, message: str) -> str:
        """Create or update *filepath* on main and return the commit the branch is at afterwards. A file
        that already holds exactly *content* is not committed again; the branch's head is then the answer.
        Raises when Gitea refuses: a suite must not go on as if its push had landed."""
        path = f"/repos/{GITEA_ORG}/{repo}/contents/{filepath}"
        b64 = base64.b64encode(content).decode()
        existing = self._api("GET", path)
        if existing.ok:
            if existing.json().get("content", "").replace("\n", "") == b64:
                return self.get_head_sha(repo)
            resp = self._api("PUT", path, json={"message": message, "content": b64, "sha": existing.json()["sha"]})
        else:
            resp = self._api("POST", path, json={"message": message, "content": b64})
        if not resp.ok:
            raise RuntimeError(f"could not push {repo}/{filepath}: {resp.status_code} {resp.text[:160]}")
        return resp.json()["commit"]["sha"]

    def get_head_sha(self, repo: str, branch: str = "main") -> str:
        """The commit *branch* is at (the first ref of the repository is not necessarily main's)."""
        r = self._api("GET", f"/repos/{GITEA_ORG}/{repo}/branches/{branch}")
        if r.ok:
            return r.json()["commit"]["id"]
        return "0" * 40

    def ensure_branch(self, repo: str, branch: str, from_branch: str = "main") -> None:
        """Create *branch* in the config repo from *from_branch*; fine if it is there already."""
        resp = self._api("POST", f"/repos/{GITEA_ORG}/{repo}/branches",
                         json={"new_branch_name": branch, "old_branch_name": from_branch})
        if resp.status_code not in (201, 409):
            raise RuntimeError(f"could not create branch {branch}: {resp.status_code} {resp.text[:120]}")

    def push_bundle(self, rules: list[dict]) -> str:
        """Put *rules* in the tenant's schema repository as bundle.json; returns the commit they are at."""
        content = json.dumps([_as_bundle_rule(r) for r in rules], indent=2).encode()
        return self.push_file(SCHEMA_REPO, "bundle.json", content, "Update bundle.json for test suite")

    def push_schema_file(self, filepath: str, content: bytes, message: str) -> str:
        """Push an arbitrary file to the schema repo (e.g. a .cue validation schema)."""
        return self.push_file(SCHEMA_REPO, filepath, content, message)

    def push_config_file(self, content: bytes, message: str) -> str:
        """Push app-settings.yaml to the config repo (used for CUE rejection tests)."""
        return self.push_file(CONFIG_REPO, CONFIG_FILE, content, message)

    def push_file_on(self, repo: str, filepath: str, content: bytes, message: str, branch: str) -> str:
        """push_file on *branch*: create or update *filepath* there and return the branch's head afterwards."""
        path = f"/repos/{GITEA_ORG}/{repo}/contents/{filepath}"
        b64 = base64.b64encode(content).decode()
        existing = self._api("GET", path, params={"ref": branch})
        body = {"message": message, "content": b64, "branch": branch}
        if existing.ok:
            if existing.json().get("content", "").replace("\n", "") == b64:
                return self.get_head_sha(repo, branch)
            resp = self._api("PUT", path, json={**body, "sha": existing.json()["sha"]})
        else:
            resp = self._api("POST", path, json=body)
        if not resp.ok:
            raise RuntimeError(f"could not push {repo}/{filepath} on {branch}: {resp.status_code} {resp.text[:160]}")
        return resp.json()["commit"]["sha"]

    def delete_file_on(self, repo: str, filepath: str, message: str, branch: str) -> None:
        """Remove *filepath* from *branch*; fine if it is not there."""
        path = f"/repos/{GITEA_ORG}/{repo}/contents/{filepath}"
        existing = self._api("GET", path, params={"ref": branch})
        if existing.ok:
            self._api("DELETE", path, json={"message": message, "sha": existing.json()["sha"], "branch": branch})

    def delete_branch(self, repo: str, branch: str) -> None:
        """Remove *branch* from the config repo; fine if it is not there."""
        self._api("DELETE", f"/repos/{GITEA_ORG}/{repo}/branches/{branch}")


# ─────────────────────────────────────────────────────────────────────────────
# Benchmark result container
# ─────────────────────────────────────────────────────────────────────────────

class SuiteResult:
    def __init__(self, suite_id: int, name: str, setting_file: str, datasource: str) -> None:
        self.suite_id = suite_id
        self.name = name
        self.setting_file = setting_file
        self.datasource = datasource
        self.started_at = datetime.now(timezone.utc).isoformat()
        self.finished_at: str | None = None
        self.duration_ms: float = 0
        self.status = "pending"   # pending | pass | fail | skip
        self.checks: list[dict] = []
        self._t0 = time.monotonic()
        self.task_id: str | None = None
        self.error: str | None = None
        # The commit of the schema repository the suite's rules were pushed at: every task of the suite
        # has to report having validated against it.
        self.schema_commit: str = ""

    def add_check(self, name: str, passed: bool, detail: str = "") -> None:
        at = datetime.now(timezone.utc).strftime("%H:%M:%S.%f")[:-3]   # UTC, like the services' logs
        self.checks.append({"name": name, "passed": passed, "detail": _redact(detail) if detail else "", "at": at})
        sym = "✓" if passed else "✗"
        colour_code = colour.GREEN if passed else colour.RED
        print(f"    {at} {colour_code}{sym}{colour.NC} {_redact(name)}" + (f" — {_redact(detail)}" if detail else ""))

    def finish(self, status: str) -> None:
        self.status = status
        self.finished_at = datetime.now(timezone.utc).isoformat()
        self.duration_ms = (time.monotonic() - self._t0) * 1000

    def to_dict(self) -> dict:
        return {
            "suite_id": self.suite_id,
            "name": self.name,
            "setting_file": self.setting_file,
            "datasource": self.datasource,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "duration_ms": round(self.duration_ms, 2),
            "status": self.status,
            "task_id": self.task_id,
            "schema_commit": self.schema_commit,
            "error": self.error,
            "checks": self.checks,
        }


# ─────────────────────────────────────────────────────────────────────────────
# Sink verifiers
# ─────────────────────────────────────────────────────────────────────────────

_ABSENT = object()


def mongo_value(db, col_name: str, key: str):
    """(found, value) of one config key, wherever the Mongo sink keeps it: a document of its own (STRATEGY_KEY_VALUE:
    {key, value}), or nested under `data` in the environment's document (STRATEGY_DOCUMENT and STRATEGY_FILE, where
    "database.password" is data.database.password)."""
    doc = db[col_name].find_one({"key": key}, {"_id": 0})
    if doc is not None:
        return True, doc.get("value")
    for document in db[col_name].find({"data": {"$exists": True}}, {"_id": 0, "data": 1}):
        current = document.get("data")
        for part in key.split("."):
            current = current.get(part, _ABSENT) if isinstance(current, dict) else _ABSENT
        if current is not _ABSENT:
            return True, current
    return False, None


def verify_mongo(rule: dict, result: SuiteResult) -> None:
    if not HAS_MONGO:
        result.add_check("pymongo available", False, "not installed")
        return
    uri = rule.get("mongo_uri", "mongodb://mongo:27017")
    db_name = rule.get("database", "vartrack")
    dest_tpl = rule.get("destination_template", "")
    env = rule.get("branch", "main") if not rule.get("branch_as_env") else rule.get("branch", "main")
    tenant = rule.get("tenant_id", DEMO_TENANT)
    safe_env = env.replace("/", "_")

    if dest_tpl:
        col_name = dest_tpl.format(tenant=tenant, env=safe_env)
    elif rule.get("update_strategy") == "STRATEGY_FILE":
        col_name = rule.get("collection", "files")
    else:
        col_name = rule.get("collection", "variables")

    try:
        client = MongoClient(uri, serverSelectionTimeoutMS=5000)
        db = client[db_name]
        col_exists = col_name in db.list_collection_names()
        count = db[col_name].count_documents({}) if col_exists else 0
        result.add_check(f"MongoDB collection '{col_name}' exists", col_exists)
        result.add_check(f"MongoDB documents written (count={count})", count > 0, f"count={count}")
        if count > 0:
            sample = db[col_name].find_one({}, {"_id": 0})
            has_key = "key" in sample or "_vt_file" in sample or any(
                k for k in sample if not k.startswith("_")
            )
            result.add_check("MongoDB document has payload fields", has_key, str(list(sample.keys())[:4]))
        client.close()
    except Exception as exc:
        result.add_check("MongoDB connection", False, _exc_type(exc))


def verify_mongo_per_file(rule: dict, result: SuiteResult) -> None:
    """A Mongo datasource on STRATEGY_DOCUMENT or STRATEGY_FILE: one document per
    synced file, the file under "data" - and no document per key, which is what
    STRATEGY_KEY_VALUE writes. (A rule's update_strategy is set in
    config.cue only: a tenant's bundle.json asking for another one is ignored, so these suites
    name rules of their own.)"""
    if not HAS_MONGO:
        result.add_check("pymongo available", False, "not installed")
        return
    uri = rule.get("mongo_uri", "mongodb://mongo:27017")
    db_name = rule.get("database", "vartrack")
    tenant = rule.get("tenant_id", DEMO_TENANT)
    env = rule.get("branch", "main").replace("/", "_")
    col_name = rule["destination_template"].format(tenant=tenant, env=env)
    strategy = rule.get("update_strategy", "")
    try:
        client = MongoClient(uri, serverSelectionTimeoutMS=5000)
        col = client[db_name][col_name]
        exists = col_name in client[db_name].list_collection_names()
        result.add_check(f"MongoDB collection '{col_name}' exists", exists)
        docs = list(col.find({}, {"_id": 0})) if exists else []
        result.add_check(f"{strategy}: one document for the one synced file (count={len(docs)})",
                         len(docs) == 1, f"count={len(docs)}")
        result.add_check(f"{strategy}: no document per key",
                         not any("key" in d for d in docs), "found a per-key document" if any("key" in d for d in docs) else "")
        if len(docs) == 1:
            doc = docs[0]
            data = doc.get("data")
            result.add_check("document names the file it holds", doc.get("_vt_file") == CONFIG_FILE,
                             str(doc.get("_vt_file")))
            result.add_check("document belongs to the datasource", doc.get("_vt_datasource") == rule["datasource"],
                             str(doc.get("_vt_datasource")))
            result.add_check('"data" is the file as a tree (database.pool_size is nested)',
                             isinstance(data, dict) and isinstance(data.get("database"), dict)
                             and data["database"].get("pool_size") == "10",
                             str(list(data)[:4]) if isinstance(data, dict) else type(data).__name__)
        client.close()
    except Exception as exc:
        result.add_check("MongoDB connection", False, _exc_type(exc))


def verify_zookeeper(rule: dict, result: SuiteResult) -> None:
    if not HAS_ZK:
        result.add_check("kazoo available", False, "not installed")
        return
    hosts = ",".join(rule.get("zk_hosts", ["zookeeper:2181"]))
    dest_tpl = rule.get("destination_template", "")
    tenant = rule.get("tenant_id", DEMO_TENANT)
    env = rule.get("branch", "main")

    root = dest_tpl.format(tenant=tenant, env=env) if dest_tpl else f"/vartrack/{tenant}/default"

    zk = KazooClient(hosts=hosts, timeout=10)
    try:
        zk.start(timeout=10)
        exists = zk.exists(root)
        result.add_check(f"ZK path '{root}' exists", bool(exists))
        if exists:
            children = zk.get_children(root)
            result.add_check("ZK path has children", len(children) > 0, f"children={children[:5]}")
    except Exception as exc:
        result.add_check("ZooKeeper connection", False, _exc_type(exc))
    finally:
        try:
            zk.stop()
        except Exception:
            pass


def verify_redis(rule: dict, result: SuiteResult) -> None:
    if not HAS_REDIS:
        result.add_check("redis-py available", False, "not installed")
        return
    host = rule.get("redis_host", "redis")
    port = int(rule.get("redis_port", 6379))
    db = int(rule.get("redis_db", 0))
    dest_tpl = rule.get("destination_template", "")
    tenant = rule.get("tenant_id", DEMO_TENANT)
    env = rule.get("branch", "main")
    data_structure = rule.get("data_structure", "string")

    prefix = dest_tpl.format(tenant=tenant, env=env) if dest_tpl else f"{tenant}:default"

    try:
        r = redis_lib.Redis(host=host, port=port, db=db, socket_timeout=5, decode_responses=True)
        r.ping()
        result.add_check("Redis ping", True)

        if data_structure == "hash":
            keys = r.keys(f"{prefix}*")
            result.add_check(f"Redis HASH keys under '{prefix}'", len(keys) > 0,
                             f"found {len(keys)} key(s)")
            if keys:
                hlen = r.hlen(keys[0])
                result.add_check("Redis HASH has fields", hlen > 0, f"hlen={hlen}")
        else:
            keys = r.keys(f"{prefix}*")
            result.add_check(f"Redis STRING keys under '{prefix}'", len(keys) > 0,
                             f"found {len(keys)} key(s)")
        r.close()
    except Exception as exc:
        result.add_check("Redis connection", False, _exc_type(exc))


def _ssh_client(rule: dict):
    """An SSH connection to the demo's linux target (host key learned on first contact and then checked)."""
    host = os.environ.get("LINUX_TARGET_HOST", rule.get("ssh_host", "linux-target"))
    port = int(os.environ.get("LINUX_TARGET_PORT", rule.get("ssh_port", 22)))
    user = os.environ.get("LINUX_TARGET_USER", rule.get("ssh_user", "vartrack"))
    password = os.environ.get("LINUX_TARGET_PASS", rule.get("ssh_password", "VarTrack123"))
    # TOFU: fetch the host key on first contact and add it explicitly so
    # that we can use RejectPolicy (avoids silent MITM acceptance).
    _transport = paramiko.Transport((host, port))
    try:
        _transport.connect()
        _host_key = _transport.get_remote_server_key()
    finally:
        _transport.close()
    ssh = paramiko.SSHClient()
    # paramiko looks a host up as "[host]:port" unless the port is 22.
    known_as = host if port == 22 else f"[{host}]:{port}"
    ssh.get_host_keys().add(known_as, _host_key.get_name(), _host_key)
    ssh.set_missing_host_key_policy(paramiko.RejectPolicy())
    ssh.connect(host, port=port, username=user, password=password, timeout=10)
    return ssh


def _linux_path(rule: dict, env: str) -> str:
    tenant = rule.get("tenant_id", DEMO_TENANT)
    dest_tpl = rule.get("destination_template", "")
    return dest_tpl.format(tenant=tenant, env=env) if dest_tpl else f"/tmp/vartrack/{tenant}/config.env"


def verify_linux_server(rule: dict, result: SuiteResult) -> None:
    if not HAS_SSH:
        result.add_check("paramiko available", False, "not installed")
        return
    remote_path = _linux_path(rule, rule.get("branch", "main"))

    try:
        ssh = _ssh_client(rule)
        result.add_check("SSH connection established", True)
        _, stdout, _ = ssh.exec_command(f"ls -la {remote_path} 2>&1")
        output = stdout.read().decode().strip()
        exists = "No such file" not in output
        result.add_check(f"Remote file '{remote_path}' exists", exists, output[:80])
        if exists:
            _, stdout, _ = ssh.exec_command(f"wc -l < {remote_path}")
            lines = stdout.read().decode().strip()
            result.add_check("Remote file has content", int(lines or "0") > 0, f"lines={lines}")
        ssh.close()
    except Exception as exc:
        result.add_check("SSH connection", False, _exc_type(exc))


def verify_s3(rule: dict, result: SuiteResult) -> None:
    if not HAS_BOTO:
        result.add_check("boto3 available", False, "not installed")
        return
    bucket = rule.get("s3_bucket", "vartrack")
    endpoint = os.environ.get("MINIO_ENDPOINT", rule.get("s3_endpoint_url", "http://minio:9002"))
    access_key = os.environ.get("MINIO_ACCESS_KEY", rule.get("s3_access_key", "minioadmin"))
    secret_key = os.environ.get("MINIO_SECRET_KEY", rule.get("s3_secret_key", "minioadmin"))
    dest_tpl = rule.get("destination_template", "")
    tenant = rule.get("tenant_id", DEMO_TENANT)
    env = rule.get("branch", "main")

    prefix = (
        dest_tpl.format(tenant=tenant, env=env).strip("/")
        if dest_tpl
        else f"{tenant}/{env}"
    )

    try:
        s3 = boto3.client(
            "s3",
            endpoint_url=endpoint,
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            region_name=rule.get("s3_region", "us-east-1"),
            config=BotoConfig(signature_version="s3v4"),
        )
        resp = s3.list_objects_v2(Bucket=bucket, Prefix=prefix, MaxKeys=20)
        objects = resp.get("Contents", [])
        result.add_check(f"S3 bucket '{bucket}' prefix '{prefix}' has objects",
                         len(objects) > 0, f"count={len(objects)}")
        if objects:
            result.add_check("S3 object key looks valid",
                             objects[0]["Key"].startswith(prefix),
                             objects[0]["Key"])
    except Exception as exc:
        result.add_check("S3/MinIO connection", False, _exc_type(exc))


def verify_vault(rule: dict, result: SuiteResult) -> None:
    """Verify Vault secret injection: confirm resolved values were written to MongoDB."""
    if not HAS_MONGO:
        result.add_check("pymongo available", False, "not installed")
        return
    uri = rule.get("mongo_uri", "mongodb://mongo:27017")
    db_name = rule.get("database", "vartrack")
    dest_tpl = rule.get("destination_template", "vault-test")
    tenant = rule.get("tenant_id", DEMO_TENANT)
    env = rule.get("branch", "main")
    col_name = dest_tpl.format(tenant=tenant, env=env) if "{" in dest_tpl else dest_tpl
    try:
        client = MongoClient(uri, serverSelectionTimeoutMS=5000)
        db = client[db_name]
        col_exists = col_name in db.list_collection_names()
        result.add_check(f"MongoDB vault collection '{col_name}' exists", col_exists)
        if col_exists:
            count = db[col_name].count_documents({})
            result.add_check(f"Documents written (count={count})", count > 0, f"count={count}")
            if count > 0:
                found, pwd = mongo_value(db, col_name, "database.password")
                if found:
                    val = str(pwd)
                    not_placeholder = "placeholder" not in val.lower()
                    result.add_check("database.password resolved (not placeholder)", not_placeholder, "[value present]" if not_placeholder else "[placeholder]")
                    result.add_check("database.password matches Vault secret",
                                     val == "supersecret123", "[matched]" if val == "supersecret123" else "[mismatch]")
                else:
                    result.add_check("database.password found", False,
                                     "not stored as a key document nor under data")
                found, secret_key = mongo_value(db, col_name, "api.secret_key")
                if found:
                    val = str(secret_key)
                    result.add_check("api.secret_key matches Vault secret",
                                     val == "api-secret-xyz789", "[matched]" if val == "api-secret-xyz789" else "[mismatch]")
                else:
                    result.add_check("api.secret_key found", False,
                                     "not stored as a key document nor under data")
        client.close()
    except Exception as exc:
        result.add_check("MongoDB vault check", False, _exc_type(exc))


SINK_VERIFIERS = {
    "mongo":        verify_mongo,
    "mongo-document": verify_mongo_per_file,
    "mongo-file":   verify_mongo_per_file,
    "zookeeper":    verify_zookeeper,
    "redis":        verify_redis,
    "redis-hash":   verify_redis,
    "redis-string": verify_redis,
    "linux_server": verify_linux_server,
    "s3":           verify_s3,
}


# ── a suite starts with its own destinations empty ────────────────────────────

def _destination_names(rule: dict, envs: tuple[str, ...]) -> list[str]:
    """What the rule's destination template names, for each environment it can write."""
    tenant = rule.get("tenant_id", DEMO_TENANT)
    tpl = rule.get("destination_template", "")
    return sorted({tpl.format(tenant=tenant, env=env.replace("/", "_")) for env in envs}) if tpl else []


def reset_destination(rule: dict, envs: tuple[str, ...] = ("main", "default")) -> list[str]:
    """Empty what *rule* writes to, so a suite finds in the store only what it wrote itself, whatever an
    earlier run (or a self-heal between runs) left there. Only the rule's own destination is touched.
    Returns what was removed. A store that cannot be reached is a warning here: the suite that needs it
    fails on its own checks."""
    datasource = rule.get("datasource", "")
    removed: list[str] = []
    names = _destination_names(rule, envs)
    try:
        if datasource.startswith("mongo") and HAS_MONGO:
            client = MongoClient(rule.get("mongo_uri", "mongodb://mongo:27017"), serverSelectionTimeoutMS=5000)
            db = client[rule.get("database", "vartrack")]
            for name in names or [rule.get("collection", "variables")]:
                if name in db.list_collection_names() and db[name].count_documents({}):
                    db.drop_collection(name)
                    removed.append(f"mongo {name}")
            client.close()
        elif datasource.startswith("zookeeper") and HAS_ZK:
            zk = KazooClient(hosts=",".join(rule.get("zk_hosts", ["zookeeper:2181"])), timeout=10)
            zk.start(timeout=10)
            try:
                for root in names or [f"/vartrack/{rule.get('tenant_id', DEMO_TENANT)}/default"]:
                    if zk.exists(root):
                        zk.delete(root, recursive=True)
                        removed.append(f"zookeeper {root}")
            finally:
                zk.stop()
        elif datasource.startswith("redis") and HAS_REDIS:
            r = redis_lib.Redis(host=rule.get("redis_host", "redis"), port=int(rule.get("redis_port", 6379)),
                                db=int(rule.get("redis_db", 0)), socket_timeout=5, decode_responses=True)
            for prefix in names or [f"{rule.get('tenant_id', DEMO_TENANT)}:default"]:
                keys = r.keys(f"{prefix}*")
                if keys:
                    r.delete(*keys)
                    removed.append(f"redis {prefix}* ({len(keys)} keys)")
            r.close()
        elif datasource.startswith("linux_server") and HAS_SSH:
            ssh = _ssh_client(rule)
            try:
                for env in envs:
                    path = _linux_path(rule, env.replace("/", "_"))
                    _, stdout, _ = ssh.exec_command(f"test -e {path} && rm -f {path} && echo removed")
                    if "removed" in stdout.read().decode():
                        removed.append(f"file {path}")
            finally:
                ssh.close()
        elif datasource.startswith("s3") and HAS_BOTO:
            s3 = boto3.client(
                "s3",
                endpoint_url=os.environ.get("MINIO_ENDPOINT", rule.get("s3_endpoint_url", "http://minio:9002")),
                aws_access_key_id=os.environ.get("MINIO_ACCESS_KEY", rule.get("s3_access_key", "minioadmin")),
                aws_secret_access_key=os.environ.get("MINIO_SECRET_KEY", rule.get("s3_secret_key", "minioadmin")),
                region_name=rule.get("s3_region", "us-east-1"),
                config=BotoConfig(signature_version="s3v4"),
            )
            bucket = rule.get("s3_bucket", "vartrack")
            for prefix in [n.strip("/") for n in names]:
                listed = s3.list_objects_v2(Bucket=bucket, Prefix=prefix).get("Contents", [])
                for obj in listed:
                    s3.delete_object(Bucket=bucket, Key=obj["Key"])
                if listed:
                    removed.append(f"s3 {bucket}/{prefix} ({len(listed)} objects)")
    except Exception as exc:
        warn(f"could not empty the destination of {datasource}: {_exc_type(exc)}")
    if removed:
        log(f"  emptied what an earlier run left: {', '.join(removed)}")
    return removed


# ─────────────────────────────────────────────────────────────────────────────
# Orchestrator helpers
# ─────────────────────────────────────────────────────────────────────────────

# ── the orchestrator, called the way the gateway calls it ─────────────────────

class OrchestratorClient(str):
    """The orchestrator's base URL, which signs every call it makes.

    It is a str so the suites' ``f"{orchestrator}/v1/…"`` keep working; ``.get`` and ``.post`` add
    ``Authorization: Bearer <grant>`` to the call, with a fresh grant for exactly that call (audience sync,
    subject e2e-runner, platform gitea, the datasource of the URL when it has one, no tenant: the tenant of
    a push is derived from the pushed repository). With no INTERNAL_AUTH_SECRET the orchestrator runs open
    and nothing is added. Suite 18 uses ``.raw`` to send the calls that must be refused."""

    secret: str = ""

    def __new__(cls, url: str, secret: str = "") -> "OrchestratorClient":
        obj = super().__new__(cls, url.rstrip("/"))
        obj.secret = secret
        return obj

    def grant(self, *, datasource: str = "", tenant: str = "", platform: str = "gitea",
              audience: str = "sync", secret: str | None = None, ttl: int = 60,
              now: float | None = None) -> str:
        import grant
        return grant.mint(audience, secret=self.secret if secret is None else secret, subject="e2e-runner",
                          tenant=tenant, platform=platform, datasource=datasource, ttl=ttl, now=now)

    def headers(self, datasource: str = "", extra: dict | None = None) -> dict:
        out = dict(extra or {})
        if self.secret:
            out["Authorization"] = f"Bearer {self.grant(datasource=datasource)}"
        return out

    def raw(self, method: str, path: str, *, headers: dict | None = None, timeout: int = 20, **kw):
        """A call with exactly the headers given: nothing is signed for it."""
        return requests.request(method, f"{self}{path}", headers=headers or {}, timeout=timeout, **kw)

    def post(self, path: str, *, datasource: str = "", headers: dict | None = None, timeout: int = 20, **kw):
        return self.raw("POST", path, headers=self.headers(datasource, headers), timeout=timeout, **kw)

    def get(self, path: str, *, datasource: str = "", headers: dict | None = None, timeout: int = 20, **kw):
        return self.raw("GET", path, headers=self.headers(datasource, headers), timeout=timeout, **kw)


def _client(orchestrator: str) -> OrchestratorClient:
    """*orchestrator* as a signing client (a plain URL signs with the demo secret from the environment)."""
    if isinstance(orchestrator, OrchestratorClient):
        return orchestrator
    return OrchestratorClient(orchestrator, os.environ.get("INTERNAL_AUTH_SECRET", ""))


def trigger_webhook(orchestrator: str, datasource: str, tenant: str,
                    commit_sha: str, gitea_url: str) -> str | None:
    payload = {
        "ref": "refs/heads/main",
        "before": "0" * 40,
        "after": commit_sha,
        "repository": {
            "id": 1,
            "name": CONFIG_REPO,
            "full_name": f"{GITEA_ORG}/{CONFIG_REPO}",
            "owner": {"name": GITEA_ORG, "login": GITEA_ORG},
            "clone_url": f"{gitea_url}/{GITEA_ORG}/{CONFIG_REPO}.git",
            "html_url": f"{gitea_url}/{GITEA_ORG}/{CONFIG_REPO}",
            "default_branch": "main",
        },
        "pusher": {"name": "e2e-runner", "email": "e2e@vartrack.local"},
        "commits": [{
            "id": commit_sha,
            "message": "E2E test commit",
            "added": [CONFIG_FILE],
            "removed": [],
            "modified": [],
        }],
        "head_commit": {
            "id": commit_sha,
            "message": "E2E test commit",
            "added": [CONFIG_FILE],
            "removed": [],
            "modified": [],
        },
    }
    try:
        resp = _client(orchestrator).post(
            f"/v1/webhooks/{datasource}",
            datasource=datasource,
            json=payload,
            headers={"Content-Type": "application/json", "X-Gitea-Event": "push"},
        )
        if resp.ok:
            return resp.json().get("task_id")
        warn(f"Webhook returned {resp.status_code}")
        return None
    except Exception as exc:
        warn(f"Webhook exception for {datasource}: {_exc_type(exc)}")
        return None


def trigger_push(orchestrator: str, datasource: str, branch: str, commit_sha: str, gitea_url: str,
                 paths: list[str]) -> str | None:
    """A push event for *branch* at *commit_sha*, as Gitea sends it: the task id the orchestrator answers with."""
    touched = {"id": commit_sha, "message": "E2E test commit", "added": paths, "removed": [], "modified": []}
    payload = {
        "ref": f"refs/heads/{branch}",
        "before": "0" * 40,
        "after": commit_sha,
        "repository": {
            "id": 1,
            "name": CONFIG_REPO,
            "full_name": f"{GITEA_ORG}/{CONFIG_REPO}",
            "owner": {"name": GITEA_ORG, "login": GITEA_ORG},
            "clone_url": f"{gitea_url}/{GITEA_ORG}/{CONFIG_REPO}.git",
            "html_url": f"{gitea_url}/{GITEA_ORG}/{CONFIG_REPO}",
            "default_branch": "main",
        },
        "pusher": {"name": "e2e-runner", "email": "e2e@vartrack.local"},
        "commits": [touched],
        "head_commit": touched,
    }
    try:
        resp = _client(orchestrator).post(
            f"/v1/webhooks/{datasource}",
            datasource=datasource,
            json=payload,
            headers={"Content-Type": "application/json", "X-Gitea-Event": "push"},
        )
        if resp.ok:
            return resp.json().get("task_id")
        warn(f"Webhook returned {resp.status_code}")
        return None
    except Exception as exc:
        warn(f"Webhook exception for {datasource}: {_exc_type(exc)}")
        return None


def dry_run_webhook(orchestrator: str, datasource: str, tenant: str,
                    commit_sha: str, gitea_url: str) -> dict | None:
    payload = {
        "ref": "refs/heads/main",
        "before": "0" * 40,
        "after": commit_sha,
        "repository": {
            "id": 1,
            "name": CONFIG_REPO,
            "full_name": f"{GITEA_ORG}/{CONFIG_REPO}",
            "owner": {"name": GITEA_ORG, "login": GITEA_ORG},
            "clone_url": f"{gitea_url}/{GITEA_ORG}/{CONFIG_REPO}.git",
            "html_url": f"{gitea_url}/{GITEA_ORG}/{CONFIG_REPO}",
            "default_branch": "main",
        },
        "pusher": {"name": "e2e-runner", "email": "e2e@vartrack.local"},
        "commits": [{"id": commit_sha, "message": "dry-run", "added": [CONFIG_FILE],
                     "removed": [], "modified": []}],
        "head_commit": {"id": commit_sha, "message": "dry-run", "added": [CONFIG_FILE],
                        "removed": [], "modified": []},
    }
    try:
        resp = _client(orchestrator).post(
            f"/v1/webhooks/{datasource}/dry-run",
            datasource=datasource,
            json=payload,
            headers={"Content-Type": "application/json", "X-Gitea-Event": "push"},
        )
        if resp.ok:
            return resp.json()
        warn(f"Dry-run returned {resp.status_code}: {_detail(resp)}")
        return None
    except Exception as exc:
        warn(f"Dry-run exception for {datasource}: {_exc_type(exc)}")
        return None


def warm_schema(orchestrator: str, tenant_id: str) -> dict:
    """Have the orchestrator fetch the tenant's schema repository afresh, and say what it now holds:
    {"rules_loaded", "schema_commit"}. Raises when it cannot: a suite must not run on schemas that were
    never loaded. (The warm-up also drops the orchestrator's cached rules for the tenant, through the
    product: nothing here reaches into its Redis.)"""
    # The body names no repository: a tenant's schema repository is the operator's to declare
    # (config.cue's tenants), and a request cannot choose or change it.
    resp = _client(orchestrator).post(
        f"/v1/tenants/{tenant_id}/schemas/warm",
        headers={"Content-Type": "application/json"},
        timeout=30,
    )
    if not resp.ok:
        raise RuntimeError(f"schema warm-up of tenant {tenant_id} was refused: {resp.status_code} {_detail(resp)}")
    body = resp.json()
    return {"rules_loaded": body.get("rules_loaded", 0), "schema_commit": body.get("schema_commit", "")}


# ── waiting for a task, and what it says ──────────────────────────────────────

@dataclass
class TaskOutcome:
    """What a task reports when it has finished, or why it has not.

    *state* is varTrack's own (SUCCEEDED or FAILED, from the task's result), or TIMEOUT / ERROR when the
    task did not finish or could not be asked; *detail* then says what it was doing or what was refused."""
    task_id: str
    state: str
    message: str = ""
    files: list = field(default_factory=list)
    schema_commit: str = ""
    dry_run: bool = False
    detail: str = ""
    raw: dict = field(default_factory=dict)

    @property
    def finished(self) -> bool:
        return self.state in ("SUCCEEDED", "FAILED")

    def said(self) -> str:
        return f"{self.state}: {self.message or self.detail}"[:240]


def _outcome_from_result(task_id: str, finished: dict) -> TaskOutcome:
    return TaskOutcome(
        task_id=task_id,
        state=str(finished.get("state", "")),
        message=str(finished.get("message", "")),
        files=list(finished.get("files") or []),
        schema_commit=str(finished.get("schema_commit") or ""),
        dry_run=bool(finished.get("dry_run")),
        raw=finished,
    )


_POLL_INTERVALS = (0.05, 0.1, 0.2, 0.5, 1.0)


def _detail(resp) -> str:
    """The `detail` an orchestrator error carries, or the start of its body."""
    try:
        return str(resp.json().get("detail", ""))[:200]
    except Exception:
        return resp.text[:200]


def wait_for_task(orchestrator: str, task_id: str, *, timeout: float | None = None) -> TaskOutcome:
    """Poll GET /v1/tasks/{id} until the task has finished, and return what it reports.

    Finished is varTrack's own result state (SUCCEEDED or FAILED), never Celery's: a task whose function
    returned is SUCCESS to Celery even when its sync failed. A refused poll (4xx) ends the wait at once, and
    so does a task that raised. Only a task still running when *timeout* (E2E_TIMEOUT) runs out is a
    TIMEOUT, and it says what the task was doing."""
    client = _client(orchestrator)
    limit = E2E_TIMEOUT if timeout is None else timeout
    start = time.monotonic()
    attempt = 0
    last = "no answer yet"
    while time.monotonic() - start < limit:
        try:
            resp = client.get(f"/v1/tasks/{task_id}", timeout=10)
        except requests.RequestException as exc:
            last = f"the poll failed ({_exc_type(exc)})"
        else:
            if resp.status_code == 500:            # the task raised
                return TaskOutcome(task_id, "FAILED", message=_detail(resp), detail="the task raised")
            if 400 <= resp.status_code < 500:
                return TaskOutcome(task_id, "ERROR",
                                   detail=f"polling the task was refused: {resp.status_code} {_detail(resp)}")
            if resp.ok:
                body = resp.json()
                finished = body.get("result")
                if isinstance(finished, dict) and finished.get("state") in ("SUCCEEDED", "FAILED"):
                    return _outcome_from_result(task_id, finished)
                if body.get("state") == "REVOKED":
                    return TaskOutcome(task_id, "ERROR", detail="the task was revoked")
                stage = finished.get("stage") if isinstance(finished, dict) else None
                last = f"celery state {body.get('state')}" + (f", stage {stage}" if stage else "")
            else:
                last = f"HTTP {resp.status_code}"
        time.sleep(_POLL_INTERVALS[min(attempt, len(_POLL_INTERVALS) - 1)])
        attempt += 1
    return TaskOutcome(task_id, "TIMEOUT", detail=f"still running after {limit:.0f}s ({last})")


def ui_session(orchestrator: str, gitea_url: str, user: str = "demo-admin", password: str = "VarTrack123") -> requests.Session:
    """A session on the orchestrator's UI API, signed in the way a person signs in: through Gitea's own login form and
    consent page. The UI API (/v1/ui/*) takes a session, not a service grant, once the bundle has a `ui` block.

    The browser would reach the orchestrator through the UI on :8080 and Gitea on :3000; in the compose network they
    are orchestrator-api:8000 and gitea:3000, so the two addresses in the redirects are swapped for those."""
    def csrf(html: str) -> str:
        m = re.search(r'name="_csrf"\s+value="([^"]+)"', html)
        if not m:
            raise RuntimeError("Gitea's page has no CSRF token: the sign-in cannot go on")
        return m.group(1)

    orch = str(orchestrator).rstrip("/")
    base = gitea_url.rstrip("/")

    def absolute(location: str) -> str:
        return location if location.startswith("http") else base + location

    mine, gitea = requests.Session(), requests.Session()
    url = mine.get(f"{orch}/v1/auth/login", params={"platform": "gitea", "return_to": "/"},
                   allow_redirects=False, timeout=15).headers["Location"]
    for _ in range(8):
        if "/auth/callback" in url:
            callback = url.split("/auth/callback", 1)[1]
            done = mine.get(f"{orch}/v1/auth/callback{callback}", allow_redirects=False, timeout=15)
            if "error=" in done.headers.get("Location", ""):
                raise RuntimeError(f"the UI sign-in was refused: {done.headers['Location']}")
            return mine
        url = absolute(url.replace("http://localhost:3000", base))
        page = gitea.get(url, allow_redirects=False, timeout=15)
        if page.is_redirect:
            url = absolute(page.headers["Location"])
            continue
        if 'name="user_name"' in page.text:
            page = gitea.post(f"{gitea_url.rstrip('/')}/user/login", allow_redirects=False, timeout=15,
                              data={"_csrf": csrf(page.text), "user_name": user, "password": password})
            url = absolute(page.headers.get("Location", url))
            continue
        if 'name="granted"' in page.text:
            form = {"_csrf": csrf(page.text), "granted": "true"}
            for name in ("client_id", "state", "scope", "nonce", "redirect_uri"):
                m = re.search(rf'name="{name}"\s+value="([^"]*)"', page.text)
                if m:
                    form[name] = m.group(1).replace("&amp;", "&")
            url = absolute(gitea.post(f"{base}/login/oauth/grant", data=form, allow_redirects=False,
                                      timeout=15).headers["Location"])
            continue
        raise RuntimeError(f"the UI sign-in stopped at {url}")
    raise RuntimeError("the UI sign-in did not finish")


def _files_summary(files: list) -> str:
    if not files:
        return "no files"
    return "; ".join(
        f"{f.get('file')}@{f.get('env')}: {f.get('status')} written={f.get('written', 0)}"
        + (f" ({f['error']})" if f.get("error") else "")
        for f in files)[:300]


def check_schema_commit(result: "SuiteResult", outcome: TaskOutcome, label: str = "") -> None:
    """The task validated against the schemas this suite pushed, not against an older copy a worker held."""
    want = result.schema_commit
    if not want:
        return
    result.add_check(f"{label}Validated against the schemas pushed for this suite",
                     outcome.schema_commit == want,
                     f"task={outcome.schema_commit[:12] or '(none)'} pushed={want[:12]}")


def _applied_by_another_sync(outcome: TaskOutcome) -> bool:
    """The push found its commit written already, as the task's own message says (a self-heal got there first)."""
    return ((outcome.message.startswith("nothing to do:") and outcome.message.endswith("is already applied"))
            or "an earlier sync applied it" in outcome.message)


def check_synced(result: "SuiteResult", outcome: TaskOutcome, label: str = "", heal_may_win: bool = False) -> bool:
    """The task finished SUCCEEDED, every file it synced is ok with keys written, and it ran on the
    schemas the suite pushed. Returns whether the task finished at all (more to check if so).

    *heal_may_win*: for a suite whose rule is its own copy, the watcher that registers for it right after the
    warm-up finds the emptied destination drifted and heals it, and a heal that writes the commit first leaves the
    push nothing to write (it says so). The suite then still reads the destination to see what was written, so
    that is told apart from a push that wrote nothing."""
    result.add_check(f"{label}Task finished SUCCEEDED", outcome.state == "SUCCEEDED", outcome.said())
    if not outcome.finished:
        return False
    synced = bool(outcome.files) and all(
        f.get("status") == "ok" and f.get("written", 0) > 0 for f in outcome.files)
    if heal_may_win and not synced and outcome.state == "SUCCEEDED" and _applied_by_another_sync(outcome):
        synced = True
    result.add_check(f"{label}Every file synced (status ok, keys written)", synced, _files_summary(outcome.files))
    check_schema_commit(result, outcome, label)
    return True


def check_rejected(result: "SuiteResult", outcome: TaskOutcome, reason: str, label: str = "") -> None:
    """The task finished FAILED for *reason* and synced nothing."""
    result.add_check(f"{label}Task finished FAILED", outcome.state == "FAILED", outcome.said())
    if not outcome.finished:
        return
    named = reason in outcome.message or any(reason in str(f.get("error", "")) for f in outcome.files)
    result.add_check(f"{label}The failure names its reason ({reason})", named, outcome.message[:200])
    result.add_check(f"{label}No file was synced", not any(f.get("status") == "ok" for f in outcome.files),
                     _files_summary(outcome.files))
    check_schema_commit(result, outcome, label)


def sync_and_wait(result: "SuiteResult", orchestrator: str, datasource: str, tenant: str,
                  commit_sha: str, gitea_url: str, label: str = "",
                  heal_may_win: bool = False) -> TaskOutcome | None:
    """Push webhook for *commit_sha*, wait for its task, check it synced. None when nothing was accepted."""
    task_id = trigger_webhook(orchestrator, datasource, tenant, commit_sha, gitea_url)
    result.add_check(f"{label}Webhook accepted (task_id returned)", task_id is not None, str(task_id))
    if not task_id:
        return None
    result.task_id = task_id
    outcome = wait_for_task(orchestrator, task_id)
    check_synced(result, outcome, label, heal_may_win)
    return outcome


def ui_sync(result: "SuiteResult", orchestrator: str, gitea_url: str, datasource: str, env: str,
            label: str = "") -> TaskOutcome | None:
    """The web UI's Sync of one environment, which writes the branch's head again whatever was written before (a push
    of a commit that is applied already writes nothing). None when nothing was accepted."""
    session = ui_session(orchestrator, gitea_url)
    resp = session.post(f"{orchestrator}/v1/ui/rules/gitea/{datasource}/sync", json={"envs": [env], "dryRun": False},
                        timeout=30)
    ids = resp.json().get("taskIds", []) if resp.ok else []
    result.add_check(f"{label}UI Sync accepted", bool(ids), f"{resp.status_code} {_detail(resp)}" if not ids else ids[0])
    if not ids:
        return None
    outcome = wait_for_task(orchestrator, ids[0])
    check_synced(result, outcome, label)
    return outcome


def forget_applied(r, datasource: str) -> None:
    """Forget what varTrack knows the datasource holds, so the next push of the same commit writes it: for a suite
    that pushes one commit several times to watch the writes themselves."""
    for key in r.keys(f"vt:applied-commit:{datasource}:*"):
        r.delete(key)


def check_already_applied(result: "SuiteResult", outcome: TaskOutcome | None, commit_sha: str, label: str) -> None:
    """The task found every file of *commit_sha* written already: SUCCEEDED, and nothing written."""
    result.add_check(f"{label}the task finished SUCCEEDED", bool(outcome) and outcome.state == "SUCCEEDED",
                     outcome.said() if outcome else "no task")
    message = (outcome.message or "") if outcome else ""
    result.add_check(f"{label}it says the commit is already applied",
                     message == f"nothing to do: {commit_sha[:12]} is already applied", message[:200])
    result.add_check(f"{label}it wrote nothing", not outcome or not any(f.get("written") for f in outcome.files),
                     _files_summary(outcome.files) if outcome else "")


def check_dry_run(result: "SuiteResult", rule: dict, orchestrator: str, gitea_url: str, commit_sha: str,
                  tenant: str, datasource: str) -> TaskOutcome | None:
    """A dry run previews the sync the push would run: the report's task SUCCEEDED, validated every file,
    named the environment the real push writes, and ran on this suite's schemas. (The endpoint waits for
    the task and returns its result as `report`; a task it stopped waiting for is polled here.)"""
    dr = dry_run_webhook(orchestrator, datasource, tenant, commit_sha, gitea_url)
    result.add_check("Dry-run response received", dr is not None)
    if dr is None:
        return None
    result.task_id = dr.get("task_id")
    report = dr.get("report")
    outcome = (_outcome_from_result(dr["task_id"], report) if isinstance(report, dict)
               else wait_for_task(orchestrator, dr["task_id"]))
    result.add_check("Dry-run task finished SUCCEEDED", outcome.state == "SUCCEEDED", outcome.said())
    if not outcome.finished:
        return outcome
    result.add_check("Dry-run flag set in the report", outcome.dry_run is True)
    previewed = bool(outcome.files) and all(
        f.get("validation") == "ok" and f.get("keys", 0) > 0 for f in outcome.files)
    result.add_check("Dry-run previews every file (validated, keys found)", previewed,
                     "; ".join(f"{f.get('file')}: {f.get('validation')} keys={f.get('keys')}" for f in outcome.files))
    want_env = "main" if rule.get("branch_as_env") else "default"
    result.add_check(f"Dry-run previews the environment the push writes ({want_env})",
                     bool(outcome.files) and all(f.get("env") == want_env for f in outcome.files),
                     ", ".join(str(f.get("env")) for f in outcome.files))
    check_schema_commit(result, outcome, "Dry-run: ")
    return outcome


# ─────────────────────────────────────────────────────────────────────────────
# Test suites
# ─────────────────────────────────────────────────────────────────────────────

def run_suite(
    suite_id: int,
    name: str,
    setting_file: str,
    rules: list[dict],
    orchestrator: str,
    gitea: GiteaClient,
    gitea_url: str,
    extra_fn=None,
    envs: tuple[str, ...] = ("main", "default"),
) -> SuiteResult:
    rule = rules[0]
    datasource = rule["datasource"]
    tenant = rule.get("tenant_id", DEMO_TENANT)
    result = SuiteResult(suite_id, name, setting_file, datasource)
    banner(f"Suite {suite_id:02d}: {name}")

    try:
        # What the suite finds in the store is what it wrote: start from an empty destination.
        for r in rules:
            reset_destination(r, envs)

        # The suite's rules go to the tenant's schema repository. The commit they land at is what the
        # warm-up has to hold and what every task of the suite has to report having validated against.
        result.schema_commit = gitea.push_bundle(rules)
        commit_sha = gitea.get_head_sha(CONFIG_REPO)
        result.add_check("Gitea commit SHA resolved", commit_sha != "0" * 40, commit_sha[:12])

        # The orchestrator fetches the schemas afresh (and forgets the tenant's cached rules) so the bundle
        # just pushed is the one used; it says which commit it now holds.
        warmed = warm_schema(orchestrator, tenant)
        result.add_check("Schema registry warmed at the pushed commit",
                         warmed["schema_commit"] == result.schema_commit and warmed["rules_loaded"] > 0,
                         f"rules={warmed['rules_loaded']} holds={warmed['schema_commit'][:12] or '(none)'} "
                         f"pushed={result.schema_commit[:12]}")

        # Extra pre-test hook
        if extra_fn:
            extra_fn(result, rule, orchestrator, gitea_url, commit_sha, tenant, datasource)
        else:
            _default_etl_check(result, rule, orchestrator, gitea_url, commit_sha, tenant, datasource)

        result.finish("pass" if all(c["passed"] for c in result.checks) else "fail")

    except Exception as exc:
        result.error = traceback.format_exc()
        err(f"Suite {suite_id} raised exception: {exc}")
        result.finish("fail")

    colour_code = colour.GREEN if result.status == "pass" else colour.RED
    print(f"\n  {colour_code}→ Suite {suite_id:02d} {result.status.upper()} "
          f"({result.duration_ms:.0f} ms){colour.NC}")
    return result


def _default_etl_check(result, rule, orchestrator, gitea_url, commit_sha, tenant, datasource,
                       heal_may_win: bool = False):
    outcome = sync_and_wait(result, orchestrator, datasource, tenant, commit_sha, gitea_url,
                            heal_may_win=heal_may_win)

    verifier = SINK_VERIFIERS.get(datasource)
    if verifier:
        verifier(rule, result)
    else:
        result.add_check(f"Verifier for '{datasource}'", False, "no verifier registered")
    return outcome


def _variant(rules: list[dict], **changes) -> list[dict]:
    """A copy of *rules* (never the shared ones) with the first rule's options changed: how a suite gets a
    destination of its own, so what it finds in the store is what it wrote."""
    out = json.loads(json.dumps(rules))
    out[0].update(changes)
    return out


def _mongo_collection(rule: dict) -> str:
    tpl = rule.get("destination_template", "")
    env = rule.get("branch", "main").replace("/", "_")
    return tpl.format(tenant=rule.get("tenant_id", DEMO_TENANT), env=env) if tpl else rule.get("collection", "variables")


def verify_mongo_untouched(rule: dict, result: SuiteResult, what: str) -> None:
    """The rule's collection holds no document (or does not exist): nothing was written there."""
    if not HAS_MONGO:
        result.add_check("pymongo available", False, "not installed")
        return
    col_name = _mongo_collection(rule)
    try:
        client = MongoClient(rule.get("mongo_uri", "mongodb://mongo:27017"), serverSelectionTimeoutMS=5000)
        db = client[rule.get("database", "vartrack")]
        count = db[col_name].count_documents({}) if col_name in db.list_collection_names() else 0
        result.add_check(f"{what}: '{col_name}' has 0 documents", count == 0, f"count={count}")
        client.close()
    except Exception as exc:
        result.add_check(f"{what}: MongoDB check", False, _exc_type(exc))


# ─────────────────────────────────────────────────────────────────────────────
# Suite definitions (27 total)
# ─────────────────────────────────────────────────────────────────────────────

def suite_01_mongo_doc_basic(orchestrator, gitea, gitea_url, rules):
    """MongoDB STRATEGY_DOCUMENT: the file as one nested document."""
    return run_suite(1, "MongoDB document write (STRATEGY_DOCUMENT)",
                     "12_mongo_document_strategy.json", rules, orchestrator, gitea, gitea_url)


def suite_02_mongo_doc_prune(orchestrator, gitea, gitea_url, rules):
    """MongoDB: prune=true removes stale keys on second push."""
    def _fn(result, rule, orchestrator, gitea_url, commit_sha, tenant, datasource):
        # First push
        _default_etl_check(result, rule, orchestrator, gitea_url, commit_sha, tenant, datasource)
        # Second push (idempotent) — confirms prune doesn't wipe valid keys
        sha2 = gitea.get_head_sha(CONFIG_REPO)
        task_id = trigger_webhook(orchestrator, datasource, tenant, sha2, gitea_url)
        result.add_check("Second push: Webhook accepted (task_id returned)", task_id is not None, str(task_id))
        if task_id:
            check_already_applied(result, wait_for_task(orchestrator, task_id), sha2, "Second push: ")
        verify_mongo(rule, result)

    return run_suite(2, "MongoDB prune idempotency",
                     "01_mongo_document.json", rules, orchestrator, gitea, gitea_url, extra_fn=_fn)


def suite_03_mongo_file_strategy(orchestrator, gitea, gitea_url, rules):
    """MongoDB STRATEGY_FILE stores whole file document, not a document per key."""
    return run_suite(3, "MongoDB STRATEGY_FILE snapshot",
                     "02_mongo_file.json", rules, orchestrator, gitea, gitea_url)


def suite_04_mongo_dry_run(orchestrator, gitea, gitea_url, rules):
    """MongoDB: a dry run reports the sync the push would run, and writes nothing."""
    own = _variant(rules, destination_template="e2e-dry-run-{env}")

    def _fn(result, rule, orchestrator, gitea_url, commit_sha, tenant, datasource):
        check_dry_run(result, rule, orchestrator, gitea_url, commit_sha, tenant, datasource)
        # The dry run has finished (the endpoint waited for its task): nothing it could write is pending.
        verify_mongo_untouched(rule, result, "Dry run wrote nothing")

    return run_suite(4, "MongoDB dry-run (no write)",
                     "01_mongo_document.json", own, orchestrator, gitea, gitea_url, extra_fn=_fn)


def suite_05_zk_slash_write(orchestrator, gitea, gitea_url, rules):
    """ZooKeeper slash key_format — znodes written under destination_template path."""
    return run_suite(5, "ZooKeeper slash key_format write",
                     "03_zk_slash.json", rules, orchestrator, gitea, gitea_url)


def suite_06_zk_destination_template(orchestrator, gitea, gitea_url, rules):
    """ZooKeeper: destination_template — one representative template substitution test."""
    modified = json.loads(json.dumps(rules))
    modified[0]["destination_template"] = "/custom/{tenant}/cfg"
    return run_suite(6, "ZooKeeper custom destination_template path",
                     "03_zk_slash.json", modified, orchestrator, gitea, gitea_url)


def suite_07_redis_hash_write(orchestrator, gitea, gitea_url, rules):
    """Redis HASH data structure write."""
    return run_suite(7, "Redis HASH write",
                     "05_redis_hash.json", rules, orchestrator, gitea, gitea_url)


def suite_08_redis_string_write(orchestrator, gitea, gitea_url, rules):
    """Redis STRING key-value write."""
    return run_suite(8, "Redis STRING write",
                     "06_redis_string.json", rules, orchestrator, gitea, gitea_url)


def suite_09_linux_server_write(orchestrator, gitea, gitea_url, rules):
    """Linux server SSH file write via destination_template path."""
    return run_suite(9, "Linux server SSH file write",
                     "07_linux_server.json", rules, orchestrator, gitea, gitea_url)


def suite_10_s3_write(orchestrator, gitea, gitea_url, rules):
    """S3 (MinIO): objects written under destination_template prefix."""
    return run_suite(10, "S3/MinIO write",
                     "08_s3_minio.json", rules, orchestrator, gitea, gitea_url)


def suite_11_multi_sink_parallel(orchestrator, gitea, gitea_url,
                                  mongo_rules, zk_rules, redis_rules):
    """All three main sinks triggered at once; each task is waited for, and each sink has its own output."""
    mongo_rules = _variant(mongo_rules, destination_template="e2e-parallel-{env}")
    # (this rule does not map the branch to an environment, so its path ends in "default", as its settings file does)
    zk_rules = _variant(zk_rules, destination_template="/e2e-parallel/{tenant}/default")
    redis_rules = _variant(redis_rules, destination_template="e2e-parallel:{env}:config")
    result = SuiteResult(11, "Multi-sink parallel webhooks (mongo + zk + redis)",
                         "mixed", "multi")
    banner("Suite 11: Multi-sink parallel webhooks")
    try:
        for r in mongo_rules + zk_rules + redis_rules:
            reset_destination(r)
        result.schema_commit = gitea.push_bundle(mongo_rules + zk_rules + redis_rules)
        commit_sha = gitea.get_head_sha(CONFIG_REPO)
        warmed = warm_schema(orchestrator, DEMO_TENANT)
        result.add_check("Schema registry warmed at the pushed commit",
                         warmed["schema_commit"] == result.schema_commit and warmed["rules_loaded"] > 0,
                         f"rules={warmed['rules_loaded']} holds={warmed['schema_commit'][:12] or '(none)'} "
                         f"pushed={result.schema_commit[:12]}")

        started = []
        for ds, rules in [("mongo", mongo_rules), ("zookeeper", zk_rules), (redis_rules[0]["datasource"], redis_rules)]:
            tenant = rules[0].get("tenant_id", DEMO_TENANT)
            tid = trigger_webhook(orchestrator, ds, tenant, commit_sha, gitea_url)
            result.add_check(f"Webhook sent to {ds}", tid is not None, str(tid))
            if tid:
                started.append((ds, tid))

        # All three are running at once; each is waited for by its own task.
        for ds, tid in started:
            check_synced(result, wait_for_task(orchestrator, tid), label=f"{ds}: ")

        verify_mongo(mongo_rules[0], result)
        verify_zookeeper(zk_rules[0], result)
        verify_redis(redis_rules[0], result)

        result.finish("pass" if all(c["passed"] for c in result.checks) else "fail")
    except Exception as exc:
        result.error = traceback.format_exc()
        err(f"Suite 11 raised exception: {exc}")
        result.finish("fail")

    colour_code = colour.GREEN if result.status == "pass" else colour.RED
    print(f"\n  {colour_code}→ Suite 11 {result.status.upper()} ({result.duration_ms:.0f} ms){colour.NC}")
    return result


def suite_12_health_and_metrics(orchestrator, gitea, gitea_url, _rules):
    """Orchestrator health + metrics endpoints reachable."""
    result = SuiteResult(12, "Orchestrator health & metrics endpoints",
                         "n/a", "http")
    banner("Suite 12: Health & metrics")
    try:
        r = _client(orchestrator).get("/v1/health", timeout=5)
        result.add_check("/v1/health returns 200", r.status_code == 200, str(r.status_code))

        r2 = _client(orchestrator).get("/metrics", timeout=5)
        result.add_check("/metrics returns 200", r2.status_code == 200, str(r2.status_code))
        if r2.ok:
            has_celery = "celery" in r2.text.lower() or "task" in r2.text.lower()
            result.add_check("/metrics contains task metrics", has_celery)

        r3 = _client(orchestrator).get("/docs", timeout=5)
        result.add_check("/docs (OpenAPI) reachable", r3.status_code == 200)

        result.finish("pass" if all(c["passed"] for c in result.checks) else "fail")
    except Exception:
        result.error = traceback.format_exc()
        result.finish("fail")

    colour_code = colour.GREEN if result.status == "pass" else colour.RED
    print(f"\n  {colour_code}→ Suite 12 {result.status.upper()} ({result.duration_ms:.0f} ms){colour.NC}")
    return result


def suite_13_cue_schema_valid(orchestrator, gitea, gitea_url, rules):
    """CUE schema present — valid config passes validation and writes to MongoDB."""
    own = _variant(rules, destination_template="e2e-cue-valid-{env}")

    def _fn(result, rule, orchestrator, gitea_url, commit_sha, tenant, datasource):
        sync_and_wait(result, orchestrator, datasource, tenant, commit_sha, gitea_url, heal_may_win=True)
        verify_mongo(rule, result)
        if HAS_MONGO:
            try:
                col_name = _mongo_collection(rule)
                client = MongoClient(rule.get("mongo_uri", "mongodb://mongo:27017"),
                                     serverSelectionTimeoutMS=5000)
                db = client[rule.get("database", "vartrack")]
                found, level = mongo_value(db, col_name, "observability.log_level")
                if found:
                    val = str(level)
                    result.add_check(f"CUE validated log_level='{val}' (allowed by schema)",
                                     val in ("DEBUG", "INFO", "WARN", "ERROR"), val)
                else:
                    result.add_check("observability.log_level found", False,
                                     "key not written to collection")
                client.close()
            except Exception as exc:
                result.add_check("CUE log_level check", False, _exc_type(exc))

    return run_suite(13, "CUE schema validation (valid config passes)",
                     "01_mongo_document.json", own, orchestrator, gitea, gitea_url, extra_fn=_fn)


def suite_14_vault_secret_injection(orchestrator, gitea, gitea_url, rules):
    """Vault @secret fields resolved before writing to MongoDB."""
    def _fn(result, rule, orchestrator, gitea_url, commit_sha, tenant, datasource):
        sync_and_wait(result, orchestrator, datasource, tenant, commit_sha, gitea_url)
        verify_vault(rule, result)

    return run_suite(14, "Vault secret injection → MongoDB",
                     "09_vault_mongo.json", rules, orchestrator, gitea, gitea_url, extra_fn=_fn)


def suite_15_cue_strict_reject(orchestrator, gitea, gitea_url, rules,
                                bad_config: bytes, orig_config: bytes):
    """CUE strict_validation=true rejects invalid log_level — the task FAILS naming it, and nothing is written.

    The invalid config is pushed before the strict rule is: while the rule exists, the config repository
    never holds a valid file for a self-heal to sync into the collection the suite then expects empty."""
    try:
        bad_sha = gitea.push_config_file(bad_config, "e2e: invalid log_level for CUE strict test")
    except Exception:
        failed = SuiteResult(15, "CUE strict_validation rejects invalid config", "10_cue_strict_mongo.json",
                             rules[0]["datasource"])
        failed.error = traceback.format_exc()
        failed.add_check("The invalid config was pushed", False, "see the suite's error")
        failed.finish("fail")
        return failed

    def _fn(result, rule, orchestrator, gitea_url, commit_sha, tenant, datasource):
        task_id = trigger_webhook(orchestrator, datasource, tenant, bad_sha, gitea_url)
        result.add_check("Webhook accepted (task_id returned)", task_id is not None, str(task_id))
        if task_id:
            result.task_id = task_id
            # The task is finished when it says so: only then is "nothing written" a fact.
            outcome = wait_for_task(orchestrator, task_id)
            check_rejected(result, outcome, "strict_validation")
            if outcome.finished:
                # The bad file also has a number out of the schema's range (database.max_connections: int & <=1000),
                # which the quoted "5000" in the file is checked as: the failure names it with its value.
                said = outcome.message + " ".join(str(f.get("error", "")) for f in outcome.files)
                result.add_check("The failure names the number out of range (database.max_connections = \"5000\")",
                                 'database.max_connections = "5000"' in said, said[:300])
        verify_mongo_untouched(rule, result, "CUE strict reject (write blocked)")

    try:
        return run_suite(15, "CUE strict_validation rejects invalid config",
                         "10_cue_strict_mongo.json", rules, orchestrator, gitea, gitea_url, extra_fn=_fn)
    finally:
        gitea.push_config_file(orig_config, "e2e: restore valid config after strict test")


def suite_16_dual_mongo_secret(orchestrator, gitea, gitea_url, dual_rules):
    """Dual MongoDB (mongo-primary + mongo-dr) — both receive @secret injection from Vault."""
    result = SuiteResult(16, "Dual MongoDB (primary + DR) with @secret injection",
                         "11_dual_mongo_secret.json", "mongo-primary+mongo-dr")
    banner("Suite 16: Dual MongoDB datasources with @secret injection")
    try:
        for r in dual_rules:
            reset_destination(r)
        result.schema_commit = gitea.push_bundle(dual_rules)
        commit_sha = gitea.get_head_sha(CONFIG_REPO)
        result.add_check("Gitea commit SHA resolved", commit_sha != "0" * 40, commit_sha[:12])

        tenant = dual_rules[0].get("tenant_id", DEMO_TENANT)
        warmed = warm_schema(orchestrator, tenant)
        result.add_check("Schema registry warmed at the pushed commit",
                         warmed["schema_commit"] == result.schema_commit and warmed["rules_loaded"] > 0,
                         f"rules={warmed['rules_loaded']} holds={warmed['schema_commit'][:12] or '(none)'} "
                         f"pushed={result.schema_commit[:12]}")

        started = []
        for rule in dual_rules:
            ds = rule["datasource"]
            tid = trigger_webhook(orchestrator, ds, tenant, commit_sha, gitea_url)
            result.add_check(f"Webhook accepted for {ds}", tid is not None, str(tid))
            if tid:
                started.append((ds, tid))

        for ds, tid in started:
            check_synced(result, wait_for_task(orchestrator, tid), label=f"{ds}: ")

        for rule in dual_rules:
            verify_vault(rule, result)

        result.finish("pass" if all(c["passed"] for c in result.checks) else "fail")
    except Exception as exc:
        result.error = traceback.format_exc()
        err(f"Suite 16 raised exception: {exc}")
        result.finish("fail")

    colour_code = colour.GREEN if result.status == "pass" else colour.RED
    print(f"\n  {colour_code}→ Suite 16 {result.status.upper()} ({result.duration_ms:.0f} ms){colour.NC}")
    return result


# ─────────────────────────────────────────────────────────────────────────────
# Suites 17-22 (extended coverage)
# ─────────────────────────────────────────────────────────────────────────────

def suite_17_self_heal_drift(orchestrator, gitea, gitea_url, rules):
    """Drift: corrupt a value in MongoDB directly, sync again (the web UI's Sync, which writes a commit again where a
    redelivered webhook does not), verify the value is restored."""
    own = _variant(rules, destination_template="e2e-self-heal-{env}")

    def _fn(result, rule, orchestrator, gitea_url, commit_sha, tenant, datasource):
        # First, do a normal write so there is something to corrupt.
        first = _default_etl_check(result, rule, orchestrator, gitea_url, commit_sha, tenant, datasource)
        env = first.files[0].get("env", "") if first and first.files else ""

        if not HAS_MONGO:
            result.add_check("pymongo available (self-heal)", False, "not installed")
            return

        uri       = rule.get("mongo_uri", "mongodb://mongo:27017")
        db_name   = rule.get("database", "vartrack")
        tenant_id = rule.get("tenant_id", DEMO_TENANT)
        col_name  = _mongo_collection(rule)

        try:
            client = MongoClient(uri, serverSelectionTimeoutMS=5000)
            db     = client[db_name]
            # Corrupt one key directly in the collection: its own document under STRATEGY_KEY_VALUE, else the value
            # nested under `data` in the environment's document.
            update_res = db[col_name].update_one(
                {"key": {"$exists": True}},
                {"$set": {"value": "__DRIFT_INJECTED__"}},
            )
            if update_res.modified_count == 0:
                update_res = db[col_name].update_one(
                    {"data.observability.log_level": {"$exists": True}},
                    {"$set": {"data.observability.log_level": "__DRIFT_INJECTED__"}},
                )
            corrupted = update_res.modified_count > 0
            result.add_check("Drift injected into MongoDB", corrupted,
                             f"modified={update_res.modified_count}")
            client.close()
        except Exception as exc:
            result.add_check("Drift injection", False, _exc_type(exc))
            return

        # A sync writes Git's value over the injected one. It is waited for by its task, not by a pause.
        ui_sync(result, orchestrator, gitea_url, datasource, env, label="Heal: ")

        # Verify the corrupted key no longer has the injected value.
        try:
            client = MongoClient(uri, serverSelectionTimeoutMS=5000)
            db     = client[db_name]
            drifted = (db[col_name].find_one({"value": "__DRIFT_INJECTED__"})
                       or db[col_name].find_one({"data.observability.log_level": "__DRIFT_INJECTED__"}))
            result.add_check("Drift value removed (self-heal worked)", drifted is None,
                             "still present" if drifted else "cleared")
            client.close()
        except Exception as exc:
            result.add_check("Post-heal MongoDB check", False, _exc_type(exc))

    return run_suite(17, "Drift: a sync puts Git's value back",
                     "01_mongo_document.json", own, orchestrator, gitea, gitea_url, extra_fn=_fn)


def suite_18_unsigned_calls_refused(orchestrator, gitea, gitea_url, rules):
    """The orchestrator refuses a call that is not signed properly, and a refused call changes nothing.

    With internal authentication on, every route but the health probes needs a valid grant (a signed token
    the gateway mints and the orchestrator verifies). This suite sends each kind of route the callers it must
    turn away (no credential, the wrong scheme, a forged signature, an expired grant, a grant for another
    service, for another datasource, for another tenant) and the one it must accept. It checks the exact
    status and message of each, so a call refused for the wrong reason does not pass, and afterwards that
    none of the refused calls left a task behind. The gateway's own HMAC check on a platform's webhook is
    not what runs here: it needs the gateway in production mode, and is covered by the gateway's tests."""
    result = SuiteResult(18, "Unsigned or forged calls to the orchestrator are refused",
                         "n/a", "orchestrator")
    banner("Suite 18: Unsigned or forged calls are refused")
    try:
        client = _client(orchestrator)
        if not client.secret:
            result.add_check("The orchestrator runs with internal authentication on", False,
                             "INTERNAL_AUTH_SECRET is not set: it runs open, so nothing can be refused")
            result.finish("fail")
            colour_code = colour.RED
            print(f"\n  {colour_code}→ Suite 18 FAIL ({result.duration_ms:.0f} ms){colour.NC}")
            return result

        datasource = rules[0]["datasource"]
        other_datasource = "zookeeper" if datasource != "zookeeper" else "mongo"
        real_sha = gitea.get_head_sha(CONFIG_REPO)
        refused_sha = "0123456789abcdef0123456789abcdef01234567"     # a push no refused call may queue
        task_probe = str(uuid.uuid4())

        def push(sha: str) -> dict:
            return {
                "ref": "refs/heads/main", "before": "0" * 40, "after": sha,
                "repository": {
                    "name": CONFIG_REPO, "full_name": f"{GITEA_ORG}/{CONFIG_REPO}",
                    "owner": {"name": GITEA_ORG, "login": GITEA_ORG},
                    "clone_url": f"{gitea_url}/{GITEA_ORG}/{CONFIG_REPO}.git",
                    "html_url": f"{gitea_url}/{GITEA_ORG}/{CONFIG_REPO}", "default_branch": "main",
                },
                "pusher": {"name": "e2e-runner", "email": "e2e@vartrack.local"},
                "commits": [{"id": sha, "message": "unsigned-call", "added": [CONFIG_FILE],
                             "removed": [], "modified": []}],
                "head_commit": {"id": sha, "message": "unsigned-call", "added": [CONFIG_FILE],
                                "removed": [], "modified": []},
            }

        GRANT_ONLY = "a signed grant is required"
        EITHER = "a signed grant or a signed-in session is required"   # /v1/tasks takes a grant or a session
        json_headers = {"Content-Type": "application/json", "X-Gitea-Event": "push"}

        # route: (label, method, path, body for a refused call, body for the control, grant datasource, message kind)
        routes = [
            ("webhook", "POST", f"/v1/webhooks/{datasource}", push(refused_sha), push(real_sha), datasource, GRANT_ONLY),
            ("dry-run", "POST", f"/v1/webhooks/{datasource}/dry-run", push(refused_sha), push(real_sha),
             datasource, GRANT_ONLY),
            ("schema warm-up", "POST", f"/v1/tenants/{DEMO_TENANT}/schemas/warm", None, None, "", GRANT_ONLY),
            ("task status", "GET", f"/v1/tasks/{task_probe}", None, None, "", EITHER),
            ("metrics", "GET", "/metrics", None, None, "", GRANT_ONLY),
        ]

        other_key = "another-secret-another-secret-0123456789"
        callers = [
            # name, headers for the call, the refusal's message for a grant-only route
            ("no credential", lambda ds: {}, GRANT_ONLY),
            ("a Basic header", lambda ds: {"Authorization": "Basic " + base64.b64encode(b"admin:admin").decode()},
             GRANT_ONLY),
            ("a grant signed with another key",
             lambda ds: {"Authorization": f"Bearer {client.grant(datasource=ds, secret=other_key)}"},
             "invalid grant: invalid signature"),
            ("an expired grant",
             lambda ds: {"Authorization": f"Bearer {client.grant(datasource=ds, now=time.time() - 3600)}"},
             "invalid grant: token has expired"),
            ("a grant for another service (watch)",
             lambda ds: {"Authorization": f"Bearer {client.grant(datasource=ds, audience='watch')}"},
             "invalid grant: wrong audience"),
        ]

        def detail_of(resp) -> str:
            try:
                return str(resp.json().get("detail", ""))
            except Exception:
                return resp.text[:120]

        for label, method, path, bad_body, good_body, grant_ds, kind in routes:
            for caller, make_headers, message in callers:
                want = EITHER if kind == EITHER else message
                kw = {"json": bad_body} if bad_body is not None else {}
                resp = client.raw(method, path, headers={**json_headers, **make_headers(grant_ds)}, **kw)
                got = detail_of(resp)
                result.add_check(f"{label}: {caller} → 401",
                                 resp.status_code == 401 and want in got and "task_id" not in resp.text,
                                 f"status={resp.status_code} detail={got!r}")

        # a valid grant that is for another datasource / another tenant is refused with 403
        for label, method, path, body, grant_kw, want in [
            ("webhook", "POST", f"/v1/webhooks/{datasource}", push(refused_sha),
             {"datasource": other_datasource}, "the grant was issued for another datasource"),
            ("dry-run", "POST", f"/v1/webhooks/{datasource}/dry-run", push(refused_sha),
             {"datasource": other_datasource}, "the grant was issued for another datasource"),
            ("schema warm-up", "POST", f"/v1/tenants/{DEMO_TENANT}/schemas/warm", None,
             {"tenant": "payments"}, "the grant was issued for another tenant"),
        ]:
            headers = {**json_headers, "Authorization": f"Bearer {client.grant(**grant_kw)}"}
            kw = {"json": body} if body is not None else {}
            resp = client.raw(method, path, headers=headers, **kw)
            got = detail_of(resp)
            what = "datasource" if "datasource" in grant_kw else "tenant"
            result.add_check(f"{label}: a valid grant for another {what} → 403",
                             resp.status_code == 403 and want in got and "task_id" not in resp.text,
                             f"status={resp.status_code} detail={got!r}")

        # the control: the same calls, signed for exactly what they do, are accepted
        control_task = None
        for label, method, path, bad_body, good_body, grant_ds, kind in routes:
            kw = {"json": good_body} if good_body is not None else {}
            resp = client.raw(method, path, headers={**json_headers, **client.headers(grant_ds)}, **kw)
            accepted = resp.status_code == 200
            if label == "webhook" and accepted:
                control_task = resp.json().get("task_id")
                accepted = bool(control_task)
            result.add_check(f"{label}: a valid grant for this call → 200", accepted,
                             f"status={resp.status_code}")
        result.task_id = control_task

        # nothing a refused call carried was queued, and the task list can see what is queued
        # (the UI API takes a session, since the bundle has a ui block: sign in as the admin, as a person would)
        listing = ui_session(client, gitea_url).get(f"{client}/v1/ui/tasks", params={"limit": 500}, timeout=10)
        tasks = listing.json().get("tasks", []) if listing.ok else []
        seen = {t.get("revision") for t in tasks}
        result.add_check("The task list is readable", listing.ok, f"status={listing.status_code}")
        result.add_check("No refused call left a task behind", refused_sha not in seen,
                         f"{len(tasks)} task(s) listed")
        result.add_check("The accepted control call is in the task list",
                         control_task is not None and any(t.get("taskId") == control_task for t in tasks),
                         str(control_task))
        if control_task:
            # The control call queued a real sync: wait for it, so the next suite starts with nothing running.
            outcome = wait_for_task(client, control_task)
            result.add_check("The accepted control call's task finished SUCCEEDED",
                             outcome.state == "SUCCEEDED", outcome.said())

        result.finish("pass" if all(c["passed"] for c in result.checks) else "fail")
    except Exception as exc:
        result.error = traceback.format_exc()
        err(f"Suite 18 raised exception: {_exc_type(exc)}")
        result.finish("fail")

    colour_code = colour.GREEN if result.status == "pass" else colour.RED
    print(f"\n  {colour_code}→ Suite 18 {result.status.upper()} ({result.duration_ms:.0f} ms){colour.NC}")
    return result


def suite_19_redis_dry_run(orchestrator, gitea, gitea_url, rules):
    """Redis dry-run must not write any keys."""
    own = _variant(rules, destination_template="e2e-dry-run:{env}:config")

    def _fn(result, rule, orchestrator, gitea_url, commit_sha, tenant, datasource):
        if not HAS_REDIS:
            result.add_check("redis-py available", False, "not installed")
            return

        host = rule.get("redis_host", "redis")
        port = int(rule.get("redis_port", 6379))
        db   = int(rule.get("redis_db", 0))
        dest_tpl = rule.get("destination_template", "")
        prefix   = dest_tpl.format(tenant=tenant, env="main") if dest_tpl else f"{tenant}:default"

        # Keys under this suite's own prefix before the dry run: none.
        try:
            r = redis_lib.Redis(host=host, port=port, db=db, socket_timeout=5, decode_responses=True)
            before_keys = len(r.keys(f"{prefix}*"))
            r.close()
        except Exception as exc:
            result.add_check("Redis pre-check", False, _exc_type(exc))
            return

        # The dry run has finished when this returns (the endpoint waits for its task).
        check_dry_run(result, rule, orchestrator, gitea_url, commit_sha, tenant, datasource)

        # Verify no keys were written.
        try:
            r = redis_lib.Redis(host=host, port=port, db=db, socket_timeout=5, decode_responses=True)
            after_keys = len(r.keys(f"{prefix}*"))
            r.close()
            result.add_check("Redis key count unchanged after dry-run",
                             after_keys == before_keys,
                             f"before={before_keys} after={after_keys}")
            result.add_check(f"No key under the dry run's own prefix '{prefix}'", after_keys == 0,
                             f"found {after_keys} key(s)")
        except Exception as exc:
            result.add_check("Redis post-check", False, _exc_type(exc))

    return run_suite(19, "Redis dry-run (no write)",
                     "05_redis_hash.json", own, orchestrator, gitea, gitea_url, extra_fn=_fn)


def suite_20_branch_map(orchestrator, gitea, gitea_url, rules):
    """branch_map: push from 'develop' branch → writes to 'staging' collection."""
    def _fn(result, rule, orchestrator, gitea_url, commit_sha, tenant, datasource):
        develop_payload = {
            "ref": "refs/heads/develop",
            "before": "0" * 40,
            "after": commit_sha,
            "repository": {
                "name": CONFIG_REPO,
                "full_name": f"{GITEA_ORG}/{CONFIG_REPO}",
                "owner": {"name": GITEA_ORG, "login": GITEA_ORG},
                "clone_url": f"{gitea_url}/{GITEA_ORG}/{CONFIG_REPO}.git",
                "html_url":  f"{gitea_url}/{GITEA_ORG}/{CONFIG_REPO}",
                "default_branch": "main",
            },
            "pusher": {"name": "e2e-runner", "email": "e2e@vartrack.local"},
            "commits": [{"id": commit_sha, "message": "branch-map test",
                         "added": [CONFIG_FILE], "removed": [], "modified": []}],
            "head_commit": {"id": commit_sha, "message": "branch-map test",
                            "added": [CONFIG_FILE], "removed": [], "modified": []},
        }
        resp = _client(orchestrator).post(
            f"/v1/webhooks/{datasource}",
            datasource=datasource,
            json=develop_payload,
            headers={"Content-Type": "application/json", "X-Gitea-Event": "push"},
        )
        task_id = resp.json().get("task_id") if resp.ok else None
        result.add_check("Develop-branch webhook accepted", task_id is not None, str(task_id))
        result.task_id = task_id
        if task_id:
            check_synced(result, wait_for_task(orchestrator, task_id))

        if not HAS_MONGO:
            result.add_check("pymongo available", False, "not installed")
            return

        dest_tpl  = rule.get("destination_template", "")
        uri       = rule.get("mongo_uri", "mongodb://mongo:27017")
        db_name   = rule.get("database", "vartrack")
        branch_map = rule.get("branch_map", {})
        staging_env = branch_map.get("develop", "staging")
        col_name  = dest_tpl.format(tenant=tenant, env=staging_env) if dest_tpl else f"{staging_env}-config"

        try:
            client = MongoClient(uri, serverSelectionTimeoutMS=5000)
            db = client[db_name]
            count = db[col_name].count_documents({}) if col_name in db.list_collection_names() else 0
            result.add_check(f"Staging collection '{col_name}' has documents",
                             count > 0, f"count={count}")
            client.close()
        except Exception as exc:
            result.add_check("MongoDB staging check", False, _exc_type(exc))

    # The develop branch has to exist for the orchestrator to clone it, and the
    # rule has to map it to staging.
    gitea.ensure_branch(CONFIG_REPO, "develop")
    mapped = json.loads(json.dumps(rules))
    mapped[0]["branch_map"] = {"develop": "staging"}
    return run_suite(20, "branch_map: develop → staging collection",
                     "01_mongo_document.json", mapped, orchestrator, gitea, gitea_url, extra_fn=_fn,
                     envs=("staging",))


def suite_21_structured_prune(orchestrator, gitea, gitea_url, rules):
    """Structured prune config: prune: {enabled: true, dry_run: false}."""
    # Structured prune config, and a destination of its own, in the rules copy.
    modified = _variant(rules, destination_template="e2e-structured-prune-{env}",
                        prune={"enabled": True, "dry_run": False})

    def _fn(result, rule, orchestrator, gitea_url, commit_sha, tenant, datasource):
        # First write.
        _default_etl_check(result, rule, orchestrator, gitea_url, commit_sha, tenant, datasource, heal_may_win=True)

        # Second write — confirms prune doesn't corrupt existing data.
        r = redis_lib.Redis(host="redis", port=6379, db=0, socket_timeout=5, decode_responses=True)
        try:
            forget_applied(r, datasource)          # or the second push would find its commit applied
        finally:
            r.close()
        sha2 = gitea.get_head_sha(CONFIG_REPO)
        sync_and_wait(result, orchestrator, datasource, tenant, sha2, gitea_url,
                      label="Second push (structured prune): ", heal_may_win=True)
        verify_mongo(rule, result)

    return run_suite(21, "Structured prune config",
                     "01_mongo_document.json", modified, orchestrator, gitea, gitea_url, extra_fn=_fn)


def suite_22_task_status_polling(orchestrator, gitea, gitea_url, rules):
    """Trigger a webhook then poll /v1/tasks/{task_id} until the task reports it has finished."""
    own = _variant(rules, destination_template="e2e-task-status-{env}")

    def _fn(result, rule, orchestrator, gitea_url, commit_sha, tenant, datasource):
        task_id = trigger_webhook(orchestrator, datasource, tenant, commit_sha, gitea_url)
        result.add_check("Webhook accepted (task_id returned)", task_id is not None, str(task_id))
        result.task_id = task_id
        if not task_id:
            return

        # Polling is the point of this suite: the endpoint answers PENDING / PROGRESS until the task has
        # a result, and the result's own state (not Celery's) says whether the sync succeeded.
        outcome = wait_for_task(orchestrator, task_id)
        result.add_check("Task reached a terminal state via polling", outcome.finished, outcome.said())
        check_synced(result, outcome)
        verify_mongo(rule, result)

    return run_suite(22, "Task status polling until terminal",
                     "01_mongo_document.json", own, orchestrator, gitea, gitea_url, extra_fn=_fn)


def _schema_map_documents(rule: dict) -> dict[str, dict]:
    """The documents the schema_map suite's rule wrote, by the file they hold (an empty dict when none)."""
    client = MongoClient(rule.get("mongo_uri", "mongodb://mongo:27017"), serverSelectionTimeoutMS=5000)
    try:
        col = client[rule.get("database", "vartrack")][rule["destination_template"]]
        return {d["_vt_file"]: d for d in col.find({}, {"_id": 0}) if "_vt_file" in d}
    finally:
        client.close()


def suite_23_schema_map(orchestrator, gitea, gitea_url, rules,
                        schemas_dir: str = "/e2e/schemas/cue/teams"):
    """schema_map: one file name in two folders, each checked by its own schema; a mapping to a schema the
    schema repository does not have fails the file naming it, strict_validation or not, and writes nothing."""
    folders = {"team-a": "team-a/app-settings.yaml", "team-b": "team-b/app-settings.yaml"}
    schemas = {"team-a": "teams/team-a.cue", "team-b": "teams/team-b.cue"}
    own = _variant(rules, destination_template="e2e-schema-map", branch_as_env=False, strict_validation=True,
                   file_path_map=folders,
                   schema_map=[{"match": "team-a/**", "schema": schemas["team-a"]},
                               {"match": "team-b/**", "schema": schemas["team-b"]}])
    own[0].pop("file_name", None)       # two files, found by path: file_path_map

    def _fn(result, rule, orchestrator, gitea_url, commit_sha, tenant, datasource):
        # One name, two folders, two schemas: each file passes only the schema of its own folder.
        sha = gitea.get_head_sha(CONFIG_REPO)
        outcome = sync_and_wait(result, orchestrator, datasource, tenant, sha, gitea_url)
        if outcome is not None and outcome.finished:
            by_file = {f.get("file"): f for f in outcome.files}
            for team, path in folders.items():
                f = by_file.get(path, {})
                result.add_check(f"{path} was checked by {schemas[team]} (schema_map)",
                                 (f.get("validation"), f.get("schema"), f.get("schema_source"))
                                 == ("ok", schemas[team], f"schema_map[{list(folders).index(team)}]"),
                                 f"{f.get('validation')} {f.get('schema')} {f.get('schema_source')}")
        if HAS_MONGO:
            docs = _schema_map_documents(rule)
            result.add_check("Both files were written, one document each", sorted(docs) == sorted(folders.values()),
                             ", ".join(sorted(docs)) or "(none)")
            result.add_check("Each document holds its own folder's data",
                             all((docs.get(path) or {}).get("data", {}).get("owner") == team
                                 for team, path in folders.items()),
                             str({p: (d.get("data") or {}).get("owner") for p, d in docs.items()}))

        # A mapping to a schema nobody pushed fails that file, naming the entry, the schema and the commit.
        missing = _variant(own, schema_map=[{"match": "team-a/**", "schema": schemas["team-a"]},
                                            {"match": "team-b/**", "schema": "teams/nowhere.cue"}],
                           strict_validation=False)
        missing[0].pop("file_name", None)
        reset_destination(missing[0], ("team-a", "team-b"))
        result.schema_commit = gitea.push_bundle(missing)
        warmed = warm_schema(orchestrator, tenant)
        result.add_check("Schema registry warmed at the second bundle", warmed["schema_commit"] == result.schema_commit,
                         f"holds={warmed['schema_commit'][:12] or '(none)'} pushed={result.schema_commit[:12]}")
        task_id = trigger_webhook(orchestrator, datasource, tenant, sha, gitea_url)
        result.add_check("Webhook accepted for the missing schema", task_id is not None, str(task_id))
        if task_id:
            failed = wait_for_task(orchestrator, task_id)
            result.add_check("Task finished FAILED", failed.state == "FAILED", failed.said())
            if failed.finished:
                reasons = failed.message + " ".join(str(f.get("error", "")) for f in failed.files)
                result.add_check("The failure names the schema and the schema_map entry that sent the file there",
                                 "teams/nowhere.cue" in reasons and "schema_map[1]" in reasons, failed.message[:200])
                bad = [f for f in failed.files if f.get("file") == folders["team-b"]]
                result.add_check("The file with the missing schema was not synced",
                                 not any(f.get("status") == "ok" for f in bad), _files_summary(failed.files))
                check_schema_commit(result, failed)
        if HAS_MONGO:
            # The push's other file still syncs: one bad file fails that file, not its neighbours.
            docs = _schema_map_documents(rule)
            result.add_check("Only the file with a schema was written", sorted(docs) == [folders["team-a"]],
                             ", ".join(sorted(docs)) or "(none)")

    # The files and the schemas they are checked by are pushed before the suite's own bundle.
    try:
        for team, path in folders.items():
            gitea.push_schema_file(schemas[team], (Path(schemas_dir) / f"{team}.cue").read_bytes(),
                                   f"e2e: schema of {team}")
            gitea.push_file(CONFIG_REPO, path, f"owner: {team}\n".encode(), f"e2e: {path}")
    except Exception:
        failed = SuiteResult(23, "schema_map: a schema per path", "12_mongo_document_strategy.json",
                             rules[0]["datasource"])
        failed.error = traceback.format_exc()
        failed.add_check("The suite's files and schemas were pushed", False, "see the suite's error")
        failed.finish("fail")
        return failed

    return run_suite(23, "schema_map: a schema per path", "12_mongo_document_strategy.json", own,
                     orchestrator, gitea, gitea_url, extra_fn=_fn, envs=("team-a", "team-b"))


# ─────────────────────────────────────────────────────────────────────────────
# Suite 24 — a file that holds the settings of every environment
# ─────────────────────────────────────────────────────────────────────────────
#
# e2e/configs/env-keyed/<case>/<simple|complicated>/ holds a file, its case.json (the rule's options over the base
# rule, and the branch → environment each file is pushed to) and expected/<env>.json: the flat keys that
# environment's document must hold, written by hand. A value written @secret(secret/e2e-env-keyed/<env>#db_password)
# stands for the secret this suite put in Vault for that environment.

ENV_KEYED_DIR = Path("/e2e/configs/env-keyed")
VAULT_URL = os.environ.get("VAULT_ADDR", "http://vault:8200")
ENV_KEYED_SECRETS = {"default": "e2e-secret-default-7f3a", "staging": "e2e-secret-staging-2c91",
                     "production": "e2e-secret-production-b405"}


def _vault_put(name: str, value: str) -> None:
    resp = requests.post(f"{VAULT_URL}/v1/secret/data/e2e-env-keyed/{name}", headers={"X-Vault-Token": "root"},
                         json={"data": {"db_password": value}}, timeout=10)
    if not resp.ok:
        raise RuntimeError(f"could not put the {name} secret in Vault: {resp.status_code}")


def _vault_delete(name: str) -> None:
    try:
        requests.delete(f"{VAULT_URL}/v1/secret/metadata/e2e-env-keyed/{name}", headers={"X-Vault-Token": "root"}, timeout=10)
    except requests.RequestException:
        pass


def _flat_text(data, prefix: str = "") -> dict[str, str]:
    """A document's `data` as the dotted keys of flattening, each value as text: {"a": {"b": [1, true]}} → a.b.0=1, a.b.1=true."""
    if isinstance(data, dict):
        out: dict[str, str] = {}
        for key, value in data.items():
            out.update(_flat_text(value, f"{prefix}.{key}" if prefix else str(key)))
        return out
    if isinstance(data, list):
        out = {}
        for i, value in enumerate(data):
            out.update(_flat_text(value, f"{prefix}.{i}" if prefix else str(i)))
        return out
    return {prefix: "" if data is None else ("true" if data is True else "false" if data is False else str(data))}


def _with_secrets(flat: dict[str, str]) -> dict[str, str]:
    """An expected value that is a reference to a Vault secret, as the value the suite put there."""
    out = {}
    for key, value in flat.items():
        if value.startswith("@secret(") and value.endswith(")"):
            path = value[len("@secret("):-1].partition("#")[0]
            out[key] = ENV_KEYED_SECRETS[path.rsplit("/", 1)[-1]]
        else:
            out[key] = value
    return out


def _differences(actual: dict[str, str], expected: dict[str, str]) -> str:
    """What differs between an environment's keys and the expected ones: "" when they are the same."""
    missing = sorted(set(expected) - set(actual))
    extra = sorted(set(actual) - set(expected))
    changed = sorted(k for k in expected if k in actual and actual[k] != expected[k])
    parts = []
    if missing:
        parts.append("missing " + ", ".join(f"{k}={expected[k]!r}" for k in missing[:6]))
    if extra:
        parts.append("extra " + ", ".join(f"{k}={actual[k]!r}" for k in extra[:6]))
    if changed:
        parts.append("changed " + ", ".join(f"{k}: {actual[k]!r}, expected {expected[k]!r}" for k in changed[:6]))
    return "; ".join(parts)


def _env_keyed_cases() -> list[Path]:
    return sorted(p.parent for p in ENV_KEYED_DIR.glob("*/*/case.json"))


def _env_documents(rule: dict) -> dict[str, dict]:
    """The documents the rule wrote, by the environment each holds."""
    client = MongoClient(rule.get("mongo_uri", "mongodb://mongo:27017"), serverSelectionTimeoutMS=5000)
    try:
        col = client[rule.get("database", "vartrack")][rule["destination_template"]]
        return {d["_vt_env"]: d.get("data", {}) for d in col.find({}, {"_id": 0}) if "_vt_env" in d}
    finally:
        client.close()


def suite_24_env_keyed(orchestrator, gitea, gitea_url, rules, redis_rules, update_dir: Path | None = None):
    """A file that holds the settings of every environment: 7 cases, a simple and a complicated file each. Each is pushed to
    a branch per environment, synced, and the document each environment holds is compared with its expected keys. An
    environment the file does not name, with no default, gets nothing (and fails the file with strict_validation).
    update_dir: write the keys actually found as expected/<env>.json files under it (the layout of the case directories)."""
    result = SuiteResult(24, "A file with every environment in it (7 cases, simple and complicated)",
                         "01_mongo_document.json", rules[0]["datasource"])
    banner("Suite 24: a file that holds the settings of every environment")
    branches_made: set[str] = set()
    files_pushed: list[tuple[str, str]] = []
    try:
        cases = _env_keyed_cases()
        result.add_check("The case directories are there (7 cases, 14 files)", len(cases) == 14, str(len(cases)))
        for name, value in ENV_KEYED_SECRETS.items():
            _vault_put(name, value)

        for directory in cases:
            case = json.loads((directory / "case.json").read_text(encoding="utf-8"))
            label = f"{directory.parent.name}/{directory.name}"
            branches: dict[str, str] = case["branches"]                      # branch → the environment it feeds
            in_repo = f"env-keyed/{directory.parent.name}-{directory.name}/{case['file']}"
            options = {"destination_template": f"e2e-env-keyed-{directory.parent.name}-{directory.name}",
                       "file_name": in_repo, "branch_as_env": False, "branch_map": dict(branches), **case["rule"]}
            if options.get("branch_as_env"):
                options.pop("branch_map")
            if case.get("schema"):
                schema_path = f"env-keyed/{directory.parent.name}-{directory.name}.cue"
                gitea.push_schema_file(schema_path, (directory / case["schema"]).read_bytes(), f"e2e: schema of {label}")
                options["schema_map"] = [{"match": in_repo, "schema": schema_path}]
            own = _variant(rules, **options)
            reset_destination(own[0], tuple(branches.values()))
            bundle = own
            redis_own = None
            if case.get("redis_hash"):
                redis_options = {**options, "destination_template": "e2e-env-keyed-redis-{env}"}
                redis_own = _variant(redis_rules, **redis_options)
                reset_destination(redis_own[0], tuple(branches.values()))
                bundle = own + redis_own

            result.schema_commit = gitea.push_bundle(bundle)
            tenant = own[0].get("tenant_id", DEMO_TENANT)
            warmed = warm_schema(orchestrator, tenant)
            result.add_check(f"{label}: the rule is loaded at the pushed bundle",
                             warmed["schema_commit"] == result.schema_commit and warmed["rules_loaded"] > 0,
                             f"holds={warmed['schema_commit'][:12] or '(none)'} pushed={result.schema_commit[:12]}")

            content = (directory / case["file"]).read_bytes()
            shas: dict[str, str] = {}
            for branch in branches:
                if branch != "main" and branch not in branches_made:
                    gitea.ensure_branch(CONFIG_REPO, branch)
                    branches_made.add(branch)
            for branch in branches:
                shas[branch] = gitea.push_file_on(CONFIG_REPO, in_repo, content, f"e2e: {label}", branch)
                files_pushed.append((in_repo, branch))

            outcomes = {}
            for branch, env in branches.items():
                task_id = trigger_push(orchestrator, own[0]["datasource"], branch, shas[branch], gitea_url, [in_repo])
                result.add_check(f"{label}: push to {branch} accepted", task_id is not None, str(task_id))
                if task_id:
                    outcomes[env] = wait_for_task(orchestrator, task_id)

            documents = _env_documents(own[0]) if HAS_MONGO else {}
            for env in branches.values():
                outcome = outcomes.get(env)
                if env in case.get("nothing_for", []):
                    # a task with nothing to do carries the reason per file in `unfed` (its message is only the state)
                    said = " ".join(str(v) for v in ((outcome.raw.get("unfed") or {}).values() if outcome else ())) or (
                        (outcome.message if outcome else "") or "")
                    result.add_check(f"{label}: {env} is skipped, and the task says the file names no {env!r} and no 'default'",
                                     bool(outcome) and outcome.state == "SUCCEEDED"
                                     and f"names no environment {env!r} and no 'default'" in said, said[:200])
                    result.add_check(f"{label}: {env} has no document (nothing of another environment is written under it)",
                                     env not in documents and env.replace("/", "_") not in documents,
                                     f"documents for {sorted(documents)}")
                    continue
                if outcome:
                    check_synced(result, outcome, f"{label}: {env}: ")
                expected_path = directory / "expected" / f"{env.replace('/', '_')}.json"
                actual = _flat_text(documents.get(env, documents.get(env.replace("/", "_"), {})))
                if update_dir is not None:
                    target = update_dir / directory.parent.name / directory.name / "expected" / expected_path.name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(json.dumps(dict(sorted(actual.items())), indent=2) + "\n", encoding="utf-8")
                expected = _with_secrets(json.loads(expected_path.read_text(encoding="utf-8")))
                diff = _differences(actual, expected)
                result.add_check(f"{label}: {env} holds exactly the {len(expected)} expected keys", diff == "", diff or f"{len(actual)} keys")

            if case.get("strict_check"):
                env = case["strict_check"]
                branch = next(b for b, e in branches.items() if e == env)
                strict = _variant(own, strict_validation=True)
                result.schema_commit = gitea.push_bundle(strict)
                warm_schema(orchestrator, tenant)
                task_id = trigger_push(orchestrator, strict[0]["datasource"], branch, shas[branch], gitea_url, [in_repo])
                failed = wait_for_task(orchestrator, task_id) if task_id else None
                said = (failed.message if failed else "") or ""
                result.add_check(f"{label}: with strict_validation the file fails for {env}, with the same words",
                                 bool(failed) and failed.state == "FAILED" and f"names no environment {env!r} and no 'default'" in said
                                 and "strict_validation" in said, said[:200])

            if redis_own is not None:
                _check_env_keyed_redis(result, label, redis_own[0], orchestrator, gitea_url, branches, shas, in_repo, directory)

        result.finish("pass" if all(c["passed"] for c in result.checks) else "fail")
    except Exception as exc:
        result.error = traceback.format_exc()
        err(f"Suite 24 raised exception: {exc}")
        result.finish("fail")
    finally:
        for in_repo, branch in files_pushed:
            gitea.delete_file_on(CONFIG_REPO, in_repo, "e2e: remove the env-keyed file", branch)
        for branch in sorted(branches_made):
            gitea.delete_branch(CONFIG_REPO, branch)
        for name in ENV_KEYED_SECRETS:
            _vault_delete(name)
        if HAS_REDIS:
            try:
                r = redis_lib.Redis(host="redis", port=6379, db=2, socket_timeout=5, decode_responses=True)
                stale = r.keys("e2e-env-keyed-redis-*")
                if stale:
                    r.delete(*stale)
                r.close()
            except Exception:
                pass

    colour_code = colour.GREEN if result.status == "pass" else colour.RED
    print(f"\n  {colour_code}→ Suite 24 {result.status.upper()} ({result.duration_ms:.0f} ms){colour.NC}")
    return result


def _check_env_keyed_redis(result, label, redis_rule, orchestrator, gitea_url, branches, shas, in_repo, directory) -> None:
    """The same file written to a Redis hash, one hash per environment: the flat keys a text sink gets."""
    outcomes = {}
    for branch, env in branches.items():
        task_id = trigger_push(orchestrator, redis_rule["datasource"], branch, shas[branch], gitea_url, [in_repo])
        result.add_check(f"{label} (Redis hash): push to {branch} accepted", task_id is not None, str(task_id))
        if task_id:
            outcomes[env] = wait_for_task(orchestrator, task_id)
    if not HAS_REDIS:
        result.add_check(f"{label} (Redis hash): redis-py available", False, "not installed")
        return
    r = redis_lib.Redis(host="redis", port=6379, db=int(redis_rule.get("redis_db", 2)), socket_timeout=5, decode_responses=True)
    try:
        for env in branches.values():
            if env in outcomes:
                check_synced(result, outcomes[env], f"{label} (Redis hash): {env}: ")
            expected = json.loads((directory / "expected" / f"{env.replace('/', '_')}.json").read_text(encoding="utf-8"))
            # the hash is named by the template, with ":vartrack" after it (the Redis sink's hash key)
            actual = r.hgetall(redis_rule["destination_template"].format(env=env) + ":vartrack")
            diff = _differences(actual, expected)
            result.add_check(f"{label} (Redis hash): {env} holds exactly the {len(expected)} expected keys",
                             diff == "", diff or f"{len(actual)} fields")
    finally:
        r.close()


# ─────────────────────────────────────────────────────────────────────────────
# Suite 25: a rule that stops reading a file lets it go
# ─────────────────────────────────────────────────────────────────────────────

LET_GO_DIR = "e2e-let-go"
LET_GO_FILES = {
    "a": (f"{LET_GO_DIR}/a.yaml", 'a_only: "1"\na_extra: "2"\nshared_value: same\n'),
    "b": (f"{LET_GO_DIR}/b.yaml", 'b_only: "3"\nshared_value: same\n'),
    "broken": (f"{LET_GO_DIR}/broken.yaml", "a: [unclosed\n"),
    "missing": (f"{LET_GO_DIR}/missing.yaml", ""),                 # never pushed: the rule names a file Git does not have
}
A_KEYS = {"a_only": "1", "a_extra": "2", "shared_value": "same"}
B_KEYS = {"b_only": "3", "shared_value": "same"}


def _ledger(db: int = 0):
    """The orchestrator's ledger (what the web UI reads), in Redis database 0."""
    return redis_lib.Redis(host="redis", port=6379, db=db, socket_timeout=5, decode_responses=True)


def _let_go_target(datasource: str, env: str, tenant: str) -> dict:
    r = _ledger()
    try:
        raw = r.get(f"vt:ui:target:{tenant}:{datasource}:{env}")
        return json.loads(raw) if raw else {}
    finally:
        r.close()


def _let_go_events(datasource: str, env: str, tenant: str, task_ids: set[str]) -> list[dict]:
    """The FileLetGo events of the given tasks (the event list keeps what earlier runs said of the same environment)."""
    r = _ledger()
    try:
        events = [json.loads(raw) for raw in r.lrange(f"vt:ui:events:{tenant}", 0, -1)]
    finally:
        r.close()
    return [e for e in events if e.get("rule") == f"gitea/{datasource}" and e.get("env") == env
            and e.get("reason") == "FileLetGo" and e.get("taskId") in task_ids]


def _forget_let_go_target(datasource: str, env: str, tenant: str) -> None:
    """Start the suite's own environment from nothing: what the ledger kept of an earlier run of it is not this run's."""
    r = _ledger()
    try:
        r.delete(f"vt:ui:target:{tenant}:{datasource}:{env}", f"vt:ui:drift:{tenant}:{datasource}:{env}")
        r.srem(f"vt:ui:targets:{tenant}", f"{datasource}|{env}")
    finally:
        r.close()


def _entry_files(target: dict) -> set[str]:
    return {e.get("file", name) for name, e in (target.get("desiredByFile") or {}).items()}


def _redis_hash_of(rule: dict, env: str) -> dict[str, str]:
    r = redis_lib.Redis(host="redis", port=6379, db=int(rule.get("redis_db", 2)), socket_timeout=5, decode_responses=True)
    try:
        return r.hgetall(rule["destination_template"].format(env=env) + ":vartrack")
    finally:
        r.close()


def _documents_by_file(rule: dict, env: str) -> set[str]:
    """The files the documents of *env* in the rule's collection came from (every one is tagged _vt_file)."""
    client = MongoClient(rule.get("mongo_uri", "mongodb://mongo:27017"), serverSelectionTimeoutMS=5000)
    try:
        collection = client[rule.get("database", "vartrack")][rule["destination_template"].format(env=env)]
        return {d.get("_vt_file") for d in collection.find({"_vt_env": env}, {"_vt_file": 1, "_id": 0})}
    finally:
        client.close()


def suite_25_file_let_go(orchestrator, gitea, gitea_url, redis_rules, document_rules):
    """A rule that stops reading a file lets it go: the environment's desired state is the files its rule names now.
    A rule is changed from file A to file B and the same branch is synced again, on a Redis hash (keys) and on a MongoDB
    document sink (a document per file), each with prune on and off. With prune the keys (or the document) of A are
    deleted; without it they stay in the sink, no longer desired, and are noted. A sync that could not read B changes
    nothing: A is still what the environment holds."""
    result = SuiteResult(25, "A rule that stops reading a file lets it go", "05_redis_hash.json", redis_rules[0]["datasource"])
    banner("Suite 25: a rule that stops reading a file")
    branches: list[str] = []
    pushed: list[tuple[str, str]] = []
    if not (HAS_REDIS and HAS_MONGO):
        result.add_check("redis-py and pymongo are available", False, f"redis={HAS_REDIS} mongo={HAS_MONGO}")
        result.finish("fail")
        return result

    def scenario(name: str, base: list[dict], read: list[str], *, prune: bool, destination: str, check: bool = True):
        """Sync *base*'s rule once per file named in *read* (each time the rule names only that one), on a branch and an
        environment of its own. Returns the rule used last, the environment, the tenant and each sync's outcome.
        *check*: each sync must have finished and written (checked at once, against the schemas pushed for it)."""
        branch = env = f"e2e-letgo-{name}"
        gitea.ensure_branch(CONFIG_REPO, branch)
        branches.append(branch)
        sha = ""
        for _, (path, content) in LET_GO_FILES.items():
            if content:
                sha = gitea.push_file_on(CONFIG_REPO, path, content.encode(), f"e2e: {name}", branch)
                pushed.append((path, branch))
        outcomes, rule = [], base
        for file in read:
            rule = _variant(base, file_name=file, prune=prune, branch_as_env=False, branch_map={branch: env},
                            destination_template=destination)
            if not outcomes:
                reset_destination(rule[0], (env,))
                _forget_let_go_target(rule[0]["datasource"], env, rule[0].get("tenant_id", DEMO_TENANT))
            result.schema_commit = gitea.push_bundle(rule)
            tenant = rule[0].get("tenant_id", DEMO_TENANT)
            warmed = warm_schema(orchestrator, tenant)
            result.add_check(f"{name}: the rule reading {file} is loaded at the pushed bundle",
                             warmed["schema_commit"] == result.schema_commit and warmed["rules_loaded"] > 0,
                             f"holds={warmed['schema_commit'][:12] or '(none)'} pushed={result.schema_commit[:12]}")
            task_id = trigger_push(orchestrator, rule[0]["datasource"], branch, sha, gitea_url, [file])
            result.add_check(f"{name}: push of {file} accepted", task_id is not None, str(task_id))
            outcomes.append(wait_for_task(orchestrator, task_id) if task_id else None)
            if check and outcomes[-1]:
                check_synced(result, outcomes[-1], f"{name}: the sync of {file}: ")
        return rule, env, rule[0].get("tenant_id", DEMO_TENANT), outcomes

    a, b = LET_GO_FILES["a"][0], LET_GO_FILES["b"][0]
    try:
        redis_dest = "e2e-letgo-redis-{env}"
        doc_dest = "e2e-letgo-doc-{env}"

        # ── A Redis hash, prune on: A's keys are deleted ──────────────────────
        rule, env, tenant, (first, second) = scenario("pruned", redis_rules, [a, b], prune=True, destination=redis_dest)
        target = _let_go_target(rule[0]["datasource"], env, tenant)
        said = [e["message"] for e in _let_go_events(rule[0]["datasource"], env, tenant, {t.task_id for t in (first, second) if t})]
        diff = _differences(_redis_hash_of(rule[0], env), B_KEYS)
        result.add_check("pruned: the hash holds B's keys and shared ones, and A's own keys are deleted", diff == "", diff or "ok")
        result.add_check("pruned: the environment's desired state is B alone", _entry_files(target) == {b}, str(sorted(_entry_files(target))))
        result.add_check("pruned: nothing it wrote is left to note", not target.get("letGo"), str(target.get("letGo")))
        result.add_check("pruned: an event says A was let go and its 2 keys pruned",
                         len(said) == 1 and f"{a} is no longer read by gitea/{rule[0]['datasource']} for {env}: let go" in said[0]
                         and "2 keys it wrote were pruned" in said[0], "; ".join(said))
        result.add_check("pruned: the task's result says the same", bool(second) and "2 keys it wrote were pruned" in (second.message or ""),
                         (second.message if second else "")[:200])

        # ── A Redis hash, prune off: A's keys stay, no longer desired ─────────
        rule, env, tenant, (first, second) = scenario("kept", redis_rules, [a, b], prune=False, destination=redis_dest)
        target = _let_go_target(rule[0]["datasource"], env, tenant)
        said = [e["message"] for e in _let_go_events(rule[0]["datasource"], env, tenant, {t.task_id for t in (first, second) if t})]
        diff = _differences(_redis_hash_of(rule[0], env), {**A_KEYS, **B_KEYS})
        result.add_check("kept: with prune off, A's keys stay in the hash next to B's", diff == "", diff or "ok")
        result.add_check("kept: the environment's desired state is B's keys alone",
                         _entry_files(target) == {b} and set(target.get("desired", {})) == set(B_KEYS),
                         f"{sorted(_entry_files(target))} {sorted(target.get('desired', {}))}")
        left = {k for held in (target.get("letGo") or {}).values() for k in held.get("keys", {})}
        result.add_check("kept: the keys A left are noted, apart from the desired state", left == {"a_only", "a_extra"}, str(sorted(left)))
        result.add_check("kept: the event says its 2 keys are left because prune is off",
                         len(said) == 1 and said[0].endswith("2 keys it wrote are left in the sink (prune is off)"), "; ".join(said))

        # ── A document sink, prune on: A's document is deleted ────────────────
        rule, env, tenant, (first, second) = scenario("doc-pruned", document_rules, [a, b], prune=True, destination=doc_dest)
        files = _documents_by_file(rule[0], env)
        said = [e["message"] for e in _let_go_events(rule[0]["datasource"], env, tenant, {t.task_id for t in (first, second) if t})]
        result.add_check("doc-pruned: only B's document is left in the collection", files == {b}, str(sorted(map(str, files))))
        result.add_check("doc-pruned: the event says A's document was deleted",
                         len(said) == 1 and said[0].endswith("its document was deleted"), "; ".join(said))
        result.add_check("doc-pruned: the desired state is B alone",
                         _entry_files(_let_go_target(rule[0]["datasource"], env, tenant)) == {b}, "")

        # ── A document sink, prune off: both documents stay ───────────────────
        rule, env, tenant, (first, second) = scenario("doc-kept", document_rules, [a, b], prune=False, destination=doc_dest)
        files = _documents_by_file(rule[0], env)
        target = _let_go_target(rule[0]["datasource"], env, tenant)
        result.add_check("doc-kept: with prune off A's document stays next to B's", files == {a, b}, str(sorted(map(str, files))))
        result.add_check("doc-kept: A's keys are noted, and the desired state is B alone",
                         _entry_files(target) == {b} and any(held.get("file") == a for held in (target.get("letGo") or {}).values()),
                         str(target.get("letGo")))

        # ── A sync that could not read the new file changes nothing ───────────
        rule, env, tenant, (first, broken, missing) = scenario(
            "unread", redis_rules, [a, LET_GO_FILES["broken"][0], LET_GO_FILES["missing"][0]], prune=True, destination=redis_dest,
            check=False)
        target = _let_go_target(rule[0]["datasource"], env, tenant)
        result.add_check("unread: a file that cannot be parsed fails its task",
                         bool(broken) and broken.state == "FAILED", broken.said() if broken else "no outcome")
        result.add_check("unread: a file Git does not have syncs nothing", bool(missing) and not missing.files,
                         missing.said() if missing else "no outcome")
        diff = _differences(_redis_hash_of(rule[0], env), A_KEYS)
        result.add_check("unread: A's keys are still in the hash", diff == "", diff or "ok")
        result.add_check("unread: A is still what the environment holds, and nothing was let go",
                         _entry_files(target) == {a} and not _let_go_events(
                             rule[0]["datasource"], env, tenant, {t.task_id for t in (first, broken, missing) if t}),
                         str(sorted(_entry_files(target))))

        result.finish("pass" if all(c["passed"] for c in result.checks) else "fail")
    except Exception as exc:
        result.error = traceback.format_exc()
        err(f"Suite 25 raised exception: {exc}")
        result.finish("fail")
    finally:
        for path, branch in pushed:
            gitea.delete_file_on(CONFIG_REPO, path, "e2e: remove the let-go file", branch)
        for branch in branches:
            gitea.delete_branch(CONFIG_REPO, branch)
        try:
            r = _ledger(2)
            stale = r.keys("e2e-letgo-*")
            if stale:
                r.delete(*stale)
            r.close()
            client = MongoClient("mongodb://mongo:27017", serverSelectionTimeoutMS=5000)
            for name in client["vartrack"].list_collection_names():
                if name.startswith("e2e-letgo-doc-"):
                    client["vartrack"].drop_collection(name)
            client.close()
        except Exception:
            pass
    return result


# ─────────────────────────────────────────────────────────────────────────────
# Suite 26 — a file keeps its format, or takes the one the rule names
# ─────────────────────────────────────────────────────────────────────────────
#
# e2e/configs/formats holds the same settings in every format varTrack reads (YAML, JSON, TOML, HCL, XML, INI, .env,
# .properties), a web.config whose values are XML attributes, and a Terraform file whose HCL is blocks. They go through a
# rule with the FILE strategy on S3 and on the SSH target, which is one bundle per stage: file_path_map feeds a different
# file into each environment, so one sync writes them all.
#
#   keep      each file lands in its own format, byte for byte what Git has (comments, order and quoting included)
#   changed   a variables_map renames a key, so the sync changes the file: it is rendered, in the same format
#   convert   file_format names another format: every source into every target, each read back with that format's parser
#   drift     a value of the stored file is edited behind varTrack's back: the rule reads drifted, a sync puts it back

FORMATS_DIR = Path("/e2e/configs/formats")
FORMATS_IN_REPO = "e2e-formats"
FORMAT_FILES = ("app.yaml", "app.json", "app.toml", "app.hcl", "app.xml", "app.ini", "app.env", "app.properties",
                "web.config", "main.tf")
BASE_FORMATS = {"yaml": "app.yaml", "json": "app.json", "toml": "app.toml", "hcl": "app.hcl", "xml": "app.xml",
                "ini": "app.ini", "env": "app.env", "properties": "app.properties"}
TARGET_SUFFIX = {"yaml": ".yaml", "json": ".json", "toml": ".toml", "hcl": ".hcl", "xml": ".xml", "ini": ".ini",
                 "env": ".env", "properties": ".properties"}
FORMATS_ROOT = {"s3": "e2e-formats", "ssh": "/tmp/e2e-formats"}
FORMATS_BUCKET = "vartrack"

# The secret case: each file in secret/ holds database.password = @secret(secret/e2e-formats#password), written the way
# its format writes a string (HCL's value keeps its quotes). The schema marks the field @secret(); an XML file's keys
# start with its root element, so it has a schema of its own.
FORMATS_SECRET_VALUE = "e2e-formats-secret-4d1b"
FORMATS_SECRET_SCHEMAS = {"formats/secret.cue": "secret.cue", "formats/secret-xml.cue": "secret-xml.cue"}
FORMATS_SCHEMAS_DIR = Path("/e2e/schemas/cue/formats")


def _formats_vault_put() -> None:
    resp = requests.post(f"{VAULT_URL}/v1/secret/data/e2e-formats", headers={"X-Vault-Token": "root"},
                         json={"data": {"password": FORMATS_SECRET_VALUE}}, timeout=10)
    if not resp.ok:
        raise RuntimeError(f"could not put the e2e-formats secret in Vault: {resp.status_code}")


def _formats_vault_delete() -> None:
    try:
        requests.delete(f"{VAULT_URL}/v1/secret/metadata/e2e-formats", headers={"X-Vault-Token": "root"}, timeout=10)
    except requests.RequestException:
        pass


def _flat_tree(node, prefix: str = "") -> dict[str, str]:
    """A parsed tree as the flat keys a sink that stores text gets."""
    out: dict[str, str] = {}
    if isinstance(node, dict):
        for k, v in node.items():
            out.update(_flat_tree(v, f"{prefix}.{k}" if prefix else str(k)))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            out.update(_flat_tree(v, f"{prefix}.{i}" if prefix else str(i)))
    else:
        out[prefix] = "" if node is None else ("true" if node is True else "false" if node is False else str(node))
    return out


def _xml_tree(el):
    kids = list(el)
    if not kids:
        return (el.text or "").strip()
    groups: dict[str, list] = {}
    for kid in kids:
        groups.setdefault(kid.tag, []).append(_xml_tree(kid))
    return {tag: (vals[0] if len(vals) == 1 else vals) for tag, vals in groups.items()}


def _parsed_flat(fmt: str, text: str) -> dict[str, str] | None:
    """The flat keys *text* holds, read as *fmt* by the standard library. None for a format this image has no parser for
    (YAML, HCL): those are checked by each key's name and value instead (_missing_leaves)."""
    if fmt == "json":
        return _flat_tree(json.loads(text))
    if fmt == "toml":
        import tomllib
        return _flat_tree(tomllib.loads(text))
    if fmt == "ini":
        import configparser
        parser = configparser.ConfigParser(interpolation=None)
        parser.optionxform = str  # type: ignore[assignment]
        parser.read_string(text)
        out = dict(parser.defaults())
        for section in parser.sections():
            for key in parser[section]:
                if key not in parser.defaults():
                    out[f"{section}.{key}"] = parser[section][key]
        return out
    if fmt == "xml":
        import xml.etree.ElementTree as ET
        root = ET.fromstring(text)
        return _flat_tree({root.tag: _xml_tree(root)})
    if fmt in ("env", "properties"):
        out = {}
        for line in text.splitlines():
            line = line.strip()
            if line and line[0] not in "#;!" and "=" in line:
                k, _, v = line.partition("=")
                v = v.strip()
                out[k.strip()] = v[1:-1] if len(v) >= 2 and v[0] == v[-1] == '"' else v
        return out
    return None


def _missing_leaves(text: str, expected: dict[str, str]) -> list[str]:
    """The keys of *expected* whose last name and value are not on one line of *text*, in YAML or HCL form."""
    missing = []
    for key, value in expected.items():
        leaf = key.rsplit(".", 1)[-1]
        if leaf.isdigit():          # a list item: its value stands on a line of its own
            pattern = rf"""^\s*(-\s*)?["']?{re.escape(value)}["']?,?\s*$"""
        else:
            pattern = rf"""^\s*["']?{re.escape(leaf)}["']?\s*[:=]\s*["']?{re.escape(value)}["']?,?\s*$"""
        if not re.search(pattern, text, re.M):
            missing.append(key)
    return missing


def _stored_problem(fmt: str, text: str, expected: dict[str, str], *, wrapped: bool = False) -> str:
    """"" when *text* holds exactly the keys of *expected* read as *fmt*; else what differs. *wrapped*: the root element
    XML needs for a file that has none is not one of the keys."""
    try:
        flat = _parsed_flat(fmt, text)
    except Exception as exc:     # a file that does not parse as the format it is named for
        return f"does not parse as {fmt}: {_exc_type(exc)} {str(exc)[:100]}"
    if flat is None:
        missing = _missing_leaves(text, expected)
        return f"{len(missing)} of {len(expected)} keys not found as {fmt}: {missing[:3]}" if missing else ""
    if wrapped:
        flat = {k.removeprefix("config."): v for k, v in flat.items()}
    return _differences(flat, expected)


def _s3_formats_client():
    return boto3.client(
        "s3", endpoint_url=os.environ.get("MINIO_ENDPOINT", "http://minio:9002"),
        aws_access_key_id=os.environ.get("MINIO_ACCESS_KEY", "minioadmin"),
        aws_secret_access_key=os.environ.get("MINIO_SECRET_KEY", "minioadmin"),
        region_name="us-east-1", config=BotoConfig(signature_version="s3v4"))


def _s3_objects(prefix: str) -> dict[str, bytes]:
    s3 = _s3_formats_client()
    out: dict[str, bytes] = {}
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=FORMATS_BUCKET, Prefix=prefix):
        for obj in page.get("Contents", []):
            out[obj["Key"]] = s3.get_object(Bucket=FORMATS_BUCKET, Key=obj["Key"])["Body"].read()
    return out


def _s3_clear(prefix: str) -> None:
    s3 = _s3_formats_client()
    for key in _s3_objects(prefix):
        s3.delete_object(Bucket=FORMATS_BUCKET, Key=key)


def _ssh_run(command: str) -> str:
    ssh = _ssh_client({})
    try:
        _, stdout, _ = ssh.exec_command(command)
        return stdout.read().decode()
    finally:
        ssh.close()


def _ssh_file(path: str) -> bytes | None:
    ssh = _ssh_client({})
    try:
        sftp = ssh.open_sftp()
        try:
            with sftp.open(path, "rb") as fh:
                return fh.read()
        except OSError:
            return None
        finally:
            sftp.close()
    finally:
        ssh.close()


def _drift_of(session, orchestrator, datasource: str, env: str) -> str:
    resp = session.get(f"{orchestrator}/v1/ui/rules/gitea/{datasource}", params={"fresh": "true"}, timeout=40)
    resp.raise_for_status()
    return next((t.get("drift", "") for t in resp.json().get("targets", []) if t.get("env") == env), "(no such environment)")


def suite_26_file_formats(orchestrator, gitea, gitea_url, s3_rules, linux_rules):
    """A FILE sink writes a file in its own format, byte for byte when nothing changed it, rendered in that format when a
    sync changed it, and in another format when the rule names one. Every format varTrack reads, on S3 and on the SSH
    target: kept, changed, converted into every other format, and edited behind varTrack's back."""
    result = SuiteResult(26, "A file keeps its format, or takes the one the rule names (every format, S3 and SSH)",
                         "13_s3_file.json", s3_rules[0]["datasource"])
    banner("Suite 26: a file keeps its format, or takes the one the rule names")
    if not (HAS_BOTO and HAS_SSH):
        result.add_check("boto3 and paramiko are available", False, f"boto3={HAS_BOTO} paramiko={HAS_SSH}")
        result.finish("fail")
        return result

    expected = json.loads((FORMATS_DIR / "expected.json").read_text(encoding="utf-8"))
    fixtures = {name: (FORMATS_DIR / name).read_bytes() for name in FORMAT_FILES}
    rules = {"s3": s3_rules, "ssh": linux_rules}
    pushed: list[str] = []

    def renamed(name: str) -> dict[str, str]:
        """What the file's keys are after the variables_map below renames database.host (XML keeps its root element)."""
        out = {}
        for key, value in expected[name].items():
            out[key.replace("database.host", "database.hostname") if key.endswith("database.host") else key] = value
        return out

    def stage(sink: str, tag: str, files: dict[str, str], **options):
        """One bundle for one sink: a rule that feeds a different file into each environment; synced once."""
        own = _variant(rules[sink], destination_template=f"{FORMATS_ROOT[sink]}/{tag}/{{env}}", branch_as_env=False,
                       file_path_map=files, **options)
        own[0].pop("file_name", None)
        own[0].pop("branch_map", None)
        if sink == "s3":
            _s3_clear(f"{FORMATS_ROOT[sink]}/{tag}/")
        else:
            _ssh_run(f"rm -rf {FORMATS_ROOT[sink]}/{tag}")
        result.schema_commit = gitea.push_bundle(own)
        warmed = warm_schema(orchestrator, DEMO_TENANT)
        result.add_check(f"{sink}/{tag}: the rule is loaded at the pushed bundle",
                         warmed["schema_commit"] == result.schema_commit and warmed["rules_loaded"] > 0,
                         f"holds={warmed['schema_commit'][:12] or '(none)'} pushed={result.schema_commit[:12]}")
        outcome = sync_and_wait(result, orchestrator, own[0]["datasource"], DEMO_TENANT, gitea.get_head_sha(CONFIG_REPO),
                                gitea_url, label=f"{sink}/{tag}: ")
        return own, outcome

    def stored(sink: str, tag: str, env: str) -> dict[str, bytes]:
        """What the sink holds for *env*, by name: the objects under its prefix, or the one file."""
        if sink == "s3":
            prefix = f"{FORMATS_ROOT[sink]}/{tag}/{env}/"
            return {key.removeprefix(prefix): body for key, body in _s3_objects(prefix).items()}
        body = _ssh_file(f"{FORMATS_ROOT[sink]}/{tag}/{env}")
        return {"": body} if body is not None else {}

    def single(sink: str, held: dict[str, bytes], name: str) -> bytes | None:
        """The file the sink holds, named *name* on S3 (the one file on a server, whose path is the rule's)."""
        return held.get(name if sink == "s3" else "")

    try:
        # The fixtures, pushed once: every stage reads them from the config repository.
        for name in FORMAT_FILES:
            path = f"{FORMATS_IN_REPO}/{name}"
            gitea.push_file_on(CONFIG_REPO, path, fixtures[name], f"e2e: format fixture {name}", "main")
            pushed.append(path)
        # The secret case: the files with a reference, the schemas that mark the field, and the secret in Vault.
        for name in BASE_FORMATS.values():
            path = f"{FORMATS_IN_REPO}/secret/{name}"
            gitea.push_file_on(CONFIG_REPO, path, (FORMATS_DIR / "secret" / name).read_bytes(),
                               f"e2e: format fixture secret/{name}", "main")
            pushed.append(path)
        for schema, source in FORMATS_SECRET_SCHEMAS.items():
            gitea.push_schema_file(schema, (FORMATS_SCHEMAS_DIR / source).read_bytes(), f"e2e: schema {schema}")
        _formats_vault_put()

        for sink in ("s3", "ssh"):
            # ── keep: each file in its own format, byte for byte what Git has ──────────────────────────────────────
            files = {name: f"{FORMATS_IN_REPO}/{name}" for name in FORMAT_FILES}
            own, _ = stage(sink, "keep", files)
            for name in FORMAT_FILES:
                held = stored(sink, "keep", name)
                body = single(sink, held, name)
                result.add_check(f"{sink}/keep: {name} is stored under its own name" if sink == "s3"
                                 else f"{sink}/keep: {name} is stored at the rule's path",
                                 body is not None and (sink != "s3" or set(held) == {name}), str(sorted(held)))
                result.add_check(f"{sink}/keep: {name} is the file as it is in Git, byte for byte (comments, order and quoting kept)",
                                 body == fixtures[name], "" if body == fixtures[name] else f"{len(body or b'')} bytes, Git has {len(fixtures[name])}")

            # ── changed: a rename makes the sync change the file, and it is rendered in the same format ───────────
            hostname = {"database.hostname": "database.host", "config.database.hostname": "config.database.host"}
            changed_files = {name: f"{FORMATS_IN_REPO}/{name}" for name in BASE_FORMATS.values()}
            stage(sink, "changed", changed_files, variables_map=hostname)
            for fmt, name in BASE_FORMATS.items():
                held = stored(sink, "changed", name)
                body = single(sink, held, name)
                text = (body or b"").decode("utf-8", "replace")
                problem = "no file" if body is None else _stored_problem(fmt, text, renamed(name))
                result.add_check(f"{sink}/changed: {name} is rendered in its own format, with its key renamed",
                                 body is not None and problem == "" and body != fixtures[name], problem or "ok")

            # ── secret: a reference inside a value is replaced, and the file is rendered in its own format ───────
            # A reference is the whole value in most formats; in HCL it is inside the string's quotes, which stay.
            secret_files = {name: f"{FORMATS_IN_REPO}/secret/{name}" for name in BASE_FORMATS.values()}
            stage(sink, "secret", secret_files, schema_map=[
                {"match": f"{FORMATS_IN_REPO}/secret/app.xml", "schema": "formats/secret-xml.cue"},
                {"match": f"{FORMATS_IN_REPO}/secret/**", "schema": "formats/secret.cue"}])
            for fmt, name in BASE_FORMATS.items():
                held = stored(sink, "secret", name)
                body = single(sink, held, name)
                text = (body or b"").decode("utf-8", "replace")
                prefix = "config." if fmt == "xml" else ""
                want = {f"{prefix}app.name": "demo-app", f"{prefix}database.host": "mongo.prod.internal",
                        f"{prefix}database.password": FORMATS_SECRET_VALUE}
                problem = "no file" if body is None else _stored_problem(fmt, text, want)
                result.add_check(f"{sink}/secret: {name} holds the secret, in its own format, and nothing else changed",
                                 body is not None and problem == "", problem or "ok")
                result.add_check(f"{sink}/secret: {name} has no reference left in it",
                                 body is not None and "@secret(" not in text,
                                 "ok" if "@secret(" not in text else "a reference is still in the file")
                if fmt == "hcl":
                    result.add_check(f"{sink}/secret: the secret is inside the quotes of the HCL string it replaced",
                                     re.search(rf'password\s*=\s*"{re.escape(FORMATS_SECRET_VALUE)}"', text) is not None,
                                     text[:200])

            # ── convert: file_format names another format: every source into every target ─────────────────────────
            for target, suffix in TARGET_SUFFIX.items():
                convert_files = {f"from-{fmt}": f"{FORMATS_IN_REPO}/{name}" for fmt, name in BASE_FORMATS.items()}
                stage(sink, f"to-{target}", convert_files, file_format=target)
                for fmt, name in BASE_FORMATS.items():
                    held = stored(sink, f"to-{target}", f"from-{fmt}")
                    want = name if fmt == target else name.rsplit(".", 1)[0] + suffix      # an S3 object's name
                    body = single(sink, held, want)
                    if fmt == target:
                        ok, detail = body == fixtures[name], "not the file as it is in Git"
                    else:
                        text = (body or b"").decode("utf-8", "replace")
                        problem = "no file" if body is None else _stored_problem(
                            target, text, expected[name], wrapped=(target == "xml" and fmt != "xml"))
                        ok, detail = body is not None and problem == "", problem
                    result.add_check(f"{sink}/convert: {name} into {target}" + (f" as {want}" if sink == "s3" else ""),
                                     ok, "ok" if ok else detail)

        # ── drift: a value edited behind varTrack's back is read as drift, and a sync puts the file back ───────────
        session = ui_session(orchestrator, gitea_url)
        sha = gitea.get_head_sha(CONFIG_REPO)
        for sink, name, command in (("s3", "app.yaml", None), ("ssh", "app.toml", "sed -i 's/27017/9999/' {path}")):
            files = {name: f"{FORMATS_IN_REPO}/{name}"}
            own, _ = stage(sink, "drift", files)
            datasource = own[0]["datasource"]
            if sink == "s3":
                key = f"{FORMATS_ROOT[sink]}/drift/{name}/{name}"
                _s3_formats_client().put_object(Bucket=FORMATS_BUCKET, Key=key, Body=fixtures[name].replace(b"27017", b"9999"))
            else:
                _ssh_run(command.format(path=f"{FORMATS_ROOT[sink]}/drift/{name}"))
            drift = _drift_of(session, orchestrator, datasource, name)
            result.add_check(f"{sink}/drift: the edited {name} reads as drifted", drift == "drifted", drift)
            ui_sync(result, orchestrator, gitea_url, datasource, name, label=f"{sink}/drift: ")
            body = single(sink, stored(sink, "drift", name), name)
            result.add_check(f"{sink}/drift: a sync puts {name} back as it is in Git", body == fixtures[name],
                             "" if body == fixtures[name] else "still different")
            drift = _drift_of(session, orchestrator, datasource, name)
            result.add_check(f"{sink}/drift: and it reads in sync again", drift == "in_sync", drift)

        result.finish("pass" if all(c["passed"] for c in result.checks) else "fail")
    except Exception as exc:
        result.error = traceback.format_exc()
        err(f"Suite 26 raised exception: {exc}")
        result.finish("fail")
    finally:
        for path in pushed:
            try:
                gitea.delete_file_on(CONFIG_REPO, path, "e2e: remove the format fixture", "main")
            except Exception:
                pass
        try:
            _s3_clear(f"{FORMATS_ROOT['s3']}/")
            _ssh_run(f"rm -rf {FORMATS_ROOT['ssh']}")
        except Exception:
            pass
        _formats_vault_delete()
    return result


# ─────────────────────────────────────────────────────────────────────────────
# Main
# ─────────────────────────────────────────────────────────────────────────────

# ── Suite 27: sync limits, and the order commits are written in ──────────────

LIMIT_NAME = "e2e-mongo-kv"                       # config.cue's sync_limits: mongo-kv takes one sync at a time
LIMIT_KEY = f"vt:sync-slots:{LIMIT_NAME}"         # the Redis sorted set that holds its slots (app/pipeline/sync_slots.py)
ORDER_BRANCH = "e2e-order"
ORDER_PATH = "e2e-order/settings.yaml"
ORDER_FILES = {
    "A": b"feature:\n  flag: one\n  count: 1\n",
    "B": b"feature:\n  flag: two\n  count: 2\n  extra: added\n",
    "C": b"feature:\n  flag: three\n  count: 3\n",
}


def _slot_holders(r) -> list[str]:
    """Who holds a slot of the limit now: the members of its set whose lease has not run out, by Redis's own clock."""
    now = r.time()
    return r.zrangebyscore(LIMIT_KEY, now[0] + now[1] / 1e6, "+inf")


def suite_27_limits_and_order(orchestrator, gitea, gitea_url, mongo_rules, document_rules):
    """A datasource takes no more syncs at once than it is given, and an older commit never overwrites a newer one.

    The limit (config.cue's sync_limits): mongo-kv takes one sync at a time. A sync with the slot free runs at once. With the
    slot held (by this suite, standing in for a long sync) a sync does not run; after the few seconds it waits in its
    process it goes back on the queue, and once the slot is let go it finishes and says it waited. Five syncs sent at once
    all finish, and the slots held, sampled while they run, are never more than one.

    The order: commit A, then B, are pushed. B's sync runs first, then A's (as when two pushes' syncs run in the
    other order): A's file is left alone, saying why, and the store still holds B's values. C, newer than B, is written."""
    result = SuiteResult(27, "Sync limits and write order: one at a time, and never an older commit over a newer one",
                         "01_mongo_document.json", "mongo-kv")
    banner("Suite 27: sync limits and write order")
    if not (HAS_REDIS and HAS_MONGO):
        result.add_check("redis-py and pymongo are available", False, f"redis={HAS_REDIS} mongo={HAS_MONGO}")
        result.finish("fail")
        return result

    limit_rules = _variant(mongo_rules, datasource="mongo-kv", destination_template="e2e-limit-{env}")
    order_rules = _variant(document_rules, file_name=ORDER_PATH, prune=True, branch_as_env=False,
                           branch_map={ORDER_BRANCH: ORDER_BRANCH}, destination_template="e2e-order-docs",
                           apply_commit="PUSHED")          # or A's push would apply B, the branch's newest
    tenant = limit_rules[0].get("tenant_id", DEMO_TENANT)
    r = redis_lib.Redis(host="redis", port=6379, db=0, socket_timeout=5, decode_responses=True)
    holder = "e2e-suite-27"
    try:
        for rule in (limit_rules[0], order_rules[0]):
            reset_destination(rule, ("main", ORDER_BRANCH))
        r.delete(LIMIT_KEY)
        result.schema_commit = gitea.push_bundle(limit_rules + order_rules)
        commit_sha = gitea.get_head_sha(CONFIG_REPO)
        warmed = warm_schema(orchestrator, tenant)
        result.add_check("Schema registry warmed at the pushed commit",
                         warmed["schema_commit"] == result.schema_commit and warmed["rules_loaded"] > 0,
                         f"rules={warmed['rules_loaded']} holds={warmed['schema_commit'][:12] or '(none)'} "
                         f"pushed={result.schema_commit[:12]}")

        # ── The limit ─────────────────────────────────────────────────────────
        # a slot free: the sync runs at once and says nothing of waiting
        free = sync_and_wait(result, orchestrator, "mongo-kv", tenant, commit_sha, gitea_url, label="free slot: ")
        result.add_check("free slot: the task says nothing of waiting", bool(free) and free.message == "completed",
                         (free.message if free else "")[:200])
        result.add_check("free slot: the slot is given back", _slot_holders(r) == [], str(_slot_holders(r)))

        # the slot held: the sync waits, goes back on the queue, and finishes once the slot is let go
        forget_applied(r, "mongo-kv")          # or the push would find its commit applied and need no slot
        now = r.time()
        r.zadd(LIMIT_KEY, {holder: now[0] + now[1] / 1e6 + 120})
        task_id = trigger_webhook(orchestrator, "mongo-kv", tenant, commit_sha, gitea_url)
        result.add_check("held slot: push accepted", task_id is not None, str(task_id))
        if task_id:
            early = wait_for_task(orchestrator, task_id, timeout=3)
            result.add_check("held slot: the sync does not run while the slot is held (not finished after 3 s)",
                             early.state == "TIMEOUT", early.said())
            time.sleep(5)           # longer than the 5 s a sync waits in its process: it is back on the queue by now
            noted = r.get(f"vt:sync-slots:waiting:{task_id}")
            result.add_check("held slot: the task noted when it first asked for the slot", noted is not None, str(noted))
            still = wait_for_task(orchestrator, task_id, timeout=1)
            result.add_check("held slot: still not finished after 8 s", still.state == "TIMEOUT", still.said())
            result.add_check("held slot: the slot is still the suite's, nothing else took it",
                             _slot_holders(r) == [holder], str(_slot_holders(r)))
            r.zrem(LIMIT_KEY, holder)
            done = wait_for_task(orchestrator, task_id)
            check_synced(result, done, "held slot, then let go: ")
            result.add_check("held slot, then let go: the task says how long it waited",
                             bool(re.fullmatch(rf"completed \(waited \d+\.\d s for a slot of {LIMIT_NAME}\)", done.message or "")),
                             (done.message or "")[:200])
            result.add_check("held slot, then let go: the first-ask note is gone",
                             r.get(f"vt:sync-slots:waiting:{task_id}") is None, "")
            result.add_check("held slot, then let go: the slot is given back", _slot_holders(r) == [], str(_slot_holders(r)))
        r.zrem(LIMIT_KEY, holder)

        # five at once: all finish, and never more than one slot is held at any moment
        peak = {"max": 0, "samples": 0}
        stop = {"now": False}

        def sample() -> None:
            sampler = redis_lib.Redis(host="redis", port=6379, db=0, socket_timeout=5, decode_responses=True)
            while not stop["now"]:
                held = len(_slot_holders(sampler))
                peak["max"] = max(peak["max"], held)
                peak["samples"] += 1
                time.sleep(0.005)
            sampler.close()

        forget_applied(r, "mongo-kv")
        sampler_thread = threading.Thread(target=sample, daemon=True)
        sampler_thread.start()
        try:
            with ThreadPoolExecutor(max_workers=5) as pool:
                ids = list(pool.map(lambda _: trigger_webhook(orchestrator, "mongo-kv", tenant, commit_sha, gitea_url), range(5)))
            result.add_check("burst: five pushes accepted", all(ids), str(ids))
            outcomes = [wait_for_task(orchestrator, t) for t in ids if t]
        finally:
            stop["now"] = True
            sampler_thread.join(timeout=5)
        result.add_check("burst: all five syncs finished SUCCEEDED",
                         len(outcomes) == 5 and all(o.state == "SUCCEEDED" for o in outcomes),
                         "; ".join(o.state for o in outcomes))
        wrote = [o for o in outcomes if any(f.get("written", 0) > 0 for f in o.files)]
        left = [o for o in outcomes if o not in wrote]
        result.add_check("burst: one commit pushed five times is written, and the rest find it applied",
                         bool(wrote) and all("already" in (o.message or "") for o in left),
                         f"{len(wrote)} wrote; " + "; ".join((o.message or "")[:80] for o in left))
        result.add_check("burst: never more than one slot was held at a time (sampled while they ran)",
                         peak["max"] == 1, f"most held at once: {peak['max']} in {peak['samples']} samples")
        result.add_check("burst: the slots are all given back", _slot_holders(r) == [], str(_slot_holders(r)))

        # ── The order ─────────────────────────────────────────────────────────
        gitea.ensure_branch(CONFIG_REPO, ORDER_BRANCH)
        shas = {}
        for label in ("A", "B"):
            shas[label] = gitea.push_file_on(CONFIG_REPO, ORDER_PATH, ORDER_FILES[label], f"e2e: order {label}", ORDER_BRANCH)
        order_rule = order_rules[0]

        def push_and_wait(label: str) -> TaskOutcome | None:
            tid = trigger_push(orchestrator, "mongo-document", ORDER_BRANCH, shas[label], gitea_url, [ORDER_PATH])
            result.add_check(f"order {label}: push accepted", tid is not None, str(tid))
            return wait_for_task(orchestrator, tid) if tid else None

        def stored() -> dict:
            return _env_documents(order_rule).get(ORDER_BRANCH, {}).get("feature", {})

        b_first = push_and_wait("B")
        if b_first:
            check_synced(result, b_first, "order B first: ")
        result.add_check("order B first: the store holds B's values", stored().get("flag") == "two" and stored().get("extra") == "added",
                         str(stored()))

        a_late = push_and_wait("A")
        if a_late:
            result.add_check("order A after B: the task finished SUCCEEDED", a_late.state == "SUCCEEDED", a_late.said())
            files = a_late.files
            note = (files[0].get("note") if files else "") or ""
            result.add_check("order A after B: A's file was left alone, and the file says so",
                             len(files) == 1 and files[0].get("status") == "skipped"
                             and note == f"skipped: commit {shas['B'][:12]} is newer than {shas['A'][:12]} and is already written to {ORDER_BRANCH}",
                             str(files)[:300])
            result.add_check("order A after B: the task's message says the same",
                             f"skipped: commit {shas['B'][:12]} is newer than {shas['A'][:12]}" in (a_late.message or ""),
                             (a_late.message or "")[:300])
            result.add_check("order A after B: nothing was written", all(f.get("written", 0) == 0 for f in files), str(files)[:200])
        result.add_check("order A after B: the store still holds B's values, not A's",
                         stored().get("flag") == "two" and stored().get("extra") == "added" and stored().get("count") == 2,
                         str(stored()))

        shas["C"] = gitea.push_file_on(CONFIG_REPO, ORDER_PATH, ORDER_FILES["C"], "e2e: order C", ORDER_BRANCH)
        c_newer = push_and_wait("C")
        if c_newer:
            check_synced(result, c_newer, "order C after B: ")
        result.add_check("order C after B: a newer commit is written over an older one",
                         stored().get("flag") == "three" and "extra" not in stored(), str(stored()))

        a_again = push_and_wait("A")
        result.add_check("order A after C: A is still older, and is left alone",
                         bool(a_again) and a_again.state == "SUCCEEDED" and bool(a_again.files)
                         and a_again.files[0].get("status") == "skipped" and stored().get("flag") == "three",
                         f"{a_again.files if a_again else None} {stored()}"[:300])

        result.finish("pass" if all(c["passed"] for c in result.checks) else "fail")
    except Exception as exc:
        result.error = traceback.format_exc()
        err(f"Suite 27 raised exception: {exc}")
        result.finish("fail")
    finally:
        try:
            r.zrem(LIMIT_KEY, holder)
            r.close()
            gitea.delete_file_on(CONFIG_REPO, ORDER_PATH, "e2e: order done", ORDER_BRANCH)
            gitea.delete_branch(CONFIG_REPO, ORDER_BRANCH)
        except Exception:
            pass

    colour_code = colour.GREEN if result.status == "pass" else colour.RED
    print(f"\n  {colour_code}→ Suite 27 {result.status.upper()} ({result.duration_ms:.0f} ms){colour.NC}")
    return result



# ─────────────────────────────────────────────────────────────────────────────
# Suite 28 — a Git repository as the sink
# ─────────────────────────────────────────────────────────────────────────────
#
# config.cue's git-deploy datasource commits to vartrack-demo/deploy, which no rule reads. What a tool watching that
# repository would see is checked there: the file, the one commit per sync, and what that commit says.

DEPLOY_REPO = "deploy"
GIT_BRANCHES = {"e2e-live": "e2e-git-live", "e2e-next": "e2e-git-next"}     # environment -> the branch that feeds it
GIT_SOURCE = "e2e-git/settings.yaml"
GIT_SCHEMA = Path("/e2e/schemas/cue/git-sink.cue")     # what the rule's schema_map checks the file by
GIT_FILE = b"""# the checkout service
replicas: 3
debug: false
hosts:
  - a.internal
  - b.internal
image:
  tag: "1.0"
"""
GIT_CHANGED = GIT_FILE.replace(b"replicas: 3", b"replicas: 5")
GIT_SECRET = GIT_CHANGED + b'password: "@secret(secret/vartrack/configs#database.password)"\n'


def _deploy_path(env: str) -> str:
    return f"apps/checkout/{env}/settings.yaml"


def _deploy_file(gitea: GiteaClient, env: str) -> bytes | None:
    r = gitea._api("GET", f"/repos/{GITEA_ORG}/{DEPLOY_REPO}/contents/{_deploy_path(env)}", params={"ref": "main"})
    return base64.b64decode(r.json()["content"]) if r.ok else None


def _deploy_head(gitea: GiteaClient) -> dict:
    """The tip of the deploy repository's main: {sha, message, author, parents}."""
    sha = gitea.get_head_sha(DEPLOY_REPO)
    r = gitea._api("GET", f"/repos/{GITEA_ORG}/{DEPLOY_REPO}/git/commits/{sha}")
    r.raise_for_status()
    body = r.json()
    return {"sha": sha, "message": body["commit"]["message"], "author": body["commit"]["author"]["name"],
            "parents": [p["sha"] for p in body["parents"]]}


def suite_28_git_sink(orchestrator, gitea, gitea_url, git_rules):
    """A Git sink commits a rule's file into a folder of another repository: the bytes Git has, one commit per sync and
    environment, no commit when nothing changed, never a secret. An edit made there reads as drift, naming who made it,
    and the next sync puts the file back."""
    result = SuiteResult(28, "A Git repository is a sink: one commit per sync, and never a secret",
                         "15_git_sink.json", git_rules[0]["datasource"])
    banner("Suite 28: a Git repository as the sink")
    datasource = git_rules[0]["datasource"]
    tenant = git_rules[0].get("tenant_id", DEMO_TENANT)

    def push(env: str, content: bytes) -> tuple[str, TaskOutcome | None]:
        sha = gitea.push_file_on(CONFIG_REPO, GIT_SOURCE, content, f"e2e: git sink, {env}", GIT_BRANCHES[env])
        return sha, sync(env, sha)

    def sync(env: str, sha: str) -> TaskOutcome | None:
        task_id = trigger_push(orchestrator, datasource, GIT_BRANCHES[env], sha, gitea_url, [GIT_SOURCE])
        result.add_check(f"{env}: push accepted", task_id is not None, str(task_id))
        if not task_id:
            return None
        result.task_id = task_id
        return wait_for_task(orchestrator, task_id)

    try:
        for env, branch in GIT_BRANCHES.items():
            gitea.delete_branch(CONFIG_REPO, branch)
            gitea.ensure_branch(CONFIG_REPO, branch)
            gitea.delete_file_on(DEPLOY_REPO, _deploy_path(env), "e2e: start empty", "main")
            _forget_let_go_target(datasource, env, tenant)
        gitea.push_schema_file("git/settings.cue", GIT_SCHEMA.read_bytes(), "e2e: git sink schema")
        result.schema_commit = gitea.push_bundle(git_rules)
        warmed = warm_schema(orchestrator, tenant)
        result.add_check("Schema registry warmed at the pushed commit",
                         warmed["schema_commit"] == result.schema_commit and warmed["rules_loaded"] > 0,
                         f"rules={warmed['rules_loaded']} holds={warmed['schema_commit'][:12] or '(none)'} "
                         f"pushed={result.schema_commit[:12]}")

        # ── The first sync: the file as Git has it, in one commit that says where it came from ──
        before = _deploy_head(gitea)
        sha, first = push("e2e-live", GIT_FILE)
        if first:
            check_synced(result, first, "first: ")
        head = _deploy_head(gitea)
        result.add_check("first: the deploy repository holds the file byte for byte, comments and types kept",
                         _deploy_file(gitea, "e2e-live") == GIT_FILE, str(_deploy_file(gitea, "e2e-live"))[:200])
        result.add_check("first: exactly one commit was added", head["parents"] == [before["sha"]], str(head["parents"]))
        subject = head["message"].splitlines()[0]
        result.add_check("first: the commit names the rule, the environment and the source commit",
                         subject.startswith(f"varTrack: gitea/{datasource} e2e-live from ")
                         and subject.endswith(f"demo-configs@{sha[:7]}"), subject)
        lines = head["message"].splitlines()
        result.add_check("first: the commit carries varTrack's trailers",
                         f"Vartrack-Rule: gitea/{datasource}" in lines and f"Vartrack-Tenant: {tenant}" in lines,
                         head["message"][-200:])
        result.add_check("first: the author is varTrack", head["author"] == "varTrack", head["author"])

        # ── The same commit again: nothing to commit ──
        r = redis_lib.Redis(host="redis", port=6379, db=0, socket_timeout=5, decode_responses=True)
        try:
            forget_applied(r, datasource)          # so the sink itself is asked, and finds the file as it is
        finally:
            r.close()
        again = sync("e2e-live", sha)
        result.add_check("unchanged: the task finished SUCCEEDED", bool(again) and again.state == "SUCCEEDED",
                         again.said() if again else "no task")
        result.add_check("unchanged: no commit was made", _deploy_head(gitea)["sha"] == head["sha"], "")

        # ── A change, and a second environment ──
        changed_sha, changed = push("e2e-live", GIT_CHANGED)
        if changed:
            check_synced(result, changed, "change: ")
        second = _deploy_head(gitea)
        result.add_check("change: exactly one commit on top of the first", second["parents"] == [head["sha"]],
                         str(second["parents"]))
        result.add_check("change: the file holds the new value", _deploy_file(gitea, "e2e-live") == GIT_CHANGED, "")
        _, other = push("e2e-next", GIT_FILE)
        if other:
            check_synced(result, other, "second environment: ")
        result.add_check("second environment: its own folder, and the first is untouched",
                         _deploy_file(gitea, "e2e-next") == GIT_FILE and _deploy_file(gitea, "e2e-live") == GIT_CHANGED, "")

        # ── A person edits the deploy repository ──
        edited = GIT_CHANGED.replace(b"replicas: 5", b"replicas: 9")
        gitea.push_file_on(DEPLOY_REPO, _deploy_path("e2e-live"), edited, "scale up by hand", "main")
        session = ui_session(orchestrator, gitea_url)
        time.sleep(3)       # longer than the stack's UI_COMPARE_TTL_SECONDS
        state = _drift_of(session, orchestrator, datasource, "e2e-live")
        result.add_check("hand edit: the environment reads drifted", state == "drifted", state)
        resp = session.get(f"{orchestrator}/v1/ui/rules/gitea/{datasource}/targets/e2e-live/keys", timeout=40)
        keys = resp.json() if resp.ok else {}
        entries = keys.get("keys", keys) if isinstance(keys, dict) else keys
        replicas = next((e for e in entries if isinstance(e, dict) and e.get("key") == "replicas"), {})
        result.add_check("hand edit: the changed key says someone else changed it",
                         replicas.get("state") == "drifted" and "not by varTrack" in str(replicas.get("reason")),
                         f"{resp.status_code} {replicas}"[:240])
        # A push of the same commit would write nothing: a UI Sync is what puts the file back.
        restored = ui_sync(result, orchestrator, gitea_url, datasource, "e2e-live", "hand edit: ")
        result.add_check("hand edit: syncing again puts Git's value back",
                         bool(restored) and restored.state == "SUCCEEDED" and _deploy_file(gitea, "e2e-live") == GIT_CHANGED,
                         restored.said() if restored else "no task")

        # ── A secret is never committed ──
        held = _deploy_head(gitea)["sha"]
        _, secret = push("e2e-live", GIT_SECRET)
        if secret:
            check_rejected(result, secret, "has secrets in it", "secret: ")
        result.add_check("secret: nothing was committed", _deploy_head(gitea)["sha"] == held, "")
        result.add_check("secret: the deploy repository still holds the file without it",
                         _deploy_file(gitea, "e2e-live") == GIT_CHANGED, "")

        # The refused push is left as the environment's last sync, and the browser tests run on this stack and expect
        # nothing in it to need attention: end on the file without the secret.
        _, fixed = push("e2e-live", GIT_CHANGED)
        result.add_check("secret: the next push without it succeeds",
                         bool(fixed) and fixed.state == "SUCCEEDED", fixed.said() if fixed else "no task")

        result.finish("pass" if all(c["passed"] for c in result.checks) else "fail")
    except Exception as exc:
        result.error = traceback.format_exc()
        err(f"Suite 28 raised exception: {exc}")
        result.finish("fail")
    finally:
        try:
            for branch in GIT_BRANCHES.values():
                gitea.delete_branch(CONFIG_REPO, branch)
        except Exception:
            pass

    colour_code = colour.GREEN if result.status == "pass" else colour.RED
    print(f"\n  {colour_code}→ Suite 28 {result.status.upper()} ({result.duration_ms:.0f} ms){colour.NC}")
    return result


def load_settings(settings_dir: str) -> dict[str, list[dict]]:
    """The settings files, each a bundle.json's rules. The suites call a rule by its name (the webhook URL, the ledger
    and every event carry it), so a rule's name is read as its "datasource": _as_bundle_rule puts the two back when the
    rules are pushed as a tenant's bundle.json."""
    p = Path(settings_dir)
    result = {}
    for f in sorted(p.glob("*.json")):
        with open(f) as fh:
            rules = json.load(fh)
        for rule in rules:
            if rule.get("name"):
                rule["_server"], rule["datasource"] = rule["datasource"], rule.pop("name")
        result[f.name] = rules
    return result


def _as_bundle_rule(rule: dict) -> dict:
    """*rule* as bundle.json holds it: the datasource it writes to, and its name when it has one of its own."""
    if "_server" not in rule:
        return rule
    out = {k: v for k, v in rule.items() if k != "_server"}
    out["datasource"], out["name"] = rule["_server"], rule["datasource"]
    return out


# ─────────────────────────────────────────────────────────────────────────────
# Suite 29 — a push applies the newest commit of its branch
# ─────────────────────────────────────────────────────────────────────────────

NEWEST_BRANCH = "e2e-newest"
NEWEST_PATH = "newest.yaml"


def suite_29_newest_commit(orchestrator, gitea, gitea_url, document_rules):
    """Two commits are pushed and only the first one's webhook is delivered (the second is late, or lost). The sync
    asks the Git server and applies the second. The webhook that arrives late, and the first one delivered again, find
    it applied and write nothing."""
    result = SuiteResult(29, "A push applies the newest commit of its branch", "12_mongo_document_strategy.json",
                         "mongo-document")
    banner("Suite 29: the newest commit is applied")
    if not HAS_MONGO:
        result.add_check("pymongo is available", False, "not installed")
        result.finish("fail")
        return result
    rules = _variant(document_rules, file_name=NEWEST_PATH, branch_as_env=False, destination_template="e2e-newest-docs",
                     branch_map={NEWEST_BRANCH: NEWEST_BRANCH})
    rule = rules[0]
    tenant = rule.get("tenant_id", DEMO_TENANT)
    try:
        reset_destination(rule, (NEWEST_BRANCH,))
        result.schema_commit = gitea.push_bundle(rules)
        warmed = warm_schema(orchestrator, tenant)
        result.add_check("Schema registry warmed at the pushed commit",
                         warmed["schema_commit"] == result.schema_commit and warmed["rules_loaded"] > 0,
                         f"holds={warmed['schema_commit'][:12] or '(none)'} pushed={result.schema_commit[:12]}")
        gitea.ensure_branch(CONFIG_REPO, NEWEST_BRANCH)
        first = gitea.push_file_on(CONFIG_REPO, NEWEST_PATH, b"vartrack:\n  feature:\n    flag: one\n",
                                   "e2e: newest, first", NEWEST_BRANCH)
        second = gitea.push_file_on(CONFIG_REPO, NEWEST_PATH, b"vartrack:\n  feature:\n    flag: two\n",
                                    "e2e: newest, second", NEWEST_BRANCH)

        def push_and_wait(sha: str, label: str) -> TaskOutcome | None:
            tid = trigger_push(orchestrator, "mongo-document", NEWEST_BRANCH, sha, gitea_url, [NEWEST_PATH])
            result.add_check(f"{label}push accepted", tid is not None, str(tid))
            if not tid:
                return None
            result.task_id = result.task_id or tid
            return wait_for_task(orchestrator, tid)

        def stored() -> dict:
            return _env_documents(rule).get(NEWEST_BRANCH, {}).get("feature", {})

        early = push_and_wait(first, "first push: ")
        if early:
            check_synced(result, early, "first push: ")
            task = ui_session(orchestrator, gitea_url).get(f"{orchestrator}/v1/ui/tasks/{early.task_id}", timeout=15)
            record = task.json() if task.ok else {}
            result.add_check("first push: the task records the second commit, and the pushed one",
                             record.get("revision") == second and record.get("pushedRevision") == first,
                             f"revision={str(record.get('revision'))[:12]} pushed={str(record.get('pushedRevision'))[:12]}")
        result.add_check("first push: the store holds the second commit's value", stored().get("flag") == "two",
                         str(stored()))

        check_already_applied(result, push_and_wait(second, "second push, late: "), second, "second push, late: ")
        check_already_applied(result, push_and_wait(first, "first push again: "), second, "first push again: ")
        result.add_check("the store still holds the second commit's value", stored().get("flag") == "two", str(stored()))

        result.finish("pass" if all(c["passed"] for c in result.checks) else "fail")
    except Exception as exc:
        result.error = traceback.format_exc()
        err(f"Suite 29 raised exception: {exc}")
        result.finish("fail")
    finally:
        try:
            gitea.delete_file_on(CONFIG_REPO, NEWEST_PATH, "e2e: newest done", NEWEST_BRANCH)
            gitea.delete_branch(CONFIG_REPO, NEWEST_BRANCH)
        except Exception:
            pass

    colour_code = colour.GREEN if result.status == "pass" else colour.RED
    print(f"\n  {colour_code}→ Suite 29 {result.status.upper()} ({result.duration_ms:.0f} ms){colour.NC}")
    return result


# ─────────────────────────────────────────────────────────────────────────────
# Suite 30 — a lost webhook is found by the Git poll
# ─────────────────────────────────────────────────────────────────────────────

POLL_BRANCH = "e2e-poll"
POLL_PATH = "poll.yaml"
# The stack's scheduler queues a Git poll every 10 s. The suites push commits and send their webhooks themselves, so a
# pass in between would sync a commit before its suite does: the runner holds the lock that lets one pass run an
# interval, and only suite 30 lets it go.
GIT_POLL_LOCK = "vt:git-poll:pass"
GIT_POLL_STATUS = "vt:git-poll:status"


def _broker():
    return redis_lib.Redis(host="redis", port=6379, db=0, socket_timeout=5, decode_responses=True)


def hold_git_poll() -> None:
    r = _broker()
    try:
        r.set(GIT_POLL_LOCK, "held by the e2e regression", ex=86400)
        r.delete(GIT_POLL_STATUS)          # or readiness would call a held poll stopped
    finally:
        r.close()


def release_git_poll() -> None:
    r = _broker()
    try:
        r.delete(GIT_POLL_LOCK)
    finally:
        r.close()


def suite_30_git_poll(orchestrator, gitea, gitea_url, document_rules):
    """A commit whose webhook never arrives is synced by the scheduler's Git poll, as its push would have been."""
    result = SuiteResult(30, "A lost webhook is found by the Git poll", "12_mongo_document_strategy.json",
                         "mongo-document")
    banner("Suite 30: the Git poll")
    if not HAS_MONGO:
        result.add_check("pymongo is available", False, "not installed")
        result.finish("fail")
        return result
    rules = _variant(document_rules, file_name=POLL_PATH, branch_as_env=False, destination_template="e2e-poll-docs",
                     branch_map={POLL_BRANCH: POLL_BRANCH})
    rule = rules[0]
    tenant = rule.get("tenant_id", DEMO_TENANT)

    def stored() -> dict:
        return _env_documents(rule).get(POLL_BRANCH, {}).get("feature", {})

    try:
        reset_destination(rule, (POLL_BRANCH,))
        result.schema_commit = gitea.push_bundle(rules)
        warmed = warm_schema(orchestrator, tenant)
        result.add_check("Schema registry warmed at the pushed commit",
                         warmed["schema_commit"] == result.schema_commit and warmed["rules_loaded"] > 0,
                         f"holds={warmed['schema_commit'][:12] or '(none)'} pushed={result.schema_commit[:12]}")
        gitea.ensure_branch(CONFIG_REPO, POLL_BRANCH)
        first = gitea.push_file_on(CONFIG_REPO, POLL_PATH, b"vartrack:\n  feature:\n    flag: one\n",
                                   "e2e: poll, first", POLL_BRANCH)
        task_id = trigger_push(orchestrator, "mongo-document", POLL_BRANCH, first, gitea_url, [POLL_PATH])
        result.add_check("the first push is accepted", task_id is not None, str(task_id))
        if task_id:
            check_synced(result, wait_for_task(orchestrator, task_id), "first push: ")

        missed = gitea.push_file_on(CONFIG_REPO, POLL_PATH, b"vartrack:\n  feature:\n    flag: two\n",
                                    "e2e: poll, a push nobody is told about", POLL_BRANCH)
        session = ui_session(orchestrator, gitea_url)
        release_git_poll()

        def polled() -> dict:
            resp = session.get(f"{orchestrator}/v1/ui/tasks", params={"limit": 500}, timeout=30)
            tasks = resp.json() if resp.ok else []
            tasks = tasks.get("tasks", []) if isinstance(tasks, dict) else tasks
            return next((t for t in tasks if t.get("trigger") == "git_poll" and t.get("revision") == missed
                         and t.get("datasource") == "mongo-document"), {})

        deadline = time.monotonic() + 90
        task = polled()
        while not task and time.monotonic() < deadline:
            time.sleep(1)
            task = polled()
        result.add_check("the Git poll queued a sync of the commit", bool(task), str(task.get("taskId", "none in 90 s")))
        if task:
            result.task_id = task["taskId"]
            check_synced(result, wait_for_task(orchestrator, task["taskId"]), "poll: ")
            result.add_check("the store holds the commit no webhook told of", stored().get("flag") == "two",
                             str(stored()))
            resp = session.get(f"{orchestrator}/v1/ui/events", params={"limit": 500}, timeout=30)
            events = resp.json() if resp.ok else []
            events = events.get("events", []) if isinstance(events, dict) else events
            found = next((e for e in events if e.get("reason") == "PushFound" and e.get("taskId") == task["taskId"]), {})
            result.add_check("an event says the push was found", missed[:7] in str(found.get("message")),
                             str(found.get("message")))

        result.finish("pass" if all(c["passed"] for c in result.checks) else "fail")
    except Exception as exc:
        result.error = traceback.format_exc()
        err(f"Suite 30 raised exception: {exc}")
        result.finish("fail")
    finally:
        try:
            hold_git_poll()
            gitea.delete_file_on(CONFIG_REPO, POLL_PATH, "e2e: poll done", POLL_BRANCH)
            gitea.delete_branch(CONFIG_REPO, POLL_BRANCH)
        except Exception:
            pass

    colour_code = colour.GREEN if result.status == "pass" else colour.RED
    print(f"\n  {colour_code}→ Suite 30 {result.status.upper()} ({result.duration_ms:.0f} ms){colour.NC}")
    return result


# ─────────────────────────────────────────────────────────────────────────────
# Suite 31 — database schemas from Git
# ─────────────────────────────────────────────────────────────────────────────

SCHEMA_BRANCH = "e2e-db"                 # the branch of suite 31's rules (config.cue)
SCHEMA_BRANCH_NEXT = "e2e-db-next"       # the sql-pg rule's second environment, a database of its own
SCHEMA_BRANCH_HELD = "e2e-db-held"       # a live database nothing has told the rule about
SCHEMA_BRANCH_TAKEN = "e2e-db-taken"     # a live database the rule's adopt names (config.cue pins its shape)
SCHEMA_BRANCH_HEALED = "e2e-db-healed"   # the sql-pg-healed rule: self_heal on
SCHEMA_BRANCH_STAGE = "e2e-db-stage"     # the sql-pg-staged rule's staging, which production waits for (`after`)
SCHEMA_BRANCH_PROD = "e2e-db-prod"
SCHEMA_ENV = "live"
PG_DATABASES = {"live": "e2e_schema_live", "next": "e2e_schema_next", "held": "e2e_schema_held",
                "taken": "e2e_schema_taken", "healed": "e2e_schema_healed", "stage": "e2e_schema_stage",
                "prod": "e2e_schema_prod"}      # the destination_template of the sql-pg rules
SCHEMA_FILES = {"sql-pg": "e2e-db/postgres.yaml", "sql-mysql": "e2e-db/mysql.yaml",
                "mongo-schema": "e2e-db/mongo.yaml", "sql-pg-healed": "e2e-db/healed.yaml",
                "sql-pg-staged": "e2e-db/staged.yaml"}
SCHEMA_CUE = ("db/sql-schema.cue", "db/mongo-schema.cue", "db/users.cue")
SCHEMA_DB = "e2e_schema_live"            # the Mongo rule's destination_template
MIGRATION_HISTORY = "vartrack_schema_history"

PG_INIT = """migrations:
  "0001_init":
    sql: |
      CREATE TABLE users (id bigserial PRIMARY KEY, email varchar(255) NOT NULL UNIQUE);
      CREATE SEQUENCE attempts;
"""
PG_PHONE = PG_INIT + """  "0002_add_phone":
    sql: ALTER TABLE users ADD COLUMN phone varchar(32);
"""
PG_DROP = PG_PHONE + """  "0003_drop_users":
    sql: DROP TABLE users;
"""
# A sequence is not rolled back with its transaction: it counts how often the migration was tried.
PG_BREAKS = PG_PHONE + """  "0003_breaks":
    sql: SELECT nextval('attempts'); SELECT 1 / 0;
"""

# A table somebody made by hand: the shape of a database that holds it is the one config.cue's adopt pins for `taken`.
PG_BY_HAND = "CREATE TABLE users (id bigint PRIMARY KEY, email varchar(255) NOT NULL UNIQUE)"
PG_LIVE = f"""migrations:
  "0001_init":
    sql: {PG_BY_HAND}
    leaves: {{tables: [users], columns: [users.id, users.email]}}
"""
PG_LIVE_PHONE = PG_LIVE + """  "0002_add_phone":
    sql: ALTER TABLE users ADD COLUMN phone varchar(32)
    leaves: {columns: [users.phone]}
"""
# The second migration of a database where somebody made the index first.
PG_FOUND = PG_INIT + """  "0002_email_index":
    sql: CREATE INDEX users_email_lower ON users (lower(email))
    leaves: {indexes: [users_email_lower]}
"""
PG_AFTER_HAND = PG_FOUND + """  "0003_nothing":
    sql: SELECT 1
"""

# A view is state: made when the file says it, and made again when the file's text of it changes.
PG_VIEW = PG_AFTER_HAND + """definitions:
  active_emails:
    view: SELECT id, email FROM users WHERE email <> ''
"""
PG_VIEW_CHANGED = PG_AFTER_HAND + """definitions:
  active_emails:
    view: SELECT id, email, lower(email) AS lowered FROM users WHERE email <> ''
"""

# A view of the rule that has self_heal: changed by hand, a sync makes it again.
PG_HEALED = PG_INIT + """definitions:
  active_rows:
    view: SELECT id, email FROM users WHERE email <> ''
"""
PG_CITY = PG_PHONE + """  "0003_add_city":
    sql: ALTER TABLE users ADD COLUMN city varchar(64);
"""

ADOPTED_SHAPE = "93384d4ff73ddb3a7adc94ed421e0869b9368f83130224e6669b2e07acc08e96"      # as config.cue's adopt has it

MYSQL_INIT = """migrations:
  "0001_init":
    sql: CREATE TABLE users (id int PRIMARY KEY, email varchar(255) NOT NULL)
"""
MYSQL_PHONE = MYSQL_INIT + """  "0002_add_phone":
    sql: ALTER TABLE users ADD COLUMN phone varchar(32)
"""

MONGO_SCHEMA = """collections:
  users:
    indexes:
      email_1: {keys: [{field: email, order: 1}], unique: true}
    schema: db/users.cue
"""


def _sql(engine: str, query: str, database: str | None = None) -> list:
    """Run *query* in suite 31's database of *engine* (the sql-pg rule's `live` one, unless told), as somebody at its
    console would."""
    login = {"user": os.environ.get("SQL_USER", "vartrack"), "password": os.environ.get("SQL_PASSWORD", "VarTrack123")}
    database = database or (PG_DATABASES["live"] if engine == "postgres" else os.environ.get("SQL_DATABASE", "e2e_schema"))
    if engine == "postgres":
        conn = psycopg.connect(host=os.environ.get("POSTGRES_HOST", "postgres"), dbname=database, autocommit=True,
                               **login)
    else:
        conn = pymysql.connect(host=os.environ.get("MYSQL_HOST", "mysql"), database=database, autocommit=True, **login)
    try:
        with conn.cursor() as cursor:
            cursor.execute(query)
            return list(cursor.fetchall()) if cursor.description else []
    finally:
        conn.close()


def _columns(engine: str, table: str) -> list[str]:
    schema = "'public'" if engine == "postgres" else "DATABASE()"
    return [r[0] for r in _sql(engine, "SELECT column_name FROM information_schema.columns "
                                       f"WHERE table_schema = {schema} AND table_name = '{table}' ORDER BY ordinal_position")]


def _history(engine: str, database: str | None = None) -> list[str]:
    return [r[0] for r in _sql(engine, f"SELECT id FROM {MIGRATION_HISTORY} WHERE id <> '_fingerprint' ORDER BY id",
                               database)]


def _wait_until(holds, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if holds():
            return True
        time.sleep(1)
    return bool(holds())


def suite_31_database_schema(orchestrator, gitea, gitea_url):
    """A file of migrations, or of indexes and validators, is a database's structure: a push runs what has not run,
    once; a DROP nobody owned up to fails before the database is touched; a migration that failed is not tried again by
    the poll; a dropped Mongo index is put back; a local file and a pull-request environment are refused."""
    result = SuiteResult(31, "Database schemas are synced from Git", "config.cue", "sql-pg")
    banner("Suite 31: database schemas from Git")
    if not (HAS_SQL and HAS_MONGO):
        result.add_check("psycopg, pymysql and pymongo are available", False, "not installed")
        result.finish("fail")
        return result

    mongo = MongoClient("mongodb://mongo:27017", serverSelectionTimeoutMS=5000)

    def push(datasource: str, content: str, label: str) -> tuple[str, TaskOutcome | None]:
        sha = gitea.push_file_on(CONFIG_REPO, SCHEMA_FILES[datasource], content.encode(), f"e2e: {label}",
                                 SCHEMA_BRANCH)
        return sha, deliver(datasource, sha, label)

    def deliver(datasource: str, sha: str, label: str) -> TaskOutcome | None:
        task_id = trigger_push(orchestrator, datasource, SCHEMA_BRANCH, sha, gitea_url, [SCHEMA_FILES[datasource]])
        result.add_check(f"{label}: push accepted", task_id is not None, str(task_id))
        if not task_id:
            return None
        result.task_id = task_id
        return wait_for_task(orchestrator, task_id)

    def note(outcome: TaskOutcome) -> str:
        return "; ".join(str(f.get("note", "")) for f in outcome.files)

    def push_to(branch: str, content: str, label: str) -> TaskOutcome | None:
        sha = gitea.push_file_on(CONFIG_REPO, SCHEMA_FILES["sql-pg"], content.encode(), f"e2e: {label}", branch)
        task_id = trigger_push(orchestrator, "sql-pg", branch, sha, gitea_url, [SCHEMA_FILES["sql-pg"]])
        result.add_check(f"{label}: push accepted", task_id is not None, str(task_id))
        return wait_for_task(orchestrator, task_id) if task_id else None

    def push_rule(rule: str, branch: str, content: str, label: str) -> tuple[str, TaskOutcome | None]:
        """*content* as the file of *rule* on *branch*, delivered as the push it is: (the commit, what the task said)."""
        path = SCHEMA_FILES[rule]
        sha = gitea.push_file_on(CONFIG_REPO, path, content.encode(), f"e2e: {label}", branch)
        task_id = trigger_push(orchestrator, rule, branch, sha, gitea_url, [path])
        result.add_check(f"{label}: push accepted", task_id is not None, str(task_id))
        return sha, (wait_for_task(orchestrator, task_id) if task_id else None)

    ui_cache: list = []

    def ui_get(path: str, **params) -> tuple[int, dict]:
        """The web UI's API, as somebody signed in reads it: (status, body)."""
        if not ui_cache:
            ui_cache.append(ui_session(orchestrator, gitea_url))
        resp = ui_cache[0].get(f"{orchestrator}/v1/ui/{path}", params=params or None, timeout=60)
        try:
            return resp.status_code, resp.json()
        except ValueError:
            return resp.status_code, {}

    try:
        hold_git_poll()                  # until the check that the poll does not try a failed migration again
        for database in PG_DATABASES.values():          # one for each environment of the rule: varTrack makes none
            _sql("postgres", f"DROP DATABASE IF EXISTS {database} WITH (FORCE)", "e2e_schema")
            _sql("postgres", f"CREATE DATABASE {database}", "e2e_schema")
        _sql("mysql", f"DROP TABLE IF EXISTS users, {MIGRATION_HISTORY}")
        mongo.drop_database(SCHEMA_DB)
        for branch in (SCHEMA_BRANCH, SCHEMA_BRANCH_NEXT, SCHEMA_BRANCH_HELD, SCHEMA_BRANCH_TAKEN,
                       SCHEMA_BRANCH_HEALED, SCHEMA_BRANCH_STAGE, SCHEMA_BRANCH_PROD):
            gitea.delete_branch(CONFIG_REPO, branch)
            gitea.ensure_branch(CONFIG_REPO, branch)
        for name in SCHEMA_CUE:
            result.schema_commit = gitea.push_schema_file(
                name, Path(f"/e2e/schemas/cue/{name}").read_bytes(), "e2e: database schema files")
        result.schema_commit = gitea.push_bundle([])
        warmed = warm_schema(orchestrator, DEMO_TENANT)
        result.add_check("Schema registry warmed at the pushed commit",
                         warmed["schema_commit"] == result.schema_commit and warmed["rules_loaded"] > 0,
                         f"holds={warmed['schema_commit'][:12] or '(none)'} pushed={result.schema_commit[:12]}")

        # ── Postgres ──
        _, first = push("sql-pg", PG_INIT, "postgres, first")
        if first:
            check_synced(result, first, "postgres, first: ")
        result.add_check("postgres, first: the table is there", "email" in _columns("postgres", "users"),
                         str(_columns("postgres", "users")))
        phone_sha, second = push("sql-pg", PG_PHONE, "postgres, second")
        if second:
            check_synced(result, second, "postgres, second: ")
            result.add_check("postgres, second: only the new migration ran",
                             note(second) == "applied migration 0002_add_phone", note(second))
        result.add_check("postgres, second: the column is there", "phone" in _columns("postgres", "users"),
                         str(_columns("postgres", "users")))
        check_already_applied(result, deliver("sql-pg", phone_sha, "postgres, same again"), phone_sha,
                              "postgres, same again: ")

        # One rule, a database for each environment: the `next` branch changes e2e_schema_next, which has only the first.
        sha = gitea.push_file_on(CONFIG_REPO, SCHEMA_FILES["sql-pg"], PG_INIT.encode(), "e2e: postgres, next",
                                 SCHEMA_BRANCH_NEXT)
        task_id = trigger_push(orchestrator, "sql-pg", SCHEMA_BRANCH_NEXT, sha, gitea_url, [SCHEMA_FILES["sql-pg"]])
        next_run = wait_for_task(orchestrator, task_id) if task_id else None
        if next_run:
            check_synced(result, next_run, "postgres, next: ")
        result.add_check("postgres, next: its own database has the first migration only",
                         _history("postgres", PG_DATABASES["next"]) == ["0001_init"]
                         and "phone" not in [r[0] for r in _sql(
                             "postgres", "SELECT column_name FROM information_schema.columns WHERE table_name = 'users'",
                             PG_DATABASES["next"])],
                         str(_history("postgres", PG_DATABASES["next"])))
        result.add_check("postgres, next: the live database is untouched by it",
                         _history("postgres") == ["0001_init", "0002_add_phone"], str(_history("postgres")))

        # A step somebody did by hand is found: recorded as found, and not run again.
        _sql("postgres", "CREATE INDEX users_email_lower ON users (lower(email))", PG_DATABASES["next"])
        found = push_to(SCHEMA_BRANCH_NEXT, PG_FOUND, "postgres, a step done by hand")
        if found:
            result.add_check("postgres, a step done by hand: Task finished SUCCEEDED (nothing written: it was found)",
                             found.state == "SUCCEEDED", found.said())
            result.add_check("postgres, a step done by hand: it is found, and not run",
                             "found migration 0002_email_index: index users_email_lower is already there" in note(found),
                             note(found))
        result.add_check("postgres, a step done by hand: its row says found",
                         _sql("postgres", f"SELECT how FROM {MIGRATION_HISTORY} WHERE id = '0002_email_index'",
                              PG_DATABASES["next"]) == [("found",)], "")

        # A column added by hand is named in the sync's report, with the object and what happened to it.
        _sql("postgres", "ALTER TABLE users ADD COLUMN nickname text", PG_DATABASES["next"])
        named = push_to(SCHEMA_BRANCH_NEXT, PG_AFTER_HAND, "postgres, a column added by hand")
        if named:
            check_synced(result, named, "postgres, a column added by hand: ")
            result.add_check("postgres, a column added by hand: the sync names it",
                             "changed outside varTrack since the last sync: users.nickname" in note(named), note(named))
        _sql("postgres", "ALTER TABLE users DROP COLUMN nickname", PG_DATABASES["next"])    # the environment is quiet again

        # A view is a definition: made, recorded as defined, and made again when its text changes.
        view = push_to(SCHEMA_BRANCH_NEXT, PG_VIEW, "postgres, a view")
        if view:
            result.add_check("postgres, a view: it is made", "created view active_emails" in note(view), note(view))
        result.add_check("postgres, a view: it is there, and its row says defined",
                         _sql("postgres", "SELECT count(*) FROM pg_views WHERE viewname = 'active_emails'",
                              PG_DATABASES["next"]) == [(1,)]
                         and _sql("postgres", f"SELECT how, seen_sha256 IS NOT NULL FROM {MIGRATION_HISTORY} "
                                              f"WHERE id = 'definition:active_emails'",
                                  PG_DATABASES["next"]) == [("defined", True)], "")
        wider = push_to(SCHEMA_BRANCH_NEXT, PG_VIEW_CHANGED, "postgres, a view changed in Git")
        if wider:
            result.add_check("postgres, a view changed in Git: it is made again",
                             "replaced view active_emails" in note(wider), note(wider))
        result.add_check("postgres, a view changed in Git: the database has the new text",
                         _sql("postgres", "SELECT definition FROM pg_views WHERE viewname = 'active_emails'",
                              PG_DATABASES["next"])[0][0].find("lowered") >= 0, "")

        # A view changed by hand is named, and the web UI says what changed in it, in the database's own words. sql-pg has
        # no self_heal, so nothing puts it back by itself.
        definition_path = "rules/gitea/sql-pg/targets/next/definitions/active_emails"
        _, made = ui_get(definition_path)
        _sql("postgres", "CREATE OR REPLACE VIEW active_emails AS SELECT id, email, lower(email) AS lowered FROM users WHERE id > 100",
             PG_DATABASES["next"])
        _, by_hand = ui_get(definition_path)
        result.add_check("postgres, a view changed by hand: the web UI has the text as made and the text now",
                         made.get("state") == "same" and by_hand.get("state") == "changed"
                         and by_hand.get("madeAs") == made.get("madeAs") and "100" in (by_hand.get("now") or "")
                         and "100" not in by_hand.get("madeAs", ""), str(by_hand)[:300])
        result.add_check("postgres, a view changed by hand: Git's text is the one Git has, and sql-pg does not heal",
                         "lowered" in by_hand.get("git", "") and by_hand.get("selfHeal") is False, str(by_hand)[:200])

        def flagged() -> bool:
            _, listed = ui_get("rules/gitea/sql-pg/targets/next/keys")
            return any(k.get("key") == "active_emails" and k.get("detail") == "definition" and k.get("state") == "unmanaged"
                       and k.get("kind") == "view" and "changed outside varTrack" in k.get("reason", "")
                       for k in listed.get("keys", []))

        result.add_check("postgres, a view changed by hand: the keys list it as not counted, and says it is a definition",
                         _wait_until(flagged, 60), "")
        status, _ = ui_get("rules/gitea/sql-pg/targets/next/definitions/users")
        result.add_check("postgres, a view changed by hand: a name varTrack made no definition of is not found",
                         status == 404, str(status))
        _sql("postgres", f"CREATE OR REPLACE VIEW active_emails AS {made['madeAs']}", PG_DATABASES["next"])
        _, back = ui_get(definition_path)
        result.add_check("postgres, a view changed by hand: put back by hand, it reads as made again",
                         back.get("state") == "same", str(back)[:200])

        # A rule with self_heal makes it again at its next sync (the watcher starts none: a view changed by hand is
        # shown and not counted as drift).
        _, healed_first = push_rule("sql-pg-healed", SCHEMA_BRANCH_HEALED, PG_HEALED, "postgres, a view to heal")
        if healed_first:
            check_synced(result, healed_first, "postgres, a view to heal: ")
            result.add_check("postgres, a view to heal: it is made", "created view active_rows" in note(healed_first),
                             note(healed_first))
        _sql("postgres", "CREATE OR REPLACE VIEW active_rows AS SELECT id, email FROM users WHERE false",
             PG_DATABASES["healed"])
        _, hand = ui_get("rules/gitea/sql-pg-healed/targets/healed/definitions/active_rows")
        result.add_check("postgres, a view changed by hand and healed: the change is seen, and the rule would heal it",
                         hand.get("state") == "changed" and hand.get("selfHeal") is True, str(hand)[:200])
        healing = ui_sync(result, orchestrator, gitea_url, "sql-pg-healed", "healed", "postgres, a view changed by hand and healed: ")
        result.add_check("postgres, a view changed by hand and healed: the sync made it again from Git",
                         bool(healing) and "replaced view active_rows" in note(healing), note(healing) if healing else "")
        _, healed_now = ui_get("rules/gitea/sql-pg-healed/targets/healed/definitions/active_rows")
        result.add_check("postgres, a view changed by hand and healed: the database holds the text varTrack made",
                         healed_now.get("state") == "same" and "false" not in (healed_now.get("now") or ""),
                         str(healed_now)[:200])
        result.add_check("postgres, a view changed by hand and healed: one row for the view, and no migration ran twice",
                         _history("postgres", PG_DATABASES["healed"]) == ["0001_init", "definition:active_rows"],
                         str(_history("postgres", PG_DATABASES["healed"])))

        # A live database nothing has told the rule about is refused, and says its shape; the same database, named in
        # adopt, is taken over.
        for name in ("held", "taken"):
            _sql("postgres", PG_BY_HAND, PG_DATABASES[name])
        refused = push_to(SCHEMA_BRANCH_HELD, PG_LIVE, "postgres, a live database")
        said = (refused.message + " ".join(str(f.get("error", "")) for f in refused.files)) if refused else ""
        result.add_check("postgres, a live database: refused with its shape",
                         bool(refused) and refused.state == "FAILED" and "already holds 1 table and no varTrack history" in said
                         and "adopt: {held:" in said, said[:300])
        result.add_check("postgres, a live database: nothing was changed, not even the history table",
                         _sql("postgres", f"SELECT to_regclass('{MIGRATION_HISTORY}')", PG_DATABASES["held"]) == [(None,)],
                         "")
        pinned = re.search(r'shape: "([0-9a-f]{64})"', said)
        result.add_check("postgres, a live database: the shape it gives is the one config.cue pins for the taken one",
                         bool(pinned) and pinned.group(1) == ADOPTED_SHAPE, pinned.group(1) if pinned else said[:200])
        taken = push_to(SCHEMA_BRANCH_TAKEN, PG_LIVE_PHONE, "postgres, adopted")
        if taken:
            check_synced(result, taken, "postgres, adopted: ")
            result.add_check("postgres, adopted: the first migration is adopted and the second runs",
                             note(taken) == "adopted migration 0001_init; applied migration 0002_add_phone", note(taken))
        result.add_check("postgres, adopted: the history says how each row came to be",
                         _sql("postgres", f"SELECT id, how FROM {MIGRATION_HISTORY} WHERE id <> '_fingerprint' ORDER BY id",
                              PG_DATABASES["taken"]) == [("0001_init", "adopted"), ("0002_add_phone", "ran")], "")
        # What the web UI lists as the database's own history: each step, and how it came to be.
        status, adopted = ui_get("rules/gitea/sql-pg/targets/taken/history")
        rows = {r["id"]: r for r in adopted.get("rows", [])}
        result.add_check("postgres, history: each step says how it came to be",
                         status == 200 and adopted.get("supported") is True
                         and (rows.get("0001_init", {}).get("how"), rows.get("0002_add_phone", {}).get("how"))
                         == ("adopted", "ran") and adopted.get("total") == 2, f"{status} {str(adopted)[:300]}")
        result.add_check("postgres, history: a step that ran says its commit, file and how long it took",
                         bool(rows.get("0002_add_phone", {}).get("commit")) and rows["0002_add_phone"]["file"]
                         == SCHEMA_FILES["sql-pg"] and rows["0002_add_phone"]["tookMs"] >= 0
                         and bool(adopted.get("shape", {}) and adopted["shape"].get("commit")), str(rows)[:300])
        _, with_view = ui_get("rules/gitea/sql-pg/targets/next/history")
        kinds = {r["label"]: (r["kind"], r["how"]) for r in with_view.get("rows", [])}
        result.add_check("postgres, history: a step found done and a view made are told apart",
                         kinds.get("0002_email_index") == ("migration", "found")
                         and kinds.get("view active_emails") == ("definition", "defined"), str(kinds)[:300])
        status, _ = ui_get("rules/gitea/sql-pg/targets/nowhere/history")
        result.add_check("postgres, history: an environment never synced is not found", status == 404, str(status))

        # So that no failed sync is left behind for the browser tests: the refused database is emptied, and built.
        _sql("postgres", "DROP TABLE users", PG_DATABASES["held"])
        built = push_to(SCHEMA_BRANCH_HELD, PG_LIVE, "postgres, the refused database, emptied")
        result.add_check("postgres, the refused database, emptied: it is built from the file",
                         bool(built) and built.state == "SUCCEEDED"
                         and _history("postgres", PG_DATABASES["held"]) == ["0001_init"], built.said() if built else "")

        # Two databases of the rule side by side: the taken one has the second migration and its column, the rebuilt one
        # has the first only.
        resp = ui_session(orchestrator, gitea_url).get(
            f"{orchestrator}/v1/ui/rules/gitea/sql-pg/targets/taken/compare", params={"with_target": "held"}, timeout=60)
        said = [d.get("message") for d in (resp.json().get("differences") or [])] if resp.ok else []
        result.add_check("postgres, compare: a migration one database has and the other not is said",
                         "migration 0002_add_phone is in taken and not in held" in said, f"{resp.status_code} {said}"[:300])
        result.add_check("postgres, compare: so is the column it added",
                         "column users.phone is in taken and not in held" in said, str(said)[:300])
        result.add_check("postgres, compare: the migration both have differs only in how it came to be",
                         any(m.startswith("migration 0001_init differs:") and "adopted in taken" in m for m in said)
                         and not any(m.startswith("migration 0001_init is in") for m in said), str(said)[:300])
        missing = ui_session(orchestrator, gitea_url).get(
            f"{orchestrator}/v1/ui/rules/gitea/sql-pg/targets/taken/compare", params={"with_target": "nowhere"}, timeout=30)
        result.add_check("postgres, compare: an environment never synced is not found", missing.status_code == 404,
                         str(missing.status_code))

        _, dropped = push("sql-pg", PG_DROP, "postgres, DROP without destructive")
        if dropped:
            check_rejected(result, dropped, "0003_drop_users", "postgres, DROP without destructive: ")
        result.add_check("postgres, DROP without destructive: the table is still there",
                         "email" in _columns("postgres", "users") and _history("postgres") == ["0001_init",
                                                                                             "0002_add_phone"],
                         str(_history("postgres")))

        _, broken = push("sql-pg", PG_BREAKS, "postgres, failing migration")
        if broken:
            check_rejected(result, broken, "failed at 0003_breaks", "postgres, failing migration: ")
        tried = _sql("postgres", "SELECT last_value FROM attempts")[0][0]
        release_git_poll()
        time.sleep(25)                                    # the poll passes every 10 s
        hold_git_poll()
        after = _sql("postgres", "SELECT last_value FROM attempts")[0][0]
        result.add_check("postgres, failing migration: the Git poll does not try it again", tried == after == 1,
                         f"tried {tried} time(s), then {after}")

        # ── MySQL ──
        _, first = push("sql-mysql", MYSQL_INIT, "mysql, first")
        if first:
            check_synced(result, first, "mysql, first: ")
        phone_sha, second = push("sql-mysql", MYSQL_PHONE, "mysql, second")
        if second:
            check_synced(result, second, "mysql, second: ")
        result.add_check("mysql, second: both migrations ran once",
                         _history("mysql") == ["0001_init", "0002_add_phone"] and "phone" in _columns("mysql", "users"),
                         str(_history("mysql")))
        check_already_applied(result, deliver("sql-mysql", phone_sha, "mysql, same again"), phone_sha,
                              "mysql, same again: ")

        # ── MongoDB: a dropped index is put back by the watcher ──
        users = mongo[SCHEMA_DB]["users"]
        users.insert_many([{"email": "ada@example.com"}, {"name": "has no email"}])   # there before the file
        _, made = push("mongo-schema", MONGO_SCHEMA, "mongo, first")
        if made:
            check_synced(result, made, "mongo, first: ")
            result.add_check("mongo, first: the plan counts the documents the validator fails",
                             "1 of about 2 documents fail it" in note(made), note(made)[:200])
        result.add_check("mongo, first: the unique index is there",
                         users.index_information().get("email_1", {}).get("unique") is True,
                         str(sorted(users.index_information())))
        users.drop_index("email_1")
        healed = _wait_until(lambda: "email_1" in users.index_information(), 90)
        result.add_check("mongo, drift: the watcher put the dropped index back", healed,
                         str(sorted(users.index_information())))

        # ── MongoDB: the validator is the CUE schema's, and a hand edit of it is put back ──
        def validator() -> dict:
            found = list(mongo[SCHEMA_DB].list_collections(filter={"name": "users"}))
            return ((found[0].get("options") or {}).get("validator") or {}).get("$jsonSchema", {}) if found else {}

        result.add_check("mongo, validator: it is db/users.cue converted, titled with its path",
                         validator().get("title") == "db/users.cue" and validator().get("required") == ["email"],
                         str(validator())[:200])
        try:
            users.insert_one({"name": "refused: no email"})
            refused = False
        except Exception:
            refused = True
        result.add_check("mongo, validator: a document the schema refuses is refused by the database", refused)
        mongo[SCHEMA_DB].command("collMod", "users", validator={})
        put_back = _wait_until(lambda: validator().get("title") == "db/users.cue", 90)
        result.add_check("mongo, validator: a validator removed by hand is put back by the watcher", put_back,
                         str(validator())[:200])

        # ── MongoDB: a unique index over values that repeat is refused before anything is made ──
        unique_name = MONGO_SCHEMA.replace(
            "unique: true}\n", "unique: true}\n      name_1: {keys: [{field: name, order: 1}], unique: true}\n", 1)
        sparse_name = MONGO_SCHEMA.replace(
            "unique: true}\n", "unique: true}\n      name_1: {keys: [{field: name, order: 1}], unique: true, sparse: true}\n", 1)
        users.insert_one({"email": "noname@example.com"})            # two documents now have no name
        _, missing = push("mongo-schema", unique_name, "mongo, a unique index over documents without the field")
        if missing:
            check_rejected(result, missing, "index name_1 is unique, and", "mongo, unique index: ")
            result.add_check("mongo, unique index: documents without the field are named as the repeat, with counts and no value",
                             "(one of them is a missing name)" in (missing.message + str(missing.files))
                             and "ada@example.com" not in (missing.message + str(missing.files)), missing.said())
        users.insert_many([{"email": "dup1@example.com", "name": "dup"}, {"email": "dup2@example.com", "name": "dup"}])
        _, repeated = push("mongo-schema", sparse_name, "mongo, a unique sparse index over values that repeat")
        if repeated:
            check_rejected(result, repeated, "1 value repeats, in 2 documents", "mongo, unique sparse index: ")
        result.add_check("mongo, unique index: nothing was made", "name_1" not in users.index_information(),
                         str(sorted(users.index_information())))
        users.delete_one({"email": "dup2@example.com"})
        _, unique_made = push("mongo-schema", sparse_name, "mongo, a unique sparse index once nothing repeats")
        if unique_made:
            check_synced(result, unique_made, "mongo, unique index, no repeats: ")
            result.add_check("mongo, unique index, no repeats: the plan says none repeats and the index is made",
                             "create index users.name_1: no value repeats" in note(unique_made)
                             and users.index_information().get("name_1", {}).get("unique") is True, note(unique_made)[:200])
        users.delete_many({"name": "dup"})
        users.delete_one({"email": "noname@example.com"})
        if "name_1" in users.index_information():
            users.drop_index("name_1")
        _, mongo_back = push("mongo-schema", MONGO_SCHEMA, "mongo, put back")
        result.add_check("mongo, put back: the file as it was applies, and no failed sync is left",
                         bool(mongo_back) and mongo_back.state == "SUCCEEDED", mongo_back.said() if mongo_back else "no task")

        # ── A local file never changes a database ──
        token = requests.post(f"{gitea_url}/api/v1/users/demo-admin/tokens", timeout=15,
                              auth=(gitea.auth[0], gitea.auth[1]),
                              json={"name": f"e2e-schema-{uuid.uuid4().hex[:6]}", "scopes": ["all"]}).json()["sha1"]
        resp = requests.post(f"{os.environ.get('GATEWAY_URL', 'http://gateway:5657')}/v1/cli/sync", timeout=30,
                             headers={"Authorization": f"Bearer {token}", "X-Git-Platform": "gitea"},
                             json={"rule": "sql-pg", "env": SCHEMA_ENV, "file_path": SCHEMA_FILES["sql-pg"],
                                   "content": PG_PHONE, "tenant_id": DEMO_TENANT})
        result.add_check("vt sync of a local file: accepted as a task", resp.status_code == 202,
                         f"{resp.status_code} {resp.text[:160]}")
        if resp.status_code == 202:
            local = wait_for_task(orchestrator, resp.json()["task_id"])
            said = local.message + " ".join(str(f.get("error", "")) for f in local.files)
            result.add_check("vt sync of a local file: refused",
                             local.state == "FAILED" and "synced from Git only" in said, said[:200])

        # ── A pull request's file, dry run from vt: what would run, and nothing changed ──
        gateway = os.environ.get("GATEWAY_URL", "http://gateway:5657")

        def vt_dry_run(rule: str, env: str, content: str, label: str) -> TaskOutcome | None:
            resp = requests.post(f"{gateway}/v1/cli/sync", timeout=30,
                                 headers={"Authorization": f"Bearer {token}", "X-Git-Platform": "gitea"},
                                 json={"rule": rule, "env": env, "file_path": SCHEMA_FILES[rule], "content": content,
                                       "tenant_id": DEMO_TENANT, "dry_run": True})
            result.add_check(f"{label}: accepted as a task", resp.status_code == 202, f"{resp.status_code} {resp.text[:160]}")
            return wait_for_task(orchestrator, resp.json()["task_id"]) if resp.status_code == 202 else None

        ledger_before = ui_get("rules/gitea/sql-pg")[1]
        dry = vt_dry_run("sql-pg", SCHEMA_ENV, PG_CITY, "vt dry run of a pull request's file")
        if dry:
            planned = [step for f in dry.files for step in (f.get("would_change") or {}).get("added", [])]
            result.add_check("vt dry run of a pull request's file: it succeeded and says it is a dry run",
                             dry.state == "SUCCEEDED" and dry.dry_run is True, dry.said())
            result.add_check("vt dry run of a pull request's file: it lists the new migration, and only that",
                             planned == ["apply migration 0003_add_city"], str(planned))
        result.add_check("vt dry run of a pull request's file: the database and its history are unchanged",
                         _history("postgres") == ["0001_init", "0002_add_phone"]
                         and "city" not in _columns("postgres", "users"), str(_history("postgres")))
        ledger_after = ui_get("rules/gitea/sql-pg")[1]

        def sync_of(view: dict) -> list:
            return [(t.get("env"), (t.get("lastSync") or {}).get("taskId")) for t in view.get("targets", [])]

        result.add_check("vt dry run of a pull request's file: no environment has a new sync",
                         sync_of(ledger_before) == sync_of(ledger_after) and bool(sync_of(ledger_after)),
                         str(sync_of(ledger_after))[:200])
        empty = vt_dry_run("sql-pg-staged", "stage", PG_INIT, "vt dry run against a database with no history yet")
        if empty:
            planned = [step for f in empty.files for step in (f.get("would_change") or {}).get("added", [])]
            result.add_check("vt dry run against a database with no history yet: it would run the first migration",
                             empty.state == "SUCCEEDED" and planned == ["apply migration 0001_init"], f"{empty.said()} {planned}")
        result.add_check("vt dry run against a database with no history yet: it made no history table there",
                         _sql("postgres", f"SELECT to_regclass('{MIGRATION_HISTORY}')", PG_DATABASES["stage"]) == [(None,)], "")

        # ── Production waits for staging, is listed, then follows ──
        waiting_why = "waiting for stage: migration 0001_init is not applied there yet"
        prod_sha, held_back = push_rule("sql-pg-staged", SCHEMA_BRANCH_PROD, PG_INIT, "postgres, production before staging")

        def prod_target() -> dict:
            _, view = ui_get("rules/gitea/sql-pg-staged")
            return next((t for t in view.get("targets", []) if t.get("env") == "prod"), {})

        def wait_events() -> list[dict]:
            _, listed = ui_get("events", rule="gitea/sql-pg-staged", limit=200)
            return [e for e in listed.get("events", []) if e.get("reason") == "SyncWaiting" and e.get("env") == "prod"]

        if held_back:
            result.add_check("production waits: the task succeeds and writes nothing",
                             held_back.state == "SUCCEEDED" and not any(f.get("written") for f in held_back.files),
                             held_back.said())
            result.add_check("production waits: the file says what staging lacks",
                             any(f.get("waiting") == waiting_why for f in held_back.files),
                             str([f.get("waiting") for f in held_back.files]))
        result.add_check("production waits: no database table was made in it",
                         _sql("postgres", f"SELECT to_regclass('{MIGRATION_HISTORY}')", PG_DATABASES["prod"]) == [(None,)], "")
        target = prod_target()
        result.add_check("production waits: the environment says so, which lists it under Needs attention",
                         (target.get("lastSync") or {}).get("waiting") == waiting_why, str(target.get("lastSync"))[:300])
        result.add_check("production waits: exactly one event says so", len(wait_events()) == 1, str(wait_events())[:300])
        again = trigger_push(orchestrator, "sql-pg-staged", SCHEMA_BRANCH_PROD, prod_sha, gitea_url, [SCHEMA_FILES["sql-pg-staged"]])
        retry = wait_for_task(orchestrator, again) if again else None
        result.add_check("production waits: the retry finds the same thing missing, and adds no event",
                         bool(retry) and any(f.get("waiting") == waiting_why for f in retry.files) and len(wait_events()) == 1,
                         f"{retry.said() if retry else 'no task'} {len(wait_events())} event(s)")
        _, staged = push_rule("sql-pg-staged", SCHEMA_BRANCH_STAGE, PG_INIT, "postgres, staging")
        if staged:
            check_synced(result, staged, "postgres, staging: ")
        result.add_check("postgres, staging: its own database has the migration",
                         _history("postgres", PG_DATABASES["stage"]) == ["0001_init"],
                         str(_history("postgres", PG_DATABASES["stage"])))
        result.add_check("postgres, staging: production still has none, until the poll brings it",
                         _sql("postgres", f"SELECT to_regclass('{MIGRATION_HISTORY}')", PG_DATABASES["prod"]) == [(None,)], "")
        release_git_poll()
        followed = _wait_until(lambda: _sql("postgres", "SELECT to_regclass('vartrack_schema_history')",
                                            PG_DATABASES["prod"]) != [(None,)]
                               and _history("postgres", PG_DATABASES["prod"]) == ["0001_init"], 120)
        hold_git_poll()
        result.add_check("production follows staging by itself, with no push of its own to production", followed,
                         str(_history("postgres", PG_DATABASES["prod"]) if followed else "still waiting"))
        result.add_check("production follows staging: it is no longer waiting",
                         _wait_until(lambda: not (prod_target().get("lastSync") or {}).get("waiting"), 60),
                         str(prod_target().get("lastSync"))[:200])

        # ── A pull request never changes a database: the rule that says so is not loaded ──
        gitea.push_bundle([{"platform": "gitea", "datasource": "sql-pg", "pr_as_env": True,
                            "repositories": ["vartrack-demo/demo-configs"]}])
        warm_schema(orchestrator, DEMO_TENANT)
        refused = deliver("sql-pg", phone_sha, "pr_as_env on a database rule")
        said = (refused.message + " ".join(str(f.get("error", "")) for f in refused.files)) if refused else ""
        result.add_check("pr_as_env on a database rule: refused at load",
                         bool(refused) and refused.state == "FAILED" and "never changes a database" in said, said[:200])
        gitea.push_bundle([])
        warm_schema(orchestrator, DEMO_TENANT)

        # ── Put back: the file as it was applied, so the browser tests find no failed sync on sql-pg ──
        _, back = push("sql-pg", PG_PHONE, "postgres, put back")
        result.add_check("postgres, put back: the sync succeeds", bool(back) and back.state == "SUCCEEDED",
                         back.said() if back else "no task")
        result.add_check("postgres, put back: no migration ran", _history("postgres") == ["0001_init", "0002_add_phone"],
                         str(_history("postgres")))

        result.finish("pass" if all(c["passed"] for c in result.checks) else "fail")
    except Exception as exc:
        result.error = traceback.format_exc()
        err(f"Suite 31 raised exception: {exc}")
        result.finish("fail")
    finally:
        try:
            gitea.push_bundle([])
            warm_schema(orchestrator, DEMO_TENANT)
        finally:
            # Held, as suite 30 leaves it: the browser tests push commits a poll pass would sync behind their backs.
            hold_git_poll()
            mongo.close()
    return result


# ─────────────────────────────────────────────────────────────────────────────
# Suite 32 — an OCI registry as the sink
# ─────────────────────────────────────────────────────────────────────────────
#
# config.cue's oci-config datasource pushes to this stack's registry, which asks for a password. What a cluster would
# see is checked there, as it would read it: the tag, the files in the artifact, the immutable tag of the commit, and
# the digest, which is what Flux or Argo CD would apply and what a signature would name.

OCI_BRANCHES = {"e2e-live": "e2e-oci-live", "e2e-next": "e2e-oci-next"}     # environment -> the branch that feeds it
OCI_SOURCE = "e2e-oci/settings.yaml"
OCI_SCHEMA = Path("/e2e/schemas/cue/oci-sink.cue")      # what the rule's schema_map checks the file by
OCI_REPOSITORY = "vartrack/e2e-config"
OCI_RUN = uuid.uuid4().hex[:8]                          # a stack that keeps its registry never finds an old artifact the same
OCI_FILE = f"""# the checkout service
replicas: 3
debug: false
hosts:
  - a.internal
  - b.internal
image:
  tag: "1.0"
run: "{OCI_RUN}"
""".encode()
OCI_CHANGED = OCI_FILE.replace(b"replicas: 3", b"replicas: 5")
OCI_SECRET = OCI_CHANGED + b'password: "@secret(secret/vartrack/configs#database.password)"\n'


def _oci_path(env: str) -> str:
    return f"checkout/{env}/settings.yaml"


def _registry(method: str, path: str, **kw):
    host = os.environ.get("REGISTRY_HOST", "registry:5000")
    auth = (os.environ.get("REGISTRY_USER", ""), os.environ.get("REGISTRY_PASSWORD", ""))
    return requests.request(method, f"http://{host}/v2/{OCI_REPOSITORY}/{path}", auth=auth, timeout=30, **kw)


_OCI_ACCEPT = {"Accept": "application/vnd.oci.image.manifest.v1+json"}


def _oci_digest(tag: str) -> str | None:
    """The digest a tag points at, as `docker manifest inspect` or Flux's HEAD would read it."""
    r = _registry("HEAD", f"manifests/{tag}", headers=_OCI_ACCEPT)
    return r.headers.get("Docker-Content-Digest") if r.status_code == 200 else None


def _oci_manifest(ref: str) -> dict:
    r = _registry("GET", f"manifests/{ref}", headers=_OCI_ACCEPT)
    r.raise_for_status()
    return r.json()


def _oci_pull(ref: str) -> dict[str, bytes] | None:
    """The files of the artifact a tag (or digest) names, unpacked as Flux unpacks the layer; None when there is none."""
    import gzip
    import io
    import tarfile

    r = _registry("GET", f"manifests/{ref}", headers=_OCI_ACCEPT)
    if r.status_code != 200:
        return None
    layer = r.json()["layers"][0]
    blob = _registry("GET", f"blobs/{layer['digest']}")
    blob.raise_for_status()
    with tarfile.open(fileobj=io.BytesIO(gzip.decompress(blob.content))) as tar:
        return {m.name: tar.extractfile(m).read() for m in tar.getmembers() if m.isfile()}


def _oci_push_by_hand(tag: str, files: dict[str, bytes]) -> str:
    """Point *tag* at an artifact made with the registry's own API, as someone with `oras push` would. Its digest."""
    import gzip
    import hashlib
    import io
    import tarfile

    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tar:
        for name, content in sorted(files.items()):
            info = tarfile.TarInfo(name)
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))
    layer = gzip.compress(raw.getvalue())

    def sha(data: bytes) -> str:
        return "sha256:" + hashlib.sha256(data).hexdigest()

    def upload(data: bytes) -> str:
        started = _registry("POST", "blobs/uploads/")
        started.raise_for_status()
        location = started.headers["Location"]
        target = location if location.startswith("http") else f"http://{os.environ.get('REGISTRY_HOST', 'registry:5000')}{location}"
        done = requests.put(target + ("&" if "?" in target else "?") + f"digest={sha(data)}", data=data, timeout=30,
                            auth=(os.environ.get("REGISTRY_USER", ""), os.environ.get("REGISTRY_PASSWORD", "")),
                            headers={"Content-Type": "application/octet-stream"})
        done.raise_for_status()
        return sha(data)

    manifest = json.dumps({
        "schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "config": {"mediaType": "application/vnd.oci.empty.v1+json", "digest": upload(b"{}"), "size": 2},
        "layers": [{"mediaType": "application/vnd.oci.image.layer.v1.tar+gzip", "digest": upload(layer), "size": len(layer)}],
        "annotations": {"by": "hand"},
    }, sort_keys=True, separators=(",", ":")).encode()
    put = _registry("PUT", f"manifests/{tag}", data=manifest, headers={"Content-Type": "application/vnd.oci.image.manifest.v1+json"})
    put.raise_for_status()
    return sha(manifest)


def suite_32_oci_sink(orchestrator, gitea, gitea_url, oci_rules):
    """An OCI sink pushes a rule's file as one artifact per environment: the bytes Git has, the moving tag and the
    commit's immutable one, nothing pushed when nothing changed, never a secret. A tag moved by hand reads as drift,
    naming both digests, and the next sync puts it back on the artifact varTrack pushed."""
    result = SuiteResult(32, "An OCI registry is a sink: one artifact per environment, and never a secret",
                         "16_oci_sink.json", oci_rules[0]["datasource"])
    banner("Suite 32: an OCI registry as the sink")
    datasource = oci_rules[0]["datasource"]
    tenant = oci_rules[0].get("tenant_id", DEMO_TENANT)

    def push(env: str, content: bytes) -> tuple[str, TaskOutcome | None]:
        sha = gitea.push_file_on(CONFIG_REPO, OCI_SOURCE, content, f"e2e: oci sink, {env}", OCI_BRANCHES[env])
        return sha, sync(env, sha)

    def sync(env: str, sha: str) -> TaskOutcome | None:
        task_id = trigger_push(orchestrator, datasource, OCI_BRANCHES[env], sha, gitea_url, [OCI_SOURCE])
        result.add_check(f"{env}: push accepted", task_id is not None, str(task_id))
        if not task_id:
            return None
        result.task_id = task_id
        return wait_for_task(orchestrator, task_id)

    try:
        for env, branch in OCI_BRANCHES.items():
            gitea.delete_branch(CONFIG_REPO, branch)
            gitea.ensure_branch(CONFIG_REPO, branch)
            _forget_let_go_target(datasource, env, tenant)
        gitea.push_schema_file("oci/settings.cue", OCI_SCHEMA.read_bytes(), "e2e: oci sink schema")
        result.schema_commit = gitea.push_bundle(oci_rules)
        warmed = warm_schema(orchestrator, tenant)
        result.add_check("Schema registry warmed at the pushed commit",
                         warmed["schema_commit"] == result.schema_commit and warmed["rules_loaded"] > 0,
                         f"rules={warmed['rules_loaded']} holds={warmed['schema_commit'][:12] or '(none)'} "
                         f"pushed={result.schema_commit[:12]}")

        # ── The first sync: the file as Git has it, under the moving tag and the commit's own ──
        sha, first = push("e2e-live", OCI_FILE)
        if first:
            check_synced(result, first, "first: ")
        pushed = _oci_digest("e2e-live")
        result.add_check("first: the tag holds the file byte for byte, comments and types kept, in its folder",
                         _oci_pull("e2e-live") == {_oci_path("e2e-live"): OCI_FILE}, str(_oci_pull("e2e-live"))[:200])
        result.add_check("first: the commit's immutable tag names the same digest",
                         pushed is not None and _oci_digest(f"e2e-live-{sha[:12]}") == pushed,
                         f"{pushed} {_oci_digest(f'e2e-live-{sha[:12]}')}")
        manifest = _oci_manifest("e2e-live") if pushed else {}
        notes = manifest.get("annotations", {})
        result.add_check("first: the manifest says what it came from",
                         notes.get("org.opencontainers.image.revision") == f"{OCI_BRANCHES['e2e-live']}@sha1:{sha}"
                         and notes.get("io.vartrack.rule") == f"gitea/{datasource}"
                         and notes.get("io.vartrack.env") == "e2e-live" and notes.get("io.vartrack.tenant") == tenant,
                         str(notes)[:240])
        result.add_check("first: the layer is the standard tar+gzip that Flux and Argo CD both read",
                         [layer.get("mediaType") for layer in manifest.get("layers", [])]
                         == ["application/vnd.oci.image.layer.v1.tar+gzip"], str(manifest.get("layers"))[:200])

        # ── The same commit again: nothing to push ──
        r = redis_lib.Redis(host="redis", port=6379, db=0, socket_timeout=5, decode_responses=True)
        try:
            forget_applied(r, datasource)          # so the sink itself is asked, and finds the artifact as it is
        finally:
            r.close()
        again = sync("e2e-live", sha)
        result.add_check("unchanged: the task finished SUCCEEDED", bool(again) and again.state == "SUCCEEDED",
                         again.said() if again else "no task")
        result.add_check("unchanged: the tag still names the same digest", _oci_digest("e2e-live") == pushed,
                         f"{_oci_digest('e2e-live')} {pushed}")

        # ── A change moves the tag; the first commit's tag still pulls the old file ──
        changed_sha, changed = push("e2e-live", OCI_CHANGED)
        if changed:
            check_synced(result, changed, "change: ")
        moved = _oci_digest("e2e-live")
        result.add_check("change: the moving tag names a new digest", moved is not None and moved != pushed,
                         f"{pushed} -> {moved}")
        result.add_check("change: the moving tag holds the new value",
                         _oci_pull("e2e-live") == {_oci_path("e2e-live"): OCI_CHANGED}, "")
        result.add_check("change: the first commit's immutable tag still pulls the old file, and its digest is the old one",
                         _oci_digest(f"e2e-live-{sha[:12]}") == pushed
                         and _oci_pull(f"e2e-live-{sha[:12]}") == {_oci_path("e2e-live"): OCI_FILE}, "")
        result.add_check("change: the new commit has its own immutable tag",
                         _oci_digest(f"e2e-live-{changed_sha[:12]}") == moved, "")

        # ── A second environment has a tag of its own ──
        _, other = push("e2e-next", OCI_FILE)
        if other:
            check_synced(result, other, "second environment: ")
        result.add_check("second environment: its own tag, and the first is untouched",
                         _oci_pull("e2e-next") == {_oci_path("e2e-next"): OCI_FILE} and _oci_digest("e2e-live") == moved, "")

        # ── Someone moves the tag by hand ──
        edited = _oci_push_by_hand("e2e-live", {_oci_path("e2e-live"): OCI_CHANGED.replace(b"replicas: 5", b"replicas: 9")})
        session = ui_session(orchestrator, gitea_url)
        time.sleep(3)       # longer than the stack's UI_COMPARE_TTL_SECONDS
        state = _drift_of(session, orchestrator, datasource, "e2e-live")
        result.add_check("hand move: the environment reads drifted", state == "drifted", state)
        resp = session.get(f"{orchestrator}/v1/ui/rules/gitea/{datasource}/targets/e2e-live/keys", timeout=40)
        keys = resp.json() if resp.ok else {}
        entries = keys.get("keys", keys) if isinstance(keys, dict) else keys
        replicas = next((e for e in entries if isinstance(e, dict) and e.get("key") == "replicas"), {})
        result.add_check("hand move: the changed key says the tag was moved, with both digests",
                         replicas.get("state") == "drifted" and "moved outside varTrack" in str(replicas.get("reason"))
                         and edited in str(replicas.get("reason")) and moved in str(replicas.get("reason")),
                         f"{resp.status_code} {replicas}"[:300])
        # A push of the same commit would write nothing: a UI Sync is what puts the tag back.
        restored = ui_sync(result, orchestrator, gitea_url, datasource, "e2e-live", "hand move: ")
        result.add_check("hand move: syncing again puts the tag back on the artifact varTrack pushed, no new one",
                         bool(restored) and restored.state == "SUCCEEDED" and _oci_digest("e2e-live") == moved,
                         f"{restored.said() if restored else 'no task'} now={_oci_digest('e2e-live')} want={moved}")

        # ── A secret is never pushed ──
        held = _oci_digest("e2e-live")
        _, secret = push("e2e-live", OCI_SECRET)
        if secret:
            check_rejected(result, secret, "has secrets in it", "secret: ")
        result.add_check("secret: the tag did not move", _oci_digest("e2e-live") == held, "")
        result.add_check("secret: the artifact still holds the file without it",
                         _oci_pull("e2e-live") == {_oci_path("e2e-live"): OCI_CHANGED}, "")

        # The refused push is left as the environment's last sync, and the browser tests run on this stack and expect
        # nothing in it to need attention: end on the file without the secret.
        _, fixed = push("e2e-live", OCI_CHANGED)
        result.add_check("secret: the next push without it succeeds",
                         bool(fixed) and fixed.state == "SUCCEEDED", fixed.said() if fixed else "no task")

        result.finish("pass" if all(c["passed"] for c in result.checks) else "fail")
    except Exception as exc:
        result.error = traceback.format_exc()
        err(f"Suite 32 raised exception: {exc}")
        result.finish("fail")
    finally:
        try:
            for branch in OCI_BRANCHES.values():
                gitea.delete_branch(CONFIG_REPO, branch)
            gitea.push_bundle([])
            warm_schema(orchestrator, tenant)
        except Exception:
            pass
        # Held, as suites 30 and 31 leave it: the browser tests push commits a poll pass would sync behind their backs.
        hold_git_poll()

    colour_code = colour.GREEN if result.status == "pass" else colour.RED
    print(f"\n  {colour_code}→ Suite 32 {result.status.upper()} ({result.duration_ms:.0f} ms){colour.NC}")
    return result


# ─────────────────────────────────────────────────────────────────────────────
# Suite 33 — config values in SQL tables
# ─────────────────────────────────────────────────────────────────────────────
#
# sql-config (Postgres) keeps a row for each key, in a table for each environment, and tells a channel when a sync changed
# something. sql-config-file (MySQL) keeps a row for each file. What an application would read is checked in the tables.

SQLCFG_BRANCHES = {"live": "e2e-sqlcfg", "next": "e2e-sqlcfg-next"}     # environment -> the branch that feeds it
SQLCFG_PATH = "e2e-sql/config.yaml"
SQLFILE_BRANCH = "e2e-sqlfile"
SQLFILE_PATH = "e2e-sql/file.yaml"
SQLCFG_SCHEMA = Path("/e2e/schemas/cue/sql-config.cue")
SQLCFG_CHANNEL = "e2e_config"
SQLCFG_DATABASE = "e2e_schema"              # both engines' database of the stack
SQLFILE_TABLE = "e2e_config_file"
SQLCFG_V1 = """# the checkout service
app:
  name: checkout
  replicas: 3
database:
  host: db.internal
  port: 5432
"""
SQLCFG_V2 = SQLCFG_V1.replace("replicas: 3", "replicas: 5")
SQLCFG_V3 = SQLCFG_V2.replace("  port: 5432\n", "")
SQLCFG_KEYS_V1 = {"app.name": "checkout", "app.replicas": "3", "database.host": "db.internal", "database.port": "5432"}


def _values(table: str) -> dict[str, str]:
    """{key: value} of a Postgres values table, as an application would read it."""
    return {k: v for k, v in _sql("postgres", f'SELECT "key", "value" FROM {table} WHERE "key" IS NOT NULL',
                                  SQLCFG_DATABASE)}


def _stamps(table: str) -> dict[str, str]:
    return {k: c for k, c in _sql("postgres", f'SELECT "key", _vt_commit FROM {table} WHERE "key" IS NOT NULL',
                                  SQLCFG_DATABASE)}


def _updated(engine: str, table: str) -> list:
    database = SQLCFG_DATABASE
    return _sql(engine, f"SELECT _vt_updated_at FROM {table} ORDER BY _vt_id", database)


def _reasons(session, orchestrator, datasource: str, env: str) -> str:
    resp = session.get(f"{orchestrator}/v1/ui/rules/gitea/{datasource}/targets/{env}/keys", timeout=40)
    return json.dumps(resp.json()) if resp.ok else f"{resp.status_code}"


def suite_33_sql_config_values(orchestrator, gitea, gitea_url, key_rules, file_rules):
    """A SQL datasource stores config values like every other sink: a row for each key (Postgres) or for each file
    (MySQL), a table for each environment, one transaction for a sync, a row that holds the value left alone, a value
    changed by hand read as drift and put back, a key that left Git deleted, and a notification only for a change."""
    result = SuiteResult(33, "SQL tables hold config values: a row for each key or file, and a signal for a change",
                         "17_sql_config.json", key_rules[0]["datasource"])
    banner("Suite 33: config values in SQL tables")
    if not HAS_SQL:
        result.add_check("psycopg and pymysql are available", False, "not installed")
        result.finish("fail")
        return result
    key_ds, file_ds = key_rules[0]["datasource"], file_rules[0]["datasource"]
    tenant = key_rules[0].get("tenant_id", DEMO_TENANT)
    tables = {env: f"e2e_config_{env}" for env in SQLCFG_BRANCHES}

    def push(datasource: str, branch: str, path: str, content: str, label: str) -> tuple[str, TaskOutcome | None]:
        sha = gitea.push_file_on(CONFIG_REPO, path, content.encode(), f"e2e: {label}", branch)
        return sha, sync(datasource, branch, path, sha, label)

    def sync(datasource: str, branch: str, path: str, sha: str, label: str) -> TaskOutcome | None:
        task_id = trigger_push(orchestrator, datasource, branch, sha, gitea_url, [path])
        result.add_check(f"{label}: push accepted", task_id is not None, str(task_id))
        if not task_id:
            return None
        result.task_id = task_id
        return wait_for_task(orchestrator, task_id)

    def forget() -> None:
        r = _broker()
        try:
            forget_applied(r, key_ds)
            forget_applied(r, file_ds)
        finally:
            r.close()

    listener = None
    try:
        for table in tables.values():
            _sql("postgres", f"DROP TABLE IF EXISTS {table}", SQLCFG_DATABASE)
        _sql("mysql", f"DROP TABLE IF EXISTS {SQLFILE_TABLE}")
        for branch in (*SQLCFG_BRANCHES.values(), SQLFILE_BRANCH):
            gitea.delete_branch(CONFIG_REPO, branch)
            gitea.ensure_branch(CONFIG_REPO, branch)
        for datasource, env in ((key_ds, "live"), (key_ds, "next"), (file_ds, "live")):
            _forget_let_go_target(datasource, env, tenant)
        gitea.push_schema_file("sql/config.cue", SQLCFG_SCHEMA.read_bytes(), "e2e: sql config schema")
        result.schema_commit = gitea.push_bundle([*key_rules, *file_rules])
        warmed = warm_schema(orchestrator, tenant)
        result.add_check("Schema registry warmed at the pushed commit",
                         warmed["schema_commit"] == result.schema_commit and warmed["rules_loaded"] > 0,
                         f"rules={warmed['rules_loaded']} holds={warmed['schema_commit'][:12] or '(none)'} "
                         f"pushed={result.schema_commit[:12]}")

        # ── A row for each key: the table is made by the first sync ──
        live = SQLCFG_BRANCHES["live"]
        sha, first = push(key_ds, live, SQLCFG_PATH, SQLCFG_V1, "keys, first")
        if first:
            check_synced(result, first, "keys, first: ")
        result.add_check("keys, first: a row for each key, holding its value as text",
                         _values(tables["live"]) == SQLCFG_KEYS_V1, str(_values(tables["live"])))
        stamp = _sql("postgres", f'SELECT DISTINCT _vt_tenant, _vt_datasource, _vt_env, _vt_managed_by, _vt_commit, '
                                 f'_vt_file FROM {tables["live"]}', SQLCFG_DATABASE)
        result.add_check("keys, first: each row says whose it is, and which commit and file it came from",
                         stamp == [(tenant, key_ds, "live", "vartrack", sha[:12], SQLCFG_PATH)], str(stamp))

        # ── The same commit again: no row is written ──
        before = _updated("postgres", tables["live"])
        forget()
        time.sleep(1.2)
        again = sync(key_ds, live, SQLCFG_PATH, sha, "keys, unchanged")
        result.add_check("keys, unchanged: the task finished SUCCEEDED and wrote nothing",
                         bool(again) and again.state == "SUCCEEDED"
                         and not any(f.get("written") for f in again.files),
                         _files_summary(again.files) if again else "no task")
        result.add_check("keys, unchanged: no row moved _vt_updated_at", _updated("postgres", tables["live"]) == before, "")

        # ── A change writes the row that differs, and sends one notification that names no key and no value ──
        listener = psycopg.connect(host=os.environ.get("POSTGRES_HOST", "postgres"), dbname=SQLCFG_DATABASE,
                                   autocommit=True, user=os.environ.get("SQL_USER", "vartrack"),
                                   password=os.environ.get("SQL_PASSWORD", "VarTrack123"))
        listener.execute(f"LISTEN {SQLCFG_CHANNEL}")
        changed_sha, changed = push(key_ds, live, SQLCFG_PATH, SQLCFG_V2, "keys, change")
        if changed:
            check_synced(result, changed, "keys, change: ")
        result.add_check("keys, change: the value changed", _values(tables["live"])["app.replicas"] == "5",
                         str(_values(tables["live"])))
        stamps = _stamps(tables["live"])
        result.add_check("keys, change: only the changed row has the new commit",
                         stamps["app.replicas"] == changed_sha[:12]
                         and {k: v for k, v in stamps.items() if k != "app.replicas"} == {
                             k: sha[:12] for k in SQLCFG_KEYS_V1 if k != "app.replicas"}, str(stamps))
        heard = list(listener.notifies(timeout=5, stop_after=1))
        body = json.loads(heard[0].payload) if heard else {}
        result.add_check("keys, change: one notification on the channel, in the transaction",
                         len(heard) == 1 and body.get("env") == "live" and body.get("written") == 1, str(body))
        result.add_check("keys, change: it names no key and holds no value",
                         bool(heard) and "replicas" not in heard[0].payload and "checkout" not in heard[0].payload, "")
        forget()
        sync(key_ds, live, SQLCFG_PATH, changed_sha, "keys, unchanged again")
        result.add_check("keys, unchanged again: nothing is announced", list(listener.notifies(timeout=2)) == [], "")

        # ── Someone changes a value by hand ──
        _sql("postgres", f"UPDATE {tables['live']} SET value = '9' WHERE key = 'app.replicas'", SQLCFG_DATABASE)
        session = ui_session(orchestrator, gitea_url)
        time.sleep(3)       # longer than the stack's UI_COMPARE_TTL_SECONDS
        state = _drift_of(session, orchestrator, key_ds, "live")
        result.add_check("hand edit: the environment reads drifted", state == "drifted", state)
        result.add_check("hand edit: the drift says when varTrack last wrote the row",
                         "changed outside varTrack after varTrack last wrote it at" in _reasons(
                             session, orchestrator, key_ds, "live"), "")
        healed = ui_sync(result, orchestrator, gitea_url, key_ds, "live", "hand edit: ")
        result.add_check("hand edit: syncing writes the one row back",
                         bool(healed) and _values(tables["live"])["app.replicas"] == "5", str(_values(tables["live"])))

        # ── A key that leaves Git is deleted ──
        _, pruned = push(key_ds, live, SQLCFG_PATH, SQLCFG_V3, "keys, a key leaves")
        result.add_check("keys, a key leaves: the task finished SUCCEEDED (nothing to write, one key to prune)",
                         bool(pruned) and pruned.state == "SUCCEEDED", pruned.said() if pruned else "no task")
        result.add_check("keys, a key leaves: its row is gone and the others stay",
                         "database.port" not in _values(tables["live"]) and len(_values(tables["live"])) == 3,
                         str(_values(tables["live"])))

        # ── Another environment has a table of its own ──
        nxt = SQLCFG_BRANCHES["next"]
        _, other = push(key_ds, nxt, SQLCFG_PATH, SQLCFG_V1, "keys, second environment")
        if other:
            check_synced(result, other, "keys, second environment: ")
        result.add_check("keys, second environment: its own table, and the first is untouched",
                         _values(tables["next"]) == SQLCFG_KEYS_V1 and "database.port" not in _values(tables["live"]),
                         str(_values(tables["next"])))

        # ── A row for each file: the file itself and the shape it parsed to ──
        sha, first = push(file_ds, SQLFILE_BRANCH, SQLFILE_PATH, SQLCFG_V1, "file, first")
        if first:
            check_synced(result, first, "file, first: ")
        rows = _sql("mysql", f"SELECT `key`, `data`, `content`, `format`, `_vt_file` FROM {SQLFILE_TABLE}",
                    SQLCFG_DATABASE)
        data = json.loads(rows[0][1]) if rows and isinstance(rows[0][1], (str, bytes)) else (rows[0][1] if rows else None)
        result.add_check("file, first: one row for the file, not for its keys",
                         len(rows) == 1 and rows[0][0] is None, str(rows)[:200])
        result.add_check("file, first: data is the parsed shape, nested",
                         data == {"app": {"name": "checkout", "replicas": 3},
                                  "database": {"host": "db.internal", "port": 5432}}, str(data))
        result.add_check("file, first: content is the file byte for byte, comment and all",
                         bool(rows) and rows[0][2] == SQLCFG_V1 and rows[0][3] == "yaml" and rows[0][4] == SQLFILE_PATH,
                         str(rows)[:200])

        before = _updated("mysql", SQLFILE_TABLE)
        forget()
        time.sleep(1.2)
        again = sync(file_ds, SQLFILE_BRANCH, SQLFILE_PATH, sha, "file, unchanged")
        result.add_check("file, unchanged: nothing is written and the row did not move",
                         bool(again) and again.state == "SUCCEEDED" and not any(f.get("written") for f in again.files)
                         and _updated("mysql", SQLFILE_TABLE) == before,
                         _files_summary(again.files) if again else "no task")

        # A comment alone is a change to the file the application reads.
        _, comment = push(file_ds, SQLFILE_BRANCH, SQLFILE_PATH, SQLCFG_V1.replace("checkout service", "checkout service, v2"),
                          "file, a comment")
        if comment:
            check_synced(result, comment, "file, a comment: ")
        result.add_check("file, a comment: content has it, and still one row",
                         _sql("mysql", f"SELECT count(*), max(content) FROM {SQLFILE_TABLE}", SQLCFG_DATABASE)[0][0] == 1
                         and "checkout service, v2" in _sql("mysql", f"SELECT content FROM {SQLFILE_TABLE}",
                                                            SQLCFG_DATABASE)[0][0], "")

        _sql("mysql", f"UPDATE {SQLFILE_TABLE} SET `data` = JSON_SET(`data`, '$.app.replicas', 9)", SQLCFG_DATABASE)
        time.sleep(3)
        state = _drift_of(session, orchestrator, file_ds, "live")
        result.add_check("file, hand edit: the environment reads drifted", state == "drifted", state)
        healed = ui_sync(result, orchestrator, gitea_url, file_ds, "live", "file, hand edit: ")
        shape = _sql("mysql", f"SELECT `data` FROM {SQLFILE_TABLE}", SQLCFG_DATABASE)[0][0]
        shape = json.loads(shape) if isinstance(shape, (str, bytes)) else shape
        result.add_check("file, hand edit: syncing writes the file back",
                         bool(healed) and shape["app"]["replicas"] == 3, str(shape))

        result.finish("pass" if all(c["passed"] for c in result.checks) else "fail")
    except Exception as exc:
        result.error = traceback.format_exc()
        err(f"Suite 33 raised exception: {exc}")
        result.finish("fail")
    finally:
        if listener is not None:
            listener.close()
        try:
            for branch in (*SQLCFG_BRANCHES.values(), SQLFILE_BRANCH):
                gitea.delete_branch(CONFIG_REPO, branch)
            gitea.push_bundle([])
            warm_schema(orchestrator, tenant)
        except Exception:
            pass
        # Held, as suites 30 to 32 leave it: the browser tests push commits a poll pass would sync behind their backs.
        hold_git_poll()

    colour_code = colour.GREEN if result.status == "pass" else colour.RED
    print(f"\n  {colour_code}→ Suite 33 {result.status.upper()} ({result.duration_ms:.0f} ms){colour.NC}")
    return result


# ─────────────────────────────────────────────────────────────────────────────
# Suite 34 — two rules on one datasource
# ─────────────────────────────────────────────────────────────────────────────

SHARED_BRANCH = "e2e-shared"            # the branch of both rules (config.cue): the environment "live"
SHARED_PATH = "e2e-shared/settings.yaml"
SHARED_KV, SHARED_DOC = "mongo-shared-kv", "mongo-shared-doc"      # the two rules; their datasource is "mongo"
SHARED_COLLECTIONS = {SHARED_KV: "shared_kv", SHARED_DOC: "shared_docs"}
SHARED_V1 = "app:\n  name: checkout\n  replicas: 3\ndatabase:\n  host: db.internal\n  port: 5432\n"
SHARED_V2 = "app:\n  name: checkout\n  replicas: 3\ndatabase:\n  host: db.internal\n"          # database.port left


def suite_34_two_rules_one_datasource(orchestrator, gitea, gitea_url, rules):
    """A datasource is a server and a rule says what is stored there: two rules on the one MongoDB read the one file, and
    each writes its own shape to its own collection, stamped with its own name. A key that leaves Git is pruned by the
    rule that synced, and the other rule's collection waits for its own sync."""
    result = SuiteResult(34, "Two rules on one datasource: each writes its own shape to its own place",
                         "19_two_rules_one_datasource.json", rules[0]["datasource"])
    banner("Suite 34: two rules on one datasource")
    if not HAS_MONGO:
        result.add_check("pymongo is available", False, "not installed")
        result.finish("fail")
        return result
    tenant = rules[0].get("tenant_id", DEMO_TENANT)
    uri, database = rules[0].get("mongo_uri", "mongodb://mongo:27017"), rules[0].get("database", "vartrack")

    def stored(rule: str) -> list[dict]:
        client = MongoClient(uri, serverSelectionTimeoutMS=5000)
        try:
            return list(client[database][SHARED_COLLECTIONS[rule]].find({}, {"_id": 0}))
        finally:
            client.close()

    def keys_held() -> dict[str, str]:
        return {d["key"]: str(d["value"]) for d in stored(SHARED_KV)}

    def sync(rule: str, sha: str, label: str) -> TaskOutcome | None:
        task_id = trigger_push(orchestrator, rule, SHARED_BRANCH, sha, gitea_url, [SHARED_PATH])
        result.add_check(f"{label}: push accepted", task_id is not None, str(task_id))
        if not task_id:
            return None
        result.task_id = task_id
        outcome = wait_for_task(orchestrator, task_id)
        check_synced(result, outcome, f"{label}: ")
        return outcome

    try:
        client = MongoClient(uri, serverSelectionTimeoutMS=5000)
        for collection in SHARED_COLLECTIONS.values():
            client[database].drop_collection(collection)
        client.close()
        gitea.delete_branch(CONFIG_REPO, SHARED_BRANCH)
        gitea.ensure_branch(CONFIG_REPO, SHARED_BRANCH)
        r = _broker()
        try:
            for rule in SHARED_COLLECTIONS:
                forget_applied(r, rule)
                _forget_let_go_target(rule, "live", tenant)
        finally:
            r.close()
        result.schema_commit = gitea.push_bundle(rules)
        warmed = warm_schema(orchestrator, tenant)
        result.add_check("Schema registry warmed at the pushed commit",
                         warmed["schema_commit"] == result.schema_commit and warmed["rules_loaded"] > 0,
                         f"rules={warmed['rules_loaded']} holds={warmed['schema_commit'][:12] or '(none)'} "
                         f"pushed={result.schema_commit[:12]}")

        # ── The one commit, synced by each rule ──
        first = gitea.push_file_on(CONFIG_REPO, SHARED_PATH, SHARED_V1.encode(), "e2e: shared, first", SHARED_BRANCH)
        sync(SHARED_KV, first, "key-value rule, first")
        result.add_check("key-value rule, first: one document for each key, in its collection",
                         keys_held() == {"app.name": "checkout", "app.replicas": "3",
                                         "database.host": "db.internal", "database.port": "5432"}, str(keys_held()))
        result.add_check("key-value rule, first: the other rule has written nothing yet", stored(SHARED_DOC) == [],
                         str(stored(SHARED_DOC))[:200])
        sync(SHARED_DOC, first, "document rule, first")
        docs = stored(SHARED_DOC)
        result.add_check("document rule, first: one document for the file, nested, in its collection",
                         len(docs) == 1 and docs[0].get("data") == {"app": {"name": "checkout", "replicas": 3},
                                                                    "database": {"host": "db.internal", "port": 5432}},
                         str(docs)[:300])

        # ── Each document says which rule wrote it, not which server it went to ──
        kv_names = {d.get("_vt_datasource") for d in stored(SHARED_KV)}
        doc_names = {d.get("_vt_datasource") for d in docs}
        result.add_check("each document is stamped with the name of the rule that wrote it",
                         kv_names == {SHARED_KV} and doc_names == {SHARED_DOC}, f"{kv_names} {doc_names}")
        result.add_check("both stamp the same tenant and environment",
                         {(d.get("_vt_tenant"), d.get("_vt_env")) for d in (*stored(SHARED_KV), *docs)}
                         == {(tenant, "live")}, "")

        # ── A key leaves Git: the rule that syncs prunes, the other waits for its own sync ──
        second = gitea.push_file_on(CONFIG_REPO, SHARED_PATH, SHARED_V2.encode(), "e2e: shared, a key leaves",
                                    SHARED_BRANCH)
        sync(SHARED_KV, second, "key-value rule, a key leaves")
        result.add_check("key-value rule, a key leaves: its document is gone and the others stay",
                         "database.port" not in keys_held() and len(keys_held()) == 3, str(keys_held()))
        left = stored(SHARED_DOC)
        result.add_check("key-value rule, a key leaves: the document rule's collection is as it was",
                         len(left) == 1 and left[0]["data"]["database"].get("port") == 5432, str(left)[:300])
        sync(SHARED_DOC, second, "document rule, a key leaves")
        left = stored(SHARED_DOC)
        result.add_check("document rule, a key leaves: its document holds the new file, and there is still one",
                         len(left) == 1 and "port" not in left[0]["data"]["database"], str(left)[:300])
        result.add_check("document rule, a key leaves: the key-value rule's documents are untouched",
                         len(keys_held()) == 3, str(keys_held()))

        result.finish("pass" if all(c["passed"] for c in result.checks) else "fail")
    except Exception as exc:
        result.error = traceback.format_exc()
        err(f"Suite 34 raised exception: {exc}")
        result.finish("fail")
    finally:
        try:
            gitea.delete_branch(CONFIG_REPO, SHARED_BRANCH)
            gitea.push_bundle([])
            warm_schema(orchestrator, tenant)
        except Exception:
            pass
        # Held, as suites 30 to 33 leave it: the browser tests push commits a poll pass would sync behind their backs.
        hold_git_poll()

    colour_code = colour.GREEN if result.status == "pass" else colour.RED
    print(f"\n  {colour_code}→ Suite 34 {result.status.upper()} ({result.duration_ms:.0f} ms){colour.NC}")
    return result


def suite_35_one_hook_per_repository(orchestrator, gitea, gitea_url):
    """A repository has one webhook, to the platform's route, and it names no rule: the gateway forwards the push
    as it came, and the orchestrator queues one sync for every rule that reads the repository. A push nobody
    reads, and a platform the bundle does not have, are answered and queue nothing."""
    result = SuiteResult(35, "One webhook per repository: every rule that reads it is synced",
                         "n/a", "gateway")
    banner("Suite 35: One webhook per repository")
    gateway = os.environ.get("GATEWAY_URL", "http://gateway:5657")
    platform = "gitea"    # the stack's Git platform, as config.cue names it

    def push_body(repo: str, branch: str) -> dict:
        sha = uuid.uuid4().hex + uuid.uuid4().hex[:8]
        return {
            "ref": f"refs/heads/{branch}", "before": "0" * 40, "after": sha,
            "repository": {"id": 1, "name": repo.split("/")[-1], "full_name": repo,
                           "clone_url": f"{gitea_url}/{repo}.git", "default_branch": "main"},
            "pusher": {"name": "e2e-runner", "email": "e2e@vartrack.local"},
            "commits": [{"id": sha, "message": "E2E test commit", "added": [], "removed": [], "modified": []}],
            "head_commit": {"id": sha, "message": "E2E test commit", "added": [], "removed": [], "modified": []},
        }

    def deliver(platform_name: str, body: dict):
        return requests.post(f"{gateway}/webhooks/platform/{platform_name}", json=body, timeout=30,
                             headers={"Content-Type": "application/json", "X-Gitea-Event": "push",
                                      "X-Gitea-Delivery": uuid.uuid4().hex})

    try:
        resp = deliver("no-such-platform", push_body(f"{GITEA_ORG}/{CONFIG_REPO}", "main"))
        result.add_check("a platform the bundle does not have is not found",
                         resp.status_code == 404 and "GW_PLATFORM_NOT_FOUND" in resp.text, f"{resp.status_code} {resp.text[:160]}")

        resp = deliver(platform, push_body("nobody/reads-this", "main"))
        said = resp.json().get("message", "") if resp.headers.get("content-type", "").startswith("application/json") else ""
        result.add_check("a push no rule reads is answered, and says so",
                         resp.status_code == 200 and "no rule reads" in said, f"{resp.status_code} {resp.text[:160]}")
        result.add_check("a push no rule reads queues nothing", resp.status_code == 200 and not resp.json().get("queued"),
                         resp.text[:160])

        # A branch nothing maps to an environment: every rule that reads the repository is queued, and each finds nothing to write.
        resp = deliver(platform, push_body(f"{GITEA_ORG}/{CONFIG_REPO}", "e2e-one-hook-unmapped"))
        queued = resp.json().get("queued", []) if resp.status_code == 202 else []
        names = [q.get("rule") for q in queued]
        result.add_check("a push to the config repository is accepted", resp.status_code == 202, f"{resp.status_code} {resp.text[:200]}")
        result.add_check("one sync is queued for every rule that reads the repository, each with its own task",
                         len(queued) >= 2 and len(set(names)) == len(names) and all(q.get("task_id") for q in queued),
                         f"{len(queued)} queued: {', '.join(str(n) for n in names)}"[:240])
    except Exception as exc:
        result.add_check("the gateway answered", False, f"{_exc_type(exc)}: {exc}")
    result.finish("pass" if all(c["passed"] for c in result.checks) else "fail")
    colour_code = colour.GREEN if result.status == "pass" else colour.RED
    print(f"\n  {colour_code}→ Suite 35 {result.status.upper()} ({result.duration_ms:.0f} ms){colour.NC}")
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="VarTrack E2E test runner")
    parser.add_argument("--settings-dir", default="/e2e/schemas/settings")
    parser.add_argument("--results-dir",  default="/results")
    parser.add_argument("--orchestrator", default=os.environ.get("ORCHESTRATOR_URL",
                                                                  "http://orchestrator-api:8000"))
    parser.add_argument("--gitea",        default=os.environ.get("GITEA_URL",
                                                                  "http://gitea:3000"))
    parser.add_argument("--gitea-user",   default=os.environ.get("GITEA_ADMIN_USER", "demo-admin"))
    parser.add_argument("--gitea-pass",   default=os.environ.get("GITEA_ADMIN_PASSWORD", "VarTrack123"))
    parser.add_argument("--update-env-keyed", action="store_true",
                        help="suite 24 also writes the keys it found as expected/<env>.json files, in the layout of "
                             "e2e/configs/env-keyed, under <results-dir>/env-keyed-actual (copy them over to accept a change)")
    args = parser.parse_args()
    # Every call the suites make to the orchestrator is signed with the demo's INTERNAL_AUTH_SECRET.
    args.orchestrator = OrchestratorClient(args.orchestrator, os.environ.get("INTERNAL_AUTH_SECRET", ""))

    Path(args.results_dir).mkdir(parents=True, exist_ok=True)

    gitea = GiteaClient(args.gitea, args.gitea_user, args.gitea_pass)

    hold_git_poll()          # until suite 30
    banner("VarTrack E2E Test Runner — 34 Suites / 12 Sinks + CUE + Vault")
    run_started = datetime.now(timezone.utc).isoformat()
    global_t0 = time.monotonic()

    settings = load_settings(args.settings_dir)
    log(f"Loaded {len(settings)} setting files from {args.settings_dir}")

    s = settings
    mongo_doc   = s.get("01_mongo_document.json",  [{}])
    shared_rules = s.get("19_two_rules_one_datasource.json", [{}, {}])
    mongo_file  = s.get("02_mongo_file.json",       [{}])
    mongo_docs  = s.get("12_mongo_document_strategy.json", [{}])
    zk_slash    = s.get("03_zk_slash.json",         [{}])
    redis_hash  = s.get("05_redis_hash.json",       [{}])
    redis_str   = s.get("06_redis_string.json",     [{}])
    linux       = s.get("07_linux_server.json",     [{}])
    s3_minio    = s.get("08_s3_minio.json",         [{}])
    s3_file     = s.get("13_s3_file.json",          [{}])
    linux_file  = s.get("14_linux_file.json",       [{}])
    vault_mongo = s.get("09_vault_mongo.json",      [{}])
    cue_strict  = s.get("10_cue_strict_mongo.json", [{}])
    dual_mongo  = s.get("11_dual_mongo_secret.json", [{}, {}])
    git_sink    = s.get("15_git_sink.json",          [{}])
    oci_sink    = s.get("16_oci_sink.json",          [{}])
    sql_keys    = s.get("17_sql_config.json",        [{}])
    sql_files   = s.get("18_sql_config_file.json",   [{}])

    # Push CUE validation schema to Gitea schemas repo (used by suites 13-15).
    cue_schema_path = Path("/e2e/schemas/cue/app-settings.yaml.cue")
    if cue_schema_path.exists():
        gitea.push_schema_file(
            "app-settings.yaml.cue",
            cue_schema_path.read_bytes(),
            "Add CUE validation schema for e2e",
        )
        ok("CUE schema pushed to schemas repo")
    else:
        warn(f"CUE schema not found at {cue_schema_path} — suites 13-15 may skip validation")
    # The same file's schema written in its own shape: suite 15's rule names it (schema_shape "nested").
    gitea.push_schema_file("nested/app-settings.cue", Path("/e2e/schemas/cue/nested/app-settings.cue").read_bytes(),
                           "Add the nested CUE schema for e2e")

    # Read config file content for CUE strict-reject test (suite 15).
    orig_config = Path(CONFIG_LOCAL).read_bytes()
    bad_config = orig_config.replace(
        b"log_level: INFO", b"log_level: VERBOSE"
    ).replace(
        b'max_connections: "100"', b'max_connections: "5000"'      # out of the schema's int & <=1000
    )

    results: list[SuiteResult] = []

    # ── MongoDB suites (1–4) ──────────────────────────────────────────────────
    results.append(suite_01_mongo_doc_basic(args.orchestrator, gitea, args.gitea, mongo_docs))
    results.append(suite_02_mongo_doc_prune(args.orchestrator, gitea, args.gitea, mongo_doc))
    results.append(suite_03_mongo_file_strategy(args.orchestrator, gitea, args.gitea, mongo_file))
    results.append(suite_04_mongo_dry_run(args.orchestrator, gitea, args.gitea, mongo_doc))

    # ── ZooKeeper suites (5–6) ────────────────────────────────────────────────
    results.append(suite_05_zk_slash_write(args.orchestrator, gitea, args.gitea, zk_slash))
    results.append(suite_06_zk_destination_template(args.orchestrator, gitea, args.gitea, zk_slash))

    # ── Redis suites (7–8) ────────────────────────────────────────────────────
    results.append(suite_07_redis_hash_write(args.orchestrator, gitea, args.gitea, redis_hash))
    results.append(suite_08_redis_string_write(args.orchestrator, gitea, args.gitea, redis_str))

    # ── Single-sink suites (9–10) ─────────────────────────────────────────────
    results.append(suite_09_linux_server_write(args.orchestrator, gitea, args.gitea, linux))
    results.append(suite_10_s3_write(args.orchestrator, gitea, args.gitea, s3_minio))

    # ── Cross-sink + meta suites (11–12) ──────────────────────────────────────
    results.append(suite_11_multi_sink_parallel(
        args.orchestrator, gitea, args.gitea, mongo_doc, zk_slash, redis_hash))
    results.append(suite_12_health_and_metrics(args.orchestrator, gitea, args.gitea, mongo_doc))

    # ── CUE + Vault + dual datasource suites (13–16) ──────────────────────────
    results.append(suite_13_cue_schema_valid(args.orchestrator, gitea, args.gitea, mongo_doc))
    results.append(suite_14_vault_secret_injection(
        args.orchestrator, gitea, args.gitea, vault_mongo))
    results.append(suite_15_cue_strict_reject(
        args.orchestrator, gitea, args.gitea, cue_strict, bad_config, orig_config))
    results.append(suite_16_dual_mongo_secret(
        args.orchestrator, gitea, args.gitea, dual_mongo))

    # ── Extended coverage suites (17–22) ──────────────────────────────────────
    results.append(suite_17_self_heal_drift(args.orchestrator, gitea, args.gitea, mongo_doc))
    results.append(suite_18_unsigned_calls_refused(args.orchestrator, gitea, args.gitea, mongo_doc))
    results.append(suite_19_redis_dry_run(args.orchestrator, gitea, args.gitea, redis_hash))
    results.append(suite_20_branch_map(args.orchestrator, gitea, args.gitea, mongo_doc))
    results.append(suite_21_structured_prune(args.orchestrator, gitea, args.gitea, mongo_doc))
    results.append(suite_22_task_status_polling(args.orchestrator, gitea, args.gitea, mongo_doc))
    results.append(suite_23_schema_map(args.orchestrator, gitea, args.gitea, mongo_docs))

    # ── A file that holds every environment (24) ──────────────────────────────
    results.append(suite_24_env_keyed(
        args.orchestrator, gitea, args.gitea, mongo_doc, redis_hash,
        update_dir=Path(args.results_dir) / "env-keyed-actual" if args.update_env_keyed else None))

    # ── A rule that stops reading a file (25) ─────────────────────────────────
    results.append(suite_25_file_let_go(args.orchestrator, gitea, args.gitea, redis_hash, mongo_docs))

    # ── A file keeps its format, or takes the one the rule names (26) ─────────────────────────────────────────
    results.append(suite_26_file_formats(args.orchestrator, gitea, args.gitea, s3_file, linux_file))

    # ── Sync limits, and the order commits are written in (27) ────────────────────────────────────────────────
    results.append(suite_27_limits_and_order(args.orchestrator, gitea, args.gitea, mongo_doc, mongo_docs))

    # ── A Git repository as the sink (28) ─────────────────────────────────────
    results.append(suite_28_git_sink(args.orchestrator, gitea, args.gitea, git_sink))

    # ── A push applies the newest commit of its branch (29) ───────────────────
    results.append(suite_29_newest_commit(args.orchestrator, gitea, args.gitea, mongo_docs))

    # ── A lost webhook is found by the Git poll (30) ──────────────────────────
    results.append(suite_30_git_poll(args.orchestrator, gitea, args.gitea, mongo_docs))

    # ── A database's schema is synced from Git (31) ───────────────────────────
    results.append(suite_31_database_schema(args.orchestrator, gitea, args.gitea))

    # ── An OCI registry as the sink (32) ──────────────────────────────────────
    results.append(suite_32_oci_sink(args.orchestrator, gitea, args.gitea, oci_sink))

    # ── Config values in SQL tables (33) ──────────────────────────────────────
    results.append(suite_33_sql_config_values(args.orchestrator, gitea, args.gitea, sql_keys, sql_files))

    # ── Two rules on one datasource (34) ──────────────────────────────────────
    results.append(suite_34_two_rules_one_datasource(args.orchestrator, gitea, args.gitea, shared_rules))

    # ── One webhook per repository (35) ───────────────────────────────────────
    results.append(suite_35_one_hook_per_repository(args.orchestrator, gitea, args.gitea))

    # ── Summary ───────────────────────────────────────────────────────────────
    total_ms   = (time.monotonic() - global_t0) * 1000
    passed     = sum(1 for r in results if r.status == "pass")
    failed     = sum(1 for r in results if r.status == "fail")
    skipped    = sum(1 for r in results if r.status == "skip")
    total      = len(results)

    banner(f"Results: {passed}/{total} passed — {failed} failed — {skipped} skipped")
    for r in results:
        sym = "✓" if r.status == "pass" else ("✗" if r.status == "fail" else "○")
        c = colour.GREEN if r.status == "pass" else (colour.RED if r.status == "fail" else colour.YELLOW)
        n_checks  = len(r.checks)
        n_passed  = sum(1 for c2 in r.checks if c2["passed"])
        print(f"  {c}{sym}{colour.NC} [{r.suite_id:02d}] {r.name:<52} "
              f"{n_passed}/{n_checks} checks  {r.duration_ms:>7.0f} ms")

    print(f"\n  Total wall time: {total_ms/1000:.1f}s\n")

    # ── Benchmark JSON output ─────────────────────────────────────────────────
    benchmark = {
        "run_started_at": run_started,
        "run_finished_at": datetime.now(timezone.utc).isoformat(),
        "total_duration_ms": round(total_ms, 2),
        "summary": {
            "total": total,
            "passed": passed,
            "failed": failed,
            "skipped": skipped,
            "pass_rate": round(passed / total * 100, 1) if total else 0,
        },
        "environment": {
            "orchestrator": args.orchestrator,
            "gitea": args.gitea,
        },
        "suites": [r.to_dict() for r in results],
    }

    out_path = Path(args.results_dir) / "benchmark.json"
    with open(out_path, "w") as fh:
        json.dump(benchmark, fh, indent=2)
    ok(f"Benchmark written → {out_path}")
    hand_back(Path(args.results_dir))

    sys.exit(0 if failed == 0 else 1)


if __name__ == "__main__":
    main()
