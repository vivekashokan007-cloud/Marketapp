/* Per-scenario kernels. Python owns the buffers, dates, model policy and budget.
 * Keep binary64 operations in b558 order, with contraction disabled at build time. */
#include <math.h>
#include <stddef.h>

int mr_bnf_grid(size_t n, const double *path, const double *taus, const double *dfs,
                double forward, double strike, double iv, double floor_iv, int call,
                double *out) {
    const double root2 = sqrt(2.0);
    int floors = 0;
    for (size_t i = 0; i < n; ++i) {
        const double f = forward * exp(path[2 * i]);
        double sigma = iv + path[2 * i + 1];
        if (sigma < floor_iv) {
            sigma = floor_iv;
            ++floors;
        }
        if (!(f > 0.0 && isfinite(f) && sigma > 0.0 && isfinite(sigma))) return -1;
        const double st = sigma * sqrt(taus[i]);
        const double ratio = f / strike;
        if (!(st > 0.0 && ratio > 0.0)) return -1;
        const double d1 = (log(ratio) + 0.5 * st * st) / st;
        const double d2 = d1 - st;
        if (call) {
            out[i] = dfs[i] * (f * (0.5 * erfc(-d1 / root2)) - strike * (0.5 * erfc(-d2 / root2)));
        } else {
            out[i] = dfs[i] * (strike * (0.5 * erfc(d2 / root2)) - f * (0.5 * erfc(d1 / root2)));
        }
        if (!isfinite(out[i])) return -1;
    }
    return floors;
}

static double exit_fee(double sell, double buy, double units, const double *r) {
    const double sell_r = sell * units;
    const double buy_r = buy * units;
    const double turnover = sell_r + buy_r;
    const double exchange = turnover * r[1];
    const double ipft = turnover * r[2];
    const double gst = (r[0] + exchange + ipft) * r[3];
    return r[0] + exchange + ipft + gst + sell_r * r[4] + buy_r * r[5] + turnover * r[6];
}

/* Rates are seven canonical dated values for each tick. With one leg row1 is
 * NULL. stats returns maxima for the structural loss calculation. exit_fees
 * is an optional output used for direct bit-for-bit audit of every fee. */
int mr_bnf_net(size_t n, const double *row0, int long0, double hc0, double entry0,
               const double *row1, int long1, double hc1, double entry1,
               double units, double entry_fee, const double *rates, double *out,
               double *stats, double *exit_fees) {
    double max_sell = 0., max_buy = 0.;
    for (size_t i = 0; i < n; ++i) {
        double sell = 0., buy = 0., cash = 0.;
        for (int j = 0; j < (row1 ? 2 : 1); ++j) {
            const double model = j ? row1[i] : row0[i];
            const double hc = j ? hc1 : hc0;
            const double entry = j ? entry1 : entry0;
            if (j ? long1 : long0) {
                double px = model - hc;
                if (px < 0.) px = 0.;
                sell += px;
                cash += px - entry;
            } else {
                const double px = model + hc;
                buy += px;
                cash += entry - px;
            }
        }
        if (sell > max_sell) max_sell = sell;
        if (buy > max_buy) max_buy = buy;
        if (!isfinite(sell) || !isfinite(buy) || sell < 0. || buy < 0.) return -1;
        const double fee = (sell + buy > 0.) ? exit_fee(sell, buy, units, rates + i * 7) : 0.;
        out[i] = units * cash - entry_fee - fee;
        if (!isfinite(out[i])) return -1;
        if (exit_fees) exit_fees[i] = fee;
    }
    stats[0] = max_sell;
    stats[1] = max_buy;
    return 0;
}
