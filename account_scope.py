"""Strict per-account Colab OAuth scoping, lease locking, and preflight doctor.

Every Colab account gets an isolated root under ~/.config/pix/colab/<slug>/ so
sessions.json, keyring_pass.cfg, ssh_config, cost_ledger.json, and lease locks
never bleed across accounts. 100% Python stdlib.
"""
from __future__ import annotations

import json
import os
import re
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

_REPO_POLICY = Path(__file__).resolve().parents[3] / "config" / "runtimes" / "accounts.json"
_DEFAULT_PIX_DIR = Path.home() / ".config" / "pix"


def account_slug(email: str) -> str:
    """Sanitize an email into a filesystem- and OpenSSH-safe identifier."""
    return re.sub(r"[^a-zA-Z0-9_-]+", "_", email.strip().lower()).strip("_")


def _read_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _atomic_write_json(path: Path, payload: dict[str, Any], mode: Optional[int] = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}.{uuid.uuid4().hex[:6]}")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if mode is not None:
        os.chmod(tmp, mode)
    os.replace(tmp, path)


@dataclass
class AccountScope:
    email: str
    slug: str
    root: Path
    policy: dict[str, Any]

    @property
    def sessions_file(self) -> Path:
        return self.root / "sessions.json"

    @property
    def keyring_file(self) -> Path:
        return self.root / "keyring_pass.cfg"

    @property
    def ssh_config(self) -> Path:
        return self.root / "ssh_config"

    @property
    def cost_ledger(self) -> Path:
        return self.root / "cost_ledger.json"

    @property
    def leases_dir(self) -> Path:
        return self.root / "leases"

    def ensure_dirs(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self.leases_dir.mkdir(parents=True, exist_ok=True)

    def scoped_env(self) -> dict[str, str]:
        """Return env vars isolating colab CLI calls strictly to this account."""
        env = os.environ.copy()
        env["PIXOS_COLAB_ACCOUNT"] = self.email
        env["PIXOS_COLAB_SCOPE_DIR"] = str(self.root)
        env["PIXOS_COLAB_SESSIONS"] = str(self.sessions_file)
        env["PIXOS_COLAB_KEYRING"] = str(self.keyring_file)
        return env


@dataclass
class AccountLease:
    lease_id: str
    scope: AccountScope
    service: str
    tier: str
    lease_path: Path
    expires_at: float

    def release(self) -> None:
        try:
            self.lease_path.unlink(missing_ok=True)
        except Exception:
            pass


def load_account_policies(
    *,
    pix_dir: Path = _DEFAULT_PIX_DIR,
    repo_policy_path: Path = _REPO_POLICY,
) -> tuple[dict[str, dict[str, Any]], dict[str, int]]:
    """Merge repo defaults, ~/.config/pix/accounts.json, and keys.json accounts."""
    base = _read_json(repo_policy_path)
    user = _read_json(pix_dir / "accounts.json")
    keys = _read_json(pix_dir / "keys.json")

    defaults = dict(base.get("defaults", {}))
    defaults.update(user.get("defaults", {}))
    role_prio = dict(base.get("role_priority", {"primary": 0, "overflow": 1, "eval": 2, "disabled": 99}))
    role_prio.update(user.get("role_priority", {}))

    emails: set[str] = set()
    emails.update(base.get("accounts", {}).keys())
    emails.update(user.get("accounts", {}).keys())
    for email, entry in (keys.get("accounts") or {}).items():
        if isinstance(entry, dict) and entry.get("colab"):
            emails.add(email)

    merged: dict[str, dict[str, Any]] = {}
    for email in sorted(emails):
        cfg = dict(defaults)
        cfg.update(base.get("accounts", {}).get(email, {}))
        cfg.update(user.get("accounts", {}).get(email, {}))
        merged[email] = cfg
    return merged, role_prio


def _colab_key_for(email: str, pix_dir: Path) -> Optional[str]:
    keys = _read_json(pix_dir / "keys.json")
    entry = (keys.get("accounts") or {}).get(email) or {}
    colab = entry.get("colab") if isinstance(entry, dict) else None
    if isinstance(colab, dict):
        val = colab.get("key") or colab.get("refresh_token") or colab.get("token")
        return str(val) if val else None
    return str(colab) if colab else None


def hydrate_keyring(scope: AccountScope, *, pix_dir: Path = _DEFAULT_PIX_DIR) -> bool:
    """Ensure scope.keyring_file is populated from keys.json with 0600 perms."""
    token = _colab_key_for(scope.email, pix_dir)
    if not token:
        return False
    scope.ensure_dirs()
    content = f"[colab]\naccount = {scope.email}\nkey = {token}\n"
    tmp = scope.keyring_file.with_suffix(".cfg.tmp")
    tmp.write_text(content, encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, scope.keyring_file)
    return True


def _prune_and_list_leases(scope: AccountScope, now: Optional[float] = None) -> tuple[list[dict], int]:
    now = now or time.time()
    if not scope.leases_dir.exists():
        return [], 0
    active: list[dict] = []
    pruned = 0
    for lf in sorted(scope.leases_dir.glob("*.json")):
        data = _read_json(lf)
        exp = float(data.get("expires_at", 0.0))
        if exp <= now:
            lf.unlink(missing_ok=True)
            pruned += 1
        else:
            active.append(data)
    return active, pruned


def _daily_cu_used(scope: AccountScope, today_utc: Optional[str] = None) -> float:
    today = today_utc or time.strftime("%Y-%m-%d", time.gmtime())
    ledger = _read_json(scope.cost_ledger)
    days = ledger.get("days") if isinstance(ledger.get("days"), dict) else {}
    return float(days.get(today, 0.0))


def get_scope(
    email: str,
    *,
    pix_dir: Path = _DEFAULT_PIX_DIR,
    repo_policy_path: Path = _REPO_POLICY,
) -> AccountScope:
    policies, _ = load_account_policies(pix_dir=pix_dir, repo_policy_path=repo_policy_path)
    pol = policies.get(email, {})
    slug = account_slug(email)
    return AccountScope(email=email, slug=slug, root=pix_dir / "colab" / slug, policy=pol)


def doctor_accounts(
    *,
    pix_dir: Path = _DEFAULT_PIX_DIR,
    repo_policy_path: Path = _REPO_POLICY,
    hydrate: bool = True,
) -> dict[str, Any]:
    """0-CU preflight check across all configured/discovered Colab accounts."""
    policies, role_prio = load_account_policies(pix_dir=pix_dir, repo_policy_path=repo_policy_path)
    reports: list[dict[str, Any]] = []
    for email, pol in policies.items():
        scope = AccountScope(email=email, slug=account_slug(email), root=pix_dir / "colab" / account_slug(email), policy=pol)
        has_key = _colab_key_for(email, pix_dir) is not None
        hydrated = hydrate_keyring(scope, pix_dir=pix_dir) if (hydrate and has_key) else scope.keyring_file.exists()
        active_leases, pruned = _prune_and_list_leases(scope)
        daily_used = _daily_cu_used(scope)
        daily_cap = float(pol.get("daily_cu_cap", 10.0))
        max_sess = int(pol.get("max_concurrent_sessions", 1))
        role = str(pol.get("role", "overflow"))

        issues: list[str] = []
        if role == "disabled":
            issues.append("account_disabled")
        if not has_key:
            issues.append("missing_colab_key_in_keys_json")
        if daily_used >= daily_cap:
            issues.append(f"daily_cu_cap_reached ({daily_used:.2f}/{daily_cap:.2f})")
        if len(active_leases) >= max_sess:
            issues.append(f"max_concurrent_sessions_reached ({len(active_leases)}/{max_sess})")

        reports.append({
            "email": email,
            "slug": scope.slug,
            "role": role,
            "priority": role_prio.get(role, 50),
            "scope_dir": str(scope.root),
            "keys_present": has_key,
            "keyring_hydrated": hydrated,
            "active_leases": len(active_leases),
            "stale_leases_pruned": pruned,
            "daily_cu_used": round(daily_used, 4),
            "daily_cu_remaining": round(max(0.0, daily_cap - daily_used), 4),
            "allowed_tiers": list(pol.get("allowed_tiers", ["T4", "L4", "A100"])),
            "workloads": list(pol.get("workloads", ["llm", "creative", "eval"])),
            "eligible_now": len(issues) == 0,
            "issues": issues,
        })

    reports.sort(key=lambda r: (r["priority"], r["active_leases"], r["daily_cu_used"], r["email"]))
    return {
        "ok": any(r["eligible_now"] for r in reports),
        "eligible_count": sum(1 for r in reports if r["eligible_now"]),
        "accounts": reports,
    }


def acquire_account_lease(
    service: str,
    *,
    tier: str = "T4",
    preferred_email: Optional[str] = None,
    workload: Optional[str] = None,
    pix_dir: Path = _DEFAULT_PIX_DIR,
    repo_policy_path: Path = _REPO_POLICY,
) -> AccountLease:
    """Pick the healthiest eligible account, hydrate its keyring, and write a TTL lease."""
    doc = doctor_accounts(pix_dir=pix_dir, repo_policy_path=repo_policy_path, hydrate=True)
    candidates = [
        a for a in doc["accounts"]
        if a["eligible_now"] and tier in a["allowed_tiers"]
        and (preferred_email is None or a["email"] == preferred_email)
        and (workload is None or workload in a.get("workloads", ["llm", "creative", "eval"]))
    ]
    if not candidates:
        reasons = {a["email"]: a["issues"] or [f"tier_{tier}_disallowed"] for a in doc["accounts"]}
        raise RuntimeError(f"No eligible Colab account for service={service} tier={tier}: {reasons}")

    chosen = candidates[0]
    scope = get_scope(chosen["email"], pix_dir=pix_dir, repo_policy_path=repo_policy_path)
    scope.ensure_dirs()
    lease_id = f"{service}-{uuid.uuid4().hex[:8]}"
    ttl_s = float(scope.policy.get("lease_ttl_s", 3600))
    expires_at = time.time() + ttl_s
    lease_path = scope.leases_dir / f"{lease_id}.json"
    _atomic_write_json(lease_path, {
        "lease_id": lease_id,
        "email": scope.email,
        "service": service,
        "tier": tier,
        "pid": os.getpid(),
        "acquired_at": round(time.time(), 3),
        "expires_at": round(expires_at, 3),
    })
    return AccountLease(
        lease_id=lease_id,
        scope=scope,
        service=service,
        tier=tier,
        lease_path=lease_path,
        expires_at=expires_at,
    )
