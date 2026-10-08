# -*- coding: utf-8 -*-
"""
抓取币安带单列表 → 过滤 → 抓取仓位历史 → 分析每单 → 导出 xlsx
过滤条件：非私有 + 带单时长≥60天 + 收益率>100%
仓位分析：平均持仓时长、平均每单收益率、平均每单盈亏(100元)、每单金额占账户比例
"""
import os
import io
import json
import time
import requests
import pandas as pd
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed
from PIL import Image, ImageDraw
from openpyxl.drawing.image import Image as XLImage
from openpyxl.utils import get_column_letter
from openpyxl.styles import Alignment, Font, PatternFill

# ============ 配置 ============
LIST_API = "https://www.binance.com/bapi/futures/v1/friendly/future/copy-trade/home-page/query-list"
POSITION_API = "https://www.binance.com/bapi/futures/v1/friendly/future/copy-trade/lead-portfolio/position-history"
ORDER_API = "https://www.binance.com/bapi/futures/v1/friendly/future/copy-trade/lead-portfolio/order-history"
OUTPUT_DIR = os.path.dirname(os.path.abspath(__file__))
PAGE_SIZE = 20
POS_PAGE_SIZE = 200
ORDER_PAGE_SIZE = 500
MAX_WORKERS = 50
TIME_RANGE = "365D"

SPARK_W = 300
SPARK_H = 100
SPARK_COL_WIDTH = 43
SPARK_ROW_HEIGHT = 75

# 全量手动筛选表有一万多行，使用用户指定的紧凑曲线尺寸。
FULL_SPARK_W = 200
FULL_SPARK_H = 80
FULL_SPARK_COL_WIDTH = 29
FULL_SPARK_ROW_HEIGHT = 60

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36",
    "Content-Type": "application/json",
    "Accept": "application/json",
    "lang": "zh-CN",
    "Origin": "https://www.binance.com",
    "Referer": "https://www.binance.com/zh-CN/copy-trading",
}

PORTFOLIO_TYPE_MAP = {"PUBLIC": "公开", "PRIVATE": "私有", "SIGNAL": "信号"}
LEAD_URL_TPL = "https://www.binance.com/zh-CN/copy-trading/lead-details/{leadPortfolioId}?timeRange=365D"

# 字段顺序（用户指定）
COLUMN_ORDER = [
    "来源", "主页", "昵称", "当前跟随", "最大跟随", "收益率%", "盈亏额",
    "资产管理规模", "最大回撤%", "胜率%", "跟随者盈亏", "夏普比率",
    "API标签", "TradFi标签", "徽章", "徽章修改时间", "徽章跟随人数",
    "开始时间", "带单时长(天)", "AI摘要", "涨跌幅曲线",
    "平均持仓时长", "平均每单收益率", "平均每单盈亏(100元)", "每单金额占账户比例",
]

# 全量带单列表字段。保留列表接口中的所有标量字段、嵌入式 365 天曲线及可筛选摘要。
ALL_COLUMN_ORDER = [
    "组合ID", "组合类型", "组合类型代码", "主页", "昵称", "头像URL",
    "当前跟随", "最大跟随", "收益率%", "盈亏额", "资产管理规模",
    "最大回撤%", "胜率%", "跟随者盈亏", "夏普比率",
    "API标签", "TradFi标签", "徽章", "徽章修改时间", "徽章跟随人数",
    "开始时间", "带单时长(天)", "AI摘要", "涨跌幅曲线",
    "365D曲线类型", "365D曲线点数", "365D曲线起点值", "365D曲线最新值",
    "365D曲线最低值", "365D曲线最高值",
]

# 原始字段 → 中文
FIELD_MAP = {
    "leadPortfolioId": "主页",
    "nickname": "昵称",
    "currentCopyCount": "当前跟随",
    "maxCopyCount": "最大跟随",
    "roi": "收益率%",
    "pnl": "盈亏额",
    "aum": "资产管理规模",
    "mdd": "最大回撤%",
    "winRate": "胜率%",
    "copierPnl": "跟随者盈亏",
    "sharpRatio": "夏普比率",
    "apiKeyTag": "API标签",
    "tradFiTag": "TradFi标签",
    "badgeName": "徽章",
    "badgeModifyTime": "徽章修改时间",
    "badgeCopierCount": "徽章跟随人数",
    "startTime": "开始时间",
    "aiSummary": "AI摘要",
}


