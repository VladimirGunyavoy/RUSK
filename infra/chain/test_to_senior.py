"""Тесты прослойки to_senior.py и отказа в send_verified. Запуск: python3 ~/claude-work/system/infra/chain/test_to_senior.py"""
import argparse, json, os, sys, tempfile, time
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE); sys.path.insert(0, os.path.join(HERE, "..", "mail"))
import to_senior as T
import send_verified as SV

SENIOR = "hub-myproject-senior-1"; R1 = "hub-myproject-research-24"; R2 = "hub-myproject-research-25"
CALLS = []; ALIVE = [True]; NOW = [1_000_000.0]


def setup():
    d = tempfile.mkdtemp(); CALLS.clear(); ALIVE[0] = True; NOW[0] = 1_000_000.0
    T.deliver = lambda senior, text, sender: (CALLS.append((senior, text, sender)) or (0, "ok"))
    T.deliver_note = lambda snd, text: CALLS.append(("NOTE", snd, text))
    T.senior_alive = lambda s: ALIVE[0]
    T.time.time = lambda: NOW[0]
    return d


def A(d, senior=SENIOR, text="t", sender=R1, urgent=None):
    return T.cmd_send(argparse.Namespace(sender=sender, senior=senior, text=text, urgent=urgent, project=d))


def test_only_research():
    d = setup()
    assert A(d, sender="hub-myproject-worker-5") == T.REFUSED and not CALLS
    assert A(d, sender="hub-myproject-dispatcher-1") == T.REFUSED
    assert A(d, sender="hub-myproject-senior-1") == T.REFUSED
    assert A(d, senior="hub-myproject-worker-5") == T.REFUSED          # адресат не senior
    assert A(d) == 0 and len(CALLS) == 1


def test_limit_queue_and_batch():
    d = setup()
    assert A(d, text="первое") == 0 and len(CALLS) == 1                  # первая доставка сразу
    assert CALLS[0][1] == "[от hub-myproject-research-24, 1 сообщ. за 45 мин] первое"
    NOW[0] += 600; assert A(d, text="второе") == 0 and len(CALLS) == 1   # в пределах часа — очередь, не отказ
    NOW[0] += 600; assert A(d, text="третье", sender=R2) == 0 and len(CALLS) == 1
    st = T.Store(T.sentinel(d), lock=False); assert len(st.queue()) == 2
    NOW[0] += 600; assert T.cmd_flush(argparse.Namespace(project=d)) == 0 and len(CALLS) == 1   # час ещё не прошёл
    NOW[0] += 1900                                                       # 1000000+... > last+2700
    assert T.cmd_flush(argparse.Namespace(project=d)) == 0 and len(CALLS) == 2
    txt = CALLS[1][1]
    assert txt.startswith("[от hub-myproject-research-24, hub-myproject-research-25, 2 сообщ. за 45 мин]"), txt
    assert "второе" in txt and "третье" in txt
    assert T.Store(T.sentinel(d), lock=False).queue() == []
    NOW[0] += 100; A(d, text="четвёртое"); assert len(CALLS) == 2        # лимит снова от последней доставки


def test_no_traj_marker():
    d = setup()
    assert A(d, text="итог: всё ок") == 0 and CALLS[0][1].endswith("[без traj] итог: всё ок")
    d = setup()
    assert A(d, text="RESULT x, traj: knowledge/research/traj_a.md") == 0 and "[без traj]" not in CALLS[0][1]


def test_urgent_bypasses_and_logs():
    d = setup()
    A(d, text="обычное"); NOW[0] += 60; A(d, text="ждёт")
    last0 = T.Store(T.sentinel(d), lock=False).state()[SENIOR]["last_sent"]
    assert A(d, text="горит", urgent="блок: терял бы данные") == 0
    assert len(CALLS) == 2 and "СРОЧНО: блок: терял бы данные" in CALLS[1][1]
    st = T.Store(T.sentinel(d), lock=False)
    assert st.state()[SENIOR]["last_sent"] == last0                      # час не сброшен
    assert len(st.queue()) == 1                                          # очередь не тронута
    log = (T.sentinel(d) / "to_senior_urgent.log").read_text()
    assert R1 in log and "терял бы данные" in log and SENIOR in log


