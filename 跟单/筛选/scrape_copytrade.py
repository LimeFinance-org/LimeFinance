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
    log(f"=== {name} 完成，共 {len(all_items)} 条 ===")
    return all_items


# ============ 过滤 ============
def calc_days(start_time_ms):
    if not start_time_ms or start_time_ms <= 0:
        return 0
    return (datetime.now().timestamp() * 1000 - start_time_ms) / 86400000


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
def make_sparkline(chart_items):
    pts = [p for p in (chart_items or []) if isinstance(p, dict)]
    pts.sort(key=lambda p: p.get("dateTime", 0))
    values = [float(p.get("value", 0) or 0) for p in pts]

    img = Image.new("RGB", (SPARK_W, SPARK_H), "white")
    draw = ImageDraw.Draw(img)

    if not values:
        draw.text((10, SPARK_H // 2 - 8), "无数据", fill="gray")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()

    mn, mx = min(values), max(values)
    rng = (mx - mn) if mx != mn else 1.0
    n = len(values)
    pad = 2
    usable_h = SPARK_H - 2 * pad
    usable_w = SPARK_W - 2 * pad

    points = []
    for i, v in enumerate(values):
        x = pad + i * usable_w / max(n - 1, 1)
        y = pad + (usable_h - 1) - (v - mn) * (usable_h - 1) / rng
        points.append((x, y))

    if len(points) >= 2:
        fill_pts = points + [(points[-1][0], SPARK_H - pad), (points[0][0], SPARK_H - pad)]
        draw.polygon(fill_pts, fill=(220, 235, 255))
        draw.line(points, fill=(30, 90, 200), width=2)
        draw.ellipse([points[0][0] - 2, points[0][1] - 2, points[0][0] + 2, points[0][1] + 2], fill="green")
        draw.ellipse([points[-1][0] - 2, points[-1][1] - 2, points[-1][0] + 2, points[-1][1] + 2], fill="red")

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


# ============ 构建DataFrame ============
def build_df(items_with_stats):
    rows = []
    charts = []
    for it, stats in items_with_stats:
        row = {"来源": it.get("_来源", "带单列表")}
        for en, cn in FIELD_MAP.items():
            v = it.get(en)
            if en == "leadPortfolioId" and v:
                row[cn] = LEAD_URL_TPL.format(leadPortfolioId=v)
            elif en == "startTime" and v:
                row[cn] = datetime.fromtimestamp(v / 1000).strftime("%Y-%m-%d %H:%M:%S")
                row["带单时长(天)"] = it.get("_带单时长", 0)
            elif en == "badgeModifyTime" and v:
                row[cn] = datetime.fromtimestamp(v / 1000).strftime("%Y-%m-%d %H:%M:%S")
            elif isinstance(v, (dict, list)):
                row[cn] = json.dumps(v, ensure_ascii=False)
            else:
                row[cn] = v
        # 仓位分析字段
        row.update(stats)
        row["涨跌幅曲线"] = ""
        rows.append(row)
        charts.append(it.get("chartItems") or [])

    df = pd.DataFrame(rows)
    # 按指定顺序排列列
    cols = [c for c in COLUMN_ORDER if c in df.columns]
    extra = [c for c in df.columns if c not in cols]
    df = df[cols + extra]
    return df, charts


# ============ 写Excel ============
def write_excel(df, charts, output_file):
    log(f"=== 写入 Excel: {output_file} ===")
    with pd.ExcelWriter(output_file, engine="openpyxl") as writer:
        df.to_excel(writer, sheet_name="筛选结果", index=False)
        ws = writer.sheets["筛选结果"]

        spark_col_letter = None
        if "涨跌幅曲线" in df.columns:
            col_idx = list(df.columns).index("涨跌幅曲线") + 1
            spark_col_letter = get_column_letter(col_idx)
            ws.column_dimensions[spark_col_letter].width = SPARK_COL_WIDTH

        # 其他列宽自适应
        for col in ws.columns:
            letter = col[0].column_letter
            if letter == spark_col_letter:
                continue
            max_len = max((len(str(c.value)) if c.value is not None else 0) for c in col)
            ws.column_dimensions[letter].width = min(max_len + 2, 60)

        # 插入 sparkline 图片
        if spark_col_letter and charts:
            total = len(charts)
            t0 = time.time()
            for i, chart in enumerate(charts):
                row_num = i + 2
                ws.row_dimensions[row_num].height = SPARK_ROW_HEIGHT
                try:
                    img_bytes = make_sparkline(chart)
                    xl_img = XLImage(io.BytesIO(img_bytes))
                    xl_img.width = SPARK_W
                    xl_img.height = SPARK_H
                    ws.add_image(xl_img, f"{spark_col_letter}{row_num}")
                except Exception:
                    pass
                if (i + 1) % 20 == 0 or i + 1 == total:
                    log(f"  插入曲线 {i + 1}/{total} ({time.time() - t0:.1f}s)")

    size_mb = os.path.getsize(output_file) / 1024 / 1024
    log(f"=== 已保存: {output_file} ({size_mb:.1f} MB) ===")


# ============ 主流程 ============
def main():
    os.makedirs(OUTPUT_DIR, exist_ok=True)

    # 1. 抓取带单列表（ALL 已包含所有类型）
    all_items = scrape_list("ALL", "带单列表")
    log(f"抓取总数: {len(all_items)}")

    # 2. 过滤
    filtered = filter_items(all_items)
    log(f"过滤后（非私有+时长≥90天+ROI>100%+回撤≤15%）: {len(filtered)}")

    if not filtered:
        log("无符合条件的数据，退出")
        return

    # 3. 抓取仓位历史 + 操作记录（并发）
    log(f"=== 开始抓取 {len(filtered)} 个带单者的仓位+操作记录 ===")
    items_with_stats = []
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
        futures = {ex.submit(fetch_and_analyze, it): it for it in filtered}
        done = 0
        skipped_no_pos = 0
        skipped_gm = 0
        skipped_neg_roi = 0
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

    # 4. 构建DataFrame
    df, charts = build_df(items_with_stats)
    log(f"DataFrame 行数: {len(df)}")

    # 5. 导出Excel
    output_file = os.path.join(OUTPUT_DIR, f"copy_trade_filtered_{datetime.now():%Y%m%d_%H%M%S}.xlsx")
    write_excel(df, charts, output_file)

    log(f"  行数: {len(df)}")


if __name__ == "__main__":
    main()
