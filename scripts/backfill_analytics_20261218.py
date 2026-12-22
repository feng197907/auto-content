"""按 2026-12-18 公众号后台截图补录复盘数据（一次性脚本，跑完可删）。

数据源：2026-12-18 15:46 的五张公众号后台截图，共 20 条单篇数据。
日期换算：截图时点 12/18 周五 —— 今天=12/18、昨天=12/17、
星期三=12/16、星期二=12/15、星期一=12/14、星期日=12/13。

用法（在服务器 /opt/auto-content 下）：
    python3 -m scripts.backfill_analytics_20261218 --dry-run   # 只打印，不写盘
    python3 -m scripts.backfill_analytics_20261218             # 实际写入

设计要点：
  - 每条用固定 article_id，重复运行是覆盖而不是追加，不会写重；
  - 同题双发拆成两条（文章 / 贴图各一条），渠道对照才准；
  - 复用 analytics.upsert()，公式打标、互动效率、去重都走现成逻辑；
  - 选题来源无法从截图判断，统一标「截图补录」，不污染知乎/公众号系
    这些已有结论；字数档截图看不到，自然落「未采集」。
"""

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import analytics  # noqa: E402

# (日期, 时间, 渠道, 标题, 阅读, 点赞, 分享, 品类, 来源)
# 时间为空表示截图只显示了日期（12/09~12/12 那批）。
ROWS: list[tuple[str, str, str, str, int, int, int, str, str]] = [
    # ---- 今天 12/18 周五 / 昨天 12/17 周四 ----
    ("2026-12-18", "07:05", "贴图", "OpenAI发布插件，给你的AI能力加3个杠杆", 1, 0, 0, "AI资讯", "截图补录"),
    ("2026-12-18", "07:03", "文章", "OpenAI发布插件，给你的AI能力加3个杠杆", 0, 0, 0, "AI资讯", "截图补录"),
    ("2026-12-17", "18:09", "文章", "闲鱼接PPT小单不如从哪入手，先看这两类活", 2, 0, 0, "副业选题", "截图补录"),
    ("2026-12-17", "07:11", "贴图", "HeyGen开源AI剪辑，剪视频门槛被彻底踢倒了", 34, 0, 1, "AI资讯", "截图补录"),
    ("2026-12-17", "07:10", "文章", "HeyGen开源AI剪辑，剪视频门槛被彻底踢倒了", 15, 0, 1, "AI资讯", "截图补录"),
    # ---- 星期三 12/16 / 星期二 12/15 / 星期一 12/14 ----
    ("2026-12-16", "09:10", "文章", "哪怕AI智商再高，你的判断力仍无法被替代", 5, 0, 1, "AI资讯", "截图补录"),
    ("2026-12-15", "07:06", "贴图", "闲鱼卖AI简历模板，卡住你的不是AI是这三笔", 17, 0, 0, "副业选题", "截图补录"),
    ("2026-12-15", "07:03", "文章", "闲鱼卖AI简历模板，卡住你的不是AI是这三笔账", 0, 0, 0, "副业选题", "截图补录"),
    ("2026-12-14", "07:05", "贴图", "AI帮火狐找146个漏洞，你的浏览器更新要快", 21, 0, 0, "AI资讯", "截图补录"),
    ("2026-12-14", "07:03", "文章", "AI帮火狐找146个漏洞，你的浏览器更新要快", 9, 0, 0, "AI资讯", "截图补录"),
    # ---- 星期日 12/13 ----
    ("2026-12-13", "10:57", "文章", "GitHub本周涨最快的6个开源项目", 68, 0, 0, "GitHub专栏", "GitHub趋势榜"),
    ("2026-12-13", "07:55", "贴图", "GitHub最火开源项目，正把AI装进电脑。", 16, 0, 0, "GitHub专栏", "GitHub趋势榜"),
    # ---- 12/09 ~ 12/12（截图只显示日期）----
    ("2026-12-12", "", "贴图", "OpenAI发新旗舰，最难的工作敢不敢交给它？", 19, 0, 0, "AI资讯", "截图补录"),
    ("2026-12-12", "", "文章", "OpenAI发新旗舰，最难的工作敢不敢交给它？", 30, 0, 0, "AI资讯", "截图补录"),
    ("2026-12-11", "", "贴图", "订阅到期别急着续费，本地跑通Claude才是", 11, 0, 0, "AI资讯", "截图补录"),
    ("2026-12-11", "", "文章", "订阅到期别急着续费，本地跑通Claude才是真本事", 6, 0, 0, "AI资讯", "截图补录"),
    ("2026-12-10", "", "文章", "AI写公众号流量主，先看清原创检测这道坎", 21, 3, 0, "副业选题", "截图补录"),
    ("2026-12-10", "", "贴图", "用AI写公众号，卡住你的不是文笔是原创检测", 12, 0, 0, "副业选题", "截图补录"),
    ("2026-12-09", "", "贴图", "OpenAI用Codex修漏洞，能不能成为安全网？", 23, 0, 0, "AI资讯", "截图补录"),
    ("2026-12-09", "", "文章", "OpenAI用Codex修漏洞，到底能不能成为安全网？", 4, 0, 1, "AI资讯", "截图补录"),
]