def test_no_live_senior_keeps_queue_and_notifies_once_per_hour():
    d = setup(); ALIVE[0] = False
    assert A(d, text="x") == T.NO_SENIOR
    assert len(T.Store(T.sentinel(d), lock=False).queue()) == 1
    notes = [c for c in CALLS if c[0] == "NOTE"]; assert len(notes) == 1 and notes[0][1] == R1
    NOW[0] += 600; T.cmd_flush(argparse.Namespace(project=d))
    assert len([c for c in CALLS if c[0] == "NOTE"]) == 1                # повторно в течение часа — нет
    NOW[0] += 3600; ALIVE[0] = True
    assert T.cmd_flush(argparse.Namespace(project=d)) == 0
    assert any(c[0] == SENIOR for c in CALLS) and T.Store(T.sentinel(d), lock=False).queue() == []


def test_failed_delivery_stays_in_queue():
    d = setup(); T.deliver = lambda s, t, snd: (2, "таймаут")
    assert A(d, text="x") == T.UNCONFIRMED
    st = T.Store(T.sentinel(d), lock=False); assert len(st.queue()) == 1 and SENIOR not in st.state()


def test_send_verified_refuses_senior_except_proxy_and_user():
    os.environ.pop("TO_SENIOR_PROXY", None)
    assert SV.send_verified(SENIOR, "x", "hub-myproject-worker-1")[0] == SV.REFUSED
    assert SV.send_verified(SENIOR, "x", "hub-myproject-research-24")[0] == SV.REFUSED      # и research — только через прослойку
    assert SV.senior_refusal(SENIOR, "user") is None and SV.senior_refusal(SENIOR, "Пользователь") is None
    assert SV.senior_refusal("hub-myproject-research-24", "hub-myproject-senior-1") is None   # ответы senior -> research не трогаем
    os.environ["TO_SENIOR_PROXY"] = "1"
    assert SV.senior_refusal(SENIOR, "x") is None
    os.environ.pop("TO_SENIOR_PROXY")


def test_meta_writes_senior_directly():
    os.environ.pop("TO_SENIOR_PROXY", None)
    assert SV.senior_refusal(SENIOR, "hub-myproject-meta-1") is None
    assert SV.senior_refusal(SENIOR, "hop-hub-myproject-meta-1") is None
    assert SV.senior_refusal(SENIOR, "hub-myproject-meta-3") is None
    assert SV.senior_refusal(SENIOR, "hub-myproject-worker-1") is not None      # остальные роли — по-прежнему отказ
    assert SV.senior_refusal(SENIOR, "hub-myproject-fixer-3") is not None
    assert SV.senior_refusal(SENIOR, "meta") is not None                         # не имя агента
    # без лимита: прослойка (to_senior) для meta по-прежнему отказывает
    T.deliver = lambda *a: (0, "ok"); d = setup()
    assert A(d, sender="hub-myproject-meta-1") == T.REFUSED


def test_project_root_from_subdir():
    """Вызов из подпапки проекта (.llm/chain) не заводит второе состояние: корень — вверх до journals/_sentinel."""
    import machine
    d = os.path.realpath(tempfile.mkdtemp()); os.makedirs(os.path.join(d, "journals", "_sentinel")); sub = os.path.join(d, ".llm", "chain"); os.makedirs(sub)
    old = os.getcwd(); env = os.environ.pop("CHAIN_PROJECT", None)
    try:
        os.chdir(sub)
        assert str(T.sentinel(None)) == os.path.join(d, "journals", "_sentinel")
        assert not os.path.exists(os.path.join(sub, "journals"))
        assert str(machine.project_root()) == d
    finally:
        os.chdir(old)
        if env: os.environ["CHAIN_PROJECT"] = env


if __name__ == "__main__":
    for k, v in list(globals().items()):
        if k.startswith("test_"):
            v(); print("ok", k)
