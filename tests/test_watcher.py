"""State machine watcher, hwnd fake tanpa UIA asli."""
import logging
import os
import tempfile

from src.db import list_since
from src.watcher import Watcher

TUNAI = {"total_raw": "150.000,00", "tunai_raw": "200.000,00", "debit_raw": "0", "bank_raw": ""}


def _watcher(snap=None, nos=None, kasir="", tanggal=""):
    t = [0.0]
    nos = nos if nos is not None else {}
    w = Watcher(db_path=os.path.join(tempfile.mkdtemp(), "w.db"),
                read_dialog_fn=lambda h: dict(snap or TUNAI),
                read_kasir_fn=lambda m: kasir,
                read_tanggal_fn=lambda m: tanggal,
                read_no_fn=lambda m: (nos.get(m, ["Auto"])[0]
                                      if len(nos.get(m, ["Auto"])) == 1
                                      else nos[m].pop(0)),
                enum_fn=lambda: [], clock=lambda: t[0])
    w._tick_time = t
    return w


def _run(w, steps=30):
    for _ in range(steps):
        w.tick()
        w._tick_time[0] += 0.1
        if not w.sessions and not w.pending:
            break


def test_save_flow(caplog):
    """Alur utama: tutup + total>0 -> pending, nomor muncul -> tersimpan 1 baris."""
    w = _watcher(nos={"m1": ["Auto", "7788"]})
    w.on_dialog_open(111, "m1")
    with caplog.at_level(logging.INFO, logger="cndesktop"):
        w.on_dialog_close(111)
        _run(w)
    rows = list_since(w.db)
    assert len(rows) == 1 and rows[0]["kategori"] == "Tunai" and rows[0]["total"] == 150000
    assert 111 not in w.sessions


def test_close_with_number_saves():
    """Tutup-dialog + no sudah angka -> pending dulu, tersimpan di poll berikut."""
    w = _watcher(nos={"m1": ["9001"]})
    w.on_dialog_open(111, "m1")
    _run(w, steps=5)
    w.on_dialog_close(111)
    assert 111 not in w.sessions and w.pending is not None and list_since(w.db) == []
    _run(w, steps=10)
    rows = list_since(w.db)
    assert len(rows) == 1 and rows[0]["no_transaksi"] == "9001"


def test_close_auto_goes_pending(caplog):
    """Tutup-dialog + masih Auto + total>0 -> slot pending, tanpa save/warning."""
    w = _watcher()
    w.on_dialog_open(111, "m1")
    _run(w, steps=5)
    with caplog.at_level(logging.WARNING, logger="cndesktop"):
        w.on_dialog_close(111)
    assert list_since(w.db) == [] and "needs_review" not in caplog.text
    assert 111 not in w.sessions and w.pending is not None


def test_close_without_save():
    """Tutup + total>0 tanpa nomor -> pending (save menyusul saat nomor muncul)."""
    w = _watcher()
    w.on_dialog_open(111, "m1")
    _run(w, steps=5)
    w.on_dialog_close(111)
    assert list_since(w.db) == []
    assert 111 not in w.sessions and w.pending is not None


def test_close_empty_discards():
    """Tutup + total kosong (= Batal sejati) -> tanpa pending, tanpa save."""
    w = _watcher(snap={"total_raw": "", "tunai_raw": "", "debit_raw": "", "bank_raw": ""})
    w.on_dialog_open(111, "m1")
    _run(w, steps=5)
    w.on_dialog_close(111)
    assert 111 not in w.sessions and w.pending is None and list_since(w.db) == []


def test_multi_hwnd():
    """Dua penjualan berurutan (tutup-A -> nomor-A -> tutup-B -> nomor-B) -> 2 baris."""
    w = _watcher(nos={"m1": ["Auto", "Auto", "9001", "9001"], "m2": ["Auto", "9002"]})
    w.on_dialog_open(111, "m1")
    _run(w, steps=5)
    w.on_dialog_close(111)
    _run(w)  # nomor-A muncul -> save baris 1
    assert len(list_since(w.db)) == 1
    w.on_dialog_open(222, "m2")
    _run(w, steps=5)
    w.on_dialog_close(222)
    _run(w)  # nomor-B muncul -> save baris 2
    assert len(list_since(w.db)) == 2


