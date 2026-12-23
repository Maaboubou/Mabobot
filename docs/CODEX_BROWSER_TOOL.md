# Codex 浏览器工具

Mabobot 通过 Codex App Server 的动态工具接口提供 Playwright 浏览器工具。普通聊天、定时调度和手动执行统一连接项目共享 Chrome，与摘要插件共用浏览器和登录状态。它用于动态网页、列表，以及将聊天生成的 HTML 渲染为 PDF 或 PNG。

## 能力

- `wx_browser.open`：打开公共 HTTP(S) 页面，执行页面 JavaScript，保存渲染后的
  HTML、可见文本和受限数量的 JSON 响应，供当前 Codex 轮次继续分析。
- `wx_browser.fetch_json_pages`：发现分页 API 后，在同一个共享 Chrome 会话中批量
  获取最多 25 个同源 JSON 页面，减少分页期间的数据漂移、重复启动和上下文消耗。使用共享 Chrome 的临时标签页，完成后仅关闭该标签页。
- `wx_browser.download`：下载公开 HTTP(S) 文件，完成后保存到本次
  `outputs/`，可用于视频、音频、PDF、图片、文本和 Office 文档。
  返回实际文件路径、字节数和 SHA-256；重定向仍经过公网校验。
  下载文件优先使用此工具，避免把 MP4 当网页打开或反复尝试网页代理。
  B 站 `bilivideo.com` CDN 使用宿主固定的站点 Referer；不接受模型提供的任意请求头。
  DASH 分轨视频用 `url` 传视频轨、`audio_url` 传音频轨，`filename` 必须是 `.mp4`。
  两轨在宿主临时目录下载并合并，只向聊天提供合成后的 MP4。
  不提供完整的 B 站/YouTube 链接解析器；签名过期、需要登录或源站拒绝时仍会失败。
- `wx_browser.render_html`：只读取当前聊天工作区或本次请求目录内的 HTML，在本次
  输出目录生成 PDF/PNG。大型 Microsoft 商城封面目录会自动请求适合目录的缩略图。
- 浏览器临时抓取文件位于本次请求的 `.browser/`，轮次结束后删除；只有 `outputs/`
  中的文件会作为聊天附件收集。

## 权限边界

浏览器由主应用执行，但每次调用都绑定到可信的 `thread_id + turn_id + call_id` 和
当前聊天目录。未绑定、重复、过期或跨轮次调用都会失败关闭。

- 仅允许 `GET`、`HEAD`、`OPTIONS`，仅允许 80/443 端口。
- 拒绝 localhost、局域网、链路本地、保留地址、CGNAT/Tailscale 地址和混合公私
  DNS 结果。
- HTML 渲染隔离上下文的 HTTP(S) 流量经过一次性本机代理；代理把连接固定到已验证的
  公网数字 IP，避免 DNS 重绑定绕过。下载工具使用同一代理及重定向检查。
- 隔离聊天的本地命令仍禁用网络。公开文件通过宿主下载工具获取，避免任意命令
  绕过公网边界和大小限制；聊天文件范围仍由原有隔离策略控制。
- 网页读取复用项目 Chrome 已有登录状态，但工具不向模型提供 Cookie、密码或其他标签页列表。抓取期间绕过目标标签页的 Service Worker，并阻断新 WebSocket 连接。
- 文件下载由 `wx_browser.download` 单独执行，不读取登录凭据，也不接收任意请求头或上传正文。
- 本地 `file://` 子资源只能位于当前聊天工作区或本次请求目录，符号链接和联接点不能
  用来逃逸目录边界。
- 群聊仍共享该群自己的隔离空间，不会因此得到管理员工作区或 Tailnet 管理权限。

这套工具用于读取公网网页，不提供提交表单、内网后台或交易操作。普通聊天和计划任务均可复用项目 Chrome 已有登录状态。

## 统一共享 Chrome

所有 `wx_browser` 网页读取都由宿主连接项目共享 Chrome，不再按普通聊天或调度切换浏览器，模型不能通过参数切换到临时浏览器。角色边界预检查仍按原规则不执行网页任务。无需修改聊天或已有任务配置。

