"""Robot inference credits: each robot has a balance; every task it runs (one policy inference
episode) costs credits. A robot that cannot pay for its next task is not given one until it is
topped up in Settings → Credits.

Factory file (optional):  "credits": {"per_task": 1, "default_balance": 500, "low_balance": 50}
Saved in:                 <data-dir>/credits.json
"""

from __future__ import annotations

import json
import time

DEFAULT_CREDITS = {"per_task": 1.0, "default_balance": 500.0, "low_balance": 50.0}
MAX_TOPUP = 1_000_000


def _number(value, name: str, low: float = 0.0, high: float = MAX_TOPUP) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be a number") from None
    if v != v or not low <= v <= high:
        raise ValueError(f"{name} must be between {low:g} and {high:g}")
    return round(v, 2)


class CreditsMixin:
    """Mixed into Factory. Needs self.lock, self.robots, self.data_dir, self.config, self._event, self._write_json."""

    def _init_credits(self) -> None:
        cfg = self.config.get("credits") or {}
        self.credit_settings = {k: float(cfg.get(k, v)) for k, v in DEFAULT_CREDITS.items()}
        self.credits: dict[str, dict] = {}
        self.credit_log: list[dict] = []
        path = self.data_dir / "credits.json" if self.data_dir else None
        if path and path.exists():
            try:
                saved = json.loads(path.read_text())
                self.credit_settings.update({k: float(v) for k, v in saved.get("settings", {}).items() if k in DEFAULT_CREDITS})
                self.credits = {k: dict(v) for k, v in saved.get("robots", {}).items()}
                self.credit_log = list(saved.get("log", []))[-300:]
            except (ValueError, OSError, AttributeError):
                pass

    def _save_credits(self) -> None:
        if self.data_dir:
            self._write_json(self.data_dir / "credits.json",
                             {"settings": self.credit_settings, "robots": self.credits, "log": self.credit_log[-300:]})

    def _account(self, robot_id: str) -> dict:
        acct = self.credits.get(robot_id)
        if acct is None:
            acct = self.credits[robot_id] = {"balance": self.credit_settings["default_balance"], "used": 0.0,
                                             "tasks": 0, "topped_up": 0.0}
        return acct

    def _ledger(self, robot_id: str, amount: float, reason: str) -> None:
        acct = self._account(robot_id)
        acct["balance"] = round(acct["balance"] + amount, 2)
        self.credit_log.append({"ts": round(time.time(), 1), "robot_id": robot_id, "amount": round(amount, 2),
                                "balance": acct["balance"], "reason": reason})
        del self.credit_log[:-300]

    def can_afford(self, robot_id: str) -> bool:
        return self._account(robot_id)["balance"] >= self.credit_settings["per_task"]

    def charge_task(self, robot_id: str, task_id: str) -> float:
        """One task = one inference episode. Returns what it cost. Called with self.lock held."""
        cost = self.credit_settings["per_task"]
        if cost <= 0:
            return 0.0
        acct = self._account(robot_id)
        acct["used"] = round(acct["used"] + cost, 2)
        acct["tasks"] += 1
        self._ledger(robot_id, -cost, f"inference for {task_id}")
        if acct["balance"] < cost:
            self._event("alert", f"{robot_id} is out of inference credits ({acct['balance']:g} left). "
                                 "Top it up in Settings → Credits to give it more tasks.", robot_id=robot_id)
        elif acct["balance"] <= self.credit_settings["low_balance"]:
            self._alert(f"credits-low:{robot_id}", f"{robot_id} is low on inference credits ({acct['balance']:g} left).",
                        repeat_s=1800)
        self._save_credits()
        return cost

    def top_up(self, robot_id: str, body: dict) -> dict:
        """{"add": n} adds credits; {"balance": n} sets the balance."""
        with self.lock:
            if robot_id != "*" and robot_id not in self.robots:
                raise KeyError(robot_id)
            targets = list(self.robots) if robot_id == "*" else [robot_id]
            for rid in targets:
                acct = self._account(rid)
                if body.get("balance") is not None:
                    new = _number(body["balance"], "balance")
                    self._ledger(rid, new - acct["balance"], "balance set by an operator")
                else:
                    amount = _number(body.get("add"), "add", 0.01)
                    acct["topped_up"] = round(acct["topped_up"] + amount, 2)
                    self._ledger(rid, amount, "top-up")
            self._save_credits()
            who = "every robot" if robot_id == "*" else robot_id
            what = f"set to {_number(body['balance'], 'balance'):g}" if body.get("balance") is not None else f"+{_number(body.get('add'), 'add', 0.01):g}"
            self._event("config", f"Inference credits for {who}: {what}")
            return self.credits_view()

    def update_credit_settings(self, body: dict) -> dict:
        with self.lock:
            for key in DEFAULT_CREDITS:
                if body.get(key) is not None:
                    self.credit_settings[key] = _number(body[key], key, 0, MAX_TOPUP)
            self._save_credits()
            self._event("config", "Credit settings: " + ", ".join(f"{k.replace('_', ' ')} {v:g}" for k, v in self.credit_settings.items()))
            return self.credits_view()

    def credits_view(self) -> dict:
        with self.lock:
            day = time.time() - 86400
            robots = {}
            for rid in self.robots:
                acct = self._account(rid)
                robots[rid] = dict(acct, used_24h=round(-sum(e["amount"] for e in self.credit_log
                                                             if e["robot_id"] == rid and e["ts"] >= day and e["reason"].startswith("inference")), 2),
                                   can_run=acct["balance"] >= self.credit_settings["per_task"])
            return {"settings": dict(self.credit_settings), "robots": robots, "log": list(reversed(self.credit_log[-60:]))}