def test_reattach_after_kill():
    """Simulasi kill Ketoko -> buka lagi: pending tersisa, sesi terdeteksi ulang."""
    import tempfile
    t = [0.0]
    wins = [(555, "Pembayaran")]
    w = Watcher(db_path=os.path.join(tempfile.mkdtemp(), "r.db"),
                read_dialog_fn=lambda h: dict(TUNAI),
                read_no_fn=lambda m: "Auto",
                enum_fn=lambda: list(wins), clock=lambda: t[0])
    w._reconcile()
    assert 555 in w.sessions  # dialog terdeteksi
    wins.clear()  # kill: semua window hilang (hwnd fake -> _alive False)
    t[0] += 10.0
    w.tick()  # tutup -> slot pending (sesi hilang)
    assert 555 not in w.sessions and w.pending is not None
    t[0] += 10.0
    w.tick()  # Auto terus -> tanpa save, tanpa crash
    assert 555 not in w.sessions and list_since(w.db) == []
    wins.append((555, "Pembayaran"))  # buka lagi
    w._reconcile()
    assert 555 in w.sessions  # terdeteksi ulang


def test_close_watch_late_number_saves():
    """Nomor muncul SETELAH tutup -> slot pending + transisi simpan (sekali pakai)."""
    w = _watcher(nos={"m1": ["Auto"] * 10 + ["9001"] * 60})
    w.on_dialog_open(111, "m1")
    _run(w, steps=5)
    w.on_dialog_close(111)
    assert 111 not in w.sessions and w.pending is not None
    _run(w, steps=60)
    rows = list_since(w.db)
    assert len(rows) == 1 and rows[0]["no_transaksi"] == "9001"
    assert w.pending is None


def test_close_watch_formatted_no_saves_both():
    """No dokumen format kasir -> tersimpan utuh + counter benar."""
    w = _watcher(nos={"m1": ["Auto"] * 10 + ["001519/KSR/SURJO/1026"] * 60})
    w.on_dialog_open(111, "m1")
    _run(w, steps=5)
    w.on_dialog_close(111)
    _run(w, steps=60)
    r = list_since(w.db)[0]
    assert r["no_transaksi"] == "001519/KSR/SURJO/1026" and r["no_urut"] == "001519"


def test_pending_late_number_30s():
    """Tutup-Auto lalu nomor muncul 30 dtk kemudian -> tersimpan 1 baris."""
    w = _watcher(nos={"m1": ["Auto"] * 10 + ["9001"] * 60})
    w.on_dialog_open(111, "m1")
    _run(w, steps=5)
    w.on_dialog_close(111)
    w._tick_time[0] += 30.0  # nomor kasir telat 30 dtk (kasus 001529)
    _run(w, steps=60)
    rows = list_since(w.db)
    assert len(rows) == 1 and rows[0]["no_transaksi"] == "9001"


def test_pending_same_number_no_double():
    """Transisi ulang nomor sama -> tidak dobel."""
    w = _watcher(nos={"m1": ["Auto"] * 10 + ["9001"] * 60})
    w.on_dialog_open(111, "m1")
    _run(w, steps=5)
    w.on_dialog_close(111)
    _run(w, steps=60)
    assert len(list_since(w.db)) == 1
    _run(w, steps=30)
    assert len(list_since(w.db)) == 1


def test_pending_cancel_no_save():
    """Batal (Auto terus) -> tidak ada save, pending tetap menunggu."""
    w = _watcher(nos={"m1": ["Auto"] * 100})
    w.on_dialog_open(111, "m1")
    _run(w, steps=5)
    w.on_dialog_close(111)
    _run(w, steps=60)
    assert list_since(w.db) == []


def test_tick_empty_read_keeps_snap():
    """T1: baca penuh lalu baca kosong -> snapshot lama utuh."""
    calls = [{"total_raw": "150.000,00", "tunai_raw": "200.000,00", "debit_raw": "0", "bank_raw": ""},
             {"total_raw": "", "tunai_raw": "", "debit_raw": "", "bank_raw": ""}]
    import tempfile
    t = [0.0]
    w = Watcher(db_path=os.path.join(tempfile.mkdtemp(), "m.db"),
                read_dialog_fn=lambda h: dict(calls[0] if t[0] < 0.4 else calls[1]),
                read_no_fn=lambda m: "Auto",
                enum_fn=lambda: [], clock=lambda: t[0])
    w._tick_time = t
    w.on_dialog_open(111, "m1")
    for _ in range(6):
        w.tick()
        t[0] += 0.1
    assert w.sessions[111]["snap"].get("total_raw") == "150.000,00"


