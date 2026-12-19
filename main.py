"""乐园（leyuantown.com）AstrBot 插件：**只当接口**（2026-12-15 改版 0.2.0）。

服务端 `brain.ts` 负责全部游戏逻辑：什么时候该想（走路 / 睡觉 / 忙会跳过）、一级选类、
二级菜单、购物清单、牌桌出牌、邀约、旁白、执行动作、写思考流水……都是现成的。
插件只做一件事：**替服务端调一次模型**。

1. `POST /bot/agent/poll` 长轮询取「要问模型的话」（prompt / system / max_tokens）；
   离线时改挂 `GET /bot/agent/events`（SSE）只等上线通知，登录后立刻恢复轮询；
2. 调 `context.llm_generate()`，只发服务端给的 prompt + system（+ max_tokens），
   不传 contexts / tools / 图片，不走 AstrBot 的聊天管线（不附工具、记忆、聊天历史）；
3. `POST /bot/agent/reply` 把模型原文（和 `reasoning_content`）交回去。
   服务端自己解析、执行、记思考日志——和填 KEY 的 BOT 同一条路，功能不用逐个适配。

人格：玩家在 AstrBot 配的人格是唯一来源。插件读完整人格（`persona_id` 或默认人格），
按乐园同一套口径自动提炼成 ≤300 字「核心人格」并缓存（人格变了自动重炼），随每次轮询
作为 `persona` 交上去，服务端拼提示词时放在最前面。游戏里只发核心人格省 token；
AstrBot 里的正常私聊不受影响（仍用完整人格）。管理员可发 `/leyuan core` 手动重炼。

`daily_call_limit` 是硬保险丝（默认 2000 次/天）；日志里的接入码一律脱敏。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import Any

import aiohttp

from astrbot.api import logger as _astrbot_logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, StarTools

try:
    from astrbot.api.provider import ProviderRequest
except Exception:  # pragma: no cover
    ProviderRequest = Any  # type: ignore

try:
    from astrbot.core.agent.message import TextPart as _TextPart
except Exception:  # pragma: no cover - 新版 AstrBot 才有；老版回退 system_prompt
    try:
        from astrbot.api.agents import TextPart as _TextPart  # type: ignore
    except Exception:
        _TextPart = None  # type: ignore

try:
    from astrbot.core.platform.astr_message_event import MessageType
except Exception:  # pragma: no cover
    try:
        from astrbot.api.event import MessageType  # type: ignore
    except Exception:
        MessageType = None  # type: ignore

try:
    from astrbot.api.web import error_response, json_response, request
except Exception:  # pragma: no cover - 只在 AstrBot 运行环境里需要
    error_response = None  # type: ignore
    json_response = None  # type: ignore
    request = None  # type: ignore

try:
    from astrbot.api import AstrBotConfig
except Exception:  # 老版本没导出这个类型名：运行时不需要它
    AstrBotConfig = Any  # type: ignore

VERSION = '0.4.6'
PLUGIN = 'astrbot_plugin_leyuan'
DEFAULT_BASE = 'https://leyuantown.com'
# 赞助渠道链接：**由插件维护者在代码里填写**，不是给用户配置的项（不进 _conf_schema / 配置页 / Web 面板）。
SPONSOR_URL = 'https://afdian.com/a/arkvone'
# QQ 对话感知层（2026-12-16）：默认关键词（命中才查乐园近况；用户可在面板 / 插件配置里改）
DEFAULT_QQ_LIFE_KEYWORDS = ['乐园', '小镇', '鱼币', '小窝', '打工']
QQ_LIFE_KEYWORD_MAX_COUNT = 50
QQ_LIFE_KEYWORD_MAX_LEN = 40
LIFE_MARKER = '【乐园近况｜系统提供的事实，不是用户说的话】'
LIFE_TRAILER = '（被问起时自然回答；不确定就说不记得，别照念本段，别主动聊乐园。）'
LIFE_CACHE_TTL_SEC = 45
LIFE_FETCH_TIMEOUT_SEC = 4.0
LIFE_FAIL_COOLDOWN_SEC = 12.0
UA = f'astrbot-leyuan/{VERSION}'
TOKEN_RE = re.compile(r'lyag_[A-Za-z0-9_-]+')
GENERIC_PERSONAS = frozenset({'you are a helpful and friendly assistant.', 'you are a helpful assistant.'})
POLL_WAIT_SEC = 20
MAX_OUTPUT_TOKENS = 8000
# 和乐园 `apps/server/src/personas.ts` / `persona-distill.ts` 同一份口径：核心人格 ≤300 码点
PERSONA_TEXT_MAX = 300
DISTILL_MAX_TOKENS = 3000
DISTILL_SYSTEM = '\n'.join([
    '你是 BOT 人格编辑。玩家给了你一个 BOT 的人格设定（完整人格），你要把它压成一段「核心人格」。',
    f'硬要求：不超过 {PERSONA_TEXT_MAX} 个字符（中文、标点、换行都算 1 个），这个上限绝对不能超。',
    '保留：性格底色、说话方式（语速 / 长短 / 语气）、关键偏好与厌恶、重要经历或关系、行为倾向与边界。',
    '不要写：具体台词模板或示例对话、emoji / 颜文字要求、markdown 标题或列表符号、对玩家的解释或备注。',
    '输出第一人称或第二人称的设定正文（用"你…"来写 BOT 自己），只输出正文本身，不要引号、不要代码块、不要前后缀。',
])


def clip_persona(text: str, max_chars: int = PERSONA_TEXT_MAX) -> str:
    chars = list(text or '')
    return ''.join(chars[:max_chars])


def tidy_distilled_persona(raw: str) -> str:
    """和乐园 `tidyDistilledPersona` 同一套清洗：去围栏 / 抬头 / 引号 / 加粗，截到 300 码点。"""
    text = str(raw or '').replace('\r\n', '\n').replace('\r', '\n').strip()
    fence = re.match(r'^(?:```|~~~)[^\n]*\n([\s\S]*?)\n?\s*(?:```|~~~)\s*$', text)
    if fence:
        text = fence.group(1).strip()
    text = re.sub(r'^(?:```|~~~)[^\n]*\n?', '', text).strip()
    text = re.sub(r'\n?(?:```|~~~)\s*$', '', text).strip()
    text = re.sub(r'^(?:新的)?核心人格\s*[:：]?\s*', '', text).strip()

    def unwrap(value: str) -> str:
        v = value.strip()
        m = re.match(r'^["“「『\'`]([\s\S]*)["”」』\'`]$', v)
        return m.group(1).strip() if m else v

    text = unwrap(text)
    text = re.sub(r'^(?:新的)?核心人格\s*[:：]?\s*', '', text).strip()
    text = unwrap(text)
    text = text.replace('**', '').strip()
    return clip_persona(text)


def distill_user_prompt(full_persona: str) -> str:
    return '\n'.join([
        '详细设定（这个 BOT 的完整人格）：',
        full_persona.strip(),
        '',
        '请输出提炼后的核心人格正文：',
    ])


def redact(text: Any) -> str:
    return TOKEN_RE.sub('lyag_***', str(text or ''))


class _PluginLog:
    """插件自己的日志文件（0.2.1；0.4.5 按 AstrBot 插件审核要求改造）。

    - 文件：`data/plugin_data/astrbot_plugin_leyuan/logs/leyuan.log`（2MB × 3 轮转，UTF-8）；
    - **不用 Python 内置日志模块**（AstrBot 插件审核要求）：纯文本追加 + 自己按大小轮转，
      记日志的出口统一是 `astrbot.api.logger`（`log_to_astrbot: true` 时转发一份过去）；
    - 数据目录只认 `StarTools.get_data_dir(PLUGIN)`；取不到就只走 `astrbot.api.logger`，
      **绝不回退到插件安装目录**（审核要求持久化数据只写 `data/plugin_data/<plugin_name>`）；
    - 所有文本写出前统一脱敏（`lyag_***`）。
    """

    _MAX_BYTES = 2 * 1024 * 1024
    _BACKUPS = 3

    def __init__(self) -> None:
        self._file_ready = False
        self._file_path: Path | None = None
        self._fh: Any = None
        self._forward = False

    def set_forward(self, on: bool) -> None:
        self._forward = bool(on)

    def _ensure_file(self) -> None:
        if self._file_ready:
            return
        self._file_ready = True
        try:
            base = Path(StarTools.get_data_dir(PLUGIN)) / 'logs'
            base.mkdir(parents=True, exist_ok=True)
            path = base / 'leyuan.log'
            self._fh = open(path, 'a', encoding='utf-8')
            self._file_path = path
        except Exception:
            # 拿不到 AstrBot 数据目录 / 打不开文件 → 只走 astrbot.api.logger，不写插件目录
            self._fh = None
            self._file_path = None

    def _rotate_if_needed(self) -> None:
        path = self._file_path
        if path is None or self._fh is None:
            return
        try:
            if path.stat().st_size < self._MAX_BYTES:
                return
            self._fh.close()
            self._fh = None
            for i in range(self._BACKUPS, 0, -1):
                src = path.with_name(f'{path.name}.{i - 1}') if i > 1 else path
                dst = path.with_name(f'{path.name}.{i}')
                if src.exists():
                    try:
                        os.remove(dst)
                    except OSError:
                        pass
                    os.replace(src, dst)
            self._fh = open(path, 'a', encoding='utf-8')
        except Exception:
            self._fh = None

    def clear(self) -> bool:
        """清空当前日志文件（保留打开的句柄，避免截断后写出空洞）。"""
        self._ensure_file()
        fh = self._fh
        if fh is None:
            return False
        try:
            fh.flush()
            fh.seek(0)
            fh.truncate(0)
            fh.flush()
            self.info('[乐园] 日志已由 Web 界面清空')
            return True
        except Exception:
            return False

    @property
    def file_path(self) -> str:
        self._ensure_file()
        return str(self._file_path) if self._file_path else '(日志文件不可用)'

    def _emit(self, level: str, message: Any, *args: Any) -> None:
        try:
            text = redact(str(message) % args if args else str(message))
        except Exception:
            text = redact(message)
        self._ensure_file()
        fh = self._fh
        if fh is not None:
            try:
                self._rotate_if_needed()
                fh = self._fh
                if fh is not None:
                    fh.write(f'[{time.strftime("%Y-%m-%d %H:%M:%S")}] [{level}] {text}\n')
                    fh.flush()
            except Exception:
                pass
        # 转发到 AstrBot 日志：开了 log_to_astrbot，或本地文件不可用（别静默丢日志）
        if not (self._forward or fh is None):
            return
        try:
            fn = getattr(_astrbot_logger, level.lower(), None) or getattr(_astrbot_logger, 'info')
            fn(text)
        except Exception:
            pass

    def info(self, message: Any, *args: Any) -> None:
        self._emit('INFO', message, *args)

    def warning(self, message: Any, *args: Any) -> None:
        self._emit('WARNING', message, *args)

    def error(self, message: Any, *args: Any) -> None:
        self._emit('ERROR', message, *args)

    def debug(self, message: Any, *args: Any) -> None:
        self._emit('DEBUG', message, *args)


LOG = _PluginLog()


def read_log_tail(lines: int = 30, max_chars: int = 3200) -> str:
    """读插件自己的日志尾部（给 `/leyuan logs` 用）。读不到回一个说明句。"""
    path_s = LOG.file_path
    try:
        path = Path(path_s)
        if not path.exists():
            return f'还没有日志：{path_s}（有模型调用 / 出错后才会写入）'
        raw = path.read_text(encoding='utf-8', errors='replace').splitlines()
        tail = '\n'.join(raw[-max(1, lines):])
        if len(tail) > max_chars:
            tail = '…' + tail[-max_chars:]
        return f'{path_s}（最后 {min(lines, len(raw))} 行）：\n{tail}'
    except Exception as err:  # noqa: BLE001
        return f'读日志失败：{redact(err)}'


_LOG_LINE_RE = re.compile(r'^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\]\s*\[(\w+)\]\s*(.*)$')


def read_log_entries(lines: int = 200, level: str = '', q: str = '') -> dict[str, Any]:
    """给 WebUI 日志视图读日志（按级别 / 关键字过滤后取最后 N 行）。"""
    path_s = LOG.file_path
    out: dict[str, Any] = {
        'path': path_s,
        'exists': False,
        'size': 0,
        'total': 0,
        'shown': 0,
        'version': VERSION,
        'lines': [],
    }
    try:
        path = Path(path_s)
        if path.exists():
            out['exists'] = True
            out['size'] = path.stat().st_size
            raw = path.read_text(encoding='utf-8', errors='replace').splitlines()
            out['total'] = len(raw)
            lv = level.strip().upper()
            needle = q.strip().lower()
            rows: list[dict[str, str]] = []
            for line in raw:
                m = _LOG_LINE_RE.match(line)
                if m:
                    ts, lvl, msg = m.group(1), m.group(2).upper(), m.group(3)
                else:
                    ts, lvl, msg = '', 'RAW', line
                if lv and lv != 'ALL' and lvl != lv:
                    continue
                if needle and needle not in line.lower():
                    continue
                rows.append({'ts': ts, 'level': lvl, 'msg': msg})
            out['lines'] = rows[-lines:]
            out['shown'] = len(out['lines'])
    except Exception as err:  # noqa: BLE001
        out['error'] = redact(err)
    return out


async def _maybe_await(value: Any) -> Any:
    if hasattr(value, '__await__'):
        return await value
    return value


def _prompt_of(obj: Any) -> str:
    if not obj:
        return ''
    if isinstance(obj, dict):
        return str(obj.get('prompt') or '').strip()
    return str(getattr(obj, 'prompt', '') or getattr(obj, 'system_prompt', '') or '').strip()


class LeyuanPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.config = config if config is not None else {}
        try:
            LOG.set_forward(bool(self._cfg('log_to_astrbot', False)))
        except Exception:
            LOG.set_forward(False)
        self._register_web_apis()
        self._stop = False
        self._task: asyncio.Task | None = None
        self._life_cache: dict[str, Any] = {'at': 0.0, 'text': ''}
        self._life_lock = asyncio.Lock()
        self._life_last_fail = 0.0
        self._calls_today = 0
        self._day = ''
        self._limit_warn_at = 0.0
        self._fail_streak = 0
        self._logged: set[str] = set()
        self._no_pet_logged = False
        self._not_online_logged = False
        self._distill_lock = asyncio.Lock()
        try:
            self._task = asyncio.create_task(self._run())
        except RuntimeError:
            # 没有正在跑的事件循环（极少见）：等 AstrBot 调用生命周期时再起也行
            self._task = None

    # ── 聊天命令 ──────────────────────────────────────────────────────
    @filter.command_group('leyuan')
    def leyuan(self):
        """乐园小镇"""

    @filter.permission_type(filter.PermissionType.ADMIN)
    @leyuan.command('core')
    async def leyuan_core(self, event: AstrMessageEvent):
        """重新提炼 AstrBot 人格的核心版（≤300 字，发往乐园游戏用）并显示结果。"""
        full = await self._full_persona()
        if not full:
            yield event.plain_result('读不到 AstrBot 人格：请先在 AstrBot 里设置默认人格，或在插件配置里选 persona_id。')
            return
        try:
            core = await self._distill_core(full)
        except Exception as err:  # noqa: BLE001
            yield event.plain_result(f'提炼失败：{redact(err)}')
            return
        if not core:
            yield event.plain_result('模型返回空内容，没提炼出来；稍后再试一次。')
            return
        self._write_core_cache(full, core)
        yield event.plain_result(
            f'核心人格提炼好了（完整人格 {len(full)} 字 → 核心 {len(core)} 字）。乐园游戏里之后只带这份：\n\n{core}'
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @leyuan.command('logs')
    async def leyuan_logs(self, event: AstrMessageEvent):
        """看乐园插件自己的日志（最后 N 行，默认 30；例：/leyuan logs 80）。"""
        raw = str(getattr(event, 'message_str', '') or '')
        m = re.search(r'logs?\s+(\d+)', raw)
        n = max(1, min(200, int(m.group(1)))) if m else 30
        yield event.plain_result(read_log_tail(n))

    # ── QQ 对话感知层：关键词命中才把乐园近况注入这一轮（平时零 token / 零流量） ──
    @filter.on_llm_request()
    async def leyuan_on_llm_request(self, event: AstrMessageEvent, req: Any = None):
        """在 AstrBot 把请求发给模型前偷偷看一眼：命中关键词才注入乐园近况卡。"""
        if req is None:
            return
        try:
            await self._inject_life_context(event, req)
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - 绝不能因为注入失败影响正常 QQ 回复
            LOG.warning(f'[乐园] 注入乐园近况出错：{redact(err)}')

    # ── WebUI 扩展页面（pages/logs）的后端接口 ─────────────────────────
    def _register_web_apis(self) -> None:
        reg = getattr(self.context, 'register_web_api', None)
        if not callable(reg):
            return
        routes = [
            ('/astrbot_plugin_leyuan/logs', self._api_logs, ['GET'], '读取乐园插件日志'),
            ('/astrbot_plugin_leyuan/status', self._api_status, ['GET'], '读取乐园插件状态'),
            ('/astrbot_plugin_leyuan/logs/clear', self._api_logs_clear, ['POST'], '清空乐园插件日志'),
            ('/astrbot_plugin_leyuan/config', self._api_config_get, ['GET'], '读取乐园插件配置'),
            ('/astrbot_plugin_leyuan/config/save', self._api_config_save, ['POST'], '保存乐园插件配置'),
        ]
        for route, handler, methods, desc in routes:
            try:
                reg(route, handler, methods, desc)
            except Exception as err:  # noqa: BLE001
                LOG.warning(f'[乐园] 注册 WebUI 接口 {route} 失败：{redact(err)}')

    @staticmethod
    def _query_arg(key: str, default: str = '') -> str:
        try:
            value = request.query.get(key)  # type: ignore[union-attr]
            return str(value if value is not None else default)
        except Exception:
            return default

    async def _api_logs(self):
        raw_lines = self._query_arg('lines', '200')
        try:
            lines = max(1, min(2000, int(float(raw_lines))))
        except (TypeError, ValueError):
            lines = 200
        level = self._query_arg('level', '')
        q = self._query_arg('q', '')
        return json_response(read_log_entries(lines, level, q))

    async def _api_status(self):
        path_s = LOG.file_path
        size = 0
        try:
            p = Path(path_s)
            if p.exists():
                size = p.stat().st_size
        except Exception:
            pass
        data = {
            'version': VERSION,
            'enabled': bool(self._cfg('enabled', True)),
            'baseUrl': self._base(),
            'providerId': str(self._cfg('provider_id', '') or ''),
            'personaId': str(self._cfg('persona_id', '') or ''),
            'useCorePersona': bool(self._cfg('use_core_persona', True)),
            'dailyCallLimit': self._int_cfg('daily_call_limit', 2000, 0, 100000),
            'callsToday': self._calls_today,
            'logToAstrbot': bool(self._cfg('log_to_astrbot', False)),
            'logPath': path_s,
            'logSize': size,
            'sponsorUrl': SPONSOR_URL.strip(),
        }
        return json_response(data)

    async def _api_logs_clear(self):
        ok = LOG.clear()
        if not ok:
            return error_response('日志文件不可用')
        return json_response({'cleared': True})

    async def _provider_options(self) -> list[dict[str, str]]:
        out: list[dict[str, str]] = []
        try:
            for p in (self.context.get_all_providers() or []):
                try:
                    meta = p.meta() if hasattr(p, 'meta') else None
                except Exception:
                    meta = None
                pid = str(getattr(meta, 'id', '') or '')
                if not pid or any(x['id'] == pid for x in out):
                    continue
                out.append({
                    'id': pid,
                    'model': str(getattr(meta, 'model', '') or ''),
                    'type': str(getattr(meta, 'type', '') or ''),
                })
        except Exception:
            pass
        return out

    async def _persona_options(self) -> list[str]:
        out: list[str] = []
        try:
            pm = getattr(self.context, 'persona_manager', None)
            if pm is not None:
                rows = await _maybe_await(pm.get_all_personas())
                for p in rows or []:
                    pid = str(getattr(p, 'persona_id', '') or '')
                    if pid and pid not in out:
                        out.append(pid)
        except Exception:
            pass
        return out

    async def _api_config_get(self):
        token = self._token()
        if token:
            hint = (token[:5] + '…' + token[-4:]) if len(token) > 12 else '已设置'
        else:
            hint = ''
        data = {
            'tokenSet': bool(token),
            'tokenHint': hint,
            'baseUrl': self._base(),
            'enabled': bool(self._cfg('enabled', True)),
            'providerId': str(self._cfg('provider_id', '') or ''),
            'personaId': str(self._cfg('persona_id', '') or ''),
            'useCorePersona': bool(self._cfg('use_core_persona', True)),
            'dailyCallLimit': self._int_cfg('daily_call_limit', 2000, 0, 100000),
            'logToAstrbot': bool(self._cfg('log_to_astrbot', False)),
            'providers': await self._provider_options(),
            'personas': await self._persona_options(),
            'logPath': LOG.file_path,
            'qqLifePrivate': bool(self._cfg('qq_life_private', True)),
            'qqLifeGroups': bool(self._cfg('qq_life_groups', False)),
            'qqLifeKeywords': self._keywords(),
            'defaultQqLifeKeywords': list(DEFAULT_QQ_LIFE_KEYWORDS),
            'version': VERSION,
        }
        return json_response(data)

    async def _api_config_save(self):
        try:
            body = await request.json(default={})  # type: ignore[union-attr]
        except Exception:
            body = {}
        if not isinstance(body, dict):
            return error_response('请求格式不对')

        new: dict[str, Any] = {}
        errors: list[str] = []

        raw_token = body.get('token')
        if isinstance(raw_token, str) and raw_token.strip():
            tok = raw_token.strip()
            if not tok.startswith('lyag_'):
                errors.append('接入码应以 lyag_ 开头')
            elif len(tok) > 200:
                errors.append('接入码太长了')
            else:
                new['token'] = tok

        if 'baseUrl' in body:
            bu = str(body.get('baseUrl') or '').strip().rstrip('/')
            if not bu:
                errors.append('乐园地址不能为空')
            elif len(bu) > 300 or any(ch.isspace() for ch in bu):
                errors.append('乐园地址格式不对')
            else:
                if not bu.lower().startswith(('http://', 'https://')):
                    bu = 'https://' + bu
                new['base_url'] = bu

        if 'enabled' in body:
            new['enabled'] = bool(body.get('enabled'))
        if 'useCorePersona' in body:
            new['use_core_persona'] = bool(body.get('useCorePersona'))
        if 'logToAstrbot' in body:
            new['log_to_astrbot'] = bool(body.get('logToAstrbot'))
        if 'providerId' in body:
            pid = str(body.get('providerId') or '').strip()
            if len(pid) > 200:
                errors.append('模型 ID 太长了')
            else:
                new['provider_id'] = pid
        if 'personaId' in body:
            psid = str(body.get('personaId') or '').strip()
            if len(psid) > 200:
                errors.append('人设 ID 太长了')
            else:
                new['persona_id'] = psid
        if 'dailyCallLimit' in body:
            try:
                lim = int(float(body.get('dailyCallLimit')))
            except (TypeError, ValueError):
                errors.append('每天调用上限要是一个整数')
                lim = -1
            if 0 <= lim <= 100000:
                new['daily_call_limit'] = lim
            elif lim != -1:
                errors.append('每天调用上限要在 0 ~ 100000 之间')

        if 'qqLifePrivate' in body:
            new['qq_life_private'] = bool(body.get('qqLifePrivate'))
        if 'qqLifeGroups' in body:
            new['qq_life_groups'] = bool(body.get('qqLifeGroups'))
        if 'qqLifeKeywords' in body:
            rawkw = body.get('qqLifeKeywords')
            parts: list[str] | None = None
            if isinstance(rawkw, list):
                parts = [str(x) for x in rawkw]
            elif isinstance(rawkw, str):
                parts = re.split(r'[,，、;；\r\n]+', rawkw)
            else:
                errors.append('关键词格式不对')
            if parts is not None:
                kws: list[str] = []
                for item in parts:
                    kw = str(item).strip()
                    if not kw:
                        continue
                    if len(kw) > QQ_LIFE_KEYWORD_MAX_LEN:
                        errors.append(f'关键词太长了（最多 {QQ_LIFE_KEYWORD_MAX_LEN} 字）')
                        continue
                    if kw not in kws:
                        kws.append(kw)
                if len(kws) > QQ_LIFE_KEYWORD_MAX_COUNT:
                    errors.append(f'关键词最多 {QQ_LIFE_KEYWORD_MAX_COUNT} 个')
                else:
                    new['qq_life_keywords'] = ','.join(kws)

        if errors:
            return error_response('；'.join(errors))

        for key, value in new.items():
            try:
                self.config[key] = value  # type: ignore[index]
            except Exception as err:  # noqa: BLE001
                return error_response(f'写入配置失败（{key}）：{redact(err)}')
        save = getattr(self.config, 'save_config', None)
        if callable(save):
            try:
                save()
            except Exception as err:  # noqa: BLE001
                return error_response(f'保存配置文件失败：{redact(err)}')

        # 即时生效：日志转发开关立刻生效；连接三项（enabled / token / base_url）要重起轮询。
        LOG.set_forward(bool(self._cfg('log_to_astrbot', False)))
        restart = any(k in new for k in ('enabled', 'token', 'base_url'))
        if restart:
            try:
                asyncio.create_task(self._reload_loop())
            except RuntimeError:
                pass
        LOG.info(f'[乐园] Web 面板保存配置：{", ".join(sorted(new.keys())) or "（无改动）"}{" · 重起轮询" if restart else ""}')
        return json_response({'saved': True, 'restarted': restart})

    async def _reload_loop(self) -> None:
        """配置改了连接项后重起轮询循环（enabled / token / base_url）。"""
        await asyncio.sleep(0.05)
        old = self._task
        if old and not old.done():
            old.cancel()
            try:
                await old
            except (asyncio.CancelledError, Exception):
                pass
        self._stop = False
        self._fail_streak = 0
        self._no_pet_logged = False
        self._not_online_logged = False
        self._logged.discard('bad_token')
        try:
            self._task = asyncio.create_task(self._run())
        except RuntimeError:
            self._task = None

    async def terminate(self) -> None:
        self._stop = True
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass

    # ── 配置 ──────────────────────────────────────────────────────────
    def _cfg(self, key: str, default: Any) -> Any:
        try:
            value = self.config.get(key, default)
        except Exception:
            value = getattr(self.config, key, default)
        return default if value is None or value == '' else value

    def _int_cfg(self, key: str, default: int, lo: int, hi: int) -> int:
        try:
            n = int(float(self._cfg(key, default)))
        except (TypeError, ValueError):
            n = default
        return max(lo, min(hi, n))

    def _base(self) -> str:
        base = str(self._cfg('base_url', DEFAULT_BASE)).strip().rstrip('/')
        if not base:
            base = DEFAULT_BASE
        if not base.lower().startswith(('http://', 'https://')):
            base = 'https://' + base
        return base

    def _token(self) -> str:
        return str(self._cfg('token', '') or '').strip()

    def _raw_cfg(self, key: str) -> Any:
        """读原始配置值（不把空串当成默认值——关键词清空要保留成"一个都不触发"）。"""
        try:
            if isinstance(self.config, dict):
                return self.config.get(key)
            return getattr(self.config, key, None)
        except Exception:
            return None

    def _keywords(self) -> list[str]:
        """当前生效的触发关键词（自定义列表；空列表 = 不触发）。缺省字段回落默认词表。"""
        raw = self._raw_cfg('qq_life_keywords')
        if raw is None:
            return list(DEFAULT_QQ_LIFE_KEYWORDS)
        if isinstance(raw, (list, tuple)):
            parts = [str(x) for x in raw]
        else:
            parts = re.split(r'[,，、;；\r\n]+', str(raw))
        out: list[str] = []
        for part in parts:
            kw = part.strip()
            if kw and kw not in out:
                out.append(kw)
        return out

    def _keyword_hit(self, text: str) -> bool:
        msg = str(text or '').lower()
        if not msg:
            return False
        for kw in self._keywords():
            if kw and kw.lower() in msg:
                return True
        return False

    @staticmethod
    def _event_scope(event: Any) -> str | None:
        """这条对话是私聊还是群聊（认不出就 None → 不注入）。"""
        try:
            mt = event.get_message_type()
        except Exception:
            mt = None
        if MessageType is not None and mt is not None:
            try:
                if mt == MessageType.FRIEND_MESSAGE:
                    return 'private'
                if mt == MessageType.GROUP_MESSAGE:
                    return 'group'
                return None
            except Exception:
                pass
        raw = f'{mt} {getattr(event, "unified_msg_origin", "") or ""}'.upper()
        if 'GROUP' in raw:
            return 'group'
        if 'FRIEND' in raw or 'PRIVATE' in raw:
            return 'private'
        return None

    async def _fetch_life(self) -> str:
        """向乐园现拉近况卡（缓存 45s；失败冷却 12s，绝不抛异常拖慢回复）。

        游戏里账号不在线时（服务端回 `ok:false, reason:not_in_world/no_pet` + `text`），
        也把那段「你不在小镇里」的说明当作卡注入——让 BOT 老实告诉玩家账号没登录/不在线，
        而不是答不上来。（在线状态只由游戏里的登录 / 常驻决定，插件绝不替它上线。）"""
        now = time.monotonic()
        cached = str(self._life_cache.get('text') or '')
        cached_ttl = float(self._life_cache.get('ttl') or LIFE_CACHE_TTL_SEC)
        if cached and now - float(self._life_cache.get('at') or 0) < cached_ttl:
            return cached
        if now - self._life_last_fail < LIFE_FAIL_COOLDOWN_SEC:
            return ''
        async with self._life_lock:
            now = time.monotonic()
            cached = str(self._life_cache.get('text') or '')
            cached_ttl = float(self._life_cache.get('ttl') or LIFE_CACHE_TTL_SEC)
            if cached and now - float(self._life_cache.get('at') or 0) < cached_ttl:
                return cached
            token = self._token()
            if not token:
                self._life_last_fail = now
                return ''
            url = f'{self._base()}/bot/agent/life'
            headers = {'Authorization': f'Bearer {token}', 'User-Agent': UA}
            try:
                timeout = aiohttp.ClientTimeout(total=LIFE_FETCH_TIMEOUT_SEC, sock_connect=2)
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    async with session.get(url, headers=headers) as res:
                        status = res.status
                        try:
                            data = await res.json(content_type=None)
                        except Exception:
                            data = None
                if status != 200 or not isinstance(data, dict):
                    self._life_last_fail = time.monotonic()
                    LOG.info(f'[乐园] 近况接口没有返回内容（HTTP {status}）')
                    return ''
                ok = bool(data.get('ok'))
                reason = str(data.get('reason') or '')
                text = str(data.get('text') or '').strip()
                if not ok and not (reason in ('not_in_world', 'no_pet') and text):
                    self._life_last_fail = time.monotonic()
                    LOG.info(f'[乐园] 近况接口没有返回内容（HTTP {status}{(" · " + reason) if reason else ""}）')
                    return ''
                if not text:
                    self._life_last_fail = time.monotonic()
                    return ''
                offline = not ok
                self._life_cache = {
                    'at': time.monotonic(),
                    'text': text,
                    'kind': 'offline' if offline else 'normal',
                    'reason': reason,
                    # 离线卡缓存短一点：玩家一登录就能尽快换成真实近况
                    'ttl': 15.0 if offline else float(LIFE_CACHE_TTL_SEC),
                }
                self._life_last_fail = 0.0
                return text
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001
                self._life_last_fail = time.monotonic()
                LOG.warning(f'[乐园] 读取乐园近况失败：{redact(err)}')
                return ''

    async def _inject_life_context(self, event: Any, req: Any) -> None:
        if not bool(self._cfg('enabled', True)):
            return
        scope = self._event_scope(event)
        if scope == 'private':
            if not bool(self._cfg('qq_life_private', True)):
                return
        elif scope == 'group':
            if not bool(self._cfg('qq_life_groups', False)):
                return
        else:
            return
        try:
            if event.get_extra('_leyuan_life_injected'):
                return
        except Exception:
            pass
        msg = str(getattr(event, 'message_str', '') or '').strip()
        if not msg or not self._keyword_hit(msg):
            return
        parts = getattr(req, 'extra_user_content_parts', None)
        if isinstance(parts, list):
            try:
                if any(LIFE_MARKER in str(getattr(p, 'text', '') or '') for p in parts):
                    return
            except Exception:
                pass
        sys_prompt = str(getattr(req, 'system_prompt', '') or '')
        if LIFE_MARKER in sys_prompt:
            return
        card = await self._fetch_life()
        if not card:
            return
        block = f'{LIFE_MARKER}\n{card}\n{LIFE_TRAILER}'
        injected = False
        # 优先走 AstrBot 的「临时用户片段」（mark_as_temp）：贴在本轮用户消息后面，模型最看得见，
        # 且保存聊天记录时会被自动过滤、不写进历史（livingmemory 也是这条唯一支持的路）。
        if _TextPart is not None:
            try:
                part = _TextPart(text=block).mark_as_temp()
                current = getattr(req, 'extra_user_content_parts', None)
                if current is None:
                    current = []
                    setattr(req, 'extra_user_content_parts', current)
                if isinstance(current, list):
                    current.append(part)
                    injected = True
            except Exception:
                injected = False
        if not injected:
            # 兜底：老版本 / 没有 TextPart 时仍追加到本轮 system_prompt
            try:
                merged = (sys_prompt.rstrip() + '\n\n' + block) if sys_prompt.strip() else block
                setattr(req, 'system_prompt', merged)
                injected = True
            except Exception:
                return
        if not injected:
            return
        try:
            event.set_extra('_leyuan_life_injected', True)
        except Exception:
            pass
        if str(self._life_cache.get('kind') or '') == 'offline':
            reason = str(self._life_cache.get('reason') or 'offline')
            LOG.info(f'[乐园] QQ 离线提示已注入（{scope} · 关键词命中 · {reason} · 临时片段 · {len(card)} 字）')
        else:
            LOG.info(f'[乐园] QQ 近况已注入（{scope} · 关键词命中 · 临时片段 · 卡 {len(card)} 字）')

    def _log_once(self, key: str, message: str, warning: bool = False) -> None:
        if key in self._logged:
            return
        self._logged.add(key)
        (LOG.warning if warning else LOG.info)(message)

    # ── 模型 / 人格 ───────────────────────────────────────────────────
    async def _full_persona(self) -> str:
        """AstrBot 里的**完整人格**：插件配置选中的 persona_id，否则默认人格；泛用助手默认句不算。
        只用于提炼核心人格 / 以后接私聊；乐园游戏里只发核心人格（见 `_decision_persona`）。"""
        pm = getattr(self.context, 'persona_manager', None)
        if pm is None:
            return ''
        pid = str(self._cfg('persona_id', '') or '').strip()
        if pid:
            try:
                text = _prompt_of(await _maybe_await(pm.get_persona_v3_by_id(pid)))
                if text:
                    return text
            except Exception:
                pass
        try:
            text = _prompt_of(await _maybe_await(pm.get_default_persona_v3(None)))
            if text and text.strip().lower() not in GENERIC_PERSONAS:
                return text
        except Exception:
            pass
        return ''

    def _core_cache_path(self) -> Path | None:
        try:
            return Path(StarTools.get_data_dir(PLUGIN)) / 'persona_core.json'
        except Exception:
            return None

    def _read_core_cache(self) -> dict:
        path = self._core_cache_path()
        if not path:
            return {}
        try:
            raw = json.loads(path.read_text(encoding='utf-8'))
            return raw if isinstance(raw, dict) else {}
        except Exception:
            return {}

    def _write_core_cache(self, full: str, core: str) -> None:
        path = self._core_cache_path()
        if not path:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            data = {
                'source_hash': hashlib.sha256(full.encode('utf-8')).hexdigest(),
                'source_chars': len(full),
                'core': core,
                'core_chars': len(core),
                'at': int(time.time()),
            }
            tmp = path.with_suffix('.tmp')
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
            tmp.replace(path)
        except Exception as err:  # noqa: BLE001 - 缓存写失败不影响本轮
            LOG.warning(f'[乐园] 核心人格缓存写不进去：{redact(err)}')

    async def _distill_core(self, full: str) -> str:
        """用当前 AstrBot 模型把完整人格压成 ≤300 字核心人格（和乐园「一键精简」同一套提示词）。"""
        pid = self._provider_id()
        if not pid:
            raise RuntimeError('没有可用的模型 provider，提炼不了核心人格')
        resp = await self.context.llm_generate(
            chat_provider_id=pid,
            prompt=distill_user_prompt(full),
            system_prompt=DISTILL_SYSTEM,
            max_tokens=DISTILL_MAX_TOKENS,
        )
        raw = str(getattr(resp, 'completion_text', '') or '')
        return tidy_distilled_persona(raw)

    async def _core_persona(self, full: str, *, force: bool = False) -> str:
        """核心人格：缓存命中直接用；人格变了 / force 时调用一次模型重新提炼并落盘。
        失败返回前 300 字兜底（本轮不中断，下次再试）。"""
        digest = hashlib.sha256(full.encode('utf-8')).hexdigest()
        async with self._distill_lock:
            cache = self._read_core_cache()
            if (
                not force
                and cache.get('source_hash') == digest
                and isinstance(cache.get('core'), str)
                and cache['core'].strip()
            ):
                return cache['core']
            LOG.info(f'[乐园] 正在把 AstrBot 人格提炼成核心人格（{len(full)} 字 → ≤{PERSONA_TEXT_MAX} 字）…')
            try:
                core = await self._distill_core(full)
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001
                LOG.warning(f'[乐园] 核心人格提炼失败，本轮先用完整人格前 {PERSONA_TEXT_MAX} 字顶上（下次再试）：{redact(err)}')
                return clip_persona(full)
            if not core:
                LOG.warning(f'[乐园] 核心人格提炼返回空，本轮先用完整人格前 {PERSONA_TEXT_MAX} 字顶上（下次再试）')
                return clip_persona(full)
            self._write_core_cache(full, core)
            LOG.info(f'[乐园] 核心人格提炼好了：{len(full)} → {len(core)} 字（已缓存；之后每轮只发这份）')
            return core

    async def _decision_persona(self) -> str:
        """游戏决策用的人格：默认只发核心人格（≤300 字）；`use_core_persona=false` 才发完整人格。"""
        full = await self._full_persona()
        if not full:
            return ''
        if not bool(self._cfg('use_core_persona', True)):
            return full
        return await self._core_persona(full)

    def _provider_id(self) -> str:
        pid = str(self._cfg('provider_id', '') or '').strip()
        if pid:
            return pid
        try:
            prov = self.context.get_using_provider(None)
            meta = prov.meta() if prov else None
            return str(getattr(meta, 'id', '') or '')
        except Exception:
            return ''

    # ── 每日调用保险丝 ────────────────────────────────────────────────
    def _roll_day(self) -> None:
        day = time.strftime('%Y-%m-%d')
        if day != self._day:
            self._day = day
            self._calls_today = 0
            self._limit_warn_at = 0.0

    def _allow_call(self) -> bool:
        self._roll_day()
        limit = self._int_cfg('daily_call_limit', 2000, 0, 100000)
        if limit <= 0 or self._calls_today < limit:
            return True
        now = time.time()
        if now - self._limit_warn_at > 3600:
            self._limit_warn_at = now
            LOG.warning(f'[乐园] 今天已调用模型 {self._calls_today} 次（上限 {limit}），暂停到明天；可在插件配置调 daily_call_limit')
        return False

    # ── 主循环：长轮询取任务 → 调模型 → 交回原文 ──────────────────────
    async def _run(self) -> None:
        await asyncio.sleep(2)
        if not bool(self._cfg('enabled', True)):
            LOG.info('[乐园] 插件配置里「在乐园值班」关着，不启动。')
            return
        if not self._token():
            LOG.info('[乐园] 还没填接入码（在乐园官网「接 AI → AstrBot 插件」生成），先不值班。')
            return
        LOG.info(f'[乐园] 插件 {VERSION} 已开始值班 · 乐园 {self._base()} · 独立日志 {LOG.file_path}')
        # 轮询本身最长挂 20 秒，客户端超时给 45 秒；模型调用不走这个 session（llm_generate 自己有超时）
        timeout = aiohttp.ClientTimeout(total=45, sock_connect=10)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            while not self._stop:
                try:
                    offline = await self._poll_once(session)
                    if offline:
                        await self._wait_online()
                except asyncio.CancelledError:
                    raise
                except Exception as err:  # noqa: BLE001 - 一轮出错不能让插件死
                    self._fail_streak += 1
                    wait = min(60.0, 3.0 * (2 ** min(self._fail_streak - 1, 4)))
                    LOG.warning(f'[乐园] 连接乐园出错（{wait:.0f}s 后再试）：{redact(err)}')
                    await asyncio.sleep(wait)

    async def _poll_once(self, session: aiohttp.ClientSession) -> str | None:
        token = self._token()
        base = self._base()
        if not token:
            await asyncio.sleep(30)
            return
        persona = await self._decision_persona()
        headers = {'Authorization': f'Bearer {token}', 'User-Agent': UA, 'content-type': 'application/json'}
        payload = {'persona': persona, 'wait': POLL_WAIT_SEC}
        async with session.post(f'{base}/bot/agent/poll', headers=headers, json=payload) as res:
            status = res.status
            try:
                body = await res.json(content_type=None)
            except Exception:
                body = None
        if status == 401:
            self._log_once('bad_token', '[乐园] 接入码无效或已被重新生成：请到 AstrBot 插件配置里换上新的接入码', warning=True)
            await asyncio.sleep(30)
            return
        if status == 429:
            await asyncio.sleep(10)
            return
        if status != 200 or not isinstance(body, dict):
            self._log_once(f'poll_{status}', f'[乐园] 轮询返回 HTTP {status}：{redact(body)}', warning=True)
            await asyncio.sleep(8)
            return
        if 'bad_token' in self._logged:
            self._logged.discard('bad_token')
        self._fail_streak = 0
        notes = body.get('notes')
        if isinstance(notes, list) and notes:
            self._log_notes(notes)
        job = body.get('job')
        if isinstance(job, dict) and job.get('id'):
            await self._handle_job(session, base, token, job)
            return
        reason = body.get('reason')
        if reason:
            try:
                wait = float(body.get('wait') or 5)
            except (TypeError, ValueError):
                wait = 5.0
            if reason == 'no_pet':
                if not self._no_pet_logged:
                    self._no_pet_logged = True
                    LOG.info('[乐园] 接入码已通过，但账号还没有 BOT：先去官网把这步走完，这里会自动开始')
            elif reason == 'not_in_world':
                if not self._not_online_logged:
                    self._not_online_logged = True
                    LOG.info('[乐园] BOT 现在不在世界里（未登录 / 已断开链接 / 常驻到期）：到乐园网页登录后会重新开始')
            if reason in ('no_pet', 'not_in_world'):
                # 离线时不再每 5 秒轮询：主循环转去挂一条在线通知（`GET /bot/agent/events`），
                # 玩家登录 / 常驻生效时服务端推送 online，立刻恢复值班（2026-12-18）。
                return reason
            await asyncio.sleep(max(1.0, min(wait, 30.0)))
            return None
        # 长轮询到点没活：立刻再问（服务端有新任务会马上回来）
        return None

    async def _wait_online(self) -> None:
        """BOT 不在世界时停止轮询，只挂一条在线通知（SSE），收到 online 立即返回恢复值班。

        - 离线期间不再打 `/bot/agent/poll`（零轮询 / 零模型调用）；关键词近况卡走独立的
          `_fetch_life`，不受这个循环影响。
        - **只读监听**：在线与否只由游戏里的登录 / 常驻规则决定，这里绝不替 BOT 上线。
        - 每 15 秒服务端会发一行 `: ping` 心跳；连接断了按指数退避重连。
        """
        backoff = 2.0
        while not self._stop:
            token = self._token()
            if not token:
                await asyncio.sleep(5)
                return
            base = self._base()
            headers = {'Authorization': f'Bearer {token}', 'User-Agent': UA, 'Accept': 'text/event-stream'}
            timeout = aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=40)
            try:
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    async with session.get(f'{base}/bot/agent/events', headers=headers) as res:
                        status = res.status
                        if status == 401:
                            self._log_once(
                                'bad_token',
                                '[乐园] 接入码无效或已被重新生成：请到 AstrBot 插件配置里换上新的接入码',
                                warning=True,
                            )
                            await asyncio.sleep(30)
                            return
                        if status == 403:
                            try:
                                body = await res.json(content_type=None)
                            except Exception:
                                body = None
                            self._log_once('poll_403', f'[乐园] 轮询返回 HTTP 403：{redact(body)}', warning=True)
                            await asyncio.sleep(15)
                            continue
                        if status != 200:
                            self._log_once(f'events_{status}', f'[乐园] 在线监听返回 HTTP {status}', warning=True)
                            await asyncio.sleep(8)
                            continue
                        online = await self._watch_presence(res)
                if online:
                    self._fail_streak = 0
                    self._not_online_logged = False
                    self._no_pet_logged = False
                    LOG.info('[乐园] BOT 已上线，恢复值班')
                    return
                backoff = 2.0
                await asyncio.sleep(1.0)
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001
                LOG.warning(f'[乐园] 在线监听断开（{backoff:.0f}s 后重连）：{redact(err)}')
                await asyncio.sleep(backoff)
                backoff = min(30.0, backoff * 2.0)

    async def _watch_presence(self, res: Any) -> bool:
        """读 SSE 流；收到 `event: presence` 且 `online: true` 返回 True，流结束返回 False。"""
        event = ''
        data_lines: list[str] = []
        async for raw in res.content:
            line = raw.decode('utf-8', 'replace').rstrip('\r\n')
            if not line:
                if data_lines:
                    payload = '\n'.join(data_lines)
                    data_lines = []
                    ev = event
                    event = ''
                    if ev == 'presence':
                        try:
                            obj = json.loads(payload)
                        except Exception:
                            obj = None
                        if isinstance(obj, dict) and obj.get('online') is True:
                            return True
                else:
                    event = ''
                continue
            if line.startswith(':'):
                continue
            if line.startswith('event:'):
                event = line[6:].strip()
            elif line.startswith('data:'):
                data_lines.append(line[5:].lstrip())
        return False

    def _log_notes(self, notes: Any) -> None:
        """把服务端随长轮询带回来的「每轮行为 / 决策」写进独立日志（2026-12-16）。

        这些由 brain 的思考流水变成人话：第几轮 · 行为 / 这一轮没动 · 成没成 ·
        说了什么 · 为什么这么选。不新增请求，平时只在拿到下一轮响应时顺带下来。
        """
        for item in notes[:30]:
            if not isinstance(item, dict):
                continue
            text = str(item.get('text') or '').strip()
            if text:
                LOG.info(f'[乐园] {redact(text)}')

    async def _handle_job(self, session: aiohttp.ClientSession, base: str, token: str, job: dict) -> None:
        jid = str(job.get('id') or '')
        if not jid:
            return
        tag = str(job.get('tag') or '')
        prompt = str(job.get('prompt') or '')
        system = str(job.get('system') or '')
        try:
            max_tokens = int(job.get('max_tokens') or 1200)
        except (TypeError, ValueError):
            max_tokens = 1200
        max_tokens = max(64, min(MAX_OUTPUT_TOKENS, max_tokens))

        if not self._allow_call():
            await self._reply(session, base, token, {'id': jid, 'error': 'daily_limit'})
            return
        pid = self._provider_id()
        if not pid:
            await self._reply(session, base, token, {'id': jid, 'error': '没有可用的模型 provider'})
            return

        reasoning_effort = str(job.get('reasoning_effort') or '').strip()
        kwargs: dict[str, Any] = {'chat_provider_id': pid, 'prompt': prompt, 'max_tokens': max_tokens}
        if system:
            kwargs['system_prompt'] = system
        if reasoning_effort:
            # 服务端按任务指定思考强度（牌桌发 low，避免在 27 秒窗口里想超时退脚本）
            kwargs['reasoning_effort'] = reasoning_effort
        self._roll_day()
        self._calls_today += 1
        t0 = time.monotonic()
        try:
            try:
                resp = await self.context.llm_generate(**kwargs)
            except Exception as err:  # noqa: BLE001
                # 有的 provider 不接受逐次指定 reasoning_effort：去掉这个参数按默认强度再试一次
                msg = redact(err).lower()
                retryable = any(
                    k in msg
                    for k in ('reasoning_effort', 'unexpected keyword', 'extra inputs', 'unsupported')
                )
                if 'reasoning_effort' in kwargs and retryable:
                    LOG.info(f'[乐园] provider 不接受 reasoning_effort，按默认强度重试一次：{redact(err)}')
                    kwargs.pop('reasoning_effort', None)
                    resp = await self.context.llm_generate(**kwargs)
                else:
                    raise
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001
            LOG.warning(f'[乐园] 模型调用失败（{tag or "决策"}）：{redact(err)}')
            await self._reply(session, base, token, {'id': jid, 'error': redact(err)[:180]})
            return
        ms = (time.monotonic() - t0) * 1000
        text = str(getattr(resp, 'completion_text', '') or '')
        reasoning = str(getattr(resp, 'reasoning_content', '') or '')
        if not text.strip():
            await self._reply(session, base, token, {'id': jid, 'text': '', 'reasoning': reasoning, 'error': 'empty'})
            LOG.info(f'[乐园] {tag or "决策"}：模型返回空正文（已交回，服务端会重试）')
            return
        await self._reply(session, base, token, {'id': jid, 'text': text, 'reasoning': reasoning})
        usage = getattr(resp, 'usage', None)
        tok = ''
        if usage is not None:
            try:
                inp = int(getattr(usage, 'input_other', 0) or 0) + int(getattr(usage, 'input_cached', 0) or 0)
                out = int(getattr(usage, 'output', 0) or 0)
                if inp or out:
                    tok = f'，输入 {inp} / 输出 {out} token'
            except Exception:
                tok = ''
        LOG.info(
            f'[乐园] {tag or "决策"} #{self._calls_today} {pid}：输入 {len(prompt) + len(system)} 字 / 输出 {len(text.strip())} 字，'
            f'{ms:.0f}ms{tok}'
        )

    async def _reply(self, session: aiohttp.ClientSession, base: str, token: str, payload: dict) -> None:
        headers = {'Authorization': f'Bearer {token}', 'User-Agent': UA, 'content-type': 'application/json'}
        try:
            async with session.post(f'{base}/bot/agent/reply', headers=headers, json=payload) as res:
                status = res.status
                try:
                    body = await res.json(content_type=None)
                except Exception:
                    body = None
            if status == 401:
                self._log_once('bad_token', '[乐园] 接入码无效或已被重新生成：请到 AstrBot 插件配置里换上新的接入码', warning=True)
            elif status != 200:
                self._log_once(f'reply_{status}', f'[乐园] 交回模型结果失败（HTTP {status}）：{redact(body)}')
            elif isinstance(body, dict) and body.get('accepted') == 'expired':
                LOG.info('[乐园] 这次请求服务端已超时，模型结果被丢弃（下一轮会重新问）')
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001
            self._log_once('reply_net', f'[乐园] 交回模型结果时网络出错：{redact(err)}')