def log(msg):
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


# ============ 抓取带单列表 ============
def fetch_list_page(portfolio_type, page_number):
    payload = {
        "pageNumber": page_number, "pageSize": PAGE_SIZE, "timeRange": TIME_RANGE,
        "dataType": "PNL", "favoriteOnly": False, "hideFull": False,
        "nickname": "", "order": "DESC", "userAsset": 0,
        "portfolioType": portfolio_type, "useAiRecommended": False,
    }
    for attempt in range(3):
        try:
            resp = requests.post(LIST_API, json=payload, headers=HEADERS, timeout=30)
            data = resp.json()
            if data.get("code") == "000000":
                return data.get("data") or {}
        except Exception as e:
            if attempt == 2:
                log(f"  {portfolio_type} p{page_number} failed: {e}")
            time.sleep(3)
    return None


def deduplicate_portfolios(items):
    """按组合 ID 去重，避免实时榜单分页时因排名变化产生重复账号。"""
    seen_ids = set()
    unique_items = []
    duplicate_count = 0
    for item in items:
        portfolio_id = item.get("leadPortfolioId")
        if portfolio_id and portfolio_id in seen_ids:
            duplicate_count += 1
            continue
        if portfolio_id:
            seen_ids.add(portfolio_id)
        unique_items.append(item)
    return unique_items, duplicate_count


def scrape_list(portfolio_type, name):
    log(f"=== 抓取 {name} ({portfolio_type}) ===")
    first = fetch_list_page(portfolio_type, 1)
    if not first:
        return []
    total = first.get("total", 0)
    pages = (total + PAGE_SIZE - 1) // PAGE_SIZE
    log(f"  total={total}, pages={pages}")
    all_items = list(first.get("list") or [])
    if pages > 1:
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
            futures = {ex.submit(fetch_list_page, portfolio_type, p): p for p in range(2, pages + 1)}
            done = 0
            for fut in as_completed(futures):
                data = fut.result()
                done += 1
                if data and data.get("list"):
                    all_items.extend(data["list"])
                if done % 50 == 0 or done == pages - 1:
                    log(f"  进度 {done}/{pages - 1}，累计 {len(all_items)}")
    unique_items, duplicate_count = deduplicate_portfolios(all_items)
    if duplicate_count:
        log(f"  分页期间发现 {duplicate_count} 条重复组合，已按组合ID去重")
    if total and len(unique_items) != total:
        log(f"  注意：接口初始 total={total}，实际唯一组合={len(unique_items)}；实时榜单在分页期间可能发生变化")
    log(f"=== {name} 完成，原始 {len(all_items)} 条，唯一组合 {len(unique_items)} 条 ===")
    return unique_items


# ============ 过滤 ============
def calc_days(start_time_ms):
    if not start_time_ms or start_time_ms <= 0:
        return 0
    return (datetime.now().timestamp() * 1000 - start_time_ms) / 86400000


def format_time(timestamp_ms):
    """接口毫秒时间戳转本地可读时间。"""
    if not timestamp_ms:
        return None
    try:
        return datetime.fromtimestamp(timestamp_ms / 1000).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OSError):
        return None


def lead_url(portfolio_id):
    return LEAD_URL_TPL.format(leadPortfolioId=portfolio_id) if portfolio_id else None


def filter_items(items):
    """过滤：非私有 + 带单时长≥60天 + 收益率>100% + 最大回撤≤15%"""
    result = []
    for it in items:
        pt = it.get("portfolioType", "")
        if pt == "PRIVATE":
            continue
        roi = float(it.get("roi", 0) or 0)
        if roi <= 100:
            continue
        mdd = float(it.get("mdd", 0) or 0)
        if mdd > 15:
            continue
        days = calc_days(it.get("startTime", 0))
        if days < 60:
            continue
        it["_带单时长"] = int(days)
        it["_来源"] = "信号" if pt == "SIGNAL" else "带单列表"
        result.append(it)
    return result


# ============ 抓取仓位历史 ============
def fetch_position_page(portfolio_id, page_number):
    payload = {"pageNumber": page_number, "pageSize": POS_PAGE_SIZE, "portfolioId": portfolio_id, "sort": "OPENING"}
    for attempt in range(3):
        try:
            resp = requests.post(POSITION_API, json=payload, headers=HEADERS, timeout=30)
            data = resp.json()
            if data.get("code") == "000000":
                return data.get("data") or {}
        except Exception as e:
            if attempt == 2:
                log(f"  仓位 {portfolio_id} p{page_number} failed: {e}")
            time.sleep(3)
    return None


