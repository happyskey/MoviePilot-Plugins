# MyHosts（MoviePilot V2 插件）

在**手动维护 hosts** 的基础上新增「在线订阅」，支持 Web 代理镜像、代理测速、IPv4 / IPv6 / 额外列表地址与定时同步，合并后写入容器 `/etc/hosts`。

> 插件在 MoviePilot 容器内运行，修改的是**容器自身的 `/etc/hosts`**，不会修改宿主机或 Emby 容器的 hosts 文件。需要容器以可写权限运行（默认 `PUID=0` 即可）。

## 功能

- **手动 hosts**：沿用原有方式，每行一条 `ip host`，输入框默认 4 行高度；保存时校验格式，格式错误的行在详情页提示（配置页不再单独显示「错误 hosts」模块）。
- **在线订阅（新增）**
  - **启用在线订阅**：开启后由计划任务定时拉取在线列表，并与手动 hosts 合并写入。
  - **检查更新间隔（小时）**：可设置每 X 小时自动检查并更新一次 hosts（默认 2 小时，可填 1~168），保存后按新间隔重新计时。
  - **Web 代理域名**：拼接在列表地址前的镜像前缀，内置 6 个预设（ghproxy.net、gh-proxy.org、v4 / v6 / cdn.gh-proxy.org、ghfast.top），也可直接输入自定义前缀；选择「直连」表示不添加前缀。拉取失败时会按顺序自动测试其余地址，可用的会写回为下次默认。
  - **测试 Web 代理速度（配置页内直接测速）**：按钮位于「Web 代理域名」同一行最右侧，点击后无需保存或关闭页面，立即并发测试全部 6 个代理地址的连通性与延迟；结果直接刷新到「Web 代理域名」下拉选项（每个地址后带上 `· 通 xxx ms` 或 `· 连接超时 · 不通`，6 个地址全部刷新，无独立结果框）。测速中按钮显示转圈，失败时按钮短暂变为红色告警态。若当前所选代理不通，会自动切换为最快可用地址（保存后生效）。
  - **IPv4 hosts 地址 / IPv6 hosts 地址**：hosts 列表的原始地址（不含代理前缀），可替换为任意自建地址，留空表示不拉取。
  - **额外列表地址（可选）**：额外的 hosts 列表原始地址（不含代理前缀），默认填入 github-hosts 项目地址；只写入其中的 IPv4 记录，不受「写入 IPv6 记录」影响。
  - **写入 IPv6 记录**：控制 IPv6 列表中的记录是否写入 hosts；容器 / 宿主机没有 IPv6 网络时建议关闭。
  - **同步写入 GITHUB_PROXY（默认开启）**：同步或测速确认 Web 代理可用后，自动把该代理前缀写入 MoviePilot 配置目录 `config/app.env` 的 `GITHUB_PROXY` 环境变量，并同步宿主内存配置使其立即生效，供 MoviePilot 及其他插件下载 GitHub 资源使用。当前代理可用则沿用当前代理，否则写入最快可用代理；**直连或所有代理都不通时写入空值（清空 `GITHUB_PROXY`）**。若容器环境变量中也设置了 `GITHUB_PROXY`，环境变量优先级高于 `app.env`（重启后以环境变量为准）。
  - **全部代理不通时默认直连**：同步时若所有 Web 代理都不通，会自动改试直连；只要有一个在线来源拉取成功，就把 Web 代理域名切回 `direct` 并清空 `GITHUB_PROXY`。若代理和直连全部失败，同样会切回 `direct` 并清空 `GITHUB_PROXY`（hosts 文件保持不变）。配置页测速全部不通时，下拉框也会自动切到直连。
- **合并规则**：在线记录与手动 hosts 合并写入，**同一域名以手动 hosts 为准**；在线记录之间按 IPv4 → IPv6 → 额外列表的顺序先到先得。
- **同步时机**：启用并保存后立即同步一次；之后按「检查更新间隔」每 X 小时同步一次（默认 2 小时）；重启 MoviePilot 后按已保存配置同步一次。
- **安全写入**：
  - 仅维护 `/etc/hosts` 中 `# >>> MyHosts Managed Start >>>` 与 `# <<< MyHosts Managed End <<<` 之间的区块，系统原有内容保持不变。
  - 托管域名在区块外的旧记录会被清理，避免同一域名出现多条记录。
  - 在线列表全部拉取失败时，保留现有 hosts 不变，仅记录失败状态。
- **详情页**：查看运行状态、上次同步详情、手动 hosts 格式错误、Web 代理测速结果与当前生效的托管记录。

## 配置项

