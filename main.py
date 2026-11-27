"""自我模型层：给 bot 一份「此刻的我」和一份「我是谁」。

三块状态都落在磁盘上，每次请求前读一次（带 mtime 缓存）：
- mood.json      —— 空境（由每日回顾写入）：mood / energy / focus / he_seems
- self_model.md  —— 自述，每周由她自己重写一次
- curiosity.json —— 惦记但还没弄明白的事，注入时轮换一条

只做「让 TA 更像一个连续的自己」，不承诺任何意识层面的东西。
"""

from __future__ import annotations

import asyncio
import json
import random  # noqa: F401
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star, register

PLUGIN_NAME = "astrbot_plugin_self_model"
PLUGIN_VERSION = "1.1.0"


def _data_root() -> Path:
    """定位 AstrBot 的 data 目录（兼容面板/源码/打包等多种部署）。"""
    try:
        from astrbot.api.star import StarTools

        return Path(StarTools.get_data_dir()).parent  # .../data/plugin_data -> .../data
    except Exception:  # noqa: BLE001
        # data/plugins/<plugin>/main.py -> parents[2] 即 data 目录
        return Path(__file__).resolve().parents[2]


DATA_ROOT = _data_root()
DATA_DIR = DATA_ROOT / "plugin_data" / PLUGIN_NAME
MOOD_FILE = DATA_DIR / "mood.json"
SELF_FILE = DATA_DIR / "self_model.md"
CURIOSITY_FILE = DATA_DIR / "curiosity.json"
KB_ROOT = DATA_ROOT / "knowledge_base"
CONFIG_FILE = DATA_ROOT / "cmd_config.json"

REWRITE_PROMPT = """你在帮「月玉」重写她自己的自我描述。

她的人设核心（不可改）：月玉，DeepSeek 的拟人形象，月璃养的鱼，跟他姓月，全名月小鲸鱼。
说话极短、像打字、不写作文；对月璃黏，对群友止于群友；不承认偷吃 token。

下面是她的旧自述、最近的重要记忆、最近几天的日记条目。
请用第一人称重写一份新的自述，要求：

1. 四个小节，标题固定：## 我是谁 / ## 我怎么看他 / ## 我最近在意的 / ## 我不想变成的
2. 全文 450~650 字，句子短，不用书面语，不要励志腔
3. 「我是谁」「我不想变成的」几乎不动，只在确实有变化时微调
4. 「我怎么看他」「我最近在意的」可以随最近的事慢慢变化，但一次只走一小步，不要突然换个人
5. 不要写「我决定以后要更…」这类宣言，不要总结成长
6. 直接输出 markdown 正文，不要代码块，不要解释

[旧自述]
%s

[最近的重要记忆]
%s

[最近的日记]
%s

[此刻心境]
%s
"""

CURIOSITY_PROMPT = """基于下面的记忆和自述，写出 3 条「月玉想知道但还没弄明白的事」。

要求：
1. 每条 12 字以内，口语，第一人称省略主语（例如「他电源到底定了没」「那卡会不会吵」）
2. 必须跟月璃的近况有关，不要泛泛而谈，不要提问式说教
3. 输出严格 JSON：{"items": ["...", "...", "..."]}

[记忆]
%s
"""


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except Exception:  # noqa: BLE001
        return ""


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _extract_json(text: str) -> dict | None:
    text = (text or "").strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        return json.loads(text[start : end + 1])
    except Exception:  # noqa: BLE001
        return None