def test_no_transition_logged(caplog):
    """Transisi Auto->angka->Auto tercatat di log (peta timing nomor, tanpa dialog)."""
    w = _watcher(nos={"m1": ["Auto", "9001", "Auto", "Auto"]})
    w.on_dialog_open(111, "m1")
    w.on_dialog_close(111)
    w._main = "m1"  # simulasi enum sudah menemukan window utama
    with caplog.at_level(logging.INFO, logger="cndesktop"):
        for _ in range(25):  # manual (tanpa break dini _run) agar transisi pasca-save ikut terbaca
            w.tick()
            w._tick_time[0] += 0.1
    assert "'Auto' -> '9001'" in caplog.text and "'9001' -> 'Auto'" in caplog.text


def test_mismatch_defaults_tunai():
    """Pola tak dikenal (ala Deposit/Kredit/E-Money): default Tunai, tetap tersimpan.

    Total dari kasir; dialog gagal/parsial bukan alasan hangus (lag).
    """
    w = _watcher(snap={"total_raw": "100.000,00", "tunai_raw": "0",
                       "debit_raw": "30.000,00", "bank_raw": "BCA"},
                 nos={"m1": ["9001"]})
    w.on_dialog_open(111, "m1")
    w.on_dialog_close(111)
    _run(w)
    rows = list_since(w.db)
    assert len(rows) == 1 and rows[0]["kategori"] == "Tunai" and rows[0]["total"] == 100000


def test_incomplete_data_defaults_tunai():
    """Total ada tapi komposisi tak lengkap (debit separuh tanpa bank) -> Tunai, tersimpan."""
    w = _watcher(snap={"total_raw": "150.000,00", "tunai_raw": "", "debit_raw": "50.000,00", "bank_raw": ""},
                 nos={"m1": ["9001"]})
    w.on_dialog_open(111, "m1")
    w.on_dialog_close(111)
    _run(w)
    rows = list_since(w.db)
    assert len(rows) == 1 and rows[0]["kategori"] == "Tunai" and rows[0]["total"] == 150000


def test_blink_250ms_saves():
    """Kedip nomor 250ms (ala 001641:259ms) tetap tertangkap polling 75ms."""
    import tempfile
    t = [0.0]
    w = Watcher(db_path=os.path.join(tempfile.mkdtemp(), "b.db"),
                read_dialog_fn=lambda h: dict(TUNAI),
                read_no_fn=lambda m: "9001" if 0.6 <= t[0] < 0.85 else "Auto",
                enum_fn=lambda: [], clock=lambda: t[0])
    w._tick_time = t
    w.on_dialog_open(111, "m1")
    for _ in range(5):  # 0.0-0.5: isi snap
        w.tick()
        t[0] += 0.1
    w.on_dialog_close(111)  # pending di t=0.5
    assert w.pending is not None
    for _ in range(10):  # 0.5-1.5: lewati jendela kedip 0.6-0.85
        w.tick()
        t[0] += 0.1
    rows = list_since(w.db)
    assert len(rows) == 1 and rows[0]["no_transaksi"] == "9001"


def test_number_before_close_pairs_active():
    """Nomor datang 14ms sebelum tutup (ala 001643) -> pakai snap sesi-aktif, bukan pending basi."""
    new = {"total_raw": "44.600,00", "tunai_raw": "50.000,00", "debit_raw": "0", "bank_raw": ""}
    old = {"total_raw": "25.200,00", "tunai_raw": "25.200,00", "debit_raw": "0", "bank_raw": ""}
    w = _watcher(snap=new, nos={"m1": ["Auto", "001643/KSR/SURJO/1026", "Auto"]})
    w.on_dialog_open(222, "m1")
    _run(w, steps=5)  # isi snap sesi-aktif = 44600
    assert w.sessions[222]["snap"].get("total_raw") == "44.600,00"
    w.pending = {"snap": dict(old), "main": "m1", "t": w._tick_time[0] - 312.9}  # paksa basi ala 001642
    _run(w)
    rows = list_since(w.db)
    assert len(rows) == 1 and rows[0]["total"] == 44600 and rows[0]["no_urut"] == "001643"
    assert w.pending is None and 222 not in w.sessions
    w.on_dialog_close(222)  # close susulan: sesi sudah dikonsumsi -> tanpa duplikat
    _run(w, steps=10)
    assert len(list_since(w.db)) == 1


