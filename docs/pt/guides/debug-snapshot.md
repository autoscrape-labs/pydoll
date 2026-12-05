# Snapshots de depuração

Quando um site muda e uma automação quebra, a falha costuma ser difícil de reproduzir. O decorador `@debug_snapshot` salva o traceback, o tráfego de rede e uma cópia da página no momento em que uma função lança uma exceção.

## Capture uma falha

Decore uma função que recebe uma aba. Se ela lançar uma exceção, um snapshot é gravado e a mesma exceção é lançada novamente. Se ela terminar com sucesso, nada é gravado.

=== "Sync"

    ```python
    from pydoll.sync import Chrome
    from pydoll.decorators import debug_snapshot

    @debug_snapshot(output_dir='failures')
    def read_heading(tab):
        tab.go_to('https://example.com')
        return tab.find(id='missing', timeout=5).text()

    def main():
        with Chrome() as browser:
            tab = browser.start()
            read_heading(tab)

    main()
    ```

=== "Async"

    ```python
    import asyncio

    from pydoll import Chrome
    from pydoll.decorators import debug_snapshot


    @debug_snapshot(output_dir='failures')
    async def read_heading(tab):
        await tab.go_to('https://example.com')
        heading = await tab.find(id='missing', timeout=5)
        return await heading.text()


    async def main():
        async with Chrome() as browser:
            tab = await browser.start()
            await read_heading(tab)

    asyncio.run(main())
    ```

## O que o snapshot contém

Cada falha cria sua própria pasta, nomeada com a função e o horário em UTC:

```text
failures/
└── read_heading-20260101T120000000000Z-1a2b3c/
    ├── traceback.log
    ├── network.har
    └── bundle.zip
```

- `traceback.log`: o traceback completo da exceção.
- `network.har`: as requisições feitas enquanto a função rodava. Importe o arquivo na aba Network do Chrome DevTools.
- `bundle.zip`: a página e seus recursos no momento da falha. Extraia e abra `index.html`.

Cada arquivo é coletado separadamente. Se o navegador travou ou uma etapa passar de `timeout`, o arquivo pode faltar ou ficar incompleto, um aviso é registrado no log, e a exceção lançada continua sendo a sua.

## Como a aba é encontrada

O decorador usa o primeiro argumento que for uma `Tab`. Se não houver, usa o atributo `tab` do primeiro argumento, o que atende métodos:

```python
class Checkout:
    def __init__(self, tab):
        self.tab = tab

    @debug_snapshot()
    async def pay(self):
        ...
```

Uma chamada sem aba lança `TypeError` antes de a função rodar. Funções `async def` precisam da `Tab` assíncrona, e funções comuns precisam da `Tab` de `pydoll.sync`.

## Escolha o que capturar

`exceptions` limita quais erros geram um snapshot, `bundle=False` pula a cópia da página e `timeout` define o máximo de segundos para cada etapa da coleta.

```python
from pydoll.exceptions import ElementNotFound, WaitElementTimeout

@debug_snapshot(
    exceptions=[ElementNotFound, WaitElementTimeout],
    bundle=False,
    timeout=10,
)
async def checkout(tab):
    ...
```

## Combine com retry

A ordem dos decoradores define quantos snapshots você recebe. Com `@retry` por fora, cada tentativa que falha grava um:

```python
from pydoll.decorators import debug_snapshot, retry

@retry(max_retries=3)
@debug_snapshot()
async def checkout(tab):
    ...
```

Com `@debug_snapshot` por fora, apenas a falha final grava um.

## Proteja dados sensíveis

!!! warning "Um snapshot pode conter credenciais"
    Por padrão, o `network.har` tem os headers `Authorization`, `Proxy-Authorization`, `Cookie` e `Set-Cookie` e os valores de cookies substituídos por `[REDACTED]`. Nada mais é mascarado: URLs e query strings, corpos de requisições e respostas (incluindo senhas enviadas), outros headers, o traceback e todo o `bundle.zip` são salvos como estão. Revise o snapshot antes de compartilhar e mantenha a pasta fora do controle de versão. `redact=False` mantém também os headers de credenciais e os cookies.

## Limitações

- O tráfego de rede é gravado em toda chamada, inclusive nas bem-sucedidas, e fica em memória até a função retornar.
- Apenas a aba encontrada é gravada.
- Evite rodar duas gravações ao mesmo tempo na mesma aba: a que habilitou os eventos de rede os desabilita ao terminar.
- Funções geradoras não são suportadas.

## Próximos passos

- [Gravação de HAR](network-recording.md): grave o tráfego sem esperar por uma falha.
- [Repetição](retrying.md): repita passos instáveis.
- [Capturas de tela e PDFs](screenshots-and-pdfs.md): salve a página quando quiser.
