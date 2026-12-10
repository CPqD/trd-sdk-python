# SDK Python do CPqD Transcrição de Diálogos (TRD)

`cpqd-trd-sdk` é o SDK Python da API v3 do CPqD Transcrição de Diálogos:

- cliente síncrono (`TranscriptionClient`) e assíncrono (`AsyncTranscriptionClient`), com os mesmos métodos;
- espera do resultado por consulta periódica, sem precisar abrir porta para a API chegar até você;
- token fixo, token obtido no servidor de licença (com renovação automática) ou um provedor seu;
- respostas em modelos pydantic tolerantes a campos novos;
- erros tipados;
- ferramentas para receber o webhook do resultado, com conferência da assinatura (Standard Webhooks).

Depende só de `httpx` e `pydantic`. Python 3.12 a 3.15.

> [English](README.md) | Vindo do `cpqdtrd` 1.x? Veja o [guia de migração](docs/MIGRACAO-1x.pt-BR.md). Os dois pacotes
> têm nomes diferentes e podem ficar instalados juntos durante a migração.

## Instalação

```shell
pip install cpqd-trd-sdk
```

Antes da publicação no PyPI, instale pela tag do GitHub:

```shell
pip install "cpqd-trd-sdk @ git+https://github.com/CPqD/trd-sdk-python.git@v2.0.0a2"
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

Áudio por URL (a API baixa o arquivo; `auth_headers` vão no download). Para a API
conferir o arquivo baixado, passe o MD5 dele em `content_md5="<hex>"` (`content_md5=True`
calcula sozinho só com `file`):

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
| `TRDNotFoundError` | job ou destino de webhook inexistente (404) |
| `TRDConflictError` | 409 (cobrança do job ainda pendente; destino de webhook que já tem chave) |
| `TRDPayloadTooLargeError` | arquivo grande demais ou limite de minutos (413) |
| `TRDValidationError` | pedido recusado pela validação (422); detalhes em `errors` |
| `TRDRateLimitError`, `TRDOverloadedError` | 429 e 503; espera sugerida em `retry_after` (o 503 `webhook signing not configured` é um `TRDAPIError` simples: configuração do servidor, esperar não resolve) |
| `TRDConnectionError` | falha de rede depois das novas tentativas |
| `TRDTimeoutError` | `wait_for_result` passou do prazo |
| `TRDJobNotCompletedError` | o job terminou FAILED, STOPPED ou DELETED (`failure_reason`, `failure_code`) |
| `TRDWebhookTokenError`, `TRDWebhookSignatureError` | webhook recebido com token errado ou assinatura inválida |

Leituras e exclusões são repetidas sozinhas em falha de rede, 429, 502, 503 e 504
(`retries`, padrão 3), respeitando o `Retry-After`. `delete_job` também repete o 409 que a
API devolve enquanto a cobrança do job está pendente, com um prazo próprio
(`delete_conflict_timeout`, padrão 30 s de espera, 0 desliga), independente de `retries`.
**`create_job` nunca é repetido pelo SDK**: repetir poderia criar o job duas vezes.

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
- **Segurança:** o token é um segredo compartilhado enviado no corpo. Gere um token
  longo e aleatório (`secrets.token_urlsafe(32)`), não o registre em log e use HTTPS.
  Com certificado autoassinado, cadastre o PEM em `crt`: a API passa a aceitar só esse
  certificado para o seu host. Melhor ainda: use o [webhook assinado](#webhook-assinado).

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

### Webhook assinado

Um destino cadastrado com `webhook_endpoint_create` ganha uma chave de assinatura
(`whsec_...`) gerada pelo TRD, e toda entrega para ele vai assinada no formato
[Standard Webhooks](https://www.standardwebhooks.com/) v1:

> **Versão do servidor.** O webhook assinado precisa de uma versão do TRD posterior à 3.14.
> No TRD 3.14 os métodos `webhook_endpoint*` levantam `TRDNotFoundError` (404) e as
> entregas chegam sem os cabeçalhos de assinatura: `parse_webhook(secret=...)` levanta
> `TRDWebhookSignatureError` e `WebhookReceiver(secret=...)` responde 401 a toda entrega.
> Enquanto o seu servidor não tiver suporte, receba sem `secret` (só com o token).

| Cabeçalho | Valor |
|---|---|
| `webhook-id` | o id do job, igual em todas as tentativas: deduplique por ele |
| `webhook-timestamp` | segundos Unix da tentativa |
| `webhook-signature` | `v1,<base64 do HMAC-SHA256>` de `{id}.{timestamp}.{corpo cru}`; duas, separadas por espaço, durante uma troca de chave |

O destino é por licença e `host:porta`, como no `webhook_validate`; um destino
cadastrado por lá e sem chave ganha uma, mantendo token e certificado. Durante a v3 o
corpo continua levando o `token` que você cadastrou, então dá para conferir os dois.

**A chave só aparece uma vez**, na resposta de `webhook_endpoint_create` e de
`webhook_secret_rotate`: guarde-a no seu cofre de segredos na hora.

```python
# runnable-example
from datetime import timedelta

