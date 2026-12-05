# grokbot-precheck

A small precheck script for [Grok Bot](https://x.com) scheduled tasks. It compares public web/API sources and a shared X (Twitter) cache against a local dedupe index, then exits with a status code so the bot only wakes an AI model when something actually changed.

**中文简介：** 这是给 Grok Bot 定时任务用的预检脚本。它先对比公开网页/API 和当天共用的 X 缓存，只有发现新内容时才让机器人继续调用大模型；多个机器人可以共用同一份当天的 X 缓存，用来节省用量。机器人名称、数据目录和数据源都写在配置文件里，不写死业务。

## What it solves

Scheduled Grok Bot routines often wake up, re-read a long history, and call a model even when nothing is new. Usage scales with *wake-ups × re-reads × read size*. This tool cuts that in three ways:

1. **Run a cheap script first.** The scheduled task starts this script. If the exit code is "no new content", the bot should stop silently and not call a model.
2. **Share one X cache per day.** Built-in X search is only available inside a Grok Bot session, so the script cannot search X itself. The first bot that has to search X writes `x-shared-YYYY-MM-DD.json`. Later bots reuse that file for 24 hours.
3. **Dedupe against local history.** Previously seen post IDs, URLs, and OpenRouter `:free` model IDs are collected from directories you configure, so the same item is not reported again.

## Exit codes

| Code | Meaning | What the scheduled bot should do |
| --- | --- | --- |
| `0` | New content found | Read the cache markdown and the shared X cache, then continue. Do not fetch the same sources again. |
| `10` | No new content | Stop silently. Do not search, do not call a model, and do not send a "nothing today" message. |
| `20` | X search needed | Web sources have nothing new, and there is no shared X cache for today. Use the bot's built-in X search, then write the shared cache for the other bots. |
| `1` | Error | Inspect stderr. Do not assume there is new content. |

## Layout

```text
daily_precheck.py      # main precheck
magpie_chat.py         # optional OpenAI-compatible helper for a short summary
config.example.json    # sample bots, sources, hints, and directories
```

Copy the example and edit it. Paths in the config are resolved relative to the config file.

```bash
cp config.example.json config.json
```

`config.json`, `cache/`, and `history/` are gitignored. Do not commit cache files, harvested posts, logs, or secrets.

## Configuration

The example file defines three generic bots: `digest`, `deals`, and `tutorials`. Change the names, aliases, web sources, history directories, and relevance hints to match your own routines. Business rules belong in the config, not in the script.

Useful fields:

- `cache_dir` — where `<bot>-YYYY-MM-DD.md`, `state/`, and `x-shared-YYYY-MM-DD.json` are written. You can also set `PRECHECK_CACHE_DIR`.
- `history_roots` / `history_extra_files` / each bot's `work_globs` — local files used to build the dedupe index.
- `x_harvest_dirs` — optional local draft folders (`{day}` is replaced with today's date). The script can fold already-saved drafts into the shared cache; this is not a live X search.
- `web_sources` — public URLs the script can fetch. The example checks the OpenRouter model catalog and keeps only IDs that end with `:free`.
- `hints` — keywords used to decide whether a cached X post is relevant to a bot.
- `llm` — optional summary helper. Leave `model` empty to skip the model and write a local 10-line summary.

You can point at a config with `--config` or `GROKBOT_PRECHECK_CONFIG`. If neither is set, the script looks for `config.json` next to the process or the script, then falls back to `config.example.json`.

## Usage

```bash
python3 daily_precheck.py --config config.json --bot deals
python3 daily_precheck.py --config config.json --bot all
```

`--bot all` runs every bot in the config. The process exit code is `0` if any bot has new content, otherwise `20` if any bot still needs an X search, otherwise `10`.

## Hooking into a Grok Bot scheduled task

Add a step at the very beginning of each high-usage routine:

1. Run `python3 daily_precheck.py --config /path/to/config.json --bot <id>`.
2. If the exit code is `10`, end the task quietly.
3. If the exit code is `0`, read `cache/<id>-YYYY-MM-DD.md` (and the shared X cache when it exists) and continue the existing workflow.
4. If the exit code is `20`, skip the web sources that were already checked, run the bot's built-in X search, and write the deduped posts to `cache/x-shared-YYYY-MM-DD.json` so later bots can reuse them.

Suggested shape for the shared cache file:

```json
{
  "date": "2026-12-05",
  "written_at": "2026-12-05 12:00:00 Asia/Shanghai",
  "writer": "your-bot-id",
  "posts": [
    {
      "id": "1234567890123456789",
      "url": "https://x.com/example/status/1234567890123456789",
      "snippet": "short text from the post"
    }
  ]
}
```

The first bot of the day is usually the one that performs the X search. Later bots should reuse the file and not search the same queries again.

## Optional model summary

`daily_precheck.py` can ask `magpie_chat.py` to write a summary of at most 10 lines. The helper talks to any OpenAI-compatible `/v1/chat/completions` endpoint, including a self-hosted Magpie or other OpenAI-compatible gateway.

Set these in the environment (or in a file named by `MAGPIE_ENV_FILE`):

- `MAGPIE_BASE_URL` — endpoint root, for example `http://127.0.0.1:8000/v1`
- `MAGPIE_MODEL` — model id (this also overrides `llm.model` in the config)
- `MAGPIE_API_KEY` — sent as a bearer credential when present

If the helper is missing, the endpoint is down, or no model id is configured, the script writes a local summary and still returns a normal precheck exit code. Do not put credentials in the config file or in the repository.

## Requirements

Python 3.10+ and a network path to any web sources you configure. There are no third-party package dependencies.

## License

MIT. See [LICENSE](LICENSE).
