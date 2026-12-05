"""Dark model: scheduled refits and the view behind the darks page's Analysis tab.

Every `[darks] model_refit_days` (default 7; 0 = never) the service runs `python -m sequencer darks analyse`
(sequencer/darkmodel.py) as a low-priority subprocess while it is idle (no job or plan), so new darks (new
temperatures, the sentinel's ageing series) reach the model without anyone starting it. A run writes a new
<model_dir>/<stamp>/ and points latest.json at it; model darks (sequencer/modeldark.py) pick it up at their
next use. Earlier runs stay where they are (nothing is deleted), so going back is pointing latest.json at
one of them.

State in <model_dir>/refit.json: the last attempt (time, ok, error, stamp), so a failing run is retried after
the same interval rather than in a loop.
"""
import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import threading

FILES = (".svg", ".png", ".md", ".json")


def _iso(t):
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _unix(s):
    try:
        return dt.datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _subprocess_runner(data_dir, out_root, log):
    """darks analyse in a child process at the lowest CPU and IO priority. Returns (ok, message)."""
    def low():
        try:
            os.nice(15)
        except OSError:
            pass
    cmd = [sys.executable, "-m", "sequencer", "darks", "analyse", "--data", data_dir, "--out", out_root]
    if shutil.which("ionice"):
        cmd = ["ionice", "-c3"] + cmd                 # idle IO class: the archive read yields to everything
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    p = subprocess.run(cmd, cwd=root, capture_output=True, text=True, preexec_fn=low)
    if p.returncode != 0:
        tail = (p.stderr or p.stdout or "").strip().splitlines()[-1:] or ["no output"]
        return False, f"exit {p.returncode}: {tail[0][:300]}"
    return True, (p.stdout or "").strip().splitlines()[-1] if p.stdout else ""


class ModelRefit:
    def __init__(self, svc, out_root, every_days=7.0, runner=None, poll_s=300.0):
        self.svc, self.out, self.every_days = svc, out_root, float(every_days)
        self.runner = runner or _subprocess_runner
        self.poll_s = poll_s
        self.running = False
        self.state_path = os.path.join(out_root, "refit.json")
        self._lock = threading.Lock()
        self._th = None

    # ---- state ---------------------------------------------------------------------------------
    def _state(self):
        try:
            with open(self.state_path) as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return {}

    def _save(self, st):
        os.makedirs(self.out, exist_ok=True)
        tmp = self.state_path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(st, fh, indent=1)
        os.replace(tmp, self.state_path)

    def latest(self):
        try:
            with open(os.path.join(self.out, "latest.json")) as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return None

    def next_due(self):
        """Unix time of the next refit, or None when refits are off."""
        if self.every_days <= 0:
            return None
        last = [t for t in (_unix((self.latest() or {}).get("created")), self._state().get("attempt_unix")) if t]
        return (max(last) + self.every_days * 86400.0) if last else self.svc.clock.time()

    # ---- running -------------------------------------------------------------------------------
    def start(self):
        if self.every_days <= 0:
            return
        self._th = threading.Thread(target=self._loop, name="modelrefit", daemon=True)
        self._th.start()

    def _loop(self):
        while not self.svc.halt.wait(self.poll_s):
            due = self.next_due()
            if due is not None and self.svc.clock.time() >= due and self.svc.idle():
                self.run_now("scheduled")

    def run_now(self, why="operator"):
        """Run one refit (blocking). Returns (ok, message); refuses while one is running."""
        with self._lock:
            if self.running:
                return False, "a refit is already running"
            self.running = True
        t0 = self.svc.clock.time()
        self.svc.log(f"dark model: refit ({why}), every {self.every_days:g} d")
        try:
            ok, msg = self.runner(self.svc.s.data_dir, self.out, self.svc.log)
        except Exception as e:  # noqa: BLE001
            ok, msg = False, f"{type(e).__name__}: {e}"
        finally:
            self.running = False
        lt = self.latest() or {}
        self._save({"attempt": _iso(t0), "attempt_unix": t0, "ok": ok, "message": msg, "why": why,
                    "stamp": lt.get("stamp") if ok else None})
        self.svc.log(f"dark model: refit {'done: ' + str(lt.get('dir')) if ok else 'FAILED: ' + msg}")
        return ok, msg

    # ---- view ----------------------------------------------------------------------------------
    def runs(self):
        try:
            names = sorted(n for n in os.listdir(self.out)
                           if os.path.isfile(os.path.join(self.out, n, "summary.json")))
        except OSError:
            return []
        return names

    def file_path(self, run, name):
        """Path of a run's report file for the page, or None (only names listed in that run, no paths)."""
        if run not in self.runs() or os.path.basename(name) != name or not name.endswith(FILES):
            return None
        p = os.path.join(self.out, run, name)
        return p if os.path.isfile(p) else None

    def view(self):
        st = self._state()
        due = self.next_due()
        lt = self.latest()
        out = {"every_days": self.every_days, "running": self.running, "runs": self.runs(),
               "next_due": _iso(due) if due else None, "last_attempt": st or None, "latest": None}
        if not lt or not lt.get("dir"):
            return out
        d = lt["dir"]
        try:
            with open(os.path.join(d, "summary.json")) as fh:
                s = json.load(fh)
        except (OSError, ValueError):
            return out
        run = os.path.basename(os.path.normpath(d))
        nm, cl, ht = s.get("noise_model") or {}, s.get("classes") or {}, s.get("hot_td") or {}
        cells = [c for c in s.get("cells", []) if c.get("ratio") is not None]
        dark = sorted(c["ratio"] for c in cells if c.get("exposure", 0) > 1)
        counts = cl.get("counts") or {}
        ag = s.get("ageing") or {}
        lag = s.get("temperature_lag") or []
        out["latest"] = {
            "run": run, "stamp": lt.get("stamp"), "created": s.get("created"), "camera": s.get("camera"),
            "gain": s.get("gain"), "frames": s.get("frames"), "span": s.get("span"), "T_range": s.get("T_range"),
            "runtime_s": s.get("runtime_s"), "read_noise_adu": s.get("read_noise_adu"),
            "Td": nm.get("Td"), "Td_se": nm.get("Td_se"), "K_adu2_s": nm.get("K_adu2_s"), "T_ref": s.get("T_ref"),
            "loo_ratio_median": dark[len(dark) // 2] if dark else None, "loo_ratio_max": dark[-1] if dark else None,
            "bad": counts, "pixels": cl.get("pixels"),
            "hot_td_median": ht.get("td_median"), "hot_rel_err_median": ht.get("loo_rel_err_median"),
            "lag_max_c": max((abs(b.get("offset_c") or 0) for b in lag), default=None),
            "glow": (s.get("glow") or {}).get("max_minus_median"),
            "ageing": {"exposure": ag.get("exposure"), "tcell": ag.get("tcell"), "ref_day": ag.get("ref_day"),
                       "floor": ag.get("floor"),
                       "days": [{k: x.get(k) for k in ("day", "age_days", "T", "level_shift", "extra_rms",
                                                        "hot_new_vs_ref", "hot_gone_vs_ref")}
                                for x in ag.get("days", [])]},
            "cells": [{k: c.get(k) for k in ("name", "exposure", "T", "n", "noise", "pedestal", "loo_good",
                                              "floor", "ratio")} for c in cells],
            "files": sorted(n for n in os.listdir(d) if n.endswith(FILES) and n != "summary.json"),
        }
        return out