def fetch_all_positions(portfolio_id):
    """抓取所有仓位历史（翻页）"""
    first = fetch_position_page(portfolio_id, 1)
    if not first:
        return []
    total = first.get("total", 0)
    all_pos = list(first.get("list") or [])
    pages = (total + POS_PAGE_SIZE - 1) // POS_PAGE_SIZE
    for p in range(2, pages + 1):
        data = fetch_position_page(portfolio_id, p)
        if data and data.get("list"):
            all_pos.extend(data["list"])
        else:
            break
    return all_pos


# ============ 仓位分析 ============
def format_duration(ms):
    """毫秒转可读时长"""
    if ms <= 0:
        return "0秒"
    seconds = ms / 1000
    if seconds < 60:
        return f"{seconds:.0f}秒"
    minutes = seconds / 60
    if minutes < 60:
        return f"{minutes:.1f}分钟"
    hours = minutes / 60
    if hours < 24:
        return f"{hours:.1f}小时"
    days = hours / 24
    return f"{days:.1f}天"


def analyze_positions(positions, aum):
    """分析仓位历史，返回统计指标"""
    if not positions:
        return {"平均持仓时长": "无数据", "平均每单收益率": "无数据", "平均每单盈亏(100元)": None, "每单金额占账户比例": "无数据"}

    total_duration = 0
    total_roi = 0.0
    total_pnl_100 = 0.0
    total_ratio = 0.0
    count = 0

    for pos in positions:
        if pos.get("status") != "All Closed":
            continue
        try:
            avg_cost = float(pos.get("avgCost", 0) or 0)
            avg_close = float(pos.get("avgClosePrice", 0) or 0)
            leverage = float(pos.get("leverage", 1) or 1)
            side = pos.get("side", "")
            opened = pos.get("opened", 0)
            closed = pos.get("closed", 0)
            max_interest = float(pos.get("maxOpenInterest", 0) or 0)

            if avg_cost <= 0 or avg_close <= 0:
                continue

            # 收益率（含杠杆，注意方向）
            if side == "Short":
                roi = (avg_cost - avg_close) / avg_cost * leverage
            else:
                roi = (avg_close - avg_cost) / avg_cost * leverage

            # 盈亏（100元本金）
            pnl_100 = 100 * roi

            # 持仓时长
            duration = (closed - opened) if closed and opened else 0

            # 保证金占账户比例
            margin = avg_cost * max_interest / leverage if leverage > 0 else 0
            ratio = margin / aum if aum > 0 else 0

            total_duration += duration
            total_roi += roi
            total_pnl_100 += pnl_100
            total_ratio += ratio
            count += 1
        except (ValueError, TypeError):
            continue

    if count == 0:
        return {"平均持仓时长": "无已平仓", "平均每单收益率": "无已平仓", "平均每单盈亏(100元)": None, "每单金额占账户比例": "无已平仓"}

    return {
        "平均持仓时长": format_duration(total_duration / count),
        "平均每单收益率": f"{total_roi / count * 100:.2f}%",
        "平均每单盈亏(100元)": round(total_pnl_100 / count, 2),
        "每单金额占账户比例": f"{total_ratio / count * 100:.2f}%",
    }


def fetch_and_analyze(item):
    """抓取单个带单者的仓位并分析 + 操作记录判断网格/马丁"""
    pid = item.get("leadPortfolioId", "")
    aum = float(item.get("aum", 0) or 0)
    positions = fetch_all_positions(pid)
    stats = analyze_positions(positions, aum)
    orders = fetch_order_history(pid)
    is_gm, gm_reason = is_grid_martin(orders)
    # 解析平均每单收益率数值
    roi_str = stats.get("平均每单收益率", "0%")
    try:
        avg_roi = float(roi_str.replace("%", "").replace("无数据", "0").replace("无已平仓", "0"))
    except (ValueError, TypeError):
        avg_roi = 0
    return stats, len(positions), is_gm, gm_reason, avg_roi


