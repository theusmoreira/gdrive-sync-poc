"""
watcher.py — Agente de sincronização local.

Aplica dois conceitos do System Design:
  1. File Watcher   → usa watchdog (wrapper do inotify/FSEvents/ReadDirectoryChangesW)
                      para receber eventos do SO em vez de verificar arquivos manualmente
  2. Polling        → a cada POLL_INTERVAL segundos, pergunta à API o que mudou
                      no servidor (para sincronizar mudanças feitas em outro dispositivo)

Fluxo quando você salva um arquivo na pasta:
  evento do SO → on_created/on_modified → upload_file() → multipart chunks → API
"""

import os
import math
import time
import hashlib
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import requests
from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler

from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.resources import Resource
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.requests import RequestsInstrumentor

# ── Configuração ───────────────────────────────────────────────────────────────

API_URL       = os.getenv("API_URL",       "http://api:8000")
WATCH_DIR     = os.getenv("WATCH_DIR",     "/watch")
CHUNK_SIZE_MB = int(os.getenv("CHUNK_SIZE_MB", "5"))
CHUNK_SIZE    = CHUNK_SIZE_MB * 1024 * 1024
POLL_INTERVAL = 30  # segundos entre cada polling de mudanças remotas

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [watcher] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger(__name__)

# ── OpenTelemetry ──────────────────────────────────────────────────────────────

_otel_endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://jaeger:4318")
_provider = TracerProvider(resource=Resource.create({
    "service.name": "gdrive-watcher",
    "service.version": "0.1.0",
}))
_provider.add_span_processor(
    BatchSpanProcessor(OTLPSpanExporter(endpoint=f"{_otel_endpoint}/v1/traces"))
)
trace.set_tracer_provider(_provider)
RequestsInstrumentor().instrument()
tracer = trace.get_tracer("gdrive-watcher")

# Guarda timestamp da última sincronização para o polling
_last_sync = datetime.now(timezone.utc)


# ── Gerenciamento de pastas ────────────────────────────────────────────────────

_folder_cache: dict[str, int] = {}  # caminho local → folder_id na API

def get_or_create_folder(folder_path: Path) -> Optional[int]:
    """
    Garante que a hierarquia de pastas existe na API.
    Retorna o folder_id da pasta, ou None se for o diretório raiz monitorado.
    Cria recursivamente os ancestrais antes de criar a pasta atual.
    """
    if str(folder_path) == WATCH_DIR:
        return None  # raiz não mapeia para nenhuma pasta na API

    str_path = str(folder_path)
    if str_path in _folder_cache:
        return _folder_cache[str_path]

    parent_id = get_or_create_folder(folder_path.parent)

    resp = requests.post(f"{API_URL}/folders", json={
        "name":             folder_path.name,
        "parent_folder_id": parent_id,
    })
    resp.raise_for_status()
    folder_id = resp.json()["id"]
    _folder_cache[str_path] = folder_id
    log.info(f"Pasta sincronizada: {folder_path.relative_to(WATCH_DIR)} (id={folder_id})")
    return folder_id


# ── Sync inicial ───────────────────────────────────────────────────────────────

def initial_sync() -> None:
    """
    Ao iniciar, escaneia a pasta local e envia o que ainda não está no servidor.

    Dois passes:
      1. Cria toda a hierarquia de pastas (idempotente — a API retorna existentes)
      2. Sobe arquivos que ainda não existem no servidor (verifica por nome+pasta)
    """
    watch_path = Path(WATCH_DIR)
    log.info("Sync inicial: escaneando estrutura local...")

    # Coleta arquivos já no servidor para evitar re-upload na reinicialização
    try:
        r = requests.get(f"{API_URL}/files")
        r.raise_for_status()
        server_files = {(f["name"], f.get("parent_folder_id")) for f in r.json()}
    except requests.RequestException:
        server_files = set()
        log.warning("Não foi possível obter lista do servidor — todos os arquivos serão enviados.")

    # 1ª passagem: cria todas as pastas em ordem topológica
    for item in sorted(watch_path.rglob("*")):
        if item.is_dir() and item != watch_path:
            try:
                get_or_create_folder(item)
            except requests.RequestException as e:
                log.warning(f"Erro ao criar pasta {item.name}: {e}")

    # 2ª passagem: sobe arquivos ainda não presentes
    count = 0
    for item in sorted(watch_path.rglob("*")):
        if item.is_file() and not item.name.startswith(".") and item.suffix not in (".tmp", ".swp", ".part"):
            parent_id = _folder_cache.get(str(item.parent))
            if (item.name, parent_id) not in server_files:
                try:
                    upload_file(item)
                    count += 1
                except Exception as e:
                    log.warning(f"Sync inicial falhou para {item.name}: {e}")

    log.info(f"Sync inicial concluído: {count} arquivo(s) enviado(s).")