def test_open_clears_stale_pending():
    """Sesi baru membersihkan pending basi tanpa nomor."""
    w = _watcher()
    w.on_dialog_open(111, "m1")
    _run(w, steps=5)
    w.on_dialog_close(111)
    assert w.pending is not None
    w.on_dialog_open(222, "m1")
    assert w.pending is None and 222 in w.sessions


def test_obj_filter():
    """WinEvent non-window (_obj != 0) diabaikan: tanpa sesi baru / tanpa false-close."""
    import src.watcher as W
    w = _watcher()
    orig_proc, orig_title = W.get_window_process_name, W._title
    W.get_window_process_name = lambda h: "KetokoD.exe"
    W._title = lambda h: "Pembayaran"
    try:
        w.on_dialog_open(111, "m1")
        _run(w, steps=5)
        w._event(None, W.EV_HIDE, 111, 1, 0, 0, 0)  # false close -> abaikan
        assert 111 in w.sessions and w.pending is None
        w._event(None, W.EV_HIDE, 111, 0, 0, 0, 0)  # close asli
        assert 111 not in w.sessions and w.pending is not None
    finally:
        W.get_window_process_name, W._title = orig_proc, orig_title


def test_batal_line_isi_ada(caplog):
    """Batal dengan sebagian field terbaca -> baris sebut fieldnya (diagnosis locator)."""
    w = _watcher(snap={"total_raw": "", "tunai_raw": "50.000,00", "debit_raw": "", "bank_raw": ""})
    w.on_dialog_open(111, "m1")
    _run(w, steps=5)
    assert w.sessions[111].get("seen") is True
    with caplog.at_level(logging.INFO, logger="cndesktop"):
        w.on_dialog_close(111)
    assert "batal" in caplog.text and "ada=tunai" in caplog.text
    assert w.pending is None and list_since(w.db) == []


def test_unread_bukan_batal(caplog):
    """Snap tak pernah terbaca (reader selalu kosong) -> warning gagal-baca, bukan batal diam."""
    w = _watcher(snap={"total_raw": "", "tunai_raw": "", "debit_raw": "", "bank_raw": ""})
    w.on_dialog_open(111, "m1")
    _run(w, steps=5)  # tick baca kosong terus -> seen tetap False
    assert w.sessions[111].get("seen") is False
    with caplog.at_level(logging.WARNING, logger="cndesktop"):
        w.on_dialog_close(111)  # fallback read juga kosong
    assert "gagal-baca" in caplog.text
    assert w.pending is None and list_since(w.db) == []


def test_blink_150ms_saves():
    """Kedip nomor 150ms tetap tertangkap polling 30ms + reader cepat."""
    import tempfile
    t = [0.0]
    w = Watcher(db_path=os.path.join(tempfile.mkdtemp(), "b150.db"),
                read_dialog_fn=lambda h: dict(TUNAI),
                read_no_fn=lambda m: "9002" if 0.6 <= t[0] < 0.75 else "Auto",
                enum_fn=lambda: [], clock=lambda: t[0])
    w._tick_time = t
    w.on_dialog_open(111, "m1")
    for _ in range(5):  # 0.0-0.5: isi snap
        w.tick()
        t[0] += 0.1
    w.on_dialog_close(111)  # pending di t=0.5
    assert w.pending is not None
    for _ in range(10):  # 0.5-1.5: lewati jendela kedip 0.60-0.75
        w.tick()
        t[0] += 0.1
    rows = list_since(w.db)
    assert len(rows) == 1 and rows[0]["no_transaksi"] == "9002"


