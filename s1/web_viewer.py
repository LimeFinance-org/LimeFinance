# -*- coding: utf-8 -*-
"""
web_viewer.py
交互式 Web 回测图表查看器。
 - 读取 kline_1mos 数据 + results/coins_{tf}.json 索引
 - 提供 API：币列表、单币行情+EMA200+交易明细
 - 前端用 lightweight-charts，支持切换币/周期、放大缩小、标注开/平仓
启动：python web_viewer.py [端口, 默认8899]
"""
import os, json, glob, argparse
import numpy as np
import pandas as pd
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlparse, parse_qs

from common import ROOT, DATA_RAW, load_kline, add_emas, backtest

SL = 0.06
TP = 0.03
WEB_DIR = os.path.join(ROOT, "web")
RESULT_DIR = os.path.join(ROOT, "results")

_cache_data = {}       # (tf, sym) -> dict(ohlc, ema200, trades, stats)
_cache_coins = {}      # tf -> list of summary dicts


def list_tfs():
    return ["15m", "5m", "3m", "1m"]


def available_tfs():
    out = []
    for tf in list_tfs():
        if os.path.isdir(os.path.join(DATA_RAW, tf)):
            out.append(tf)
    return out


def coins_index(tf):
    """返回该周期的币列表+汇总（优先读 json，否则现场扫描）。"""
    if tf in _cache_coins:
        return _cache_coins[tf]
    jp = os.path.join(RESULT_DIR, f"coins_{tf}.json")
    if os.path.exists(jp):
        with open(jp, encoding="utf-8") as f:
            data = json.load(f)
        coins = data["coins"]
        _cache_coins[tf] = coins
        return coins
    # 现场扫描
    tf_dir = os.path.join(DATA_RAW, tf)
    files = sorted(glob.glob(os.path.join(tf_dir, f"*_{tf}.csv")))
    syms = [os.path.basename(f)[: -len(f"_{tf}.csv")] for f in files]
    coins = [{"coin": s, "tf": tf, "net": 0, "trades": 0,
              "winrate": 0, "win": 0, "loss": 0} for s in syms]
    _cache_coins[tf] = coins
    return coins


def coin_data(sym, tf):
    """加载 K 线 + EMA200 + 回测，缓存。"""
    key = (tf, sym)
    if key in _cache_data:
        return _cache_data[key]
    df = add_emas(load_kline(sym, tf))
    e = df["close"] > df["ema200"]
    trades, stats = backtest(df, e, ~e, sl=SL, tp=TP)
    times = df.index.astype("int64") // 10**6  # ms
    ohlc = [{"time": int(t), "open": round(o, 8), "high": round(h, 8),
             "low": round(l, 8), "close": round(c, 8)}
            for t, o, h, l, c in zip(times, df["open"], df["high"], df["low"], df["close"])]
    ema200 = [{"time": int(t), "value": round(v, 8)}
              for t, v in zip(times, df["ema200"].fillna(0)) if not np.isnan(v)]
    # 交易标注（开/平分开，含价格与收益）
    markers = []
    for t in trades:
        et = int(times[t["ei"]]); xt = int(times[t["xi"]])
        side = t["side"]
        markers.append({"type": "entry", "side": side, "time": et,
                        "price": round(t["entry"], 8)})
        markers.append({"type": "exit", "side": side, "time": xt,
                        "price": round(t["exit"], 8),
                        "ret": round(t["ret"] * 100, 2)})
    # 累计收益曲线
    cum = np.zeros(len(df))
    yy = 0.0
    for t in trades:
        yy += t["ret"]
        cum[t["ei"]: t["xi"] + 1] = yy
    eq = [{"time": int(t), "value": round(v * 100, 2)}
          for t, v in zip(times, cum)]
    stats["net"] = round(stats["net"], 2)
    data = {"tf": tf, "sym": sym, "sl": SL, "tp": TP,
            "ohlc": ohlc, "ema200": ema200, "markers": markers,
            "equity": eq, "stats": stats}
    _cache_data[key] = data
    return data


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj):
        self._send(200, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def do_GET(self):
        u = urlparse(self.path)
        path = u.path
        q = parse_qs(u.query)
        try:
            if path == "/" or path == "/index.html":
                p = os.path.join(WEB_DIR, "index.html")
                with open(p, "rb") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
            elif path == "/api/tfs":
                self._json({"tfs": available_tfs()})
            elif path == "/api/coins":
                tf = q.get("tf", ["15m"])[0]
                self._json({"tf": tf, "coins": coins_index(tf)})
            elif path == "/api/data":
                tf = q.get("tf", ["15m"])[0]
                sym = q.get("sym", ["TUTUSDT"])[0]
                self._json(coin_data(sym, tf))
            elif path.startswith("/static/"):
                p = os.path.join(WEB_DIR, path[len("/static/"):])
                if os.path.exists(p):
                    with open(p, "rb") as f:
                        ctype = "image/png" if p.endswith(".png") else \
                                "application/javascript; charset=utf-8"
                        self._send(200, f.read(), ctype)
                else:
                    self._send(404, b"not found")
            else:
                self._send(404, b"not found")
        except Exception as ex:
            self._send(500, str(ex).encode("utf-8"))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("port", nargs="?", type=int, default=8899)
    args = ap.parse_args()
    # 预热默认币，验证数据可用
    try:
        coin_data("TUTUSDT", "15m")
    except Exception as ex:
        print("预加载失败:", ex)
    print(f"Web 查看器已启动: http://localhost:{args.port}/")
    print("周期:", available_tfs())
    HTTPServer(("127.0.0.1", args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()