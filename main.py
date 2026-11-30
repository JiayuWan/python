import os
import sys
import time
import threading
import random  # noqa: F401  已不再按条随机睡眠，限速由 throttle 统一负责
import requests

from datetime import date
from date_utils import in_period, parse_day
from concurrent.futures import ThreadPoolExecutor, as_completed

from config import MIN_INTERVAL, REQUESTS_PER_SEC, WORKERS
from detail_spider import get_announcement_detail
from keyword_filter import filter_announcement
# 单位名单筛选：名单和匹配规则都在 unit_filter.py 里
from unit_filter import UNIT_MODE, UNITS, match_unit
from excel_export import export_to_excel
from url_source import read_urls
from list_spider import get_announcement_list
from sources import FAILED_MODULES, get_detail, get_source

# Windows 控制台默认 GBK，遇到 GBK 编不了的符号（比如 ✕）会直接抛 UnicodeEncodeError，
# 一行日志就能把整个采集带崩。这里兜一下：编不了就用 ? 代替，不让日志杀死任务。
try:
    sys.stdout.reconfigure(errors="replace")
except Exception:
    pass

# ---------------- 手动停止 ----------------
# 看板上点「停止采集」时，api.py 会建这个标记文件，这里每处理一条前看一眼：
# 有标记就跳过剩下的条目，直接走导出——已经采到的结果不会白采。
STOP_FILE = os.environ.get("CRAWL_STOP_FILE", "")


def stop_requested():
    """用户是否点了停止。"""
    return bool(STOP_FILE) and os.path.exists(STOP_FILE)


# ---------------- 采集时间范围 ----------------
# 只采集「发布时间」落在 --date-from ~ --date-to 之间的公告。
# 列表页上有日期的一律先跳掉，省下一次详情请求；列表页没日期的，等详情页解析出来再判。

def in_range(publish_date):
    """这条公告的发布时间是否在选定区间内；没有日期的先放行，交给详情页再判。"""
    return in_period(publish_date, DATE_FROM, DATE_TO)


def take_opt(argv, name):
    """从参数里取 --name 的值并删掉它，支持 --name 值 和 --name=值 两种写法。"""
    for index, arg in enumerate(argv):
        if arg == name:
            value = argv[index + 1] if index + 1 < len(argv) else ""
            del argv[index:index + 2]
            return value.strip()
        if arg.startswith(name + "="):
            value = arg.split("=", 1)[1]
            del argv[index]
            return value.strip()
    return ""


DATE_FROM = None
DATE_TO = None

# ---------------- 性能参数 ----------------
# 线程数、限速、超时、重试都在 config.py 里，想调去那边改，这里不再写死

_rate_lock = threading.Lock()
_rate_next = [0.0]


def throttle():
    """
    全局节流：所有线程一起算，保证整体不超过 REQUESTS_PER_SEC。
    原来是在每条公告后面 sleep 0.3~0.8 秒（还占着线程），换成按请求排队，
    线程不再被固定睡眠占住，吞吐能上去，对站点的压力也依旧平滑。
    """
    with _rate_lock:
        now = time.monotonic()
        wait = _rate_next[0] - now
        if wait > 0:
            time.sleep(wait)
            now = _rate_next[0]
        _rate_next[0] = max(now, _rate_next[0]) + MIN_INTERVAL


_local = threading.local()
_all_sessions = []
_all_sessions_lock = threading.Lock()


def get_session():
    """
    每个线程复用一个 Session：原来每条公告都新建连接，
    TLS 握手 + 建连一次要 300 多毫秒，复用之后一条降到 170 毫秒左右。
    """
    session = getattr(_local, "session", None)
    if session is None:
        session = requests.Session()
        _local.session = session
        with _all_sessions_lock:
            _all_sessions.append(session)
    return session


def close_all_sessions():
    with _all_sessions_lock:
        for session in _all_sessions:
            try:
                session.close()
            except Exception:
                pass
        _all_sessions.clear()


