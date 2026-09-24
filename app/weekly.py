"""上周信号 · 周报管线。

每周一北京 08:30 推送，统计区间是上周一 00:00 至周日 23:59（北京时间）。

流程：收集上周原创推文 → DeepSeek 逐条去噪/分类（复用早报的分类器）
→ DeepSeek 把各批次独立起的主题名归并成统一口径 → Python 算硬指标
（股票提及榜、主题热度、博主活跃度，全部对比前一周）→ 筛重点
→ DeepSeek 写周报 JSON → 存档 → 飞书卡片推送。

分工与早报一致：所有数字只由 Python 算，模型负责归并、判断与写作。
卡片上的计数直接取自 Python 的统计结果，写作模型没有机会改动它们。

存档里的 JSON 同时是风控看板「X 推送」页周报的数据源，字段改动要两边同步。
"""
from __future__ import annotations

import json
import logging
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone

from . import db, feishu, llm, notifier, report, textutils
from .config import get_settings

log = logging.getLogger(__name__)

_BJ = timezone(timedelta(hours=8))

#: 各榜单在卡片与存档里的条数上限
TICKER_TOP = 10
TOPIC_TOP = 6
ACTIVE_TOP = 5
#: 「连续 N 周」最多回看几期
STREAK_LOOKBACK = 8
#: 主题归并一次最多送多少个原始主题名（按出现频次取前 N，其余按原名统计）
MERGE_MAX = 300

_NOISE_TYPES = ("casual", "duplicate", "low_info")

_MERGE_SYS = (
    "你是周报主题归并引擎。topics 是同一周推文分批标注出的中文主题词及出现次数（[主题词, 次数]），"
    "同一话题常被起了不同名字、粒度也不一致；previous_week_topics 是上一周热度榜用过的主题名。"
    "请把它们归并成适合做「一周主题热度榜」的统一口径：\n"
    "1) 同一话题的不同说法、上下位说法合并为一个，例如「存储」「存储芯片」「DRAM涨价」→「存储芯片」，"
    "「加密货币」「加密货币交易」「比特币ETF」→「加密货币」；\n"
    "2) 与 previous_week_topics 里某个主题说的是同一话题的，直接沿用上一周的名称；"
    "上一周分开统计的主题（如「存储芯片」与「半导体」）本周也保持分开，不得并到一起，否则环比会失真；\n"
    "3) 统一名称要具体可读、2-8 个字；「个股分析」「投资观点」「投资策略」「技术分析」「市场观点」这类"
    "只描述体裁、不描述具体话题的词，一律映射为「其他」；\n"
    "4) 不要把明显无关的事硬并在一起；归并后的主题一般在 20-40 个。\n"
    '只输出 JSON：{"mapping":{"原主题词":"统一名称"}}，必须覆盖 topics 里的每一个原主题词。'
)

_WRITER_SYS = (
    "你是个人情报简报撰稿人，产品名叫「上周信号」，是每周一早上发出的投资向周报。"
    "基于用户提供的【上周已结构化的推文要点与统计事实】写一份中文周报，结论先行、有取舍，"
    "站在一周的尺度提炼主线，而不是按天罗列新闻。严格要求：\n"
    "1) 只依据提供的内容，不得编造价格、数字、日期或事实，不给任何买卖/投资建议。\n"
    "2) 条数、人数、提及次数由系统另行展示，正文不要复述或改写这些统计数字。\n"
    "3) top_events 选 5 件上周最重要的事，按重要性排序；related_authors 填博主 handle（不带 @）；"
    "source_tweet_ids 只能使用 selected_tweets 里给出的 tweet_id，每件最多 3 个。\n"
    "4) topic_notes：为 topic_heat 里的每个主题各写一句 40 字内的上周要点，topic 字段原样照抄主题名，不得新增主题。\n"
    "5) consensus_divergence：2-4 句。写多位博主在同一标的或话题上形成的共识，或观点明显对立的分歧；"
    "每句都必须点名相关博主（写成 @handle）。材料里没有就返回空数组。\n"
    "6) next_watch：0-4 句，只写博主推文里明确提到的、接下来将发生的事件或要观察的指标"
    "（如财报、议息会议、数据发布）；推文没提到的一律不写，没有就返回空数组。\n"
    "7) missed_items：1-3 句，从高价值但没进五件大事的要点里挑。\n"
    "8) mentioned_stocks：必须逐个覆盖 detected_tickers 里的每一个代码（数量、顺序都相同），"
    "为每个代码补一个简短的中文或英文公司名（常见公司用通用中文名，如 AAPL→苹果；"
    "确实不认识的代码 name 留空字符串）；不得新增、改写或杜撰任何代码。\n"
    "9) 所有句子类数组的元素都是可直接展示的中文完整句子，禁止输出对象、字段名或英文 key。正文总长 800-1400 字。\n"
    "10) 严格输出如下 JSON（不要多余字段、不要 markdown）：\n"
    '{"tldr":"60字内一句话概括上周主线","top_events":[{"title":"","what_happened":"","why_it_matters":"",'
    '"related_authors":[],"source_tweet_ids":[]}],"topic_notes":[{"topic":"","note":""}],'
    '"mentioned_stocks":[{"ticker":"MU","name":"美光"}],"consensus_divergence":["@a 与 @b 都认为……"],'
    '"next_watch":["……"],"missed_items":["……"]}'
)


