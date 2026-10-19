"""Watcher dialog Pembayaran: WinEventHook idle + save via pending. Read-only.

Idle 99%: SetWinEventHook (CREATE/SHOW/HIDE/DESTROY), ~0% CPU.
Aktif: baca cepat total+tunai 250ms + full 1s saat dialog terbuka;
tutup + total>0 -> pending, simpan
saat nomor transaksi muncul (poll global 30ms cache-UIA thread sendiri, tanpa batas waktu).
Tidak pernah klik/fokus/steal-foreground. Exception → log + silent.
"""
import ctypes
import logging
import threading
import time
from ctypes import wintypes
from datetime import datetime as _dt

from src.classify import classify
from src.config import (BURST_EVERY, ENUM_EVERY, FAST_GRACE, FULL_EVERY,
                        NO_EVERY, NO_HEAL_EVERY, READ_EVERY)
from src.db import init_db, insert_tx
from src.parse import parse_no_transaksi, parse_nominal, parse_tanggal_pos
from src.pos_reader import (
    KETOKO_PROCESS_NAME,
    KETOKO_WINDOW_TITLE,
    drop_dialog_cache,
    drop_no_cache,
    get_window_process_name,
    lifetime_init,
    read_dialog,
    read_dialog_fast,
    read_ketoko_value,
    read_no_transaksi,
    read_tanggal_pos,
)

log = logging.getLogger("cndesktop")

EV_CREATE, EV_DESTROY, EV_SHOW, EV_HIDE = 0x8000, 0x8001, 0x8002, 0x8003
WINEVENT_OUTOFCONTEXT, WINEVENT_SKIPOWNPROCESS = 0, 2


def _title(hwnd: int) -> str:
    try:
        buf = ctypes.create_unicode_buffer(256)
        ctypes.windll.user32.GetWindowTextW(hwnd, buf, 256)
        return buf.value
    except Exception:
        return ""


def _enum_ketoko():
    """[(hwnd, title)] top-level visible milik KetokoD.exe. Stdlib saja."""
    out = []
    cb = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

    @cb
    def _cb(hwnd, _):
        try:
            if ctypes.windll.user32.IsWindowVisible(hwnd) \
                    and get_window_process_name(hwnd).lower() == KETOKO_PROCESS_NAME.lower():
                out.append((hwnd, _title(hwnd)))
        except Exception:
            pass
        return True

    try:
        ctypes.windll.user32.EnumWindows(_cb, 0)
    except Exception:
        pass
    return out


def _merge_snap(snap: dict, fresh: dict) -> bool:
    """Merge hanya field non-empty (dialog sekarat baca kosong -> jangan timpa).

    Return True bila ada satu field yang tergabung (snapshot pernah terbaca).
    """
    merged = False
    for k, v in (fresh or {}).items():
        if v:
            snap[k] = v
            merged = True
    return merged


