"""Dark model refits and the Analysis tab's API: the view of the latest run, its files (and nothing else),
a refit through the runner, its schedule, and a failing refit recorded without touching the latest model."""
import json
import os
import urllib.error
import urllib.request

import pytest

from sequencer.httpapi import serve


def _run_dir(root, stamp, created="2026-12-05T08:00:00Z"):
    d = os.path.join(root, stamp)
    os.makedirs(d)
    s = {"created": created, "camera": "tele", "gain": 200, "frames": 100, "span": ["2026-11-09", "2026-12-05"],
         "T_range": [4.2, 26.0], "runtime_s": 50, "read_noise_adu": 17.7, "T_ref": 10.0,
         "noise_model": {"Td": 4.15, "Td_se": 0.06, "K_adu2_s": 5.97},
         "classes": {"counts": {"hot": 3, "warm": 5, "noisy": 2, "any": 10}, "pixels": 1000},
         "hot_td": {"td_median": 5.6, "loo_rel_err_median": 0.08},
         "cells": [{"name": "e0.001_t+7", "exposure": 0.001, "T": 7, "n": 12, "ratio": 1.7},
                   {"name": "e60_t+10", "exposure": 60, "T": 10, "n": 15, "ratio": 1.1},
                   {"name": "e120_t+10", "exposure": 120, "T": 10, "n": 15, "ratio": 1.2}],
         "temperature_lag": [{"offset_c": -0.02}, {"offset_c": 0.03}], "glow": {"max_minus_median": 0.04},
         "ageing": {"exposure": 60, "tcell": 16, "ref_day": "2026-12-04", "days": [{"day": "2026-11-20", "age_days": 14}]}}
    with open(os.path.join(d, "summary.json"), "w") as fh:
        json.dump(s, fh)
    for n in ("report.md", "loo.svg", "a_map.png", "model.fits"):
        with open(os.path.join(d, n), "w") as fh:
            fh.write("x")
    with open(os.path.join(root, "latest.json"), "w") as fh:
        json.dump({"dir": d, "stamp": stamp, "created": created}, fh)
    return d


def _get(base, path):
    with urllib.request.urlopen(base + path, timeout=10) as r:
        return r.headers.get("Content-Type"), r.read()


def test_view_files_and_refit(make_service):
    svc = make_service(speed=300)
    R = svc.modelrefit
    assert R.every_days == 7.0 and R.view()["latest"] is None and R.next_due() is not None
    _run_dir(R.out, "20261122", created="2026-11-22T18:18:36Z")
    v = R.view()["latest"]
    assert v["run"] == "20261122" and v["Td"] == 4.15 and v["loo_ratio_median"] == 1.2
    assert v["loo_ratio_max"] == 1.2 and v["lag_max_c"] == 0.03 and v["bad"]["any"] == 10
    assert v["files"] == ["a_map.png", "loo.svg", "report.md"]            # no FITS, no summary.json
    assert R.file_path("20261122", "loo.svg") and R.file_path("20261122", "model.fits") is None
    assert R.file_path("20261122", "../latest.json") is None and R.file_path("x", "loo.svg") is None

    calls = []

    def runner(data, out, log):
        calls.append((data, out))
        _run_dir(out, "20261205")
        return True, out
    R.runner = runner
    assert R.run_now("test") == (True, R.out)
    assert calls == [(svc.s.data_dir, R.out)] and R.view()["latest"]["run"] == "20261205"
    assert R.view()["runs"] == ["20261122", "20261205"]                  # the older run is kept
    st = R.view()["last_attempt"]
    assert st["ok"] and st["stamp"] == "20261205"
    assert R.next_due() > svc.clock.time() + 6 * 86400                  # a week after this run

    R.runner = lambda data, out, log: (False, "exit 1: boom")
    ok, msg = R.run_now("test")
    assert not ok and R.view()["latest"]["run"] == "20261205"            # a failure keeps the model
    assert R.view()["last_attempt"]["ok"] is False and "boom" in R.view()["last_attempt"]["message"]
    assert any("refit FAILED" in line for line in svc.st["log"])


def test_model_api(make_service):
    svc = make_service(speed=300)
    _run_dir(svc.modelrefit.out, "20261205")
    srv = serve(svc, host="127.0.0.1", port=0)
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        m = json.loads(_get(base, "/api/darks/model")[1])
        assert m["latest"]["run"] == "20261205" and m["every_days"] == 7.0
        ct, body = _get(base, "/api/darks/model/20261205/loo.svg")
        assert ct == "image/svg+xml" and body == b"x"
        assert _get(base, "/api/darks/model/20261205/report.md")[0].startswith("text/markdown")
        for bad in ("/api/darks/model/20261205/model.fits", "/api/darks/model/20261205/..%2Flatest.json",
                    "/api/darks/model/nope/loo.svg", "/api/darks/model/20261205"):
            with pytest.raises(urllib.error.HTTPError) as e:
                _get(base, bad)
            assert e.value.code == 404, bad
    finally:
        srv.shutdown()


def test_refit_off(make_service):
    svc = make_service(speed=300, extra={"darks": {"model_refit_days": 0}})
    assert svc.modelrefit.next_due() is None and svc.modelrefit.view()["next_due"] is None