# ---------------- 时间窗口 ----------------
def week_bounds(day: date) -> tuple[date, date]:
    """day 所在自然周的周一与周日。"""
    monday = day - timedelta(days=day.weekday())
    return monday, monday + timedelta(days=6)


def last_week_bj(now: datetime | None = None) -> tuple[str, str]:
    """北京时间「上周」的周一、周日（YYYY-MM-DD）。"""
    today = (now or datetime.now(_BJ)).astimezone(_BJ).date()
    monday, sunday = week_bounds(today - timedelta(days=7))
    return monday.isoformat(), sunday.isoformat()


def resolve_week(day: str | None = None) -> tuple[str, str]:
    """day 为空取上周；否则取 day（任意一天，北京日期）所在的那一周。"""
    if not day:
        return last_week_bj()
    monday, sunday = week_bounds(datetime.strptime(day, "%Y-%m-%d").date())
    return monday.isoformat(), sunday.isoformat()


def _shift(day: str, days: int) -> str:
    return (datetime.strptime(day, "%Y-%m-%d").date() + timedelta(days=days)).isoformat()


def _week_start_utc_iso(week_start: str) -> str:
    """周一北京 00:00 对应的 UTC ISO 时间（与 received_at 同口径，可字符串比较）。"""
    dt = datetime.strptime(week_start, "%Y-%m-%d").replace(tzinfo=_BJ)
    return dt.astimezone(timezone.utc).isoformat()


# ---------------- 取数 ----------------
def collect_range(start: str, end: str) -> list[dict]:
    """北京日期落在 [start, end] 的纯原创推文，按发布时间升序。

    口径与早报 collect() 相同（排除转推/回复/引用），但标记列用 COALESCE：
    `is_reply = 0` 遇上 NULL 求值为 NULL，整行会被静默丢掉。
    """
    rows = db.get_conn().execute(
        "SELECT tweet_id, author_handle, author_name, text, created_at, tweet_url FROM tweets "
        "WHERE COALESCE(is_reply,0)=0 AND COALESCE(is_retweet,0)=0 AND COALESCE(is_quote,0)=0"
    ).fetchall()
    out = []
    for r in rows:
        bj = textutils.to_beijing(r["created_at"])
        # 解析不了的时间会原样返回（非 YYYY-MM-DD 开头），比较时自然落在区间外
        if start <= bj[:10] <= end:
            t = dict(r)
            t["bj"] = bj
            out.append(t)
    out.sort(key=lambda t: t["bj"])
    return out


# ---------------- 硬指标（Python 算，确定性）----------------
def _tweet_tickers(text: str | None) -> set[str]:
    out = set()
    for m in report._CASHTAG_RE.finditer(text or ""):
        out.add(m.group(1).upper() + (f".{m.group(2).upper()}" if m.group(2) else ""))
    return out


