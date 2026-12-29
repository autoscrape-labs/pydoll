# 浏览器选项

`ChromiumOptions` 是你在启动浏览器之前配置的对象。它保存命令行 flag、要运行的浏览器二进制文件、超时设置，以及一小组便捷设置。你构建一个这样的对象，把它传给 `Chrome` 或 `Edge`，然后启动。

## 配置并启动

创建一个 `ChromiumOptions`，设置你需要的项，然后把它交给浏览器：

=== "Sync"

    ```python
    from pydoll.sync import Chrome, ChromiumOptions

    def main():
        options = ChromiumOptions()
        options.headless = True
        options.add_argument('--window-size=1920,1080')

        with Chrome(options=options) as browser:
            tab = browser.start()
            tab.go_to('https://quotes.toscrape.com')

    main()
    ```

=== "Async"

    ```python
    import asyncio

    from pydoll import Chrome, ChromiumOptions


    async def main():
        options = ChromiumOptions()
        options.headless = True
        options.add_argument('--window-size=1920,1080')

        async with Chrome(options=options) as browser:
            tab = await browser.start()
            await tab.go_to('https://quotes.toscrape.com')

    asyncio.run(main())
    ```

同一个 options 对象也适用于 Edge；把 `Chrome` 换成导入 `Edge` 即可。

## 添加命令行 flag

Chromium 接受数百个命令行开关。用 `add_argument()` 传入其中任何一个，用 `remove_argument()` 撤回某个，用 `arguments` 读取当前列表。

```python
options = ChromiumOptions()

options.add_argument('--window-size=1920,1080')
options.add_argument('--disable-gpu')
options.add_argument('--start-maximized')

options.remove_argument('--start-maximized')
print(options.arguments)
```

