"""失败取证：案件被跳过时把完整现场落盘，便于离线定位

每次跳过写一个目录 data/failures/<时间戳>-<报案号>/：
  meta.json      步骤 / 原因 / 异常类型 / 完整堆栈 / 所有标签页 URL / 版本 / 时间
  page.html      触发失败的那个标签页 DOM（截断到 8MB）
  screen.png     同一标签页截图
  log_tail.txt   失败前最近 200 行运行日志
另外把一行摘要追加到 data/failures/失败索引.jsonl，便于按步骤聚合统计。

设计原则：绝不抛异常。取证失败不能影响挂机主流程。
"""
from __future__ import annotations

import json
import time
import traceback
from datetime import datetime
from pathlib import Path
from typing import Optional

from bot.logging_system import app_data_dir, log_error, log_run, tail_all

_MAX_HTML_BYTES = 8 * 1024 * 1024
_MAX_REASON = 500


def failure_root() -> Path:
    d = app_data_dir() / "failures"
    d.mkdir(parents=True, exist_ok=True)
    return d


def index_path() -> Path:
    return failure_root() / "失败索引.jsonl"


def _safe_name(text: str) -> str:
    keep = "-_0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
    return "".join(c if c in keep else "_" for c in (text or ""))[:60] or "unknown"


def _pick_page(env) -> Optional[object]:
    """优先取当前活着的门户标签页（失败时多半停在这里）"""
    if env is None:
        return None
    try:
        pages = [p for p in env.portal_pages if not p.is_closed()]
    except Exception:
        pages = []
    if not pages:
        try:
            p = env.portal_page
            if p is not None and not p.is_closed():
                return p
        except Exception:
            pass
        return None
    return pages[-1]


def _page_urls(env) -> list[str]:
    out: list[str] = []
    try:
        for p in env.portal_pages:
            if p.is_closed():
                continue
            try:
                out.append((p.url or "")[:300])
            except Exception:
                continue
    except Exception:
        pass
    return out


def _version() -> str:
    try:
        from bot.version import __version__
        return __version__
    except Exception:
        return ""


async def capture_failure(env, claim_no: str, step: str, reason: str,
                          exc: Optional[BaseException] = None) -> Optional[Path]:
    """落盘一次失败现场，返回目录；失败返回 None（不抛异常）"""
    try:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        folder = failure_root() / f"{stamp}-{_safe_name(claim_no)}"
        folder.mkdir(parents=True, exist_ok=True)

        meta = {
            "time": datetime.now().isoformat(timespec="seconds"),
            "claim_no": claim_no,
            "step": step,
            "reason": (reason or "")[:_MAX_REASON],
            "exc_type": type(exc).__name__ if exc is not None else "",
            "exc_text": (str(exc) or "")[:_MAX_REASON * 4] if exc is not None else "",
            "traceback": "".join(
                traceback.format_exception(type(exc), exc, exc.__traceback__)
            )[-8000:] if exc is not None else "",
            "page_urls": _page_urls(env),
            "version": _version(),
        }

        page = _pick_page(env)
        if page is not None:
            try:
                meta["active_url"] = (page.url or "")[:300]
                meta["active_title"] = (await page.title())[:200]
            except Exception:
                pass
            try:
                html = await page.content()
                data = html.encode("utf-8")[:_MAX_HTML_BYTES]
                (folder / "page.html").write_bytes(data)
            except Exception as e:
                meta["html_error"] = f"{type(e).__name__}: {e}"
            try:
                await page.screenshot(path=str(folder / "screen.png"), full_page=False)
            except Exception as e:
                meta["screenshot_error"] = f"{type(e).__name__}: {e}"

        try:
            (folder / "log_tail.txt").write_text(tail_all(200), encoding="utf-8")
        except Exception:
            pass

        (folder / "meta.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

        # 索引：一行摘要，便于批量统计
        try:
            with open(index_path(), "a", encoding="utf-8") as f:
                f.write(json.dumps({
                    "time": meta["time"], "claim_no": claim_no, "step": step,
                    "reason": meta["reason"], "exc_type": meta["exc_type"],
                    "url": meta.get("active_url", ""), "dir": folder.name,
                }, ensure_ascii=False) + "\n")
        except Exception:
            pass

        log_run(f"🧷 失败现场已保存 → {folder}")
        return folder
    except Exception as e:
        log_error("保存失败现场时出错（已忽略）", e)
        return None


def recent_failures(limit: int = 200) -> list[dict]:
    """读取失败索引（最近 limit 条），供 GUI/分析使用"""
    p = index_path()
    if not p.exists():
        return []
    rows: list[dict] = []
    try:
        with open(p, encoding="utf-8", errors="ignore") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except Exception:
                    continue
    except Exception:
        return []
    return rows[-limit:]


def summarize(rows: Optional[list[dict]] = None) -> list[tuple]:
    """按『步骤 + 原因』聚合，返回 [(次数, 步骤, 原因)] 降序"""
    rows = rows if rows is not None else recent_failures(10000)
    counter: dict[tuple, int] = {}
    for r in rows:
        key = (r.get("step", ""), (r.get("reason") or "")[:80])
        counter[key] = counter.get(key, 0) + 1
    return sorted(((n, s, r) for (s, r), n in counter.items()), reverse=True)
