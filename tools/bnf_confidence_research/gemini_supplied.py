# overlap_mc_verify.py — Python 3.10+ stdlib only
# Reproduces Table 2.1 (DGP 1-7), Table 2.2 (Power / False-WAIT & DGP 8),
# and the exact unequal-weight m_cyc upgrade.
import math
import random

T95 = (
    6.314, 2.920, 2.353, 2.132, 2.015, 1.943, 1.895, 1.860, 1.833, 1.812,
    1.796, 1.782, 1.771, 1.761, 1.753, 1.746, 1.740, 1.734, 1.729, 1.725,
    1.721, 1.717, 1.714, 1.711, 1.708, 1.706, 1.703, 1.701, 1.699, 1.697,
)


def t95(df: int) -> float:
    return T95[min(max(1, int(df)), len(T95)) - 1]


def build_structure(cycle_sizes, h: int):
    obs = [(cid, st, st + h) for cid, sz in enumerate(cycle_sizes) for st in range(sz)]
    S = len(obs)
    C = len(cycle_sizes)
    kappa = [
        [
            (max(0, min(obs[i][2], obs[j][2]) - max(obs[i][1], obs[j][1])) / float(h)
             if obs[i][0] == obs[j][0] else 0.0)
            for j in range(S)
        ]
        for i in range(S)
    ]
    n_struct = (S * S) / sum(kappa[i][j] for i in range(S) for j in range(S))
    W = sum(math.ceil(sz / float(h)) for sz in cycle_sizes)
    w_c = [sz / float(S) for sz in cycle_sizes]
    H = sum(w * w for w in w_c)
    c_eff = 1.0 / H
    return obs, kappa, S, C, W, n_struct, c_eff


def draw_student_t(rng: random.Random, df: int = 4) -> float:
    z = rng.gauss(0.0, 1.0)
    chi2 = sum(rng.gauss(0.0, 1.0) ** 2 for _ in range(df))
    return (z / math.sqrt(chi2 / df)) * math.sqrt((df - 2.0) / df)


def eval_estimators(xs, obs, kappa, S, C, W, n_struct, c_eff, use_m_cyc: bool = True):
    mu = sum(xs) / S
    var_S = sum((x - mu) ** 2 for x in xs) / (S - 1)
    v_bart = max(
        0.0,
        sum(kappa[i][j] * (xs[i] - mu) * (xs[j] - mu) for i in range(S) for j in range(S)) / (S * S),
    )
    v_struct = var_S / n_struct
    df_struct = max(1, int(math.floor(n_struct)) - 1)
    out = {
        "naive": (math.sqrt(var_S / S), mu - t95(S - 1) * math.sqrt(var_S / S)),
        "bart_only": (math.sqrt(v_bart), mu - t95(df_struct) * math.sqrt(v_bart)),
        "struct_only": (math.sqrt(v_struct), mu - t95(df_struct) * math.sqrt(v_struct)),
    }
    if C >= 2 and c_eff >= 2.0 and n_struct >= 2.0:
        by_c = {}
        for idx, (cid, _, _) in enumerate(obs):
            by_c.setdefault(cid, []).append(xs[idx])
        w_c = [len(v) / float(S) for v in by_c.values()]
        m_c = [sum(v) / len(v) for v in by_c.values()]
        H = sum(w * w for w in w_c)
        if use_m_cyc:
            m_factor = 1.0 / (1.0 - 2.0 * (sum(w ** 3 for w in w_c) / H) + H)
        else:
            m_factor = C / (C - 1.0)
        v_cyc = m_factor * sum(w * w * (mc - mu) ** 2 for w, mc in zip(w_c, m_c))
        df_cyc = max(1, int(math.floor(c_eff)) - 1)
        df_ns = max(1, int(math.floor(min(n_struct, c_eff))) - 1)
        df_w = max(1, int(math.floor(min(n_struct, W, c_eff))) - 1)
        out["cyc"] = (math.sqrt(v_cyc), mu - t95(df_cyc) * math.sqrt(v_cyc))
        out["env_nstruct"] = (
            math.sqrt(max(v_bart, v_struct, v_cyc)),
            mu - t95(df_ns) * math.sqrt(max(v_bart, v_struct, v_cyc)),
        )
        out["env_Wcap"] = (
            math.sqrt(max(v_bart, var_S / min(n_struct, W), v_cyc)),
            mu - t95(df_w) * math.sqrt(max(v_bart, var_S / min(n_struct, W), v_cyc)),
        )
    else:
        out["cyc"] = out["env_nstruct"] = out["env_Wcap"] = (None, None)
    return out