def test_fast_first():
    """Tick awal hanya fast; full pertama setelah grace, atau cepat bila fast dapat total."""
    import tempfile
    t = [0.0]
    calls = {"full": [], "fast": []}

    def fake_full(h):
        calls["full"].append(t[0])
        return dict(TUNAI)

    def fake_fast(h):
        calls["fast"].append(t[0])
        return {"total_raw": "", "tunai_raw": "", "debit_raw": "", "bank_raw": ""}

    w = Watcher(db_path=os.path.join(tempfile.mkdtemp(), "ff.db"),
                read_dialog_fn=fake_full, read_dialog_fast_fn=fake_fast,
                read_no_fn=lambda m: "Auto", enum_fn=lambda: [], clock=lambda: t[0])
    w.on_dialog_open(111, "m1")
    for _ in range(5):  # t 0.0-0.4, snap kosong -> fast saja
        w.tick()
        t[0] += 0.1
    assert len(calls["fast"]) > 0 and calls["full"] == []
    t[0] = 1.5  # grace berlalu -> full pertama
    w.tick()
    assert len(calls["full"]) >= 1

    # fast dapat total non-Tunai -> full langsung tanpa tunggu grace;
    # fast Tunai lengkap -> full tetap skip
    t2 = [0.0]
    calls2 = {"full": [], "fast": []}
    PART = {"total_raw": "150.000,00", "tunai_raw": "50.000,00", "debit_raw": "", "bank_raw": ""}

    def fake_full2(h):
        calls2["full"].append(t2[0])
        return dict(TUNAI)

    def fake_fast2(h):
        calls2["fast"].append(t2[0])
        return dict(PART)

    w2 = Watcher(db_path=os.path.join(tempfile.mkdtemp(), "ff2.db"),
                 read_dialog_fn=fake_full2, read_dialog_fast_fn=fake_fast2,
                 read_no_fn=lambda m: "Auto", enum_fn=lambda: [], clock=lambda: t2[0])
    w2.on_dialog_open(222, "m1")
    for _ in range(8):  # t 0.0-0.7
        w2.tick()
        t2[0] += 0.1
    assert calls2["full"] and calls2["full"][0] < 1.0


def test_skip_full_when_tunai():
    """Snap Tunai lengkap -> full scan mahal tak pernah jalan (grace+cadence lewat)."""
    import tempfile
    t = [0.0]
    calls = {"full": 0, "fast": 0}

    def fake_full(h):
        calls["full"] += 1
        return dict(TUNAI)

    def fake_fast(h):
        calls["fast"] += 1
        return dict(TUNAI)

    w = Watcher(db_path=os.path.join(tempfile.mkdtemp(), "sf.db"),
                read_dialog_fn=fake_full, read_dialog_fast_fn=fake_fast,
                read_no_fn=lambda m: "Auto", enum_fn=lambda: [], clock=lambda: t[0])
    w.on_dialog_open(111, "m1")
    for _ in range(20):  # t 0.0-1.9: grace + 1 cadence full terlewati
        w.tick()
        t[0] += 0.1
    assert calls["fast"] > 0 and calls["full"] == 0
    assert w.sessions[111]["snap"].get("total_raw") == "150.000,00"


def test_close_fallback_fast():
    """Fallback close pakai fast (bukan full 3 dtk): fast dipanggil, full tidak."""
    import tempfile
    t = [0.0]
    calls = {"full": 0, "fast": 0}

    def fake_full(h):
        calls["full"] += 1
        return dict(TUNAI)

    def fake_fast(h):
        calls["fast"] += 1
        return dict(TUNAI)

    w = Watcher(db_path=os.path.join(tempfile.mkdtemp(), "cf.db"),
                read_dialog_fn=fake_full, read_dialog_fast_fn=fake_fast,
                read_no_fn=lambda m: "Auto", enum_fn=lambda: [], clock=lambda: t[0])
    w.on_dialog_open(111, "m1")
    w.on_dialog_close(111)  # snap kosong -> fallback fast
    assert calls["fast"] >= 1 and calls["full"] == 0
    assert w.pending is not None  # fast selamatkan total -> pending


