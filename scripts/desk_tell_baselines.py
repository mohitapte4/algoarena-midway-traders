"""The w9_starter baselines against our block label, on the held-out sessions."""
import json, pathlib, sys
import duckdb, numpy as np
repo, hist = pathlib.Path(sys.argv[1]), sys.argv[2]
sys.path[:0] = [str(repo), str(repo / "scripts")]
import desk_tells
from team import desk

d = desk_tells.load(hist)
t = desk_tells.label_tells(d)
con = duckdb.connect()
con.register("tells", t[["session", "symbol", "tick"]])
mom = con.execute(f"""
    WITH m AS (SELECT CAST(session AS BIGINT) AS session, symbol, tick, mark,
                      lag(mark, 10) OVER (PARTITION BY session, symbol ORDER BY tick) AS m10,
                      lead(mark, 8) OVER (PARTITION BY session, symbol ORDER BY tick) AS f8
               FROM read_parquet('{hist}/books/*/*.parquet', hive_partitioning=1))
    SELECT t.session, t.symbol, t.tick, sign(m.mark - m.m10) AS mom10, sign(m.f8 - m.mark) AS fwd8
    FROM tells t JOIN m ON m.session = t.session AND m.symbol = t.symbol AND m.tick = t.tick
""").fetchdf()
t = t.merge(mom, on=["session", "symbol", "tick"], how="left")
t["block_side"] = t.y * t.s                       # absolute side of the block (0: none)
t["rule"] = [desk.RULE[(int(q), bool(r))] * s for q, r, s in zip(t.q, t.repeat, t.s)]
out = {}
for name, part in (("train", t[t.session < desk_tells.TRAIN_SESSIONS]),
                   ("test", t[t.session >= desk_tells.TRAIN_SESSIONS])):
    b = part[part.block_side != 0]
    mb = b[b.mom10.notna() & (b.mom10 != 0)]
    called = b[b.rule != 0]
    out[name] = {
        "sessions": int(part.session.nunique()), "tells": int(len(part)), "with_a_block": int(len(b)),
        "our_rule": float((called.rule == called.block_side).mean()), "our_rule_n": int(len(called)),
        "follow_the_tell": float((b.s == b.block_side).mean()),
        "fade_the_tell": float((-b.s == b.block_side).mean()),
        "momentum_10_tick": float((mb.mom10 == mb.block_side).mean()), "momentum_n": int(len(mb)),
        "always_buy": float((b.block_side == 1).mean()),
    }
    nv = part[part.fwd8.notna() & (part.fwd8 != 0)]
    out[name]["naive_mark_label"] = {
        "n": int(len(nv)),
        "follow_the_tell": float((nv.s == nv.fwd8).mean()),
        "momentum_10_tick": float((nv.mom10 == nv.fwd8).mean())}
print(json.dumps(out, indent=2))
json.dump(out, open(pathlib.Path(sys.argv[3]), "w"), indent=2)
