"""
每周自动化调度脚本
用法:
    python3 weekly_job.py weekly     # 每周一次：TikTok 全分类全地区 + Roblox 榜单 → 翻译 → 部署 → 通知
    python3 weekly_job.py monday     # 同 weekly（兼容旧的周一定时任务）
"""

import os
import sys
import json
import re
import shutil
import subprocess
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path

import httpx

from scraper import (
    API_TOKEN,
    scrape_categories,
    archive_to_data,
    download_covers,
    get_today_remaining,
    get_today_usage,
    DAILY_BUDGET,
    DATA_DIR,
    FETCH_ERRORS,
    PaymentRequiredError,
    fetch_roblox_charts,
    download_roblox_icons,
    discover_trending_topics,
    fetch_topic_videos,
    archive_topic_videos,
)
import llm
from llm import llm_call as _llm_call

# 每周一次跑完全部抓取；标签约 140 次 + 新话题约 50 次调用，低于 DAILY_BUDGET。
SCHEDULE = {
    "tiktok": {"categories": None, "regions": None},
}
COMMANDS = ("weekly", "monday")

DINGTALK_BOTS_FILE = Path("dingtalk_bots.json")
PAGES_URL = os.getenv("PAGES_URL", "https://ghioggia.github.io/sea-trending-tiktok")
GITHUB_REPO = os.getenv("GITHUB_REPO", "https://github.com/GHioggia/sea-trending-tiktok.git")
GIT_PUSH_PROXY = os.getenv("GIT_PUSH_PROXY", "")  # 留空则直连；内网代理地址只放在 .env，不入库
SSL_CA_CERT = os.getenv("SSL_CERT_FILE") or (
    "/opt/opensandbox/mitmproxy-ca-cert.pem"
    if Path("/opt/opensandbox/mitmproxy-ca-cert.pem").exists()
    else None
)
ROOT = Path(__file__).resolve().parent
SITE_DIR = Path("_site")
LOG_DIR = Path("logs")


def get_monday_date(today: date | None = None) -> date:
    today = today or date.today()
    weekday = today.weekday()  # Mon=0, Sat=5, Sun=6
    if weekday == 5:
        return today + timedelta(days=2)
    elif weekday == 6:
        return today + timedelta(days=1)
    elif weekday == 0:
        return today
    return today + timedelta(days=(7 - weekday))


def run_scrape(day: str):
    config = SCHEDULE[day]
    cats = config.get("categories")
    regions = config.get("regions")
    monday = get_monday_date()
    label_parts = []
    if cats:
        label_parts.append(f"分类: {', '.join(cats)}")
    if regions:
        label_parts.append(f"地区: {', '.join(regions)}")
    print(f"[{day}] 抓取 {' / '.join(label_parts) or '全部'}")
    print(f"  目标归档日期: {monday}")
    print(f"  今日预算剩余: {get_today_remaining()}/{DAILY_BUDGET}")

    # FETCH_ERRORS 是模块级列表，同一进程内多段抓取需各自清空，避免重复告警。
    FETCH_ERRORS.clear()
    try:
        df = scrape_categories(videos_per_tag=30, categories=cats, regions=regions)
    except PaymentRequiredError as e:
        print(f"  抓取中止: {e}")
        notify_alert(day, "TikHub 余额不足，抓取已中止", [str(e), "请到 https://user.tikhub.io/ 充值后重跑本周任务"])
        return False  # 区别于"无数据"的 None：调用方据此中止后续抓取

    if df.empty:
        print("  未获取到数据")
        notify_alert(day, "未获取到任何数据", FETCH_ERRORS)
        return None

    if FETCH_ERRORS:
        notify_alert(day, f"部分标签抓取失败（{len(FETCH_ERRORS)} 个），已获取 {len(df)} 条", FETCH_ERRORS)

    combined_path = archive_to_data(df, target_date=str(monday))
    print(f"  已归档 → {combined_path}")
    download_covers(combined_path)
    print(f"  今日已用: {get_today_usage()}/{DAILY_BUDGET}")
    return combined_path


MAX_WEEKS = 5


def cleanup_old_data():
    """保留最近 MAX_WEEKS 周的数据，删除更早的日期目录"""
    dates_path = DATA_DIR / "dates.json"
    if not dates_path.exists():
        return
    dates = json.loads(dates_path.read_text(encoding="utf-8"))
    if len(dates) <= MAX_WEEKS:
        return

    to_remove = dates[MAX_WEEKS:]
    dates_kept = dates[:MAX_WEEKS]
    for d in to_remove:
        d_dir = DATA_DIR / d
        if d_dir.exists():
            shutil.rmtree(d_dir)
            print(f"  [清理] 已删除过期数据: {d}")
    dates_path.write_text(json.dumps(dates_kept, ensure_ascii=False), encoding="utf-8")
    print(f"  [清理] 保留 {len(dates_kept)} 周，删除 {len(to_remove)} 周")


def _git_push(repo_url: str, refspec: str, cwd: str | None = None, force: bool = False):
    """Push to GitHub, bypassing global insteadOf rewrite via GIT_PUSH_PROXY."""
    cmd = ["git"]
    if GIT_PUSH_PROXY:
        cmd += ["-c", f"http.proxy={GIT_PUSH_PROXY}"]
    cmd += ["-c", "credential.helper=store"]
    cmd += ["push", repo_url, refspec]
    if force:
        cmd.append("-f")
    env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null"}
    r = subprocess.run(cmd, capture_output=True, text=True, cwd=cwd, env=env)
    return r


