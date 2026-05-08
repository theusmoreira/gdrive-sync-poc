"""
main.py — API de metadados do Google Drive MVP.

Fluxo de upload multipart:
  1. POST /files/init        → cria FileRecord + gera URLs pré-assinadas para cada chunk
  2. Cliente faz PUT em cada URL (direto no MinIO, sem passar aqui)
  3. POST /files/{id}/chunk/{n}/confirm → marca chunk como recebido
  4. POST /files/{id}/complete          → monta arquivo final, status → complete

Fluxo de sincronização (usado pelo watcher):
  GET  /files/changes?since=<timestamp> → retorna arquivos alterados desde então
"""

import uuid
import math
import os
from datetime import datetime
from typing import Optional

from fastapi import FastAPI, HTTPException, Depends
from pydantic import BaseModel
from sqlmodel import Session, SQLModel, create_engine, select

from fastapi.middleware.cors import CORSMiddleware
import storage
from models import FileRecord, UploadChunk, UploadStatus

from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.resources import Resource
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor

# ── Setup ──────────────────────────────────────────────────────────────────────

DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://gdrive:gdrive@postgres:5432/gdrive")
CHUNK_SIZE   = 5 * 1024 * 1024  # 5 MB por chunk (padrão)

engine = create_engine(DATABASE_URL, echo=False, pool_pre_ping=True)

# ── OpenTelemetry ──────────────────────────────────────────────────────────────

_otel_endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://jaeger:4318")
_provider = TracerProvider(resource=Resource.create({
    "service.name": "gdrive-api",
    "service.version": "0.1.0",
}))
_provider.add_span_processor(
    BatchSpanProcessor(OTLPSpanExporter(endpoint=f"{_otel_endpoint}/v1/traces"))
)
trace.set_tracer_provider(_provider)
tracer = trace.get_tracer("gdrive-api")

app = FastAPI(
    title="Google Drive MVP",
    description="Sistema de armazenamento local aplicando conceitos de System Design",
    version="0.1.0",
)

FastAPIInstrumentor.instrument_app(app)


app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.on_event("startup")
def on_startup():
    SQLModel.metadata.create_all(engine)
    SQLAlchemyInstrumentor().instrument(engine=engine)
    storage.ensure_bucket()
    print("[api] Pronto! Acesse /docs para ver a API.")


def get_session():
    with Session(engine) as session:
        yield session


# ── Schemas (request/response) ─────────────────────────────────────────────────

class InitUploadRequest(BaseModel):
    name:             str
    size_bytes:       int
    mime_type:        str = "application/octet-stream"
    parent_folder_id: Optional[int] = None

class ChunkURL(BaseModel):
    chunk_index: int
    upload_url:  str   # URL pré-assinada → cliente faz PUT diretamente aqui

class InitUploadResponse(BaseModel):
    file_id:      int
    s3_key:       str
    total_chunks: int
    chunk_urls:   list[ChunkURL]   # uma URL por chunk

class FileResponse(BaseModel):
    id:               int
    name:             str
    size_bytes:       int
    mime_type:        str
    status:           UploadStatus
    total_chunks:     int
    chunks_done:      int
    parent_folder_id: Optional[int] = None
    download_url:     Optional[str] = None
    created_at:       datetime
    updated_at:       datetime


class CreateFolderRequest(BaseModel):
    name:             str
    parent_folder_id: Optional[int] = None

class FolderResponse(BaseModel):
    id:               int
    name:             str
    parent_folder_id: Optional[int] = None
    created_at:       datetime


# ── Endpoints ──────────────────────────────────────────────────────────────────

@app.post("/files/init", response_model=InitUploadResponse, tags=["Upload"])
def init_upload(req: InitUploadRequest, session: Session = Depends(get_session), internal: bool = False):
    """
    PASSO 1 do upload multipart.

    Calcula quantos chunks são necessários e gera uma URL pré-assinada
    para cada um. O cliente faz upload de cada chunk DIRETAMENTE no MinIO.
    O servidor não toca nos bytes — apenas nos metadados.
    """
    with tracer.start_as_current_span("upload.init") as span:
        span.set_attribute("file.name", req.name)
        span.set_attribute("file.size_bytes", req.size_bytes)
        span.set_attribute("file.mime_type", req.mime_type)

        total_chunks = max(1, math.ceil(req.size_bytes / CHUNK_SIZE))
        file_uuid    = str(uuid.uuid4())
        s3_base_key  = f"uploads/{file_uuid}"
        final_key    = f"files/{file_uuid}/{req.name}"

        # Persiste metadados
        file_record = FileRecord(
            name=req.name,
            size_bytes=req.size_bytes,
            mime_type=req.mime_type,
            parent_folder_id=req.parent_folder_id,
            s3_key=final_key,
            total_chunks=total_chunks,
            status=UploadStatus.pending,
        )
        session.add(file_record)
        session.commit()
        session.refresh(file_record)

        # Cria registro de cada chunk e gera URL pré-assinada
        chunk_urls = []
        for i in range(total_chunks):
            chunk_key = f"{s3_base_key}/chunk_{i:04d}"
            chunk = UploadChunk(file_id=file_record.id, chunk_index=i)
            session.add(chunk)
            url = storage.generate_presigned_upload_url(chunk_key, expires_minutes=60, internal=internal)
            chunk_urls.append(ChunkURL(chunk_index=i, upload_url=url))

        session.commit()

        span.set_attribute("upload.file_id", file_record.id)
        span.set_attribute("upload.total_chunks", total_chunks)

        return InitUploadResponse(
            file_id=file_record.id,
            s3_key=final_key,
            total_chunks=total_chunks,
            chunk_urls=chunk_urls,
        )


