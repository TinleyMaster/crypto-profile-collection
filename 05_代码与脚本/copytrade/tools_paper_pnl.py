"""从 exec_order + follow_signal 重建每账户 paper 盈亏（FIFO，按我方实际成交价与数量）。

这是缺陷②的真正修复：账面 mirror_position.realized_pnl 是交易员原始口径
（千万级数字），不能当我的盈亏。这里按账户、按品种做 FIFO，用我方 filled_qty
和 avg_price 计算，得到可信的 paper 表现。
"""
import sqlite3

DB = "data/copytrade.sqlite"
c = sqlite3.connect(DB)
c.row_factory = sqlite3.Row
cur = c.cursor()

rows = cur.execute("""
    select e.account, e.filled_qty, e.avg_price, e.created_at,
           f.symbol, f.action
    from exec_order e
    join follow_signal f on f.id = e.signal_id
    where e.status in ('paper_filled','live_submitted')
      and e.filled_qty > 0 and e.avg_price > 0
    order by e.account, e.created_at, e.rowid
""").fetchall()

# per (account, symbol) FIFO lots
from collections import defaultdict, deque
lots = defaultdict(deque)
realized = defaultdict(float)
trades = defaultdict(int)

for r in rows:
    acct, sym, act = r["account"], r["symbol"], (r["action"] or "")
    qty, px = float(r["filled_qty"]), float(r["avg_price"])
    if "-" in act or act.startswith(("CLOSE", "REDUCE")):
        # 平/减：方向由 action 后缀决定
        long_side = act.endswith("_LONG")
        dq = deque()
        remain = qty
        book = lots[(acct, sym)]
        while remain > 1e-12 and book:
            lot = book[0]
            if lot["long"] != long_side:      # 只平同向
                dq.append(book.popleft()); continue
            take = min(remain, lot["qty"])
            pnl = (px - lot["px"]) * take * (1 if lot["long"] else -1)
            realized[acct] += pnl
            lot["qty"] -= take
            remain -= take
            if lot["qty"] <= 1e-12:
                book.popleft()
        book.extendleft(dq)
    elif act.startswith("OPEN"):
        long_side = act.endswith("_LONG")
        lots[(acct, sym)].append({"qty": qty, "px": px, "long": long_side})
        trades[acct] += 1
    elif act.startswith("ADD"):
        long_side = act.endswith("_LONG")
        lots[(acct, sym)].append({"qty": qty, "px": px, "long": long_side})
        trades[acct] += 1

print("=== 每账户 paper 已实现盈亏（按我方成交口径）===")
total = 0.0
for acct in sorted(set([r["account"] for r in rows])):
    pnl = realized[acct]
    total += pnl
    print(f"  {acct}: 已实现 {pnl:+.4f} USDT   开/加仓 {trades[acct]} 笔")
print(f"  合计: {total:+.4f} USDT")

print("\n=== 未平仓（各账户各品种剩余）===")
any_open = False
for (acct, sym), book in sorted(lots.items()):
    q = sum(l["qty"] for l in book)
    if abs(q) > 1e-9:
        any_open = True
        side = "LONG" if book[0]["long"] else "SHORT"
        print(f"  {acct} {sym} {side} qty={q:.6f} lots={len(book)}")
if not any_open:
    print("  无")

print("\n=== 对照：mirror_position 里的原始数字（交易员口径，不可用于我方）===")
for r in cur.execute("select symbol, position_side, net_qty, realized_pnl from mirror_position "
                     "where abs(realized_pnl) > 1000 order by abs(realized_pnl) desc limit 5"):
    print(f"  {r['symbol']} {r['position_side']}: net={r['net_qty']} pnl={r['realized_pnl']:+,.0f}")
print("  ↑ 这些是交易员千万级账户的数字，不是我的盈亏")