def ticker_board(tweets: list[dict], prev_tweets: list[dict], top: int = TICKER_TOP) -> list[dict]:
    """股票提及榜：先按「几位博主在谈」排，再按「提到它的推文条数」排。

    与早报 extract_tickers 按出现次数计不同，周报要看的是关注面：
    一位博主一周发 19 条同一只票，不该压过 5 位博主各提一次的票
    （实测 2026-08-31 那周 $DRAM 19 条全出自一人，按条数排会占第 4）。
    同一条推文里重复写几次只算一次。
    """
    n_cur: dict[str, int] = defaultdict(int)
    authors: dict[str, set] = defaultdict(set)
    n_prev: dict[str, int] = defaultdict(int)
    for t in tweets:
        for sym in _tweet_tickers(t.get("text")):
            n_cur[sym] += 1
            authors[sym].add(t["author_handle"])
    for t in prev_tweets:
        for sym in _tweet_tickers(t.get("text")):
            n_prev[sym] += 1
    rows = [
        {"ticker": sym, "mentions": n, "authors": len(authors[sym]),
         "author_handles": sorted(authors[sym]), "prev_mentions": n_prev.get(sym, 0)}
        for sym, n in n_cur.items()
    ]
    rows.sort(key=lambda r: (-r["authors"], -r["mentions"], r["ticker"]))
    return rows[:top]


def author_board(tweets: list[dict], prev_tweets: list[dict], active: list[str],
                 seen_before: set[str], top: int = ACTIVE_TOP) -> dict:
    """博主活跃度：最活跃的几位（对比前一周），以及前一周发过、上周一条没发的。

    `seen_before` 是这一周开始前就有推文入库的博主。不在其中的是新加入监控的，
    「前一周 0 条」对他们不是沉默而是没有基线，标成新关注、不做对比。
    """
    cur = Counter(t["author_handle"] for t in tweets)
    prev = Counter(t["author_handle"] for t in prev_tweets)
    top_rows = [
        {"handle": h, "count": n, "prev": prev.get(h, 0), "new": h not in seen_before}
        for h, n in sorted(cur.items(), key=lambda x: (-x[1], x[0]))[:top]
    ]
    silent = sorted(h for h in active if cur.get(h, 0) == 0 and prev.get(h, 0) > 0)
    return {"top": top_rows, "silent": silent}


def _is_noise(c: dict) -> bool:
    return bool(c.get("is_noise")) or c.get("type") in _NOISE_TYPES


def _importance(c: dict) -> int:
    try:
        return int(float(c.get("importance") or 1))
    except (TypeError, ValueError):
        return 1


def noise_stats(classified: list[dict]) -> dict:
    """与早报同口径的折叠噪音统计。"""
    noise = {"casual": 0, "duplicates": 0, "low_information": 0}
    for c in classified:
        if not _is_noise(c):
            continue
        typ = c.get("type")
        if typ == "duplicate":
            noise["duplicates"] += 1
        elif typ == "low_info":
            noise["low_information"] += 1
        else:
            noise["casual"] += 1
    return noise


def merge_topics(names: list[str], vocab: list[str]) -> dict[str, str]:
    """把一周内各批次独立起的主题名归并成统一口径（一次 DeepSeek flash 调用）。

    分类按 40 条一批，一周要分十来批，同一话题会被起成「美联储降息」「美联储议息」
    「FOMC 利率决议」各算各的，热度被摊薄、榜单失真。把上一周的主题名当词表一起给模型，
    让同一话题跨周沿用同一个名字 —— 否则两次独立调用几乎不会起出同一个名字，
    环比会全是「新话题」。

    模型输出只当建议：缺的、空的、过长的映射一律回退原名；调用失败整体按原名统计。
    """
    freq = Counter(n for n in names if n)
    ranked = freq.most_common()
    ident = {n: n for n, _ in ranked}
    if not ranked:
        return ident
    payload = {"topics": [[n, c] for n, c in ranked[:MERGE_MAX]], "previous_week_topics": vocab[:60]}
    try:
        raw = llm.deepseek_json(_MERGE_SYS, json.dumps(payload, ensure_ascii=False), max_tokens=8000)
        data = json.loads(raw)
        mapping = data.get("mapping") if isinstance(data, dict) else None
    except Exception as e:  # noqa: BLE001 — 归并是增益，失败不该拖垮整份周报
        log.warning("周报主题归并失败（按原名统计）：%s", e)
        return ident
    if not isinstance(mapping, dict):
        return ident
    out = dict(ident)
    for k, v in mapping.items():
        if k in out and isinstance(v, str) and v.strip() and len(v.strip()) <= 24:
            out[k] = v.strip()
    return out


