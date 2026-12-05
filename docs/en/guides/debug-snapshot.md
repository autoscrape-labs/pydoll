# Debug snapshots

When a site changes and an automation breaks, the failure is often hard to reproduce. The `@debug_snapshot` decorator saves the traceback, the network traffic and a copy of the page at the moment a function raises.

## Capture a failure

Decorate a function that receives a tab. If it raises, a snapshot is written and the same exception is raised again. If it succeeds, nothing is written.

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

## What the snapshot contains

Each failure creates its own folder, named after the function and the time in UTC:

```text
failures/
└── read_heading-20260101T120000000000Z-1a2b3c/
    ├── traceback.log
    ├── network.har
    └── bundle.zip
```

- `traceback.log`: the full exception traceback.
- `network.har`: the requests made while the function ran. Import it in the Network tab of Chrome DevTools.
- `bundle.zip`: the page and its assets at the moment of the failure. Extract it and open `index.html`.

Each file is collected on its own. If the browser crashed or a step takes longer than `timeout`, that file may be missing or incomplete, a warning is logged, and your exception is still the one raised.

## How the tab is found

The decorator uses the first argument that is a `Tab`. If there is none, it uses the `tab` attribute of the first argument, which covers methods:

```python
class Checkout:
    def __init__(self, tab):
        self.tab = tab

    @debug_snapshot()
    async def pay(self):
        ...
```

A call without a tab raises `TypeError` before the function runs. `async def` functions need the async `Tab`, and plain functions need the one from `pydoll.sync`.

## Choose what is captured

`exceptions` limits which errors produce a snapshot, `bundle=False` skips the page copy, and `timeout` sets the maximum seconds for each collection step.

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

## Combine with retry

The order of the decorators decides how many snapshots you get. With `@retry` on the outside, every failed attempt writes one:

```python
from pydoll.decorators import debug_snapshot, retry

@retry(max_retries=3)
@debug_snapshot()
async def checkout(tab):
    ...
```

With `@debug_snapshot` on the outside, only the final failure writes one.

## Protect sensitive data

!!! warning "A snapshot can contain credentials"
    By default `network.har` has the `Authorization`, `Proxy-Authorization`, `Cookie` and `Set-Cookie` headers and the cookie values replaced with `[REDACTED]`. Nothing else is masked: URLs and query strings, request and response bodies (including submitted passwords), other headers, the traceback and the whole `bundle.zip` are saved as they are. Review a snapshot before sharing it, and keep the folder out of version control. `redact=False` also keeps the credential headers and cookies.

## Limitations

- Network traffic is recorded on every call, including the successful ones, and is held in memory until the function returns.
- Only the tab that was found is recorded.
- Avoid running two recordings on the same tab concurrently: the one that enabled network events disables them when it ends.
- Generator functions are not supported.

## What's next

- [HAR recording](network-recording.md): record traffic without waiting for a failure.
- [Retrying](retrying.md): retry flaky steps.
- [Screenshots and PDFs](screenshots-and-pdfs.md): save the page on demand.