def preflight_push_check():
    """开跑前先确认推得动 GitHub，把故障点从第 110 分钟提到第 0 分钟。

    推送绕过全局 insteadOf 改写（origin 镜像只读），只能靠 GIT_PUSH_PROXY 出去。
    代理缺失时 github.com 在沙箱内无法解析，但故障要等到 deploy_pages 才暴露——
    那时抓取/翻译/洞察已跑完近 2 小时，API 预算也花掉了。这里用一次 ls-remote
    走与 _git_push 相同的配置提前探路，失败即抛出，由 main() 转成钉钉告警。

    探测必须在仓库外进行：本仓库 .git/config 有一条 http.<github>.proxy 兜底，
    GIT_CONFIG_GLOBAL=/dev/null 屏蔽不掉仓库级配置，而 deploy_pages 推送时 cwd 是
    新克隆的 _site，拿不到这条兜底。在仓库内探测会把「_site 推不动」误判为连通。
    """
    print("[预检] GitHub 推送连通性...")
    cmd = ["git"]
    if GIT_PUSH_PROXY:
        cmd += ["-c", f"http.proxy={GIT_PUSH_PROXY}"]
    cmd += ["ls-remote", "--heads", GITHUB_REPO, "gh-pages"]
    env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null"}
    with tempfile.TemporaryDirectory() as probe_dir:
        r = subprocess.run(cmd, capture_output=True, text=True, cwd=probe_dir, env=env)
    if r.returncode != 0:
        err = r.stderr.strip()
        # 代理地址可能出现在报错里，不外发到钉钉/日志
        for secret in {GIT_PUSH_PROXY, GIT_PUSH_PROXY.split("://")[-1]}:
            if secret:
                err = err.replace(secret, "<GIT_PUSH_PROXY>")
        mode = "直连，GIT_PUSH_PROXY 未配置" if not GIT_PUSH_PROXY else "经 GIT_PUSH_PROXY"
        raise RuntimeError(f"GitHub 推送预检失败（{mode}），已中止本次流水线: {err}")
    print("  正常")


def deploy_pages():
    print("\n[部署] 构建 GitHub Pages...")
    cleanup_old_data()

    if SITE_DIR.exists():
        shutil.rmtree(SITE_DIR)

    remote_url = subprocess.run(
        ["git", "config", "remote.origin.url"],
        capture_output=True, text=True, cwd=str(ROOT),
    ).stdout.strip()

    cloned = False
    if remote_url:
        r = subprocess.run(
            ["git", "clone", "--branch", "gh-pages", "--single-branch",
             "--depth", "1", remote_url, str(SITE_DIR)],
            capture_output=True, text=True,
        )
        cloned = r.returncode == 0

    if not cloned:
        SITE_DIR.mkdir(exist_ok=True)
        subprocess.run(["git", "init"], capture_output=True, text=True, cwd=str(SITE_DIR))
        subprocess.run(["git", "checkout", "-b", "gh-pages"], capture_output=True, text=True, cwd=str(SITE_DIR))

    shutil.copy2("index.html", SITE_DIR / "index.html")
    if (SITE_DIR / "data").exists():
        shutil.rmtree(SITE_DIR / "data")
    shutil.copytree("data", SITE_DIR / "data")

    import os as _os
    _cwd = _os.getcwd()
    try:
        _os.chdir(str(SITE_DIR))
        subprocess.run(["git", "add", "-A"], capture_output=True, text=True)
        commit_result = subprocess.run(
            ["git", "-c", "user.name=bot", "-c", "user.email=bot@scraper",
             "commit", "-m", f"Deploy {date.today().isoformat()}"],
            capture_output=True, text=True
        )
        if "nothing to commit" in commit_result.stdout + commit_result.stderr:
            print("  无变更，跳过部署")
            return
        push_result = _git_push(GITHUB_REPO, "gh-pages:gh-pages", force=True)
        if push_result.returncode != 0:
            print(f"  部署失败: {push_result.stderr}")
            raise RuntimeError(f"git push failed: {push_result.stderr}")
        print("  gh-pages 部署成功")
    finally:
        _os.chdir(_cwd)

    shutil.rmtree(SITE_DIR, ignore_errors=True)


def sync_main():
    """Commit new data and push main branch to GitHub."""
    print("\n[同步] 提交并推送 main 分支...")
    run = lambda cmd: subprocess.run(cmd, capture_output=True, text=True, cwd=str(ROOT))

    run(["git", "add", "data/", "requirements.txt", "scraper.py", "weekly_job.py",
         "index.html", ".env.example"])
    commit_result = run(
        ["git", "-c", "user.name=bot", "-c", "user.email=bot@scraper",
         "commit", "-m", f"Sync weekly data {date.today().isoformat()}"]
    )
    if "nothing to commit" in commit_result.stdout + commit_result.stderr:
        print("  main 无变更，跳过")
        return

    push_result = _git_push(GITHUB_REPO, "main:main", cwd=str(ROOT))
    if push_result.returncode != 0:
        print(f"  main 推送失败: {push_result.stderr}")
    else:
        print("  main 推送成功")
        # 推送是按 URL 直推的，不会更新 origin 的 tracking ref，本地会永远显示 ahead。
        # 补一次 fetch（origin 是实时只读代理）；失败不影响流程。
        subprocess.run(["git", "fetch", "--quiet", "origin", "main"],
                       capture_output=True, text=True, cwd=str(ROOT))


CAT_NAMES = {
    "gaming": "游戏", "comedy": "搞笑", "entertainment": "娱乐",
    "horror": "恐怖", "cute": "萌宠", "dance": "舞蹈",
}
REGION_NAMES = {"ID": "印尼", "TH": "泰国", "PH": "菲律宾", "MY": "马来西亚", "SG": "新加坡"}
FIELDS_TO_KEEP = ["d", "zh", "cat", "r", "p", "l", "cm", "sh", "h"]

CAT_PROMPTS = {
    "horror": (
        "聚焦恐怖内容设计灵感：哪些恐怖元素/题材正在爆发（jumpscare、灵异、都市传说、analog horror 等），"
        "有哪些值得微恐游戏借鉴的创意手法。"
    ),
    "gaming": (
        "聚焦新游戏和新玩法发现：优先关注 Roblox 新体验、独立游戏、新发布游戏、合作恐怖、社交推理和玩家自创规则；"
        "降低 MLBB、Free Fire、ROV 等头部禁忌游戏的权重。区分高分享旧视频与近期新兴话题，不把单条高播放量当成趋势增长。"
    ),
    "comedy": (
        "聚焦整活与玩梗：当前流行什么梗和搞笑套路，"
        "微恐游戏可以如何用幽默和创意的方式蹭这些梗做内容营销。"
    ),
    "entertainment": (
        "聚焦娱乐热点蹭流量：当前有什么热门影视/明星/综艺话题，"
        "微恐游戏可以如何蹭这些娱乐热点做内容营销。"
    ),
    "cute": (
        "聚焦反差营销：萌系内容中有什么爆款套路，"
        "微恐游戏可以如何用蹭这些内容手法制造传播。"
    ),
    "dance": (
        "聚焦挑战赛传播：当前流行什么舞蹈挑战和 viral 趋势。"
    ),
}

