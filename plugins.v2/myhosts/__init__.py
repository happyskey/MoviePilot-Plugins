"""
MoviePilot V2 插件：MyHosts

手动维护与在线订阅 hosts 列表，支持 Web 代理镜像、代理测速、IPv4 / IPv6 / 额外列表地址，
定时合并后写入容器 /etc/hosts，并把检测可用的 Web 代理同步写入 config/app.env 的 GITHUB_PROXY。
"""

from __future__ import annotations

import ipaddress
import os
import re
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from app.log import logger
from app.plugins import _PluginBase
from app.utils.http import RequestUtils

# hosts 文件路径（容器内 /etc/hosts）
HOSTS_PATH = Path("/etc/hosts")

# hosts 文件中由本插件托管区块的起止标记
BEGIN_MARK = "# >>> MyHosts Managed Start >>>"
END_MARK = "# <<< MyHosts Managed End <<<"
# 旧版（CustomHosts）标记，用于升级后清理遗留区块
LEGACY_BEGIN_MARK = "# >>> CustomHosts Managed Start >>>"
LEGACY_END_MARK = "# <<< CustomHosts Managed End <<<"

# Web 代理镜像预设（直连以空字符串表示，配置中存储为 direct）
PROXY_PRESETS = [
    "https://ghproxy.net/",
    "https://gh-proxy.org/",
    "https://v4.gh-proxy.org/",
    "https://v6.gh-proxy.org/",
    "https://cdn.gh-proxy.org/",
    "https://ghfast.top/",
]
DIRECT_VALUE = "direct"

# 在线列表默认地址
DEFAULT_IPV4_URL = "https://raw.githubusercontent.com/hizml/CheckTMDB/refs/heads/main/Tmdb_host_ipv4"
DEFAULT_IPV6_URL = "https://raw.githubusercontent.com/hizml/CheckTMDB/refs/heads/main/Tmdb_host_ipv6"
DEFAULT_EXTRA_URL = "https://raw.githubusercontent.com/maxiaof/github-hosts/master/hosts"

# 默认同步周期（小时）
DEFAULT_UPDATE_HOURS = 2
# 同步周期允许范围（小时）
MIN_UPDATE_HOURS = 1
MAX_UPDATE_HOURS = 168
# 远程列表下载超时（秒）
FETCH_TIMEOUT = 15
# 单个代理测速超时（秒）
SPEED_TIMEOUT = 5
# 仅用于配置页渲染的 UI 字段，不参与持久化
UI_ONLY_CONFIG_KEYS = ("proxy_items", "speed_status", "speed_running", "speed_color", "speed_icon")
# MoviePilot 配置文件与 GITHUB_PROXY 环境变量键名
APP_ENV_FILENAME = "app.env"
GITHUB_PROXY_KEY = "GITHUB_PROXY"
# app.env 写入锁，避免测速与同步并发写文件
_APP_ENV_LOCK = threading.Lock()

# 合法主机名正则（允许下划线，兼容部分自定义记录）
_HOSTNAME_RE = re.compile(
    r"^[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$"
)


