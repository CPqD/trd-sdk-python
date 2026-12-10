# SDK Python do CPqD Transcrição de Diálogos (TRD)

`cpqd-trd-sdk` é o SDK Python da API v3 do CPqD Transcrição de Diálogos:

- cliente síncrono (`TranscriptionClient`) e assíncrono (`AsyncTranscriptionClient`), com os mesmos métodos;
- espera do resultado por consulta periódica, sem precisar abrir porta para a API chegar até você;
- token fixo, token obtido no servidor de licença (com renovação automática) ou um provedor seu;
- respostas em modelos pydantic tolerantes a campos novos;
- erros tipados;
- ferramentas para receber o webhook do resultado.

Depende só de `httpx` e `pydantic`. Python 3.12 a 3.15.

> [English](README.md) | Vindo do `cpqdtrd` 1.x? Veja o [guia de migração](docs/MIGRACAO-1x.pt-BR.md). Os dois pacotes
> têm nomes diferentes e podem ficar instalados juntos durante a migração.

## Instalação

```shell
pip install cpqd-trd-sdk
```

Antes da publicação no PyPI, instale pela tag do GitHub:

```shell
pip install "cpqd-trd-sdk @ git+https://github.com/CPqD/trd-sdk-python.git@v2.0.0a1"
```

## Uso

`base_url` inclui o prefixo da v3. O token vem do parâmetro `token`, de um provedor
(`auth`) ou da variável de ambiente `TRD_TOKEN`.

```python
# runnable-example
from cpqd.trd.sdk import TranscriptionClient

with TranscriptionClient("https://trd.exemplo.com/trd/v3") as client:  # token em TRD_TOKEN
    with open("audio.wav", "rb") as f:
        job = client.create_job(file=f, config={"recognition": {"tasks": ["emotion"]}})
    result = client.wait_for_result(job.id, timeout=600)
    for segment in result.segments:
        text = segment.alternatives[0].text if segment.alternatives else ""
        print(segment.start, segment.end, segment.speaker, text)
```

Áudio por URL (a API baixa o arquivo; `auth_headers` vão no download):

```python
# runnable-example
from cpqd.trd.sdk import TranscriptionClient

with TranscriptionClient("https://trd.exemplo.com/trd/v3", token="...") as client:
    job = client.create_job(
        url="https://arquivos.exemplo.com/audio.wav",
        auth_headers={"Authorization": "Basic ..."},
        tag="lote-12",
    )
    print(job.id, job.status)
```

### Cliente assíncrono

A mesma superfície, com `await`. Serve para acompanhar muitos jobs ao mesmo tempo sem uma
thread por job:

```python
# runnable-example
import asyncio

from cpqd.trd.sdk import AsyncTranscriptionClient


async def transcrever(arquivos: list[str]) -> None:
    async with AsyncTranscriptionClient("https://trd.exemplo.com/trd/v3") as client:

        async def um(caminho: str):
            with open(caminho, "rb") as f:
                job = await client.create_job(file=f)
            return await client.wait_for_result(job.id, timeout=600)

        for result in await asyncio.gather(*(um(a) for a in arquivos)):
            print(result.job.id, len(result.segments))


asyncio.run(transcrever(["audio.wav", "audio.wav"]))
```

### Consultas

```python
# runnable-example
from datetime import UTC, datetime

from cpqd.trd.sdk import JobStatus, TranscriptionClient

with TranscriptionClient("https://trd.exemplo.com/trd/v3") as client:
    for job in client.iter_jobs(tag="lote-12"):  # todas as páginas
        print(job.id, job.status)
    page = client.query_jobs(
        status=[JobStatus.FAILED], start_date=datetime(2026, 12, 1, tzinfo=UTC)
    )
    results = client.query_results(tag=["lote-12"])  # resultados com os segmentos
    csv = client.get_result_csv(page.results[0].job.id)
    client.delete_job(page.results[0].job.id)
```

## Autenticação

| Forma | Uso |
|---|---|
| `token="..."` ou a variável `TRD_TOKEN` | um token já obtido |
| `auth=SLTokenProvider(url, usuario, senha)` | o SDK obtém o token no servidor de licença e renova antes de vencer |
| `auth=<seu provedor>` | qualquer objeto com `get_token()` e `invalidate(token)` |

