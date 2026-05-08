# Google Drive MVP — System Design na prática

MVP local que aplica os conceitos do vídeo usando:
**FastAPI + SQLite + MinIO + Watchdog + Docker Compose**

## Arquitetura

```
┌─────────────────────────────────────────────────────────┐
│  Sua máquina                                            │
│                                                         │
│  ~/gdrive-sync/  ──evento SO──►  watcher.py             │
│       ▲                              │                  │
│       │ polling (30s)                │ 1. POST /init    │
│       │                              ▼                  │
│       │                         FastAPI :8000           │
│       │                              │                  │
│       │                              │ gera URLs        │
│       │                              ▼                  │
│       └──── download ◄──────── MinIO :9000              │
│                    chunks PUT direto ▲                  │
│                    (sem passar API)  │                  │
│                              watcher │ 2. PUT chunks    │
└─────────────────────────────────────────────────────────┘
```

## Rodando

```bash
# Clonar / entrar na pasta
cd gdrive-mvp

# Subir tudo
docker compose up --build

# Abrir em outro terminal e copiar arquivos para a pasta sincronizada
docker cp meu-arquivo.pdf gdrive_watcher:/watch/
```

**Interfaces disponíveis:**
| Serviço | URL | O que é |
|---|---|---|
| API Swagger | http://localhost:8000/docs | Teste os endpoints interativamente |
| MinIO Console | http://localhost:9001 | Veja os arquivos no "S3 local" (user: minioadmin) |

## Conceito por arquivo

| Arquivo | Conceito aplicado |
|---|---|
| `api/models.py` | Metadados no SQL: `FileRecord` + `UploadChunk` |
| `api/storage.py` | URLs pré-assinadas (presigned URLs) |
| `api/main.py` | Fluxo multipart: init → chunks → complete + endpoint de polling |
| `watcher/watcher.py` | File watcher (SO events) + polling de mudanças remotas |

## Testando o fluxo manualmente (curl)

```bash
# 1. Iniciar upload de um arquivo de 12MB (será dividido em 3 chunks de 5MB)
curl -X POST http://localhost:8000/files/init \
  -H "Content-Type: application/json" \
  -d '{"name": "video.mp4", "size_bytes": 12582912}'

# Resposta: file_id + lista de chunk_urls (URLs pré-assinadas do MinIO)

# 2. Fazer PUT em cada chunk_url com os bytes do arquivo
# (o watcher faz isso automaticamente)

# 3. Confirmar cada chunk
curl -X POST http://localhost:8000/files/1/chunk/0/confirm
curl -X POST http://localhost:8000/files/1/chunk/1/confirm
curl -X POST http://localhost:8000/files/1/chunk/2/confirm

# 4. Completar o upload
curl -X POST http://localhost:8000/files/1/complete

# 5. Listar arquivos
curl http://localhost:8000/files

# 6. Simular retomada após queda de conexão
curl http://localhost:8000/files/1/resume
```

## Evoluindo o MVP

Próximos passos naturais para se aprofundar:

- **Auth**: adicionar JWT nos endpoints (hoje `owner_id` é fixo como "user-1")
- **Delta sync**: calcular hash dos blocos antes de subir, pular os que não mudaram
- **WebSockets**: substituir polling por notificação em tempo real
- **Multi-tenant**: isolar arquivos por usuário com prefixos no S3 key
- **Deduplicação**: usar content-hash como s3_key — dois usuários com o mesmo arquivo gastam 1x de storage
- **Trocar MinIO por S3 real**: mude só as variáveis de ambiente — o código não muda
