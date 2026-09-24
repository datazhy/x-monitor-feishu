"""上周信号周报：时间窗口、硬指标、模型输出清洗、编排（mock LLM 与飞书）。

运行： python -m pytest -q tests/test_weekly.py
"""
from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timedelta, timezone


def _setup_env():
    tmp = tempfile.mkdtemp()
    os.environ["DB_PATH"] = os.path.join(tmp, "test.db")
    os.environ["WEBHOOK_SECRET"] = "testsecret"
    os.environ["FEISHU_WEBHOOK_URL"] = "https://open.feishu.cn/open-apis/bot/v2/hook/xxx"
    from app.config import get_settings

    get_settings.cache_clear()
    from app import db

    existing = getattr(db._local, "conn", None)
    if existing is not None:
        existing.close()
        db._local.conn = None
    db.init_db()
    return db


def _tw(tid, author, text, utc: datetime, **flags):
    return {
        "tweet_id": str(tid),
        "author_handle": author,
        "text": text,
        "tweet_url": f"https://x.com/{author}/status/{tid}",
        "created_at": utc.strftime("%a %b %d %H:%M:%S +0000 %Y"),
        **flags,
    }


def _utc(*a):
    return datetime(*a, tzinfo=timezone.utc)


def test_week_windows():
    from app import scheduler, weekly

    bj = timezone(timedelta(hours=8))
    # 周四凌晨：上周是 9/14（一）~ 9/20（日）
    assert weekly.last_week_bj(datetime(2026, 9, 24, 2, 0, tzinfo=bj)) == ("2026-09-14", "2026-09-20")
    # 周一推送时刻：上周是刚结束的 9/21 ~ 9/27
    assert weekly.last_week_bj(datetime(2026, 9, 28, 8, 30, tzinfo=bj)) == ("2026-09-21", "2026-09-27")
    # 用 UTC 时刻传入也按北京日期算（周一 00:30 UTC = 周一 08:30 北京）
    assert weekly.last_week_bj(datetime(2026, 9, 28, 0, 30, tzinfo=timezone.utc)) == ("2026-09-21", "2026-09-27")
    assert weekly.resolve_week("2026-09-20") == ("2026-09-14", "2026-09-20")
    assert weekly.resolve_week("2026-09-14") == ("2026-09-14", "2026-09-20")
    assert scheduler._monday_beijing_in_utc(8) == ("mon", 0)
    assert scheduler._monday_beijing_in_utc(7) == ("sun", 23)


def test_collect_range_uses_beijing_days_and_original_only():
    db = _setup_env()
    from app import weekly

    rows = [
        _tw(1, "a", "周一零点", _utc(2026, 9, 13, 16, 0, 0)),          # 北京 9/14 00:00 → 入
        _tw(2, "a", "周日深夜前一周", _utc(2026, 9, 13, 15, 59, 59)),  # 北京 9/13 23:59 → 出
        _tw(3, "a", "周日最后一秒", _utc(2026, 9, 20, 15, 59, 59)),    # 北京 9/20 23:59 → 入
        _tw(4, "a", "下周一零点", _utc(2026, 9, 20, 16, 0, 0)),        # 北京 9/21 00:00 → 出
        _tw(5, "a", "回复", _utc(2026, 9, 15, 1, 0, 0), is_reply=True),
    ]
    for r in rows:
        db.insert_tweet(r)
    # 标记列为 NULL 的原创推文也要算进来（COALESCE 口径）
    with db.tx() as conn:
        conn.execute("INSERT INTO tweets(tweet_id, author_handle, text, created_at, received_at,"
                     " is_reply, is_retweet, is_quote) VALUES ('6','b','空标记',?, ?, NULL, NULL, NULL)",
                     (_utc(2026, 9, 16, 1, 0).strftime("%a %b %d %H:%M:%S +0000 %Y"), db.now_iso()))
    got = [t["tweet_id"] for t in weekly.collect_range("2026-09-14", "2026-09-20")]
    assert got == ["1", "6", "3"]


def test_ticker_board_counts_tweets_not_occurrences():
    from app import weekly

    cur = [
        {"author_handle": "a", "text": "$MU $MU $mu 刷屏"},
        {"author_handle": "b", "text": "看好 $MU 和 $NVDA"},
        {"author_handle": "b", "text": "$NVDA again"},
        {"author_handle": "c", "text": "$TSM"},
        # 一个人刷屏 3 条：条数最多，但只有 1 位博主
        {"author_handle": "d", "text": "$DRAM"},
        {"author_handle": "d", "text": "$DRAM"},
        {"author_handle": "d", "text": "$DRAM"},
    ]
    prev = [{"author_handle": "a", "text": "$MU"}, {"author_handle": "a", "text": "$MU $TSM"}]
    board = weekly.ticker_board(cur, prev)
    by = {r["ticker"]: r for r in board}
    assert by["MU"]["mentions"] == 2 and by["MU"]["authors"] == 2 and by["MU"]["prev_mentions"] == 2
    assert by["NVDA"]["mentions"] == 2 and by["NVDA"]["authors"] == 1 and by["NVDA"]["prev_mentions"] == 0
    # 博主数优先，同博主数再比条数
    assert [r["ticker"] for r in board] == ["MU", "DRAM", "NVDA", "TSM"]
    lines = weekly.ticker_lines({"tickers": board, "report": {"stock_names": {"MU": "美光"}}})
    assert lines[0] == "1. 美光 $MU　2 条 · 2 位博主（前一周 2 条 →）"
    assert "前一周未提及" in lines[1]