```python
# runnable-example
from cpqd.trd.sdk import SLTokenProvider, TranscriptionClient

auth = SLTokenProvider("https://sl.exemplo.com:8443", "usuario", "senha")
with TranscriptionClient("https://trd.exemplo.com/trd/v3", auth=auth) as client:
    print(client.list_jobs(limit=10).results)
```

Quando a API recusa o token (403 `Invalid token`, ou 401 de um gateway), o cliente pede
outro ao provedor e repete a requisição uma vez. O token e a senha não aparecem em
`repr`, log ou mensagem de erro.

## Erros

Todas as exceções derivam de `TRDError`; as respostas de erro da API, de `TRDAPIError`
(`status_code`, `message`, `body`).

| Exceção | Quando |
|---|---|
| `TRDAuthError` | token recusado |
| `TRDPermissionError` | recurso desligado na licença (403) |
| `TRDNotFoundError` | job inexistente (404) |
| `TRDConflictError` | 409 |
| `TRDPayloadTooLargeError` | arquivo grande demais ou limite de minutos (413) |
| `TRDValidationError` | pedido recusado pela validação (422); detalhes em `errors` |
| `TRDRateLimitError`, `TRDOverloadedError` | 429 e 503; espera sugerida em `retry_after` |
| `TRDConnectionError` | falha de rede depois das novas tentativas |
| `TRDTimeoutError` | `wait_for_result` passou do prazo |
| `TRDJobNotCompletedError` | o job terminou FAILED, STOPPED ou DELETED (`failure_reason`, `failure_code`) |

Leituras e exclusões são repetidas sozinhas em falha de rede, 429, 502, 503 e 504
(`retries`, padrão 3), respeitando o `Retry-After`. `delete_job` também repete o 409 que a
API devolve enquanto a cobrança do job está pendente. **`create_job` nunca é repetido pelo
SDK**: repetir poderia criar o job duas vezes.

```python
# runnable-example
from cpqd.trd.sdk import TranscriptionClient, TRDOverloadedError

with TranscriptionClient("https://trd.exemplo.com/trd/v3") as client:
    try:
        job = client.create_job(file=open("audio.wav", "rb"))
    except TRDOverloadedError as exc:
        print("fila cheia; tentar de novo em", exc.retry_after, "s")
```

## Webhook

O polling (`wait_for_result`) é o jeito mais simples de obter o resultado e funciona
atrás de NAT. Use o webhook quando o seu serviço puder receber chamadas HTTPS da API e
você preferir não consultar: quando o job termina (COMPLETED ou FAILED), a API envia
`POST {callback_url}/{job_id}` com o mesmo corpo do `get_result` mais o `token` que você
cadastrou.

### Como funciona

1. **Cadastre um token** para a URL com `webhook_validate`, uma vez, quando o seu
   serviço sobe. A API primeiro confere se alcança a URL; só então grava o token (e o
   certificado, se você enviar). Se não alcançar, a chamada devolve `reachable=False` e
   **nada é gravado**: as entregas vão sem token. O cadastro é por licença e por
   `host:porta` (não por caminho): todas as URLs no mesmo host e porta compartilham um
   token, e cadastrar de novo substitui o anterior.
2. **Teste a entrega** com `webhook_test` (opcional): a API envia um resultado de
   exemplo (tag `webhook-test`) para a sua URL pelo mesmo caminho de um job real
   (token, certificado, firewall, o seu handler) e conta o que aconteceu. Não existe
   no TRD 3.14, que responde 404.
3. **Crie os jobs** com `callback_urls` (até 12 URLs, só HTTPS).
4. **Receba** o resultado no seu serviço e confira com `parse_webhook`.

O que o seu endpoint precisa tratar:

- **Responda 2xx rápido** e processe depois. Qualquer outra resposta (inclusive 3xx: a
  API não segue redirecionamento), ou nenhuma resposta em 120 s, é uma tentativa que
  falhou.
- **Novas tentativas:** até 12, com até 2 minutos entre elas. Depois da última, a API
  grava a falha em `callback_failure_reason` do job (por exemplo
  `https://meu-host.exemplo.com/trd: http_500`). O resultado continua disponível em
  `get_result`: mantenha o polling como alternativa.
- **O mesmo resultado pode chegar mais de uma vez:** trate pelo `job.id`.
- **Jobs FAILED também disparam o webhook:** confira `payload.job.status`.
- **Segurança:** o token é um segredo compartilhado enviado no corpo (não há
  assinatura). Gere um token longo e aleatório (`secrets.token_urlsafe(32)`), não o
  registre em log e use HTTPS. Com certificado autoassinado, cadastre o PEM em `crt`: a
  API passa a aceitar só esse certificado para o seu host.