from cpqd.trd.sdk import TranscriptionClient

CALLBACK_URL = "https://meu-host.exemplo.com/trd"

with TranscriptionClient("https://trd.exemplo.com/trd/v3") as client:
    created = client.webhook_endpoint_create(CALLBACK_URL)  # TRDConflictError se já tem
    print("guarde agora:", created.id, created.secret[:6] + "...")
    print(client.webhook_endpoint_test(created.id).outcome)  # entrega de exemplo assinada
    for endpoint in client.webhook_endpoints():
        print(endpoint.id, endpoint.url, endpoint.signed, endpoint.token_set)

    # depois: chave nova; a anterior ainda assina por um dia (0 se vazou)
    rotated = client.webhook_secret_rotate(created.id, expire_previous_after=timedelta(days=1))
    print("chave antiga vale até", rotated.previous_expires_at)
    # client.webhook_endpoint_delete(created.id) -> entregas sem assinatura e sem token
```

Confira a assinatura com `parse_webhook(corpo, cabeçalhos, secret=...)`. Ele confere os
cabeçalhos **antes** de ler o corpo (entrega sem assinatura ou adulterada levanta
`TRDWebhookSignatureError`), recusa timestamp a mais de `tolerance` segundos (300) de
agora e devolve o payload com `payload.webhook_id`. A assinatura cobre os bytes como
foram enviados: passe o corpo **cru** (`await request.body()`), nunca um JSON
re-serializado. Durante a sua troca de chave, passe as duas (`secret=[nova, antiga]`).
`verify_signature` faz só a conferência e devolve o `webhook-id`.

```python
import os

from fastapi import FastAPI, HTTPException, Request

from cpqd.trd.sdk import TRDWebhookSignatureError, TRDWebhookTokenError
from cpqd.trd.sdk.webhook import parse_webhook

app = FastAPI()
WEBHOOK_SECRET = os.environ["TRD_WEBHOOK_SECRET"]  # whsec_..., do seu cofre de segredos
WEBHOOK_TOKEN = os.environ["TRD_WEBHOOK_TOKEN"]
seen: set[str] = set()  # em produção, uma tabela ou cache compartilhado pelas instâncias


@app.post("/trd/{job_id}")
async def trd_result(job_id: str, request: Request) -> dict:
    try:
        payload = parse_webhook(
            await request.body(),  # corpo cru: a assinatura cobre estes bytes
            request.headers,
            secret=WEBHOOK_SECRET,
            expected_token=WEBHOOK_TOKEN,  # opcional: o token ainda vem na v3
        )
    except (TRDWebhookSignatureError, TRDWebhookTokenError):
        raise HTTPException(401) from None
    except ValueError:
        raise HTTPException(400) from None
    if payload.webhook_id in seen:
        return {}  # entrega repetida (mesmo webhook-id em todas as tentativas)
    seen.add(payload.webhook_id)
    ...  # responde agora, processa depois
    return {}
```

O `WebhookReceiver` também confere: com `secret=...`, entrega sem assinatura válida
recebe 401 e não é registrada.

```python
from cpqd.trd.sdk.webhook import WebhookReceiver

with WebhookReceiver("0.0.0.0", 8443, secret="whsec_...", ssl_context=tls) as receiver:
    payload = receiver.wait(job.id, timeout=600)
    print(payload.webhook_id, payload.job.status)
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
