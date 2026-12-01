# 多进程做完全确定的计算，比较结果哈希；健康机器上应全部一致
import hashlib
import multiprocessing as mp
import sys
import time

import numpy as np


def work(seconds):
    rng_seed = 12345
    out = []
    t0 = time.time()
    k = 0
    while time.time() - t0 < seconds:
        rng = np.random.default_rng(rng_seed + k)
        a = rng.standard_normal((400, 400))
        b = a @ a.T + np.eye(400)
        c = np.linalg.solve(b, a)
        s = hashlib.sha256(np.round(c, 8).tobytes()).hexdigest()
        # 纯 Python 整数运算也测
        x = 0
        for i in range(200000):
            x = (x * 1103515245 + 12345 + i) % 2147483647
        out.append((k, s, x))
        k += 1
    return out


if __name__ == "__main__":
    secs = float(sys.argv[1]) if len(sys.argv) > 1 else 60
    n = int(sys.argv[2]) if len(sys.argv) > 2 else 16
    with mp.Pool(n) as p:
        res = p.map(work, [secs] * n)
    ref = {}
    bad = 0
    total = 0
    for r in res:
        for k, s, x in r:
            total += 1
            if k in ref and ref[k] != (s, x):
                bad += 1
            ref.setdefault(k, (s, x))
    print(f"processes={n} iterations={total} mismatches={bad}")