| 配置键 | 说明 | 默认值 |
| --- | --- | --- |
| `enabled` | 启用插件 | `false` |
| `online_enabled` | 启用在线订阅 | `true` |
| `update_hours` | 检查更新间隔（小时），范围 1~168 | `2` |
| `proxy_domain` | Web 代理域名（镜像前缀） | `https://ghproxy.net/` |
| `test_speed` | 兼容保留：保存触发测速（新界面已改为页面内按钮，无需保存） | `false` |
| `proxy_items` | 配置页下拉选项（含测速标签）的 UI 数据，仅随表单返回、不持久化 | 自动生成 |
| `speed_running` / `speed_color` / `speed_icon` | 测速按钮的 loading / 颜色 / 图标状态，仅用于配置页渲染、不持久化 | `false` / `primary` / `mdi-speedometer` |
| `ipv4_url` | IPv4 hosts 地址 | CheckTMDB `Tmdb_host_ipv4` |
| `ipv6_url` | IPv6 hosts 地址 | CheckTMDB `Tmdb_host_ipv6` |
| `extra_url` | 额外列表地址（可选） | github-hosts `hosts` |
| `write_ipv6` | 写入 IPv6 记录 | `true` |
| `github_proxy_auto` | 将检测可用的 Web 代理同步写入 `config/app.env` 的 `GITHUB_PROXY`（直连时清空） | `true` |
| `manual_hosts` | 自定义 hosts（每行一条 `ip host`） | 空 |

## 安装

插件包为 MoviePilot 插件市场仓库格式（`package.v2.json` + `plugins.v2/myhosts/` + `icons/`）。

### 方式一：GitHub 插件市场（推荐）

1. 把本目录内容推送到一个 GitHub 仓库（保持 `package.v2.json`、`plugins.v2/`、`icons/` 在仓库根目录）。
2. 在 MoviePilot「设置 → 插件市场」中添加该仓库地址并刷新。
3. 在市场中找到「MyHosts」，安装并启用。

### 方式二：手动复制到容器

```bash
# 把 plugins.v2/myhosts 复制为容器内的插件目录
docker cp plugins.v2/myhosts moviepilot-v2:/app/app/plugins/myhosts
docker restart moviepilot-v2
```

重启后到「插件」页找到「MyHosts」进行配置。

### 方式三：本地插件仓库

将本目录放在 MoviePilot 可访问的路径，并在环境变量中配置 `PLUGIN_LOCAL_REPO_PATHS=<该目录路径>`（多个用英文逗号分隔），重启后即可在插件市场看到本地插件。

## 升级说明

- 版本 `1.8.0`：全部 Web 代理不通时默认直连——同步拉取新增直连兜底（所有代理失败后改试直连），全部在线来源失败或代理全不通但直连可用时，自动把 `proxy_domain` 切回 `direct` 并清空 `config/app.env` 中 `GITHUB_PROXY` 的值；测速全部不通时下拉同步切到直连，`GITHUB_PROXY` 同样清空；
- 版本 `1.7.0`：新增「同步写入 GITHUB_PROXY」开关（默认开启）。同步拉取或代理测速确认可用后，自动把该 Web 代理写入 `config/app.env` 的 `GITHUB_PROXY`（直连则清空），并同步宿主内存配置立即生效；写入时保留 `app.env` 中其它配置与注释，重复键合并为一条；
- 版本 `1.6.0`：配置页精简与排版调整——删除「错误 hosts」模块与「测速结果」文本框、删除「启用插件」与「Web 代理域名」下方说明文案、测速按钮移至「Web 代理域名」同一行末尾（且去掉按钮旁说明文案）、手动 hosts 默认 4 行高、额外列表地址说明文案缩短、检查更新间隔默认改为 2 小时；测速按钮改为 loading 状态驱动，失败时红色告警；
- 版本 `1.5.0`：测速结果实时刷新到「Web 代理域名」下拉选项（全部 6 个地址都带测速标签，无需保存或重开页面）；`proxy_items` 作为 UI 字段不再被写入持久化配置；
- 版本 `1.4.0`：配置页新增内联「测试 Web 代理速度」按钮（调用插件 API `/speedtest`，结果就地显示，无需保存/关闭页面）；内置代理地址调整为 6 个（ghproxy.net、gh-proxy.org、v4/v6/cdn.gh-proxy.org、ghfast.top），失败原因区分域名解析失败 / 连接超时 / HTTP 状态；
- 版本 `1.3.0`：插件更名为 MyHosts（插件 ID / 目录 / 图标一并更名）；`1.2.0`：新增「检查更新间隔（小时）」配置；旧配置没有该字段时按当时默认值（v1.6.0 起为 2 小时）处理，无需重新填写。
- 版本 `1.1.0` 起为全新实现：新增「在线订阅」等配置项。若此前安装过旧版「MyHosts」，请卸载旧版后再安装本插件，并重新填写 hosts 内容（旧版配置键与本版不同）。
- 插件 ID 为 `MyHosts`，目录名 `myhosts`，图标 `icons/myhosts.png`。
- 从旧版 `CustomHosts` 升级：卸载旧版（`CustomHosts`）后安装 `MyHosts` 并重新填写配置；`/etc/hosts` 中旧版 `# >>> CustomHosts Managed Start >>>` 区块会在首次同步时自动清理，无需手工编辑。