CATEGORY_PROMPT_TPL = """\
你是东南亚 TikTok 趋势分析师，服务对象是微恐向休闲游戏开发团队。
以下是本周{region_desc}「{cat_name}」分类的 top 视频数据。
字段：d=描述, zh=中文翻译, r=地区, p=播放, l=点赞, cm=评论, sh=分享, h=标签

{focus}

要求：
- 用 2-3 个要点总结，区分短期爆发趋势和持续流行内容
- 每个要点引用具体视频数据（播放/分享数）佐证
- 直接输出要点内容，不要写开头总结句（如"三个核心趋势："之类）
- 控制在 150 字以内，中文输出，不要用 markdown 标题

数据：
{data}"""

ALL_PROMPT_TPL = """\
你是东南亚 TikTok 趋势分析师，服务对象是微恐向休闲游戏开发团队。
以下是本周{region_desc} TikTok 各分类的 top 视频数据。
字段：d=描述, zh=中文翻译, cat=分类, r=地区, p=播放, l=点赞, cm=评论, sh=分享, h=标签

综合所有分类，提炼本周最值得微恐游戏团队关注的 2-3 个跨分类趋势。
重点关注：可用于游戏内容设计的恐怖元素 + 可用于游戏传播的热门梗/挑战。
区分短期爆发和持续流行。每个要点引用具体视频数据佐证。
直接输出要点内容，不要写开头总结句（如"三个核心趋势："之类）。
控制在 200 字以内，中文输出，不要用 markdown 标题。

数据：
{data}"""

SUMMARY_PROMPT_TPL = """\
以下是本周东南亚 TikTok 各分类的洞察摘要。请用 2 句话概括最值得关注的发现，面向微恐游戏开发团队。
控制在 80 字以内，中文，不要用 markdown。

{insights}"""


def _top_by_region(records: list[dict], n_per_region: int) -> list[dict]:
    by_region = {}
    for r in records:
        by_region.setdefault(r.get("r", "??"), []).append(r)
    result = []
    for region in ["ID", "TH", "PH", "MY", "SG"]:
        region_items = by_region.get(region, [])
        top = sorted(region_items, key=lambda x: (x.get("sh", 0) or 0), reverse=True)[:n_per_region]
        result.extend(top)
    return result


def _slim(records: list[dict]) -> str:
    slim = [{k: r.get(k) for k in FIELDS_TO_KEEP if r.get(k)} for r in records]
    return json.dumps(slim, ensure_ascii=False, indent=1)


# LLM 调用统一在 llm.py（模型链 fallback），此处保留旧名，各调用点不用改


TOPIC_COUNTRIES = {"ID": "印尼", "TH": "泰国", "PH": "菲律宾", "MY": "马来西亚", "SG": "新加坡"}
TOPICS_PER_COUNTRY = 8
TOPIC_TYPES = ["新梗", "挑战", "音乐舞蹈", "游戏", "恐怖灵异", "影视娱乐", "明星网红", "生活日常", "节日", "新闻时事", "体育", "品牌促销", "其他"]
TOPIC_EXCLUDE_TYPES = {"新闻时事", "体育", "品牌促销"}
TOPIC_PROMPT_TPL = """\
以下是{country}本周 TikTok 热门话题榜，每行格式为「编号. #话题 | 投稿数 | 播放量 | 近7天热度曲线(0-100)」。
为每个话题输出一行，格式为「编号. 类别｜中文释义｜关注度」：
- 类别：从 {types} 中选一个
- 中文释义：15-30 字，说明这个话题是什么、为什么火；不确定含义时写「含义不明」，不要编造
- 关注度：对东南亚微恐休闲游戏团队做内容创意和营销的参考价值，填 高/中/低；MLBB、Free Fire、ROV 等头部竞品游戏话题记为 低
按原编号逐行输出，不要解释，不要输出其他内容。

{lines}"""


def _topic_trend(curve: list[int]) -> str:
    """根据 7 天热度曲线标记：new=本周从零冒出，rising=仍在上升"""
    if len(curve) < 4:
        return ""
    if min(curve[:2]) <= 10 and max(curve[-3:]) >= 80:
        return "new"
    if curve[-1] >= 90 and curve[-1] - min(curve[:4]) >= 40:
        return "rising"
    return ""


def _classify_topics(country_name: str, topics: list[dict]) -> None:
    # 大模型偶尔漏行或格式不符，对未分类的话题补问一次
    for _ in range(2):
        pending = [t for t in topics if not t.get("type")]
        if not pending:
            return
        lines = [f"{i}. #{t['tag']} | {t['posts']} | {t['views']} | {t['curve']}" for i, t in enumerate(pending, 1)]
        try:
            text = _llm_call(TOPIC_PROMPT_TPL.format(country=country_name, types="/".join(TOPIC_TYPES), lines="\n".join(lines)), max_tokens=4000)
        except Exception as e:
            print(f"  [话题] {country_name} 分类失败: {e}")
            return
        for line in text.splitlines():
            m = re.match(r"\s*(\d+)[.、]\s*(.+?)\s*[｜|]\s*(.+?)\s*[｜|]\s*(高|中|低)", line)
            if m and 1 <= int(m.group(1)) <= len(pending):
                pending[int(m.group(1)) - 1].update({"type": m.group(2).strip(), "zh": m.group(3).strip(), "attention": m.group(4)})


