# 调试快照

当网站发生变化、自动化脚本出错时，故障往往很难复现。`@debug_snapshot` 装饰器会在函数抛出异常的那一刻保存 traceback、网络流量和页面副本。

## 捕获一次故障

装饰一个接收标签页的函数。如果它抛出异常，就会写出一份快照，并重新抛出同一个异常。如果执行成功，则不写任何文件。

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

## 快照包含什么

每次故障都会创建独立的文件夹，以函数名和 UTC 时间命名：

```text
failures/
└── read_heading-20260101T120000000000Z-1a2b3c/
    ├── traceback.log
    ├── network.har
    └── bundle.zip
```

- `traceback.log`：完整的异常 traceback。
- `network.har`：函数运行期间发出的请求。可在 Chrome DevTools 的 Network 面板中导入。
- `bundle.zip`：故障发生时的页面及其资源。解压后打开 `index.html`。

每个文件单独收集。如果浏览器已崩溃，或某一步超过了 `timeout`，对应文件可能缺失或不完整，日志中会记录警告，而抛出的仍然是你原来的异常。

## 如何找到标签页

装饰器使用第一个类型为 `Tab` 的参数。如果没有，则使用第一个参数的 `tab` 属性，因此也适用于方法：

```python
class Checkout:
    def __init__(self, tab):
        self.tab = tab

    @debug_snapshot()
    async def pay(self):
        ...
```

调用时如果没有标签页，会在函数运行前抛出 `TypeError`。`async def` 函数需要异步的 `Tab`，普通函数需要 `pydoll.sync` 中的 `Tab`。

## 选择捕获内容

`exceptions` 限定哪些错误会生成快照，`bundle=False` 跳过页面副本，`timeout` 设置每个收集步骤的最长秒数。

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

## 与 retry 组合

装饰器的顺序决定快照的数量。当 `@retry` 在外层时，每次失败的尝试都会写出一份：

```python
from pydoll.decorators import debug_snapshot, retry

@retry(max_retries=3)
@debug_snapshot()
async def checkout(tab):
    ...
```

当 `@debug_snapshot` 在外层时，只有最终的失败会写出一份。

## 保护敏感数据

!!! warning "快照可能包含凭据"
    默认情况下，`network.har` 中的 `Authorization`、`Proxy-Authorization`、`Cookie` 和 `Set-Cookie` header 以及 cookie 值会被替换为 `[REDACTED]`。除此之外不做任何掩码处理：URL 和查询字符串、请求与响应体（包括提交的密码）、其他 header、traceback 以及整个 `bundle.zip` 都按原样保存。分享快照前请先检查，并且不要把该文件夹提交到版本控制。`redact=False` 会连凭据 header 和 cookie 一起保留。

## 限制

- 每次调用（包括成功的调用）都会录制网络流量，并保存在内存中直到函数返回。
- 只录制找到的那个标签页。
- 避免在同一标签页上并发运行两个录制：开启网络事件的那一个在结束时会将其关闭。
- 不支持生成器函数。

## 下一步

- [HAR 录制](network-recording.md)：无需等到故障即可录制流量。
- [重试](retrying.md)：重试不稳定的步骤。
- [截图与 PDF](screenshots-and-pdfs.md)：按需保存页面。