def test_warn_throttle(caplog):
    """Baca lambat berurutan -> warning pertama saja, sisanya debug (max 1/menit)."""
    import tempfile
    t = [10.0]

    def slow_no(m):
        t[0] += 0.5  # simulasi baca 0.5s (jam fake ikut maju)
        return "Auto"

    w = Watcher(db_path=os.path.join(tempfile.mkdtemp(), "wt.db"),
                read_dialog_fn=lambda h: dict(TUNAI),
                read_no_fn=slow_no, enum_fn=lambda: [], clock=lambda: t[0])
    w._main = "m1"
    w._last_warn_no = -100.0
    with caplog.at_level(logging.WARNING, logger="cndesktop"):
        w._poll_pending(t[0])
        w._poll_pending(t[0])
    assert caplog.text.count("read_no lambat") == 1


def test_kasir_primary_dialog_gagal_tetap_tunai():
    """Lag: total dialog gagal total, total kasir ada -> Tunai 150000 tersimpan."""
    w = _watcher(snap={"total_raw": "", "tunai_raw": "", "debit_raw": "", "bank_raw": ""},
                 nos={"m1": ["Auto", "9001"]}, kasir="150.000,00")
    w.on_dialog_open(111, "m1")
    _run(w, steps=5)
    w.on_dialog_close(111)
    assert w.pending is not None
    _run(w)
    rows = list_since(w.db)
    assert len(rows) == 1 and rows[0]["total"] == 150000
    assert rows[0]["kategori"] == "Tunai" and rows[0]["tunai"] == 150000


def test_gagal_ganda_skip_tanpa_save():
    """Kasir + dialog dua-dua gagal -> skip + tanpa pending, nomor pun tak disimpan."""
    w = _watcher(snap={"total_raw": "", "tunai_raw": "", "debit_raw": "", "bank_raw": ""},
                 nos={"m1": ["Auto", "9001"]}, kasir="")
    w.on_dialog_open(111, "m1")
    _run(w, steps=5)
    w.on_dialog_close(111)
    assert w.pending is None
    _run(w)
    assert list_since(w.db) == []


def test_tambah_item_sesi_baru_snapshot_baru():
    """Tutup-untuk-tambah-item (tanpa nomor) dibuang; buka ulang = snapshot baru."""
    w = _watcher(nos={"m1": ["Auto"] * 10 + ["9001"] * 60}, kasir="50.000,00")
    w.on_dialog_open(111, "m1")
    _run(w, steps=5)
    w.on_dialog_close(111)  # tutup tambah-item: pending sesaat
    assert w.pending is not None
    w.read_kasir = lambda m: "70.000,00"  # kasir tambah item -> total baru
    w.on_dialog_open(222, "m1")  # buka ulang: pending lama dibuang
    assert w.pending is None
    assert w.sessions[222]["snap"].get("kasir_raw") == "70.000,00"
    _run(w, steps=5)
    w.on_dialog_close(222)
    _run(w)
    rows = list_since(w.db)
    assert len(rows) == 1 and rows[0]["total"] == 70000


def test_split_kembalian_dinormalisasi():
    """Split + tunai kembalian: tunai=total-debit, nontunai=debit."""
    w = _watcher(snap={"total_raw": "", "tunai_raw": "50.000,00",
                       "debit_raw": "30.000,00", "bank_raw": "BCA"},
                 nos={"m1": ["9001"]}, kasir="50.000,00")
    w.on_dialog_open(111, "m1")
    _run(w, steps=5)  # tick isi bank/debit/tunai dialog (tipe dari dialog)
    w.on_dialog_close(111)
    _run(w)
    rows = list_since(w.db)
    assert len(rows) == 1 and rows[0]["kategori"] == "Split"
    assert rows[0]["total"] == 50000 and rows[0]["tunai"] == 20000
    assert rows[0]["nontunai"] == 30000 and rows[0]["bank"] == "BCA"


def test_stamp_dari_pos_saat_nomor_muncul():
    """Transisi nomor + tanggal POS valid -> created_at verbatim tanggal POS."""
    w = _watcher(nos={"m1": ["Auto", "9001"]}, kasir="150.000,00",
                 tanggal="10/3/2026 5:11 PM")
    w.on_dialog_open(111, "m1")
    _run(w, steps=5)
    w.on_dialog_close(111)
    _run(w)
    rows = list_since(w.db)
    assert len(rows) == 1 and rows[0]["created_at"] == "2026-03-10 17:11:00"