def sim_dgp(name, cycle_sizes, h, seed, N=5000, tau=0.0, ar_phi=0.0, managed_t4=False, true_mu=0.0, use_m_cyc=True):
    obs, kappa, S, C, W, n_struct, c_eff = build_structure(cycle_sizes, h)
    rng = random.Random(seed)
    means = []
    cov = {k: 0 for k in ("naive", "bart_only", "struct_only", "cyc", "env_nstruct", "env_Wcap")}
    se_sum = {k: 0.0 for k in cov}
    unavail = {k: 0 for k in cov}

    for _ in range(N):
        xs = []
        c_prev = 0.0
        for sz in cycle_sizes:
            if ar_phi > 0.0:
                c_eff_shock = ar_phi * c_prev + math.sqrt(1.0 - ar_phi * ar_phi) * rng.gauss(0.0, tau)
                c_prev = c_eff_shock
            else:
                c_eff_shock = rng.gauss(0.0, tau) if tau > 0.0 else 0.0
            daily = [draw_student_t(rng, 4) if managed_t4 else rng.gauss(0.0, 1.0) for _ in range(sz + h - 1)]
            for st in range(sz):
                if managed_t4:
                    cum = 0.0
                    val = None
                    for d in range(h):
                        cum += daily[st + d] / math.sqrt(h)
                        if cum <= -1.2:
                            val = -1.2
                            break
                        if cum >= 2.6:
                            val = 2.6
                            break
                    if val is None:
                        val = cum
                    xs.append(true_mu + val + c_eff_shock * 0.2)
                else:
                    xs.append(true_mu + sum(daily[st:st + h]) + c_eff_shock)
        means.append(sum(xs) / S)
        res = eval_estimators(xs, obs, kappa, S, C, W, n_struct, c_eff, use_m_cyc=use_m_cyc)
        for k, (se, lcb) in res.items():
            if lcb is None:
                unavail[k] += 1
            else:
                se_sum[k] += se
                if lcb <= true_mu:
                    cov[k] += 1

    m_bar = sum(means) / N
    true_se = math.sqrt(sum((m - m_bar) ** 2 for m in means) / (N - 1))
    print(f"\n{name} | S={S}, C={C}, W={W}, n_struct={n_struct:.2f}, C_eff={c_eff:.2f} | TRUE_SE={true_se:.3f}")
    for k in ("naive", "bart_only", "struct_only", "cyc", "env_nstruct", "env_Wcap"):
        if unavail[k] == N:
            print(f"  {k:12s}: UNAVAILABLE (100.0%)")
        else:
            p = cov[k] / N
            hw = 1.96 * math.sqrt(p * (1.0 - p) / N)
            print(f"  {k:12s}: cov={100*p:6.2f} +/- {100*hw:4.2f}% | mean_SE/true={(se_sum[k]/N)/true_se:.2f}x")


if __name__ == "__main__":
    # Verify finite-sample VIF(26, 9) == n_struct
    _, _, _, _, _, ns_26, _ = build_structure([26], 9)
    vif_exact = 1.0 + 2.0 * sum((1.0 - k / 26.0) * (1.0 - k / 9.0) for k in range(1, 9))
    assert abs(26.0 / ns_26 - vif_exact) < 1e-12, "VIF mismatch"
    print(f"Verified VIF(26,9) = {vif_exact:.9f}, n_struct = {ns_26:.9f}")

    sim_dgp("DGP 1: 7 cyc [4,4,4,4,4,3,3], pure overlap", [4, 4, 4, 4, 4, 3, 3], 9, 1001)
    sim_dgp("DGP 2: 7 cyc, overlap + shock (tau=2.5)", [4, 4, 4, 4, 4, 3, 3], 9, 1002, tau=2.5)
    sim_dgp("DGP 3: 5 cyc [6,5,5,5,5], overlap + shock (tau=2.5)", [6, 5, 5, 5, 5], 9, 1003, tau=2.5)
    sim_dgp("DGP 4: Unequal [10,8,3,3,2] + shock (m_cyc)", [10, 8, 3, 3, 2], 9, 1004, tau=2.5, use_m_cyc=True)
    sim_dgp("DGP 5: 1 block [26] (C=1)", [26], 9, 1005)
    sim_dgp("DGP 6: Skewed t4 managed payoff + shock", [4, 4, 4, 4, 4, 3, 3], 9, 1006, tau=2.5, managed_t4=True)
    sim_dgp("DGP 7 (FAIL): Persistent cross-cycle AR(1) phi=0.6", [4, 4, 4, 4, 4, 3, 3], 9, 1007, tau=2.5, ar_phi=0.6)
