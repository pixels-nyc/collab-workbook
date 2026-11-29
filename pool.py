"""Multi-account Colab pooling & quota failover.

Lightweight routing layer over `pix colab -a <account>` profiles:
- rank accounts by CU balance (cached, never live-probed twice in a row)
- fail over on 503 / precondition-limit errors to the next eligible account
- parallel routing: coder (LLM :18000) on the richest account, creative
  (media :18188+) on the next — bypassing per-account concurrent GPU limits

No secrets are logged: balances are floats, tokens never leave _account_env.
"""

import re

FAILOVER_PATTERNS = (
    r"503", r"service unavailable", r"precondition", r"limit",
    r"quota exceeded", r"resource exhausted", r"no .*capacity",
    r"gpu.*unavailable",
)


def is_failover_error(text):
    """True when CLI output signals a retryable capacity/quota error."""
    t = (text or "").lower()
    return any(re.search(p, t) for p in FAILOVER_PATTERNS)


def rank_accounts(colab_mod, min_cu=0.0):
    """Return [{account, cu_balance, active_sessions, burn_cu_hr}] sorted by CU desc.

    Accounts with unknown (None) balance sort last; those below min_cu
    are marked eligible=False but still listed for visibility.
    """
    try:
        accounts = colab_mod._all_known_accounts()
    except Exception:
        accounts = []
    rows = []
    if not accounts:
        return rows

    import threading

    def _fetch(a, out, idx):
        a_arg = None if a == "default" else a
        try:
            cu = colab_mod.get_account_cu_balance(a_arg)
        except Exception:
            cu = None
        try:
            sessions = colab_mod._load_sessions(a_arg)
        except Exception:
            sessions = []
        burn = round(sum(colab_mod.CU_PER_HR.get(g, 0) for _, g in sessions), 2)
        out[idx] = {
            "account": a,
            "cu_balance": cu,
            "active_sessions": len(sessions),
            "burn_cu_hr": burn,
            "eligible": cu is None or cu >= min_cu,
        }

    out = [None] * len(accounts)
    threads = [
        threading.Thread(target=_fetch, args=(a, out, i), daemon=True)
        for i, a in enumerate(accounts)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=25)
    rows = [r for r in out if r is not None]
    rows.sort(key=lambda r: (r["cu_balance"] is None, -(r["cu_balance"] or 0)))
    return rows


def pick_account(colab_mod, min_cu=0.0, exclude=frozenset()):
    """Best eligible account not in `exclude`, or None when pool is dry."""
    for r in rank_accounts(colab_mod, min_cu=min_cu):
        if r["account"] in exclude:
            continue
        if r["eligible"]:
            return r["account"]
    return None


def route_parallel(colab_mod, min_cu=0.0):
    """Recommend {coder, creative} accounts for parallel sessions.

    Coder (LLM) takes the richest account; creative (media) takes the next
    richest idle-ish account so both GPUs bill concurrently.
    """
    ranked = [r for r in rank_accounts(colab_mod, min_cu=min_cu) if r["eligible"]]
    coder = ranked[0]["account"] if ranked else None
    creative = None
    for r in ranked[1:]:
        if r["account"] != coder:
            creative = r["account"]
            break
    if creative is None:
        creative = coder  # single-account fallback: time-share one VM
    return {"coder": coder, "creative": creative,
            "shared": coder == creative}


def run_with_failover(colab_mod, build_cmd, accounts, min_cu=0.0):
    """Run build_cmd(account) across ranked accounts; fail over on 503/quota.

    build_cmd(account_or_None) must raise SystemExit or return non-zero on
    failure. Returns (account, result). Raises SystemExit when pool is dry.
    """
    import sys
    ranked = [r for r in rank_accounts(colab_mod, min_cu=min_cu)
              if r["account"] in set(accounts)]
    last_err = "no eligible accounts in pool"
    for r in ranked:
        acct = None if r["account"] == "default" else r["account"]
        try:
            rc = build_cmd(acct)
            if rc is None or rc == 0:
                return acct, rc
            last_err = f"exit {rc}"
        except SystemExit as e:
            msg = str(e.code if isinstance(e.code, str) else "") or str(e)
            if is_failover_error(msg):
                last_err = msg
                continue
            raise
    sys.exit(f"error: colab pool exhausted ({last_err}). "
             f"Check `pixos colab quota --fresh` and --min-cu.")