TOPIC_MERGE_PROMPT_TPL = """\
以下是{country}本周 TikTok 热门话题候选，每行格式为「编号. #标签｜类别｜释义｜投稿数｜共现标签(可能缺省)」。
把实际指同一事件、同一活动或同一内容的标签合并为一组（包括变体拼写、带后缀的细分写法、同一节日/电影/赛事/当事人争议的不同标签）。
释义有出入但代表视频共现标签大量重叠的，也应合并（释义可能不准，共现标签更可信）。
主题相近但事件不同的不要合并。只输出包含 2 个及以上编号的组，每行格式：
编号: 编号, 编号, ...
每组第一个编号为代表标签（选最通用、拼写最简洁或热度最高的那个），其余为变体。
按原编号输出，不要解释，不要输出其他内容。

{lines}"""

TOPIC_REFINE_PROMPT_TPL = """\
以下是{country}本周入选的 TikTok 话题及其近 7 天代表视频标题。
话题榜标签常因真实时事（新闻、娱乐圈争议、社会事件）上榜，标签的字面词义往往不可靠，必须以代表视频标题为主要依据判断话题实际是什么。
对每个话题输出一行，格式「编号. 类别｜中文释义」：
- 类别：从 {types} 中选一个，纠正原有错误分类；时事争议/社会新闻选 新闻时事，当事人是网红/明星选 明星网红
- 中文释义：15-30 字，说明它实际是什么、为什么火；依据不足时写「含义不明」，不要编造
按原编号逐行输出，不要解释，不要输出其他内容。

{blocks}"""


def _topic_sort_key(t: dict):
    return (t["attention"] != "高", t["trend"] == "", t["rank"] or 999)


def _merge_topic_variants(country_name: str, topics: list[dict], extras: dict | None = None) -> list[list[dict]]:
    """大模型把同一事件/活动的变体标签归并成组，组内第 1 个为代表话题；extras 为 tag→共现标签提示"""
    if len(topics) < 2:
        return [[t] for t in topics]
    lines = [f"{i}. #{t['tag']}｜{t.get('type', '')}｜{t.get('zh', '')}｜投稿{t.get('posts', 0)}"
             + (f"｜共现标签 {extras[t['tag']]}" if extras and extras.get(t["tag"]) else "")
             for i, t in enumerate(topics, 1)]
    try:
        text = _llm_call(TOPIC_MERGE_PROMPT_TPL.format(country=country_name, lines="\n".join(lines)), max_tokens=600)
    except Exception as e:
        print(f"  [话题] {country_name} 变体归并失败: {e}")
        return [[t] for t in topics]
    used, groups = set(), []
    for line in text.splitlines():
        m = re.match(r"\s*(\d+)\s*[:：]\s*((?:\d+\s*[,,、]\s*)*\d+)", line)
        if not m:
            continue
        idxs = [int(m.group(1))] + [int(x) for x in re.findall(r"\d+", m.group(2))]
        idxs = [i for i in dict.fromkeys(idxs) if 1 <= i <= len(topics) and i not in used]
        if len(idxs) >= 2:
            used.update(idxs)
            groups.append([topics[i - 1] for i in idxs])
    return groups + [[t] for i, t in enumerate(topics, 1) if i not in used]


def _refine_topic_meanings(country_name: str, picked: list[dict], rec_by_id: dict) -> None:
    """用代表视频标题复核并修正话题的类别与中文释义（字面翻译不可靠，时事类话题尤其容易错）"""
    todo = [t for t in picked if t.get("videos") and any(rec_by_id.get(v) for v in t["videos"])]
    if not todo:
        return
    blocks = []
    for i, t in enumerate(todo, 1):
        vids = sorted((rec_by_id[v] for v in t["videos"] if rec_by_id.get(v)),
                      key=lambda r: -(r.get("p") or 0))[:5]
        titles = "\n".join(
            f'  - "{(v.get("d") or "").strip()[:100]}"' + (f'（中译：{v["zh"].strip()[:60]}）' if v.get("zh") else "")
            for v in vids)
        blocks.append(f'{i}. #{t["tag"]}（原分类：{t.get("type", "")}｜{t.get("zh", "")}）\n{titles}')
    try:
        text = _llm_call(TOPIC_REFINE_PROMPT_TPL.format(
            country=country_name, types="/".join(TOPIC_TYPES), blocks="\n\n".join(blocks)), max_tokens=1200)
    except Exception as e:
        print(f"  [话题] {country_name} 释义复核失败: {e}")
        return
    for line in text.splitlines():
        m = re.match(r"\s*(\d+)[.、]\s*(.+?)\s*[｜|]\s*(.+)", line)
        if m and 1 <= int(m.group(1)) <= len(todo):
            typ, zh = m.group(2).strip(), m.group(3).strip()
            if typ in TOPIC_TYPES and zh:
                todo[int(m.group(1)) - 1].update({"type": typ, "zh": zh})


def _topic_hashtag_summary(videos: list, rec_by_id: dict, limit: int = 8) -> str:
    """话题代表视频里出现次数最多的共现标签（同事件话题的标签会互相出现在对方视频里）"""
    from collections import Counter
    c = Counter()
    for v in videos:
        for tag in ((rec_by_id.get(v) or {}).get("h") or "").split(","):
            if tag.strip():
                c[tag.strip()] += 1
    return " ".join(f"#{t}" for t, _ in c.most_common(limit))


def _remerge_after_refine(country_name: str, picked: list[dict], rec_by_id: dict) -> None:
    """复核释义后二次归并：释义仍互相看不懂的关联话题，用视频共现标签兜底合并"""
    if len(picked) < 2:
        return
    extras = {t["tag"]: _topic_hashtag_summary(t.get("videos", []), rec_by_id) for t in picked}
    merged_heads = []
    for g in _merge_topic_variants(country_name, picked, extras):
        if len(g) < 2:
            continue
        head = g[0]
        head["merged"] = list(dict.fromkeys((head.get("merged") or []) + [m["tag"] for m in g[1:]]))
        ids = list(head.get("videos", []))
        for m in g[1:]:
            m["picked"] = False
            m["merged_into"] = head["tag"]
            ids += [v for v in m.get("videos", []) if v not in ids]
        head["videos"] = ids
        merged_heads.append(head)
    if merged_heads:
        _refine_topic_meanings(country_name, merged_heads, rec_by_id)  # 用并集素材重新校正合并卡释义


