"""Smoke tests for gsched with a fake nvidia-smi: placement, queueing, release, preemption of a restartable booking, and hwq."""
import importlib.machinery, importlib.util, os, subprocess, sys, tempfile, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(ROOT, "bin")


def load():
    loader = importlib.machinery.SourceFileLoader("gsched_mod", os.path.join(BIN, "gsched"))
    spec = importlib.util.spec_from_loader("gsched_mod", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class T(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = self.tmp.name
        smi = os.path.join(t, "smi")
        with open(smi, "w") as f:
            f.write("#!/bin/sh\necho '0, GPU-aaa, Example GPU, 8192'\n")
        os.chmod(smi, 0o755)
        with open(os.path.join(t, "gsched.conf"), "w") as f:
            f.write("high=1\nlow=3\n")
        os.environ.update(GSCHED_DIR=t, GSCHED_SMI=smi, GSCHED_SYSTEMCTL="true")
        os.environ.pop("GSCHED_CONF", None)
        self.g = load()

    def tearDown(self):
        self.tmp.cleanup()

    def test_queue_and_release(self):
        m1, b1 = self.g.book("low", "", "", 30, 0, "any", False, False, None)
        self.assertEqual(b1["state"], "active")
        m2, b2 = self.g.book("low", "", "", 30, 4, "any", False, False, None)
        self.assertEqual(b2["state"], "queued")
        self.g.release(b1["id"])
        self.assertEqual(self.g.get(self.g.db(), b2["id"])["state"], "active")

    def test_unknown_role_refused(self):
        with self.assertRaises(self.g.Refuse):
            self.g.book("nobody", "", "", 30, 0, "any", False, False, None)

    def test_preempt_restartable(self):
        _, low = self.g.book("low", "", "", 30, 0, "any", False, True, None)
        _, high = self.g.book("high", "", "", 30, 0, "any", False, False, None)
        st = self.g.db()
        self.assertEqual(st["b"][str(high["id"])]["state"], "active")
        self.assertEqual(st["b"][str(low["id"])]["state"], "queued")

    def test_hwq_help_and_role_check(self):
        out = subprocess.run([os.path.join(BIN, "hwq"), "--help"], capture_output=True, text=True, timeout=20)
        self.assertEqual(out.returncode, 0)
        env = dict(os.environ, GSCHED_ROLE="")
        out = subprocess.run([os.path.join(BIN, "hwq"), "gpu0", "x", "--", "true"], capture_output=True, text=True, env=env, timeout=20)
        self.assertEqual(out.returncode, 4)


class Rig(T):
    """Two cards with temperature and memory in use, and a systemctl that writes down what it is told."""

    def setUp(self):
        super().setUp()
        t = self.tmp.name
        self.card(0, temp=50, used=300)
        with open(os.path.join(t, "smi"), "w") as f:
            f.write("#!/bin/sh\ncat %s/card*\n" % t)
        with open(os.path.join(t, "ctl"), "w") as f:
            f.write("#!/bin/sh\necho \"$*\" >> %s/calls\ncase \"$*\" in *is-active*) exit 3;; esac\n" % t)
        os.chmod(os.path.join(t, "ctl"), 0o755)
        os.environ["GSCHED_SYSTEMCTL"] = os.path.join(t, "ctl")
        self.clock = 1e9
        self.g.now = lambda: self.clock

    def card(self, i, temp, used, name="Example GPU"):
        with open(os.path.join(self.tmp.name, "card%d" % i), "w") as f:
            f.write("%d, GPU-%d, %s, 16384, %s, %s\n" % (i, i, name, temp, used))

    def calls(self):
        try:
            with open(os.path.join(self.tmp.name, "calls")) as f:
                return f.read()
        except OSError:
            return ""

    def job(self, role="low", vram=4):
        b = self.g.book(role, "", "", 600, vram, "any", False, False, None)[1]
        self.assertEqual(b["state"], "active")
        self.g.set_unit(b["id"], "gjob-%d" % b["id"], ["x"])
        return b["id"]

    def state(self, i):
        return self.g.get(self.g.db(), i)

    def test_hot_card_takes_no_booking_until_it_cools(self):
        self.card(0, temp=76, used=0)
        b = self.g.book("low", "", "", 30, 4, "any", False, False, None)[1]
        self.assertEqual(b["state"], "queued")
        self.card(1, temp=50, used=0)
        self.g.tick()
        self.assertEqual((self.state(b["id"])["state"], self.state(b["id"])["gpu"]), ("active", 1))

    def test_unreadable_temperature_is_not_hot(self):
        self.card(0, temp="N/A", used="N/A")
        self.job()

    def test_job_on_a_card_that_stays_hot_is_stopped(self):
        i = self.job()
        self.card(0, temp=84, used=4000)
        self.g.tick()
        self.assertEqual(self.state(i)["state"], "active")
        self.card(0, temp=60, used=4000)
        self.g.tick()
        self.clock += 60
        self.card(0, temp=84, used=4000)
        self.g.tick()
        self.assertEqual(self.state(i)["state"], "active")  # it was cool in between
        self.clock += 31
        self.g.tick()
        self.assertEqual(self.state(i)["outcome"], "stopped: card at 84 C")
        self.assertIn("stop gjob-%d" % i, self.calls())

    def test_memory_used_by_others_counts(self):
        self.card(0, temp=50, used=12 * 1024)
        self.assertEqual(self.g.book("low", "", "", 30, 8, "any", False, False, None)[1]["state"], "queued")
        self.assertEqual(self.g.book("low", "", "", 30, 3, "any", False, False, None)[1]["state"], "active")

    def test_play_pauses_jobs_and_unplay_lets_them_go_on(self):
        i = self.job()
        self.g.play("ann", "any", 360)
        self.assertIn("kill --signal=SIGSTOP gjob-%d" % i, self.calls())
        self.assertEqual(self.g.book("low", "", "", 30, 2, "any", False, False, None)[1]["state"], "queued")
        self.assertEqual(self.g.unplay("ann"), "unplay ann: 1 card(s) free")
        self.assertIn("kill --signal=SIGCONT gjob-%d" % i, self.calls())
        self.assertEqual({b["state"] for b in self.g.db()["b"].values()}, {"active"})

    def test_play_stops_a_job_when_memory_is_short(self):
        i = self.job(vram=12)
        self.card(0, temp=50, used=12 * 1024)
        self.g.play("ann", "Example", 360)
        self.assertEqual(self.state(i)["outcome"], "stopped for play")

    def test_play_ends_with_its_time_or_its_unit(self):
        self.g.play("ann", "any", 360)
        self.clock += 361 * 60
        self.g.tick()
        self.assertEqual(self.g.db()["play"], {})
        with open(os.path.join(self.tmp.name, "gsched.conf"), "a") as f:
            f.write("PLAY_UNIT=game.service\nPLAY_GPUS=no such card\n")
        with self.assertRaises(self.g.Refuse):
            self.g.play("ann", "any", 360)
        self.g.play("ann", "0", 360)
        self.g.tick()
        self.assertEqual(len(self.g.db()["play"]), 1)
        self.clock += 121
        self.g.tick()
        self.assertEqual(self.g.db()["play"], {})

    def test_run_on_a_busy_card_leaves_no_booking(self):
        self.job(vram=16)
        self.assertEqual(self.g.main(["run", "low", "--vram", "8", "--", "true"]), 3)
        self.assertEqual([b["state"] for b in self.g.db()["b"].values()], ["active", "ended"])

    def old(self, *a):
        return subprocess.run([sys.executable, os.path.join(ROOT, "../rigwatch/bin/gpu-lease"), *a], capture_output=True, text=True, timeout=60)

    def test_old_gpu_lease_command(self):
        r = self.old("take", "anyone", "--mem-gb", "10")
        self.assertEqual((r.returncode, r.stdout), (0, "export CUDA_VISIBLE_DEVICES=GPU-0\n"))
        self.assertIn("replaced by gsched", r.stderr)
        self.assertEqual(self.old("take", "other", "--mem-gb", "10").returncode, 1)
        self.assertEqual(self.old("take", "anyone", "--mem-gb", "10").stdout, "export CUDA_VISIBLE_DEVICES=GPU-0\n")  # renewed
        self.assertIn("anyone", self.old("list").stdout)
        self.assertEqual(self.old("release", "anyone").stdout, "released 1\n")
        self.assertIn("play ann on gpu 0", self.old("play", "ann").stdout)
        self.assertEqual(self.old("take", "other").returncode, 1)
        self.assertIn("1 card(s) free", self.old("unplay", "ann").stdout)
        self.card(0, temp=80, used=0)
        self.assertEqual(self.old("take", "other").returncode, 1)
        self.assertNotIn("queued", {b["state"] for b in self.g.db()["b"].values()})


if __name__ == "__main__":
    unittest.main()