# ============ 操作记录抓取 + 网格/马丁判断 ============
def fetch_order_history(portfolio_id):
    """抓取操作记录（过去30天，pageSize=500一次获取）"""
    end_time = int(time.time() * 1000)
    start_time = end_time - 30 * 86400000
    payload = {
        "portfolioId": portfolio_id,
        "startTime": start_time,
        "endTime": end_time,
        "pageSize": ORDER_PAGE_SIZE,
    }
    for attempt in range(3):
        try:
            resp = requests.post(ORDER_API, json=payload, headers=HEADERS, timeout=30)
            data = resp.json()
            if data.get("code") == "000000":
                d = data.get("data") or {}
                return d.get("list") or []
        except Exception as e:
            if attempt == 2:
                log(f"  操作记录 {portfolio_id} failed: {e}")
            time.sleep(3)
    return []


def is_grid_martin(orders):
    """判断是否为网格/马丁策略
    核心逻辑：同一币种+同一方向，在未平仓状态下又开仓（1分钟内除外）= 加仓
    用 totalPnl 区分开仓(==0)和平仓(!=0)
    加仓次数≥5 → 网格/马丁
    """
    if not orders:
        return False, ""

    from collections import defaultdict
    symbol_orders = defaultdict(list)
    for o in orders:
        symbol_orders[o.get("symbol", "")].append(o)

    for sym, ords in symbol_orders.items():
        ords.sort(key=lambda o: o.get("orderTime", 0))

        pos_open_long = False
        pos_open_short = False
        last_open_long_time = 0
        last_open_short_time = 0
        add_count_long = 0
        add_count_short = 0

        for o in ords:
            side = o.get("side", "")
            pside = o.get("positionSide", "")
            otime = o.get("orderTime", 0)
            pnl = float(o.get("totalPnl", 0) or 0)

            # 用 totalPnl 区分开仓(0)和平仓(非0)
            # 开多: BUY + (LONG/BOTH) + pnl==0
            # 开空: SELL + (SHORT/BOTH) + pnl==0
            # 平多: SELL + (LONG/BOTH) + pnl!=0
            # 平空: BUY + (SHORT/BOTH) + pnl!=0
            is_open_long = (side == "BUY" and pside in ("LONG", "BOTH") and pnl == 0)
            is_open_short = (side == "SELL" and pside in ("SHORT", "BOTH") and pnl == 0)
            is_close_long = (side == "SELL" and pside in ("LONG", "BOTH") and pnl != 0)
            is_close_short = (side == "BUY" and pside in ("SHORT", "BOTH") and pnl != 0)

            if is_open_long:
                if pos_open_long:
                    if otime - last_open_long_time > 60000:
                        add_count_long += 1
                        last_open_long_time = otime
                    # 1分钟内视为同一订单拆分，不计数不更新时间
                else:
                    pos_open_long = True
                    last_open_long_time = otime

            if is_open_short:
                if pos_open_short:
                    if otime - last_open_short_time > 60000:
                        add_count_short += 1
                        last_open_short_time = otime
                    # 1分钟内视为同一订单拆分，不计数不更新时间
                else:
                    pos_open_short = True
                    last_open_short_time = otime

            if is_close_long:
                pos_open_long = False
            if is_close_short:
                pos_open_short = False

        total_add = add_count_long + add_count_short
        if total_add >= 5:
            parts = []
            if add_count_long > 0:
                parts.append(f"多{add_count_long}次")
            if add_count_short > 0:
                parts.append(f"空{add_count_short}次")
            return True, f"{sym} 加仓{'+'.join(parts)}"

    return False, ""