def run_topics(target_date: str):
    """各国热门话题榜 → AI 分类筛选 → 变体归并 → 搜索代表视频 → 视频标题复核释义 → topics.json + topic_videos.json"""
    print(f"\n[话题] 发现本周新话题 → {target_date}")
    FETCH_ERRORS.clear()
    try:
        trending = discover_trending_topics(list(TOPIC_COUNTRIES))
        picks = []
        for country, topics in trending.items():
            for t in topics:
                t["trend"] = _topic_trend(t["curve"])
            _classify_topics(TOPIC_COUNTRIES[country], topics)
            # 关注度高直接入选；关注度中须是本周新冒出或上升中，排除常年泛话题
            kept = [t for t in topics if t.get("type") not in TOPIC_EXCLUDE_TYPES
                    and (t.get("attention") == "高" or (t.get("attention") == "中" and t["trend"]))]
            # 入选名额前先归并同一事件的变体标签，一个事件只占一个名额
            clusters = _merge_topic_variants(TOPIC_COUNTRIES[country], kept)
            clusters.sort(key=lambda g: min(_topic_sort_key(m) for m in g))
            for g in clusters[:TOPICS_PER_COUNTRY]:
                head = g[0]
                head["picked"] = True
                if len(g) > 1:
                    head["merged"] = [m["tag"] for m in g[1:]]
                picks.append((country, head["tag"]))
        df = fetch_topic_videos(picks)
        videos_path = archive_topic_videos(df, target_date)
        if not df.empty:
            download_covers(videos_path)
            from translate_data import translate_file
            translate_file(videos_path)
        records = json.loads(videos_path.read_text(encoding="utf-8"))
        by_topic = {}
        for v in records:
            for src in v.get("srcs") or []:
                by_topic.setdefault((src.get("query_region"), src.get("tag")), []).append(v["id"])
        rec_by_id = {v["id"]: v for v in records}
        for country, topics in trending.items():
            for t in topics:
                if t.get("picked"):
                    ids = list(by_topic.get((country, t["tag"]), []))
                    for mt in t.get("merged", []):
                        ids += [vid for vid in by_topic.get((country, mt), []) if vid not in ids]
                    t["videos"] = ids
            picked_list = [t for t in topics if t.get("picked")]
            _refine_topic_meanings(TOPIC_COUNTRIES[country], picked_list, rec_by_id)
            _remerge_after_refine(TOPIC_COUNTRIES[country], picked_list, rec_by_id)
        out = {"date": target_date, "fetched_at": datetime.now().isoformat(timespec="seconds"),
               "countries": TOPIC_COUNTRIES, "topics": trending}
        out_path = DATA_DIR / target_date / "topics.json"
        out_path.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
        print(f"  [话题] 已归档 {len(picks)} 个重点话题 → {out_path}")
        if FETCH_ERRORS:
            notify_alert("weekly", f"话题视频搜索部分失败（{len(FETCH_ERRORS)} 个）", FETCH_ERRORS)
    except PaymentRequiredError as e:
        print(f"  [话题] 中止: {e}")
    except Exception as e:
        print(f"  [话题] 失败（不影响 TikTok 数据）: {e}")
        notify_alert("weekly", "新话题发现失败", [f"{type(e).__name__}: {e}"])


ROBLOX_INTRO_CACHE = Path("cache") / "roblox_intro.json"
ROBLOX_INTRO_PROMPT_TPL = """\
以下是 Roblox 游戏列表，每行格式为「编号. 名称 | 类型 | 开发者简介」。
为每个游戏输出一行，格式为「编号. 中文名｜介绍」：
- 中文名：简洁意译，专有名词可保留英文，去掉名称里的活动标记和表情（如 [UPDATE]、🎃）
- 介绍：30-50 字，说明核心玩法和卖点；属于恐怖、多人合作或社交推理类时要点明
按原编号逐行输出，不要解释，不要输出其他内容。

{lines}"""


def _generate_roblox_intros(games: dict) -> None:
    """为缺少缓存的游戏生成中文名和介绍（按 universeId 永久缓存）"""
    cache = json.loads(ROBLOX_INTRO_CACHE.read_text(encoding="utf-8")) if ROBLOX_INTRO_CACHE.exists() else {}
    todo = [uid for uid in games if uid not in cache]
    print(f"  [Roblox] 中文介绍: 已缓存 {len(games) - len(todo)}，需生成 {len(todo)}")
    for i in range(0, len(todo), 20):
        batch = todo[i:i + 20]
        lines = []
        for n, uid in enumerate(batch, 1):
            g = games[uid]
            desc = " ".join((g.get("desc") or "").split())[:300]
            lines.append(f"{n}. {g.get('name', '')} | {g.get('genre', '')} {g.get('genre2', '')} | {desc}")
        try:
            text = _llm_call(ROBLOX_INTRO_PROMPT_TPL.format(lines="\n".join(lines)), max_tokens=3000)
        except Exception as e:
            print(f"  [Roblox] 中文介绍批次失败: {e}")
            continue
        for line in text.splitlines():
            m = re.match(r"\s*(\d+)[.、]\s*(.+?)\s*[｜|]\s*(.+)", line)
            if m and 1 <= int(m.group(1)) <= len(batch):
                cache[batch[int(m.group(1)) - 1]] = {"zh_name": m.group(2).strip(), "intro": m.group(3).strip()}
        ROBLOX_INTRO_CACHE.write_text(json.dumps(cache, ensure_ascii=False, indent=1), encoding="utf-8")
    for uid, g in games.items():
        g.update(cache.get(uid, {}))


