"""
sync_app.py — Aplicativo de sincronização para Windows com ícone na bandeja do sistema.

Semelhante ao OneDrive/Google Drive:
  - Ícone colorido na bandeja (verde=sincronizado, azul=sincronizando, vermelho=erro)
  - Menu de botão direito: abrir pasta, pausar, configurações, sair
  - Configuração persistente em ~/.gdrive/config.json
  - Início automático com o Windows via registro
  - Wizard de primeiro uso para selecionar pasta e URL da API
"""

import os
import sys
import json
import math
import time
import sqlite3
import hashlib
import traceback
import queue
import logging
import threading
import webbrowser
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Dict, Optional, Tuple

_APP_DIR = Path.home() / ".gdrive"
_BOOTSTRAP_CRASH_PATH = _APP_DIR / "crash.log"


def _write_bootstrap_crash(stage: str, exc: Exception):
    try:
        _APP_DIR.mkdir(parents=True, exist_ok=True)
        with open(_BOOTSTRAP_CRASH_PATH, "a", encoding="utf-8") as f:
            f.write("\n" + "=" * 80 + "\n")
            f.write(f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
            f.write(f"Bootstrap failure at: {stage}\n")
            f.write(f"Python: {sys.version}\n")
            f.write(f"Executable: {sys.executable}\n")
            f.write(f"Frozen: {getattr(sys, 'frozen', False)}\n")
            f.write("Traceback:\n")
            f.write("".join(traceback.format_exception(type(exc), exc, exc.__traceback__)))
    except Exception:
        pass


try:
    import requests
    from watchdog.observers import Observer
    from watchdog.events import FileSystemEventHandler
    import pystray
    from PIL import Image, ImageDraw
    from opentelemetry import trace as otel_trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.instrumentation.requests import RequestsInstrumentor
except Exception as e:
    _write_bootstrap_crash("third-party imports", e)
    raise

if sys.platform == "win32":
    import winreg
    import ctypes

# ── OpenTelemetry ──────────────────────────────────────────────────────────────

def _init_tracer() -> otel_trace.Tracer:
    endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4318")
    provider = TracerProvider(resource=Resource.create({
        "service.name": "gdrive-sync-app",
        "service.version": "0.1.0",
    }))
    provider.add_span_processor(
        BatchSpanProcessor(OTLPSpanExporter(endpoint=f"{endpoint}/v1/traces"))
    )
    otel_trace.set_tracer_provider(provider)
    RequestsInstrumentor().instrument()
    return otel_trace.get_tracer("gdrive-sync-app")

_tracer = _init_tracer()

# ── Constantes ─────────────────────────────────────────────────────────────────

APP_NAME    = "GDrive Sync"
CONFIG_PATH = _APP_DIR / "config.json"
LOG_PATH    = _APP_DIR / "sync.log"
CRASH_LOG_PATH = _APP_DIR / "crash.log"
HASH_DB_PATH = _APP_DIR / "sync_state.db"

DEFAULT_CONFIG = {
    "api_url":             "http://localhost:8000",
    "watch_dir":           str(Path.home() / "DriveSync"),
    "chunk_size_mb":       5,
    "poll_interval":       30,
    "start_with_windows":  True,
    "paused":              False,
}


class SyncStatus(Enum):
    IDLE    = "Iniciando"
    SYNCING = "Sincronizando..."
    SYNCED  = "Sincronizado"
    ERROR   = "Erro"
    PAUSED  = "Pausado"
    OFFLINE = "Sem conexão"


def _write_crash_log(exc_type, exc_value, exc_tb):
    try:
        CRASH_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(CRASH_LOG_PATH, "a", encoding="utf-8") as f:
            f.write("\n" + "=" * 80 + "\n")
            f.write(f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
            f.write("Unhandled exception:\n")
            traceback.print_exception(exc_type, exc_value, exc_tb, file=f)
    except Exception:
        # Evita loop de falha no próprio logger de crash.
        pass


def _install_crash_handlers():
    def _main_hook(exc_type, exc_value, exc_tb):
        _write_crash_log(exc_type, exc_value, exc_tb)
        try:
            logging.getLogger("crash").critical(
                "Unhandled exception",
                exc_info=(exc_type, exc_value, exc_tb),
            )
        except Exception:
            pass

    def _thread_hook(args):
        _main_hook(args.exc_type, args.exc_value, args.exc_traceback)

    sys.excepthook = _main_hook
    if hasattr(threading, "excepthook"):
        threading.excepthook = _thread_hook


class HashStore:
    def __init__(self, db_path: Path):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS file_hashes (
                path_key TEXT PRIMARY KEY,
                sha256 TEXT NOT NULL,
                size_bytes INTEGER NOT NULL,
                mtime_ns INTEGER NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        self._conn.commit()

    def get(self, path_key: str) -> Optional[Tuple[str, int, int]]:
        with self._lock:
            cur = self._conn.execute(
                "SELECT sha256, size_bytes, mtime_ns FROM file_hashes WHERE path_key = ?",
                (path_key,),
            )
            row = cur.fetchone()
            return row if row else None

    def upsert(self, path_key: str, sha256: str, size_bytes: int, mtime_ns: int):
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO file_hashes(path_key, sha256, size_bytes, mtime_ns, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(path_key) DO UPDATE SET
                    sha256 = excluded.sha256,
                    size_bytes = excluded.size_bytes,
                    mtime_ns = excluded.mtime_ns,
                    updated_at = excluded.updated_at
                """,
                (path_key, sha256, size_bytes, mtime_ns, datetime.now(timezone.utc).isoformat()),
            )
            self._conn.commit()

    def delete(self, path_key: str):
        with self._lock:
            self._conn.execute("DELETE FROM file_hashes WHERE path_key = ?", (path_key,))
            self._conn.commit()

    def close(self):
        with self._lock:
            self._conn.close()


# ── Estado compartilhado (thread-safe) ────────────────────────────────────────

class AppState:
    def __init__(self):
        self._lock      = threading.Lock()
        self.status     = SyncStatus.IDLE
        self.error_msg  = ""
        self.last_sync: Optional[datetime] = None
        self.files_sent = 0
        self.config     = _load_config()
        self._cbs: list = []

    def set_status(self, status: SyncStatus, msg: str = ""):
        with self._lock:
            self.status    = status
            self.error_msg = msg if status == SyncStatus.ERROR else ""
            if status == SyncStatus.SYNCED:
                self.last_sync = datetime.now()
        for cb in self._cbs:
            try:
                cb(status)
            except Exception:
                pass

    def add_callback(self, cb):
        self._cbs.append(cb)


# ── Config ─────────────────────────────────────────────────────────────────────

def _load_config() -> dict:
    if CONFIG_PATH.exists():
        try:
            with open(CONFIG_PATH, encoding="utf-8") as f:
                return {**DEFAULT_CONFIG, **json.load(f)}
        except Exception:
            pass
    return DEFAULT_CONFIG.copy()


def _save_config(cfg: dict):
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)


# ── Startup do Windows ─────────────────────────────────────────────────────────

def _set_startup(enable: bool):
    if sys.platform != "win32":
        return
    key = r"Software\Microsoft\Windows\CurrentVersion\Run"
    exe = f'"{sys.executable}"' if getattr(sys, "frozen", False) else f'"{sys.executable}" "{Path(__file__).resolve()}"'
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key, 0, winreg.KEY_SET_VALUE) as k:
            if enable:
                winreg.SetValueEx(k, APP_NAME, 0, winreg.REG_SZ, exe)
            else:
                try:
                    winreg.DeleteValue(k, APP_NAME)
                except FileNotFoundError:
                    pass
    except Exception as e:
        logging.getLogger("app").warning(f"Registro de startup: {e}")


# ── Ícone gerado dinamicamente ─────────────────────────────────────────────────

_COLORS = {
    SyncStatus.IDLE:    (158, 158, 158),
    SyncStatus.SYNCING: (33,  150, 243),
    SyncStatus.SYNCED:  (76,  175, 80),
    SyncStatus.ERROR:   (244, 67,  54),
    SyncStatus.PAUSED:  (255, 152, 0),
    SyncStatus.OFFLINE: (120, 120, 120),
}


def _make_icon(status: SyncStatus, size: int = 64) -> Image.Image:
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d   = ImageDraw.Draw(img)
    r, g, b = _COLORS[status]
    fill  = (r, g, b, 255)
    white = (255, 255, 255, 255)
    m = 4

    d.ellipse([m, m, size - m, size - m], fill=fill)

    if status == SyncStatus.SYNCED:
        d.line([(18, 34), (28, 44)], fill=white, width=5)
        d.line([(28, 44), (46, 22)], fill=white, width=5)
    elif status == SyncStatus.SYNCING:
        d.arc([14, 14, 50, 50], start=30, end=300, fill=white, width=5)
        d.polygon([(46, 18), (52, 28), (40, 26)], fill=white)
    elif status == SyncStatus.ERROR:
        d.line([(20, 20), (44, 44)], fill=white, width=5)
        d.line([(44, 20), (20, 44)], fill=white, width=5)
    elif status == SyncStatus.PAUSED:
        d.rectangle([19, 18, 27, 46], fill=white)
        d.rectangle([37, 18, 45, 46], fill=white)
    elif status == SyncStatus.OFFLINE:
        d.line([(16, 48), (48, 16)], fill=white, width=5)

    return img


# ── Motor de sincronização ─────────────────────────────────────────────────────

def _guess_mime(path: Path) -> str:
    return {
        ".pdf":  "application/pdf",
        ".png":  "image/png",
        ".jpg":  "image/jpeg",
        ".jpeg": "image/jpeg",
        ".gif":  "image/gif",
        ".svg":  "image/svg+xml",
        ".txt":  "text/plain",
        ".md":   "text/markdown",
        ".zip":  "application/zip",
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".mp4":  "video/mp4",
        ".mp3":  "audio/mpeg",
    }.get(path.suffix.lower(), "application/octet-stream")


class SyncEngine:
    def __init__(self, state: AppState):
        self.state  = state
        self.log    = logging.getLogger("sync")
        self._lock  = threading.Lock()
        self._obs:  Optional[Observer] = None
        self._thread: Optional[threading.Thread] = None
        self._running   = False
        self._folder_cache: Dict[str, Optional[int]] = {}
        self._last_sync = datetime.now(timezone.utc)
        self._hash_store = HashStore(HASH_DB_PATH)

    # ── Propriedades de conveniência ──────────────────────────────────────────

    @property
    def _cfg(self): return self.state.config

    @property
    def _api(self): return self._cfg["api_url"]

    @property
    def _dir(self): return self._cfg["watch_dir"]

    @property
    def _watch_path(self) -> Path:
        # resolve() normaliza separadores (/ vs \) e links simbólicos
        return Path(self._dir).resolve()

    def _path_key(self, path: Path) -> str:
        # normcase evita diferença de maiúsculas/minúsculas no Windows
        return os.path.normcase(str(path.resolve()))

    @property
    def _chunk(self): return self._cfg["chunk_size_mb"] * 1024 * 1024

    # ── Ciclo de vida ─────────────────────────────────────────────────────────

    def start(self):
        with self._lock:
            if self._running:
                return
            self._running = True
            self._folder_cache.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name="sync")
        self._thread.start()

    def stop(self):
        with self._lock:
            self._running = False
        if self._obs:
            self._obs.stop()

    def restart(self):
        self.stop()
        time.sleep(0.5)
        self.start()

    def forget_local_file(self, path: Path):
        self._hash_store.delete(self._path_key(path))

    def _compute_sha256(self, path: Path) -> str:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            while True:
                chunk = f.read(1024 * 1024)
                if not chunk:
                    break
                h.update(chunk)
        return h.hexdigest()

    def _remember_local_hash(self, path: Path):
        st = path.stat()
        if st.st_size == 0:
            return
        path_key = self._path_key(path)
        sha256 = self._compute_sha256(path)
        self._hash_store.upsert(path_key, sha256, st.st_size, st.st_mtime_ns)

    # ── Loop principal ────────────────────────────────────────────────────────

    def _run(self):
        try:
            self._wait_for_api()
            watch = self._watch_path
            watch.mkdir(parents=True, exist_ok=True)
            self._initial_sync(watch)

            handler   = _SyncHandler(self)
            self._obs = Observer()
            self._obs.schedule(handler, str(watch), recursive=True)
            self._obs.start()
            self.state.set_status(SyncStatus.SYNCED)

            interval = self._cfg.get("poll_interval", 30)
            while self._running:
                # Dorme em fatias de 0.1s para reagir ao stop() rapidamente
                for _ in range(interval * 10):
                    if not self._running:
                        break
                    time.sleep(0.1)
                if self._running:
                    self._poll()
        except Exception as e:
            self.log.error(f"Erro no engine: {e}", exc_info=True)
            self.state.set_status(SyncStatus.ERROR, str(e))
        finally:
            if self._obs:
                self._obs.stop()
                self._obs.join()

    def _wait_for_api(self, retries: int = 20, delay: int = 3):
        self.state.set_status(SyncStatus.IDLE)
        for i in range(retries):
            if not self._running:
                return
            try:
                requests.get(f"{self._api}/docs", timeout=2)
                self.log.info("API disponível.")
                return
            except requests.RequestException:
                self.log.info(f"Aguardando API... ({i+1}/{retries})")
                time.sleep(delay)
        self.state.set_status(SyncStatus.OFFLINE)
        raise RuntimeError(f"API '{self._api}' não ficou disponível.")

    # ── Gerenciamento de pastas ───────────────────────────────────────────────

    def get_or_create_folder(self, path: Path) -> Optional[int]:
        watch = self._watch_path
        resolved = path.resolve()

        # Fora da pasta monitorada não deve ser sincronizado
        try:
            rel_parts = resolved.relative_to(watch).parts
        except ValueError:
            if self._path_key(resolved) == self._path_key(watch):
                return None
            self.log.warning(f"Pasta fora do escopo ignorada: {resolved}")
            return None

        if not rel_parts:
            return None

        parent_id: Optional[int] = None
        current = watch

        # Cria a cadeia de diretórios de forma iterativa para evitar recursão profunda
        for part in rel_parts:
            current = current / part
            key = self._path_key(current)
            if key in self._folder_cache:
                parent_id = self._folder_cache[key]
                continue

            r = requests.post(
                f"{self._api}/folders",
                json={"name": part, "parent_folder_id": parent_id},
                timeout=10,
            )
            r.raise_for_status()
            fid = r.json()["id"]
            self._folder_cache[key] = fid
            parent_id = fid
            self.log.info(f"Pasta: {part} (id={fid})")

        return parent_id

    def _iter_local_items(self, watch: Path):
        # os.walk com followlinks=False evita loops de links simbólicos/junctions
        for root, dirnames, filenames in os.walk(watch, topdown=True, followlinks=False):
            root_path = Path(root)
            dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
            for d in dirnames:
                p = root_path / d
                if p.is_symlink():
                    continue
                yield p
            for fname in sorted(filenames):
                yield root_path / fname

    # ── Sync inicial ──────────────────────────────────────────────────────────

    def _initial_sync(self, watch: Path):
        self.state.set_status(SyncStatus.SYNCING)
        self.log.info("Sync inicial...")

        try:
            r = requests.get(f"{self._api}/files", timeout=10)
            r.raise_for_status()
            server = {(f["name"], f.get("parent_folder_id")) for f in r.json()}
        except Exception:
            server = set()
            self.log.warning("Não foi possível obter lista do servidor.")

        for p in self._iter_local_items(watch):
            if not self._running:
                return
            if p.is_dir() and p.resolve() != watch:
                try:
                    self.get_or_create_folder(p)
                except Exception as e:
                    self.log.warning(f"Pasta {p.name}: {e}")

        count = 0
        for p in self._iter_local_items(watch):
            if not self._running:
                return
            if p.is_file() and not p.name.startswith(".") and p.suffix not in (".tmp", ".swp", ".part"):
                pid = self._folder_cache.get(self._path_key(p.parent))
                if (p.name, pid) not in server:
                    try:
                        self.upload(p)
                        count += 1
                    except Exception as e:
                        self.log.warning(f"Sync inicial {p.name}: {e}")
                else:
                    try:
                        self._remember_local_hash(p)
                    except Exception as e:
                        self.log.warning(f"Hash inicial {p.name}: {e}")

        self.log.info(f"Sync inicial: {count} arquivo(s) enviado(s).")

    # ── Upload multipart ──────────────────────────────────────────────────────

    def upload(self, path: Path):
        if not self._running or self._cfg.get("paused"):
            return
        st = path.stat()
        size = st.st_size
        if size == 0:
            self.log.info(f"Ignorando arquivo vazio: {path.name}")
            return

        path_key = self._path_key(path)
        mtime_ns = st.st_mtime_ns
        current_hash = self._compute_sha256(path)
        previous = self._hash_store.get(path_key)
        if previous and previous[0] == current_hash:
            if previous[1] != size or previous[2] != mtime_ns:
                self._hash_store.upsert(path_key, current_hash, size, mtime_ns)
            self.log.info(f"Hash inalterado, upload ignorado: {path.name}")
            return

        with _tracer.start_as_current_span("file.upload") as span:
            span.set_attribute("file.name", path.name)
            span.set_attribute("file.size_bytes", size)
            span.set_attribute("file.mime_type", _guess_mime(path))

            self.state.set_status(SyncStatus.SYNCING)
            parent_id = self.get_or_create_folder(path.parent)

            r = requests.post(
                f"{self._api}/files/init",
                json={
                    "name":             path.name,
                    "size_bytes":       size,
                    "mime_type":        _guess_mime(path),
                    "parent_folder_id": parent_id,
                },
                timeout=15,
            )
            r.raise_for_status()
            data       = r.json()
            fid        = data["file_id"]
            n_chunks   = data["total_chunks"]
            urls       = {c["chunk_index"]: c["upload_url"] for c in data["chunk_urls"]}

            span.set_attribute("upload.file_id", fid)
            span.set_attribute("upload.total_chunks", n_chunks)
            self.log.info(f"Upload: {path.name} ({size/1024:.1f} KB, {n_chunks} chunk(s))")

            with open(path, "rb") as f:
                for i in range(n_chunks):
                    if not self._running:
                        return
                    chunk = f.read(self._chunk)
                    if not chunk:
                        break
                    requests.put(urls[i], data=chunk, timeout=120).raise_for_status()
                    requests.post(f"{self._api}/files/{fid}/chunk/{i}/confirm", timeout=10).raise_for_status()
                    self.log.info(f"  chunk {i+1}/{n_chunks} ✓")

            requests.post(f"{self._api}/files/{fid}/complete", timeout=15).raise_for_status()
            self._hash_store.upsert(path_key, current_hash, size, mtime_ns)
            self.state.files_sent += 1
            self.state.set_status(SyncStatus.SYNCED)
            self.log.info(f"Upload completo: {path.name}")

    # ── Polling de mudanças remotas ───────────────────────────────────────────

    def _poll(self):
        with _tracer.start_as_current_span("sync.poll") as span:
            span.set_attribute("sync.since", self._last_sync.isoformat())
            try:
                r = requests.get(
                    f"{self._api}/files/changes/since",
                    params={"since": self._last_sync.isoformat()},
                    timeout=10,
                )
                r.raise_for_status()
                changes = r.json()
                span.set_attribute("sync.changes_found", len(changes))
                if changes:
                    self.log.info(f"Polling: {len(changes)} mudança(s) remota(s)")
                self._last_sync = datetime.now(timezone.utc)
            except Exception as e:
                span.record_exception(e)
                self.log.warning(f"Polling falhou: {e}")
                self.state.set_status(SyncStatus.OFFLINE)


class _SyncHandler(FileSystemEventHandler):
    def __init__(self, engine: SyncEngine):
        self.e = engine

    def on_created(self, event):
        p = Path(event.src_path)
        if event.is_directory:
            try:
                self.e.get_or_create_folder(p)
            except Exception as ex:
                self.e.log.warning(f"Pasta criada: {ex}")
            return
        time.sleep(0.5)
        self._upload(p)

    def on_modified(self, event):
        if event.is_directory:
            return
        p = Path(event.src_path)
        if p.name.startswith(".") or p.suffix in (".tmp", ".swp", ".part"):
            return
        time.sleep(0.5)
        self._upload(p)

    def on_deleted(self, event):
        if event.is_directory:
            return
        try:
            self.e.forget_local_file(Path(event.src_path))
        except Exception as ex:
            self.e.log.warning(f"Limpeza de hash falhou: {ex}")

    def _upload(self, p: Path):
        try:
            self.e.upload(p)
        except Exception as ex:
            self.e.log.warning(f"Upload {p.name}: {ex}")
            self.e.state.set_status(SyncStatus.ERROR, str(ex))


# ── Aplicativo de bandeja ──────────────────────────────────────────────────────

class TrayApp:
    def __init__(self):
        self.state  = AppState()
        self.engine = SyncEngine(self.state)
        self._icon: Optional[pystray.Icon] = None
        self._gui_q: queue.Queue = queue.Queue()
        self._root  = None  # referência ao tk.Tk, preenchida em run()
        self._alive = True

        self.state.add_callback(self._on_status)

    # ── Callbacks de status ───────────────────────────────────────────────────

    def _on_status(self, status: SyncStatus):
        if self._icon:
            self._icon.icon  = _make_icon(status)
            self._icon.title = self._tooltip()

    def _tooltip(self) -> str:
        s    = self.state.status
        # Pystray on Linux/Xorg expects latin-1 for WM_NAME; keep title ASCII-safe.
        base = f"{APP_NAME} - {s.value}"
        if s == SyncStatus.ERROR and self.state.error_msg:
            base += f": {self.state.error_msg[:60]}"
        elif s == SyncStatus.SYNCED and self.state.last_sync:
            t     = self.state.last_sync.strftime("%H:%M:%S")
            base += f"\nÚltimo sync: {t} ({self.state.files_sent} arq.)"
        elif s == SyncStatus.SYNCED:
            base += f"\n{self.state.files_sent} arquivo(s) sincronizado(s)"
        return base

    # ── Menu dinâmico ─────────────────────────────────────────────────────────

    def _make_menu(self):
        paused = self.state.config.get("paused", False)
        return pystray.Menu(
            pystray.MenuItem(self._tooltip(), None, enabled=False),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                "Pausar sincronização" if not paused else "Retomar sincronização",
                self._toggle_pause,
            ),
            pystray.MenuItem("Abrir pasta sincronizada", self._open_folder),
            pystray.MenuItem("Abrir interface web",      self._open_web),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Configurações...", self._on_settings_click),
            pystray.MenuItem("Ver logs...",      self._on_logs_click),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Sair", self._quit),
        )

    # ── Ações do menu ─────────────────────────────────────────────────────────

    def _toggle_pause(self, icon, item):
        cfg    = self.state.config
        paused = not cfg.get("paused", False)
        cfg["paused"] = paused
        _save_config(cfg)
        if paused:
            self.engine.stop()
            self.state.set_status(SyncStatus.PAUSED)
        else:
            self.engine.start()
        icon.menu = self._make_menu()

    def _open_folder(self, icon=None, item=None):
        folder = self.state.config.get("watch_dir", "")
        if not folder:
            return
        if sys.platform == "win32":
            os.startfile(folder)
        else:
            import subprocess
            subprocess.Popen(["xdg-open", folder])

    def _open_web(self, icon=None, item=None):
        webbrowser.open(self.state.config.get("api_url", "http://localhost:8000"))

    def _on_settings_click(self, icon, item):
        self._gui_q.put("settings")

    def _on_logs_click(self, icon, item):
        self._gui_q.put("logs")

    def _quit(self, icon, item):
        self._alive = False
        self.engine.stop()
        icon.stop()
        # Evita chamar tkinter fora da thread principal
        self._gui_q.put("quit")

    # ── Loop principal ────────────────────────────────────────────────────────

    def run(self):
        import tkinter as tk

        self._root = tk.Tk()
        self._root.withdraw()
        self._root.title(APP_NAME)

        # Wizard de primeiro uso
        if not CONFIG_PATH.exists():
            self._first_run()

        # Cria ícone na bandeja
        self._icon = pystray.Icon(
            name="gdrive_sync",
            icon=_make_icon(SyncStatus.IDLE),
            title=self._tooltip(),
            menu=self._make_menu(),
        )

        if not self.state.config.get("paused"):
            self.engine.start()

        self._icon.run_detached()

        # Processa ações GUI a partir de callbacks da bandeja (thread-safe)
        def _pump():
            try:
                while True:
                    action = self._gui_q.get_nowait()
                    if action == "settings":
                        self._show_settings()
                    elif action == "logs":
                        self._show_logs()
                    elif action == "quit":
                        self._alive = False
            except queue.Empty:
                pass
            if self._alive:
                self._root.after(100, _pump)
            else:
                self._root.quit()

        self._root.after(100, _pump)
        self._root.mainloop()

    # ── Wizard de primeiro uso ────────────────────────────────────────────────

    def _first_run(self):
        import tkinter as tk
        from tkinter import simpledialog, filedialog, messagebox

        root = self._root
        messagebox.showinfo(
            APP_NAME,
            f"Bem-vindo ao {APP_NAME}!\n\nVamos configurar sua pasta de sincronização.",
            parent=root,
        )

        folder = filedialog.askdirectory(
            title="Selecione a pasta para sincronizar",
            initialdir=str(Path.home()),
            parent=root,
        )
        if not folder:
            folder = str(Path.home() / "DriveSync")

        api = simpledialog.askstring(
            APP_NAME,
            "URL da API de sincronização:",
            initialvalue="http://localhost:8000",
            parent=root,
        )
        if not api:
            api = "http://localhost:8000"

        cfg = DEFAULT_CONFIG.copy()
        cfg["watch_dir"] = folder
        cfg["api_url"]   = api.strip().rstrip("/")
        _save_config(cfg)
        self.state.config = cfg

        _set_startup(cfg["start_with_windows"])

    # ── Janela de configurações ───────────────────────────────────────────────

    def _show_logs(self):
        import tkinter as tk
        from tkinter import ttk

        root = self._root

        # Reutiliza janela se já estiver aberta
        for w in root.winfo_children():
            if isinstance(w, tk.Toplevel) and w.winfo_exists() and w.title().startswith("Logs"):
                w.lift()
                return

        win = tk.Toplevel(root)
        win.title(f"Logs — {APP_NAME}")
        win.geometry("780x460")
        win.attributes("-topmost", True)

        # Barra de ferramentas
        toolbar = tk.Frame(win, pady=4)
        toolbar.pack(fill="x", padx=8)

        lbl_path = tk.Label(toolbar, text=str(LOG_PATH), fg="#777", font=("Segoe UI", 8))
        lbl_path.pack(side="left")

        def open_in_editor():
            if LOG_PATH.exists():
                if sys.platform == "win32":
                    os.startfile(str(LOG_PATH))
                else:
                    import subprocess
                    subprocess.Popen(["xdg-open", str(LOG_PATH)])

        ttk.Button(toolbar, text="Abrir no editor", command=open_in_editor).pack(side="right", padx=(4, 0))
        ttk.Button(toolbar, text="Limpar logs",     command=lambda: _clear_and_reload()).pack(side="right")

        # Área de texto com scrollbar
        frame = tk.Frame(win)
        frame.pack(fill="both", expand=True, padx=8, pady=(0, 8))

        scrollbar = ttk.Scrollbar(frame)
        scrollbar.pack(side="right", fill="y")

        txt = tk.Text(
            frame,
            wrap="none",
            font=("Consolas", 9),
            bg="#1e1e1e",
            fg="#d4d4d4",
            insertbackground="white",
            yscrollcommand=scrollbar.set,
            state="disabled",
        )
        txt.pack(fill="both", expand=True)
        scrollbar.config(command=txt.yview)

        # Scrollbar horizontal
        hscroll = ttk.Scrollbar(win, orient="horizontal", command=txt.xview)
        hscroll.pack(fill="x", padx=8, pady=(0, 4))
        txt.config(xscrollcommand=hscroll.set)

        # Tags de cor por nível de log
        txt.tag_config("ERROR",   foreground="#f44336")
        txt.tag_config("WARNING", foreground="#ff9800")
        txt.tag_config("INFO",    foreground="#d4d4d4")
        txt.tag_config("DEBUG",   foreground="#888888")

        def _load_lines():
            if not LOG_PATH.exists():
                return ["(arquivo de log ainda não criado)"]
            with open(LOG_PATH, encoding="utf-8", errors="replace") as f:
                return f.readlines()[-500:]  # últimas 500 linhas

        def _render(lines):
            txt.config(state="normal")
            txt.delete("1.0", "end")
            for line in lines:
                upper = line.upper()
                tag = "INFO"
                if "ERROR" in upper:
                    tag = "ERROR"
                elif "WARNING" in upper or "WARN" in upper:
                    tag = "WARNING"
                elif "DEBUG" in upper:
                    tag = "DEBUG"
                txt.insert("end", line, tag)
            txt.config(state="disabled")
            txt.see("end")

        def _clear_and_reload():
            if LOG_PATH.exists():
                LOG_PATH.write_text("", encoding="utf-8")
            _render([])

        # Carrega imediatamente
        _render(_load_lines())

        # Auto-atualiza a cada 2 segundos enquanto a janela estiver aberta
        def _auto_refresh():
            if win.winfo_exists():
                _render(_load_lines())
                win.after(2000, _auto_refresh)

        win.after(2000, _auto_refresh)

    def _show_settings(self):
        import tkinter as tk
        from tkinter import ttk, filedialog, messagebox

        root = self._root

        # Evita abrir duas janelas
        for w in root.winfo_children():
            if isinstance(w, tk.Toplevel) and w.winfo_exists():
                w.lift()
                return

        win = tk.Toplevel(root)
        win.title(f"{APP_NAME} — Configurações")
        win.geometry("520x360")
        win.resizable(False, False)
        win.attributes("-topmost", True)
        win.grab_set()

        cfg = self.state.config
        pad = {"padx": 20, "pady": (10, 0)}

        # ── API URL
        tk.Label(win, text="URL da API:", font=("Segoe UI", 9)).pack(anchor="w", **pad)
        api_var = tk.StringVar(value=cfg.get("api_url", ""))
        ttk.Entry(win, textvariable=api_var, width=58).pack(anchor="w", padx=20, pady=(2, 0))

        # ── Pasta
        tk.Label(win, text="Pasta sincronizada:", font=("Segoe UI", 9)).pack(anchor="w", **pad)
        folder_var = tk.StringVar(value=cfg.get("watch_dir", ""))
        frm = tk.Frame(win)
        frm.pack(anchor="w", padx=20, pady=(2, 0), fill="x")
        ttk.Entry(frm, textvariable=folder_var, width=46).pack(side="left")

        def browse():
            d = filedialog.askdirectory(
                title="Selecione a pasta",
                initialdir=folder_var.get() or str(Path.home()),
                parent=win,
            )
            if d:
                folder_var.set(d)

        ttk.Button(frm, text="Procurar...", command=browse).pack(side="left", padx=(8, 0))

        # ── Startup
        startup_var = tk.BooleanVar(value=cfg.get("start_with_windows", True))
        ttk.Checkbutton(
            win, text="Iniciar automaticamente com o Windows", variable=startup_var
        ).pack(anchor="w", padx=20, pady=(18, 0))

        # ── Linha de status
        s     = self.state.status
        lines = [f"Status: {s.value}"]
        if self.state.last_sync:
            lines.append(f"Última sincronização: {self.state.last_sync.strftime('%d/%m/%Y às %H:%M:%S')}")
        if self.state.files_sent:
            lines.append(f"Arquivos enviados nesta sessão: {self.state.files_sent}")
        if s == SyncStatus.ERROR and self.state.error_msg:
            lines.append(f"Erro: {self.state.error_msg}")

        tk.Label(
            win, text="\n".join(lines), fg="#555555", font=("Segoe UI", 9), justify="left"
        ).pack(anchor="w", padx=20, pady=(14, 0))

        # ── Botões
        btn_frm = tk.Frame(win)
        btn_frm.pack(side="bottom", anchor="e", padx=20, pady=18)

        def save():
            cfg["api_url"]            = api_var.get().strip().rstrip("/")
            cfg["watch_dir"]          = folder_var.get()
            cfg["start_with_windows"] = startup_var.get()
            _save_config(cfg)
            _set_startup(cfg["start_with_windows"])
            self._icon.menu = self._make_menu()
            win.destroy()
            messagebox.showinfo(APP_NAME, "Configurações salvas!\nReiniciando sincronização...", parent=root)
            self.engine.restart()

        ttk.Button(btn_frm, text="Cancelar",      command=win.destroy).pack(side="right", padx=(8, 0))
        ttk.Button(btn_frm, text="Salvar e aplicar", command=save).pack(side="right")


# ── Entry point ────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    _install_crash_handlers()

    # No Windows como exe congelado: esconde a janela de console
    if sys.platform == "win32" and getattr(sys, "frozen", False):
        ctypes.windll.user32.ShowWindow(
            ctypes.windll.kernel32.GetConsoleWindow(), 0
        )

    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(name)s] %(message)s",
        datefmt="%H:%M:%S",
        handlers=[
            logging.FileHandler(LOG_PATH, encoding="utf-8"),
            logging.StreamHandler(sys.stdout),
        ],
    )

    try:
        TrayApp().run()
    except Exception:
        logging.getLogger("crash").exception("Falha fatal no startup")
        _write_crash_log(*sys.exc_info())
        raise