def load_announcements(path, max_pages=None, date_from=None, date_to=None):
    """
    把 Excel 里的网址变成公告列表（带标题和日期）。

    表里可能有两种东西：
    - 列表页链接 → 交给 list_spider 展开，连标题、日期一起带回来；
    - 详情页链接 → 直接收下，标题日期留给详情页补。

    哪一种是靠页面结构自动判断的，不认域名，换站也能用。
    """
    urls = read_urls(path)
    print(f"从 Excel 读取到 {len(urls)} 个网址：{path}")

    if not urls:
        return []

    session = requests.Session()
    try:
        # 网址分两路走：
        # 已接入的站点（sources/ 里有专用采集器）交给专用采集器，
        # 其余还走原来的「list_spider 展开 + detail_spider 解析」。
        # 专用采集器只管它那个站的怪毛病，通用那条路一个字没改。
        announcements = []
        plain_urls = []

        for url in urls:
            if stop_requested():
                print("  已收到停止请求，剩下的网址不再展开")
                break
            module = get_source(url)
            if module is None:
                plain_urls.append(url)
                continue

            print(f"站点专用采集器：{module.__name__} → {url}")
            items = module.fetch_list(url, max_pages=max_pages, session=session,
                                      date_from=date_from, date_to=date_to)
            announcements.extend(items)
            print(f"  这个站拿到 {len(items)} 条")

        if plain_urls:
            print("其余网址按通用方式判断列表页/详情页……")
            announcements.extend(
                get_announcement_list(plain_urls, max_pages=max_pages, session=session,
                                      date_from=date_from, date_to=date_to)
            )
    finally:
        session.close()

    print(f"展开后得到 {len(announcements)} 条公告")
    return announcements


