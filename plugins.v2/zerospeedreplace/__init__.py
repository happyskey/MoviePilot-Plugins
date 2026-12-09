"""
零速撞种自动换种
参考 leG09/MoviePilot-Plugins 的 qboptimizer：
- get_torrents() 取全部任务（含 stalledDL）
- 状态 downloading / stalledDL
- 删种优先 qbc.torrents_delete
- onlyonce 用 BackgroundScheduler date 触发（与 qboptimizer 一致）
- 周期任务用 get_service + CronTrigger
- 0.2.9 修复：
  1. BDMV检测只看真实文件列表（不再用种子名，避免BMDru误判）
  2. 修复 MediaInfo 导入兼容问题
"""
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

import pytz
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from app.core.config import settings
from app.db.downloadhistory_oper import DownloadHistoryOper
from app.helper.downloader import DownloaderHelper
from app.log import logger
from app.plugins import _PluginBase
from app.schemas import NotificationType, ServiceInfo


class ZeroSpeedReplace(_PluginBase):
    plugin_name = "零速撞种换种"
    plugin_desc = "下载速度长期为0时自动删种并换种；真实BDMV目录结构无论有无速度均直接删除换种"
    plugin_icon = "https://raw.githubusercontent.com/jxxghp/MoviePilot-Plugins/main/icons/download.png"
    plugin_version = "0.3.8"
    plugin_author = "community"
    author_url = "https://github.com/jxxghp/MoviePilot-Plugins"
    plugin_config_prefix = "zerospeedreplace_"
    plugin_order = 25
    auth_level = 1

    _enabled = False
    _notify = False
    _onlyonce = False
    _only_mp_tag = True
    _mp_tag = "MOVIEPILOT"
    _min_runtime_min = 10
    _zero_speed_kb = 5
    _delete_files = False
    _auto_replace = True
    _cron = "*/5 * * * *"
    _max_per_run = 3
    _downloader = None
    _blacklist_hours = 24
    _max_downloaded_mb = 100
    _bdmv_force_delete = True   # 真实BDMV目录无论有无速度，直接删除换种
    _retry_delays = [30, 60, 120, 300]  # 搜索失败后的重试间隔（秒）

    _scheduler = None
    _downloadhis = None
    _downloader_helper = None

    def init_plugin(self, config: dict = None):
        self.stop_service()
        self._downloadhis = DownloadHistoryOper()
        self._downloader_helper = DownloaderHelper()

        if config:
            self._enabled = bool(config.get("enabled"))
            self._notify = bool(config.get("notify"))
            self._onlyonce = bool(config.get("onlyonce"))
            self._only_mp_tag = bool(config.get("only_mp_tag", True))
            self._mp_tag = (config.get("mp_tag") or "MOVIEPILOT").strip()
            self._min_runtime_min = int(config.get("min_runtime_min") or 10)
            self._zero_speed_kb = float(config.get("zero_speed_kb") or 5)
            self._delete_files = bool(config.get("delete_files"))
            self._auto_replace = bool(config.get("auto_replace", True))
            self._cron = (config.get("cron") or "*/5 * * * *").strip()
            self._max_per_run = int(config.get("max_per_run") or 3)
            self._max_downloaded_mb = float(config.get("max_downloaded_mb") if config.get("max_downloaded_mb") is not None else 100)
            self._downloader = (config.get("downloader") or "").strip() or None
            self._bdmv_force_delete = bool(config.get("bdmv_force_delete", True))

        if self._onlyonce:
            logger.info(f"{self.plugin_name}: 准备立即运行一次...")
            self._scheduler = BackgroundScheduler(timezone=settings.TZ)
            run_time = datetime.now(tz=pytz.timezone(settings.TZ)) + timedelta(seconds=3)
            self._scheduler.add_job(
                func=self.run_once,
                trigger="date",
                run_date=run_time,
                name=f"{self.plugin_name}-once",
            )
            self._onlyonce = False
            cfg = dict(config or {})
            cfg.update({
                "enabled": self._enabled,
                "notify": self._notify,
                "onlyonce": False,
                "only_mp_tag": self._only_mp_tag,
                "mp_tag": self._mp_tag,
                "min_runtime_min": self._min_runtime_min,
                "zero_speed_kb": self._zero_speed_kb,
                "delete_files": self._delete_files,
                "auto_replace": self._auto_replace,
                "cron": self._cron,
                "max_per_run": self._max_per_run,
                "max_downloaded_mb": self._max_downloaded_mb,
                "downloader": self._downloader or "",
                "bdmv_force_delete": self._bdmv_force_delete,
            })
            self.update_config(cfg)
            if self._scheduler.get_jobs():
                self._scheduler.start()
                logger.info(f"{self.plugin_name}: 立即任务已调度，约3秒后执行")
            else:
                logger.warning(f"{self.plugin_name}: 立即任务调度失败")
        elif self._enabled:
            logger.info(
                f"{self.plugin_name}: 已启用，周期 {self._cron}，"
                f"等待系统定时服务；也可勾选「立即运行一次」后保存"
            )

    def get_state(self) -> bool:
        return bool(self._enabled and self._cron)

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        return []

    def get_api(self) -> List[Dict[str, Any]]:
        return []

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        return [
            {
                "component": "VForm",
                "content": [
                    {
                        "component": "VRow",
                        "content": [
                            {"component": "VCol", "props": {"cols": 12, "md": 3}, "content": [
                                {"component": "VSwitch", "props": {"model": "enabled", "label": "启用插件"}}]},
                            {"component": "VCol", "props": {"cols": 12, "md": 3}, "content": [
                                {"component": "VSwitch", "props": {"model": "onlyonce", "label": "立即运行一次"}}]},
                            {"component": "VCol", "props": {"cols": 12, "md": 3}, "content": [
                                {"component": "VSwitch", "props": {"model": "notify", "label": "发送通知"}}]},
                            {"component": "VCol", "props": {"cols": 12, "md": 3}, "content": [
                                {"component": "VSwitch", "props": {"model": "auto_replace", "label": "自动换种"}}]},
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [
                                {"component": "VSwitch", "props": {"model": "only_mp_tag", "label": "仅处理指定标签"}}]},
                            {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [
                                {"component": "VTextField", "props": {"model": "mp_tag", "label": "标签名", "placeholder": "MOVIEPILOT"}}]},
                            {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [
                                {"component": "VSwitch", "props": {"model": "delete_files", "label": "删除文件（普通种子）"}}]},
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {"component": "VCol", "props": {"cols": 12, "md": 6}, "content": [
                                {"component": "VSwitch", "props": {
                                    "model": "bdmv_force_delete",
                                    "label": "真实BDMV目录无论有无速度直接删除换种"
                                }}]},
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {"component": "VCol", "props": {"cols": 12, "md": 3}, "content": [
                                {"component": "VTextField", "props": {"model": "min_runtime_min", "label": "最少运行分钟", "type": "number"}}]},
                            {"component": "VCol", "props": {"cols": 12, "md": 3}, "content": [
                                {"component": "VTextField", "props": {"model": "zero_speed_kb", "label": "零速阈值KB/s", "type": "number"}}]},
                            {"component": "VCol", "props": {"cols": 12, "md": 3}, "content": [
                                {"component": "VTextField", "props": {"model": "max_per_run", "label": "每轮最多处理", "type": "number"}}]},
                            {"component": "VCol", "props": {"cols": 12, "md": 3}, "content": [
                                {"component": "VTextField", "props": {"model": "cron", "label": "Cron", "placeholder": "*/5 * * * *"}}]},
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {"component": "VCol", "props": {"cols": 12, "md": 6}, "content": [
                                {"component": "VTextField", "props": {
                                    "model": "max_downloaded_mb",
                                    "label": "已下载小于(MB)才处理（普通种子）",
                                    "type": "number",
                                    "placeholder": "100，0表示不限制",
                                    "hint": "普通种子已下载量达到或超过此值则跳过；真实BDMV不受此限制",
                                    "persistent-hint": True,
                                }}]},
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {"component": "VCol", "props": {"cols": 12}, "content": [
                                {"component": "VTextField", "props": {"model": "downloader", "label": "下载器名称(空=默认)", "placeholder": "留空使用默认下载器"}}]},
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {"component": "VCol", "props": {"cols": 12}, "content": [
                                {"component": "VAlert", "props": {
                                    "type": "info", "variant": "tonal",
                                    "text": "BDMV检测已改为【只看文件列表是否真实存在 BDMV/ 目录】，不再用种子名称判断，避免类似 BMDru 的误删。",
                                }}]},
                        ],
                    },
                ],
            }
        ], {
            "enabled": False, "onlyonce": False, "notify": True, "auto_replace": True,
            "only_mp_tag": True, "mp_tag": "MOVIEPILOT", "delete_files": False,
            "bdmv_force_delete": True,
            "min_runtime_min": 10, "zero_speed_kb": 5, "max_per_run": 3,
            "max_downloaded_mb": 100,
            "cron": "*/5 * * * *", "downloader": "",
        }

    def get_page(self) -> List[dict]:
        return []

    def get_service(self) -> List[Dict[str, Any]]:
        if self.get_state():
            try:
                trigger = CronTrigger.from_crontab(self._cron)
            except Exception as e:
                logger.error(f"{self.plugin_name}: Cron无效 {self._cron}: {e}")
                trigger = CronTrigger.from_crontab("*/5 * * * *")
            return [{
                "id": "ZeroSpeedReplace",
                "name": "零速撞种换种服务",
                "trigger": trigger,
                "func": self.run_once,
                "kwargs": {},
            }]
        return []

    def stop_service(self):
        try:
            if self._scheduler:
                self._scheduler.remove_all_jobs()
                if self._scheduler.running:
                    self._scheduler.shutdown(wait=False)
                self._scheduler = None
        except Exception as e:
            logger.error(f"{self.plugin_name}: 停止调度器失败: {e}")

    def _get_downloader_service(self) -> Optional[ServiceInfo]:
        if not self._downloader_helper:
            self._downloader_helper = DownloaderHelper()
        if self._downloader:
            return self._downloader_helper.get_service(name=self._downloader)
        if hasattr(self._downloader_helper, "get_default_downloader"):
            return self._downloader_helper.get_default_downloader()
        return None

    def _fetch_torrents(self, downloader_obj) -> List[Any]:
        torrents = []
        try:
            result = downloader_obj.get_torrents()
            if isinstance(result, tuple):
                torrents, error = result
                if error:
                    logger.warning(f"{self.plugin_name}: get_torrents 错误: {error}")
            elif isinstance(result, list):
                torrents = result
            else:
                torrents = result or []
        except Exception as e:
            logger.error(f"{self.plugin_name}: get_torrents 失败: {e}")
            try:
                torrents = downloader_obj.get_downloading_torrents() or []
            except Exception as e2:
                logger.error(f"{self.plugin_name}: get_downloading_torrents 失败: {e2}")
        return list(torrents or [])

    def _torrent_state(self, torrent) -> str:
        state = getattr(torrent, "state", None) or getattr(torrent, "status", None) or ""
        if hasattr(state, "value"):
            state = state.value
        return str(state or "").lower()

    def _torrent_speed_kb(self, torrent) -> float:
        dlspeed = getattr(torrent, "dlspeed", None)
        if dlspeed is None:
            dlspeed = getattr(torrent, "download_speed", None) or 0
        try:
            return float(dlspeed) / 1024.0
        except Exception:
            return 0.0

    def _torrent_downloaded_mb(self, torrent) -> float:
        for attr in ("completed", "downloaded", "total_downloaded", "downloaded_session"):
            val = getattr(torrent, attr, None)
            if val is None:
                continue
            try:
                v = float(val)
                if v < 0:
                    continue
                return v / (1024.0 * 1024.0)
            except Exception:
                continue
        try:
            size = float(getattr(torrent, "size", None) or getattr(torrent, "total_size", 0) or 0)
            progress = self._torrent_progress(torrent)
            if size > 0:
                return size * progress / (1024.0 * 1024.0)
        except Exception:
            pass
        return 0.0

    def _torrent_progress(self, torrent) -> float:
        progress = getattr(torrent, "progress", None)
        if progress is None:
            progress = getattr(torrent, "percentDone", 0) or 0
        try:
            p = float(progress)
            return p / 100.0 if p > 1 else p
        except Exception:
            return 0.0

    def _torrent_added_on(self, torrent) -> Optional[datetime]:
        added = getattr(torrent, "added_on", None) or getattr(torrent, "added_date", None)
        if added is None:
            return None
        try:
            if isinstance(added, datetime):
                return added
            added = float(added)
            if added > 1e12:
                added /= 1000.0
            return datetime.fromtimestamp(added)
        except Exception:
            return None

    def _torrent_tags(self, torrent) -> str:
        tags = getattr(torrent, "tags", None) or getattr(torrent, "labels", None) or ""
        if isinstance(tags, list):
            return ",".join(str(t) for t in tags)
        return str(tags)

    def _is_bdmv_torrent(self, torrent, downloader_obj) -> bool:
        """
        严格检测是否为真实 BDMV 目录结构：
        只看文件列表里是否存在 BDMV/ 目录，完全不使用种子名称判断
        （避免 BMDru / BMD 等组名误判）
        """
        try:
            files = []
            torrent_hash = getattr(torrent, "hash", None) or getattr(torrent, "id", None)

            # 优先用 qBittorrent 原生 API 获取文件列表
            if hasattr(downloader_obj, "qbc") and downloader_obj.qbc and torrent_hash:
                try:
                    files = downloader_obj.qbc.torrents_files(torrent_hash=torrent_hash) or []
                except Exception as e:
                    logger.debug(f"{self.plugin_name}: torrents_files 失败: {e}")

            if not files:
                files = getattr(torrent, "files", None) or []

            if not files:
                logger.info(f"{self.plugin_name}: 无文件列表，无法判定 BDMV")
                return False

            # 打印示例，方便排查
            sample = [str(getattr(f, "name", None) or getattr(f, "path", None) or f or "") for f in files[:15]]
            logger.info(f"{self.plugin_name}: 文件列表示例({len(files)}个): {sample}")

            for f in files:
                path = str(getattr(f, "name", None) or getattr(f, "path", None) or f or "")
                path_upper = path.upper().replace("\\", "/")
                # 必须出现真正的 BDMV 目录（与 0.2.9 相同）
                if "/BDMV/" in path_upper or path_upper.startswith("BDMV/"):
                    logger.info(f"{self.plugin_name}: 检测到真实BDMV目录文件: {path}")
                    return True
            logger.info(f"{self.plugin_name}: 文件列表中未发现 BDMV/ 目录")
            return False
        except Exception as e:
            logger.debug(f"{self.plugin_name}: 检测BDMV失败: {e}")
            return False

    def _delete_torrent(self, downloader_obj, torrent_hash: str, name: str, force_delete_files: bool = None) -> bool:
        delete_files = self._delete_files if force_delete_files is None else force_delete_files
        try:
            if hasattr(downloader_obj, "qbc") and downloader_obj.qbc:
                downloader_obj.qbc.torrents_delete(
                    delete_files=bool(delete_files),
                    torrent_hashes=torrent_hash,
                )
                logger.info(f"{self.plugin_name}: 经 qB API 删除成功: {name} (删文件={delete_files})")
                return True
        except Exception as e:
            logger.warning(f"{self.plugin_name}: qB API 删除失败，回退: {e}")
        try:
            downloader_obj.delete_torrents(delete_file=delete_files, ids=[torrent_hash])
            logger.info(f"{self.plugin_name}: 经封装方法删除: {name} (删文件={delete_files})")
            return True
        except Exception as e:
            logger.error(f"{self.plugin_name}: 删除失败 {name}: {e}")
            return False

    def run_once(self):
        logger.info(f"{self.plugin_name}: ====== 开始检查 ======")
        service = self._get_downloader_service()
        if not service or not getattr(service, "instance", None):
            logger.warning(f"{self.plugin_name}: 未找到可用下载器")
            return

        downloader_obj = service.instance
        downloader_name = getattr(service, "name", "unknown")
        logger.info(f"{self.plugin_name}: 使用下载器 [{downloader_name}]")

        torrents = self._fetch_torrents(downloader_obj)
        logger.info(f"{self.plugin_name}: 获取到 {len(torrents)} 个任务")

        processed = 0
        for torrent in torrents:
            if processed >= self._max_per_run:
                break
            try:
                if self._process_one(torrent, downloader_obj):
                    processed += 1
            except Exception as e:
                logger.error(f"{self.plugin_name}: 处理任务异常: {e}", exc_info=True)

        logger.info(f"{self.plugin_name}: ====== 本轮结束，处理 {processed} 个 ======")

    def _process_one(self, torrent, downloader_obj) -> bool:
        name = getattr(torrent, "name", None) or "未知"
        torrent_hash = getattr(torrent, "hash", None) or getattr(torrent, "id", None)
        if not torrent_hash:
            return False

        if self._is_blacklisted(str(torrent_hash)):
            logger.info(f"{self.plugin_name}: 跳过黑名单 {name}")
            return False

        # 严格检测是否为真实 BDMV 目录（与 0.2.9 相同逻辑）
        is_bdmv = self._is_bdmv_torrent(torrent, downloader_obj)
        logger.info(f"{self.plugin_name}: 检查任务 {name} | BDMV={is_bdmv}")

        # ========== 真实 BDMV：无论有无速度，直接删除换种 ==========
        if is_bdmv and self._bdmv_force_delete:
            state = self._torrent_state(torrent)
            # 只处理下载中/卡顿状态，避免误删已完成做种的
            if state not in (
                "downloading", "stalleddl", "stalled_dl", "pauseddl",
                "queueddl", "metadl", "checkingdl", "allocating", "downloadingmetadata"
            ):
                logger.debug(f"{self.plugin_name}: BDMV跳过非下载状态 {name} state={state}")
                return False

            if self._only_mp_tag and self._mp_tag:
                tags = self._torrent_tags(torrent)
                tag_list = [t.strip() for t in tags.replace(";", ",").split(",") if t.strip()]
                if self._mp_tag not in tag_list:
                    return False

            speed_kb = self._torrent_speed_kb(torrent)
            downloaded_mb = self._torrent_downloaded_mb(torrent)
            logger.info(
                f"{self.plugin_name}: 【真实BDMV无条件删除换种】{name} | state={state} | "
                f"{speed_kb:.1f}KB/s | 已下{downloaded_mb:.1f}MB | {torrent_hash}"
            )

            history = None
            try:
                history = self._downloadhis.get_by_hash(torrent_hash)
            except Exception as e:
                logger.warning(f"{self.plugin_name}: 查历史失败: {e}")

            tmdbid = getattr(history, "tmdbid", None) if history else None
            media_title = (getattr(history, "title", None) if history else None) or name

            # 强制删除文件
            if not self._delete_torrent(downloader_obj, str(torrent_hash), name, force_delete_files=True):
                return False

            self._add_blacklist(torrent_hash=str(torrent_hash), title=name)

            msg = (
                f"【真实BDMV原盘强制删除换种】{media_title}\n"
                f"状态:{state} 速度:{speed_kb:.1f}KB/s 已下:{downloaded_mb:.1f}MB\n"
                f"Hash:{torrent_hash}"
            )

            if not self._auto_replace:
                if self._notify:
                    self.post_message(mtype=NotificationType.Download, title=f"【{self.plugin_name}】", text=msg)
                return True

            if not tmdbid:
                logger.warning(f"{self.plugin_name}: 无 tmdbid，将回退标题搜索换种")

            ok, detail = self._replace_by_tmdbid(tmdbid, media_title, str(torrent_hash), torrent_name=name)
            logger.info(f"{self.plugin_name}: 换种结果 ok={ok} | {detail}")
            if self._notify:
                self.post_message(
                    mtype=NotificationType.Download,
                    title=f"【{self.plugin_name}】BDMV换种{'成功' if ok else '失败'}",
                    text=f"{msg}\ntmdbid={tmdbid}\n{detail}",
                )
            return True

        # ========== 普通种子：零速逻辑 ==========
        state = self._torrent_state(torrent)
        if state not in ("downloading", "stalleddl", "stalled_dl", "pauseddl", "queueddl", "metadl", "checkingdl"):
            return False

        speed_kb = self._torrent_speed_kb(torrent)
        if speed_kb > self._zero_speed_kb:
            return False

        if self._max_downloaded_mb > 0:
            downloaded_mb = self._torrent_downloaded_mb(torrent)
            if downloaded_mb >= float(self._max_downloaded_mb):
                logger.debug(
                    f"{self.plugin_name}: 跳过(已下载过大) {name} "
                    f"{downloaded_mb:.1f}MB >= {self._max_downloaded_mb}MB"
                )
                return False

        if self._only_mp_tag and self._mp_tag:
            tags = self._torrent_tags(torrent)
            tag_list = [t.strip() for t in tags.replace(";", ",").split(",") if t.strip()]
            if self._mp_tag not in tag_list:
                return False

        added_on = self._torrent_added_on(torrent)
        if added_on:
            runtime_min = (datetime.now() - added_on.replace(tzinfo=None)).total_seconds() / 60
        else:
            runtime_min = float(self._min_runtime_min)

        if runtime_min < self._min_runtime_min:
            return False

        downloaded_mb = self._torrent_downloaded_mb(torrent)
        logger.info(
            f"{self.plugin_name}: 候选零速 | {name} | state={state} | "
            f"{speed_kb:.1f}KB/s | 已下{downloaded_mb:.1f}MB | 运行{runtime_min:.0f}分 | {torrent_hash}"
        )

        history = None
        try:
            history = self._downloadhis.get_by_hash(torrent_hash)
        except Exception as e:
            logger.warning(f"{self.plugin_name}: 查历史失败: {e}")

        tmdbid = getattr(history, "tmdbid", None) if history else None
        media_title = (getattr(history, "title", None) if history else None) or name

        if not self._delete_torrent(downloader_obj, str(torrent_hash), name):
            return False

        self._add_blacklist(torrent_hash=str(torrent_hash), title=name)

        msg = (
            f"已删除零速任务：{media_title}\n"
            f"状态:{state} 速度:{speed_kb:.1f}KB/s 运行:{runtime_min:.0f}分钟\n"
            f"Hash:{torrent_hash}"
        )

        if not self._auto_replace:
            if self._notify:
                self.post_message(mtype=NotificationType.Download, title=f"【{self.plugin_name}】", text=msg)
            return True

        if not tmdbid:
            logger.warning(f"{self.plugin_name}: 无 tmdbid，将回退标题搜索换种")

        ok, detail = self._replace_by_tmdbid(tmdbid, media_title, str(torrent_hash), torrent_name=name)
        logger.info(f"{self.plugin_name}: 换种结果 ok={ok} | {detail}")
        if self._notify:
            self.post_message(
                mtype=NotificationType.Download,
                title=f"【{self.plugin_name}】换种{'成功' if ok else '失败'}",
                text=f"{msg}\ntmdbid={tmdbid}\n{detail}",
            )
        return True

    def _blacklist_path(self):
        return self.get_data_path() / "deleted_hashes.json"

    def _load_blacklist(self) -> dict:
        import json, time
        path = self._blacklist_path()
        try:
            if path.exists():
                data = json.loads(path.read_text() or "{}")
                now = time.time()
                data = {k: v for k, v in data.items() if float(v) > now}
                return data
        except Exception as e:
            logger.debug(f"{self.plugin_name}: 读黑名单失败: {e}")
        return {}

    def _save_blacklist(self, data: dict):
        import json
        try:
            path = self._blacklist_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(data, ensure_ascii=False, indent=2))
        except Exception as e:
            logger.warning(f"{self.plugin_name}: 写黑名单失败: {e}")

    def _add_blacklist(self, torrent_hash: str = None, title: str = None):
        import time
        data = self._load_blacklist()
        expire = time.time() + float(self._blacklist_hours) * 3600
        if torrent_hash:
            data[str(torrent_hash).lower()] = expire
            logger.info(f"{self.plugin_name}: 已加入hash黑名单 {torrent_hash} ({self._blacklist_hours}h)")
        if title:
            key = "title:" + self._norm_title(title)
            if key != "title:":
                data[key] = expire
                logger.info(f"{self.plugin_name}: 已加入标题黑名单 {key} ({self._blacklist_hours}h)")
        self._save_blacklist(data)

    def _norm_title(self, title: str) -> str:
        import re
        if not title:
            return ""
        t = title.lower()
        t = re.sub(r"[\[\]\(\)\{\}]", " ", t)
        t = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", " ", t)
        return " ".join(t.split())

    def _is_blacklisted(self, torrent_hash: str) -> bool:
        if not torrent_hash:
            return False
        data = self._load_blacklist()
        return torrent_hash.lower() in data

    def _extract_keyword(self, torrent_name: str) -> str:

        """从种子名提取搜索关键词（对齐 qboptimizer）"""
        import re
        name = torrent_name or ""
        patterns = [
            r"\b(1080p|720p|480p|2160p|4K|UHD)\b",
            r"\b(BluRay|BDRip|DVDRip|WEBRip|WEB-DL|HDTV)\b",
            r"\b(x264|x265|H\.?264|H\.?265|HEVC)\b",
            r"\b(AAC|AC3|DTS|FLAC|DDP5\.?1|Atmos)\b",
            r"\[.*?\]",
            r"\(.*?\)",
            r"-\w+$",
        ]
        for p in patterns:
            name = re.sub(p, " ", name, flags=re.IGNORECASE)
        name = re.sub(r"[.\-_]+", " ", name)
        name = " ".join(name.split())
        return name.strip() or torrent_name


    def _replace_by_tmdbid(self, tmdbid, title: str, old_hash: str, torrent_name: str = "") -> Tuple[bool, str]:
        """
        换种策略（对齐 qboptimizer）：
        1) 有 tmdbid 则尽量用媒体识别后精确搜
        2) 失败则用种子标题关键词 search_by_title
        3) 排除原 hash，按做种数选最佳，download_single
        """
        try:
            from app.chain.download import DownloadChain
            from app.chain.search import SearchChain
            from app.chain.media import MediaChain
            from app.core.context import MediaInfo, Context
            from app.core.metainfo import MetaInfo
        except Exception as e:
            return False, f"导入链路失败: {e}"

        search_chain = SearchChain()
        download_chain = DownloadChain()
        media_chain = MediaChain()
        contexts = []
        mediainfo = None

        # --- 路径1：tmdbid（V2 用 recognize_media，无 get_tmdb_info）---
        if tmdbid:
            try:
                tid = int(tmdbid)
                # 优先带 meta + tmdbid；兼容只传 tmdbid
                try:
                    meta = MetaInfo(title or torrent_name or "")
                    mediainfo = media_chain.recognize_media(meta=meta, tmdbid=tid)
                except TypeError:
                    mediainfo = media_chain.recognize_media(tmdbid=tid)
                except Exception as e:
                    logger.warning(f"{self.plugin_name}: recognize_media(tmdbid) 失败: {e}")
                    mediainfo = None
                # 部分版本有 tmdb_info 返回 dict，再包一层
                if not mediainfo and hasattr(media_chain, "tmdb_info"):
                    try:
                        from app.schemas.types import MediaType
                        info = media_chain.tmdb_info(tmdbid=tid, mtype=None)
                        if info:
                            mediainfo = MediaInfo()
                            # MediaInfo 常见赋值方式因版本而异，尽量稳健
                            if hasattr(mediainfo, "set_tmdb_info"):
                                mediainfo.set_tmdb_info(info)
                            else:
                                mediainfo.tmdb_id = tid
                                mediainfo.title = info.get("title") or info.get("name") or title
                                mediainfo.year = str(info.get("release_date") or info.get("first_air_date") or "")[:4]
                    except Exception as e:
                        logger.warning(f"{self.plugin_name}: tmdb_info 回退失败: {e}")
                if mediainfo:
                    logger.info(f"{self.plugin_name}: 已用 tmdbid={tid} 识别: {getattr(mediainfo, 'title', '')}")
                    try:
                        contexts = search_chain.process(mediainfo=mediainfo) or []
                    except Exception as e:
                        logger.warning(f"{self.plugin_name}: SearchChain.process 失败: {e}")
            except Exception as e:
                logger.warning(f"{self.plugin_name}: tmdbid 路径失败: {e}")

        # --- 路径2：MetaInfo 识别 ---
        if not contexts:
            try:
                meta = MetaInfo(title or torrent_name)
                mediainfo = media_chain.recognize_by_meta(meta)
                if mediainfo:
                    logger.info(f"{self.plugin_name}: MetaInfo 识别成功: {getattr(mediainfo, 'title', '')}")
                    contexts = search_chain.process(mediainfo=mediainfo) or []
            except Exception as e:
                logger.warning(f"{self.plugin_name}: MetaInfo 路径失败: {e}")

        # --- 路径3：标题关键词搜索（qboptimizer 主路径）---
        if not contexts:
            keyword = self._extract_keyword(torrent_name or title)
            logger.info(f"{self.plugin_name}: 回退标题搜索关键词: {keyword}")
            try:
                for page in range(2):
                    page_results = search_chain.search_by_title(title=keyword, page=page) or []
                    if not page_results:
                        break
                    contexts.extend(page_results)
            except Exception as e:
                logger.error(f"{self.plugin_name}: search_by_title 失败: {e}")

        if not contexts:
            return False, "搜索无结果（tmdbid/标题均无）"

        # 排除原 hash，按 seeders 选最佳
        def _seeders(ctx) -> int:
            ti = getattr(ctx, "torrent_info", None)
            if not ti:
                return 0
            try:
                return int(getattr(ti, "seeders", 0) or 0)
            except Exception:
                return 0

        blacklist = self._load_blacklist()
        old_title_key = "title:" + self._norm_title(title or torrent_name or "")
        candidates = []
        for ctx in contexts:
            ti = getattr(ctx, "torrent_info", None)
            if not ti:
                continue
            th = getattr(ti, "info_hash", None) or getattr(ti, "hash", None) or ""
            th_l = str(th).lower() if th else ""
            ttitle = getattr(ti, "title", None) or ""
            tkey = "title:" + self._norm_title(ttitle)
            if th_l and th_l == (old_hash or "").lower():
                logger.info(f"{self.plugin_name}: 跳过原 hash: {th_l}")
                continue
            if th_l and th_l in blacklist:
                logger.info(f"{self.plugin_name}: 跳过黑名单 hash: {th_l}")
                continue
            if tkey and tkey in blacklist:
                logger.info(f"{self.plugin_name}: 跳过黑名单标题: {ttitle}")
                continue
            if old_title_key and tkey == old_title_key:
                logger.info(f"{self.plugin_name}: 跳过同名标题: {ttitle}")
                continue
            candidates.append(ctx)

        if not candidates:
            return False, f"共{len(contexts)}条结果但均被排除（hash/标题黑名单）"

        candidates.sort(key=_seeders, reverse=True)

        # 依次尝试前若干候选，避免第一个实际仍是原种
        last_err = ""
        for idx, chosen in enumerate(candidates[:8], 1):
            ti = chosen.torrent_info
            ttitle = getattr(ti, "title", None) or title
            logger.info(
                f"{self.plugin_name}: 尝试候选#{idx} seeders={getattr(ti, 'seeders', 0)} "
                f"site={getattr(ti, 'site_name', '')} title={ttitle} "
                f"hash={getattr(ti, 'info_hash', None) or getattr(ti, 'hash', None) or '无'}"
            )

            media_info = getattr(chosen, "media_info", None) or mediainfo
            meta_info = getattr(chosen, "meta_info", None)
            if not media_info:
                media_info = MediaInfo()
                media_info.title = ttitle
            if not meta_info:
                try:
                    meta_info = MetaInfo(ttitle)
                except Exception:
                    meta_info = None

            context = Context(meta_info=meta_info, media_info=media_info, torrent_info=ti)
            try:
                try:
                    download_id = download_chain.download_single(context=context, username="admin")
                except TypeError:
                    download_id = download_chain.download_single(context=context)
            except Exception as e:
                last_err = str(e)
                logger.warning(f"{self.plugin_name}: 候选#{idx} 下载异常: {e}")
                continue

            if not download_id:
                last_err = f"download_single 空: {ttitle}"
                continue

            did = str(download_id).lower()
            # 若下载器返回的仍是已删/黑名单 hash，删掉并试下一个
            if did == (old_hash or "").lower() or did in blacklist:
                logger.warning(
                    f"{self.plugin_name}: 候选#{idx} 下载结果仍是黑名单/原种 hash={did}，删除并换下一个"
                )
                self._add_blacklist(torrent_hash=did, title=ttitle)
                try:
                    service = self._get_downloader_service()
                    if service and service.instance:
                        self._delete_torrent(service.instance, did, ttitle)
                except Exception as e:
                    logger.warning(f"{self.plugin_name}: 清理重复种失败: {e}")
                continue

            # 成功且与原种/黑名单不同
            return True, f"已添加下载: {ttitle} (id={download_id})"

        return False, last_err or "多个候选均失败或均为原种"


    def _retry_path(self):
        return self.get_data_path() / "retry_queue.json"

    def _load_retry_queue(self) -> dict:
        import json
        path = self._retry_path()
        try:
            if path.exists():
                return json.loads(path.read_text() or "{}")
        except Exception as e:
            logger.debug(f"{self.plugin_name}: 读重试队列失败: {e}")
        return {}

    def _save_retry_queue(self, data: dict):
        import json
        try:
            path = self._retry_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(data, ensure_ascii=False, indent=2))
        except Exception as e:
            logger.warning(f"{self.plugin_name}: 写重试队列失败: {e}")

    def _schedule_retry(self, tmdbid, title: str, old_hash: str, torrent_name: str, last_err: str):
        """搜索失败后按 30/60/120/300 秒间隔调度重试"""
        import time
        key = (old_hash or title or "").lower()
        if not key:
            return
        queue = self._load_retry_queue()
        item = queue.get(key, {"count": 0, "tmdbid": tmdbid, "title": title, "old_hash": old_hash, "torrent_name": torrent_name})
        count = int(item.get("count", 0))
        if count >= len(self._retry_delays):
            logger.info(f"{self.plugin_name}: 已达最大重试次数，放弃换种 {title}")
            queue.pop(key, None)
            self._save_retry_queue(queue)
            return
        delay = self._retry_delays[count]
        item["count"] = count + 1
        item["next_ts"] = time.time() + delay
        queue[key] = item
        self._save_retry_queue(queue)
        logger.info(f"{self.plugin_name}: 换种失败({last_err})，{delay}秒后第{count+1}次重试 {title}")

        # 用 BackgroundScheduler 调度一次延迟任务
        try:
            if not self._scheduler or not self._scheduler.running:
                self._scheduler = BackgroundScheduler(timezone=settings.TZ)
                self._scheduler.start()
            run_time = datetime.now(tz=pytz.timezone(settings.TZ)) + timedelta(seconds=delay)
            self._scheduler.add_job(
                func=self._do_retry,
                trigger="date",
                run_date=run_time,
                args=[key],
                name=f"retry-{key[:8]}",
                misfire_grace_time=60,
            )
        except Exception as e:
            logger.warning(f"{self.plugin_name}: 调度重试任务失败: {e}")

    def _do_retry(self, key: str):
        """执行一次延迟重试"""
        queue = self._load_retry_queue()
        item = queue.get(key)
        if not item:
            return
        logger.info(f"{self.plugin_name}: 开始第{item.get('count')}次重试换种 {item.get('title')}")
        ok, detail = self._replace_by_tmdbid(
            item.get("tmdbid"),
            item.get("title") or "",
            item.get("old_hash") or "",
            torrent_name=item.get("torrent_name") or "",
        )
        logger.info(f"{self.plugin_name}: 重试结果 ok={ok} | {detail}")
        if ok:
            queue.pop(key, None)
            self._save_retry_queue(queue)
        # 失败时 _replace_by_tmdbid 内部会再次调用 _schedule_retry
