#!/usr/bin/env python3
"""modelstage: staged, verified rollout of local model files to a few hosts.

Commands: add, push, switch, status.  Every remote action goes through the
single function `run`, so tests replace it and nothing touches a network.

Configuration (flag, then environment variable, then default):
  --catalog     MODELSTAGE_CATALOG      ~/.modelstage/catalog.json
  --models-dir  MODELSTAGE_MODELS_DIR   /var/lib/modelstage/models  (on each host)
  MODELSTAGE_SSH_OPTS                   "-o BatchMode=yes -o ConnectTimeout=10"
  MODELSTAGE_SYSTEMCTL                  "systemctl"  (use "sudo systemctl" if needed)
"""
import argparse
import datetime
import hashlib
import json
import os
import posixpath
import shlex
import struct
import subprocess
import sys
import time
from collections import namedtuple

Result = namedtuple("Result", "rc out err")

LINK = "current.gguf"
STAGE_SUBDIR = ".stage"
SPACE_FACTOR = 1.1
GGUF_MAGIC = b"GGUF"
GGUF_VERSIONS = (1, 2, 3)


class StageError(Exception):
    """A step failed in a way the operator should read."""


# ---------------------------------------------------------------- runner

def run(cmd, input=None, timeout=600, dry=False):
    """The only place a subprocess is started. cmd is an argv list."""
    if dry:
        print("  $ " + shlex.join(cmd))
        return Result(0, "", "")
    try:
        p = subprocess.run(cmd, input=input, capture_output=True, text=True, check=False,
                           timeout=timeout)
    except subprocess.TimeoutExpired:
        return Result(124, "", "timed out after %ss" % timeout)
    except FileNotFoundError as e:
        return Result(127, "", str(e))
    return Result(p.returncode, p.stdout, p.stderr)


def ssh_opts():
    return shlex.split(os.environ.get(
        "MODELSTAGE_SSH_OPTS", "-o BatchMode=yes -o ConnectTimeout=10"))


def remote(host, script, input=None, timeout=600, dry=False):
    """Run a shell snippet on host over ssh."""
    return run(["ssh", *ssh_opts(), host, script], input=input,
               timeout=timeout, dry=dry)


def sleep(seconds):
    time.sleep(seconds)


# --------------------------------------------------------------- catalog

def catalog_path(arg=None):
    return arg or os.environ.get("MODELSTAGE_CATALOG") or os.path.join(
        os.path.expanduser("~"), ".modelstage", "catalog.json")


def load_catalog(path):
    if not os.path.exists(path):
        return {"entries": {}}
    with open(path) as f:
        data = json.load(f)
    data.setdefault("entries", {})
    return data


def save_catalog(path, data):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2, sort_keys=True)
        f.write("\n")
    os.replace(tmp, path)


def get_entry(cat, alias):
    try:
        return cat["entries"][alias]
    except KeyError:
        raise StageError("unknown alias %r; run `modelstage add` first" % alias)


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def gguf_header(path):
    """Return the GGUF version, or None if the magic or version is wrong."""
    with open(path, "rb") as f:
        head = f.read(8)
    if len(head) < 8 or head[:4] != GGUF_MAGIC:
        return None
    version = struct.unpack("<I", head[4:8])[0]
    return version if version in GGUF_VERSIONS else None


def valid_alias(alias):
    ok = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-")
    return bool(alias) and set(alias) <= ok and not alias.startswith(".")


# ------------------------------------------------------------------- add

def cmd_add(args):
    path = os.path.abspath(args.file)
    if not os.path.isfile(path):
        raise StageError("not a file: %s" % path)
    if not valid_alias(args.name):
        raise StageError("alias may only use letters, digits, '.', '_', '-'")
    version = gguf_header(path)
    if version is None and not args.any:
        raise StageError("%s is not a GGUF file (bad magic or version); "
                         "pass --any to add it anyway" % path)
    cpath = catalog_path(args.catalog)
    cat = load_catalog(cpath)
    replaced = args.name in cat["entries"]
    cat["entries"][args.name] = {
        "file": path,
        "name": os.path.basename(path),
        "sha256": sha256_file(path),
        "size": os.path.getsize(path),
        "gguf_version": version,
        "added": datetime.date.today().isoformat(),
        "hosts": cat["entries"].get(args.name, {}).get("hosts", []),
    }
    save_catalog(cpath, cat)
    e = cat["entries"][args.name]
    print("%s %s alias=%s sha256=%s size=%d"
          % ("replaced" if replaced else "added", e["name"], args.name,
             e["sha256"], e["size"]))
    return 0