def test_author_board_new_vs_silent():
    from app import weekly

    cur = [{"author_handle": "a"}] * 3 + [{"author_handle": "n"}]
    prev = [{"author_handle": "a"}, {"author_handle": "s"}]
    board = weekly.author_board(cur, prev, active=["a", "n", "s", "z"], seen_before={"a", "s", "z"})
    assert board["top"][0] == {"handle": "a", "count": 3, "prev": 1, "new": False}
    assert board["top"][1]["new"] is True           # 新加入监控：无基线，不算「前一周 0」
    assert board["silent"] == ["s"]                 # z 前一周也没发，不算沉默
    lines = weekly.author_lines({"authors": board})
    assert lines[0] == "最活跃：@a 3 条（前一周 1） · @n 1 条（新关注）"
    assert lines[1].startswith("上周沉默：@s")


def test_topic_board_merge_trend_streak():
    from app import weekly

    classified = [
        {"topic": "美联储降息", "author": "a"},
        {"topic": "FOMC 利率决议", "author": "b"},
        {"topic": "AI 芯片", "author": "a"},
        {"topic": "其他", "author": "a"},
        {"topic": "闲聊", "author": "c", "is_noise": True},
    ]
    mapping = {"FOMC 利率决议": "美联储降息"}
    # 无前一周周报：不给趋势
    t0 = weekly.topic_board(classified, mapping, None, [])
    assert [(t["topic"], t["tweet_count"], t["author_count"], t["trend"]) for t in t0] == [
        ("美联储降息", 2, 2, None), ("AI 芯片", 1, 1, None)]
    # 有前一周：环比 + 连续周数（history 断档即止）
    t1 = weekly.topic_board(classified, mapping, {"美联储降息": 5},
                            [{"美联储降息"}, {"美联储降息"}, set(), {"美联储降息"}])
    by = {t["topic"]: t for t in t1}
    assert by["美联储降息"]["trend"] == "falling" and by["美联储降息"]["prev_count"] == 5
    assert by["美联储降息"]["streak_weeks"] == 3
    assert by["AI 芯片"]["trend"] == "new" and by["AI 芯片"]["streak_weeks"] == 1
    assert weekly.topic_meta(by["美联储降息"]) == "2 条 / 2 位 · 前一周 5 条 ↓降温 · 连续 3 周"
    assert weekly.topic_meta(by["AI 芯片"]) == "1 条 / 1 位 · 🆕新话题"


def test_merge_topics_falls_back_to_raw_names(monkeypatch):
    from app import llm, weekly

    monkeypatch.setattr(llm, "deepseek_json", lambda *a, **k: json.dumps({"mapping": {
        "美联储议息": "美联储降息", "AI芯片": "", "长名": "超" * 30, "不在输入里": "x"}}))
    m = weekly.merge_topics(["美联储议息", "AI芯片", "长名", "美联储议息"], ["美联储降息"])
    assert m == {"美联储议息": "美联储降息", "AI芯片": "AI芯片", "长名": "长名"}

    def boom(*a, **k):
        raise RuntimeError("timeout")

    monkeypatch.setattr(llm, "deepseek_json", boom)
    assert weekly.merge_topics(["甲", "乙"], []) == {"甲": "甲", "乙": "乙"}


def _fake_llm(monkeypatch, writer_out: dict):
    from app import llm, report, weekly

    def deepseek_json(system, user, max_tokens=8000):
        if system == report._DS_SYS:
            items = []
            for t in json.loads(user):
                topic = "美联储降息" if "Fed" in t["text"] else "AI 芯片"
                items.append({"tweet_id": t["tweet_id"], "author": t["author"], "clean_summary": t["text"],
                              "topic": topic, "type": "news", "importance": 4, "is_noise": False})
            return json.dumps({"items": items})
        assert system == weekly._MERGE_SYS
        return json.dumps({"mapping": {}})

    calls = {"writer": []}

    def report_json(system, user, max_completion_tokens=8000, timeout=180.0):
        calls["writer"].append(json.loads(user))
        return "```json\n" + json.dumps(writer_out, ensure_ascii=False) + "\n```"

    monkeypatch.setattr(llm, "deepseek_json", deepseek_json)
    monkeypatch.setattr(llm, "report_json", report_json)
    return calls