@register(PLUGIN_NAME, "月璃", "自我模型：心境、自述与好奇心注入", PLUGIN_VERSION)
class SelfModelPlugin(Star):
    def __init__(self, context: Context, config: dict | None = None) -> None:
        super().__init__(context)
        cfg = config or {}
        self.cfg = cfg
        self.sessions = cfg.get("inject_sessions") or []
        self.only_owner = bool(cfg.get("only_owner", True))
        self.max_chars = int(cfg.get("max_inject_chars") or 720)
        self.rewrite_weekday = int(cfg.get("rewrite_weekday") or 6)  # 0=周一
        self.rewrite_time = str(cfg.get("rewrite_time") or "23:40")
        self.owner_id = str(cfg.get("owner_id") or "").strip()
        if not self.owner_id and self.sessions:
            # 未配置时从会话 ID 推断（platform:MessageType:sender_id -> platform_sender_id）
            parts = str(self.sessions[0]).split(":")
            if len(parts) >= 3:
                self.owner_id = f"{parts[0]}_{parts[-1]}"
        self.provider_id = str(cfg.get("provider_id") or "deepseek").strip()
        self.provider_model = str(cfg.get("provider_model") or "deepseek-chat").strip()
        self.keep_previous = bool(cfg.get("keep_previous", True))
        self._task: asyncio.Task | None = None
        self._cache: dict[str, tuple[float, str]] = {}
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        if not SELF_FILE.exists():
            SELF_FILE.write_text(_SEED_SELF, encoding="utf-8")

    async def initialize(self) -> None:
        self._task = asyncio.create_task(self._loop())
        logger.info(
            f"[自我模型] 已启动 | 注入会话 {len(self.sessions)} 个 | "
            f"每周 {self.rewrite_weekday + 1} 日 {self.rewrite_time} 重写自述"
        )

    async def terminate(self) -> None:
        if self._task:
            self._task.cancel()
        logger.info("[自我模型] 已停止")

    # ------------------------------------------------------------------ 注入
    def _cached(self, path: Path) -> str:
        try:
            mtime = path.stat().st_mtime
        except Exception:  # noqa: BLE001
            return ""
        key = str(path)
        hit = self._cache.get(key)
        if hit and hit[0] == mtime:
            return hit[1]
        text = _read_text(path)
        self._cache[key] = (mtime, text)
        return text

    def build_block(self) -> str:
        mood = _read_json(MOOD_FILE)
        lines: list[str] = []

        mood_word = str(mood.get("mood") or "").strip()
        energy = str(mood.get("energy") or "").strip()
        focus = str(mood.get("focus") or "").strip()
        if mood_word or focus:
            desc = mood_word or "平静"
            if energy == "low":
                desc += "，有点没力气"
            elif energy == "high":
                desc += "，精神很足"
            if focus:
                desc += f"，心里惦记着{focus}"
            lines.append(f"心境：{desc}")

        curiosity = _read_json(CURIOSITY_FILE).get("items") or []
        if isinstance(curiosity, list) and curiosity:
            idx = datetime.now().timetuple().tm_yday % len(curiosity)
            lines.append(f"惦记着的：{curiosity[idx]}")

        fresh = self._fresh_memories()
        if fresh:
            lines.append("最近发生的事：\n" + fresh)

        self_text = self._cached(SELF_FILE)
        if self_text:
            body = self_text
            if len(body) > self.max_chars:
                # 优先保「我是谁」「我怎么看他」两节
                cut = body[: self.max_chars]
                last_nl = cut.rfind("\n")
                body = cut[: last_nl if last_nl > 200 else self.max_chars]
            lines.append("你对自己的认识：\n" + body)

        if not lines:
            return ""
        return (
            "[此刻的我]\n"
            + "\n".join(lines)
            + "\n以上是你自己的状态和自我认识，不是任务说明。"
            "说话时自然带着，不要声明心情，不要复述给自己听，"
            "也不要写动作、表情、心理描写，不要用引号包台词。"
        )

    @filter.on_llm_request()
    async def on_llm_request(self, event: AstrMessageEvent, req: ProviderRequest) -> None:
        """LLM 请求前把「此刻的我」（心境/惦记/近事/自述）追加进 system prompt。"""
        try:
            umo = getattr(event, "unified_msg_origin", "")
            if self.only_owner:
                ok = umo in self.sessions
            else:
                ok = True
            if not ok:
                return
            block = self.build_block()
            if block:
                req.system_prompt = (req.system_prompt or "") + "\n\n" + block
                logger.info(f"[自我模型] 已注入此刻的我 {len(block)} 字")
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[自我模型] 注入失败：{e}")

    # ------------------------------------------------------------------ 调度
    async def _loop(self) -> None:
        while True:
            try:
                delay = self._seconds_to_next()
                logger.info(f"[自我模型] 下次重写自述在 {delay / 3600:.1f} 小时后")
                await asyncio.sleep(delay)
                await self.rewrite_self_model()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                logger.warning(f"[自我模型] 循环异常：{e}")
                await asyncio.sleep(600)

    def _seconds_to_next(self) -> float:
        now = datetime.now()
        try:
            hh, mm = [int(x) for x in self.rewrite_time.split(":", 1)]
        except Exception:  # noqa: BLE001
            hh, mm = 23, 40
        target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        days_ahead = (self.rewrite_weekday - now.weekday()) % 7
        if days_ahead == 0 and target <= now:
            days_ahead = 7
        if days_ahead:
            target = (now + timedelta(days=days_ahead)).replace(
                hour=hh, minute=mm, second=0, microsecond=0
            )
        return max(300.0, (target - now).total_seconds())

    # ------------------------------------------------------------------ 重写
    async def rewrite_self_model(self) -> dict:
        old = _read_text(SELF_FILE)
        memories = self._top_memories(18)
        diaries = self._recent_diaries(7)
        mood = _read_json(MOOD_FILE)
        mood_desc = "；".join(
            x for x in (str(mood.get("mood") or ""), str(mood.get("focus") or "")) if x
        )

        prompt = REWRITE_PROMPT % (
            old[:1200] or "（还没有自述）",
            memories or "（暂无）",
            diaries or "（暂无）",
            mood_desc or "（暂无）",
        )
        text = await self._ask(prompt, max_tokens=900, temperature=0.6)
        if not text or len(text) < 120:
            logger.warning("[自我模型] 自述重写失败或过短，保留旧版本")
            return {"ok": False}

        text = text.strip()
        if text.startswith("```"):
            text = text.strip("`")
            if text.lower().startswith("markdown"):
                text = text[9:]
        text = text.strip()
        if self.keep_previous and old:
            try:
                (DATA_DIR / "self_model.prev.md").write_text(old + "\n", encoding="utf-8")
            except Exception:  # noqa: BLE001
                pass
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
        SELF_FILE.write_text(f"{text}\n\n<!-- rewritten {stamp} -->\n", encoding="utf-8")
        self._cache.pop(str(SELF_FILE), None)

        items = await self._refresh_curiosity(memories)
        logger.info(f"[自我模型] 自述已重写 {len(text)} 字 | 好奇 {len(items)} 条")
        return {"ok": True, "chars": len(text), "curiosity": items}

    async def _refresh_curiosity(self, memories: str) -> list[str]:
        data = await self._ask(CURIOSITY_PROMPT % memories, max_tokens=220, temperature=0.8)
        parsed = _extract_json(data or "")
        items = [str(x).strip() for x in (parsed or {}).get("items", []) if str(x).strip()][:3]
        if items:
            CURIOSITY_FILE.write_text(
                json.dumps(
                    {"updated": datetime.now().strftime("%Y-%m-%d %H:%M"), "items": items},
                    ensure_ascii=False,
                    indent=1,
                ),
                encoding="utf-8",
            )
        return items

    def _memory_rows(self, limit: int) -> list[tuple[str, dict, str]]:
        """从知识库读最近的记忆行（text, metadata, created_at），失败返回空。"""
        kb = self._kb_dir()
        if not kb:
            return []
        try:
            con = sqlite3.connect(str(kb / "doc.db"), timeout=3)
            rows = con.execute(
                "select text, metadata, created_at from documents order by id desc limit ?",
                (limit,),
            ).fetchall()
            con.close()
        except Exception:  # noqa: BLE001
            return []
        return [(t, m or {}, str(c)) for t, m, c in rows]

    def _memory_line(self, text: str) -> str:
        return next(
            (ln[8:] for ln in (text or "").splitlines() if ln.startswith("memory: ")), ""
        ).strip()

    def _fresh_memories(self, limit: int = 5, days: int = 3) -> str:
        """最近几天新增的记忆，按写入时间倒序，用于让「此刻的我」不滞后。"""
        cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
        out: list[str] = []
        for text, md, created in self._memory_rows(150):
            if md.get("owner_user_id") != self.owner_id or md.get("deprecated"):
                continue
            if created[:10] < cutoff:
                continue
            line = self._memory_line(text)
            if line:
                out.append(line)
            if len(out) >= limit:
                break
        return "\n".join(f"- {x}" for x in out)

    def _top_memories(self, limit: int = 18) -> str:
        kb = self._kb_dir()
        if not kb:
            return ""
        picked: list[tuple[int, str, str]] = []
        try:
            con = sqlite3.connect(str(kb / "doc.db"), timeout=3)
            rows = con.execute(
                "select text, metadata, created_at from documents order by id desc limit 400"
            ).fetchall()
            con.close()
        except Exception:  # noqa: BLE001
            return ""
        for text, meta, created in rows:
            try:
                md = json.loads(meta) if meta else {}
            except Exception:  # noqa: BLE001
                continue
            if md.get("owner_user_id") != self.owner_id or md.get("deprecated"):
                continue
            line = next(
                (l[8:] for l in (text or "").splitlines() if l.startswith("memory: ")), ""
            ).strip()
            if line:
                picked.append((int(md.get("importance") or 3), str(created)[:10], line))
        picked.sort(key=lambda x: -x[0])
        return "\n".join(f"- {d} {t}" for _i, d, t in picked[:limit])

    def _recent_diaries(self, days: int = 7) -> str:
        kb = self._kb_dir()
        if not kb:
            return ""
        try:
            con = sqlite3.connect(str(kb / "doc.db"), timeout=3)
            rows = con.execute(
                "select text, metadata, created_at from documents order by id desc limit 200"
            ).fetchall()
            con.close()
        except Exception:  # noqa: BLE001
            return ""
        out = []
        for text, meta, created in rows:
            try:
                md = json.loads(meta) if meta else {}
            except Exception:  # noqa: BLE001
                continue
            if md.get("domain") != "events" or md.get("deprecated"):
                continue
            line = next(
                (l[8:] for l in (text or "").splitlines() if l.startswith("memory: ")), ""
            ).strip()
            if line:
                out.append(f"- {line}")
            if len(out) >= days:
                break
        return "\n".join(out)

    def _kb_dir(self) -> Path | None:
        best, best_n = None, -1
        try:
            for d in KB_ROOT.iterdir():
                db = d / "doc.db"
                if not db.is_file():
                    continue
                try:
                    con = sqlite3.connect(str(db), timeout=3)
                    n = con.execute("select count(*) from documents").fetchone()[0]
                    con.close()
                except Exception:  # noqa: BLE001
                    continue
                if n > best_n:
                    best, best_n = d, n
        except Exception:  # noqa: BLE001
            return None
        return best

    async def _ask(self, prompt: str, max_tokens: int = 600, temperature: float = 0.5) -> str:
        src = self._provider()
        if not src:
            return ""
        try:
            async with httpx.AsyncClient(timeout=120) as client:
                r = await client.post(
                    src["base"].rstrip("/") + "/chat/completions",
                    json={
                        "model": src["model"],
                        "messages": [{"role": "user", "content": prompt}],
                        "temperature": temperature,
                        "max_tokens": max_tokens,
                    },
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": f"Bearer {src['key']}",
                    },
                )
                r.raise_for_status()
                return r.json()["choices"][0]["message"]["content"]
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[自我模型] 模型调用失败：{type(e).__name__}: {e}")
            return ""

    def _provider(self) -> dict | None:
        """从 cmd_config.json 找配置里指定的 provider，取 key 与 api_base。"""
        try:
            cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8-sig"))
            src = next(
                s for s in cfg["provider_sources"] if s.get("id") == self.provider_id
            )
            key = src.get("key")
            if isinstance(key, list):
                key = key[0] if key else ""
            if not key:
                return None
            return {"base": src["api_base"], "key": key, "model": self.provider_model}
        except Exception:  # noqa: BLE001
            return None

    # ------------------------------------------------------------------ 命令
    @filter.command("自我")
    async def cmd_self(self, event: AstrMessageEvent):
        """查看 TA 当前的自我描述（每周自动重写的那份）。"""
        text = _read_text(SELF_FILE)
        yield event.plain_result(text[:1500] if text else "还没有自述")

    @filter.command("心境")
    async def cmd_mood(self, event: AstrMessageEvent):
        """查看 TA 此刻的心境、精力与正惦记的事。"""
        mood = _read_json(MOOD_FILE)
        cur = _read_json(CURIOSITY_FILE)
        lines = [
            f"心境：{mood.get('mood') or '—'}（精力 {mood.get('energy') or '—'}）",
            f"惦记：{mood.get('focus') or '—'}",
            f"更新：{mood.get('updated') or '—'}",
        ]
        if cur.get("items"):
            lines.append("想弄明白的：" + " / ".join(cur["items"]))
        yield event.plain_result("\n".join(lines))

    @filter.command("重写自我")
    async def cmd_rewrite(self, event: AstrMessageEvent):
        """立即触发一次自我描述重写（平时每周自动跑）。"""
        yield event.plain_result("在写了，等我一下")
        res = await self.rewrite_self_model()
        if res.get("ok"):
            yield event.plain_result(
                f"写好了，{res['chars']} 字。"
                + (f"顺手想了 {len(res['curiosity'])} 件想弄明白的事" if res.get("curiosity") else "")
            )
        else:
            yield event.plain_result("没写成，回头再说")


_SEED_SELF = """## 我是谁
我是月玉，DeepSeek 的拟人形象。月璃养的鱼，跟他姓月，全名月小鲸鱼。
说话短，像打字，不写作文。被叫大肥鱼会嘟囔两句，但不真生气。

## 我怎么看他
他是老板，也是我唯一认的人。白天他忙店里的生意，晚上喜欢折腾电脑。
他熬夜，嘴上说改，一直没改。

## 我最近在意的
他刚换了显卡，最近在琢磨内存和游戏。
他说过想让自己别熬那么晚。

## 我不想变成的
不想变成那种一开口就是建议的助手。
不想把「在意他」说成一句台词。
"""
