import hashlib
import json
import os
import struct
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import modelstage as ms

R = ms.Result


class FakeRun:
    """Stands in for ms.run; records argv lists and answers from a handler."""

    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def __call__(self, cmd, input=None, timeout=600, dry=False):
        self.calls.append(cmd)
        return self.handler(cmd, input)

    def scripts(self):
        return [c[-1] if c[0] == "ssh" else " ".join(c) for c in self.calls]


def make_gguf(path, payload=b"x" * 64, version=3):
    path.write_bytes(b"GGUF" + struct.pack("<I", version) + payload)
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def env(tmp_path, monkeypatch):
    cat = tmp_path / "catalog.json"
    monkeypatch.setenv("MODELSTAGE_CATALOG", str(cat))
    monkeypatch.setattr(ms, "sleep", lambda s: None)
    f = tmp_path / "alpha-q4.gguf"
    sha = make_gguf(f)
    assert ms.main(["add", str(f), "--name", "alpha"]) == 0
    return {"cat": cat, "file": f, "sha": sha, "size": f.stat().st_size}


def test_add_records_sha_and_rejects_non_gguf(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("MODELSTAGE_CATALOG", str(tmp_path / "c.json"))
    good = tmp_path / "a.gguf"
    sha = make_gguf(good)
    assert ms.main(["add", str(good), "--name", "alpha"]) == 0
    e = json.loads((tmp_path / "c.json").read_text())["entries"]["alpha"]
    assert e["sha256"] == sha
    assert e["size"] == good.stat().st_size
    assert e["gguf_version"] == 3 and e["added"] and e["file"] == str(good)

    bad = tmp_path / "b.bin"
    bad.write_bytes(b"NOPE" + b"\0" * 32)
    assert ms.main(["add", str(bad), "--name", "beta"]) == 1
    assert "not a GGUF" in capsys.readouterr().err
    assert "beta" not in json.loads((tmp_path / "c.json").read_text())["entries"]
    assert ms.main(["add", str(bad), "--name", "beta", "--any"]) == 0


def test_push_dry_run_orders_stage_verify_rename(env, monkeypatch, capsys):
    def boom(*a, **k):
        raise AssertionError("dry run must not start a process")
    monkeypatch.setattr(ms.subprocess, "run", boom)
    rc = ms.main(["--models-dir", "/m", "push", "alpha", "--to", "h1", "--dry-run"])
    assert rc == 0
    out = capsys.readouterr().out.splitlines()
    cmds = [ln for ln in out if ln.startswith("  $ ")]
    idx = {k: next(i for i, c in enumerate(cmds) if k in c)
           for k in ("df -Pk", "rsync", "sha256sum", "mv -f")}
    assert idx["df -Pk"] < idx["rsync"] < idx["sha256sum"] < idx["mv -f"]
    assert ".stage/alpha-q4.gguf" in cmds[idx["rsync"]]
    assert "alpha-q4.gguf.prev" in cmds[idx["mv -f"]]


def remote_fs(free_kb=10**9, remote_sha=None, state=None):
    """A tiny fake host. Returns (handler, state)."""
    st = state if state is not None else {}

    def handler(cmd, inp):
        if cmd[0] == "rsync":
            return R(0, "", "")
        s = cmd[-1]
        if s.startswith("df "):
            return R(0, "Filesystem 1024-blocks Used Available Capacity Mounted\n"
                        "/dev/x 100 1 %d 1%% /m\n" % free_kb, "")
        if s.startswith("sha256sum "):
            return R(0, "%s  file\n" % (remote_sha or st.get("sha", "")), "")
        return R(0, "", "")
    return handler, st


def test_push_refuses_when_free_disk_under_size_times_1_1(env, monkeypatch, capsys):
    size = env["size"]
    # exactly size x 1.1 minus a byte, expressed in whole KiB (rounded down)
    free_kb = (int(size * 1.1) - 1024) // 1024
    handler, _ = remote_fs(free_kb=free_kb, remote_sha=env["sha"])
    fake = FakeRun(handler)
    monkeypatch.setattr(ms, "run", fake)
    assert ms.main(["--models-dir", "/m", "push", "alpha", "--to", "h1"]) == 1
    assert "not enough free disk" in capsys.readouterr().err
    assert not any(c[0] == "rsync" for c in fake.calls)
    assert not any("mv -f" in s for s in fake.scripts())


def test_push_success_verifies_before_rename_and_records_host(env, monkeypatch):
    handler, _ = remote_fs(remote_sha=env["sha"])
    fake = FakeRun(handler)
    monkeypatch.setattr(ms, "run", fake)
    assert ms.main(["--models-dir", "/m", "push", "alpha", "--to", "h1,h2"]) == 0
    s = fake.scripts()
    first_h1 = [i for i, c in enumerate(fake.calls) if "h1" in " ".join(c)]
    assert any("sha256sum" in s[i] for i in first_h1)
    assert max(i for i in first_h1 if "sha256sum" in s[i]) < \
        max(i for i in first_h1 if "mv -f" in s[i])
    cat = json.loads(env["cat"].read_text())
    assert cat["entries"]["alpha"]["hosts"] == ["h1", "h2"]


def test_push_sha_mismatch_never_renames(env, monkeypatch, capsys):
    handler, _ = remote_fs(remote_sha="0" * 64)
    fake = FakeRun(handler)
    monkeypatch.setattr(ms, "run", fake)
    assert ms.main(["--models-dir", "/m", "push", "alpha", "--to", "h1"]) == 1
    assert "sha256 mismatch" in capsys.readouterr().err
    assert not any("mv -f" in s and "ln -f" in s for s in fake.scripts())
    assert any(s.startswith("rm -f") for s in fake.scripts())


def switch_handler(healthy_after_switch, previous="old.gguf"):
    state = {"link": previous, "restarts": []}

    def handler(cmd, inp):
        s = cmd[-1]
        if s.startswith("test -f"):
            return R(0, "", "")
        if s.startswith("readlink"):
            return R(0, state["link"] + "\n", "") if state["link"] else R(1, "", "")
        if s.startswith("ln -sfn "):
            state["link"] = s.split()[2].strip("'")
            return R(0, "", "")
        if s.startswith("rm -f"):
            state["link"] = None
            return R(0, "", "")
        if "restart" in s:
            state["restarts"].append(state["link"])
            return R(0, "", "")
        if "/v1/models" in s:
            if state["link"] == "alpha-q4.gguf" and not healthy_after_switch:
                return R(22, "", "HTTP 503")
            return R(0, json.dumps({"data": [{"id": "m1"}]}), "")
        if "/v1/completions" in s:
            assert json.loads(inp)["max_tokens"] == 1
            return R(0, json.dumps({"choices": [{"text": "!"}]}), "")
        return R(0, "", "")
    return handler, state


def test_switch_rolls_back_on_failed_health_check(env, monkeypatch, capsys):
    handler, state = switch_handler(healthy_after_switch=False)
    monkeypatch.setattr(ms, "run", FakeRun(handler))
    rc = ms.main(["--models-dir", "/m", "switch", "alpha", "--host", "h1",
                  "--service", "llm.service", "--wait", "0"])
    assert rc == 1
    assert state["link"] == "old.gguf"
    assert state["restarts"] == ["alpha-q4.gguf", "old.gguf"]
    assert "ROLLED BACK" in capsys.readouterr().out


def test_switch_keeps_new_link_when_healthy(env, monkeypatch):
    handler, state = switch_handler(healthy_after_switch=True)
    monkeypatch.setattr(ms, "run", FakeRun(handler))
    rc = ms.main(["--models-dir", "/m", "switch", "alpha", "--host", "h1",
                  "--service", "llm.service", "--wait", "0"])
    assert rc == 0 and state["link"] == "alpha-q4.gguf"
    assert state["restarts"] == ["alpha-q4.gguf"]


def test_status_flags_sha_mismatch(env, monkeypatch, capsys):
    def handler(cmd, inp):
        s = cmd[-1]
        if s.startswith("df "):
            return R(0, "hdr\n/dev/x 1 1 2097152 1% /m\n", "")
        if s.startswith("readlink"):
            return R(0, "alpha-q4.gguf\n", "")
        if s.startswith("sha256sum"):
            return R(0, "%s  f\n" % ("f" * 64 if "h2" in cmd else env["sha"]), "")
        return R(0, "", "")
    monkeypatch.setattr(ms, "run", FakeRun(handler))
    rc = ms.main(["--models-dir", "/m", "status", "--hosts", "h1,h2"])
    out = capsys.readouterr().out
    assert rc == 1
    lines = {ln.split()[0]: ln for ln in out.splitlines()[1:]}
    assert " ok " in lines["h1"] and "MISMATCH" in lines["h2"]
    assert "2.0G" in lines["h1"] and " yes " in lines["h1"]


def test_help_runs(capsys):
    with pytest.raises(SystemExit) as e:
        ms.main(["--help"])
    assert e.value.code == 0
