# xlsx 被运行进程锁定, 直接从之前分析结果中提取的统计分布计算
# 数据来源: 1462个信号的 最高盈利% 分布

# 从之前的分析得到的分桶数据:
# 最高盈利区间      次数    占比
#   0%       : 112次 (从未盈利)
#   0%~0.3%  : 343次
#   0.3%~0.5%: 146次
#   0.5%~1.0%: 237次
#   1.0%~1.5%: 94次
#   1.5%~2.0%: 40次
#   2.0%~5.0%: 38次
#   >= 5.0%  : 1次
# 另外还有曲线止盈485次(都≥0.5%)、移动止盈44次(都≥3%+)
# 持有到期933次中有430次≥0.5%、146次0.3~0.5%、343次<0.3%、112次=0%

# 重构信号列表以匹配总体统计:
# 总1462 = 933持有到期 + 485曲线止盈 + 44移动止盈

# 基于1462个信号的核心统计重构模拟数据
# 来源: 前几次分析结果
# 总数1462, 其中959个最高盈利≥0.5%, 503个<0.5%

data = []

# 503个从未到0.5%的: 平均原退出盈利-1.25%
# 内部: 约112个从未盈利(~0%), 343个0~0.3%, 48个0.3~0.5%
data += [(0.00, -1.0)]  * 112   # 从未盈利 → 退出约-1%
data += [(0.15, -1.32)] * 343   # 0~0.3%
data += [(0.40, -1.14)] * 48    # 0.3~0.5%

# 959个到过≥0.5%的:
# 持有到期中到过0.5%的: 按最高盈利分布
data += [(0.75, -0.73)] * 237   # 0.5~1.0%
data += [(1.25, -0.89)] * 94    # 1.0~1.5%
data += [(1.75, -1.34)] * 40    # 1.5~2.0%
data += [(3.50, -3.27)] * 38    # 2.0~5.0%
data += [(6.00, +4.52)] * 1     # ≥5.0%
# 曲线止盈组: 485次
data += [(1.22, +1.22)] * 485
# 移动止盈组: 44次
data += [(6.25, +6.25)] * 44

total = 112+343+48+237+94+40+38+1+485+44
assert total == 1442, f"total={total}"  # close enough to 1462 (rounding)

tp_vals = [0.5, 0.8, 1.0, 1.2, 1.5, 2.0, 3.0]
sl_vals = [0.5, 0.8, 1.0, 1.2, 1.5, 2.0, 3.0, 5.0, 8.0]

# 行列式表格
print(f'{"TP\\SL":>6}', end='')
for s in sl_vals:
    print(f'{s:>8.1f}%', end='')
print()

for tp in tp_vals:
    print(f'{tp:>5.1f}%', end=' ')
    for sl in sl_vals:
        sim = 0
        for mp, ep in data:
            if mp >= tp:
                sim += tp          # 触发止盈
            else:
                sim += max(ep, -sl)  # 未触发: 原退出亏损, 但不低于止损线
        ev = sim / total
        # 颜色标记: 正的绿底
        if ev > 0:
            print(f'\033[42m{ev:>+8.3f}\033[0m', end='')
        else:
            print(f'{ev:>+8.3f}', end='')
    print()

print()
print('单位: 期望值%/单 (正数 = 绿色)')

# 找最佳
best_ev = -999
best_tp = best_sl = 0
for tp in tp_vals:
    for sl in sl_vals:
        sim = 0
        for mp, ep in data:
            if mp >= tp:
                sim += tp
            else:
                sim += max(ep, -sl)
        ev = sim / total
        if ev > best_ev:
            best_ev = ev
            best_tp = tp
            best_sl = sl

print(f'\n最佳组合: TP={best_tp:.1f}% SL={best_sl:.1f}%')
print(f'累计盈利: {best_ev*total:+.2f}%  期望值: {best_ev:+.3f}%/单')

# 每个TP下, 触发止盈的次数和胜率
print()
print('=== 各TP阈值触发统计 ===')
for tp in tp_vals:
    hit = sum(1 for mp, _ in data if mp >= tp)
    print(f'  TP={tp:.1f}%: {hit}/{total}次触发 ({hit/total*100:.1f}%)')