# ── Upload multipart ───────────────────────────────────────────────────────────

def upload_file(path: Path) -> None:
    """
    Faz upload de um arquivo usando o fluxo multipart completo:
      1. Inicia upload → recebe URLs pré-assinadas (uma por chunk)
      2. Lê o arquivo em chunks e faz PUT em cada URL pré-assinada
      3. Confirma cada chunk na API
      4. Completa o upload → API monta o arquivo final no MinIO
    """
    size = path.stat().st_size
    if size == 0:
        log.info(f"Ignorando arquivo vazio: {path.name}")
        return

    with tracer.start_as_current_span("file.upload") as span:
        span.set_attribute("file.name", path.name)
        span.set_attribute("file.size_bytes", size)
        span.set_attribute("file.mime_type", _guess_mime(path))
        try:
            rel = str(path.relative_to(WATCH_DIR))
        except ValueError:
            rel = path.name
        span.set_attribute("file.relative_path", rel)

        parent_id = get_or_create_folder(path.parent)
        log.info(f"Iniciando upload: {path.name} ({size / 1024:.1f} KB)")

        # Passo 1: iniciar — API retorna URLs pré-assinadas
        resp = requests.post(f"{API_URL}/files/init?internal=true", json={
            "name":             path.name,
            "size_bytes":       size,
            "mime_type":        _guess_mime(path),
            "parent_folder_id": parent_id,
        })
        resp.raise_for_status()
        data = resp.json()

        file_id      = data["file_id"]
        total_chunks = data["total_chunks"]
        chunk_urls   = {c["chunk_index"]: c["upload_url"] for c in data["chunk_urls"]}

        span.set_attribute("upload.file_id", file_id)
        span.set_attribute("upload.total_chunks", total_chunks)
        log.info(f"  file_id={file_id}, chunks={total_chunks}")

        # Passo 2 + 3: para cada chunk, faz PUT na URL pré-assinada e confirma
        with open(path, "rb") as f:
            for i in range(total_chunks):
                chunk_data = f.read(CHUNK_SIZE)
                if not chunk_data:
                    break

                # PUT direto no MinIO (não passa pelo servidor da API)
                put_resp = requests.put(chunk_urls[i], data=chunk_data)
                put_resp.raise_for_status()

                # Confirma na API que o chunk chegou
                requests.post(
                    f"{API_URL}/files/{file_id}/chunk/{i}/confirm"
                ).raise_for_status()

                log.info(f"  chunk {i+1}/{total_chunks} ✓")

        # Passo 4: finalizar — API monta o arquivo
        complete = requests.post(f"{API_URL}/files/{file_id}/complete")
        complete.raise_for_status()
        log.info(f"Upload completo: {path.name} → file_id={file_id}")


def upload_with_resume(path: Path) -> None:
    """
    Versão com suporte a retomada.
    Em produção, você guardaria o file_id localmente (ex: ~/.gdrive/state.json)
    e chamaria /resume se a conexão cair no meio do upload.
    """
    try:
        upload_file(path)
    except requests.RequestException as e:
        log.warning(f"Falha no upload de {path.name}: {e}. Tente novamente — o sistema retomará.")


# ── File Watcher (eventos do SO) ───────────────────────────────────────────────

