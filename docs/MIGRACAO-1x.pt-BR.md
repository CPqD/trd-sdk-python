# Migração do `cpqdtrd` 1.x para o `cpqd-trd-sdk` 2.0

[English](MIGRATION-1x.md)

Os pacotes têm nomes diferentes (`cpqdtrd` e `cpqd-trd-sdk`; import `cpqdtrd` e
`cpqd.trd.sdk`) e podem ficar instalados juntos durante a migração. A 1.x continua na
branch `v1` e na tag `v1.2.0`.

## O que muda

| 1.x (`cpqdtrd`) | 2.0 (`cpqd.trd.sdk`) |
|---|---|
| `TranscriptionClient(url=..., webhook_host=..., webhook_port=...)` com servidor Flask/gevent embutido | `TranscriptionClient(base_url)`; o resultado vem por consulta (`wait_for_result`), sem porta aberta |
| `client.transcribe(path, config=..., tag=...)` | `job = client.create_job(file=open(path, "rb"), config=..., tag=...)` e `client.wait_for_result(job.id)` |
| `wait_result(job_id, delete_after=True)` (apagava o job) | `wait_for_result(job_id)`; para apagar, `delete_job(job_id)` |
| `register_callback(...)` (callbacks no servidor embutido) | `WebhookReceiver` (testes e scripts) ou `parse_webhook` no seu endpoint |
| certificado autoassinado gerado pelo SDK para o servidor embutido | não gera: passe o `ssl.SSLContext` do seu certificado ao `WebhookReceiver` |
| `TranscriptionApi(url, sl_host=, sl_port=, sl_username=, sl_password=)` | `auth=SLTokenProvider("https://sl:porta", usuario, senha)` |
| `sl_token=...` | `token=...` ou variável `TRD_TOKEN` |
| `username`/`password` (HTTP Basic direto na API) | **removido**: a API v3 só aceita o token Bearer |
| respostas `requests.Response` (`r.json()["job"]["id"]`) | modelos (`job.id`, `result.segments[0].alternatives[0].text`) |
| `requests.HTTPError` | exceções tipadas (`TRDNotFoundError`, `TRDValidationError`...) |
| `api.query(...)` | `query_jobs(...)` e `query_results(...)` |
| `api.webhook_validate(host, port, token, crt)` | `webhook_validate(url, token=..., crt=...)` |
| dependências: pika, pymongo, flask, gevent, tqdm, cryptography, soundfile | `httpx` e `pydantic` |
| Python 3.12 | Python 3.12 a 3.15 |

## Exemplo

Antes:

```python
from cpqdtrd import TranscriptionClient

client = TranscriptionClient(url="https://trd.exemplo.com/trd/v3", webhook_port=8443,
                             sl_host="sl.exemplo.com", sl_port=8443,
                             sl_username="usuario", sl_password="senha")
job_id, result = client.transcribe("audio.wav", config=["recognition.tasks=emotion"])
```

Depois:

```python
from cpqd.trd.sdk import SLTokenProvider, TranscriptionClient

auth = SLTokenProvider("https://sl.exemplo.com:8443", "usuario", "senha")
with TranscriptionClient("https://trd.exemplo.com/trd/v3", auth=auth) as client:
    with open("audio.wav", "rb") as f:
        job = client.create_job(file=f, config={"recognition": {"tasks": ["emotion"]}})
    result = client.wait_for_result(job.id)
```

A config passa a ser o JSON da v3 (dicionário), não a lista `chave=valor`.