@app.post("/files/{file_id}/chunk/{chunk_index}/confirm", tags=["Upload"])
def confirm_chunk(file_id: int, chunk_index: int, session: Session = Depends(get_session)):
    """
    PASSO 2 (repetido por chunk): cliente avisou que fez PUT na URL pré-assinada.

    Marca o chunk como recebido. Isso permite:
    - Saber o progresso do upload
    - Retomar de onde parou se a conexão cair
    """
    chunk = session.exec(
        select(UploadChunk)
        .where(UploadChunk.file_id == file_id)
        .where(UploadChunk.chunk_index == chunk_index)
    ).first()

    if not chunk:
        raise HTTPException(404, f"Chunk {chunk_index} não encontrado para file {file_id}")

    chunk.uploaded = True
    session.add(chunk)
    session.commit()

    # Conta quantos chunks ainda faltam
    total    = session.exec(select(UploadChunk).where(UploadChunk.file_id == file_id)).all()
    done     = [c for c in total if c.uploaded]
    remaining = len(total) - len(done)

    return {
        "chunk_index": chunk_index,
        "chunks_done": len(done),
        "chunks_remaining": remaining,
        "message": "Chunk confirmado." if remaining > 0 else "Todos os chunks recebidos! Chame /complete.",
    }


@app.post("/files/{file_id}/complete", response_model=FileResponse, tags=["Upload"])
def complete_upload(file_id: int, session: Session = Depends(get_session)):
    """
    PASSO 3: todos os chunks chegaram — monta o arquivo final no MinIO.

    Verifica se TODOS os chunks foram confirmados antes de montar.
    Se algum faltar, retorna erro com lista dos que faltam (para retomar).
    """
    with tracer.start_as_current_span("upload.complete") as span:
        span.set_attribute("upload.file_id", file_id)

        file_record = session.get(FileRecord, file_id)
        if not file_record:
            raise HTTPException(404, "Arquivo não encontrado")

        chunks = session.exec(
            select(UploadChunk).where(UploadChunk.file_id == file_id)
        ).all()

        missing = [c.chunk_index for c in chunks if not c.uploaded]
        if missing:
            span.set_attribute("upload.missing_chunks", len(missing))
            raise HTTPException(400, {
                "message": "Upload incompleto — chunks faltando. Reenvie-os.",
                "missing_chunks": missing,
            })

        # Monta arquivo final a partir dos chunks (simula CompleteMultipartUpload do S3)
        file_uuid   = file_record.s3_key.split("/")[1]
        chunk_keys  = [f"uploads/{file_uuid}/chunk_{i:04d}" for i in range(len(chunks))]
        storage.compose_chunks(chunk_keys, file_record.s3_key)

        file_record.status     = UploadStatus.complete
        file_record.updated_at = datetime.utcnow()
        session.add(file_record)
        session.commit()
        session.refresh(file_record)

        span.set_attribute("file.name", file_record.name)
        span.set_attribute("upload.total_chunks", len(chunks))

        return _to_response(file_record, session)


@app.get("/files/{file_id}", response_model=FileResponse, tags=["Arquivos"])
def get_file(file_id: int, session: Session = Depends(get_session)):
    """Retorna metadados de um arquivo + URL de download temporária."""
    file_record = session.get(FileRecord, file_id)
    if not file_record:
        raise HTTPException(404, "Arquivo não encontrado")
    return _to_response(file_record, session)


@app.get("/files", response_model=list[FileResponse], tags=["Arquivos"])
def list_files(
    folder_id: Optional[int] = None,
    session: Session = Depends(get_session),
):
    """Lista arquivos. Filtra por pasta se folder_id for passado."""
    query = select(FileRecord).where(FileRecord.status == UploadStatus.complete)
    if folder_id is not None:
        query = query.where(FileRecord.parent_folder_id == folder_id)
    files = session.exec(query).all()
    return [_to_response(f, session) for f in files]


@app.get("/files/changes/since", response_model=list[FileResponse], tags=["Sincronização"])
def get_changes(since: datetime, session: Session = Depends(get_session)):
    """
    Endpoint de polling para o watcher.

    O agente local chama: GET /files/changes/since?since=2024-01-01T10:00:00
    Recebe todos os arquivos criados/modificados depois desse timestamp.
    Assim só baixa o que realmente mudou — não tudo.
    """
    files = session.exec(
        select(FileRecord)
        .where(FileRecord.updated_at > since)
        .where(FileRecord.status == UploadStatus.complete)
    ).all()
    return [_to_response(f, session) for f in files]