class SyncHandler(FileSystemEventHandler):
    """
    Recebe eventos do sistema operacional via watchdog.
    Internamente usa: inotify (Linux), FSEvents (macOS), ReadDirectoryChangesW (Windows).

    Não precisamos verificar arquivos manualmente — o SO nos avisa.
    """

    def on_created(self, event):
        if event.is_directory:
            path = Path(event.src_path)
            log.info(f"Nova pasta detectada: {path.name}")
            try:
                get_or_create_folder(path)
            except requests.RequestException as e:
                log.warning(f"Erro ao criar pasta {path.name} na API: {e}")
            return
        path = Path(event.src_path)
        log.info(f"Novo arquivo detectado: {path.name}")
        time.sleep(0.5)  # aguarda o arquivo terminar de ser escrito
        upload_with_resume(path)

    def on_modified(self, event):
        if event.is_directory:
            return
        path = Path(event.src_path)
        # Evita re-upload de arquivos temporários do sistema (ex: .swp do vim)
        if path.name.startswith(".") or path.suffix in (".tmp", ".swp", ".part"):
            return
        log.info(f"Arquivo modificado: {path.name}")
        time.sleep(0.5)
        upload_with_resume(path)

    def on_deleted(self, event):
        if event.is_directory:
            return
        log.info(f"Arquivo removido localmente: {Path(event.src_path).name}")
        # MVP: não deleta no servidor (operação irreversível requer confirmação)
        log.info("  → deleção remota não implementada no MVP (segurança)")


# ── Polling de mudanças remotas ────────────────────────────────────────────────

def poll_remote_changes() -> None:
    """
    Pergunta à API: "houve mudanças desde o último sync?"

    Isso captura arquivos enviados de outro dispositivo.
    Em produção, substituiríamos por WebSockets ou Server-Sent Events
    para notificação em tempo real sem polling.
    """
    global _last_sync
    with tracer.start_as_current_span("sync.poll") as span:
        span.set_attribute("sync.since", _last_sync.isoformat())
        try:
            since = _last_sync.isoformat()
            resp  = requests.get(f"{API_URL}/files/changes/since", params={"since": since})
            resp.raise_for_status()
            changes = resp.json()

            span.set_attribute("sync.changes_found", len(changes))

            if changes:
                log.info(f"Polling: {len(changes)} arquivo(s) novo(s)/modificado(s) no servidor")
                for f in changes:
                    log.info(f"  ← {f['name']} ({f['size_bytes']} bytes) — download_url disponível")
                    # Aqui você faria o download para a pasta local
                    # download_file(f["download_url"], Path(WATCH_DIR) / f["name"])
            else:
                log.debug("Polling: sem mudanças remotas.")

            _last_sync = datetime.now(timezone.utc)

        except requests.RequestException as e:
            span.record_exception(e)
            log.warning(f"Polling falhou: {e}")


# ── Helpers ────────────────────────────────────────────────────────────────────

def _guess_mime(path: Path) -> str:
    ext = path.suffix.lower()
    return {
        ".pdf": "application/pdf",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".txt": "text/plain",
        ".md":  "text/markdown",
        ".zip": "application/zip",
    }.get(ext, "application/octet-stream")


def wait_for_api(retries: int = 15, delay: int = 3) -> None:
    """Aguarda a API ficar disponível antes de começar a monitorar."""
    for i in range(retries):
        try:
            requests.get(f"{API_URL}/docs", timeout=2)
            log.info("API disponível.")
            return
        except requests.RequestException:
            log.info(f"Aguardando API... ({i+1}/{retries})")
            time.sleep(delay)
    raise RuntimeError("API não ficou disponível a tempo.")


# ── Entry point ────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    wait_for_api()

    watch_path = Path(WATCH_DIR)
    watch_path.mkdir(parents=True, exist_ok=True)
    log.info(f"Monitorando pasta: {watch_path}")
    log.info(f"Chunk size: {CHUNK_SIZE_MB} MB | Polling a cada {POLL_INTERVAL}s")

    initial_sync()

    # Inicia o observer (usa API nativa do SO internamente)
    observer = Observer()
    observer.schedule(SyncHandler(), str(watch_path), recursive=True)
    observer.start()

    try:
        while True:
            time.sleep(POLL_INTERVAL)
            poll_remote_changes()
    except KeyboardInterrupt:
        observer.stop()

    observer.join()
    log.info("Watcher encerrado.")