def test_stamp_fallback_ditandai(caplog):
    """Tanggal POS gagal -> tersimpan + log stamp=fallback."""
    import re
    w = _watcher(nos={"m1": ["Auto", "9001"]}, kasir="150.000,00", tanggal="")
    w.on_dialog_open(111, "m1")
    _run(w, steps=5)
    w.on_dialog_close(111)
    with caplog.at_level(logging.INFO, logger="cndesktop"):
        _run(w)
    rows = list_since(w.db)
    assert len(rows) == 1 and "stamp=fallback" in caplog.text
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", rows[0]["created_at"])


def test_tanpa_transisi_tanpa_baca_tanggal():
    """Tanpa transisi nomor -> reader tanggal 0 call (steady-state nol biaya)."""
    calls = []
    w = _watcher(nos={"m1": ["Auto"] * 50}, kasir="150.000,00")
    w.read_tanggal = lambda m: calls.append(m) or ""
    w.on_dialog_open(111, "m1")
    _run(w, steps=20)
    w.on_dialog_close(111)
    _run(w, steps=10)
    assert calls == [] and list_since(w.db) == []

def test_paused_no_insert_diabaikan():
    """paused_no_insert: tick saat mati tak hasilkan INSERT baru."""
    w = _watcher(nos={"m1": ["9001"]})
    w.set_enabled(False)
    assert w.is_enabled() is False
    w.on_dialog_open(111, "m1")
    _run(w, steps=10)
    w.on_dialog_close(111)
    _run(w, steps=10)
    assert list_since(w.db) == []


def test_deactivate_drain_selesaikan_sisa():
    """deactivate_drain: sesi kebaca sebelum mati tetap tersimpan."""
    w = _watcher(nos={"m1": ["Auto", "9001"]})
    w.on_dialog_open(111, "m1")
    _run(w, steps=5)
    w.on_dialog_close(111)
    w.set_enabled(False)  # mati setelah pending terbentuk
    _run(w, steps=10)  # drain via tick paused
    assert len(list_since(w.db)) == 1


def test_activate_fresh_abaikan_terlewat():
    """activate_fresh: sesi/pending saat mati dibuang, tak di-reconcile."""
    w = _watcher(nos={"m1": ["9001"]})
    w.set_enabled(False)
    w.sessions[999] = {"main": "m1", "snap": dict(TUNAI), "last_read": 0.0,
                       "seen": True, "last_full": 0.0, "born": 0.0, "full_done": True}
    w.pending = {"snap": dict(TUNAI), "main": "m1", "t": 0.0}
    w.set_enabled(True)  # fresh: buang terlewat
    assert w.sessions == {} and w.pending is None
    assert list_since(w.db) == []


def test_allowed_paused_test_manual_tetap_jalan():
    """test_allowed_paused: baca manual (diagnosa) tetap bisa saat paused."""
    w = _watcher()
    w.set_enabled(False)
    assert w.read_dialog(12345)["total_raw"] != ""  # Test Baca UIA tak diblokir


def test_paused_poll_tanpa_baca_tanpa_sisa():
    """paused tanpa sisa: poll nomor tidak baca apa pun (log bersih)."""
    calls = []
    w = _watcher()
    w.read_no = lambda m: calls.append(m) or ""
    w.set_enabled(False)
    for i in range(5):
        w._poll_pending(w._tick_time[0] + i * 0.1)
    assert calls == []


def test_enable_drop_cache_nomor(monkeypatch):
    """enable: cache nomor main dibuang agar UIA rescan dari nol."""
    drops = []
    monkeypatch.setattr("src.watcher.drop_no_cache", drops.append)
    w = _watcher()
    w._main = 4242
    w.set_enabled(False)
    w.set_enabled(True)
    assert 4242 in drops


def test_no_empty_streak_heal(monkeypatch):
    """nomor kosong >=3 dtk: cache dibuang untuk paksa rescan."""
    drops = []
    monkeypatch.setattr("src.watcher.drop_no_cache", drops.append)
    w = _watcher(nos={"m1": [""]})
    w.pending = {"snap": dict(TUNAI), "main": "m1", "t": 0.0}
    w._poll_pending(1.0)  # kosong pertama: mulai hitung
    assert drops == []
    w._poll_pending(4.5)  # 3.5 dtk kosong -> heal
    assert drops == ["m1"]