def topic_board(classified: list[dict], mapping: dict[str, str],
                prev_counts: dict[str, int] | None, history: list[set[str]]) -> list[dict]:
    """主题热度（归并后口径），对比前一周并计算「连续 N 周」。

    `prev_counts` 为 None 表示没有前一周的周报可比，此时不给趋势，不硬凑。
    `history` 是紧邻的前几期周报各自的主题集合（新的在前、中间不断档）。
    「其他」不是话题，不上榜。
    """
    n: dict[str, int] = defaultdict(int)
    authors: dict[str, set] = defaultdict(set)
    for c in classified:
        if _is_noise(c):
            continue
        raw = (c.get("topic") or "").strip() or "其他"
        tp = mapping.get(raw, raw)
        n[tp] += 1
        authors[tp].add(c.get("author"))
    out = []
    for tp, cnt in n.items():
        if tp == "其他":
            continue
        if prev_counts is None:
            prev, trend = None, None
        elif tp not in prev_counts:
            prev, trend = 0, "new"
        else:
            prev = int(prev_counts[tp])
            trend = "rising" if cnt > prev else "falling" if cnt < prev else "stable"
        streak = 1
        for names in history:
            if tp not in names:
                break
            streak += 1
        out.append({"topic": tp, "tweet_count": cnt, "author_count": len(authors[tp]),
                    "prev_count": prev, "trend": trend, "streak_weeks": streak})
    out.sort(key=lambda x: (-x["tweet_count"], -x["author_count"], x["topic"]))
    return out


def _history(week_start: str) -> tuple[dict | None, list[set[str]]]:
    """前一周周报的主题计数（环比基线）+ 紧邻前几期的主题集合（连续周数）。"""
    prev_counts: dict[str, int] | None = None
    history: list[set[str]] = []
    for i in range(1, STREAK_LOOKBACK + 1):
        row = db.get_weekly_report(_shift(week_start, -7 * i))
        if not row:
            break  # 断档即止：连续周数只认首尾相接的几期
        try:
            stats = json.loads(row["report_json"] or "{}").get("topic_stats") or []
        except ValueError:
            break
        if i == 1:
            prev_counts = {t["topic"]: int(t.get("tweet_count") or 0) for t in stats if t.get("topic")}
        history.append({t["topic"] for t in stats if t.get("topic")})
    return prev_counts, history


def _prev_tldr(week_start: str) -> str:
    row = db.get_weekly_report(_shift(week_start, -7))
    if not row:
        return ""
    try:
        return (json.loads(row["report_json"] or "{}").get("report") or {}).get("tldr") or ""
    except ValueError:
        return ""


# ---------------- 写作 ----------------
def write_report(facts: dict) -> dict:
    user = json.dumps(facts, ensure_ascii=False)
    last_err: Exception | None = None
    for attempt in range(3):
        try:
            raw = llm.report_json(_WRITER_SYS, user, max_completion_tokens=12000, timeout=300.0)
            data = json.loads(report._repair_json(raw))
            if isinstance(data, dict):
                return data
            last_err = ValueError("周报 JSON 顶层不是对象")
        except json.JSONDecodeError as e:
            last_err = e
        log.warning("周报 JSON 解析失败(第 %d 次)：%s", attempt + 1, last_err)
    raise RuntimeError(f"周报 JSON 连续 3 次解析失败：{last_err}")


def _sentences(vals, cap: int) -> list[str]:
    if not isinstance(vals, list):
        return []
    out = [report._fmt_signal(v) for v in vals]
    return [s for s in out if s][:cap]