- `open` 按完整网址匹配已有标签页（忽略片段标识），匹配后刷新并保留；没有则创建临时标签页，在成功、异常或取消后关闭。不读取其他标签页的内容，不用当前选中页代替目标。
- 沿用 `shared_chrome_runtime` 和公共操作锁，与摘要等插件串行协调；连接或页面读取失败不切回临时浏览器，也不因页面报错重启 Chrome。抓取结束清理本次新建标签页并断开客户端连接，保留共享浏览器、登录状态及原有页面。清理失败记录警告日志。
- 读取使用共享 Chrome 现有 Cookie 和网络配置，不能为已有默认上下文另设一次性代理，因此此模式不提供临时上下文的 IP 固定代理保证。请求仍检查公网地址、端口及只读方法；校验安装在目标标签页，结束后移除，不修改其他标签页的路由。抓取期间绕过该标签页的 Service Worker 并阻止新 WebSocket 连接。
- HTML 渲染仍在隔离上下文中进行，但连接同一共享 Chrome 进程；不会让聊天生成的 HTML 访问登录会话。文件下载仍走独立下载流程，不导出浏览器 Cookie。
- 调度任务关闭模型原生网页搜索；普通聊天的原生搜索设置仍由现有 Profile 决定。`wx_browser` 网页读取统一使用项目浏览器；结果包含 `browser_backend` 和 `reused_tab`（open），日志同样记录，便于确认实际来源。所有已有聊天权限和工作区输出检查仍生效。

共享会话适合持续监控，但不保证网站永不返回 403。若页面要求重新验证，可在项目 Chrome 中处理后等待下一次调度。此代码变更需重启 Mabobot 服务后生效。

## 共享 Chrome 弹窗治理建议

Mabobot 下次启动共享 Chrome 时会禁用通知，并为没有设置过的通知和位置权限补上「禁止」默认值。已有权限选择和网站例外会保留。正在使用的 Chrome 不会被重启或改写配置。请先保存工作，等浏览器任务结束后关闭共享 Chrome，再由 Mabobot 启动。

在**共享 Chrome 窗口**中打开 `chrome://settings/content/notifications`，核对「不允许网站发送通知」。也可在 `chrome://settings/content/location` 和 `chrome://settings/content/popups` 中检查位置权限及弹出式窗口设置。

工具只在操作目标标签页期间关闭 JavaScript 提示，取消确认框和输入框，允许离开页面。调用结束即移除监听。网页内的广告、Cookie 横幅和订阅遮罩可按需在该配置中安装一次扩展处理。

- **uBlock Origin Lite** 可在设置中启用 Annoyances 过滤列表，减少 Cookie 横幅、订阅提示等干扰。
- **I still don't care about cookies** 可自动处理 Cookie 遮罩。请选择这个名称的开源社区版，安装前确认其网站权限和 Cookie 处理方式符合你的需求。

如果登录框消失或网站验证无法完成，可在 uBlock Origin Lite 中将该站点加入白名单，或仅对该站点停用相关扩展后重试。Mabobot 不自动安装扩展。

## 安装与运维

Python 依赖已在 `requirements.txt` 中声明。Playwright 驱动用于连接项目 Chrome。网页读取需要项目共享 Chrome 正常运行（启动参数及用户目录沿用摘要插件配置），连接失败不会退回临时 Chromium。需要修复独立渲染/测试使用的 Chromium 时，可在
“系统 → 系统工具 → Playwright Chromium”执行修复；命令行等价操作是：

```powershell
.\.venv\Scripts\python.exe -m playwright install chromium
```

主要环境变量：

```dotenv
CODEX_BROWSER_TOOL_ENABLED=true
CODEX_BROWSER_MAX_CONCURRENCY=1
CODEX_BROWSER_NAVIGATION_TIMEOUT_MS=90000
CODEX_BROWSER_RENDER_TIMEOUT_MS=120000
CODEX_BROWSER_MAX_REQUESTS=3000
CODEX_BROWSER_DOWNLOAD_MAX_BYTES=268435456
CODEX_BROWSER_DOWNLOAD_TIMEOUT_SECONDS=120
```

修改开关或工具定义后需重启 Mabobot。工具签名变化会轮换旧 Codex 线程，避免旧线程
在没有新权限声明的情况下继续复用。

下载默认最多 256 MiB，失败、空文件、超限或不完整的响应不会留下可交付文件。
分轨下载的总传输量及合并后的文件均受该大小上限约束。
已有同名输出不会被覆盖。需要登录的文件、站点拒绝访问和源站故障仍可能失败，
应根据错误停止或改用有效的公开链接。
隔离群聊不能用 `curl`、`wget`、Python HTTP、替换 DNS/IP 或 CNAME 主机名进行兜底；
工具明确说明这条边界，避免重复禁网尝试和证书主机名错误。