完整的开关列表见 Peter Beverloo 的 [Chromium 命令行开关](https://peter.sh/experiments/chromium-command-line-switches/)。几个经常用到的：`--window-size=W,H` 用于固定视口，`--disable-gpu` 用于没有 GPU 的机器，以及下面的 Docker 组合。

!!! note "不要自己设置调试端口"
    Pydoll 在内部管理 `--remote-debugging-port`。传入你自己的 `--remote-debugging-port` 会与它冲突。

## 以 headless 运行

设置 `headless` 可以在没有可见窗口的情况下运行，这正是你在服务器或 CI 上想要的：

```python
options = ChromiumOptions()
options.headless = True   # 添加 --headless flag
```

!!! warning "headless 是可被检测的"
    headless Chrome 泄露的不止一个 flag：它通过软件光栅器渲染 WebGL、不暴露任何 PDF 插件，还会报告不同的屏幕指标。反机器人系统会检查所有这些。设置 User-Agent 并不能把它藏起来。如果你要自动化那些会对抗机器人的站点，要么以有头模式运行，要么用 [Fingerprint 注入](../stealth/fingerprint-injection.md) 中和这些 headless 信号。

## 使用不同的浏览器构建

把 `binary_location` 指向任意 Chromium 构建（Beta、Canary、Chromium、Brave），而不是系统默认的那个：

```python
options = ChromiumOptions()
options.binary_location = '/Applications/Google Chrome Canary.app/Contents/MacOS/Google Chrome Canary'
```

## 为启动预留更长等待时间

`start_timeout` 是 Pydoll 在放弃之前等待浏览器启动的秒数。放弃时，`FailedToStartBrowser` 错误会说明进程是已经退出（附带退出码）还是一直没有在端口上应答，并带上浏览器写到 stderr 的最后几行，Chrome 正是在那里解释配置文件被锁或缺少库之类的问题。在慢机器或重型配置文件上把超时调高：

```python
options = ChromiumOptions()
options.start_timeout = 20   # 秒，默认 10
```

## 限制 CDP 消息的大小

`max_message_size` 是 Pydoll 在任何一条连接上（浏览器的连接、每个标签页的连接以及每个 iframe 的连接）从浏览器接收的最大消息字节数。有些消息的大小由页面决定。POST 请求体会出现在 `Network.requestWillBeSent` 和 `Fetch.requestPaused` 里，WebSocket 帧会出现在 `Network.webSocketFrameReceived` 里，所以在开启网络事件或请求拦截时，页面可以发出几十兆字节的消息。超过限制的消息会关闭那条连接，正在等待它的命令会抛出 `WebSocketConnectionClosed`，错误信息中会写明这个限制。下一条命令会打开新的连接。

默认值是 256 MiB。在开启网络事件浏览不可信的页面时，把它调低。当整页截图或响应体比这更大时，把它调高，或者设为 `None` 取消限制：

```python
options = ChromiumOptions()
options.max_message_size = 32 * 1024 * 1024   # 字节，默认 256 MiB
```

## 选择导航何时算完成

标签页继承浏览器的 `page_load_state`。默认值 `COMPLETE` 会等待窗口触发 `load` 事件。选择 `INTERACTIVE` 时，页面触发 `DOMContentLoaded` 就会返回，此时图片等资源可能仍在加载。

```python
from pydoll.constants import PageLoadState

options = ChromiumOptions()
options.page_load_state = PageLoadState.INTERACTIVE
```

设置 `tab.page_load_state` 可以单独控制一个标签页。`go_to()`、`refresh()` 和 `expect_navigation()` 都使用开始等待时的设置。将它设回 `None` 后，标签页会重新跟随浏览器的当前设置。

```python
tab.page_load_state = PageLoadState.COMPLETE
await tab.go_to(url)
tab.page_load_state = None
```

自定义监听器可以读取只读属性 `tab.page_load_event` 获取相应的 CDP 事件。`PageLoadState.LOADING` 没有对应的加载完成事件，导航等待获取该事件时会抛出 `ValueError`。

## 设置下载文件夹和语言

两个辅助方法覆盖了最常见的偏好设置，无需触碰原始的偏好设置字典：

```python
options = ChromiumOptions()
options.set_default_download_directory('/home/user/downloads')
options.set_accept_languages('en-US,en;q=0.9')
```

要设置 Chromium 偏好设置中更深的项，请看 [浏览器偏好设置](browser-preferences.md)。

## 让浏览器安静下来

一组布尔属性可以关掉那些妨碍自动化的打扰：

```python
options = ChromiumOptions()
options.block_popups = True
options.block_notifications = True
options.password_manager_enabled = False
options.prompt_for_download = False
options.allow_automatic_downloads = True
options.open_pdf_externally = True   # 下载 PDF 而不是打开查看器
```

## 防范 WebRTC IP 泄露

即便在 proxy 后面，WebRTC 也可能暴露你的真实 IP。`webrtc_leak_protection` 会添加那个阻止非 proxy UDP 的 flag：

```python
options = ChromiumOptions()
options.webrtc_leak_protection = True
```

当你通过 [proxy](proxies.md) 路由流量时，可以用上它。

## 在 Docker 或 CI 中运行

容器需要两个 flag：`--no-sandbox`（沙箱会与容器隔离冲突）和 `--disable-dev-shm-usage`（容器的 `/dev/shm` 往往很小）。

```python
options = ChromiumOptions()
options.headless = True
options.add_argument('--no-sandbox')
options.add_argument('--disable-dev-shm-usage')
```

!!! warning "`--no-sandbox` 会降低 Chrome 的安全性"
    只在受控环境中使用它（容器、CI runner），并且你信任所加载的页面。在访问不受信任的站点时不要使用它。

## 下一步

- [浏览器偏好设置](browser-preferences.md)：更深层的 Chromium 偏好设置字典。
- [Proxy](proxies.md)：让浏览器的流量经过 proxy。
- [Fingerprint 注入](../stealth/fingerprint-injection.md)：让 headless 表现得像有头，并保持浏览器身份一致。