def clean_report(rep: dict, tweets_by_id: dict[str, dict], tickers: list[dict],
                 topics: list[dict]) -> dict:
    """把模型输出收敛到可展示的形状：来源只认本周推文、股票只认榜上代码、
    主题要点只认榜上主题；原推链接直接存进去 —— 源推文约 11 周后会被裁剪，
    存档不能依赖回查推文表。"""
    authors = {t["author_handle"] for t in tweets_by_id.values()}
    events = []
    for e in (rep.get("top_events") or [])[:5]:
        if not isinstance(e, dict):
            continue
        srcs = []
        for sid in e.get("source_tweet_ids") or []:
            t = tweets_by_id.get(str(sid))
            if t and len(srcs) < 3:
                srcs.append({"tweet_id": t["tweet_id"], "url": t["tweet_url"]})
        aus = []
        for a in e.get("related_authors") or []:
            h = str(a).strip().lstrip("@").lower()
            if h in authors and h not in aus:
                aus.append(h)
        events.append({
            "title": str(e.get("title") or "").strip(),
            "what_happened": str(e.get("what_happened") or "").strip(),
            "why_it_matters": str(e.get("why_it_matters") or "").strip(),
            "related_authors": aus,
            "sources": srcs,
        })
    board = {t["topic"] for t in topics}
    notes = {}
    for it in rep.get("topic_notes") or []:
        if isinstance(it, dict) and it.get("topic") in board and it.get("note"):
            notes[it["topic"]] = str(it["note"]).strip()
    valid = {r["ticker"] for r in tickers}
    names = {}
    for it in rep.get("mentioned_stocks") or []:
        if isinstance(it, dict) and it.get("ticker"):
            sym = str(it["ticker"]).upper().lstrip("$")
            if sym in valid:
                names[sym] = str(it.get("name") or "").strip()
    return {
        "tldr": str(rep.get("tldr") or "").strip(),
        "top_events": events,
        "topic_notes": notes,
        "stock_names": names,
        "consensus_divergence": _sentences(rep.get("consensus_divergence"), 4),
        "next_watch": _sentences(rep.get("next_watch"), 4),
        "missed_items": _sentences(rep.get("missed_items"), 3),
    }


# ---------------- 生成 ----------------
def build(week_start: str, week_end: str) -> dict:
    """生成一期周报的完整存档结构（不推送、不落库）。"""
    settings = get_settings()
    tweets = collect_range(week_start, week_end)
    base = {"week_start": week_start, "week_end": week_end}
    if not tweets:
        return {**base, "empty": True, "stats": {"tweet_count": 0, "author_count": 0, "selected_count": 0}}

    prev_tweets = collect_range(_shift(week_start, -7), _shift(week_end, -7))
    by_id = {str(t["tweet_id"]): t for t in tweets}

    classified = [c for c in report.classify(tweets) if isinstance(c, dict)]
    prev_counts, history = _history(week_start)
    mapping = merge_topics([(c.get("topic") or "").strip() for c in classified if not _is_noise(c)],
                           sorted(prev_counts or {}, key=lambda k: -(prev_counts or {})[k]))
    topics = topic_board(classified, mapping, prev_counts, history)
    tickers = ticker_board(tweets, prev_tweets)
    active = [r["handle"] for r in db.active_handles()]
    authors = author_board(tweets, prev_tweets, active,
                           db.authors_seen_before(_week_start_utc_iso(week_start)))

    selected = sorted([c for c in classified if not _is_noise(c)], key=lambda c: -_importance(c))
    selected = selected[: settings.weekly_select_max]
    facts = {
        "week": f"{week_start}（周一）至 {week_end}（周日）",
        "tweet_count": len(tweets),
        "author_count": len({t["author_handle"] for t in tweets}),
        "selected_tweets": [
            {
                "tweet_id": str(c.get("tweet_id")),
                "author": c.get("author"),
                "day": (by_id.get(str(c.get("tweet_id"))) or {}).get("bj", "")[:10],
                "summary": c.get("clean_summary"),
                "topic": mapping.get((c.get("topic") or "").strip(), c.get("topic")),
                "importance": _importance(c),
            }
            for c in selected
        ],
        "topic_heat": [{k: t[k] for k in ("topic", "tweet_count", "author_count", "trend", "streak_weeks")}
                       for t in topics[:TOPIC_TOP]],
        "detected_tickers": [r["ticker"] for r in tickers],
        "ticker_authors": {r["ticker"]: r["author_handles"] for r in tickers},
        "previous_week_tldr": _prev_tldr(week_start),
    }
    rep = clean_report(write_report(facts), by_id, tickers, topics[:TOPIC_TOP])
    return {
        **base,
        "report": rep,
        "stats": {"tweet_count": len(tweets), "author_count": facts["author_count"],
                  "selected_count": len(selected)},
        # 全量主题统计留给下一期做环比基线；展示只取前 TOPIC_TOP
        "topic_stats": topics,
        "tickers": tickers,
        "authors": authors,
        "noise": noise_stats(classified),
    }


