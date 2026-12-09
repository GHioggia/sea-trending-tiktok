"""
TikTok 东南亚热点短视频抓取工具 v2
每日 50 次 API 请求预算，覆盖印尼/泰国/菲律宾
- Part 1: 按播放/点赞/评论/转发排行拉取 7 日热门视频 (12次)
- Part 2: 按分类标签拉取游戏/搞笑/娱乐视频 (27次)
"""

import os
import json
import time
import hashlib
from datetime import datetime, date
from pathlib import Path

import httpx
import pandas as pd


def _load_dotenv(path=".env"):
    """手动加载 .env 文件，无需 python-dotenv 依赖"""
    env_path = Path(path)
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key, val = key.strip(), val.strip()
        if key not in os.environ:
            os.environ[key] = val


_load_dotenv(Path(__file__).parent / ".env")

# 沙箱出站 HTTPS 经 mitmproxy 中间人，httpx（含 anthropic SDK）默认证书包不认其 CA；
# 封面走 COVER_PROXY 时看到的是 CDN 真实证书，所以用 certifi + 沙箱 CA 的合并包。
# 未显式配置时自动生效，非沙箱环境文件不存在则不生效。
_SANDBOX_CA = Path("/opt/opensandbox/mitmproxy-ca-cert.pem")
if not os.getenv("SSL_CERT_FILE") and _SANDBOX_CA.exists():
    import certifi
    _ca_bundle = Path(__file__).parent / "cache" / "ca-bundle.pem"
    _ca_bundle.parent.mkdir(exist_ok=True)
    _ca_bundle.write_text(
        Path(certifi.where()).read_text(encoding="utf-8") + "\n" + _SANDBOX_CA.read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    os.environ["SSL_CERT_FILE"] = str(_ca_bundle)

BASE_URL = "https://api.tikhub.io"
API_TOKEN = os.getenv("TIKHUB_API_TOKEN", "")
DAILY_BUDGET = 500

# 本次运行中单个标签请求失败的记录，供 weekly_job 判断是否告警
FETCH_ERRORS: list[str] = []


class PaymentRequiredError(Exception):
    """TikHub 返回 402，账户余额不足，应中止整批抓取"""


def _check_payment(resp: httpx.Response):
    if resp.status_code == 402:
        print("  [!] API 余额不足 (402 Payment Required)，请充值后重试")
        raise PaymentRequiredError("TikHub 402 Payment Required：账户余额不足")

REGIONS = {
    "ID": "印尼 Indonesia",
    "TH": "泰国 Thailand",
    "PH": "菲律宾 Philippines",
    "MY": "马来西亚 Malaysia",
    "SG": "新加坡 Singapore",
}

TREND_ORDER_FIELDS = {
    "vv": "播放量",
    "like": "点赞",
    "comment": "评论",
    "repost": "转发",
}

# 标签抓取接口不区分国家：同一标签放进多个地区会得到同一批视频，地区归属失真。
# 因此各国只放本地化标签，跨国通用标签（roblox、analoghorror、kdrama 等）统一放 global。
# 2026-10-24 按 10-26 抓取质量 + 标签视频量验证调整；SG 本地标签量小，恐怖分类暂无可用标签。
CATEGORY_TAGS = {
    "gaming": {
        "name": "游戏",
        "tags": {
            # 以新玩法/小众游戏发现为主；不主动抓取 MLBB、Free Fire、ROV 等头部禁忌游戏。
            "ID": ["robloxindonesia", "gamerindonesia", "gamehoror", "gameandroid", "onlinegame"],
            "TH": ["robloxthailand", "เกมผี", "เกมสยองขวัญ", "เกมอินดี้", "เกมใหม่", "gamingthailand"],
            "PH": ["robloxph", "pinoygamer", "gamingph", "gamingphilippines"],
            "MY": ["robloxmalaysia", "gamingmalaysia", "gamermalaysia"],
            "SG": ["sggaming"],
            "global": ["roblox", "robloxhorror", "horrorgame", "indiegame", "coophorror", "partygame", "socialdeduction", "newgames", "gaming"],
        },
    },
    "comedy": {
        "name": "沙雕搞笑",
        "tags": {
            "ID": ["komedi", "ngakak", "videolucu", "lucu"],
            "TH": ["ตลก", "ตลกไทย", "comedythailand", "คลิปตลก", "ฮาๆ", "สายฮา"],
            "PH": ["pinoycomedy", "pinoyfunny", "hugot", "pinoytiktok", "realtalk"],
            "MY": ["lawak", "lawakmalaysia", "kelakar", "lawakhabis"],
            "SG": ["sgtiktok", "singlish", "sgmemes"],
            "global": ["funny", "meme", "prank"],
        },
    },
    "entertainment": {
        "name": "娱乐(明星/剧集/电影)",
        "tags": {
            "ID": ["drakor", "sinetron", "gosip", "dramakorea"],
            "TH": ["ละคร", "ดารา", "thaidrama", "ละครไทย", "thaibl", "blseries", "บันเทิง"],
            "PH": ["kdramaph", "showbiz", "chismis", "chisme", "opm"],
            "MY": ["dramamelayu", "dramamalaysia", "artismalaysia", "filemmelayu"],
            "SG": ["mediacorp", "sgentertainment"],
            "global": ["kdrama", "movietok"],
        },
    },
    "horror": {
        "name": "恐怖/灵异",
        "tags": {
            "ID": ["ceritahoror", "pocong", "hororindonesia", "kuntilanak", "misteri"],
            "TH": ["เล่าเรื่องผี", "สยองขวัญ", "ผีไทย", "เรื่องผี", "ความลึกลับ"],
            "PH": ["pinoyhorror", "aswang", "multo", "engkanto"],
            "MY": ["seram", "ceritaseram", "hantu", "pontianak"],
            "global": ["horror", "scaryprank", "jumpscare", "creepy", "analoghorror"],
        },
    },
    "cute": {
        "name": "萌娃/萌宠",
        "tags": {
            "ID": ["bayilucu", "anaklucu", "kucinglucu", "hewanlucu", "kucing", "bayi"],
            "TH": ["เด็กน่ารัก", "แมวน่ารัก", "น่ารัก", "สัตว์เลี้ยง", "ทารก", "หมาน่ารัก"],
            "PH": ["pinoycat", "pinoypets", "askal", "babies", "cutepets"],
            "MY": ["kucingcomel", "comel", "babycomel", "anakcomel"],
            "SG": ["sgpets", "catsofsingapore", "dogsofsingapore"],
            "global": ["cute", "cuteanimals", "cutebaby"],
        },
    },
    "dance": {
        "name": "舞蹈/挑战",
        "tags": {
            "ID": ["jedagjedug", "danceindonesia"],
            "TH": ["เต้น", "เต้นออนไลน์", "ท่าเต้น"],
            "PH": ["budots", "pinoydance"],
            "MY": ["dancemalaysia"],
            "SG": ["sgdance", "dancesg"],
            "global": ["dancechallenge", "tiktokdance", "choreography"],
        },
    }
}

# ─── Paths ──────────────────────────────────────────────────────────────────

OUTPUT_DIR = Path("output")
OUTPUT_DIR.mkdir(exist_ok=True)
CACHE_DIR = Path("cache")
CACHE_DIR.mkdir(exist_ok=True)
TAG_CACHE_FILE = CACHE_DIR / "tag_ids.json"
BUDGET_FILE = CACHE_DIR / "budget.json"
VIDEO_CACHE_TTL = 6 * 3600


# ─── Budget Tracker ─────────────────────────────────────────────────────────

def _load_budget() -> dict:
    if BUDGET_FILE.exists():
        return json.loads(BUDGET_FILE.read_text(encoding="utf-8"))
    return {}


def _save_budget(data: dict):
    BUDGET_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def get_today_usage() -> int:
    budget = _load_budget()
    return budget.get(str(date.today()), 0)


def get_today_remaining() -> int:
    return DAILY_BUDGET - get_today_usage()


def _increment_budget():
    budget = _load_budget()
    today = str(date.today())
    budget[today] = budget.get(today, 0) + 1
    _save_budget(budget)


def check_budget(needed: int = 1) -> bool:
    remaining = get_today_remaining()
    if remaining < needed:
        print(f"  [!] 预算不足: 今日剩余 {remaining} 次, 需要 {needed} 次")
        return False
    return True


# ─── Cache ───────────────────────────────────────────────────────────────────

def _load_tag_cache() -> dict:
    if TAG_CACHE_FILE.exists():
        return json.loads(TAG_CACHE_FILE.read_text(encoding="utf-8"))
    return {}


def _save_tag_cache(cache: dict):
    TAG_CACHE_FILE.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")


def _response_cache_path(endpoint: str, params: dict) -> Path:
    key = f"{endpoint}|{json.dumps(params, sort_keys=True)}"
    h = hashlib.md5(key.encode()).hexdigest()
    return CACHE_DIR / f"resp_{h}.json"


def _get_cached_response(endpoint: str, params: dict) -> dict | None:
    path = _response_cache_path(endpoint, params)
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    cached_at = data.get("_cached_at", 0)
    if time.time() - cached_at > VIDEO_CACHE_TTL:
        path.unlink(missing_ok=True)
        return None
    return data.get("response")


def _set_cached_response(endpoint: str, params: dict, response: dict):
    path = _response_cache_path(endpoint, params)
    payload = {"_cached_at": time.time(), "_endpoint": endpoint, "_params": params, "response": response}
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


# ─── API Core ────────────────────────────────────────────────────────────────

def get_headers():
    return {
        "Authorization": f"Bearer {API_TOKEN}",
        "Content-Type": "application/json",
    }


def api_get(endpoint: str, params: dict = None, use_cache: bool = True) -> dict:
    params = params or {}

    if use_cache:
        cached = _get_cached_response(endpoint, params)
        if cached is not None:
            return cached

    if not check_budget():
        raise RuntimeError("今日 API 预算已用完")

    url = f"{BASE_URL}{endpoint}"
    # Count uncached attempts before sending: local budget should not undercount timeouts/errors.
    _increment_budget()
    with httpx.Client(timeout=30) as client:
        resp = client.get(url, headers=get_headers(), params=params)
        _check_payment(resp)
        resp.raise_for_status()
        data = resp.json()

    if use_cache:
        _set_cached_response(endpoint, params, data)
    return data


# ─── API Functions ───────────────────────────────────────────────────────────

def fetch_popular_trends(country_code: str, order_by: str = "vv",
                         period: int = 7, limit: int = 50, page: int = 1) -> dict:
    """获取指定国家指定时间段内按指标排序的热门视频"""
    return api_get("/api/v1/tiktok/ads/get_popular_trends", {
        "country_code": country_code,
        "order_by": order_by,
        "period": period,
        "limit": limit,
        "page": page,
    })


def fetch_hashtag_list(country_code: str, period: int = 7,
                       limit: int = 20, sort_by: str = "popular") -> dict:
    """获取热门标签排行榜"""
    return api_get("/api/v1/tiktok/ads/get_hashtag_list", {
        "country_code": country_code,
        "period": period,
        "limit": limit,
        "sort_by": sort_by,
    })


def fetch_tag_detail(tag_name: str) -> dict:
    """获取话题标签详情（含 challenge ID）"""
    return api_get("/api/v1/tiktok/web/fetch_tag_detail", {"tag_name": tag_name})


def fetch_tag_posts(challenge_id: str, count: int = 30, cursor: int = 0) -> dict:
    """获取话题标签下的视频"""
    return api_get("/api/v1/tiktok/web/fetch_tag_post", {
        "challengeID": challenge_id,
        "count": count,
        "cursor": cursor,
    })


# ─── Parsers ─────────────────────────────────────────────────────────────────

def parse_trend_video(item: dict, country_code: str, order_by: str) -> dict:
    """解析 get_popular_trends 返回的视频对象"""
    return {
        "video_id": str(item.get("id", item.get("item_id", ""))),
        "desc": item.get("title", ""),
        "create_time": "",
        "author_nickname": "",
        "author_unique_id": "",
        "play_count": 0,
        "like_count": 0,
        "comment_count": 0,
        "share_count": 0,
        "duration": item.get("duration", 0),
        "cover_url": item.get("cover", ""),
        "play_url": item.get("item_url", ""),
        "music_title": "",
        "hashtags": "",
        "region": country_code,
        "source": f"trends:{order_by}",
        "category": "trending",
        "tiktok_url": item.get("item_url", ""),
    }


def parse_tag_video(item: dict, region: str, tag_name: str, category: str) -> dict:
    """解析 fetch_tag_post 返回的视频对象"""
    video = item.get("video", {})
    author = item.get("author", {})
    stats = item.get("stats", item.get("statistics", {}))
    music = item.get("music", {})
    challenges = item.get("challenges", [])

    cover_url = ""
    if isinstance(video.get("cover"), str):
        cover_url = video["cover"]
    elif isinstance(video.get("origin_cover"), dict):
        urls = video["origin_cover"].get("url_list", [])
        cover_url = urls[0] if urls else ""

    create_time = item.get("createTime", item.get("create_time", 0))
    if isinstance(create_time, int) and create_time > 0:
        create_time_str = datetime.fromtimestamp(create_time).strftime("%Y-%m-%d %H:%M:%S")
    else:
        create_time_str = str(create_time)

    vid = str(item.get("id", item.get("aweme_id", "")))
    author_uid = author.get("uniqueId", author.get("unique_id", ""))
    tiktok_url = f"https://www.tiktok.com/@{author_uid}/video/{vid}" if author_uid and vid else ""

    return {
        "video_id": vid,
        "desc": item.get("desc", ""),
        "create_time": create_time_str,
        "author_nickname": author.get("nickname", ""),
        "author_unique_id": author_uid,
        "play_count": stats.get("playCount", stats.get("play_count", 0)),
        "like_count": stats.get("diggCount", stats.get("digg_count", 0)),
        "comment_count": stats.get("commentCount", stats.get("comment_count", 0)),
        "share_count": stats.get("shareCount", stats.get("share_count", 0)),
        "duration": video.get("duration", 0),
        "cover_url": cover_url,
        "play_url": "",
        "music_title": music.get("title", ""),
        "hashtags": ", ".join(c.get("title", "") for c in challenges),
        # region remains for backwards-compatible UI; it is the query-list label, not verified audience geography.
        "region": region,
        "query_region": region,
        "query_tag": tag_name,
        "discovered_by": [{"platform": "tiktok", "query_region": region, "tag": tag_name, "category": category}],
        "all_categories": [category],
        "source": f"tag:{tag_name}",
        "category": category,
        "tiktok_url": tiktok_url,
    }


# ─── Video deduplication ─────────────────────────────────────────────────────

def _first_present(item, *keys) -> str:
    """Return the first non-empty, non-NaN value; concat of frames with differing columns fills NaN."""
    for key in keys:
        value = item.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def dedupe_videos(df: pd.DataFrame) -> pd.DataFrame:
    """Deduplicate by platform video ID while preserving every query/category that discovered it."""
    if df.empty or "video_id" not in df.columns:
        return df
    rows = []
    for _, group in df.groupby("video_id", sort=False, dropna=False):
        row = group.iloc[0].to_dict()
        discoveries, regions_seen, tags_seen, categories_seen = [], [], [], []
        for _, item in group.iterrows():
            existing = item.get("discovered_by", [])
            if not isinstance(existing, list):
                existing = []
            if not existing:
                existing = [{
                    "platform": "douyin" if str(item.get("video_id", "")).startswith("dy_") else "tiktok",
                    "query_region": _first_present(item, "query_region", "region"),
                    "tag": _first_present(item, "query_tag", "source"),
                    "category": _first_present(item, "category"),
                }]
            for discovery in existing:
                if discovery not in discoveries:
                    discoveries.append(discovery)
            region = _first_present(item, "query_region", "region")
            tag = _first_present(item, "query_tag", "source")
            category = _first_present(item, "category")
            if region and region not in regions_seen:
                regions_seen.append(region)
            if tag and tag not in tags_seen:
                tags_seen.append(tag)
            if category and category not in categories_seen:
                categories_seen.append(category)
            extra_categories = item.get("all_categories", [])
            if isinstance(extra_categories, list):
                for cat in extra_categories:
                    if cat and cat not in categories_seen:
                        categories_seen.append(cat)
        row["query_region"] = _first_present(row, "query_region") or (regions_seen[0] if regions_seen else "")
        row["query_tag"] = _first_present(row, "query_tag") or (tags_seen[0] if tags_seen else "")
        row["discovered_by"] = discoveries
        row["query_regions"] = regions_seen
        row["query_tags"] = tags_seen
        row["all_categories"] = categories_seen
        rows.append(row)
    return pd.DataFrame(rows)


# ─── Tag ID Resolver ─────────────────────────────────────────────────────────

def resolve_tag_ids(tags: list[str]) -> dict[str, str]:
    """批量解析话题标签名称到 challenge ID（优先读本地缓存）"""
    tag_cache = _load_tag_cache()
    tag_map = {}
    tags_to_fetch = []

    for tag in tags:
        if tag in tag_cache:
            tag_map[tag] = tag_cache[tag]
            print(f"    #{tag} -> ID: {tag_cache[tag]} [cached]")
        else:
            tags_to_fetch.append(tag)

    for tag in tags_to_fetch:
        if not check_budget():
            print(f"    #{tag} -> 跳过 (预算不足)")
            continue
        try:
            data = fetch_tag_detail(tag)
            challenge_info = data.get("data", {}).get("challengeInfo", {}).get("challenge", {})
            cid = challenge_info.get("id", "")
            if cid:
                tag_map[tag] = str(cid)
                tag_cache[tag] = str(cid)
                print(f"    #{tag} -> ID: {cid} [fetched]")
        except PaymentRequiredError:
            raise
        except Exception as e:
            print(f"    #{tag} -> 错误: {e}")
        time.sleep(0.5)

    _save_tag_cache(tag_cache)
    return tag_map


# ─── Scrape Part 1: Trends ───────────────────────────────────────────────────

def scrape_trends(period: int = 7, limit: int = 50) -> pd.DataFrame:
    """Part 1: 拉取3国×4维度的热门趋势视频排行"""
    all_videos = []
    regions = list(REGIONS.keys())
    order_fields = list(TREND_ORDER_FIELDS.keys())

    total_calls = len(regions) * len(order_fields)
    print(f"\n[Part 1] 热门趋势排行 (预计 {total_calls} 次请求)")
    print(f"  地区: {', '.join(REGIONS.values())}")
    print(f"  排序: {', '.join(TREND_ORDER_FIELDS.values())}")
    print(f"  时间范围: {period} 天, 每次取 {limit} 条")

    for region in regions:
        for order_by in order_fields:
            if not check_budget():
                break
            try:
                data = fetch_popular_trends(
                    country_code=region, order_by=order_by,
                    period=period, limit=limit,
                )
                videos = data.get("data", {}).get("data", {}).get("videos", [])
                if not videos:
                    videos = data.get("data", {}).get("videos", [])
                print(f"  {REGIONS[region][:4]} / {TREND_ORDER_FIELDS[order_by]}: {len(videos)} 条")
                for item in videos:
                    all_videos.append(parse_trend_video(item, region, order_by))
            except RuntimeError:
                print("  预算已用完，停止拉取")
                break
            except Exception as e:
                print(f"  {REGIONS[region][:4]} / {TREND_ORDER_FIELDS[order_by]}: 错误 {e}")
            time.sleep(0.8)

    df = pd.DataFrame(all_videos)
    if not df.empty:
        df = dedupe_videos(df)
        print(f"  合计: {len(df)} 条独立视频 (去重后)")
    return df


# ─── Scrape Part 2: Category Tags ────────────────────────────────────────────

def scrape_categories(videos_per_tag: int = 30, categories: list[str] | None = None, regions: list[str] | None = None) -> pd.DataFrame:
    """Part 2: 按分类标签拉取视频。categories 过滤分类，regions 过滤地区。"""
    cats = {k: v for k, v in CATEGORY_TAGS.items() if k in categories} if categories else CATEGORY_TAGS
    all_tags = []
    for cat_id, cat_info in cats.items():
        for region, tags in cat_info["tags"].items():
            if regions and region not in regions:
                continue
            all_tags.extend(tags)

    unique_tags = list(dict.fromkeys(all_tags))
    total_calls = len(unique_tags)
    region_label = ", ".join(regions) if regions else "all"
    print(f"\n[Part 2] 分类标签视频 (预计 {total_calls} 次请求, 不含标签解析)")
    print(f"  分类: {', '.join(c['name'] for c in cats.values())}")
    print(f"  地区: {region_label}")

    # Resolve all tag IDs first
    print(f"\n  解析标签 ID...")
    tag_map = resolve_tag_ids(unique_tags)

    all_videos = []
    for cat_id, cat_info in cats.items():
        cat_name = cat_info["name"]
        print(f"\n  ── {cat_name} ──")
        for region, tags in cat_info["tags"].items():
            if regions and region not in regions:
                continue
            for tag_name in tags:
                tag_id = tag_map.get(tag_name)
                if not tag_id:
                    print(f"    #{tag_name} [{region}]: 无 ID, 跳过")
                    continue
                if not check_budget():
                    print(f"    预算不足，停止")
                    break
                try:
                    data = fetch_tag_posts(challenge_id=tag_id, count=videos_per_tag)
                    items = data.get("data", {}).get("itemList", [])
                    print(f"    #{tag_name} [{region}]: {len(items)} 条")
                    for item in items:
                        all_videos.append(parse_tag_video(item, region, tag_name, cat_id))
                except RuntimeError:
                    print("    预算已用完")
                    break
                except PaymentRequiredError:
                    raise
                except Exception as e:
                    print(f"    #{tag_name} [{region}]: 错误 {e}")
                    FETCH_ERRORS.append(f"#{tag_name} [{region}]: {e}")
                time.sleep(0.8)

    df = pd.DataFrame(all_videos)
    if not df.empty:
        df = dedupe_videos(df)
        print(f"\n  合计: {len(df)} 条独立视频 (去重后)")
    return df


# ─── Archive to data/<date>/ ──────────────────────────────────────────────────

DATA_DIR = Path("data")
DATA_DIR.mkdir(exist_ok=True)

# 列名映射：DataFrame 长列名 → combined.json 短字段名
COLUMN_MAP = {
    "video_id": "id", "desc": "d", "create_time": "t",
    "author_nickname": "an", "author_unique_id": "au",
    "play_count": "p", "like_count": "l", "comment_count": "cm",
    "share_count": "sh", "duration": "dur", "cover_url": "cov",
    "tiktok_url": "url", "hashtags": "h", "region": "r", "category": "cat",
    "query_region": "qr", "query_tag": "qt", "discovered_by": "srcs",
    "all_categories": "cats", "query_regions": "qrs", "query_tags": "qts",
}
DROP_COLS = {"play_url", "music_title", "source"}


def _compact_records(df: pd.DataFrame) -> list[dict]:
    """DataFrame → 前端使用的短字段记录"""
    df2 = df.drop(columns=[c for c in DROP_COLS if c in df.columns], errors="ignore")
    df2 = df2.rename(columns={k: v for k, v in COLUMN_MAP.items() if k in df2.columns})
    return json.loads(df2.to_json(orient="records", force_ascii=False))


def archive_to_data(df: pd.DataFrame, target_date: str | None = None) -> Path:
    """将 DataFrame 归档到 data/<date>/combined.json 并更新 dates.json，合并已有数据"""
    target = target_date or str(date.today())
    date_dir = DATA_DIR / target
    date_dir.mkdir(exist_ok=True)

    new_records = _compact_records(df)

    # Merge existing archive records while retaining all discovery provenance on duplicate IDs.
    combined_path = date_dir / "combined.json"
    if combined_path.exists():
        existing = json.loads(combined_path.read_text(encoding="utf-8"))
        merged_by_id = {}
        order = []
        for record in existing + new_records:
            vid = record.get("id")
            if not vid:
                # Keep malformed/legacy records rather than accidentally merging all empty IDs.
                order.append((None, record))
                continue
            if vid not in merged_by_id:
                merged_by_id[vid] = record.copy()
                order.append((vid, None))
                continue
            target_record = merged_by_id[vid]
            # Retain the previous primary category before refreshing fields from the new record.
            previous_cat = target_record.get("cat")
            if previous_cat:
                old_cats = target_record.get("cats", [])
                if not isinstance(old_cats, list):
                    old_cats = [old_cats] if old_cats else []
                if previous_cat not in old_cats:
                    old_cats.append(previous_cat)
                target_record["cats"] = old_cats
            # Same for the legacy region label: the UI region tabs also match against qrs.
            previous_r = target_record.get("r")
            if previous_r:
                old_qrs = target_record.get("qrs", [])
                if not isinstance(old_qrs, list):
                    old_qrs = [old_qrs] if old_qrs else []
                if previous_r not in old_qrs:
                    old_qrs.append(previous_r)
                target_record["qrs"] = old_qrs
            # New record fields refresh current stats/content, but provenance is unioned across runs.
            for field in ("srcs", "qrs", "qts", "cats"):
                old_values = target_record.get(field, [])
                new_values = record.get(field, [])
                if not isinstance(old_values, list):
                    old_values = [old_values] if old_values else []
                if not isinstance(new_values, list):
                    new_values = [new_values] if new_values else []
                combined = list(old_values)
                for value in new_values:
                    if value not in combined:
                        combined.append(value)
                if combined:
                    target_record[field] = combined
            target_record.update({k: v for k, v in record.items() if k not in {"srcs", "qrs", "qts", "cats"}})
            # Preserve the legacy primary category while also keeping every category in cats.
            if target_record.get("cat") and target_record["cat"] not in target_record.get("cats", []):
                target_record.setdefault("cats", []).append(target_record["cat"])
        new_records = [merged_by_id[vid] if vid is not None else record for vid, record in order]
        print(f"\n  合并已有数据: 共 {len(new_records)} 条，重复视频保留全部来源")

    combined_path.write_text(json.dumps(new_records, ensure_ascii=False), encoding="utf-8")
    print(f"  已归档 {len(new_records)} 条 → {combined_path}")

    # 更新 dates.json
    dates_path = DATA_DIR / "dates.json"
    dates = json.loads(dates_path.read_text(encoding="utf-8")) if dates_path.exists() else []
    if target not in dates:
        dates = [target] + dates
        dates_path.write_text(json.dumps(dates, ensure_ascii=False), encoding="utf-8")
        print(f"  dates.json 已更新: {dates}")

    return combined_path


def download_covers(combined_path: Path, max_width: int = 280, quality: int = 70, max_workers: int = 20):
    """下载 combined.json 中的封面图，压缩为 WebP 缩略图存储到本地"""
    from concurrent.futures import ThreadPoolExecutor, as_completed
    from io import BytesIO
    from PIL import Image

    proxy = os.getenv("COVER_PROXY", os.getenv("HTTPS_PROXY", ""))

    records = json.loads(combined_path.read_text(encoding="utf-8"))
    covers_dir = combined_path.parent / "covers"
    covers_dir.mkdir(exist_ok=True)

    to_download = []
    for r in records:
        cov = r.get("cov", "")
        if not cov or not cov.startswith("http"):
            continue
        vid = r.get("id", "")
        if not vid:
            continue
        out_file = covers_dir / f"{vid}.webp"
        if out_file.exists():
            r["cov"] = f"covers/{vid}.webp"
            continue
        to_download.append((r, cov, out_file))

    if not to_download:
        print(f"  [封面] 无需下载（已有 {len(records)} 条本地封面）")
        combined_path.write_text(json.dumps(records, ensure_ascii=False), encoding="utf-8")
        return combined_path

    print(f"  [封面] 需下载 {len(to_download)} 张，并发 {max_workers}...")
    if proxy:
        print(f"  [封面] 使用代理: {proxy}")
    success = 0
    failed = 0

    client = httpx.Client(timeout=15, follow_redirects=True, proxy=proxy or None)

    def _download_one(item):
        record, url, out_file = item
        try:
            resp = client.get(url)
            if resp.status_code != 200:
                return False
            img = Image.open(BytesIO(resp.content))
            if img.mode in ("RGBA", "P"):
                img = img.convert("RGB")
            w, h = img.size
            if w > max_width:
                ratio = max_width / w
                img = img.resize((max_width, int(h * ratio)), Image.LANCZOS)
            img.save(out_file, "WEBP", quality=quality)
            return True
        except Exception:
            return False

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {pool.submit(_download_one, item): item for item in to_download}
        for future in as_completed(futures):
            item = futures[future]
            record, url, out_file = item
            if future.result():
                record["cov"] = f"covers/{record['id']}.webp"
                success += 1
            else:
                failed += 1

    client.close()
    combined_path.write_text(json.dumps(records, ensure_ascii=False), encoding="utf-8")
    print(f"  [封面] 完成: 成功 {success}, 失败 {failed}")
    return combined_path


def save_results(df: pd.DataFrame, prefix: str = "data"):
    if df.empty:
        print("  没有数据可保存")
        return None

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    json_path = OUTPUT_DIR / f"{prefix}_{timestamp}.json"
    csv_path = OUTPUT_DIR / f"{prefix}_{timestamp}.csv"

    df.to_json(json_path, orient="records", force_ascii=False, indent=2)
    df.to_csv(csv_path, index=False, encoding="utf-8-sig")

    print(f"  已保存 {len(df)} 条: {json_path}")
    return json_path


def print_summary(df: pd.DataFrame):
    if df.empty:
        return

    print(f"\n{'='*60}")
    print(f"数据摘要 (共 {len(df)} 条视频)")
    print(f"{'='*60}")

    if "region" in df.columns:
        print(f"\n  按地区:")
        for region, count in df["region"].value_counts().items():
            print(f"    {REGIONS.get(region, region)}: {count} 条")

    if "category" in df.columns:
        print(f"\n  按分类:")
        cat_names = {"trending": "热门排行", "gaming": "游戏", "comedy": "沙雕搞笑",
                     "entertainment": "娱乐", "horror": "恐怖/灵异",
                     "cute": "萌娃/萌宠", "dance": "舞蹈/挑战"}
        for cat, count in df["category"].value_counts().items():
            print(f"    {cat_names.get(cat, cat)}: {count} 条")

    if "play_count" in df.columns:
        numeric = df[pd.to_numeric(df["play_count"], errors="coerce") > 0].copy()
        if not numeric.empty:
            numeric["play_count"] = pd.to_numeric(numeric["play_count"])
            top = numeric.nlargest(5, "play_count")
            print(f"\n  Top 5 播放量:")
            for _, row in top.iterrows():
                desc = str(row["desc"])[:45] + "..." if len(str(row["desc"])) > 45 else str(row["desc"])
                print(f"    [{row['region']}] {desc}")
                print(f"         播放: {int(row['play_count']):,}")


# ─── Topic Discovery ─────────────────────────────────────────────────────────
# 话题标签抓取依赖预设标签，漏掉新梗/新话题；这里用各国热门话题榜发现本周新话题，
# 再用关键词搜索（近 7 天、按国家）取代表视频。两个接口都可能随 TikHub 变动失效。

def api_post(endpoint: str, body: dict, use_cache: bool = True) -> dict:
    if use_cache:
        cached = _get_cached_response(endpoint, body)
        if cached is not None:
            return cached

    if not check_budget():
        raise RuntimeError("今日 API 预算已用完")

    _increment_budget()
    with httpx.Client(timeout=60) as client:
        resp = client.post(f"{BASE_URL}{endpoint}", headers=get_headers(), json=body)
        _check_payment(resp)
        resp.raise_for_status()
        data = resp.json()

    if use_cache:
        _set_cached_response(endpoint, body, data)
    return data


def fetch_trending_hashtags(country_code: str, period: int = 7, page: int = 1, limit: int = 50) -> dict:
    """TikTok 创意中心各国热门话题榜（该接口只接受 POST）"""
    return api_post("/api/v1/tiktok/ads/get_trends_hashtag_list", {
        "country_code": country_code, "time_range": period, "page": page, "limit": limit,
    })


def fetch_video_search(keyword: str, region: str, publish_time: int = 7, count: int = 10) -> dict:
    """App 端关键词搜索视频，publish_time=7 表示近 7 天发布"""
    return api_get("/api/v1/tiktok/app/v3/fetch_video_search_result", {
        "keyword": keyword, "count": count, "offset": 0, "region": region,
        "publish_time": publish_time, "sort_type": 0,
    })


def parse_search_video(aweme: dict, region: str, keyword: str) -> dict:
    """解析 App 端搜索结果：字段大体与标签接口兼容，时长为毫秒、话题在 text_extra"""
    record = parse_tag_video(aweme, region, keyword, "topic")
    dur = record.get("duration") or 0
    record["duration"] = dur // 1000 if dur > 1000 else dur
    tags = [t.get("hashtag_name", "") for t in aweme.get("text_extra") or [] if t.get("hashtag_name")]
    if tags:
        record["hashtags"] = ", ".join(tags)
    # 搜索结果带创作者注册国家，比按查询标签推断的地区更可靠
    record["creator_region"] = aweme.get("region", "")
    # url_list[0] 通常是 HEIC（PIL 无法解码），从各封面字段里优先挑 JPEG/WebP 变体
    video = aweme.get("video") or {}
    urls = [u for key in ("cover", "origin_cover", "dynamic_cover") for u in (video.get(key) or {}).get("url_list", [])]
    non_heic = [u for u in urls if ".heic" not in u.split("?")[0]]
    if non_heic:
        record["cover_url"] = non_heic[0]
    return record


def discover_trending_topics(countries: list[str], max_topics: int = 50) -> dict[str, list[dict]]:
    """拉取各国近 7 天热门话题榜，返回 {国家: [话题]}"""
    result = {}
    for country in countries:
        topics = []
        page = 1
        while len(topics) < max_topics:
            data = fetch_trending_hashtags(country, page=page, limit=min(50, max_topics))
            payload = data.get("data", {})
            items = payload.get("items") or []
            for it in items:
                topics.append({
                    "tag": it.get("hashtagName", ""),
                    "rank": it.get("rankIndex"),
                    "posts": it.get("publishCnt") or 0,
                    "views": it.get("vv") or 0,
                    "curve": [round(p.get("value") or 0) for p in it.get("popularityCurve") or []],
                })
            if not items or not (payload.get("pagination") or {}).get("hasMore"):
                break
            page += 1
        result[country] = topics[:max_topics]
        print(f"  [话题] {REGIONS.get(country, country).split()[0]}: {len(result[country])} 个热门话题")
    return result


def fetch_topic_videos(topics: list[tuple[str, str]], per_topic: int = 10) -> pd.DataFrame:
    """按 (国家, 话题) 搜索近 7 天代表视频"""
    rows = []
    for country, tag in topics:
        try:
            data = fetch_video_search(tag, country, count=per_topic)
            items = [x.get("aweme_info") for x in data.get("data", {}).get("search_item_list") or [] if x.get("aweme_info")]
            rows.extend(parse_search_video(a, country, tag) for a in items)
            print(f"  [话题] #{tag} [{country}]: {len(items)} 条")
        except PaymentRequiredError:
            raise
        except Exception as e:
            FETCH_ERRORS.append(f"话题搜索 #{tag} [{country}]: {e}")
            print(f"  [话题] #{tag} [{country}]: 错误 {e}")
    df = pd.DataFrame(rows)
    return dedupe_videos(df) if not df.empty else df


def archive_topic_videos(df: pd.DataFrame, target_date: str) -> Path:
    """话题代表视频单独存 data/<date>/topic_videos.json（结构同 combined.json，每次覆盖）"""
    path = DATA_DIR / target_date / "topic_videos.json"
    path.parent.mkdir(exist_ok=True)
    records = _compact_records(df) if not df.empty else []
    path.write_text(json.dumps(records, ensure_ascii=False), encoding="utf-8")
    print(f"  [话题] 已归档 {len(records)} 条代表视频 → {path}")
    return path


# ─── Roblox Charts ───────────────────────────────────────────────────────────
# Roblox explore-api 无官方文档、随时可能变更；沙箱直连会被断开，需走代理（ROBLOX_PROXY，缺省用 CLAUDE_WEB_PROXY）。
# 经代理访问 Roblox 时 httpx 会被服务端直接断开，requests 正常，因此这里用 requests。

ROBLOX_COUNTRIES = {"all": "全球", "ID": "印尼", "TH": "泰国", "PH": "菲律宾", "MY": "马来西亚", "SG": "新加坡"}
ROBLOX_SORTS = {"top-trending": "热门趋势", "up-and-coming": "新晋上升"}


def _roblox_client():
    import requests
    session = requests.Session()
    proxy = os.getenv("ROBLOX_PROXY") or os.getenv("CLAUDE_WEB_PROXY")
    if proxy:
        session.proxies = {"http": proxy, "https": proxy}
    return session


def _roblox_get(client, url: str, params: dict) -> dict:
    last_err = None
    for attempt in range(3):
        try:
            resp = client.get(url, params=params, timeout=30)
            resp.raise_for_status()
            return resp.json()
        except Exception as e:
            last_err = e
            time.sleep(2 * (attempt + 1))
    raise last_err


def fetch_roblox_charts() -> dict:
    """抓取各国 Roblox 榜单（排除推广位），并补充游戏详情与图标地址"""
    import uuid

    charts = {}
    games = {}
    with _roblox_client() as client:
        for sort_id, sort_name in ROBLOX_SORTS.items():
            charts[sort_id] = {}
            for country, country_name in ROBLOX_COUNTRIES.items():
                data = _roblox_get(client, "https://apis.roblox.com/explore-api/v1/get-sort-content", {
                    "sessionId": str(uuid.uuid4()), "sortId": sort_id, "device": "computer", "country": country,
                })
                ranked = []
                for g in data.get("games", []):
                    uid = str(g.get("universeId") or "")
                    if not uid or g.get("isSponsored") or uid in ranked:
                        continue
                    ranked.append(uid)
                    games.setdefault(uid, {}).update({
                        "name": g.get("name", ""),
                        "players": g.get("playerCount") or 0,
                        "up": g.get("totalUpVotes") or 0,
                        "down": g.get("totalDownVotes") or 0,
                        "age": g.get("ageRecommendationDisplayName") or "",
                    })
                charts[sort_id][country] = ranked
                print(f"  [Roblox] {sort_name} / {country_name}: {len(ranked)} 款")

        uids = list(games)
        # 详情/缩略图接口偶发 4xx/5xx：单个批次失败只跳过该批，不得拖垮整轮榜单抓取
        # 详情接口连续请求易触发 429（重试也常扛不过限流窗口），批间加固定延时
        for i in range(0, len(uids), 50):
            batch = uids[i:i + 50]
            time.sleep(3)
            try:
                data = _roblox_get(client, "https://games.roblox.com/v1/games", {"universeIds": ",".join(batch)})
            except Exception as e:
                print(f"  [Roblox] 游戏详情批次失败（跳过 {len(batch)} 款）: {e}")
                continue
            for d in data.get("data", []):
                g = games.get(str(d.get("id")))
                if g is None:
                    continue
                g.update({
                    "desc": (d.get("description") or "")[:600],
                    "genre": d.get("genre_l1") or d.get("genre") or "",
                    "genre2": d.get("genre_l2") or "",
                    "visits": d.get("visits") or 0,
                    "created": (d.get("created") or "")[:10],
                    "updated": (d.get("updated") or "")[:10],
                    "url": f"https://www.roblox.com/games/{d.get('rootPlaceId')}",
                })
        for i in range(0, len(uids), 100):
            batch = uids[i:i + 100]
            try:
                data = _roblox_get(client, "https://thumbnails.roblox.com/v1/games/icons", {
                    "universeIds": ",".join(batch), "size": "150x150", "format": "Png", "isCircular": "false",
                })
            except Exception as e:
                print(f"  [Roblox] 图标地址批次失败（跳过 {len(batch)} 款）: {e}")
                continue
            for d in data.get("data", []):
                g = games.get(str(d.get("targetId")))
                if g is not None and d.get("state") == "Completed":
                    g["icon_url"] = d.get("imageUrl", "")

    print(f"  [Roblox] 共 {len(games)} 款游戏")
    return {"countries": ROBLOX_COUNTRIES, "sorts": ROBLOX_SORTS, "charts": charts, "games": games}


def download_roblox_icons(roblox: dict, out_dir: Path, size: int = 96, max_workers: int = 10) -> int:
    """下载 Roblox 图标为本地 WebP，成功后写入 games[uid]['icon'] 相对路径"""
    from concurrent.futures import ThreadPoolExecutor
    from io import BytesIO
    from PIL import Image

    icon_dir = out_dir / "roblox"
    icon_dir.mkdir(parents=True, exist_ok=True)
    # 图标在 rbxcdn 上，与 TikTok 封面一样走 COVER_PROXY（网页代理访问 rbxcdn 会被重置）
    proxy = os.getenv("COVER_PROXY", os.getenv("HTTPS_PROXY", ""))
    client = httpx.Client(timeout=15, follow_redirects=True, proxy=proxy or None)

    def _one(item):
        uid, g = item
        out_file = icon_dir / f"{uid}.webp"
        if not out_file.exists():
            try:
                resp = client.get(g["icon_url"])
                resp.raise_for_status()
                Image.open(BytesIO(resp.content)).convert("RGB").resize((size, size), Image.LANCZOS).save(out_file, "WEBP", quality=80)
            except Exception:
                return False
        g["icon"] = f"roblox/{uid}.webp"
        return True

    items = [(uid, g) for uid, g in roblox["games"].items() if g.get("icon_url")]
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        ok = sum(pool.map(_one, items))
    client.close()
    print(f"  [Roblox] 图标: 成功 {ok}, 失败 {len(items) - ok}")
    return ok


# ─── Main ────────────────────────────────────────────────────────────────────

def main():
    if not API_TOKEN or API_TOKEN == "your_token_here":
        print("错误: 请先在 .env 文件中设置 TIKHUB_API_TOKEN")
        return

    print("=" * 60)
    print("TikTok SEA 每日热点抓取 v2")
    print(f"目标: {', '.join(REGIONS.values())}")
    print(f"时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"今日预算: {get_today_remaining()}/{DAILY_BUDGET} 剩余")
    print("=" * 60)

    if get_today_remaining() < 10:
        print("\n[!] 今日预算不足 10 次，建议明天再运行")
        return

    # Part 1: 热门趋势排行（跳过——TikHub get_popular_trends 返回 50004）
    df_trends = pd.DataFrame()

    # Part 2: 分类标签
    df_cats = scrape_categories(videos_per_tag=30)
    if not df_cats.empty:
        save_results(df_cats, prefix="part2_categories")

    # 合并
    frames = [df for df in [df_trends, df_cats] if not df.empty]
    if frames:
        df_all = pd.concat(frames, ignore_index=True)
        df_all = dedupe_videos(df_all)
        save_results(df_all, prefix="daily_combined")
        print_summary(df_all)

        # 归档到 data/<date>/combined.json
        combined_path = archive_to_data(df_all)

        # 自动翻译
        print("\n[翻译] 开始对新数据生成中文说明...")
        try:
            from translate_data import translate_file
            translate_file(combined_path)
        except Exception as e:
            print(f"  [!] 翻译失败（不影响数据）: {e}")

    print(f"\n今日已用: {get_today_usage()}/{DAILY_BUDGET} 次请求")


if __name__ == "__main__":
    main()
