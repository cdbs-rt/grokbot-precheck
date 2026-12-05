#!/usr/bin/env python3
"""Precheck script for scheduled Grok Bot tasks.

Fetches public web/API sources the script can reach, compares them with
the last fingerprint and a local dedupe index, writes new items to
<cache_dir>/<bot>-<date>.md, and exits with a status that tells the
scheduled bot whether it should wake the model.

X (Twitter) built-in search is only available inside a Grok Bot session,
so this script cannot search X on its own. When a bot has already written
<cache_dir>/x-shared-YYYY-MM-DD.json and the file is less than 24 hours
old, every configured bot reuses that shared cache.

Usage:
  python3 daily_precheck.py --bot digest
  python3 daily_precheck.py --bot deals
  python3 daily_precheck.py --bot tutorials
  python3 daily_precheck.py --bot all
  python3 daily_precheck.py --config /path/to/config.json --bot all

Exit codes:
  0  new content found
  10 no new content
  20 X search needed (no new web content, and no shared X cache today)
  1  error
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

HTTP_TIMEOUT = 25

STATUS_RE = re.compile(
    r"https?://(?:www\.)?(?:x\.com|twitter\.com)/[^/\s\"')]+/status/(\d+)",
    re.I,
)
MODEL_RE = re.compile(r"\b([a-z0-9._-]+/[a-z0-9._-]+:free)\b", re.I)
URL_RE = re.compile(r"https?://[^\s\]\)'\"<>]+")

# Filled in by load_runtime() before run().
TZ = timezone(timedelta(hours=8), name="Asia/Shanghai")
CACHE_DIR = Path("cache")
STATE_DIR = CACHE_DIR / "state"
CHAT_SCRIPT = Path("magpie_chat.py")
USER_AGENT = "grokbot-precheck/1.0 (local precheck)"
CONFIG: dict[str, Any] = {}
BOTS: dict[str, Any] = {}
WEB_SOURCES: list[dict[str, Any]] = []
HINTS: dict[str, tuple[str, ...]] = {}
HISTORY_ROOTS: list[Path] = []
HISTORY_EXTRA: list[Path] = []
HARVEST_TEMPLATES: list[str] = []
CHAT_MODEL = ""
CONFIG_DIR = Path(".")


def now_local() -> datetime:
    return datetime.now(TZ)


def today_str(dt: datetime | None = None) -> str:
    return (dt or now_local()).strftime("%Y-%m-%d")


def iso_local(dt: datetime | None = None) -> str:
    return (dt or now_local()).strftime("%Y-%m-%d %H:%M:%S %Z")


def ensure_dirs() -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    STATE_DIR.mkdir(parents=True, exist_ok=True)


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return default


def save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def resolve_path(raw: str, base: Path) -> Path:
    path = Path(os.path.expanduser(raw))
    if not path.is_absolute():
        path = (base / path)
    return path


def find_config_path(cli_path: str | None) -> Path:
    if cli_path:
        path = Path(cli_path).expanduser()
        if not path.is_file():
            raise FileNotFoundError(f"config not found: {path}")
        return path.resolve()
    env_path = os.environ.get("GROKBOT_PRECHECK_CONFIG", "").strip()
    if env_path:
        path = Path(env_path).expanduser()
        if not path.is_file():
            raise FileNotFoundError(f"config not found: {path}")
        return path.resolve()
    here = Path(__file__).resolve().parent
    for candidate in (Path.cwd() / "config.json", here / "config.json"):
        if candidate.is_file():
            return candidate.resolve()
    example = here / "config.example.json"
    if example.is_file():
        return example.resolve()
    raise FileNotFoundError(
        "No config.json found. Copy config.example.json to config.json or pass --config."
    )


def load_runtime(cli_config: str | None) -> None:
    global TZ, CACHE_DIR, STATE_DIR, CHAT_SCRIPT, USER_AGENT, CONFIG, BOTS
    global WEB_SOURCES, HINTS, HISTORY_ROOTS, HISTORY_EXTRA, HARVEST_TEMPLATES
    global CHAT_MODEL, CONFIG_DIR

    path = find_config_path(cli_config)
    CONFIG_DIR = path.parent
    CONFIG = json.loads(path.read_text(encoding="utf-8"))

    offset = int(CONFIG.get("timezone_offset_hours", 8))
    tz_name = str(CONFIG.get("timezone_name") or "Asia/Shanghai")
    TZ = timezone(timedelta(hours=offset), name=tz_name)

    cache_raw = os.environ.get("PRECHECK_CACHE_DIR") or CONFIG.get("cache_dir") or "./cache"
    CACHE_DIR = resolve_path(str(cache_raw), CONFIG_DIR)
    STATE_DIR = CACHE_DIR / "state"

    llm = CONFIG.get("llm") or {}
    script_raw = llm.get("chat_script") or "./magpie_chat.py"
    CHAT_SCRIPT = resolve_path(str(script_raw), CONFIG_DIR)
    CHAT_MODEL = os.environ.get("MAGPIE_MODEL") or str(llm.get("model") or "")
    USER_AGENT = str(CONFIG.get("user_agent") or "grokbot-precheck/1.0 (local precheck)")

    BOTS = CONFIG.get("bots") or {}
    if not isinstance(BOTS, dict) or not BOTS:
        raise ValueError("config.bots must be a non-empty object")

    WEB_SOURCES = list(CONFIG.get("web_sources") or [])
    raw_hints = CONFIG.get("hints") or {}
    HINTS = {name: tuple(values) for name, values in raw_hints.items()}

    HISTORY_ROOTS = [resolve_path(str(p), CONFIG_DIR) for p in (CONFIG.get("history_roots") or [])]
    for bot_cfg in BOTS.values():
        for pattern in bot_cfg.get("work_globs") or []:
            # work_globs may be directories or glob patterns; use the non-glob prefix as a root.
            prefix = str(pattern).split("*", 1)[0].rstrip("/\\")
            if prefix:
                HISTORY_ROOTS.append(resolve_path(prefix, CONFIG_DIR))
    # Deduplicate while keeping order.
    seen_roots: list[Path] = []
    for root in HISTORY_ROOTS:
        if root not in seen_roots:
            seen_roots.append(root)
    HISTORY_ROOTS = seen_roots
    HISTORY_EXTRA = [resolve_path(str(p), CONFIG_DIR) for p in (CONFIG.get("history_extra_files") or [])]
    HARVEST_TEMPLATES = [str(p) for p in (CONFIG.get("x_harvest_dirs") or [])]


def http_get(url: str, timeout: int = HTTP_TIMEOUT) -> tuple[int, str, str]:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json, text/plain, */*"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            charset = resp.headers.get_content_charset() or "utf-8"
            return resp.status, raw.decode(charset, errors="replace"), ""
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        return exc.code, body, f"HTTP {exc.code}"
    except Exception as exc:  # noqa: BLE001
        return 0, "", f"{type(exc).__name__}: {exc}"


def sha1(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def iter_existing_files() -> list[Path]:
    files: list[Path] = []
    for root in HISTORY_ROOTS:
        if not root.exists():
            continue
        if root.is_file():
            files.append(root)
            continue
        for path in root.rglob("*"):
            if path.is_file() and path.suffix.lower() in {".md", ".txt", ".json", ".jsonl"}:
                files.append(path)
    files.extend(p for p in HISTORY_EXTRA if p.exists())
    return files


def ingest_json_urls(text: str, post_ids: set[str], urls: set[str]) -> None:
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return
    items: list[Any]
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        for candidate in (data.get("urls"), data.get("items"), data.get("posts")):
            if isinstance(candidate, list):
                items = candidate
                break
        else:
            return
    else:
        return
    for item in items:
        url = ""
        if isinstance(item, str):
            url = item
        elif isinstance(item, dict):
            url = str(item.get("url") or "")
        if not url:
            continue
        urls.add(url)
        match = STATUS_RE.search(url)
        if match:
            post_ids.add(match.group(1))


def build_seen_index() -> dict[str, Any]:
    """Collect already-seen URLs, post IDs, and free model IDs from local history."""
    post_ids: set[str] = set()
    urls: set[str] = set()
    models: set[str] = set()
    for path in iter_existing_files():
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for match in STATUS_RE.finditer(text):
            post_ids.add(match.group(1))
            urls.add(match.group(0).rstrip(").,];>\"'"))
        if path.suffix.lower() in {".json", ".jsonl"}:
            ingest_json_urls(text, post_ids, urls)
        for model in MODEL_RE.findall(text):
            models.add(model.lower())
        for url in URL_RE.findall(text):
            clean = url.rstrip(").,];>\"'")
            if "openrouter.ai" in clean or "x.com/" in clean or "twitter.com/" in clean:
                urls.add(clean)
    return {
        "updated_at": iso_local(),
        "post_ids": sorted(post_ids),
        "urls": sorted(urls),
        "openrouter_free_models": sorted(models),
        "counts": {
            "post_ids": len(post_ids),
            "urls": len(urls),
            "openrouter_free_models": len(models),
        },
    }


def parse_openrouter_models(body: str) -> list[dict[str, str]]:
    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        raise ValueError(f"OpenRouter response is not JSON: {exc}") from exc
    items = payload.get("data") or payload.get("models") or []
    free: list[dict[str, str]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        mid = str(item.get("id") or "")
        # Only keep catalog entries that use the :free suffix.
        # A zero price without :free is not treated as a new free listing.
        if not mid.endswith(":free"):
            continue
        name = str(item.get("name") or mid)
        created = item.get("created")
        created_s = ""
        if isinstance(created, (int, float)) and created > 0:
            created_s = datetime.fromtimestamp(int(created), tz=TZ).strftime("%Y-%m-%d %H:%M")
        free.append(
            {
                "id": mid,
                "name": name,
                "created": created_s,
                "url": f"https://openrouter.ai/{mid}",
            }
        )
    free.sort(key=lambda x: (x.get("created") or "", x["id"]), reverse=True)
    return free


def fetch_web_sources() -> dict[str, Any]:
    results: dict[str, Any] = {}
    for src in WEB_SOURCES:
        status, body, err = http_get(src["url"])
        entry: dict[str, Any] = {
            "id": src["id"],
            "name": src["name"],
            "url": src["url"],
            "bots": src["bots"],
            "ok": status == 200 and not err,
            "status": status,
            "error": err,
            "fetched_at": iso_local(),
            "items": [],
            "fingerprint": "",
        }
        if entry["ok"] and src.get("kind") == "openrouter_models":
            try:
                items = parse_openrouter_models(body)
                entry["items"] = items
                entry["fingerprint"] = sha1("\n".join(sorted(i["id"] for i in items)))
            except ValueError as exc:
                entry["ok"] = False
                entry["error"] = str(exc)
        results[src["id"]] = entry
    return results


def x_shared_paths(day: str) -> tuple[Path, Path]:
    return CACHE_DIR / f"x-shared-{day}.json", CACHE_DIR / f"x-shared-{day}.md"


def load_x_shared(day: str) -> dict[str, Any] | None:
    path, _ = x_shared_paths(day)
    if not path.exists():
        return None
    data = load_json(path, None)
    if not isinstance(data, dict):
        return None
    written = str(data.get("written_at") or "")
    try:
        cleaned = written
        for suffix in (" 北京时间", " CST", " UTC", f" {TZ.tzname(None)}"):
            if cleaned.endswith(suffix):
                cleaned = cleaned[: -len(suffix)]
                break
        if "T" in cleaned:
            dt = datetime.fromisoformat(cleaned)
        else:
            dt = datetime.strptime(cleaned, "%Y-%m-%d %H:%M:%S")
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=TZ)
        if now_local() - dt > timedelta(hours=24):
            return None
    except ValueError:
        if data.get("date") != day:
            return None
    return data


def harvest_local_x_into_shared(day: str, existing: dict[str, Any] | None) -> dict[str, Any] | None:
    """Fold already-saved local drafts into the shared cache. This is not a live X search."""
    posts: dict[str, dict[str, str]] = {}
    if existing:
        for post in existing.get("posts") or []:
            pid = str(post.get("id") or "")
            if pid:
                posts[pid] = post
    added = 0
    for template in HARVEST_TEMPLATES:
        root = resolve_path(template.replace("{day}", day), CONFIG_DIR)
        if not root.is_dir():
            continue
        for path in root.iterdir():
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            ids = STATUS_RE.findall(text)
            fname_m = re.search(r"(\d{15,})", path.name)
            if fname_m:
                ids.append(fname_m.group(1))
            if not ids:
                continue
            pid = ids[0]
            if pid in posts:
                continue
            snippet = " ".join(text.split())
            snippet = snippet[:180]
            url_m = STATUS_RE.search(text)
            url = url_m.group(0) if url_m else f"https://x.com/i/status/{pid}"
            posts[pid] = {
                "id": pid,
                "url": url,
                "snippet": snippet,
                "source_file": path.name,
            }
            added += 1
    if not posts and not existing:
        return existing
    data = {
        "date": day,
        "written_at": iso_local(),
        "writer": (existing or {}).get("writer") or "daily_precheck.harvest_local",
        "note": "Harvested from local drafts by the precheck script; not a live X search. Full retrieval still needs the bot's built-in X search.",
        "posts": list(posts.values()),
        "harvested_added": added,
    }
    json_path, md_path = x_shared_paths(day)
    save_json(json_path, data)
    lines = [
        f"# Shared X cache · {day}",
        f"Written at: {data['written_at']}",
        f"Source: {data['writer']}",
        f"Note: {data['note']}",
        f"Items: {len(data['posts'])} (added {added} from local drafts this run)",
        "",
    ]
    for post in data["posts"][:80]:
        lines.append(f"- {post.get('url', post['id'])}  {post.get('snippet', '')[:80]}")
    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return data


def post_relevant(text: str, kind: str) -> bool:
    blob = text.lower()
    words = HINTS.get(kind) or ()
    if not words:
        return True
    return any(h.lower() in blob for h in words)


def summarize_with_chat(title: str, bullets: list[str]) -> str:
    """Optional short summary via the OpenAI-compatible helper. Falls back to local text."""
    fallback = "\n".join(bullets[:10])
    if not CHAT_SCRIPT.exists() or not bullets or not CHAT_MODEL:
        return fallback
    instruction = (
        f"Write a precheck summary of at most 10 lines in the same language as the items. "
        f"Do not use markdown headings. The subject is「{title}」. "
        f"Only summarize the items below. Do not invent facts. Do not mention secrets."
    )
    env = os.environ.copy()
    if CHAT_MODEL:
        env["MAGPIE_MODEL"] = CHAT_MODEL
    try:
        proc = subprocess.run(
            [sys.executable, str(CHAT_SCRIPT), instruction],
            input="\n".join(bullets[:40]),
            text=True,
            capture_output=True,
            timeout=45,
            env=env,
        )
    except (subprocess.TimeoutExpired, OSError):
        return fallback
    if proc.returncode != 0:
        return fallback
    text = (proc.stdout or "").strip()
    if not text or "MAGPIE_OFFLINE" in (proc.stderr or ""):
        return fallback
    lines = [ln.rstrip() for ln in text.splitlines() if ln.strip()]
    return "\n".join(lines[:10])


def verdict_for_bot(
    bot: str,
    web: dict[str, Any],
    prev_fp: dict[str, Any],
    seen: dict[str, Any],
    x_shared: dict[str, Any] | None,
) -> dict[str, Any]:
    cfg = BOTS[bot]
    new_items: list[dict[str, str]] = []
    web_errors: list[str] = []
    seen_models = {m.lower() for m in seen.get("openrouter_free_models") or []}
    prev_models = set(((prev_fp.get("openrouter_free_models") or {}).get("ids")) or [])
    known_models = seen_models | {m.lower() for m in prev_models}

    for src_id, entry in web.items():
        if bot not in entry.get("bots", []):
            continue
        if not entry.get("ok"):
            web_errors.append(f"{entry['name']}：{entry.get('error') or 'request failed'}")
            continue
        if entry.get("kind") == "openrouter_models" or src_id == "openrouter_free_models":
            for item in entry.get("items") or []:
                mid = item["id"].lower()
                if mid not in known_models:
                    new_items.append(
                        {
                            "kind": "openrouter_free_model",
                            "title": item.get("name") or item["id"],
                            "id": item["id"],
                            "url": item.get("url") or "",
                            "extra": f"listed at {item['created']}" if item.get("created") else "",
                            "source": entry["name"],
                        }
                    )

    seen_posts = set(seen.get("post_ids") or [])
    x_new: list[dict[str, str]] = []
    x_status = "missing"
    if x_shared:
        x_status = "present"
        for post in x_shared.get("posts") or []:
            pid = str(post.get("id") or "")
            blob = " ".join([post.get("snippet") or "", post.get("url") or "", post.get("text") or ""])
            if pid and pid not in seen_posts and post_relevant(blob, str(cfg.get("x_relevance") or "")):
                x_new.append(
                    {
                        "kind": "x_post",
                        "title": pid,
                        "id": pid,
                        "url": post.get("url") or f"https://x.com/i/status/{pid}",
                        "extra": (post.get("snippet") or "")[:120],
                        "source": "shared X cache",
                    }
                )
        new_items.extend(x_new)

    if new_items:
        verdict = "有新内容"
        code = 0
    elif cfg.get("needs_x") and x_status == "missing":
        verdict = "需自查X"
        code = 20
    else:
        verdict = "无新内容"
        code = 10

    return {
        "bot": bot,
        "name": cfg.get("name") or bot,
        "verdict": verdict,
        "code": code,
        "new_items": new_items,
        "web_errors": web_errors,
        "x_status": x_status,
        "x_shared_count": len((x_shared or {}).get("posts") or []),
        "x_new_count": len(x_new),
        "web_new_count": len(new_items) - len(x_new),
    }


def render_cache_md(result: dict[str, Any], web: dict[str, Any], day: str, summary: str) -> str:
    shared_path = CACHE_DIR / f"x-shared-{day}.json"
    lines = [
        f"# 预检结果：{result['name']} · {day}",
        f"检查时间：{iso_local()}",
        f"判断：{result['verdict']}",
        "",
        "## 来源",
    ]
    used = False
    for entry in web.values():
        if result["bot"] not in entry.get("bots", []):
            continue
        used = True
        state = "成功" if entry.get("ok") else f"失败（{entry.get('error') or entry.get('status')}）"
        count = len(entry.get("items") or [])
        lines.append(f"- {entry['name']}：{entry['url']}（{state}，当前 {count} 条）")
    if result["x_status"] == "present":
        lines.append(
            f"- 共用 X 缓存：{shared_path}"
            f"（{result['x_shared_count']} 条，其中对本机器人可能新的 {result['x_new_count']} 条）"
        )
    else:
        lines.append(
            "- X 搜索：脚本无法使用内置 X 搜索，今天还没有共用 X 缓存。"
            "请机器人用内置搜索完成后，把去重后的帖子写入 "
            f"{shared_path}，供其他机器人复用。"
        )
    if not used:
        lines.append("- 本机器人没有配置可直接请求的网站源，预检主要看共用 X 缓存和本地去重库。")
    lines += ["", "## 摘要"]
    lines.append(summary.strip() or "（无摘要）")
    lines += ["", "## 新条目"]
    if result["new_items"]:
        for item in result["new_items"][:50]:
            extra = f"  {item['extra']}" if item.get("extra") else ""
            lines.append(f"- [{item.get('source')}] {item.get('url') or item.get('id')}{extra}")
    else:
        if result["verdict"] == "需自查X":
            lines.append("- 网页源没有发现新条目。X 是否有新帖，须由机器人用内置搜索自查。")
        else:
            lines.append("- 无。")
    if result["web_errors"]:
        lines += ["", "## 网页源错误"]
        for err in result["web_errors"]:
            lines.append(f"- {err}")
    lines += [
        "",
        "## 给机器人的用法",
        "- 判断为「无新内容」：静默结束，不要再搜索，不要调大模型，不要发送「今天没有更新」。",
        "- 判断为「有新内容」：只读本文件和共用缓存继续做，不要把同一批来源再搜一遍。",
        "- 判断为「需自查X」：网页部分可跳过；用内置 X 搜索补查后，把结果写入共用 X 缓存。",
        "",
    ]
    return "\n".join(lines)


def update_fingerprints(prev: dict[str, Any], web: dict[str, Any], day: str) -> dict[str, Any]:
    out = dict(prev)
    out["updated_at"] = iso_local()
    out["date"] = day
    for entry in web.values():
        if not entry.get("ok"):
            continue
        if entry.get("id") == "openrouter_free_models" or "openrouter" in str(entry.get("id") or ""):
            out["openrouter_free_models"] = {
                "fingerprint": entry.get("fingerprint"),
                "ids": [i["id"] for i in entry.get("items") or []],
                "fetched_at": entry.get("fetched_at"),
            }
    return out


def run(bot_ids: list[str]) -> int:
    ensure_dirs()
    day = today_str()
    seen = build_seen_index()
    save_json(STATE_DIR / "seen.json", seen)

    web = fetch_web_sources()
    # Attach source kind so later checks can use it.
    for src in WEB_SOURCES:
        if src["id"] in web:
            web[src["id"]]["kind"] = src.get("kind")
    fp_path = STATE_DIR / "fingerprints.json"
    prev_fp = load_json(fp_path, {})

    x_shared = load_x_shared(day)
    x_shared = harvest_local_x_into_shared(day, x_shared)

    codes: list[int] = []
    for bot in bot_ids:
        result = verdict_for_bot(bot, web, prev_fp, seen, x_shared)
        bullets: list[str] = []
        if result["verdict"] == "需自查X":
            bullets.append("网页源没有新条目，今天还没有可用的共用 X 缓存，须由机器人用内置 X 搜索自查。")
        elif not result["new_items"]:
            bullets.append("对照去重库和上次指纹，没有发现新条目。")
        else:
            bullets.append(
                f"共 {len(result['new_items'])} 条新内容（网页 {result['web_new_count']}，X 缓存 {result['x_new_count']}）。"
            )
            for item in result["new_items"][:8]:
                bullets.append(f"{item.get('id') or ''} {item.get('url') or ''} {item.get('extra') or ''}".strip())
        summary = summarize_with_chat(result["name"], bullets)
        md = render_cache_md(result, web, day, summary)
        out_path = CACHE_DIR / f"{bot}-{day}.md"
        out_path.write_text(md, encoding="utf-8")
        save_json(
            STATE_DIR / f"{bot}-{day}.json",
            {
                "bot": bot,
                "name": result["name"],
                "date": day,
                "checked_at": iso_local(),
                "verdict": result["verdict"],
                "code": result["code"],
                "cache_md": str(out_path),
                "new_count": len(result["new_items"]),
                "web_new_count": result["web_new_count"],
                "x_new_count": result["x_new_count"],
                "x_status": result["x_status"],
                "web_errors": result["web_errors"],
            },
        )
        print(f"{result['name']}：{result['verdict']}")
        print(f"缓存：{out_path}")
        print(
            f"新条目：网页 {result['web_new_count']}，X 缓存 {result['x_new_count']}，合计 {len(result['new_items'])}"
        )
        if result["web_errors"]:
            print("网页源错误：" + "；".join(result["web_errors"]))
        print(
            f"共用 X 缓存：{'有，' + str(result['x_shared_count']) + ' 条' if result['x_status'] == 'present' else '无（脚本无法代搜 X）'}"
        )
        print(
            f"本地去重库：帖子 {seen['counts']['post_ids']} 个 ID，免费模型 {seen['counts']['openrouter_free_models']} 个"
        )
        print()
        codes.append(result["code"])

    save_json(fp_path, update_fingerprints(prev_fp, web, day))

    # --bot all: 0 if any bot has new content; else 20 if any needs X search; else 10
    if 1 in codes and all(c == 1 for c in codes):
        return 1
    if 0 in codes:
        return 0
    if 20 in codes:
        return 20
    if 1 in codes:
        return 1
    return 10


def bot_aliases() -> dict[str, str]:
    mapping: dict[str, str] = {}
    for bot_id, cfg in BOTS.items():
        mapping[bot_id.lower()] = bot_id
        for alias in cfg.get("aliases") or []:
            mapping[str(alias).strip().lower()] = bot_id
    return mapping


def main() -> int:
    parser = argparse.ArgumentParser(description="Precheck script for scheduled Grok Bot tasks")
    parser.add_argument("--bot", required=True, help="bot id from config, or all")
    parser.add_argument("--config", default=None, help="path to config JSON (default: ./config.json or config.example.json)")
    args = parser.parse_args()
    try:
        load_runtime(args.config)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"预检出错：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    raw = args.bot.strip().lower()
    aliases = bot_aliases()
    if raw == "all":
        bots = list(BOTS.keys())
    elif raw in aliases:
        bots = [aliases[raw]]
    elif raw in BOTS:
        bots = [raw]
    else:
        known = "|".join(list(BOTS.keys()) + ["all"])
        print(f"未知机器人，请用 --bot {known}", file=sys.stderr)
        return 1
    try:
        return run(bots)
    except Exception as exc:  # noqa: BLE001
        print(f"预检出错：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