def run_roblox(target_date: str):
    """抓取 Roblox 各国榜单，榜单到手即落盘；图标/中文介绍失败只降级，不丢数据（不消耗 TikHub 额度）"""
    print(f"\n[Roblox] 抓取榜单 → {target_date}")
    try:
        roblox = fetch_roblox_charts()
    except Exception as e:
        print(f"  [Roblox] 失败（不影响 TikTok 数据）: {e}")
        notify_alert("weekly", "Roblox 榜单抓取失败", [f"{type(e).__name__}: {e}"])
        return

    out_dir = DATA_DIR / target_date
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / "roblox.json"

    def _save():
        slim = dict(roblox)
        slim["games"] = {uid: {k: v for k, v in g.items() if k not in ("desc", "icon_url")}
                         for uid, g in roblox["games"].items()}
        slim.update({"date": target_date, "fetched_at": datetime.now().isoformat(timespec="seconds")})
        out_path.write_text(json.dumps(slim, ensure_ascii=False), encoding="utf-8")

    _save()  # 榜单先落盘，后续步骤再失败也不丢数据
    for label, step in (("图标下载", lambda: download_roblox_icons(roblox, out_dir)),
                        ("中文介绍", lambda: _generate_roblox_intros(roblox["games"]))):
        try:
            step()
        except Exception as e:
            print(f"  [Roblox] {label}失败（保留已有数据）: {type(e).__name__}: {e}")
    _save()
    print(f"  [Roblox] 已归档 → {out_path}")


MIN_VIDEOS_FOR_INSIGHT = 5
# 洞察取样口径：每区 top N。钉钉引用池必须用同样的口径，否则正文提到的视频不在清单里，模型只能瞎选。
INSIGHT_SAMPLE_PER_REGION = 7       # 分类洞察
INSIGHT_ALL_SAMPLE_PER_REGION = 10  # 整体洞察
REGIONS_WITH_ALL = {"all": "全东南亚（印尼/泰国/菲律宾/马来西亚/新加坡）", "ID": "印尼", "TH": "泰国", "PH": "菲律宾", "MY": "马来西亚", "SG": "新加坡", "global": "全球"}


def _top_sorted(records: list[dict], n: int) -> list[dict]:
    return sorted(records, key=lambda x: (x.get("sh", 0) or 0), reverse=True)[:n]


