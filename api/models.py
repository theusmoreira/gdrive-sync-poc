"""
models.py — Esquema de metadados no SQLite.

Separação fundamental do sistema:
  - FileRecord  → "quem é esse arquivo" (nome, dono, pasta, status)
  - UploadChunk → "quais pedaços já chegaram" (para resumable upload)

O S3/MinIO guarda os BYTES. O banco guarda apenas referências (s3_key).
"""

from datetime import datetime
from enum import Enum
from typing import Optional

from sqlmodel import Field, Relationship, SQLModel


class UploadStatus(str, Enum):
    pending    = "pending"     # upload iniciado, chunks a caminho
    complete   = "complete"    # todos os chunks chegaram, arquivo disponível
    failed     = "failed"      # upload abortado


class FileRecord(SQLModel, table=True):
    """
    Representa um arquivo no sistema.
    parent_folder_id cria a hierarquia de pastas — uma simples FK recursiva.
    s3_key é o ponteiro para onde os bytes estão armazenados.
    """
    id:               Optional[int] = Field(default=None, primary_key=True)
    name:             str           = Field(index=True)
    size_bytes:       int
    mime_type:        str           = Field(default="application/octet-stream")
    owner_id:         str           = Field(default="user-1")          # simplificado: sem auth
    parent_folder_id: Optional[int] = Field(default=None, foreign_key="filerecord.id")
    s3_key:           str           = Field(unique=True)               # ex: "uploads/uuid4/nome"
    status:           UploadStatus  = Field(default=UploadStatus.pending)
    total_chunks:     int           = Field(default=1)
    created_at:       datetime      = Field(default_factory=datetime.utcnow)
    updated_at:       datetime      = Field(default_factory=datetime.utcnow)

    chunks: list["UploadChunk"] = Relationship(back_populates="file")


class UploadChunk(SQLModel, table=True):
    """
    Rastreia cada pedaço de um upload multipart.
    Permite saber exatamente de onde retomar se a conexão cair.
    etag: hash retornado pelo MinIO/S3 ao receber o chunk (garante integridade).
    """
    id:         Optional[int] = Field(default=None, primary_key=True)
    file_id:    int           = Field(foreign_key="filerecord.id")
    chunk_index: int          = Field(index=True)   # 0-based
    etag:       Optional[str] = Field(default=None) # preenchido após upload bem-sucedido
    uploaded:   bool          = Field(default=False)

    file: Optional[FileRecord] = Relationship(back_populates="chunks")