class Watcher:
    """State machine per-hwnd + glue Win32. Reader/enum/clock injectable untuk test."""

    def __init__(self, db_path=None, read_dialog_fn=None, read_no_fn=None,
                   enum_fn=None, clock=None, read_dialog_fast_fn=None,
                   read_kasir_fn=None, read_tanggal_fn=None):
        self.db = init_db(db_path)
        self.read_dialog = read_dialog_fn or read_dialog
        # ponytail: test inject read_dialog_fn saja -> fast pakai fake yang sama
        # (hindari UIA asli ke hwnd fake); prod: fast = read_dialog_fast asli.
        self.read_dialog_fast = read_dialog_fast_fn or read_dialog_fn or read_dialog_fast
        self.read_kasir = read_kasir_fn or read_ketoko_value
        self.read_tanggal = read_tanggal_fn or read_tanggal_pos
        self.read_no = read_no_fn or read_no_transaksi
        self.enum = enum_fn or _enum_ketoko
        self.clock = clock or time.monotonic
        self.sessions = {}  # hwnd -> {main, snap, last_read} (hidup selama dialog terbuka)
        self.pending = None  # {"snap": dict, "main": hwnd, "t": float} slot tunggal
        self._lock = threading.Lock()  # ponytail: poll nomor thread sendiri vs worker sesi
        self._last_seen = ""  # dokumen terakhir terlihat (transisi global)
        self._last_no_text = ""  # teks nomor mentah terakhir (log transisi)
        self._last_poll = 0.0
        self._last_warn_no = 0.0  # ponytail: throttle warning lambat (log kasir ramping)
        self._last_warn_dlg = 0.0
        self._no_empty_since = None  # ponytail: awal streak baca-no kosong (heal cache)
        self._main = 0
        self._last_enum = 0.0
        self._run = False
        from src.db import get_watcher_enabled
        try:
            self._paused = not get_watcher_enabled(self.db)
        except Exception:
            self._paused = False  # ponytail: DB rusak = default aktif

    # ---- kontrol aktif/nonaktif (tanpa unhook) ----
    def is_enabled(self) -> bool:
        return not self._paused

    def set_enabled(self, enabled: bool) -> None:
        """Persist + terapkan. Activate = fresh (buang sesi/pending terlewat);
        deactivate = biarkan sesi/pending didrain tick berikutnya."""
        from src.db import set_watcher_enabled
        enabled = bool(enabled)
        with self._lock:
            if enabled:
                # ponytail: fresh, yang terlewat selama mati diabaikan
                self.sessions.clear()
                self.pending = None
            self._paused = not enabled
        if enabled and self._main:
            try:
                drop_no_cache(self._main)  # ponytail: pegangan UIA bisa basi antar-shift
            except Exception:
                pass
        try:
            set_watcher_enabled(self.db, enabled)
        except Exception as e:
            log.debug("persist watcher_enabled gagal: %r", e)

    def db_busy(self) -> bool:
        """True jika ada sesi aktif atau pending (tulis DB mungkin jalan)."""
        try:
            with self._lock:
                return bool(self.sessions) or self.pending is not None
        except Exception:
            return False

    # ---- event murni (dipakai hook maupun test) ----
    def on_dialog_open(self, hwnd, main_hwnd):
        """Return True jika sesi baru dibuat."""
        if self._paused:
            return False  # ponytail: mati = sesi baru diabaikan di semua jalur
        if hwnd not in self.sessions:
            with self._lock:
                self.pending = None  # sesi baru -> pending lama tak bernomor pasti basi, buang
                now = self.clock()
                self.sessions[hwnd] = {"main": main_hwnd, "snap": {}, "last_read": 0.0,
                                       "seen": False, "last_full": now, "born": now,
                                       "full_done": False}
            # ponytail: snapshot total kasir sekali saat buka (sumber utama);
            # gagal -> retry tiap tick sampai tutup, bukan fatal di sini.
            try:
                kraw = self.read_kasir(main_hwnd) if main_hwnd else ""
            except Exception:
                kraw = ""
            if kraw:
                with self._lock:
                    cur = self.sessions.get(hwnd)
                    if cur is not None:
                        cur["snap"]["kasir_raw"] = kraw
            return True
        return False

    def on_dialog_close(self, hwnd):
        with self._lock:
            s = self.sessions.get(hwnd)
            if not s:
                return
            # Tutup: pakai snap memori (fast tiap READ_EVERY, full bila perlu).
            # Fallback 1x FAST read bila snap kosong (dialog mati -> gagal ms-an,
            # bukan full scan 3 dtk yang sia-sia + blokir hook thread).
            self.sessions.pop(hwnd, None)
            try:
                drop_dialog_cache(hwnd)
            except Exception:
                pass
            snap = dict(s["snap"])
            main = s["main"]
            seen = s.get("seen", False)
        # ponytail: hierarki total kasir -> darurat dialog (tutup = retry terakhir
        # kasir masih hidup; dialog sekarat hanya 1x fast, bukan full scan).
        total = parse_nominal(snap.get("kasir_raw") or "") \
            or parse_nominal(snap.get("total_raw") or "")
        if not total:
            try:
                k = self.read_kasir(main) if main else ""
                if k:
                    snap["kasir_raw"] = k
            except Exception:
                pass
            try:
                if _merge_snap(snap, self.read_dialog_fast(hwnd)):
                    seen = True
            except Exception:
                pass
            total = parse_nominal(snap.get("kasir_raw") or "") \
                or parse_nominal(snap.get("total_raw") or "")
        if not total:
            ada = ",".join(k[:-4] for k, v in snap.items() if v) or "-"
            if seen:
                log.info("tutup hwnd=%s batal (total kosong, ada=%s)", hwnd, ada)
            else:
                log.warning("tutup hwnd=%s gagal-baca (tak pernah terbaca)", hwnd)
            return
        with self._lock:
            self.pending = {"snap": snap, "main": main, "t": self.clock()}
        src = "kasir" if parse_nominal(snap.get("kasir_raw") or "") else "dialog"
        log.info("tutup hwnd=%s -> pending (total=%s sumber=%s)", hwnd, total, src)

    # ---- kerja periodik ----
    def _save(self, hwnd, s, doc_id, counter, stamp=None, origin="pos"):
        """Klasifikasi + INSERT dari snap pending + nomor transisi.

        Total = kasir beku, fallback dialog darurat; dialog hanya tipe
        (tunai/debit/bank). Ambigu -> Tunai; needs_review hanya tanpa total.
        stamp = created_at eksplisit (tanggal POS) atau jam-komputer-fallback.
        """
        snap = s["snap"]
        total = parse_nominal(snap.get("kasir_raw") or "") \
            or parse_nominal((snap.get("total_raw") or ""))
        tunai = parse_nominal((snap.get("tunai_raw") or ""))
        debit = parse_nominal((snap.get("debit_raw") or ""))
        bank = (snap.get("bank_raw") or "").strip()
        kat = classify(total, tunai, debit, bank)
        if kat == "needs_review" or not total:
            log.warning("needs_review: data tak lengkap hwnd=%s kat=%s", hwnd, kat)
        else:
            if kat == "Tunai":
                t, n = total, 0
            elif kat == "Nontunai":
                t, n = 0, total
            else:  # Split longgar: tunai dinormalisasi = total-debit (kembalian aman)
                t, n = total - (debit or 0), debit or 0
            rowid = insert_tx(self.db, doc_id, total, t, n, bank, kat, no_urut=counter,
                              created_at=stamp)
            if rowid is None:
                log.info("duplikat no=%s (abaikan)", doc_id)
            else:
                src = "kasir" if parse_nominal(snap.get("kasir_raw") or "") else "dialog"
                log.info("saved id=%s no=%s urut=%s kat=%s sumber=%s stamp=%s",
                         rowid, doc_id, counter, kat, src, origin)
        with self._lock:
            self.sessions.pop(hwnd, None)

    def _tick_sessions(self, now):
        """Refresh snap tanpa menahan lock saat UIA blocking.

        Fast-first: tick awal hanya fast (total+tunai murah); full scan pertama
        hanya bila fast sudah dapat total non-Tunai ATAU grace berlalu, lalu tiap
        FULL_EVERY selama bukan Tunai (tanpa bank+debit = Tunai, tak butuh full).
        """
        for hwnd, s in list(self.sessions.items()):
            try:
                due = now - s.get("last_read", 0.0) >= READ_EVERY
            except Exception:
                continue
            if not due:
                continue
            with self._lock:
                cur = self.sessions.get(hwnd)
                if cur is None or now - cur.get("last_read", 0.0) < READ_EVERY:
                    continue
                cur["last_read"] = now
                main = cur.get("main", 0)
                try:
                    kasir_need = not parse_nominal(cur["snap"].get("kasir_raw") or "")
                except Exception:
                    kasir_need = True
                try:  # ponytail: Tunai lengkap -> full scan 3 dtk tak ada guna
                    tot = parse_nominal(cur["snap"].get("total_raw") or "")
                    tun = parse_nominal(cur["snap"].get("tunai_raw") or "")
                    tunai_ok = bool(tot) and tun >= tot
                except Exception:
                    tunai_ok = False
                if not cur.get("full_done"):
                    full = (bool(tot) and not tunai_ok) \
                        or (not tot and now - cur.get("born", now) >= FAST_GRACE)
                    if full:
                        cur["full_done"] = True
                        cur["last_full"] = now
                else:
                    full = not tunai_ok and now - cur.get("last_full", 0.0) >= FULL_EVERY
                    if full:
                        cur["last_full"] = now
            t0 = self.clock()
            try:
                fresh = self.read_dialog(hwnd) if full else self.read_dialog_fast(hwnd)
            except Exception as e:
                log.debug("read gagal hwnd=%s: %r", hwnd, e)
                continue
            # ponytail: retry kasir tiap tick sampai tutup (sumber utama total);
            # main hidup + cache murah, dialog sekarat tak dipakai untuk total.
            kraw = ""
            if kasir_need and main:
                try:
                    kraw = self.read_kasir(main)
                except Exception as e:
                    log.debug("read kasir gagal hwnd=%s: %r", hwnd, e)
            dt = self.clock() - t0
            if dt > 1.0:
                if now - self._last_warn_dlg >= 60.0:
                    self._last_warn_dlg = now
                    log.warning("baca dialog lambat hwnd=%s %.1fs (%s)", hwnd, dt,
                                "full" if full else "fast")
                else:
                    log.debug("baca dialog lambat hwnd=%s %.1fs (%s)", hwnd, dt,
                              "full" if full else "fast")
            try:
                with self._lock:
                    cur = self.sessions.get(hwnd)
                    if cur is None:
                        continue
                    if kraw:
                        cur["snap"]["kasir_raw"] = kraw
                    if _merge_snap(cur["snap"], fresh):
                        cur["seen"] = True
            except Exception as e:
                log.debug("merge gagal hwnd=%s: %r", hwnd, e)

    def _poll_pending(self, now):
        """Poll global nomor NO_EVERY; utamakan sesi-aktif lalu pending. Tanpa batas waktu."""
        if self._paused and self.pending is None and not self.sessions:
            return  # ponytail: mati tanpa sisa = tanpa baca nomor & tanpa log
        if now - self._last_poll < NO_EVERY:
            return
        self._last_poll = now
        with self._lock:
            main = self.pending["main"] if self.pending else self._main
        if not main:
            return
        try:
            t0 = self.clock()
            no = self.read_no(main)
            dt_no = self.clock() - t0
            if dt_no > 0.2:
                if now - self._last_warn_no >= 60.0:
                    self._last_warn_no = now
                    log.warning("read_no lambat %.2fs", dt_no)
                else:
                    log.debug("read_no lambat %.2fs", dt_no)
            elif dt_no > 0.05:  # ponytail: bukti bila cache tak mempan
                log.debug("read_no lambat %.2fs", dt_no)
        except Exception:
            return
        if no:
            self._no_empty_since = None
        elif self._no_empty_since is None:
            self._no_empty_since = now
        elif now - self._no_empty_since >= NO_HEAL_EVERY:
            try:
                drop_no_cache(main)  # ponytail: kosong lama = cache basi, paksa rescan
            except Exception:
                pass
            self._no_empty_since = now
        with self._lock:
            if no != self._last_no_text:  # ponytail: peta timing nomor (satu-satunya log transisi)
                log.info("no_transaksi %r -> %r", self._last_no_text, no)
                self._last_no_text = no
        doc_id, counter = parse_no_transaksi(no)
        if not doc_id:
            return
        with self._lock:
            if doc_id == self._last_seen:
                return
            self._last_seen = doc_id
            if self.sessions:
                # Nomor datang sebelum event tutup (+14ms ala 001643):
                # pakai snap sesi terbaru, buang pending basi, konsumsi sesi
                # agar close susulan tak bikin pending duplikat.
                hwnd_best = max(self.sessions, key=lambda h: self.sessions[h].get("last_read", 0.0))
                snap = dict(self.sessions[hwnd_best]["snap"])
                snap_main = self.sessions[hwnd_best].get("main", 0)
                self.pending = None
                self.sessions.pop(hwnd_best, None)
                try:
                    drop_dialog_cache(hwnd_best)
                except Exception:
                    pass
                src = "sesi-aktif"
                age = 0.0
            elif self.pending:
                snap = self.pending["snap"]
                snap_main = self.pending.get("main", 0)
                age = now - self.pending["t"]
                self.pending = None  # konsumsi sekali pakai (sukses/gagal sama)
                src = "pending"
            else:
                return  # hanya catat (Batal -> tak ada transisi -> tak ada save)
        # ponytail: nomor datang sebelum tick sempat isi kasir (lag) ->
        # kesempatan terakhir 1x baca kasir (main hidup, cache murah).
        try:
            if not (parse_nominal(snap.get("kasir_raw") or "")
                    or parse_nominal(snap.get("total_raw") or "")) and snap_main:
                k = self.read_kasir(snap_main)
                if k:
                    snap["kasir_raw"] = k
        except Exception:
            pass
        if src == "sesi-aktif":
            log.info("simpan via transisi-nomor no=%s (sesi-aktif) baca_no=%.2fs", doc_id, dt_no)
        else:
            log.info("simpan via transisi-nomor no=%s umur_pending=%.1fs baca_no=%.2fs",
                     doc_id, age, dt_no)
        # ponytail: stamp POS dibaca sekali per save (bukan per poll) dari main
        # yang sama dengan sumber nomor; gagal -> jam komputer apa adanya +
        # flag fallback, tanpa asumsi zona.
        try:
            traw = self.read_tanggal(snap_main) if snap_main else ""
        except Exception:
            traw = ""
        stamp = parse_tanggal_pos(traw)
        origin = "pos"
        if stamp is None:
            stamp = _dt.now().strftime("%Y-%m-%d %H:%M:%S")
            origin = "fallback"
        try:
            self._save("pending", {"snap": snap}, doc_id, counter, stamp, origin)
        except Exception as e:
            log.debug("save pending gagal: %r", e)

    def tick(self):
        """Satu iterasi worker (100ms real). Tidak pernah raise. Dipakai test single-thread."""
        try:
            now = self.clock()
            if self._paused:
                # ponytail: paused = drain sisa (sesi/pending lama) tapi
                # tanpa reconcile enum agar dialog baru diabaikan
                self._tick_sessions(now)
                self._poll_pending(now)
                return
            self._tick_sessions(now)
            self._poll_pending(now)
            if now - self._last_enum >= ENUM_EVERY:
                self._last_enum = now
                self._reconcile()
        except Exception as e:
            log.debug("tick gagal: %r", e)

    def _reconcile(self):
        try:
            wins = self.enum()
        except Exception:
            return
        main = next((h for h, t in wins if KETOKO_WINDOW_TITLE.lower() in t.lower()), 0)
        if main != self._main:  # ponytail: main berganti (restart) -> cache nomor basi
            if self._main:
                try:
                    drop_no_cache(self._main)
                except Exception:
                    pass
            self._main = main  # ponytail: cache untuk poll global tanpa sesi
        seen = set()
        for hwnd, title in wins:
            if title == "Pembayaran":
                seen.add(hwnd)
                if self._paused:
                    continue  # ponytail: mati = enum tak buka sesi baru
                if self.on_dialog_open(hwnd, main):
                    log.info("dialog terbuka (fallback enum) hwnd=%s", hwnd)
        with self._lock:
            hwnds = list(self.sessions)
        for hwnd in hwnds:
            if hwnd not in seen and not self._alive(hwnd):
                self.on_dialog_close(hwnd)

    @staticmethod
    def _alive(hwnd):
        try:
            return bool(ctypes.windll.user32.IsWindow(hwnd))
        except Exception:
            return True

    # ---- glue Win32 ----
    def _event(self, _hook, event, hwnd, _obj, _child, _tid, _time):
        try:
            if event in (EV_DESTROY, EV_HIDE) and _obj != 0:
                return  # abaikan caret/dropdown/tooltip WPF, hanya OBJID_WINDOW
            if self._paused and hwnd not in self.sessions:
                return  # ponytail: mati = dialog baru diabaikan, sisa didrain tick
            proc_ok = get_window_process_name(hwnd).lower() == KETOKO_PROCESS_NAME.lower()
            if not proc_ok:
                return
            title = _title(hwnd)
            if event in (EV_CREATE, EV_SHOW) and title == "Pembayaran":
                main = next((h for h, t in self.enum()
                             if KETOKO_WINDOW_TITLE.lower() in t.lower()), 0)
                if self.on_dialog_open(hwnd, main):
                    log.info("dialog terbuka (hook) hwnd=%s", hwnd)
            elif event in (EV_DESTROY, EV_HIDE) and hwnd in self.sessions:
                log.info("dialog tutup (hook) hwnd=%s", hwnd)
                self.on_dialog_close(hwnd)
        except (KeyboardInterrupt, SystemExit):
            return  # ponytail: tutup-console paksa = diam, bukan spam ctypes
        except Exception as e:
            log.debug("hook event gagal: %r", e)

    def run(self):
        """Blokir: install hook + pump pesan + worker 100ms. Stop via stop()."""
        proto = ctypes.WINFUNCTYPE(None, wintypes.HANDLE, wintypes.DWORD, wintypes.HWND,
                                   wintypes.LONG, wintypes.LONG, wintypes.DWORD, wintypes.DWORD)
        self._proc = proto(self._event)  # ponytail: simpan ref agar tidak di-GC
        self._tid = ctypes.windll.kernel32.GetCurrentThreadId()
        hook = ctypes.windll.user32.SetWinEventHook(
            EV_CREATE, EV_HIDE, 0, self._proc, 0, 0,
            WINEVENT_OUTOFCONTEXT | WINEVENT_SKIPOWNPROCESS)
        if not hook:
            log.error("SetWinEventHook gagal (NULL): hanya fallback enum 5 dtk aktif")
        self._run = True
        threading.Thread(target=self._worker, daemon=True).start()
        threading.Thread(target=self._worker_no, daemon=True).start()
        try:
            msg = wintypes.MSG()
            while self._run and ctypes.windll.user32.GetMessageW(ctypes.byref(msg), 0, 0, 0):
                ctypes.windll.user32.TranslateMessage(ctypes.byref(msg))
                ctypes.windll.user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            if hook:
                ctypes.windll.user32.UnhookWinEvent(hook)

    def _worker(self):
        # ponytail: tahan COM init seumur thread agar handle cache valid antar-sampel
        with lifetime_init():
            while self._run:
                try:
                    now = self.clock()
                    self._tick_sessions(now)
                    if now - self._last_enum >= ENUM_EVERY:
                        self._last_enum = now
                        self._reconcile()
                except Exception as e:
                    log.debug("worker sesi gagal: %r", e)
                time.sleep(BURST_EVERY)

    def _worker_no(self):
        # ponytail: tahan COM init seumur thread agar handle cache valid antar-sampel
        with lifetime_init():
            while self._run:
                try:
                    self._poll_pending(self.clock())
                except Exception as e:
                    log.debug("worker nomor gagal: %r", e)
                time.sleep(NO_EVERY)

    def stop(self):
        self._run = False
        try:
            ctypes.windll.user32.PostThreadMessageW(self._tid, 0x0012, 0, 0)  # WM_QUIT
        except Exception:
            pass
