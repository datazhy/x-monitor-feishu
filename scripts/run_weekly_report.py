"""手动生成 / 补推一份上周信号周报。

用法：
  python -m scripts.run_weekly_report                       # 上周（北京），生成并推送
  python -m scripts.run_weekly_report 2026-09-14            # 指定那一周里的任一天
  python -m scripts.run_weekly_report 2026-09-14 --no-push  # 只生成存档、不推飞书（补历史/预览）
  python -m scripts.run_weekly_report 2026-09-14 --force    # 已有存档也重新生成
  python -m scripts.run_weekly_report 2026-09-14 --resend   # 不重新生成，把存档再推一次
  python -m scripts.run_weekly_report 2026-09-14 --card     # 打印该周存档对应的飞书卡片 JSON（不推送）
"""
import json
import sys

from app import db, weekly


def main() -> None:
    db.init_db()
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    flags = {a for a in sys.argv[1:] if a.startswith("--")}
    week = args[0] if args else None
    if "--card" in flags:
        start, _ = weekly.resolve_week(week)
        row = db.get_weekly_report(start)
        if not row:
            sys.exit(f"周报 {start} 不存在")
        print(json.dumps(weekly.build_card(json.loads(row["report_json"])), ensure_ascii=False, indent=2))
        return
    if "--resend" in flags:
        print("结果:", weekly.resend(week))
        return
    result = weekly.generate_and_send(week, push="--no-push" not in flags, force="--force" in flags)
    print("结果:", result)


if __name__ == "__main__":
    main()