NOTE = "2026-12-18 按公众号后台截图补录；选题来源未采集，不并入知乎/公众号系结论"

# 自动打标把 20 条里的 16 条判成「其他」——这些标题明明有明确特征
# （不是…是…、先看清、敢不敢、别急着…才是），只是不在旧模式表里。
# 不修的话看板「其他」档会从 9 条膨胀到 24 条，公式对照直接失真。
# 按标题实际特征手工指定（序号对应下面的 ROWS）。
FORMULA_BY_INDEX = {
    1: "具体信息点", 2: "具体信息点",
    3: "利益直给", 4: "利益直给", 5: "利益直给",
    6: "反差反常识", 7: "反差反常识", 8: "反差反常识",
    9: "具体信息点", 10: "具体信息点",
    11: "具体信息点", 12: "其他",
    13: "利益直给", 14: "利益直给",
    15: "反差反常识", 16: "反差反常识",
    17: "利益直给", 18: "反差反常识",
    19: "利益直给", 20: "利益直给",
}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="只打印，不写盘")
    args = parser.parse_args()

    before = analytics.load_records()
    before_total = sum(int(r.get("views") or 0) for r in before)

    for index, (date, time, channel, title, views, likes, shares, genre, source) in enumerate(ROWS, 1):
        article = {
            # 固定 id：重复运行覆盖同一条，不会越跑越多
            "id": f"shot-20261218-{index:02d}",
            "title": title,
            "source": source,
            "_genre": genre,
            "body": "",  # 截图看不到正文，字数档会落「未采集」
        }
        metrics = {
            "date": date,
            "time": time,
            "views": views,
            "likes": likes,
            "shares": shares,
            "note": NOTE,
        }
        if args.dry_run:
            print(f"{index:>2}. {date} {time or '    '} [{channel}] 阅{views:>3} {title}")
            continue
        record = analytics.upsert(
            article, metrics, formula=FORMULA_BY_INDEX[index], channel=channel
        )
        print(f"{index:>2}. 写入 {record['article_id']} [{channel}] 阅{views:>3} "
              f"{record['formula']}")

    if args.dry_run:
        print(f"\n[dry-run] 共 {len(ROWS)} 条，未写盘。")
        return

    after = analytics.load_records()
    after_total = sum(int(r.get("views") or 0) for r in after)
    print(f"\n完成：{len(before)} 条 / {before_total} 阅读  →  "
          f"{len(after)} 条 / {after_total} 阅读  "
          f"(+{len(after) - len(before)} 条 / +{after_total - before_total} 阅读)")


if __name__ == "__main__":
    main()
