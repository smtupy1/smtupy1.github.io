#!/usr/bin/env python3
"""
Command-line tools for auditing and cleaning up a Monarch Money budget.

  python monarch_cli.py login
  python monarch_cli.py whoami
  python monarch_cli.py categories
  python monarch_cli.py audit --months 6
  python monarch_cli.py export-transactions --months 6 -o txns.csv
  python monarch_cli.py set-budget --category-id <id> --amount 250
  python monarch_cli.py delete-category --category-id <id> --move-to <id>

Nothing writes to Monarch unless you use a write command, and the write
commands ask for confirmation unless you pass --yes.
"""

from __future__ import annotations

import argparse
import calendar
import csv
import getpass
import sys
from collections import defaultdict
from datetime import date
from typing import Any, Dict, List, Optional, Tuple

from monarch_client import MFARequired, MonarchClient, MonarchError


# ---------- date helpers ----------

def month_start(d: date) -> date:
    return d.replace(day=1)


def add_months(d: date, delta: int) -> date:
    month_index = d.year * 12 + (d.month - 1) + delta
    year, month = divmod(month_index, 12)
    month += 1
    day = min(d.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def month_end(d: date) -> date:
    return d.replace(day=calendar.monthrange(d.year, d.month)[1])


def window(months: int) -> Tuple[date, date]:
    """The last `months` complete-ish months, ending with the current month."""
    end = month_end(date.today())
    start = month_start(add_months(date.today(), -(months - 1)))
    return start, end


# ---------- client bootstrap ----------

def connect(args: argparse.Namespace) -> MonarchClient:
    client = MonarchClient(session_file=args.session_file)
    if not client.load_session():
        sys.exit(
            "No saved session. Run `python monarch_cli.py login` first "
            "(or set MONARCH_TOKEN)."
        )
    return client


def cmd_login(args: argparse.Namespace) -> None:
    client = MonarchClient(session_file=args.session_file)

    email = args.email or input("Monarch email: ").strip()
    password = args.password or getpass.getpass("Monarch password: ")

    try:
        client.login(
            email, password, mfa_code=args.mfa_code, totp_secret=args.totp_secret
        )
    except MFARequired as exc:
        print(f"Monarch wants a second factor. Server said: {exc.detail}")
        code = input("Enter the code (authenticator app or emailed code): ").strip()
        client.login(email, password, mfa_code=code)

    client.save_session()
    print(f"Logged in. Token saved to {client.session_file} (mode 600).")
    print("Tip: `export MONARCH_TOKEN=...` also works if you'd rather not store it.")


def cmd_whoami(args: argparse.Namespace) -> None:
    client = connect(args)
    me = client.get_me()
    print(f"{me.get('name')} <{me.get('email')}>  (id {me.get('id')})")

    accounts = [a for a in client.get_accounts() if not a.get("isHidden")]
    print(f"\n{len(accounts)} visible accounts:")
    for a in sorted(accounts, key=lambda x: -abs(x.get("currentBalance") or 0)):
        bal = a.get("currentBalance") or 0
        print(f"  {a['displayName']:<40} {bal:>14,.2f}  ({a['type']['display']})")


def cmd_categories(args: argparse.Namespace) -> None:
    client = connect(args)
    cats = client.get_categories()
    by_group: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for c in cats:
        by_group[(c.get("group") or {}).get("name") or "(no group)"].append(c)

    print(f"{len(cats)} categories in {len(by_group)} groups\n")
    for group in sorted(by_group):
        print(f"{group}")
        for c in sorted(by_group[group], key=lambda x: x.get("order") or 0):
            flags = []
            if c.get("isSystemCategory"):
                flags.append("system")
            if c.get("isDisabled"):
                flags.append("disabled")
            suffix = f"  [{', '.join(flags)}]" if flags else ""
            print(f"    {c['name']:<36} {c['id']}{suffix}")
        print()


# ---------- the audit ----------

def cmd_audit(args: argparse.Namespace) -> None:
    client = connect(args)
    start, end = window(args.months)
    print(f"Auditing {start} .. {end} ({args.months} months)\n")

    categories = client.get_categories()
    cat_by_id = {c["id"]: c for c in categories}

    print("Fetching transactions...", file=sys.stderr)
    txns = client.get_transactions(
        start_date=start.isoformat(), end_date=end.isoformat()
    )
    print(f"  {len(txns)} transactions\n", file=sys.stderr)

    # Spend and counts per category. Monarch reports expenses as negatives.
    spend: Dict[str, float] = defaultdict(float)
    counts: Dict[str, int] = defaultdict(int)
    uncategorized: List[Dict[str, Any]] = []
    needs_review: List[Dict[str, Any]] = []

    for t in txns:
        if t.get("hideFromReports"):
            continue
        cat = t.get("category") or {}
        cid = cat.get("id")
        name = (cat.get("name") or "").strip().lower()
        if not cid or name in ("uncategorized", ""):
            uncategorized.append(t)
        if cid:
            counts[cid] += 1
            spend[cid] += t.get("amount") or 0.0
        if t.get("needsReview"):
            needs_review.append(t)

    print("Fetching budgets...", file=sys.stderr)
    budget_data = client.get_budgets(start.isoformat(), end.isoformat())
    planned: Dict[str, float] = {}
    for entry in budget_data.get("monthlyAmountsByCategory") or []:
        cid = (entry.get("category") or {}).get("id")
        if not cid:
            continue
        amounts = [
            m.get("plannedCashFlowAmount") or 0.0
            for m in entry.get("monthlyAmounts") or []
        ]
        # Latest non-zero planned amount is the budget that's actually in force.
        current = next((a for a in reversed(amounts) if a), 0.0)
        planned[cid] = current

    def line(c: Dict[str, Any]) -> str:
        group = (c.get("group") or {}).get("name") or "(no group)"
        return f"{group} / {c['name']}"

    # --- 1. dead categories: no activity, no budget ---
    dead = [
        c
        for c in categories
        if not c.get("isSystemCategory")
        and counts.get(c["id"], 0) == 0
        and not planned.get(c["id"])
    ]

    print("=" * 72)
    print(f"1. UNUSED CATEGORIES  ({len(dead)})")
    print("   No transactions and no budget in the window -- safe to delete.")
    print("=" * 72)
    for c in sorted(dead, key=line):
        print(f"   {line(c):<52} {c['id']}")
    if not dead:
        print("   (none)")

    # --- 2. budgeted but unused ---
    ghost = [
        c
        for c in categories
        if planned.get(c["id"]) and counts.get(c["id"], 0) == 0
    ]
    print()
    print("=" * 72)
    print(f"2. BUDGETED BUT UNUSED  ({len(ghost)})")
    print("   Money is set aside every month for something you never spend on.")
    print("=" * 72)
    for c in sorted(ghost, key=line):
        print(f"   {line(c):<52} budget {abs(planned[c['id']]):>10,.2f}   {c['id']}")
    if not ghost:
        print("   (none)")

    # --- 3. spending with no budget ---
    unbudgeted = [
        c
        for c in categories
        if counts.get(c["id"], 0) > 0
        and not c.get("isSystemCategory")
        and not planned.get(c["id"])
        and spend.get(c["id"], 0) < 0
    ]
    print()
    print("=" * 72)
    print(f"3. SPENDING WITH NO BUDGET  ({len(unbudgeted)})")
    print("   Real outflow that your plan doesn't account for.")
    print("=" * 72)
    for c in sorted(unbudgeted, key=lambda x: spend.get(x["id"], 0)):
        total = abs(spend[c["id"]])
        print(
            f"   {line(c):<44} {total:>12,.2f} total "
            f"{total / args.months:>10,.2f}/mo  ({counts[c['id']]} txns)"
        )
    if not unbudgeted:
        print("   (none)")

    # --- 4. chronic overspend ---
    over: List[Tuple[Dict[str, Any], float, float]] = []
    for c in categories:
        budget = planned.get(c["id"])
        if not budget:
            continue
        monthly_actual = abs(spend.get(c["id"], 0.0)) / args.months
        if monthly_actual > abs(budget) * 1.15:
            over.append((c, abs(budget), monthly_actual))
    print()
    print("=" * 72)
    print(f"4. BUDGETS THAT DON'T MATCH REALITY  ({len(over)})")
    print("   Average monthly spend exceeds the budget by >15%.")
    print("=" * 72)
    for c, budget, actual in sorted(over, key=lambda x: x[1] - x[2]):
        print(
            f"   {line(c):<44} budget {budget:>9,.2f}  actual {actual:>9,.2f}/mo "
            f"(+{actual - budget:,.2f})"
        )
    if not over:
        print("   (none)")

    # --- 5. near-duplicate names ---
    seen: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for c in categories:
        key = "".join(ch for ch in c["name"].lower() if ch.isalnum())
        seen[key].append(c)
    dupes = {k: v for k, v in seen.items() if len(v) > 1}
    print()
    print("=" * 72)
    print(f"5. POSSIBLE DUPLICATE CATEGORIES  ({len(dupes)})")
    print("=" * 72)
    for _, group in sorted(dupes.items()):
        print(f"   {' | '.join(line(c) for c in group)}")
        for c in group:
            print(f"       {c['name']:<32} {c['id']}  ({counts.get(c['id'], 0)} txns)")
    if not dupes:
        print("   (none)")

    # --- 6. loose ends ---
    print()
    print("=" * 72)
    print("6. LOOSE ENDS")
    print("=" * 72)
    print(f"   Uncategorized transactions: {len(uncategorized)}")
    print(f"   Flagged needs-review:       {len(needs_review)}")
    if uncategorized:
        print("\n   Largest uncategorized:")
        for t in sorted(uncategorized, key=lambda x: abs(x.get("amount") or 0))[-10:][::-1]:
            merchant = (t.get("merchant") or {}).get("name") or t.get("plaidName") or "?"
            print(f"     {t['date']}  {t['amount']:>11,.2f}  {merchant[:40]:<40} {t['id']}")

    print()
    print("Next steps: `delete-category --category-id <id> [--move-to <id>]`")
    print("            `set-budget --category-id <id> --amount <n>`")


def cmd_export(args: argparse.Namespace) -> None:
    client = connect(args)
    start, end = window(args.months)
    rows = client.get_transactions(
        start_date=start.isoformat(), end_date=end.isoformat()
    )

    fields = [
        "id", "date", "amount", "merchant", "category", "category_id",
        "account", "notes", "pending", "needsReview", "hideFromReports",
    ]
    out = open(args.output, "w", newline="") if args.output else sys.stdout
    try:
        writer = csv.DictWriter(out, fieldnames=fields)
        writer.writeheader()
        for t in rows:
            writer.writerow(
                {
                    "id": t["id"],
                    "date": t["date"],
                    "amount": t["amount"],
                    "merchant": (t.get("merchant") or {}).get("name", ""),
                    "category": (t.get("category") or {}).get("name", ""),
                    "category_id": (t.get("category") or {}).get("id", ""),
                    "account": (t.get("account") or {}).get("displayName", ""),
                    "notes": t.get("notes") or "",
                    "pending": t.get("pending"),
                    "needsReview": t.get("needsReview"),
                    "hideFromReports": t.get("hideFromReports"),
                }
            )
    finally:
        if args.output:
            out.close()
            print(f"Wrote {len(rows)} transactions to {args.output}", file=sys.stderr)


# ---------- writes ----------

def confirm(prompt: str, assume_yes: bool) -> bool:
    if assume_yes:
        return True
    return input(f"{prompt} [y/N] ").strip().lower() in ("y", "yes")


def cmd_set_budget(args: argparse.Namespace) -> None:
    client = connect(args)
    target = args.category_id or args.category_group_id
    if not confirm(
        f"Set budget for {target} to {args.amount:,.2f}"
        f"{' (and all future months)' if args.apply_to_future else ''}?",
        args.yes,
    ):
        sys.exit("Aborted.")
    client.set_budget_amount(
        amount=args.amount,
        category_id=args.category_id,
        category_group_id=args.category_group_id,
        start_date=args.start_date,
        apply_to_future=args.apply_to_future,
    )
    print("Budget updated.")


def cmd_delete_category(args: argparse.Namespace) -> None:
    client = connect(args)
    cats = {c["id"]: c for c in client.get_categories()}
    target = cats.get(args.category_id)
    if not target:
        sys.exit(f"No category with id {args.category_id}")

    dest = cats.get(args.move_to) if args.move_to else None
    if args.move_to and not dest:
        sys.exit(f"No destination category with id {args.move_to}")

    where = f"moving its transactions to '{dest['name']}'" if dest else (
        "leaving its transactions UNCATEGORIZED"
    )
    if not confirm(f"Delete category '{target['name']}', {where}?", args.yes):
        sys.exit("Aborted.")

    client.delete_category(args.category_id, args.move_to)
    print(f"Deleted '{target['name']}'.")


def cmd_recategorize(args: argparse.Namespace) -> None:
    """Bulk-move every transaction from one category to another."""
    client = connect(args)
    cats = {c["id"]: c for c in client.get_categories()}
    src, dst = cats.get(args.from_category), cats.get(args.to_category)
    if not src:
        sys.exit(f"No category with id {args.from_category}")
    if not dst:
        sys.exit(f"No category with id {args.to_category}")

    start, end = window(args.months)
    txns = client.get_transactions(
        start_date=start.isoformat(),
        end_date=end.isoformat(),
        categories=[args.from_category],
    )
    if not txns:
        sys.exit(f"No transactions in '{src['name']}' for the window.")

    if not confirm(
        f"Move {len(txns)} transactions from '{src['name']}' to '{dst['name']}'?",
        args.yes,
    ):
        sys.exit("Aborted.")

    for i, t in enumerate(txns, 1):
        client.update_transaction(t["id"], category_id=args.to_category)
        print(f"  [{i}/{len(txns)}] {t['date']} {t['amount']:>10,.2f}", file=sys.stderr)
    print(f"Moved {len(txns)} transactions.")


# ---------- wiring ----------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument(
        "--session-file",
        default=str(MonarchClient().session_file),
        help="Where the auth token is cached.",
    )
    sub = p.add_subparsers(dest="command", required=True)

    sp = sub.add_parser("login", help="Authenticate and cache a token.")
    sp.add_argument("--email")
    sp.add_argument("--password", help="Prompted for if omitted (preferred).")
    sp.add_argument("--mfa-code", help="One-time code from your app or email.")
    sp.add_argument("--totp-secret", help="TOTP seed, for unattended logins.")
    sp.set_defaults(func=cmd_login)

    sp = sub.add_parser("whoami", help="Show the logged-in user and accounts.")
    sp.set_defaults(func=cmd_whoami)

    sp = sub.add_parser("categories", help="List categories with their IDs.")
    sp.set_defaults(func=cmd_categories)

    sp = sub.add_parser("audit", help="Budget cleanup report. Read-only.")
    sp.add_argument("--months", type=int, default=6)
    sp.set_defaults(func=cmd_audit)

    sp = sub.add_parser("export-transactions", help="Dump transactions to CSV.")
    sp.add_argument("--months", type=int, default=6)
    sp.add_argument("-o", "--output")
    sp.set_defaults(func=cmd_export)

    sp = sub.add_parser("set-budget", help="Set a monthly budget amount.")
    g = sp.add_mutually_exclusive_group(required=True)
    g.add_argument("--category-id")
    g.add_argument("--category-group-id")
    sp.add_argument("--amount", type=float, required=True)
    sp.add_argument("--start-date", help="YYYY-MM-01; defaults to this month.")
    sp.add_argument("--apply-to-future", action="store_true")
    sp.add_argument("--yes", action="store_true")
    sp.set_defaults(func=cmd_set_budget)

    sp = sub.add_parser("delete-category", help="Delete a category.")
    sp.add_argument("--category-id", required=True)
    sp.add_argument("--move-to", help="Reassign its transactions here first.")
    sp.add_argument("--yes", action="store_true")
    sp.set_defaults(func=cmd_delete_category)

    sp = sub.add_parser("recategorize", help="Bulk-move transactions between categories.")
    sp.add_argument("--from-category", required=True)
    sp.add_argument("--to-category", required=True)
    sp.add_argument("--months", type=int, default=12)
    sp.add_argument("--yes", action="store_true")
    sp.set_defaults(func=cmd_recategorize)

    return p


def main() -> None:
    args = build_parser().parse_args()
    try:
        args.func(args)
    except MonarchError as exc:
        sys.exit(f"Error: {exc}")
    except KeyboardInterrupt:
        sys.exit("\nInterrupted.")


if __name__ == "__main__":
    main()