def test_generate_and_send_end_to_end(monkeypatch):
    db = _setup_env()
    from app import feishu, weekly

    for h in ("alice", "bob", "carol"):
        db.upsert_handle(h, None, None)
    # 前一周（9/7~9/13）与上周（9/14~9/20）
    db.insert_tweet(_tw(10, "carol", "old $MU", _utc(2026, 9, 8, 2, 0)))
    db.insert_tweet(_tw(11, "alice", "Fed cut $MU", _utc(2026, 9, 15, 2, 0)))
    db.insert_tweet(_tw(12, "bob", "Fed again $MU $NVDA", _utc(2026, 9, 16, 2, 0)))
    db.insert_tweet(_tw(13, "alice", "chips $NVDA", _utc(2026, 9, 17, 2, 0)))

    calls = _fake_llm(monkeypatch, {
        "tldr": "降息预期主导一周",
        "top_events": [{"title": "美联储", "what_happened": "降息", "why_it_matters": "流动性",
                        "related_authors": ["@Alice", "bob", "stranger"],
                        "source_tweet_ids": ["11", "999", 12]}],
        "topic_notes": [{"topic": "美联储降息", "note": "两位博主讨论"}, {"topic": "编造主题", "note": "x"}],
        "mentioned_stocks": [{"ticker": "$mu", "name": "美光"}, {"ticker": "FAKE", "name": "假"}],
        "consensus_divergence": [{"author": "alice", "description": "看好降息"}, ""],
        "next_watch": [],
        "missed_items": ["芯片需求回暖"],
    })
    sent = []
    monkeypatch.setattr(feishu, "send_card", lambda url, card, secret="": sent.append(card))

    res = weekly.generate_and_send("2026-09-16")
    assert res["week_start"] == "2026-09-14" and res["tweet_count"] == 3 and res["pushed"] is True
    assert len(sent) == 1

    facts = calls["writer"][0]
    assert facts["detected_tickers"] == ["MU", "NVDA"]
    assert {t["tweet_id"] for t in facts["selected_tweets"]} == {"11", "12", "13"}

    full = json.loads(db.get_weekly_report("2026-09-14")["report_json"])
    ev = full["report"]["top_events"][0]
    assert ev["related_authors"] == ["alice", "bob"]                       # 陌生人被剔除、统一小写
    assert [s["tweet_id"] for s in ev["sources"]] == ["11", "12"]          # 不存在的 id 被剔除
    assert ev["sources"][0]["url"] == "https://x.com/alice/status/11"
    assert full["report"]["topic_notes"] == {"美联储降息": "两位博主讨论"}
    assert full["report"]["stock_names"] == {"MU": "美光"}
    assert full["report"]["consensus_divergence"] == ["@alice：看好降息"]
    assert full["tickers"][0] == {"ticker": "MU", "mentions": 2, "authors": 2,
                                  "author_handles": ["alice", "bob"], "prev_mentions": 1}
    # 首期没有前一周周报：主题不给趋势
    assert all(t["trend"] is None for t in full["topic_stats"])
    assert full["authors"]["silent"] == ["carol"]

    card_text = json.dumps(sent[0], ensure_ascii=False)
    assert sent[0]["header"]["title"]["content"] == "上周信号 · 9 月 14 日 – 9 月 20 日周报"
    for key in ("what_happened", "why_it_matters", "description", "related_authors"):
        assert key not in card_text
    assert "[原推1](https://x.com/alice/status/11)" in card_text

    # 同一周再触发：跳过，不重复推送
    assert weekly.generate_and_send("2026-09-14")["skipped"] == "exists"
    assert len(sent) == 1
    # 补推：不调模型，原样再推
    n_writer = len(calls["writer"])
    weekly.resend("2026-09-14")
    assert len(sent) == 2 and len(calls["writer"]) == n_writer
    assert sent[1] == sent[0]


def test_next_week_has_trend_and_no_push_mode(monkeypatch):
    db = _setup_env()
    from app import feishu, weekly

    db.insert_tweet(_tw(11, "alice", "Fed cut", _utc(2026, 9, 15, 2, 0)))
    db.insert_tweet(_tw(21, "alice", "Fed hold", _utc(2026, 9, 22, 2, 0)))
    db.insert_tweet(_tw(22, "bob", "Fed talk", _utc(2026, 9, 23, 2, 0)))
    _fake_llm(monkeypatch, {"tldr": "x", "top_events": []})
    sent = []
    monkeypatch.setattr(feishu, "send_card", lambda url, card, secret="": sent.append(card))

    weekly.generate_and_send("2026-09-14", push=False)
    weekly.generate_and_send("2026-09-21", push=False)
    assert sent == []
    full = json.loads(db.get_weekly_report("2026-09-21")["report_json"])
    t = full["topic_stats"][0]
    assert (t["topic"], t["tweet_count"], t["prev_count"], t["trend"], t["streak_weeks"]) == \
        ("美联储降息", 2, 1, "rising", 2)


def test_empty_week_card(monkeypatch):
    _setup_env()
    from app import weekly

    full = weekly.build("2026-09-14", "2026-09-20")
    assert full["empty"] is True
    card = weekly.build_card(full)
    assert card["header"]["template"] == "grey"
    assert "上周没有抓到" in card["elements"][0]["text"]["content"]