class MyHosts(_PluginBase):
    """MyHosts 插件：手动 + 在线订阅 hosts 并写入容器 /etc/hosts。"""

    plugin_name = "MyHosts"
    plugin_desc = "手动或在线订阅 hosts 列表，支持 Web 代理镜像自动测速与定时更新，写入容器 /etc/hosts，并同步可用代理到 GITHUB_PROXY。"
    plugin_icon = "myhosts.png"
    plugin_version = "1.8.0"
    plugin_author = "happyskey"
    plugin_config_prefix = "myhosts_"
    plugin_order = 100
    auth_level = 1
    plugin_label = "系统"

    # 运行配置
    _enabled = False
    _online_enabled = True
    _proxy_domain = ""
    _test_speed = False
    _ipv4_url = ""
    _ipv6_url = ""
    _extra_url = ""
    _write_ipv6 = True
    _github_proxy_auto = True
    _update_hours = DEFAULT_UPDATE_HOURS
    _manual_hosts = ""

    # 可重入同步锁，避免初始化同步、定时任务与配置回写并发冲突
    _sync_lock = threading.RLock()
    # hosts 文件路径，便于测试时覆盖
    _hosts_path = HOSTS_PATH
    # app.env 路径，便于测试时覆盖；None 时按宿主配置目录自动解析
    _app_env_path: Optional[Path] = None

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    def init_plugin(self, config: dict = None) -> None:
        """读取插件配置并初始化运行状态。"""
        self.stop_service()
        config = config or {}

        # 配置页渲染用的 UI 字段不参与持久化，否则旧显示状态会被存储并覆盖实时数据。
        if any(key in config for key in UI_ONLY_CONFIG_KEYS):
            config = self._strip_ui_config(config)
            with self._sync_lock:
                self.update_config(dict(config))

        self._enabled = bool(config.get("enabled"))
        self._online_enabled = bool(config.get("online_enabled", True))
        self._proxy_domain = self._normalize_proxy(config.get("proxy_domain"))
        self._test_speed = bool(config.get("test_speed"))
        self._ipv4_url = str(config.get("ipv4_url") or "").strip()
        self._ipv6_url = str(config.get("ipv6_url") or "").strip()
        self._extra_url = str(config.get("extra_url") or "").strip()
        self._write_ipv6 = bool(config.get("write_ipv6", True))
        self._github_proxy_auto = bool(config.get("github_proxy_auto", True))
        self._update_hours = self._normalize_hours(config.get("update_hours"))
        self._manual_hosts = str(config.get("manual_hosts") or "")

        if not self._enabled:
            # 停用状态下不执行测速，仅复位测速开关，避免配置停留在勾选状态
            if self._test_speed:
                self._clear_speed_test_flag()
            logger.info("MyHosts：插件未启用，不修改 hosts 文件")
            return

        # 勾选测速时异步执行，完成后自动取消勾选并回写结果
        if self._test_speed:
            threading.Thread(
                target=self._run_speed_test,
                name="MyHostsSpeedTest",
                daemon=True,
            ).start()

        # 启用或保存配置后立即异步同步一次，保证配置保存即生效
        threading.Thread(
            target=self.sync_hosts,
            name="MyHostsInitSync",
            daemon=True,
        ).start()

    def get_state(self) -> bool:
        """返回插件是否已启用。"""
        return self._enabled

    def get_service(self) -> List[Dict[str, Any]]:
        """注册定时同步服务：启用后按配置的间隔（默认每 2 小时）同步一次 hosts。"""
        if not self._enabled:
            return []
        return [{
            "id": f"{self.__class__.__name__}.Sync",
            "name": f"MyHosts定时同步（每 {self._update_hours} 小时）",
            "trigger": "interval",
            "kwargs": {"hours": self._update_hours},
            "func": self.sync_hosts,
            "func_kwargs": {},
        }]

    def stop_service(self) -> None:
        """停止插件后台服务（同步与测速线程均为短生命周期守护线程）。"""
        return None

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        """返回远程命令列表（本插件不提供远程命令）。"""
        return []

    def get_api(self) -> List[Dict[str, Any]]:
        """返回插件 API 列表：配置页按钮调用 /speedtest 立即测速。"""
        return [{
            "path": "/speedtest",
            "endpoint": self.api_speed_test,
            "methods": ["GET"],
            "auth": "bear",
            "summary": "测试 Web 代理速度",
        }]

    def api_speed_test(self) -> Dict[str, Any]:
        """在当前配置页直接对全部 Web 代理地址执行一次测速（不修改插件配置）。"""
        try:
            results = self._execute_speed_test()
        except Exception as err:
            logger.error(f"MyHosts：Web 代理测速失败：{err}")
            message = f"测速失败：{err}"
            return {
                "success": False, "message": message, "text": message,
                "fastest": "", "results": {}, "items": self._proxy_items(),
            }
        text, fastest = self._format_speed_report(results)
        return {
            "success": True, "text": text, "fastest": fastest,
            "results": results, "items": self._proxy_items(),
        }

    # ------------------------------------------------------------------
    # 配置页与详情页
    # ------------------------------------------------------------------

    @staticmethod
    def _switch(model: str, label: str, hint: str = "") -> Dict[str, Any]:
        """构造开关组件；传入 hint 时附带常显说明文字。"""
        props: Dict[str, Any] = {"model": model, "label": label}
        if hint:
            props["hint"] = hint
            props["persistent-hint"] = True
        return {"component": "VSwitch", "props": props}

    @staticmethod
    def _field_row(field: Dict[str, Any], last: bool = False) -> Dict[str, Any]:
        """包装单个字段，并为非末尾字段添加下间距。"""
        return {
            "component": "div",
            "props": {"class": "" if last else "mb-4"},
            "content": [field],
        }

    def _stack_fields(self, fields: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """将一组字段纵向堆叠，自动处理字段间距。"""
        return [
            self._field_row(field, last=index == len(fields) - 1)
            for index, field in enumerate(fields)
        ]

    @staticmethod
    def _card_title(icon: str, title: str, tag: str, tag_color: str,
                    tag_variant: str, subtitle: str) -> Dict[str, Any]:
        """构造分组卡片的标题行：图标 + 标题 + 标签 + 说明。"""
        return {
            "component": "div",
            "props": {"class": "d-flex align-center flex-wrap ga-2 mb-4"},
            "content": [
                {"component": "VIcon", "props": {"icon": icon, "color": "primary", "size": "20"}},
                {"component": "span", "props": {"class": "text-subtitle-1 font-weight-medium"}, "text": title},
                {"component": "VChip", "props": {"color": tag_color, "size": "x-small", "variant": tag_variant}, "text": tag},
                {"component": "span", "props": {"class": "text-caption text-medium-emphasis ms-auto"}, "text": subtitle},
            ],
        }

    @staticmethod
    def _speed_test_button() -> Dict[str, Any]:
        """构造配置页的测速按钮：点击后调用插件 API，结果直接刷新到「Web 代理域名」下拉选项。"""
        onclick = (
            "async (e) => {"
            " if (window.__myHostsSpeedRunning) { return; }"
            " window.__myHostsSpeedRunning = true;"
            " model.speed_running = true;"
            " try {"
            "  const api = window.MoviePilotAPI;"
            "  if (!api) { throw new Error('请求客户端不可用，请刷新页面重试'); }"
            "  const res = await api.get('/plugin/MyHosts/speedtest');"
            "  if (res && res.success) {"
            "   if (Array.isArray(res.items) && res.items.length) { model.proxy_items = res.items; }"
            "   const cur = model.proxy_domain || 'direct';"
            "   const curInfo = res.results ? res.results[cur] : null;"
            "   if (res.fastest) { if (!curInfo || !curInfo.ok) { model.proxy_domain = res.fastest; } }"
            "   else { model.proxy_domain = 'direct'; }"
            "  } else {"
            "   model.speed_color = 'error';"
            "   model.speed_icon = 'mdi-alert-circle-outline';"
            "   console.error('MyHosts 测速失败：', res && (res.message || res.text));"
            "   setTimeout(() => { model.speed_color = 'primary'; model.speed_icon = 'mdi-speedometer'; }, 3000);"
            "  }"
            " } catch (err) {"
            "  model.speed_color = 'error';"
            "  model.speed_icon = 'mdi-alert-circle-outline';"
            "  console.error('MyHosts 测速失败：', err);"
            "  setTimeout(() => { model.speed_color = 'primary'; model.speed_icon = 'mdi-speedometer'; }, 3000);"
            " } finally {"
            "  model.speed_running = false;"
            "  window.__myHostsSpeedRunning = false;"
            " }"
            "}"
        )
        return {
            "component": "VBtn",
            "props": {
                "color": "speed_color",
                "variant": "tonal",
                "prepend-icon": "speed_icon",
                "loading": "speed_running",
                "height": 48,
                "onClick": onclick,
            },
            "text": "测试 Web 代理速度",
        }

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        """返回插件配置页 JSON 与默认配置模型。"""
        status = self.get_data("status") or {}

        alert_type = "info"
        if self._enabled:
            if not status:
                alert_type = "info"
            elif status.get("success"):
                alert_type = "warning" if status.get("message") else "success"
            else:
                alert_type = "error"

        online_card = {
            "component": "VCard",
            "props": {"variant": "outlined", "class": "mb-4"},
            "content": [{
                "component": "VCardText",
                "content": [
                    self._card_title(
                        "mdi-cloud-download-outline", "在线订阅", "新增",
                        "primary", "flat", "从远程地址拉取 hosts 列表，由计划任务定时同步",
                    ),
                    *self._stack_fields([
                        self._switch(
                            "online_enabled", "启用在线订阅",
                            "开启后由计划任务定时拉取下方列表并更新 hosts；关闭时仅使用下方手动维护的 hosts。",
                        ),
                        {
                            "component": "VTextField",
                            "props": {
                                "model": "update_hours",
                                "label": "检查更新间隔（小时）",
                                "type": "number",
                                "min": MIN_UPDATE_HOURS,
                                "max": MAX_UPDATE_HOURS,
                                "step": 1,
                                "suffix": "小时",
                                "hint": (
                                    f"每 X 小时自动检查并更新一次 hosts，默认 {DEFAULT_UPDATE_HOURS} 小时，"
                                    f"可填 {MIN_UPDATE_HOURS}~{MAX_UPDATE_HOURS}；保存配置后按新间隔重新计时，"
                                    "超出范围的值会被自动修正。"
                                ),
                                "persistent-hint": True,
                            },
                        },
                        {
                            "component": "div",
                            "props": {"class": "d-flex flex-wrap align-center ga-3"},
                            "content": [
                                {
                                    "component": "div",
                                    "props": {"class": "flex-grow-1", "style": {"minWidth": "240px"}},
                                    "content": [{
                                        "component": "VCombobox",
                                        "props": {
                                            "model": "proxy_domain",
                                            "label": "Web 代理域名",
                                            "items": "proxy_items",
                                            "clearable": False,
                                            "density": "comfortable",
                                            "hide-details": True,
                                        },
                                    }],
                                },
                                self._speed_test_button(),
                            ],
                        },
                        {
                            "component": "VTextField",
                            "props": {
                                "model": "ipv4_url",
                                "label": "IPv4 hosts 地址",
                                "clearable": True,
                                "hint": "IPv4 hosts 列表的原始地址（不含代理前缀）；可替换为任意自建地址，留空表示不拉取 IPv4 记录。",
                                "persistent-hint": True,
                            },
                        },
                        {
                            "component": "VTextField",
                            "props": {
                                "model": "ipv6_url",
                                "label": "IPv6 hosts 地址",
                                "clearable": True,
                                "hint": "IPv6 hosts 列表的原始地址（不含代理前缀）；拉取到的 IPv6 记录是否写入，由「写入 IPv6 记录」开关决定。",
                                "persistent-hint": True,
                            },
                        },
                        {
                            "component": "VTextField",
                            "props": {
                                "model": "extra_url",
                                "label": "额外列表地址（可选）",
                                "clearable": True,
                                "hint": "额外的 hosts 列表原始地址（不含代理前缀）",
                                "persistent-hint": True,
                            },
                        },
                        self._switch(
                            "write_ipv6", "写入 IPv6 记录",
                            "IPv6 列表里的记录同时写入 hosts；如果容器 / 宿主机没有 IPv6 网络，建议关闭。",
                        ),
                        self._switch(
                            "github_proxy_auto", "同步写入 GITHUB_PROXY",
                            "把检测可用的 Web 代理写入 config/app.env 的 GITHUB_PROXY，直连或全部不通时清空。",
                        ),
                    ]),
                ],
            }],
        }

        manual_card = {
            "component": "VCard",
            "props": {"variant": "outlined"},
            "content": [{
                "component": "VCardText",
                "content": [
                    self._card_title(
                        "mdi-format-list-text", "手动 hosts", "原有保留",
                        "secondary", "tonal", "延续现有方式，与在线记录合并写入",
                    ),
                    *self._stack_fields([
                        {
                            "component": "VTextarea",
                            "props": {
                                "model": "manual_hosts",
                                "label": "自定义 hosts",
                                "rows": 4,
                                "auto-grow": False,
                                "placeholder": "99.86.229.92 tmdb.org\n3.168.73.16 api.tmdb.org",
                                "hint": "每行一条，格式 ip host（中间用空格分隔）；与在线订阅的记录合并写入 hosts，同一域名以手动填写的内容为准。",
                                "persistent-hint": True,
                                "style": {"fontFamily": "ui-monospace, SFMono-Regular, Consolas, monospace"},
                            },
                        },
                        {
                            "component": "VAlert",
                            "props": {
                                "type": "info",
                                "variant": "tonal",
                                "density": "compact",
                                "text": "host格式ip host，中间有空格！！！（注：容器运行则更新容器hosts！非宿主机！）",
                            },
                        },
                    ]),
                ],
            }],
        }

        form = [{
            "component": "VForm",
            "content": [
                {
                    "component": "VAlert",
                    "props": {
                        "type": alert_type,
                        "variant": "tonal",
                        "density": "compact",
                        "class": "mb-4",
                        "text": self._status_summary(status),
                    },
                },
                self._field_row(self._switch("enabled", "启用插件")),
                online_card,
                manual_card,
            ],
        }]

        default_config = {
            "enabled": False,
            "online_enabled": True,
            "proxy_domain": "https://ghproxy.net/",
            "test_speed": False,
            "ipv4_url": DEFAULT_IPV4_URL,
            "ipv6_url": DEFAULT_IPV6_URL,
            "extra_url": DEFAULT_EXTRA_URL,
            "write_ipv6": True,
            "github_proxy_auto": True,
            "update_hours": DEFAULT_UPDATE_HOURS,
            "speed_running": False,
            "speed_color": "primary",
            "speed_icon": "mdi-speedometer",
            "proxy_items": self._proxy_items(),
            "manual_hosts": "",
        }
        return form, default_config

    def get_page(self) -> List[dict]:
        """返回插件详情页：运行状态、同步详情、测速结果与当前生效记录。"""
        status = self.get_data("status") or {}
        speed_data = self.get_data("proxy_speed") or {}

        # 运行状态摘要
        state_chip = {
            "component": "VChip",
            "props": {"size": "small", "variant": "flat", "color": "success" if self._enabled else "error"},
            "text": "已启用" if self._enabled else "已停用",
        }
        online_chip = {
            "component": "VChip",
            "props": {
                "size": "small",
                "variant": "tonal",
                "color": "primary" if self._online_enabled else "secondary",
            },
            "text": "在线订阅：开启" if self._online_enabled else "在线订阅：关闭",
        }
        last_sync = status.get("time") or "尚未执行"
        if status.get("time"):
            last_sync += "（成功）" if status.get("success") else "（失败）"
        gproxy = self.get_data("github_proxy") or {}
        gproxy_text = ""
        if isinstance(gproxy, dict) and "value" in gproxy:
            value = str(gproxy.get("value") or "")
            gproxy_text = value if value else "直连（已清空）"
            if not gproxy.get("success", True):
                gproxy_text += "（写入失败）"
        summary_parts = [
            f"上次同步：{last_sync}",
            f"当前写入：{status.get('total', 0)} 条（在线 {status.get('online', 0)} · 手动 {status.get('manual', 0)}）",
            f"自动更新：每 {self._update_hours} 小时（计划任务）",
        ]
        if gproxy_text:
            summary_parts.append(f"GITHUB_PROXY：{gproxy_text}")
        summary_text = " · ".join(summary_parts)
        status_content: List[Dict[str, Any]] = [
            {
                "component": "div",
                "props": {"class": "d-flex flex-wrap align-center ga-2 mb-2"},
                "content": [state_chip, online_chip],
            },
            {"component": "div", "props": {"class": "text-body-2"}, "text": summary_text},
        ]
        if status.get("message"):
            if status.get("success"):
                message_type = "warning"
            else:
                message_type = "error"
            status_content.append({
                "component": "VAlert",
                "props": {
                    "type": message_type,
                    "variant": "tonal",
                    "density": "compact",
                    "class": "mt-3",
                    "text": str(status.get("message")),
                },
            })

        content: List[Dict[str, Any]] = [
            {
                "component": "VCard",
                "props": {"variant": "tonal", "class": "mb-4"},
                "content": [{"component": "VCardText", "content": status_content}],
            },
        ]

        # 手动 hosts 格式错误
        errors = status.get("errors") or []
        if errors:
            content.append({
                "component": "VCard",
                "props": {"variant": "outlined", "class": "mb-4"},
                "content": [{
                    "component": "VCardText",
                    "content": [
                        {
                            "component": "div",
                            "props": {"class": "d-flex align-center flex-wrap ga-2 mb-2"},
                            "content": [
                                {"component": "VIcon", "props": {"icon": "mdi-alert-circle-outline", "color": "error", "size": "20"}},
                                {
                                    "component": "span",
                                    "props": {"class": "text-subtitle-1 font-weight-medium"},
                                    "text": f"自定义 hosts 格式错误（{len(errors)} 行）",
                                },
                                {
                                    "component": "span",
                                    "props": {"class": "text-caption text-medium-emphasis ms-auto"},
                                    "text": "请回到配置页修正后保存",
                                },
                            ],
                        },
                        {
                            "component": "div",
                            "props": {
                                "class": "text-error",
                                "style": {
                                    "whiteSpace": "pre-wrap",
                                    "wordBreak": "break-all",
                                    "fontFamily": "monospace",
                                    "fontSize": "12px",
                                    "maxHeight": "200px",
                                    "overflow": "auto",
                                },
                            },
                            "text": "\n".join(str(item) for item in errors),
                        },
                    ],
                }],
            })

        # 上次同步详情
        source_rows: List[Dict[str, Any]] = []
        for item in status.get("sources") or []:
            ok = bool(item.get("ok"))
            note = str(item.get("url") or "")
            if item.get("message"):
                note += f"（{item.get('message')}）"
            source_rows.append({
                "component": "tr",
                "content": [
                    {"component": "td", "props": {"class": "text-no-wrap"}, "text": str(item.get("name") or "-")},
                    {
                        "component": "td",
                        "content": [{
                            "component": "VChip",
                            "props": {
                                "size": "x-small",
                                "variant": "flat",
                                "color": "success" if ok else "error",
                            },
                            "text": "成功" if ok else "失败",
                        }],
                    },
                    {"component": "td", "props": {"class": "text-no-wrap"}, "text": str(item.get("count", 0))},
                    {"component": "td", "props": {"class": "text-no-wrap"}, "text": str(item.get("via") or "-")},
                    {
                        "component": "td",
                        "props": {"style": {"wordBreak": "break-all", "fontSize": "12px"}},
                        "text": note,
                    },
                ],
            })
        content.append({
            "component": "VCard",
            "props": {"variant": "outlined", "class": "mb-4"},
            "content": [{
                "component": "VCardText",
                "content": [
                    {
                        "component": "div",
                        "props": {"class": "text-subtitle-1 font-weight-medium mb-2"},
                        "text": "上次同步详情",
                    },
                    {
                        "component": "VTable",
                        "props": {"hover": True, "density": "compact"},
                        "content": [
                            {
                                "component": "thead",
                                "content": [{
                                    "component": "tr",
                                    "content": [
                                        {"component": "th", "props": {"class": "text-start"}, "text": "来源"},
                                        {"component": "th", "props": {"class": "text-start"}, "text": "状态"},
                                        {"component": "th", "props": {"class": "text-start"}, "text": "条数"},
                                        {"component": "th", "props": {"class": "text-start"}, "text": "通道"},
                                        {"component": "th", "props": {"class": "text-start"}, "text": "地址 / 说明"},
                                    ],
                                }],
                            },
                            {
                                "component": "tbody",
                                "content": source_rows or [{
                                    "component": "tr",
                                    "content": [{
                                        "component": "td",
                                        "props": {"colspan": 5, "class": "text-center text-medium-emphasis py-4"},
                                        "text": "尚未执行在线同步",
                                    }],
                                }],
                            },
                        ],
                    },
                ],
            }],
        })

        # Web 代理测速结果
        speed_rows: List[Dict[str, Any]] = []
        if isinstance(speed_data, dict):
            for prefix, info in speed_data.items():
                if not isinstance(info, dict):
                    continue
                ok = bool(info.get("ok"))
                elapsed = info.get("ms")
                speed_rows.append({
                    "component": "tr",
                    "content": [
                        {
                            "component": "td",
                            "props": {"style": {"wordBreak": "break-all"}},
                            "text": str(prefix),
                        },
                        {
                            "component": "td",
                            "content": [{
                                "component": "VChip",
                                "props": {"size": "x-small", "variant": "flat", "color": "success" if ok else "error"},
                                "text": "连通" if ok else "连接超时",
                            }],
                        },
                        {
                            "component": "td",
                            "props": {"class": "text-no-wrap"},
                            "text": f"{elapsed} ms" if ok and elapsed is not None else "-",
                        },
                        {
                            "component": "td",
                            "props": {"class": "text-no-wrap"},
                            "text": str(info.get("at") or "-"),
                        },
                    ],
                })
        content.append({
            "component": "VCard",
            "props": {"variant": "outlined", "class": "mb-4"},
            "content": [{
                "component": "VCardText",
                "content": [
                    {
                        "component": "div",
                        "props": {"class": "text-subtitle-1 font-weight-medium mb-2"},
                        "text": "Web 代理测速结果",
                    },
                    {
                        "component": "VTable",
                        "props": {"hover": True, "density": "compact"},
                        "content": [
                            {
                                "component": "thead",
                                "content": [{
                                    "component": "tr",
                                    "content": [
                                        {"component": "th", "props": {"class": "text-start"}, "text": "代理域名"},
                                        {"component": "th", "props": {"class": "text-start"}, "text": "状态"},
                                        {"component": "th", "props": {"class": "text-start"}, "text": "延迟"},
                                        {"component": "th", "props": {"class": "text-start"}, "text": "测试时间"},
                                    ],
                                }],
                            },
                            {
                                "component": "tbody",
                                "content": speed_rows or [{
                                    "component": "tr",
                                    "content": [{
                                        "component": "td",
                                        "props": {"colspan": 4, "class": "text-center text-medium-emphasis py-4"},
                                        "text": "暂无测速结果，可在配置中勾选「测试 Web 代理速度」并保存",
                                    }],
                                }],
                            },
                        ],
                    },
                ],
            }],
        })

        # 当前生效的 hosts 记录
        preview = str(status.get("preview") or "")
        content.append({
            "component": "VCard",
            "props": {"variant": "outlined"},
            "content": [{
                "component": "VCardText",
                "content": [
                    {
                        "component": "div",
                        "props": {"class": "d-flex flex-wrap align-center ga-2 mb-2"},
                        "content": [
                            {
                                "component": "span",
                                "props": {"class": "text-subtitle-1 font-weight-medium"},
                                "text": "当前生效的托管 hosts 记录",
                            },
                            {
                                "component": "span",
                                "props": {"class": "text-caption text-medium-emphasis"},
                                "text": f"共 {status.get('total', 0)} 条（其中 IPv6 {status.get('ipv6', 0)} 条）",
                            },
                        ],
                    },
                    {
                        "component": "div",
                        "props": {
                            "style": {
                                "whiteSpace": "pre-wrap",
                                "wordBreak": "break-all",
                                "fontFamily": "ui-monospace, SFMono-Regular, Consolas, monospace",
                                "fontSize": "12px",
                                "lineHeight": "1.7",
                                "maxHeight": "360px",
                                "overflow": "auto",
                                "padding": "10px 12px",
                                "borderRadius": "6px",
                                "backgroundColor": "rgba(128, 128, 128, 0.08)",
                            },
                        },
                        "text": preview or "暂无同步记录",
                    },
                ],
            }],
        })

        return [{
            "component": "VRow",
            "content": [{
                "component": "VCol",
                "props": {"cols": 12},
                "content": content,
            }],
        }]

    # ------------------------------------------------------------------
    # 状态与辅助方法
    # ------------------------------------------------------------------

    @staticmethod
    def _normalize_hours(value: Any) -> int:
        """规范化检查更新间隔（小时）：非法值回落默认，数值限制在允许范围内。"""
        if value is None or value == "":
            return DEFAULT_UPDATE_HOURS
        try:
            hours = int(float(value))
        except (TypeError, ValueError):
            return DEFAULT_UPDATE_HOURS
        return max(MIN_UPDATE_HOURS, min(MAX_UPDATE_HOURS, hours))

    @staticmethod
    def _normalize_proxy(value: Any) -> str:
        """规范化代理前缀：直连返回空字符串，其余确保以 / 结尾。"""
        text = str(value or "").strip()
        if not text or text.lower() == DIRECT_VALUE:
            return ""
        if not text.endswith("/"):
            text += "/"
        return text

    def _status_summary(self, status: Dict[str, Any]) -> str:
        """生成配置页顶部状态提示文案。"""
        if not self._enabled:
            return "插件当前已停用，不会修改 hosts 文件。"
        if not status:
            return "插件已启用，尚未执行同步；保存配置后会自动执行首次同步。"
        state = "成功" if status.get("success") else "失败"
        text = (
            f"已启用 · 上次同步 {status.get('time', '-')} {state} · "
            f"写入 {status.get('total', 0)} 条（在线 {status.get('online', 0)} · 手动 {status.get('manual', 0)}）"
        )
        message = str(status.get("message") or "").strip()
        if message:
            text += f" · {message}"
        gproxy = self.get_data("github_proxy") or {}
        if isinstance(gproxy, dict) and "value" in gproxy:
            value = str(gproxy.get("value") or "")
            label = value if value else "直连（已清空）"
            if not gproxy.get("success", True):
                label += "（写入失败）"
            text += f" · GITHUB_PROXY：{label}"
        return text

    def _proxy_items(self) -> List[Dict[str, str]]:
        """构造 Web 代理域名下拉选项，附带最近一次测速结果。"""
        speed = self.get_data("proxy_speed") or {}
        items: List[Dict[str, str]] = [{"title": "直连（不使用代理前缀）", "value": DIRECT_VALUE}]
        for preset in PROXY_PRESETS:
            prefix = self._normalize_proxy(preset)
            if not prefix:
                continue
            title = prefix
            info = speed.get(prefix) if isinstance(speed, dict) else None
            if isinstance(info, dict):
                title = self._speed_line(prefix, info)
            items.append({"title": title, "value": prefix})
        current = self._proxy_domain or DIRECT_VALUE
        if current not in [item["value"] for item in items]:
            items.append({"title": current, "value": current})
        return items

    @staticmethod
    def _strip_ui_config(config: Dict[str, Any]) -> Dict[str, Any]:
        """剔除仅用于配置页渲染的 UI 字段，避免写入持久化配置。"""
        return {k: v for k, v in dict(config or {}).items() if k not in UI_ONLY_CONFIG_KEYS}

    def _persist_proxy_domain(self, prefix: str) -> None:
        """将可用的代理前缀写回持久化配置，作为下次默认。"""
        with self._sync_lock:
            config = self._strip_ui_config(self.get_config() or {})
            config["proxy_domain"] = prefix or DIRECT_VALUE
            self.update_config(config)

    def _clear_speed_test_flag(self) -> None:
        """将持久化配置中的测速开关复位为关闭。"""
        with self._sync_lock:
            self._test_speed = False
            config = self._strip_ui_config(self.get_config() or {})
            if config.get("test_speed"):
                config["test_speed"] = False
                self.update_config(config)

    # ------------------------------------------------------------------
    # GITHUB_PROXY 同步（写入 config/app.env）
    # ------------------------------------------------------------------

    def _resolve_app_env_path(self) -> Path:
        """定位 MoviePilot 的 app.env：优先宿主配置目录，其次按容器 / 本地约定回退。"""
        if self._app_env_path is not None:
            return Path(self._app_env_path)
        try:
            from app.utils.system import SystemUtils
            return Path(SystemUtils.get_env_path())
        except Exception:
            pass
        try:
            from app.core.config import settings
            return Path(settings.CONFIG_PATH) / APP_ENV_FILENAME
        except Exception:
            pass
        config_dir = str(os.getenv("CONFIG_DIR") or "").strip()
        if config_dir:
            return Path(config_dir) / APP_ENV_FILENAME
        if os.path.isdir("/config"):
            return Path("/config") / APP_ENV_FILENAME
        return Path("config") / APP_ENV_FILENAME

    @staticmethod
    def _read_env_value(content: str, key: str) -> Optional[str]:
        """读取 env 文本中指定键的值（忽略注释行，兼容 export 前缀与引号）。"""
        for raw in (content or "").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:].strip()
            if "=" not in line:
                continue
            name, value = line.split("=", 1)
            if name.strip() != key:
                continue
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                value = value[1:-1]
            return value
        return None

    @staticmethod
    def _upsert_env_content(content: str, key: str, value: str) -> str:
        """更新 env 文本中的键值：保留注释与其他配置项，重复键只保留首个。"""
        new_line = f"{key}={value}"
        output: List[str] = []
        replaced = False
        for raw in (content or "").splitlines():
            stripped = raw.strip()
            body = stripped[7:].strip() if stripped.startswith("export ") else stripped
            if body and not body.startswith("#") and "=" in body and body.split("=", 1)[0].strip() == key:
                if not replaced:
                    output.append(f"export {new_line}" if stripped.startswith("export ") else new_line)
                    replaced = True
                continue
            output.append(raw)
        if not replaced:
            output.append(new_line)
        return "\n".join(output).rstrip("\n") + "\n"

    @staticmethod
    def _assign_setting_attr(settings_obj: Any, value: str) -> None:
        """同步宿主内存中的 GITHUB_PROXY，使当前进程立即生效。"""
        if settings_obj is not None and hasattr(settings_obj, GITHUB_PROXY_KEY):
            try:
                setattr(settings_obj, GITHUB_PROXY_KEY, value)
            except Exception:
                pass

    def _write_app_env_proxy(self, path: Path, value: str) -> Tuple[bool, bool, str]:
        """把 GITHUB_PROXY 写入 app.env 并同步宿主内存配置，返回（成功, 是否修改, 说明）。"""
        settings_obj = None
        try:
            from app.core.config import settings as settings_obj
        except Exception:
            settings_obj = None

        # 优先调用宿主配置更新接口（同时更新 app.env、内存配置与日志配置）
        updater = getattr(settings_obj, "update_setting", None) if settings_obj is not None else None
        if callable(updater):
            current = str(getattr(settings_obj, GITHUB_PROXY_KEY, "") or "")
            if current == value:
                return True, False, "已是当前值"
            try:
                ok, message = updater(GITHUB_PROXY_KEY, value)
            except Exception as err:
                ok, message = False, str(err)
            if ok:
                return True, True, str(message or "已写入")
            if ok is False:
                return False, False, str(message or "宿主拒绝修改")

        # 宿主无该接口（或接口未处理）时，直接维护 app.env
        try:
            content = path.read_text(encoding="utf-8") if path.exists() else ""
        except OSError as err:
            return False, False, f"读取 {path} 失败：{err}"
        if path.exists() and self._read_env_value(content, GITHUB_PROXY_KEY) == value:
            self._assign_setting_attr(settings_obj, value)
            return True, False, "已是当前值"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(self._upsert_env_content(content, GITHUB_PROXY_KEY, value), encoding="utf-8")
        except OSError as err:
            return False, False, f"写入 {path} 失败：{err}"
        self._assign_setting_attr(settings_obj, value)
        return True, True, "已写入"

    def _publish_github_proxy(self, prefix: str) -> Dict[str, Any]:
        """把可用代理（直连为空字符串）同步写入 config/app.env 的 GITHUB_PROXY。"""
        value = self._normalize_proxy(prefix)
        record: Dict[str, Any] = {
            "value": value, "path": "", "changed": False,
            "success": False, "message": "", "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        if not self._github_proxy_auto:
            record["message"] = "未开启「同步写入 GITHUB_PROXY」"
            return record
        if not self._enabled:
            record["message"] = "插件未启用，不修改 GITHUB_PROXY"
            return record

        path = self._resolve_app_env_path()
        record["path"] = str(path)
        env_override = str(os.environ.get(GITHUB_PROXY_KEY) or "").strip()
        try:
            with _APP_ENV_LOCK:
                ok, changed, message = self._write_app_env_proxy(path, value)
        except Exception as err:
            ok, changed, message = False, False, str(err)
        record["success"] = ok
        record["changed"] = changed
        record["message"] = message
        if env_override:
            record["message"] = f"{message}（注意：检测到环境变量 GITHUB_PROXY={env_override}，重启后环境变量优先）"
        self.save_data("github_proxy", record)
        if ok and changed:
            logger.info(f"MyHosts：已将 Web 代理 {value or '直连（清空）'} 写入 {path} 的 {GITHUB_PROXY_KEY}")
        elif not ok:
            logger.warning(f"MyHosts：写入 {path} 的 {GITHUB_PROXY_KEY} 失败：{message}")
        else:
            logger.debug(f"MyHosts：{GITHUB_PROXY_KEY} 无需修改：{message}")
        return record

    def _pick_github_proxy(self, results: Dict[str, Dict[str, Any]]) -> str:
        """从测速结果中选出应写入 GITHUB_PROXY 的代理：当前代理可用则沿用，否则取最快；全部不可用返回空（默认直连）。"""
        current = self._proxy_domain
        if current:
            info = results.get(current)
            if isinstance(info, dict) and info.get("ok"):
                return current
        reachable = sorted(
            (info.get("ms") or 0, prefix)
            for prefix, info in results.items()
            if isinstance(info, dict) and info.get("ok")
        )
        return reachable[0][1] if reachable else ""

    def _fallback_to_direct(self) -> None:
        """所有 Web 代理均不可用时切回直连（持久化）并清空 GITHUB_PROXY。"""
        if not self._enabled:
            return
        if self._proxy_domain:
            logger.info("MyHosts：所有 Web 代理均不可用，已切换为直连")
            self._proxy_domain = ""
            self._persist_proxy_domain("")
        self._publish_github_proxy("")

    # ------------------------------------------------------------------
    # hosts 解析与校验
    # ------------------------------------------------------------------

    @staticmethod
    def _is_ip(value: str) -> bool:
        """判断字符串是否为合法的 IPv4 / IPv6 地址。"""
        try:
            ipaddress.ip_address(value)
            return True
        except ValueError:
            return False

    @staticmethod
    def _is_hostname(value: str) -> bool:
        """判断字符串是否为合法主机名。"""
        return bool(value) and len(value) <= 253 and bool(_HOSTNAME_RE.match(value))

    def _parse_manual_hosts(self, text: str) -> Tuple["OrderedDict[str, str]", List[str]]:
        """解析并校验手动 hosts 文本，返回（记录表, 错误行列表）。"""
        records: "OrderedDict[str, str]" = OrderedDict()
        errors: List[str] = []
        for index, raw in enumerate((text or "").splitlines(), start=1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            body = line.split("#", 1)[0].strip()
            if not body:
                continue
            parts = body.split()
            if len(parts) != 2 or not self._is_ip(parts[0]) or not self._is_hostname(parts[1]):
                errors.append(f"第 {index} 行：{line}（格式应为：ip host）")
                continue
            records[parts[1].lower()] = parts[0]
        return records, errors

    def _parse_online_hosts(self, text: str, kind: str) -> "OrderedDict[str, str]":
        """
        解析在线 hosts 列表文本。
        :param text: 列表内容
        :param kind: 来源类型，ipv4 仅取 IPv4 记录，ipv6 仅取 IPv6 记录，extra 仅取 IPv4 记录
        """
        records: "OrderedDict[str, str]" = OrderedDict()
        want_version = 6 if kind == "ipv6" else 4
        for raw in (text or "").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            body = line.split("#", 1)[0].strip()
            if not body:
                continue
            parts = body.split()
            if len(parts) < 2:
                continue
            try:
                address = ipaddress.ip_address(parts[0])
            except ValueError:
                continue
            if address.version != want_version:
                continue
            for host in parts[1:]:
                host_key = host.lower()
                if not self._is_hostname(host_key):
                    continue
                if host_key not in records:
                    records[host_key] = parts[0]
        return records

    # ------------------------------------------------------------------
    # hosts 读写
    # ------------------------------------------------------------------

    @staticmethod
    def _strip_managed_block(content: str) -> str:
        """移除 hosts 内容中旧的托管区块。"""
        kept: List[str] = []
        inside = False
        for line in content.splitlines():
            stripped = line.strip()
            if stripped in (BEGIN_MARK, LEGACY_BEGIN_MARK):
                inside = True
                continue
            if inside:
                if stripped in (END_MARK, LEGACY_END_MARK):
                    inside = False
                continue
            kept.append(line)
        return "\n".join(kept)

    @staticmethod
    def _build_managed_block(merged: "OrderedDict[str, str]", now: datetime) -> str:
        """生成包含起止标记的托管 hosts 区块文本。"""
        lines = [
            BEGIN_MARK,
            f"# 由 MoviePilot 插件「MyHosts」自动维护，请勿手动修改（{now:%Y-%m-%d %H:%M:%S}）",
        ]
        for host, ip in merged.items():
            lines.append(f"{ip} {host}")
        lines.append(END_MARK)
        return "\n".join(lines)

    def _write_hosts(self, block_text: str, managed_hosts: set) -> None:
        """将托管区块写入 hosts：保留系统内容，并清理托管域名在区块外的旧记录。"""
        path = self._hosts_path
        try:
            current = path.read_text(encoding="utf-8", errors="ignore")
        except FileNotFoundError:
            current = ""
        cleaned = self._strip_managed_block(current)

        kept: List[str] = []
        for line in cleaned.splitlines():
            stripped = line.strip()
            if stripped and not stripped.startswith("#"):
                tokens = stripped.split()
                if len(tokens) >= 2:
                    hosts = [token.split("#", 1)[0].lower() for token in tokens[1:]]
                    if any(host in managed_hosts for host in hosts):
                        continue
            kept.append(line)

        body = "\n".join(kept).strip("\n")
        content = f"{body}\n\n{block_text}\n" if body else f"{block_text}\n"
        path.write_text(content, encoding="utf-8")

    # ------------------------------------------------------------------
    # 在线拉取与代理测速
    # ------------------------------------------------------------------

    def _fetch_with_proxy(self, url: str) -> Tuple[str, str]:
        """按当前代理及预设顺位拉取远程文本，返回（文本, 实际使用的代理前缀）。"""
        candidates: List[str] = [self._proxy_domain]
        for preset in PROXY_PRESETS:
            prefix = self._normalize_proxy(preset)
            if prefix and prefix not in candidates:
                candidates.append(prefix)

        # 兜底直连：所有代理都不通时按直连拉取
        if "" not in candidates:
            candidates.append("")

        failures: List[str] = []
        for prefix in candidates:
            label = prefix or "直连"
            full_url = f"{prefix}{url}" if prefix else url
            try:
                res = RequestUtils(timeout=FETCH_TIMEOUT).get_res(full_url)
                if res is None or getattr(res, "status_code", 0) != 200:
                    status_code = getattr(res, "status_code", None) if res is not None else None
                    failures.append(f"{label}：HTTP {status_code}" if status_code else f"{label}：连接失败")
                    continue
                text = res.text or ""
                if not text.strip():
                    failures.append(f"{label}：返回内容为空")
                    continue
                if prefix != self._proxy_domain:
                    logger.info(f"MyHosts：当前代理不可用，已自动切换为 {label}")
                    self._proxy_domain = prefix
                    self._persist_proxy_domain(prefix)
                self._publish_github_proxy(prefix)
                return text, prefix
            except Exception as err:
                failures.append(f"{label}：{err}")
        raise RuntimeError("；".join(failures) or "没有可用的下载地址")

    @staticmethod
    def _speed_target() -> str:
        """测速目标地址：优先使用配置的 IPv4 列表地址。"""
        return DEFAULT_IPV4_URL

    def _execute_speed_test(self) -> Dict[str, Dict[str, Any]]:
        """并发测试全部 Web 代理地址的连通性与延迟，保存并返回结果。"""
        target = self._ipv4_url or self._speed_target()
        proxies = [
            prefix
            for prefix in (self._normalize_proxy(preset) for preset in PROXY_PRESETS)
            if prefix
        ]
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        results: Dict[str, Dict[str, Any]] = {}

        def probe(prefix: str) -> Tuple[str, Dict[str, Any]]:
            """测试单个代理前缀到目标地址的连通性与耗时。"""
            started = time.monotonic()
            try:
                res = RequestUtils(timeout=SPEED_TIMEOUT).get_res(f"{prefix}{target}")
                elapsed = int((time.monotonic() - started) * 1000)
                if res is None:
                    return prefix, {"ok": False, "ms": None, "at": timestamp, "reason": "连接超时"}
                status_code = getattr(res, "status_code", 0)
                if status_code != 200:
                    return prefix, {"ok": False, "ms": None, "at": timestamp, "reason": f"HTTP {status_code}"}
                if not (res.text or "").strip():
                    return prefix, {"ok": False, "ms": None, "at": timestamp, "reason": "返回内容为空"}
                return prefix, {"ok": True, "ms": elapsed, "at": timestamp, "reason": ""}
            except Exception as err:
                detail = str(err).lower()
                if any(key in detail for key in ("resolve", "getaddrinfo", "name or service", "nodename")):
                    reason = "域名解析失败"
                else:
                    reason = "连接失败"
                return prefix, {"ok": False, "ms": None, "at": timestamp, "reason": reason}

        with ThreadPoolExecutor(max_workers=max(len(proxies), 1)) as pool:
            futures = [pool.submit(probe, prefix) for prefix in proxies]
            for future in as_completed(futures):
                prefix, info = future.result()
                results[prefix] = info

        self.save_data("proxy_speed", results)
        logger.info(f"MyHosts：Web 代理测速完成：{results}")
        picked = self._pick_github_proxy(results)
        if picked:
            self._publish_github_proxy(picked)
        else:
            self._fallback_to_direct()
        return results

    def _speed_line(self, prefix: str, info: Dict[str, Any]) -> str:
        """将单个代理的测速结果格式化为一行文本。"""
        if info.get("ok"):
            return f"{prefix} · 通 {info.get('ms', 0)} ms"
        reason = info.get("reason") or "连接超时"
        return f"{prefix} · {reason} · 不通"

    def _format_speed_report(self, results: Dict[str, Dict[str, Any]]) -> Tuple[str, str]:
        """生成测速报告文本与最快可用代理；最快为空表示全部不可用。"""
        ordered = [p for p in (self._normalize_proxy(x) for x in PROXY_PRESETS) if p]
        for key in results:
            if key not in ordered:
                ordered.append(key)
        lines = [self._speed_line(prefix, results[prefix]) for prefix in ordered if prefix in results]
        reachable = [
            (results[prefix].get("ms") or 0, prefix)
            for prefix in ordered
            if prefix in results and results[prefix].get("ok")
        ]
        reachable.sort()
        fastest = reachable[0][1] if reachable else ""
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        head = f"测速时间：{now} · 共 {len(lines)} 个地址 · 可用 {len(reachable)} 个"
        if fastest:
            head += f" · 最快：{fastest}（{reachable[0][0]} ms）"
        else:
            head += " · 暂无可用地址"
        return head + "\n" + "\n".join(lines), fastest

    def _run_speed_test(self) -> None:
        """保存配置触发的异步测速入口：测速后自动取消勾选「测试 Web 代理速度」。"""
        try:
            results = self._execute_speed_test()
            logger.info(f"MyHosts：保存触发的测速完成，可用 {sum(1 for v in results.values() if v.get('ok'))} 个")
        except Exception as err:
            logger.error(f"MyHosts：Web 代理测速失败：{err}")
        finally:
            self._clear_speed_test_flag()

    # ------------------------------------------------------------------
    # 同步主流程
    # ------------------------------------------------------------------

    def sync_hosts(self) -> None:
        """同步 hosts：合并在线订阅与手动 hosts 后写入 /etc/hosts。"""
        if not self._enabled:
            logger.debug("MyHosts：插件未启用，跳过同步")
            return
        if not self._sync_lock.acquire(blocking=False):
            logger.info("MyHosts：已有同步任务在执行，跳过本次")
            return
        try:
            self._sync_hosts_locked()
        except Exception as err:
            logger.error(f"MyHosts：同步异常：{err}")
            self._save_failure_status(f"同步异常：{err}")
        finally:
            self._sync_lock.release()

    def _sync_hosts_locked(self) -> None:
        """在持有同步锁的情况下执行一次完整同步。"""
        started_at = datetime.now()
        manual_map, manual_errors = self._parse_manual_hosts(self._manual_hosts)

        online_map: "OrderedDict[str, str]" = OrderedDict()
        source_reports: List[Dict[str, Any]] = []
        online_attempted = 0
        online_succeeded = 0

        if self._online_enabled:
            sources: List[Tuple[str, str, str]] = []
            if self._ipv4_url:
                sources.append(("ipv4", "IPv4 列表", self._ipv4_url))
            if self._ipv6_url:
                if self._write_ipv6:
                    sources.append(("ipv6", "IPv6 列表", self._ipv6_url))
                else:
                    source_reports.append({
                        "name": "IPv6 列表",
                        "url": self._ipv6_url,
                        "ok": True,
                        "count": 0,
                        "via": "-",
                        "message": "未开启「写入 IPv6 记录」，已跳过",
                    })
            if self._extra_url:
                sources.append(("extra", "额外列表", self._extra_url))
            online_attempted = len(sources)

            for kind, name, url in sources:
                try:
                    text, prefix = self._fetch_with_proxy(url)
                    online_succeeded += 1
                    parsed = self._parse_online_hosts(text, kind)
                    added = 0
                    for host, ip in parsed.items():
                        if host not in online_map:
                            online_map[host] = ip
                            added += 1
                    source_reports.append({
                        "name": name,
                        "url": url,
                        "ok": True,
                        "count": added,
                        "via": prefix or "直连",
                        "message": "",
                    })
                except Exception as err:
                    logger.warning(f"MyHosts：拉取 {name} 失败：{err}")
                    source_reports.append({
                        "name": name,
                        "url": url,
                        "ok": False,
                        "count": 0,
                        "via": "-",
                        "message": str(err),
                    })

            # 所有在线来源均失败时保留现有 hosts，避免误删仍可用的记录；
            # 同时按规则默认直连（切回 direct）并清空 GITHUB_PROXY
            if online_attempted and online_succeeded == 0:
                self._fallback_to_direct()
                self._save_failure_status(
                    "在线订阅列表全部拉取失败，已保留现有 hosts 不变",
                    errors=manual_errors,
                    sources=source_reports,
                )
                return

        # 合并：在线记录在前，手动 hosts 覆盖同名域名（手动优先）
        merged: "OrderedDict[str, str]" = OrderedDict()
        for host, ip in online_map.items():
            merged[host] = ip
        for host, ip in manual_map.items():
            merged[host] = ip

        block_text = self._build_managed_block(merged, started_at)
        try:
            self._write_hosts(block_text, set(merged.keys()))
        except Exception as err:
            logger.error(f"MyHosts：写入 {self._hosts_path} 失败：{err}")
            self._save_failure_status(
                f"写入 {self._hosts_path} 失败：{err}",
                errors=manual_errors,
                sources=source_reports,
            )
            return

        manual_count = len(manual_map)
        online_count = max(len(merged) - manual_count, 0)
        ipv6_count = sum(1 for ip in merged.values() if ":" in ip)

        failed_sources = [item for item in source_reports if not item.get("ok")]
        message = ""
        if failed_sources:
            message = "部分来源失败：" + "、".join(str(item.get("name")) for item in failed_sources)

        status = {
            "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "success": True,
            "message": message,
            "total": len(merged),
            "online": online_count,
            "manual": manual_count,
            "ipv6": ipv6_count,
            "errors": manual_errors,
            "sources": source_reports,
            "proxy": self._proxy_domain or "直连",
            "preview": block_text,
        }
        self.save_data("status", status)
        logger.info(
            f"MyHosts：同步完成，写入 {len(merged)} 条"
            f"（在线 {online_count} · 手动 {manual_count}，其中 IPv6 {ipv6_count} 条）"
        )

    def _save_failure_status(self, message: str, errors: Optional[List[str]] = None,
                             sources: Optional[List[Dict[str, Any]]] = None) -> None:
        """记录失败状态，同时保留上次成功写入的统计与预览内容。"""
        previous = self.get_data("status") or {}
        status = {
            "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "success": False,
            "message": message,
            "total": previous.get("total", 0),
            "online": previous.get("online", 0),
            "manual": previous.get("manual", 0),
            "ipv6": previous.get("ipv6", 0),
            "errors": errors if errors is not None else previous.get("errors", []),
            "sources": sources if sources is not None else previous.get("sources", []),
            "proxy": self._proxy_domain or "直连",
            "preview": previous.get("preview", ""),
        }
        self.save_data("status", status)
        logger.warning(f"MyHosts：同步失败：{message}")