def generate_insights(records: list[dict], target_date: str) -> dict:
    print("\n[洞察] 生成 地区×分类 洞察...")
    insights = {"date": target_date}
    call_count = 0

    for region_id, region_desc in REGIONS_WITH_ALL.items():
        region_data = {}
        if region_id == "all":
            pool = [r for r in records if r.get("r") not in ("CN",) and r.get("cat") != "global_trending"]
        else:
            pool = [r for r in records if r.get("r") == region_id]

        if not pool:
            print(f"  [{region_desc}] 无数据，跳过")
            continue

        # 各分类洞察
        for cat_id, cat_name in CAT_NAMES.items():
            cat_records = [r for r in pool if r.get("cat") == cat_id]
            if len(cat_records) < MIN_VIDEOS_FOR_INSIGHT:
                continue
            if region_id == "all":
                sample = _top_by_region(cat_records, INSIGHT_SAMPLE_PER_REGION)
            else:
                sample = _top_sorted(cat_records, 20)
            prompt = CATEGORY_PROMPT_TPL.format(
                region_desc=region_desc,
                cat_name=cat_name,
                focus=CAT_PROMPTS.get(cat_id, ""),
                data=_slim(sample),
            )
            try:
                region_data[cat_id] = _llm_call(prompt)
                call_count += 1
                print(f"  [{region_desc}] {cat_name}: 完成")
            except Exception as e:
                print(f"  [{region_desc}] {cat_name}: 失败 {e}")

        # All Tags 整体洞察
        if region_id == "all":
            sample = _top_by_region(pool, INSIGHT_ALL_SAMPLE_PER_REGION)
        else:
            sample = _top_sorted(pool, 30)
        try:
            region_data["all"] = _llm_call(ALL_PROMPT_TPL.format(
                region_desc=region_desc,
                data=_slim(sample),
            ))
            call_count += 1
            print(f"  [{region_desc}] 整体: 完成")
        except Exception as e:
            print(f"  [{region_desc}] 整体: 失败 {e}")

        insights[region_id] = region_data

    # 钉钉摘要（基于 all 维度的各分类洞察）
    print("  钉钉摘要...")
    all_insights = insights.get("all", {})
    cat_text = "\n".join(f"[{CAT_NAMES.get(k,k)}] {v}" for k, v in all_insights.items() if k != "all" and v)
    try:
        insights["summary"] = _llm_call(SUMMARY_PROMPT_TPL.format(insights=cat_text))
        call_count += 1
        print("  摘要: 完成")
    except Exception as e:
        print(f"  摘要: 失败 {e}")
        insights["summary"] = ""

    out_path = DATA_DIR / target_date / "insights.json"
    out_path.write_text(json.dumps(insights, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"  已保存 → {out_path} (共 {call_count} 次 LLM 调用)")
    return insights


# 钉钉文案默认走 llm.py 的模型链（有 fallback，429 不再直接丢链接）；
# 如需钉住单个模型可设 DINGTALK_MODEL，但会失去链式兜底。
DINGTALK_MODEL = os.getenv("DINGTALK_MODEL", "")

DINGTALK_PROMPT_TPL = """\
你是微恐游戏团队的东南亚 TikTok 趋势分析师，需要撰写钉钉群周报推送的正文部分。

注意：标题、日期、视频总数已由系统自动生成，你只需要写洞察内容。
绝对不要在开头重复写标题、日期、数据概览等信息，直接从洞察内容开始。

严格要求：
- 正文字数 500-600 字（不含 LINKS 引用行），绝对不能超过 600 字，钉钉会截断
- 每个要点的第一句是总结性结论，用 <font color="#FF6600">**总结句**</font> 高亮，后面的数据佐证用普通文字
- 分「恐怖内容灵感」和「传播策略参考」两个板块，用 ### 【板块名】 作为标题（如 ### 【恐怖内容灵感】）
- 每个板块各写 2 个要点，共 4 个要点
- 每个要点开头用不同的 emoji 做视觉分隔（如 👻 🎮 🔥 💡）
- 每个要点 1-2 句话，必须附具体数据（播放/分享数）
- 每个要点写完后另起一行输出引用标记，格式固定为 `LINKS: 编号1,编号2`，编号取自下方「可引用视频清单」，系统会自动替换成视频链接
- 引用标记里只能写编号，绝对不要自己编造或书写视频链接、视频 ID；同一编号不要在多个要点里重复使用
- 最后一行写行动建议，只输出建议内容本身，不要加前缀标题，系统会自动加格式；行动建议之后不要再写 LINKS

以下是各分类的洞察数据供你参考：

各分类洞察：
{cat_insights}

整体洞察：
{all_insight}

可引用视频清单（编号 | 分类 | 地区 | 标题 | 分享/播放）：
{video_list}"""


LINK_REF_RE = re.compile(r"LINKS?\s*[:：]\s*(?:编号\s*)?\d{1,3}(?:[\s,，、]*(?:编号\s*)?\d{1,3})*", re.IGNORECASE)
MAX_LINKS_PER_POINT = 2


def _link_label(rec: dict, width: int = 22) -> str:
    """链接文字：地区 + 标题（优先中文翻译），去掉会破坏 markdown 或白占长度的字符"""
    raw = (rec.get("zh") or rec.get("d") or "").strip()
    text = re.sub(r"[#＃]\S+", "", re.sub(r"[\[\](){}\n\r]+", " ", raw)).strip()
    # 纯标签标题剥离后为空，退回作者名，别把一串 # 塞进链接文字
    text = text or (rec.get("au") or rec.get("an") or "视频").strip()
    if len(text) > width:
        text = text[:width] + "…"
    region = REGION_NAMES.get(rec.get("r"), rec.get("r") or "")
    return f"{region}·{text}" if region else text


def _link_candidates(records: list[dict]) -> dict[int, dict]:
    """钉钉文案的可引用视频池：与 insights["all"] 的取样完全同源（分类 + 整体两份样本去重合并），
    保证洞察正文提到的任何视频都在清单里。分地区洞察不参与钉钉推送，故不纳入。"""
    pool = [r for r in records
            if r.get("r") not in ("CN",) and r.get("cat") != "global_trending" and r.get("url")]
    cands: dict[int, dict] = {}
    seen = set()

    def add(sample: list[dict]):
        for rec in sample:
            vid = rec.get("id")
            if vid and vid not in seen:
                seen.add(vid)
                cands[len(cands) + 1] = rec

    for cat in CAT_NAMES:
        add(_top_by_region([r for r in pool if r.get("cat") == cat], INSIGHT_SAMPLE_PER_REGION))
    add(_top_by_region(pool, INSIGHT_ALL_SAMPLE_PER_REGION))
    return cands


def _video_list_text(cands: dict[int, dict]) -> str:
    return "\n".join(
        f"{i} | {CAT_NAMES.get(r.get('cat'), r.get('cat'))} | {REGION_NAMES.get(r.get('r'), r.get('r'))} | "
        f"{_link_label(r, 30)} | sh {r.get('sh', 0) or 0} / p {r.get('p', 0) or 0}"
        for i, r in cands.items()
    )


def _render_links(body: str, cands: dict[int, dict]) -> str:
    """把 LLM 输出的 `LINKS: 3,7` 标记换成真实视频链接，编号无效时静默丢弃"""
    def repl(m: re.Match) -> str:
        picked = []
        for num in re.findall(r"\d{1,3}", m.group(0)):
            idx = int(num)
            if idx in cands and idx not in picked:
                picked.append(idx)
            if len(picked) >= MAX_LINKS_PER_POINT:
                break
        if not picked:
            return ""
        return "🔗 " + " ｜ ".join(
            f"[{_link_label(cands[i])}]({cands[i]['url']})" for i in picked
        )

    out = LINK_REF_RE.sub(repl, body)
    # 模型写歪的标记（编号缺失/越界到无法匹配）整段清掉，别让 "LINKS:" 字样出现在群里
    out = re.sub(r"LINKS?\s*[:：][^\n]*", "", out, flags=re.IGNORECASE)
    return re.sub(r"\n{3,}", "\n\n", out).strip()


def _load_dingtalk_bots() -> list[dict]:
    if not DINGTALK_BOTS_FILE.exists():
        return []
    bots = json.loads(DINGTALK_BOTS_FILE.read_text(encoding="utf-8"))
    return [b for b in bots if b.get("enabled", True)]


def notify_dingtalk(monday_date: str, records: list[dict], insights: dict):
    bots = _load_dingtalk_bots()
    if not bots:
        print("\n[通知] 跳过：dingtalk_bots.json 中无已启用的机器人")
        return

    total = len(records)

    cat_counts = {}
    region_counts = {}
    for r in records:
        cat = r.get("cat", "unknown")
        region = r.get("r", "??")
        cat_counts[cat] = cat_counts.get(cat, 0) + 1
        region_counts[region] = region_counts.get(region, 0) + 1

    cat_stats = " / ".join(f"{CAT_NAMES.get(c, c)} {n}条" for c, n in sorted(cat_counts.items(), key=lambda x: -x[1]))
    region_stats = " / ".join(f"{REGION_NAMES.get(r, r)} {n}" for r, n in sorted(region_counts.items(), key=lambda x: -x[1]))

    # 钉钉推送基于 all 维度的洞察
    all_insights = insights.get("all", {})
    cat_insights = "\n\n".join(
        f"【{CAT_NAMES.get(k, k)}】\n{v}"
        for k, v in all_insights.items()
        if k != "all" and v
    )

    cands = _link_candidates(records)

    print("\n[通知] 调用 LLM 生成钉钉推送文案...")
    try:
        body = _llm_call(DINGTALK_PROMPT_TPL.format(
            cat_insights=cat_insights,
            all_insight=all_insights.get("all", ""),
            video_list=_video_list_text(cands),
        ), max_tokens=2048, model=DINGTALK_MODEL or None)
        source = f"LLM 生成（{llm.LAST_MODEL}）"
    except Exception as e:
        print(f"  文案生成失败: {e}")
        body = insights.get("summary", "本周洞察已生成，请查看完整报告。")
        source = f"降级为 insights.summary（文案生成失败：{type(e).__name__}）"

    body = _render_links(body, cands)

    # 拆分正文和行动建议（LLM 输出的最后一行；链接行不算建议）
    lines = body.strip().split("\n")
    action_line = ""
    last = lines[-1].strip() if lines else ""
    if last and not last.startswith("🔗"):
        action_line = last
        for prefix in ["💡", "行动建议：", "行动建议:", "**行动建议**：", "**行动建议**:"]:
            action_line = action_line.lstrip(prefix).strip()
        lines = lines[:-1]
    main_body = "\n".join(lines).strip() if lines else body
    while main_body.endswith("---"):
        main_body = main_body[:-3].strip()

    action_block = f"📌 **本周行动建议**：{action_line}\n\n---\n\n" if action_line else ""
    text = (
        f"## 📊 东南亚 TikTok 周报 · {monday_date}\n\n"
        f"本周监测：**{total}** 条视频 | {region_stats}\n\n"
        f"---\n\n"
        f"{main_body}\n\n"
        f"---\n\n"
        f"{action_block}"
        f"📊 [【传送门·需魔法】本周TikTok热点视频>>>]({PAGES_URL})"
    )
    payload = {
        "msgtype": "markdown",
        "markdown": {"title": f"🔥 TikTok 东南亚周报 {monday_date}", "text": text},
    }

    print(f"\n[通知] 发送钉钉消息到 {len(bots)} 个机器人...")
    results = _send_to_bots(bots, payload)
    _archive_dingtalk_text(monday_date, text, results, source)


def _archive_dingtalk_text(monday_date: str, text: str, results: list[str], source: str):
    """把实际推送的钉钉正文留档，便于回看历史周报（钉钉消息本身无法检索）"""
    out_path = DATA_DIR / monday_date / "dingtalk.md"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    header = (
        f"# 钉钉周报留档 · {monday_date}\n\n"
        f"- 发送时间：{datetime.now().isoformat(timespec='seconds')}\n"
        f"- 文案来源：{source}\n"
        f"- 推送结果：{' / '.join(results) if results else '无'}\n\n"
        f"以下为实际发送的 markdown 正文：\n\n"
        f"---\n\n"
    )
    out_path.write_text(header + text + "\n", encoding="utf-8")
    print(f"  [通知] 正文已留档 → {out_path}")


def _send_to_bots(bots: list[dict], payload: dict) -> list[str]:
    results = []
    for bot in bots:
        name = bot.get("name", "未命名")
        webhook = bot.get("webhook", "")
        if not webhook:
            print(f"  [{name}] 跳过：无 webhook")
            results.append(f"{name} ⏭️ 无 webhook")
            continue
        try:
            resp = httpx.post(webhook, json=payload, timeout=10, verify=SSL_CA_CERT or True)
            data = resp.json()
            if data.get("errcode") == 0:
                print(f"  [{name}] 发送成功")
                results.append(f"{name} ✅")
            else:
                print(f"  [{name}] 失败: {data}")
                results.append(f"{name} ❌ errcode={data.get('errcode')}")
        except Exception as e:
            print(f"  [{name}] 异常: {e}")
            results.append(f"{name} ❌ {type(e).__name__}")
    return results


def notify_alert(day: str, title: str, details: list[str]):
    """抓取异常告警，只发给 dingtalk_bots.json 中 alert=true 的机器人"""
    bots = [b for b in _load_dingtalk_bots() if b.get("alert")]
    if not bots:
        print("\n[告警] 跳过：dingtalk_bots.json 中无 alert=true 的机器人")
        return
    shown = details[:10]
    more = f"\n- ……另有 {len(details) - 10} 条" if len(details) > 10 else ""
    text = (
        f"## ⚠️ TikTok 抓取异常 · {day}\n\n"
        f"**{title}**\n\n"
        f"- 运行日期：{date.today()}，归档目标：{get_monday_date()}\n"
        f"- 今日 API 已用：{get_today_usage()}/{DAILY_BUDGET}\n\n"
        + ("\n".join(f"- {d}" for d in shown) + more if shown else "")
    )
    payload = {"msgtype": "markdown", "markdown": {"title": f"⚠️ TikTok 抓取异常 {day}", "text": text}}
    print(f"\n[告警] 发送异常告警到 {len(bots)} 个机器人...")
    _send_to_bots(bots, payload)


def _notification_sent(monday: str) -> bool:
    flag = DATA_DIR / monday / ".notified"
    return flag.exists()


def _mark_notification_sent(monday: str):
    flag = DATA_DIR / monday / ".notified"
    flag.write_text(date.today().isoformat(), encoding="utf-8")


def run_weekly():
    preflight_push_check()

    paid_out = False
    for part in SCHEDULE:
        if run_scrape(part) is False:
            paid_out = True
            break

    monday = str(get_monday_date())
    if not paid_out:
        run_topics(monday)
    run_roblox(monday)
    data_file = DATA_DIR / monday / "combined.json"

    if data_file.exists():
        print(f"\n[翻译] 开始翻译 {data_file}...")
        try:
            from translate_data import translate_file
            translate_file(data_file)
        except Exception as e:
            print(f"  翻译失败（不影响数据）: {e}")

        records = json.loads(data_file.read_text(encoding="utf-8"))
        insights = generate_insights(records, monday)

        deploy_pages()
        sync_main()

        if _notification_sent(monday):
            print(f"\n[通知] 跳过：{monday} 已发送过通知（防重复）")
        else:
            notify_dingtalk(monday, records, insights)
            _mark_notification_sent(monday)
    else:
        print(f"\n[!] 未找到 {data_file}，跳过部署和通知")


def main():
    if not API_TOKEN or API_TOKEN == "your_token_here":
        print("错误: 请先在 .env 文件中设置 TIKHUB_API_TOKEN")
        return

    LOG_DIR.mkdir(exist_ok=True)

    if len(sys.argv) < 2:
        print(__doc__)
        return

    day = sys.argv[1].lower()
    if day not in COMMANDS:
        print(f"不支持的参数: {day}（已改为每周一次，不再按天拆分）")
        print(f"可选: {list(COMMANDS)}")
        return

    try:
        run_weekly()
    except Exception as e:
        notify_alert(day, "任务异常退出", [f"{type(e).__name__}: {e}"])
        raise

    print("\n完成。")


if __name__ == "__main__":
    main()