@app.get("/files/{file_id}/resume", tags=["Upload"])
def resume_upload(file_id: int, session: Session = Depends(get_session), internal: bool = False):
    """
    Retomada de upload interrompido.

    Retorna quais chunks ainda faltam + novas URLs pré-assinadas para eles.
    O cliente verifica, faz upload só dos chunks faltantes e chama /complete.
    """
    file_record = session.get(FileRecord, file_id)
    if not file_record:
        raise HTTPException(404, "Arquivo não encontrado")

    file_uuid    = file_record.s3_key.split("/")[1]
    missing_chunks = session.exec(
        select(UploadChunk)
        .where(UploadChunk.file_id == file_id)
        .where(UploadChunk.uploaded == False)
    ).all()

    urls = []
    for chunk in missing_chunks:
        chunk_key = f"uploads/{file_uuid}/chunk_{chunk.chunk_index:04d}"
        url = storage.generate_presigned_upload_url(chunk_key, internal=internal)
        urls.append(ChunkURL(chunk_index=chunk.chunk_index, upload_url=url))

    return {
        "file_id": file_id,
        "missing_chunks": len(urls),
        "chunk_urls": urls,
    }


# ── Pasta endpoints ────────────────────────────────────────────────────────────

@app.post("/folders", response_model=FolderResponse, tags=["Pastas"])
def create_folder(req: CreateFolderRequest, session: Session = Depends(get_session)):
    """
    Cria uma pasta. Idempotente: retorna a existente se nome+pai já existirem.
    Pastas são FileRecords com mime_type='inode/directory' — sem bytes no S3.
    """
    existing = session.exec(
        select(FileRecord)
        .where(FileRecord.name == req.name)
        .where(FileRecord.mime_type == "inode/directory")
        .where(FileRecord.parent_folder_id == req.parent_folder_id)
    ).first()
    if existing:
        return _to_folder_response(existing)

    folder = FileRecord(
        name=req.name,
        size_bytes=0,
        mime_type="inode/directory",
        parent_folder_id=req.parent_folder_id,
        s3_key=f"folders/{uuid.uuid4()}",
        status=UploadStatus.complete,
        total_chunks=0,
    )
    session.add(folder)
    session.commit()
    session.refresh(folder)
    return _to_folder_response(folder)


@app.get("/folders", response_model=list[FolderResponse], tags=["Pastas"])
def list_folders(parent_id: Optional[int] = None, session: Session = Depends(get_session)):
    """Lista subpastas. Sem parent_id = raiz."""
    query = select(FileRecord).where(FileRecord.mime_type == "inode/directory")
    if parent_id is not None:
        query = query.where(FileRecord.parent_folder_id == parent_id)
    else:
        query = query.where(FileRecord.parent_folder_id == None)
    return [_to_folder_response(f) for f in session.exec(query).all()]


@app.get("/items", tags=["Navegação"])
def list_items(folder_id: Optional[int] = None, session: Session = Depends(get_session)):
    """
    Lista pastas e arquivos de um diretório num único request.
    Sem folder_id = raiz; com folder_id = conteúdo da pasta especificada.
    Usado pelo cliente web para renderizar a visão de diretório.
    """
    folder_q = select(FileRecord).where(FileRecord.mime_type == "inode/directory")
    file_q   = (select(FileRecord)
                .where(FileRecord.mime_type != "inode/directory")
                .where(FileRecord.status == UploadStatus.complete))

    if folder_id is not None:
        folder_q = folder_q.where(FileRecord.parent_folder_id == folder_id)
        file_q   = file_q.where(FileRecord.parent_folder_id == folder_id)
    else:
        folder_q = folder_q.where(FileRecord.parent_folder_id == None)
        file_q   = file_q.where(FileRecord.parent_folder_id == None)

    return {
        "folders": [_to_folder_response(f) for f in session.exec(folder_q).all()],
        "files":   [_to_response(f, session) for f in session.exec(file_q).all()],
    }


# ── Helpers ────────────────────────────────────────────────────────────────────

def _to_folder_response(folder: FileRecord) -> FolderResponse:
    return FolderResponse(
        id=folder.id,
        name=folder.name,
        parent_folder_id=folder.parent_folder_id,
        created_at=folder.created_at,
    )

def _to_response(file_record: FileRecord, session: Session) -> FileResponse:
    chunks     = session.exec(select(UploadChunk).where(UploadChunk.file_id == file_record.id)).all()
    chunks_done = sum(1 for c in chunks if c.uploaded)

    download_url = None
    if file_record.status == UploadStatus.complete:
        try:
            download_url = storage.generate_presigned_download_url(file_record.s3_key)
        except Exception:
            pass

    return FileResponse(
        id=file_record.id,
        name=file_record.name,
        size_bytes=file_record.size_bytes,
        mime_type=file_record.mime_type,
        status=file_record.status,
        total_chunks=file_record.total_chunks,
        chunks_done=chunks_done,
        parent_folder_id=file_record.parent_folder_id,
        download_url=download_url,
        created_at=file_record.created_at,
        updated_at=file_record.updated_at,
    )