### Cadastro e criação dos jobs

```python
# runnable-example
import secrets

from cpqd.trd.sdk import TranscriptionClient

CALLBACK_URL = "https://meu-host.exemplo.com/trd"  # endereço público que a API alcança
WEBHOOK_TOKEN = secrets.token_urlsafe(32)  # na prática, leia do seu cofre de segredos

with TranscriptionClient("https://trd.exemplo.com/trd/v3") as client:
    # uma vez, quando o serviço sobe (crt="-----BEGIN CERTIFICATE-----..." se autoassinado)
    if not client.webhook_validate(CALLBACK_URL, token=WEBHOOK_TOKEN).reachable:
        print("a API não alcança a URL: token não cadastrado; confira o firewall")
    test = client.webhook_test(CALLBACK_URL)  # opcional; 404 no TRD 3.14
    print("entrega de teste:", test.outcome, test.status_code)

    with open("audio.wav", "rb") as f:
        job = client.create_job(file=f, callback_urls=[CALLBACK_URL])
    print(job.id, "resultado vai para", f"{CALLBACK_URL}/{job.id}")
```

### Recebendo no seu serviço

Com FastAPI (qualquer framework serve: `parse_webhook` recebe o corpo bruto):

```python
import os
import queue

from fastapi import FastAPI, HTTPException, Request

from cpqd.trd.sdk import JobStatus, TRDWebhookTokenError
from cpqd.trd.sdk.webhook import parse_webhook

app = FastAPI()
WEBHOOK_TOKEN = os.environ["TRD_WEBHOOK_TOKEN"]
results: queue.Queue = queue.Queue()  # processada por um worker seu
seen: set[str] = set()  # em produção, uma tabela ou cache compartilhado pelas instâncias


@app.post("/trd/{job_id}")
async def trd_result(job_id: str, request: Request) -> dict:
    try:
        payload = parse_webhook(await request.body(), expected_token=WEBHOOK_TOKEN)
    except TRDWebhookTokenError:
        raise HTTPException(401) from None  # não veio do TRD
    except ValueError:
        raise HTTPException(400) from None  # não é um resultado válido
    if payload.job.id != job_id or payload.job.tag == "webhook-test":
        return {}  # exemplo do webhook_test, ou URL divergente: nada a fazer
    if payload.job.id in seen:
        return {}  # entrega repetida
    seen.add(payload.job.id)
    if payload.job.status is JobStatus.FAILED:
        print("job falhou:", payload.job.failure_code, payload.job.failure_reason)
    else:
        results.put(payload)  # responde agora, processa depois
    return {}
```

### Recebendo em testes e scripts

O `WebhookReceiver` sobe um servidor pequeno numa thread (só biblioteca padrão) e
permite esperar o resultado de um job. Para HTTPS, passe o `ssl.SSLContext` do seu
certificado: o SDK não gera certificado.

```python
import ssl

from cpqd.trd.sdk import TranscriptionClient
from cpqd.trd.sdk.webhook import WebhookReceiver

tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
tls.load_cert_chain("server.crt", "server.key")
token = "um-token-longo-e-aleatorio"
public_url = "https://meu-host.exemplo.com:8443"  # onde a API alcança esta máquina

with (
    TranscriptionClient("https://trd.exemplo.com/trd/v3") as client,
    WebhookReceiver("0.0.0.0", 8443, expected_token=token, ssl_context=tls) as receiver,
):
    with open("server.crt") as crt:
        client.webhook_validate(public_url, token=token, crt=crt.read())
    with open("audio.wav", "rb") as f:
        job = client.create_job(file=f, callback_urls=[public_url])
    payload = receiver.wait(job.id, timeout=600)
    print(payload.job.status, len(payload.segments))
```

## Desenvolvimento

```shell
uv run --extra test pytest
uv run ruff format --check . && uv run ruff check . && uv run ty check src
```

Os testes usam respostas reais da v3 em `tests/fixtures/v3/`, gravadas pelo teste
`apps/transcription-api/tests/api/test_sdk_fixtures.py` do repositório do TRD
(`UPDATE_SDK_FIXTURES=1`; o script `tests/fixtures/split_fixtures.py` grava um arquivo por
resposta).

## Licença

Apache 2.0.