# ---------------- 飞书卡片 ----------------
def _cn_day(day: str) -> str:
    d = datetime.strptime(day, "%Y-%m-%d")
    return f"{d.month} 月 {d.day} 日"


def title(full: dict) -> str:
    return f"上周信号 · {_cn_day(full['week_start'])} – {_cn_day(full['week_end'])}周报"


def _vs(cur: int, prev: int) -> str:
    arrow = "↑" if cur > prev else "↓" if cur < prev else "→"
    return f"前一周 {prev} 条 {arrow}"


def ticker_lines(full: dict) -> list[str]:
    names = (full.get("report") or {}).get("stock_names") or {}
    out = []
    for i, r in enumerate(full.get("tickers") or [], 1):
        nm = names.get(r["ticker"], "")
        label = f"{nm} ${r['ticker']}" if nm else f"${r['ticker']}"
        prev = r.get("prev_mentions") or 0
        cmp_ = _vs(r["mentions"], prev) if prev else "前一周未提及"
        out.append(f"{i}. {label}　{r['mentions']} 条 · {r['authors']} 位博主（{cmp_}）")
    return out


_TREND = {"rising": "↑升温", "falling": "↓降温", "stable": "→持平"}


def topic_meta(t: dict) -> str:
    """「12 条 / 5 位 · 前一周 8 条 ↑升温 · 连续 3 周」。"""
    parts = [f"{t['tweet_count']} 条 / {t['author_count']} 位"]
    if t.get("trend") == "new":
        parts.append("🆕新话题")
    elif t.get("trend") in _TREND:
        parts.append(f"前一周 {t.get('prev_count', 0)} 条 {_TREND[t['trend']]}")
    if (t.get("streak_weeks") or 1) >= 2:
        parts.append(f"连续 {t['streak_weeks']} 周")
    return " · ".join(parts)


def author_lines(full: dict) -> list[str]:
    a = full.get("authors") or {}
    out = []
    tops = []
    for r in a.get("top") or []:
        cmp_ = "新关注" if r.get("new") else f"前一周 {r.get('prev', 0)}"
        tops.append(f"@{r['handle']} {r['count']} 条（{cmp_}）")
    if tops:
        out.append("最活跃：" + " · ".join(tops))
    if a.get("silent"):
        out.append("上周沉默：" + "、".join(f"@{h}" for h in a["silent"]) + "（前一周有发推，上周 0 条）")
    return out


def footer(full: dict) -> str:
    s = full.get("stats") or {}
    nz = full.get("noise") or {}
    return (f"共 {s.get('tweet_count', 0)} 条原创推文 · {s.get('author_count', 0)} 位博主 · "
            f"入选 {s.get('selected_count', 0)} 条重点 · 已折叠噪音：闲聊 {nz.get('casual', 0)} · "
            f"重复 {nz.get('duplicates', 0)} · 无新增 {nz.get('low_information', 0)} 条")


