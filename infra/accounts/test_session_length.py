"""Тесты session_length.py и корридора проекта в pulse.py. Запуск: python3 -m pytest -q test_session_length.py  (или python3 test_session_length.py)."""
import json, os, sys, tempfile
import numpy as np
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "chain"))
import session_length as sl


def synth(n_sess, S=1.0, H=0.5, a=0.02, b=0.0004, g=3000, ctx0=60000, nsteps=60, noise=0.003, seed=0):
    r = np.random.default_rng(seed); out = []
    for i in range(n_sess):
        n = np.arange(1, nsteps + 1); tok = ctx0 + g * n + r.normal(0, 500, nsteps)
        out.append(dict(sid=str(i), name=f"x-worker-{i}", role="worker", model="M", S=S, H=H, N=nsteps, ctx0=ctx0, g=g,
                        wc=a + b * tok / 1e3 + r.normal(0, noise, nsteps), wt=tok, done=True, ts0=0))
    return out


def test_recovers_known_optimum():
    S, H, b, g, ctx0 = 1.0, 0.5, 0.0004, 3000, 60000
    N_true = np.sqrt(2 * (S + H) / (b * g / 1e3))     # g в тыс. токенов, как в модуле
    res = sl.analyse_group(synth(12), window_tok=1_000_000)
    assert abs(res["N_star"] - N_true) / N_true < 0.15, (res["N_star"], N_true)
    opt_true = 100 * (ctx0 + g * N_true) / 1e6
    assert abs(res["opt"] - opt_true) < 3, (res["opt"], opt_true)
    assert res["ci"][0] <= res["opt"] <= res["ci"][1]
    assert res["zone"][0] <= res["opt"] <= res["zone"][1]


def test_low_data_flag():
    res = sl.analyse_group(synth(3), window_tok=1_000_000)
    assert "мало сданных" in res["flag"]
    assert sl.analyse_group(synth(8), window_tok=1_000_000)["n_handoff"] == 8


def test_no_minimum_when_cost_flat():
    res = sl.analyse_group(synth(6, b=0.0), window_tok=1_000_000)
    assert np.isnan(res["opt"]) or res["flag"]


def test_current_soft_from_corridors_json():
    with tempfile.TemporaryDirectory() as d:
        os.makedirs(os.path.join(d, ".llm", "chain"))
        assert sl.current_soft(d, "worker", {"worker": 30}) == (30, "класс")
        json.dump({"worker": {"soft": 22}}, open(os.path.join(d, ".llm", "chain", "corridors.json"), "w"))
        assert sl.current_soft(d, "worker", {"worker": 30}) == (22, "проект")


def test_pulse_uses_project_soft():
    import pulse
    with tempfile.TemporaryDirectory() as d:
        os.makedirs(os.path.join(d, ".llm", "chain")); old = pulse.CHAIN_DIR; pulse.CHAIN_DIR = __import__("pathlib").Path(d)
        try:
            p = pulse.WorkerPulse("t-worker-1", "s")
            assert p.effective_soft() == (45, "")
            cf = os.path.join(d, ".llm", "chain", "corridors.json")
            json.dump({"worker": {"soft": 22}}, open(cf, "w")); assert p.effective_soft() == (22, "проект")
            json.dump({"worker": {"soft": 99}}, open(cf, "w")); assert p.effective_soft() == (45, "")      # выше харда — игнор
            open(cf, "w").write("{битый"); assert p.effective_soft() == (45, "")
            json.dump({"research": {"soft": 20}}, open(cf, "w")); assert p.effective_soft() == (45, "")    # другой роли
        finally:
            pulse.CHAIN_DIR = old


if __name__ == "__main__":
    for k, v in list(globals().items()):
        if k.startswith("test_"):
            v(); print("ok", k)
