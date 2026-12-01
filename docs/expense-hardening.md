# Expense hardening: privacy, approvals, month-end, partners, overview

Branch `fix/expense-privacy-accounting`, started from `main` at `f0da664`.
`EXPENSES_ENABLED` still defaults to off (`app/config.py`). Nothing here changes Render or Backblaze.

## Database changes (automatic, safe to rerun)

`db.init()` runs `finance.init_schema()` on start-up, as before. Every statement is
`CREATE ... IF NOT EXISTS` or an `ALTER TABLE ... ADD COLUMN` that is skipped when the column exists.

| Change | Purpose | Existing rows |
|---|---|---|
| new table `exp_recurring_issues` | recurring occurrences that could not become a draft, with the reason | none touched |
| new table `exp_post_tokens` | one token per payment form, so a double click or retry posts once | none touched |
| `exp_companies.ownership TEXT NOT NULL DEFAULT ''` | `joint_50_50` when the owner marks a company as jointly owned | all stay `''` (as set up) |
| `exp_reconciliations.shares TEXT` (NULL allowed) | partner shares in whole fils, fixed when figures are agreed | stay NULL; shown exactly as before |

No existing financial figure, history entry, receipt or allocation is rewritten. The history
hash chain is unchanged (test `test_upgrade_of_a_populated_expense_database_keeps_figures`
upgrades a populated copy twice and compares totals and the last history hash).

## Rolling back

1. Redeploy the previous commit (`f0da664`, the current `main`) on Render. No database step is needed.
2. The old code ignores the two new tables and two new columns. All its inserts name their columns,
   so the extra columns do no harm.
3. After a rollback, figures agreed after this change are shown with the old rounding (each share
   rounded down, so AED 100.01 would show 50.00 + 50.00 again). Nothing stored is lost; redeploying
   this change shows the stored shares again.
4. Restoring the database from the GitHub backup is not needed for a rollback. Use it only if data
   itself was damaged.

## Two-branch staging checklist

Use the paused test service or a local run with `EXPENSES_ENABLED=1`, synthetic data only.

1. Owner: one company, branches A and B. Invite manager A (branch A), manager B (branch B),
   accountant AB (both), accountant A (A only), and a payroll accountant.
2. Owner enters a shared invoice AED 1,000 for A and B. Manager A sees AED 500 only, no receipt link,
   no reviewer comments; the same for manager B. Accountant AB opens the receipt.
3. Accountant A tries to approve it: refused. Accountant AB returns it with a reason.
4. Manager with A+B corrects it: an empty or one-word note is refused; a real note is accepted.
   Both receipt versions open for the reviewer.
5. Manager A enters the same supplier and amount as a B-only expense: generic duplicate warning,
   no B reference shown.
6. Payroll expense on branch A: invisible to manager A and accountant A in lists, links, receipts and exports.
7. Close the month. Try a backdated advance and a reimbursement dated in it: refused. Owner reopens
   with a reason, records it, closes again: the month-end log lists the advance.
8. Personal purchase AED 250: press "Record reimbursement" twice quickly. Only AED 250 is recorded.
9. Partners: mark the company "Jointly owned 50/50", add two 50% partners, record AED 100.01:
   shares 50.01 and 50.00.
10. Sales vs expenses: tick branch A, then A+B, then the company. Download Excel and PDF each time and
    compare the three figures with the screen.
11. Recurring rent due in a closed month: it appears under "Could not be made" with the reason;
    Retry after reopening makes the draft.
12. Activity log: search for an expense reference; open an older page.

Checks that genuinely need staging or production: real Backblaze receipt links on the new receipt
rules (signed links are only issued after the new full-access check), real Square data where
"other" payment types exist, email delivery of owner alerts from the real mail sender, and the
scheduler making recurring drafts on Render's clock and time zone.