# ------------------------------------------------------------------ push

def stage_dir(models_dir):
    # Same filesystem as the models dir, so the final rename is atomic.
    return posixpath.join(models_dir, STAGE_SUBDIR)


def parse_free_bytes(df_out):
    """Parse `df -Pk` output into free bytes."""
    lines = [ln for ln in df_out.splitlines() if ln.strip()]
    if len(lines) < 2:
        raise StageError("cannot parse df output: %r" % df_out)
    return int(lines[-1].split()[3]) * 1024


def push_host(host, entry, models_dir, dry):
    name = entry["name"]
    size = entry["size"]
    sha = entry["sha256"]
    stage = stage_dir(models_dir)
    staged = posixpath.join(stage, name)
    final = posixpath.join(models_dir, name)
    q = shlex.quote
    print("[%s]" % host)

    # 1. directories and free-space precheck
    remote(host, "mkdir -p %s %s" % (q(models_dir), q(stage)), dry=dry)
    r = remote(host, "df -Pk %s" % q(models_dir), dry=dry)
    if not dry:
        if r.rc != 0:
            raise StageError("%s: df failed: %s" % (host, r.err.strip()))
        free = parse_free_bytes(r.out)
        need = int(size * SPACE_FACTOR)
        if free < need:
            raise StageError("%s: not enough free disk: %d bytes free, need %d "
                             "(size x %s)" % (host, free, need, SPACE_FACTOR))

    # 2. copy into the staging dir
    rs = ["rsync", "-a", "--partial", "-e", shlex.join(["ssh", *ssh_opts()]),
          entry["file"], "%s:%s" % (host, staged)]
    r = run(rs, timeout=24 * 3600, dry=dry)
    if r.rc != 0:
        raise StageError("%s: rsync failed (rc %d): %s" % (host, r.rc, r.err.strip()))

    # 3. verify the staged copy before it can replace anything
    r = remote(host, "sha256sum %s" % q(staged), timeout=3600, dry=dry)
    if not dry:
        got = r.out.split()[0] if r.rc == 0 and r.out.split() else ""
        if got != sha:
            remote(host, "rm -f %s" % q(staged))
            raise StageError("%s: sha256 mismatch after copy (got %s, want %s); "
                             "staged file removed, nothing replaced"
                             % (host, got or "none", sha))

    # 4. keep the old file as <name>.prev (hard link, no gap), then rename in
    script = ("if [ -e %(f)s ]; then ln -f %(f)s %(f)s.prev; fi && mv -f %(s)s %(f)s"
              % {"f": q(final), "s": q(staged)})
    r = remote(host, script, dry=dry)
    if r.rc != 0:
        raise StageError("%s: rename failed: %s" % (host, r.err.strip()))
    print("  ok: %s now at %s" % (name, final))


def cmd_push(args):
    cpath = catalog_path(args.catalog)
    cat = load_catalog(cpath)
    entry = get_entry(cat, args.alias)
    hosts = [h for h in args.to.split(",") if h]
    if not hosts:
        raise StageError("--to needs at least one host")
    failed = 0
    for host in hosts:
        try:
            push_host(host, entry, args.models_dir, args.dry_run)
        except StageError as e:
            failed += 1
            print("  FAILED: %s" % e, file=sys.stderr)
            continue
        if not args.dry_run and host not in entry["hosts"]:
            entry["hosts"].append(host)
            save_catalog(cpath, cat)
    return 1 if failed else 0


# ---------------------------------------------------------------- switch