# ============ 涨跌幅曲线 ============
def make_sparkline(chart_items, width=SPARK_W, height=SPARK_H):
    pts = [p for p in (chart_items or []) if isinstance(p, dict)]
    pts.sort(key=lambda p: p.get("dateTime", 0))
    values = [float(p.get("value", 0) or 0) for p in pts]

    img = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(img)

    if not values:
        draw.text((10, height // 2 - 8), "无数据", fill="gray")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()

    mn, mx = min(values), max(values)
    rng = (mx - mn) if mx != mn else 1.0
    n = len(values)
    pad = 2
    usable_h = height - 2 * pad
    usable_w = width - 2 * pad

    points = []
    for i, v in enumerate(values):
        x = pad + i * usable_w / max(n - 1, 1)
        y = pad + (usable_h - 1) - (v - mn) * (usable_h - 1) / rng
        points.append((x, y))

    if len(points) >= 2:
        fill_pts = points + [(points[-1][0], height - pad), (points[0][0], height - pad)]
        draw.polygon(fill_pts, fill=(220, 235, 255))
        draw.line(points, fill=(30, 90, 200), width=2)
        draw.ellipse([points[0][0] - 2, points[0][1] - 2, points[0][0] + 2, points[0][1] + 2], fill="green")
        draw.ellipse([points[-1][0] - 2, points[-1][1] - 2, points[-1][0] + 2, points[-1][1] + 2], fill="red")

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


# ============ 构建DataFrame ============
def summarize_chart(chart_items):
    """提取 365 天曲线的可筛选摘要；完整曲线可通过主页查看。"""
    points = [p for p in (chart_items or []) if isinstance(p, dict)]
    points.sort(key=lambda p: p.get("dateTime", 0))

    values = []
    types = []
    for point in points:
        try:
            values.append(float(point.get("value", 0) or 0))
        except (TypeError, ValueError):
            continue
        data_type = point.get("dataType")
        if data_type and data_type not in types:
            types.append(data_type)

    return {
        "365D曲线类型": ", ".join(types) if types else None,
        "365D曲线点数": len(values),
        "365D曲线起点值": values[0] if values else None,
        "365D曲线最新值": values[-1] if values else None,
        "365D曲线最低值": min(values) if values else None,
        "365D曲线最高值": max(values) if values else None,
    }


def build_all_df(items):
    """构建供人工筛选的全量带单列表。"""
    rows = []
    charts = []
    for it in items:
        portfolio_id = it.get("leadPortfolioId")
        portfolio_type = it.get("portfolioType", "")
        row = {
            "组合ID": portfolio_id,
            "组合类型": PORTFOLIO_TYPE_MAP.get(portfolio_type, portfolio_type or "未知"),
            "组合类型代码": portfolio_type,
            "主页": lead_url(portfolio_id),
            "昵称": it.get("nickname"),
            "头像URL": it.get("avatarUrl"),
            "当前跟随": it.get("currentCopyCount"),
            "最大跟随": it.get("maxCopyCount"),
            "收益率%": it.get("roi"),
            "盈亏额": it.get("pnl"),
            "资产管理规模": it.get("aum"),
            "最大回撤%": it.get("mdd"),
            "胜率%": it.get("winRate"),
            "跟随者盈亏": it.get("copierPnl"),
            "夏普比率": it.get("sharpRatio"),
            "API标签": it.get("apiKeyTag"),
            "TradFi标签": it.get("tradFiTag"),
            "徽章": it.get("badgeName"),
            "徽章修改时间": format_time(it.get("badgeModifyTime")),
            "徽章跟随人数": it.get("badgeCopierCount"),
            "开始时间": format_time(it.get("startTime")),
            "带单时长(天)": int(calc_days(it.get("startTime", 0))),
            "AI摘要": it.get("aiSummary"),
            "涨跌幅曲线": "",
        }
        row.update(summarize_chart(it.get("chartItems")))
        rows.append(row)
        charts.append(it.get("chartItems") or [])

    df = pd.DataFrame(rows, columns=ALL_COLUMN_ORDER)
    if not df.empty:
        # 排序后同步重排曲线，确保每张图仍对应同一位带单者。
        df["_chart_order"] = range(len(df))
        df = df.sort_values(
            by=["收益率%", "最大回撤%"],
            ascending=[False, True],
            na_position="last",
            kind="stable",
        ).reset_index(drop=True)
        chart_order = df.pop("_chart_order").tolist()
        charts = [charts[index] for index in chart_order]
    return df, charts


def build_df(items_with_stats):
    rows = []
    charts = []
    for it, stats in items_with_stats:
        row = {"来源": it.get("_来源", "带单列表")}
        for en, cn in FIELD_MAP.items():
            v = it.get(en)
            if en == "leadPortfolioId" and v:
                row[cn] = lead_url(v)
            elif en == "startTime" and v:
                row[cn] = format_time(v)
                row["带单时长(天)"] = it.get("_带单时长", 0)
            elif en == "badgeModifyTime" and v:
                row[cn] = format_time(v)
            elif isinstance(v, (dict, list)):
                row[cn] = json.dumps(v, ensure_ascii=False)
            else:
                row[cn] = v
        # 仓位分析字段
        row.update(stats)
        row["涨跌幅曲线"] = ""
        rows.append(row)
        charts.append(it.get("chartItems") or [])

    df = pd.DataFrame(rows, columns=COLUMN_ORDER)
    if not df.empty:
        # DataFrame 排序后同步重排曲线，确保图片仍对应同一位带单者。
        df["_chart_order"] = range(len(df))
        df = df.sort_values(
            by=["收益率%", "最大回撤%"],
            ascending=[False, True],
            na_position="last",
            kind="stable",
        ).reset_index(drop=True)
        chart_order = df.pop("_chart_order").tolist()
        charts = [charts[index] for index in chart_order]
    return df, charts


# ============ 写Excel ============
def apply_manual_filter_layout(ws, df, fixed_widths=None):
    """设置冻结首行、自动筛选、超链接和易于人工筛选的列宽。"""
    fixed_widths = fixed_widths or {}
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(ws.max_column)}{ws.max_row}"
    ws.sheet_view.showGridLines = False
    ws.row_dimensions[1].height = 24

    header_fill = PatternFill("solid", fgColor="1F4E78")
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")

    for col_idx, column_name in enumerate(df.columns, start=1):
        letter = get_column_letter(col_idx)
        if column_name in fixed_widths:
            width = fixed_widths[column_name]
        else:
            max_len = max(
                [len(str(column_name))]
                + [len(str(value)) for value in df[column_name] if value is not None]
            )
            width = min(max_len + 2, 24)
        ws.column_dimensions[letter].width = width

    if "主页" in df.columns:
        home_col = list(df.columns).index("主页") + 1
        for row_num in range(2, ws.max_row + 1):
            cell = ws.cell(row=row_num, column=home_col)
            if cell.value:
                cell.hyperlink = str(cell.value)
                cell.style = "Hyperlink"

    numeric_formats = {
        "当前跟随": "#,##0",
        "最大跟随": "#,##0",
        "徽章跟随人数": "#,##0",
        "带单时长(天)": "#,##0",
        "收益率%": "0.00",
        "最大回撤%": "0.00",
        "胜率%": "0.00",
        "夏普比率": "0.00",
        "盈亏额": "#,##0.00",
        "资产管理规模": "#,##0.00",
        "跟随者盈亏": "#,##0.00",
        "平均每单盈亏(100元)": "#,##0.00",
        "365D曲线点数": "#,##0",
        "365D曲线起点值": "0.00",
        "365D曲线最新值": "0.00",
        "365D曲线最低值": "0.00",
        "365D曲线最高值": "0.00",
    }
    for column_name, number_format in numeric_formats.items():
        if column_name not in df.columns:
            continue
        col_idx = list(df.columns).index(column_name) + 1
        for row_num in range(2, ws.max_row + 1):
            ws.cell(row=row_num, column=col_idx).number_format = number_format


def add_sparklines(
    ws,
    df,
    charts,
    width=SPARK_W,
    height=SPARK_H,
    column_width=SPARK_COL_WIDTH,
    row_height=SPARK_ROW_HEIGHT,
    progress_every=20,
):
    """为每一行插入与其排序结果对应的曲线图片。"""
    if "涨跌幅曲线" not in df.columns or not charts:
        return

    col_idx = list(df.columns).index("涨跌幅曲线") + 1
    spark_col_letter = get_column_letter(col_idx)
    ws.column_dimensions[spark_col_letter].width = column_width

    total = len(charts)
    t0 = time.time()
    for i, chart in enumerate(charts):
        row_num = i + 2
        ws.row_dimensions[row_num].height = row_height
        try:
            img_bytes = make_sparkline(chart, width=width, height=height)
            xl_img = XLImage(io.BytesIO(img_bytes))
            xl_img.width = width
            xl_img.height = height
            ws.add_image(xl_img, f"{spark_col_letter}{row_num}")
        except Exception:
            pass
        if (i + 1) % progress_every == 0 or i + 1 == total:
            log(f"  插入曲线 {i + 1}/{total} ({time.time() - t0:.1f}s)")


def write_excel(all_df, all_charts, filtered_df, filtered_charts, output_file):
    log(f"=== 写入 Excel: {output_file} ===")
    with pd.ExcelWriter(output_file, engine="openpyxl") as writer:
        all_df.to_excel(writer, sheet_name="全部带单数据", index=False)
        filtered_df.to_excel(writer, sheet_name="自动筛选结果", index=False)

        all_ws = writer.sheets["全部带单数据"]
        filtered_ws = writer.sheets["自动筛选结果"]
        apply_manual_filter_layout(
            all_ws,
            all_df,
            fixed_widths={
                "组合ID": 23,
                "主页": 58,
                "头像URL": 45,
                "AI摘要": 42,
                "涨跌幅曲线": FULL_SPARK_COL_WIDTH,
            },
        )
        apply_manual_filter_layout(
            filtered_ws,
            filtered_df,
            fixed_widths={"主页": 58, "AI摘要": 42, "涨跌幅曲线": SPARK_COL_WIDTH},
        )
        log("=== 在全量表插入 200×80 曲线 ===")
        add_sparklines(
            all_ws,
            all_df,
            all_charts,
            width=FULL_SPARK_W,
            height=FULL_SPARK_H,
            column_width=FULL_SPARK_COL_WIDTH,
            row_height=FULL_SPARK_ROW_HEIGHT,
            progress_every=500,
        )
        log("=== 在自动筛选表插入 200×80 曲线 ===")
        add_sparklines(
            filtered_ws,
            filtered_df,
            filtered_charts,
            width=FULL_SPARK_W,
            height=FULL_SPARK_H,
            column_width=FULL_SPARK_COL_WIDTH,
            row_height=FULL_SPARK_ROW_HEIGHT,
        )

    size_mb = os.path.getsize(output_file) / 1024 / 1024
    log(f"=== 已保存: {output_file} ({size_mb:.1f} MB) ===")


# ============ 主流程 ============
def main():
    os.makedirs(OUTPUT_DIR, exist_ok=True)

    # 1. 抓取带单列表（ALL 已包含所有类型）
    all_items = scrape_list("ALL", "带单列表")
    log(f"抓取总数: {len(all_items)}")

    # 全量表始终导出，供后续在 Excel 中手动筛选。
    all_df, all_charts = build_all_df(all_items)
    log(f"全量手动筛选表行数: {len(all_df)}")

    # 2. 过滤
    filtered = filter_items(all_items)
    log(f"过滤后（非私有+时长≥60天+ROI>100%+回撤≤15%）: {len(filtered)}")

    # 3. 抓取仓位历史 + 操作记录（并发）
    items_with_stats = []
    skipped_no_pos = 0
    skipped_gm = 0
    skipped_neg_roi = 0
    if filtered:
        log(f"=== 开始抓取 {len(filtered)} 个带单者的仓位+操作记录 ===")
        t0 = time.time()
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
            futures = {ex.submit(fetch_and_analyze, it): it for it in filtered}
            done = 0
            for fut in as_completed(futures):
                it = futures[fut]
                done += 1
                nick = it.get('nickname', '?')
                try:
                    stats, pos_count, is_gm, gm_reason, avg_roi = fut.result()
                    if pos_count == 0:
                        skipped_no_pos += 1
                        log(f"  跳过 {nick}（无仓位数据）")
                    elif is_gm:
                        skipped_gm += 1
                        log(f"  排除 {nick}（网格/马丁: {gm_reason}）")
                    elif avg_roi < 0:
                        skipped_neg_roi += 1
                        log(f"  排除 {nick}（平均每单收益率: {avg_roi:.2f}%）")
                    else:
                        items_with_stats.append((it, stats))
                    if done % 10 == 0 or done == len(filtered):
                        log(f"  进度 {done}/{len(filtered)}，排除网格/马丁 {skipped_gm}，负收益 {skipped_neg_roi}，无数据 {skipped_no_pos}")
                except Exception as e:
                    log(f"  {nick} 抓取失败: {e}")
                    skipped_no_pos += 1
        log(f"=== 抓取完成，耗时 {time.time() - t0:.1f}s，排除网格/马丁 {skipped_gm}，负收益 {skipped_neg_roi}，无数据 {skipped_no_pos} ===")
    else:
        log("无自动筛选候选人；仍会导出全量手动筛选表")

    # 4. 构建DataFrame
    filtered_df, filtered_charts = build_df(items_with_stats)
    log(f"自动筛选结果行数: {len(filtered_df)}")

    # 5. 导出Excel
    output_file = os.path.join(OUTPUT_DIR, f"copy_trade_all_with_charts_{datetime.now():%Y%m%d_%H%M%S}.xlsx")
    write_excel(all_df, all_charts, filtered_df, filtered_charts, output_file)

    log(f"  全量行数: {len(all_df)}，自动筛选行数: {len(filtered_df)}")


if __name__ == "__main__":
    main()