def main():

    # 1. 只从 Excel 读网址：不再默认去翻写死的列表页。
    #    表里放详情页链接可以直接抓；放列表页链接会交给 list_spider 展开成公告列表。
    #    列表页一直翻到没有下一页为止，不设页数上限。
    #    用法：python main.py 网址表.xlsx
    global DATE_FROM, DATE_TO

    argv = sys.argv[1:]
    date_from_text = take_opt(argv, "--date-from")
    date_to_text = take_opt(argv, "--date-to")

    if not argv:
        print("用法：python main.py 网址表.xlsx [页数] [--date-from YYYY-MM-DD] [--date-to YYYY-MM-DD]")
        print("（表里放一列链接就行，表头写「链接」「网址」「url」都可以）")
        print("（--date-from/--date-to 限制只采集这段时间内发布的公告，可以只给一边）")
        sys.exit(1)

    excel_path = argv[0]

    # 默认不限制页数；真需要临时限制，命令行第二个参数写页数即可
    max_pages = None
    if len(argv) >= 2:
        try:
            max_pages = max(1, int(argv[1]))
        except ValueError:
            print(f"第二个参数要是页数（正整数），收到的是：{argv[1]}")
            sys.exit(1)

    # 时间范围：格式先校验，错了直接退出，别带着脏参数跑一整轮采集
    DATE_FROM = parse_day(date_from_text) if date_from_text else None
    DATE_TO = parse_day(date_to_text) if date_to_text else None
    if date_from_text and not DATE_FROM:
        print(f"起始日期格式不对：{date_from_text}（应为 YYYY-MM-DD）")
        sys.exit(1)
    if date_to_text and not DATE_TO:
        print(f"截止日期格式不对：{date_to_text}（应为 YYYY-MM-DD）")
        sys.exit(1)
    if DATE_FROM and DATE_TO and DATE_FROM > DATE_TO:
        print("起始日期不能晚于截止日期")
        sys.exit(1)

    scope_text = f"{DATE_FROM or '不限'} ~ {DATE_TO or '不限'}" if (DATE_FROM or DATE_TO) else "不限"
    print(f"采集发布时间范围：{scope_text}")

    if FAILED_MODULES:
        print("⚠ 以下采集器文件未加载成功：" + "、".join(FAILED_MODULES.keys()))
        print("  这些站点会退回通用爬虫，容易出现「没有找到公告正文」；"
              "请用完整包把 sources 目录整体覆盖一遍后重启。")

    # 把时间范围一起传下去：列表页翻到整页都过期时就直接停，不再翻到九月份
    # 先单独读一遍网址，把「表里没网址」和「有网址但采集 0 条」分开提示，
    # 免得站点连不上时被误判成表格列内容有问题
    preview_urls = read_urls(excel_path)
    if not preview_urls:
        print("表里没读到可用网址，检查一下列内容（表头写「链接」「网址」「url」都可以）")
        sys.exit(1)

    announcement_list = load_announcements(
        excel_path, max_pages=max_pages, date_from=DATE_FROM, date_to=DATE_TO
    )

    if not announcement_list:
        print("本次采集未拿到公告：常见原因是站点连不上（看上面的连接超时/报错）、"
              "所选时间范围内没有新公告，或站点页面结构有变化。")
        sys.exit(1)

    # 列表页上已经带发布日期的，先按时间范围掐掉：范围外的公告没必要再抓详情
    if DATE_FROM or DATE_TO:
        raw_total = len(announcement_list)
        announcement_list = [x for x in announcement_list if in_range(x.get("publish_date"))]
        skipped = raw_total - len(announcement_list)
        no_date = sum(1 for x in announcement_list if parse_day(x.get("publish_date")) is None)
        print(f"按发布时间过滤：跳过 {skipped} 条范围外的公告，剩 {len(announcement_list)} 条")
        if no_date:
            print(f"  其中 {no_date} 条列表页上没有日期，会等详情页解析出来再判断")
        # 只填了截止日期时语义就是「该日及以前全部」，不设起始日期本来就不该有跳过；
        # 只有这种情况才需要提示，否则区间设对了也弹这句，反而让人以为筛选没生效
        if skipped == 0 and DATE_TO and not DATE_FROM:
            print("  提示：只填截止日期等于「该日及以前全部」，要和起始日期一起填才是区间")
        if not announcement_list:
            print("选定时间段内没有公告，本次不采集。可以放宽时间范围再试。")
            sys.exit(1)

    test_list = announcement_list  # 原代码这里是 [:-1]，会稳定丢掉最后一条公告，已修正
    total = len(test_list)

    # 2. 保存命中的公告（线程安全）
    matched_list = []
    lock = threading.Lock()
    done = [0]
    stats = {"keyword": 0, "unit": 0}   # 关键词命中 / 单位命中，用来在结尾报数

    def process_item(item, index):
        """
        在子线程里跑：取详情 → 做筛选。
        每个线程自己建 Session，不跨线程共享。
        """
        # 点了「停止采集」：这条起全部跳过（每条都看一眼，几秒内就能收尾）
        if stop_requested():
            return

        s = get_session()

        try:
            throttle()
            # 专用采集器抓来的公告，详情也归它自己取；
            # 其余的仍由 detail_spider 解，通用逻辑不受影响
            if item.get("_source"):
                detail = get_detail(item, session=s)
            else:
                detail = get_announcement_detail(item["detail_url"], session=s)

            if not detail:
                print(f"  [{index}/{total}] x {(item.get('title') or item.get('detail_url', ''))[:50]} → 详情页无内容")
                return

            # 列表页本来就带着标题和日期，详情页没解析出来就用它们兜底，
            # 免得明明是公告，却因为详情页结构认不出来被丢掉标题
            if not detail.get("title"):
                detail["title"] = item.get("title", "")
            if not detail.get("publish_date"):
                detail["publish_date"] = item.get("publish_date", "")

            # 列表页没日期、靠详情页才拿到日期的，在这里再判一次，范围外的不写入结果
            if not in_range(detail.get("publish_date")):
                print(f"  [{index}/{total}] - {(detail.get('title') or '')[:50]} → 发布时间不在范围内，跳过")
                return

            title = detail.get("title", "")
            content = detail.get("content", "")
            result = filter_announcement(title, content)

            # 单位名单筛选：名单写死在 unit_filter.py 里，比的是「采购人/招标人」
            # 采购人没解析出来的，退回标题里找（有些站点的标题就带单位全称）
            # 单位名单：只比两个字段 —— 采购人/招标人、公告标题
            # （采购人经常是空的，所以标题也一起看；正文不参与判断）
            purchaser_text = (detail.get("purchaser") or "").strip()
            unit_ok = bool(match_unit(purchaser_text) or match_unit(title))

            keyword_ok = result["matched"]
            if UNIT_MODE == "only":
                keep = unit_ok          # 结果里只要名单内的单位，关键词不参与判断
            elif UNIT_MODE == "off":
                keep = keyword_ok
            elif UNIT_MODE == "or":
                keep = keyword_ok or unit_ok
            else:
                keep = keyword_ok and unit_ok

            if keep:
                detail["title_matched_keywords"] = result["title_matched_keywords"]
                detail["content_matched_keywords"] = result["content_matched_keywords"]

                with lock:
                    matched_list.append(detail)
                    if keyword_ok:
                        stats["keyword"] += 1
                    if unit_ok:
                        stats["unit"] += 1

                print(f"  [{index}/{total}] ■ {title[:50]}")
                for kw in result["matched_keywords"][:6]:
                    print(f"        {kw}")
            elif UNIT_MODE in ("only", "and"):
                # 采购人和标题里都没有名单内的单位，这条不进结果
                print(f"  [{index}/{total}] □ {title[:50]} → 标题和采购人都不在名单（{purchaser_text[:26] or '采购人为空'}）")
            else:
                print(f"  [{index}/{total}] □ {title[:50]}")

            # 限速交给全局 throttle，这里不再固定睡眠占用线程

        except Exception as e:
            print(f"  [{index}/{total}] x {(item.get('title') or item.get('detail_url', ''))[:40]} → {e}")
        finally:
            with lock:
                done[0] += 1

    # 3. 线程池并发取详情
    print(f"\n按「{total} 条 × {WORKERS} 线程」并发处理（全局限速 {REQUESTS_PER_SEC} 条/秒）……\n")

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = [
            pool.submit(process_item, item, idx)
            for idx, item in enumerate(test_list, start=1)
        ]

        for future in as_completed(futures):
            if stop_requested():
                # 还没开跑的线程任务就别跑了，已经在跑的会自己看到标记后收尾
                for pending in futures:
                    pending.cancel()
            try:
                future.result()
            except Exception as exc:
                # 单条线程出问题（含打印编码失败）只跳这一条，别让整轮采集中断
                print(f"  线程异常：{exc}")

    close_all_sessions()   # 把各线程复用的连接收掉

    # 4. 输出结果
    if stop_requested():
        print(f"已按「停止采集」中断：剩余 {total - done[0]} 条跳过，已采到的照常导出")

    print(f"\n========== 关键词筛选完成 ==========")
    if DATE_FROM or DATE_TO:
        print(f"发布时间范围：{DATE_FROM or '不限'} ~ {DATE_TO or '不限'}")
    print(f"本次处理公告数：{total}（完成 {done[0]} 条）")
    if UNIT_MODE != "off":
        label = {"only": "结果只保留名单内单位", "and": "名单内单位且关键词命中",
                 "or": "名单内单位或关键词命中"}.get(UNIT_MODE, UNIT_MODE)
        print(f"单位名单：{len(UNITS)} 个（{label}）")
        print(f"其中关键词同时命中的 {stats['keyword']} 条")
    print(f"命中公告数：{len(matched_list)}")

    for index, item in enumerate(matched_list, start=1):
        print(f"\n========== 命中公告 {index} ==========")
        print("标题：", item.get("title", ""))
        print("项目名称：", item.get("project_name", ""))
        print("采购人：", item.get("purchaser", ""))
        print("采购方式：", item.get("procurement_method", ""))
        print("预算：", item.get("budget", ""))
        print("详情链接：", item.get("detail_url", ""))

    # 5. 导出 Excel
    export_to_excel(matched_list)


if __name__ == "__main__":
    main()