def health_check(host, url, alias, timeout, wait, dry=False):
    """GET /v1/models, then one tiny completion. Raises StageError on failure."""
    url = url.rstrip("/")
    q = shlex.quote
    interval = 2
    attempts = max(1, int(wait // interval) + 1)
    model_id = alias
    last = ""
    for i in range(attempts):
        r = remote(host, "curl -sS -f -m %d %s" % (timeout, q(url + "/v1/models")),
                   timeout=timeout + 30, dry=dry)
        if dry:
            break
        if r.rc == 0:
            try:
                data = json.loads(r.out)["data"]
                if data and data[0].get("id"):
                    model_id = data[0]["id"]
                last = ""
                break
            except (ValueError, KeyError, TypeError, AttributeError):
                last = "/v1/models gave unexpected output"
        else:
            last = "/v1/models failed: %s" % (r.err.strip() or "rc %d" % r.rc)
        if i < attempts - 1:
            sleep(interval)
    if last:
        raise StageError(last)
    body = json.dumps({"model": model_id, "prompt": "Hi", "max_tokens": 1})
    r = remote(host, "curl -sS -f -m %d -H 'Content-Type: application/json' "
               "-d @- %s" % (timeout, q(url + "/v1/completions")),
               input=body, timeout=timeout + 30, dry=dry)
    if dry:
        return
    if r.rc != 0:
        raise StageError("completion failed: %s" % (r.err.strip() or "rc %d" % r.rc))
    try:
        ok = bool(json.loads(r.out)["choices"])
    except (ValueError, KeyError, TypeError):
        ok = False
    if not ok:
        raise StageError("completion returned no choices")


def set_link(host, models_dir, target, dry=False):
    """Atomically point current.gguf at target (a name inside models_dir), or remove it."""
    q = shlex.quote
    link = posixpath.join(models_dir, LINK)
    if target is None:
        script = "rm -f %s" % q(link)
    else:
        script = "ln -sfn %s %s.tmp && mv -T %s.tmp %s" % (
            q(target), q(link), q(link), q(link))
    r = remote(host, script, dry=dry)
    if r.rc != 0:
        raise StageError("%s: cannot set link: %s" % (host, r.err.strip()))


def restart(host, service, systemctl):
    r = remote(host, "%s restart %s" % (systemctl, shlex.quote(service)))
    if r.rc != 0:
        raise StageError("%s: restart %s failed: %s" % (host, service, r.err.strip()))


def cmd_switch(args):
    cat = load_catalog(catalog_path(args.catalog))
    entry = get_entry(cat, args.alias)
    host, md, q = args.host, args.models_dir, shlex.quote
    name = entry["name"]
    systemctl = args.systemctl
    link = posixpath.join(md, LINK)

    r = remote(host, "test -f %s" % q(posixpath.join(md, name)))
    if r.rc != 0:
        raise StageError("%s: %s is not in %s; push it first" % (host, name, md))
    r = remote(host, "readlink %s" % q(link))
    previous = r.out.strip() if r.rc == 0 and r.out.strip() else None
    if previous == name:
        print("[%s] already pointing at %s; restarting and checking anyway" % (host, name))

    set_link(host, md, name)
    try:
        restart(host, args.service, systemctl)
        health_check(host, args.url, args.alias, args.timeout, args.wait)
    except StageError as e:
        print("[%s] health check failed: %s" % (host, e), file=sys.stderr)
        print("[%s] rolling back to %s" % (host, previous or "no link"), file=sys.stderr)
        set_link(host, md, previous)
        try:
            restart(host, args.service, systemctl)
        except StageError as e2:
            print("[%s] restart after rollback failed: %s" % (host, e2), file=sys.stderr)
        print("[%s] ROLLED BACK" % host)
        return 1
    print("[%s] switched to %s (alias %s); previous link: %s"
          % (host, name, args.alias, previous or "none"))
    return 0


# ---------------------------------------------------------------- status

def fmt_gib(nbytes):
    return "%.1fG" % (nbytes / 2**30)


def cmd_status(args):
    cat = load_catalog(catalog_path(args.catalog))
    entries = cat["entries"]
    if args.alias:
        entries = {a: get_entry(cat, a) for a in args.alias}
    if args.hosts:
        hosts = [h for h in args.hosts.split(",") if h]
    else:
        hosts = sorted({h for e in entries.values() for h in e.get("hosts", [])})
    if not hosts or not entries:
        print("nothing to report: no hosts (use --hosts) or no catalog entries")
        return 0
    md, q = args.models_dir, shlex.quote
    rows = [("HOST", "ALIAS", "SHA", "CURRENT", "FREE")]
    bad = False
    for host in hosts:
        r = remote(host, "df -Pk %s" % q(md))
        try:
            free = fmt_gib(parse_free_bytes(r.out)) if r.rc == 0 else "?"
        except (StageError, ValueError, IndexError):
            free = "?"
        reachable = r.rc == 0
        r = remote(host, "readlink %s" % q(posixpath.join(md, LINK)))
        cur = posixpath.basename(r.out.strip()) if r.rc == 0 else ""
        for alias, e in sorted(entries.items()):
            path = posixpath.join(md, e["name"])
            if not reachable:
                state = "UNREACHABLE"
            elif args.quick:
                r = remote(host, "stat -c %%s %s" % q(path))
                if r.rc != 0:
                    state = "missing"
                else:
                    state = "size-ok" if r.out.strip() == str(e["size"]) else "MISMATCH"
            else:
                r = remote(host, "sha256sum %s" % q(path), timeout=3600)
                if r.rc != 0 or not r.out.split():
                    state = "missing"
                else:
                    state = "ok" if r.out.split()[0] == e["sha256"] else "MISMATCH"
            if state in ("MISMATCH", "UNREACHABLE"):
                bad = True
            rows.append((host, alias, state, "yes" if cur == e["name"] else "no", free))
    widths = [max(len(r[i]) for r in rows) for i in range(5)]
    for r in rows:
        print("  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip())
    return 1 if bad else 0


# ------------------------------------------------------------------ main

def build_parser():
    p = argparse.ArgumentParser(
        prog="modelstage",
        description="Staged, verified rollout of local model files to a few hosts.")
    p.add_argument("--catalog", help="catalog JSON (env MODELSTAGE_CATALOG)")
    p.add_argument("--models-dir",
                   default=os.environ.get("MODELSTAGE_MODELS_DIR",
                                          "/var/lib/modelstage/models"),
                   help="models directory on each host (env MODELSTAGE_MODELS_DIR)")
    sub = p.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("add", help="record a local file in the catalog")
    a.add_argument("file")
    a.add_argument("--name", required=True, help="alias")
    a.add_argument("--any", action="store_true", help="allow non-GGUF files")
    a.set_defaults(fn=cmd_add)

    a = sub.add_parser("push", help="copy, verify and rename into place on hosts")
    a.add_argument("alias")
    a.add_argument("--to", required=True, help="comma-separated hosts")
    a.add_argument("--dry-run", action="store_true", help="print commands only")
    a.set_defaults(fn=cmd_push)

    a = sub.add_parser("switch", help="point current.gguf at an alias and restart")
    a.add_argument("alias")
    a.add_argument("--host", required=True)
    a.add_argument("--service", required=True, help="unit to restart")
    a.add_argument("--url", default=os.environ.get("MODELSTAGE_URL",
                                                   "http://127.0.0.1:8080"),
                   help="endpoint as seen from the host (env MODELSTAGE_URL)")
    a.add_argument("--timeout", type=int, default=60, help="per-request seconds")
    a.add_argument("--wait", type=int, default=60,
                   help="seconds to wait for /v1/models after restart")
    a.add_argument("--systemctl",
                   default=os.environ.get("MODELSTAGE_SYSTEMCTL", "systemctl"))
    a.set_defaults(fn=cmd_switch)

    a = sub.add_parser("status", help="per-host table")
    a.add_argument("--hosts", help="comma-separated; default: hosts seen by push")
    a.add_argument("--alias", action="append", help="limit to alias (repeatable)")
    a.add_argument("--quick", action="store_true", help="compare size, not sha256")
    a.set_defaults(fn=cmd_status)
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        return args.fn(args)
    except StageError as e:
        print("error: %s" % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