def build_card(full: dict) -> dict:
    head = {"template": "purple", "title": {"tag": "plain_text", "content": title(full)}}
    rng = (f"统计区间：{_cn_day(full['week_start'])}（周一）00:00 – "
           f"{_cn_day(full['week_end'])}（周日）23:59，北京时间")
    if full.get("empty"):
        return {"config": {"wide_screen_mode": True}, "header": {**head, "template": "grey"},
                "elements": [{"tag": "div", "text": {"tag": "lark_md",
                              "content": f"上周没有抓到关注博主的原创推文。\n{rng}"}}]}

    rep = full.get("report") or {}
    s = full.get("stats") or {}

    def sec(content: str) -> list[dict]:
        return [{"tag": "hr"}, {"tag": "div", "text": {"tag": "lark_md", "content": content}}]

    elems: list[dict] = [{"tag": "div", "text": {"tag": "lark_md", "content":
        f"**AI 提炼你关注的 {s.get('author_count', 0)} 位博主上周发布的 "
        f"{s.get('tweet_count', 0)} 条原创推文**\n{rng}"}}]
    if rep.get("tldr"):
        elems += sec(f"**📌 一周主线**\n{rep['tldr']}")
    tl = ticker_lines(full)
    if tl:
        elems += sec("**📈 股票提及榜**\n" + "\n".join(tl))

    evs = rep.get("top_events") or []
    if evs:
        lines = ["**🔥 五件大事**"]
        for i, e in enumerate(evs, 1):
            authors = "、".join(f"@{a}" for a in e.get("related_authors") or [])
            src = "  ".join(f"[原推{j}]({x['url']})" for j, x in enumerate(e.get("sources") or [], 1))
            lines.append(
                f"**{i}. {e.get('title', '')}**\n"
                f"· 发生了什么：{e.get('what_happened', '')}\n"
                f"· 为什么重要：{e.get('why_it_matters', '')}"
                + (f"\n· 相关博主：{authors}" if authors else "")
                + (f"\n· {src}" if src else "")
            )
        elems += sec("\n\n".join(lines))

    topics = (full.get("topic_stats") or [])[:TOPIC_TOP]
    if topics:
        notes = rep.get("topic_notes") or {}
        lines = ["**📊 主题热度**"]
        for t in topics:
            note = notes.get(t["topic"])
            lines.append(f"· **{t['topic']}**（{topic_meta(t)}）" + (f"：{note}" if note else ""))
        elems += sec("\n".join(lines))

    for head_txt, key in (("🤝 共识与分歧", "consensus_divergence"), ("🔭 接下来关注", "next_watch"),
                          ("👀 你可能错过了", "missed_items")):
        vals = rep.get(key) or []
        if vals:
            elems += sec(f"**{head_txt}**\n" + "\n".join(f"· {v}" for v in vals))

    al = author_lines(full)
    if al:
        elems += sec("**🗣️ 博主活跃度**\n" + "\n".join(al))

    elems.append({"tag": "note", "elements": [{"tag": "lark_md", "content": footer(full)}]})
    return {"config": {"wide_screen_mode": True}, "header": head, "elements": elems}


# ---------------- 编排 ----------------
def _send(full: dict) -> None:
    s = get_settings()
    feishu.send_card(s.feishu_webhook_url, build_card(full), s.feishu_secret)


def generate_and_send(week: str | None = None, *, push: bool = True, force: bool = False) -> dict:
    """生成并推送一期周报。

    week：该周任意一天（北京日期），为空取上周。
    同一周已有存档时默认跳过 —— 调度器重复触发（重启、补跑）不会重复推送；
    要重新生成用 force，只想把存档再推一次用 resend()。
    先存档再推送：推送失败时周报仍在库里（看板照常展示），可用 resend() 补推。
    """
    start, end = resolve_week(week)
    if not force and db.get_weekly_report(start):
        log.info("周报 %s 已存在，跳过（force=True 可重新生成）", start)
        return {"week_start": start, "skipped": "exists"}

    full = build(start, end)
    db.save_weekly_report(start, end, json.dumps(full, ensure_ascii=False))
    s = full.get("stats") or {}
    detail = f"{start}~{end} 推文{s.get('tweet_count', 0)} 入选{s.get('selected_count', 0)}"
    if push:
        try:
            _send(full)
        except Exception as e:
            db.log_event("weekly_report", False, f"{detail} 推送失败：{e}")
            notifier.notify_admin(f"周报 {start} 已生成但飞书推送失败：{e}\n"
                                  f"补推：python -m scripts.run_weekly_report {start} --resend")
            raise
    db.log_event("weekly_report", True, detail + ("" if push else "（未推送）"))
    log.info("周报已生成%s：%s", "并推送" if push else "（未推送）", detail)
    return {"week_start": start, "week_end": end, "pushed": push, **s}


def resend(week: str | None = None) -> dict:
    """把已存档的周报原样再推一次（不重新生成，不再调用模型）。"""
    start, _ = resolve_week(week)
    row = db.get_weekly_report(start)
    if not row:
        raise RuntimeError(f"周报 {start} 不存在，先生成")
    _send(json.loads(row["report_json"]))
    db.log_event("weekly_report", True, f"{start} 补推")
    return {"week_start": start, "resent": True}
