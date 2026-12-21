"""The monthly finance review: the treasurer's monthly look at the association's money.

A management company sends the board a monthly financial report (a PDF: cash balances, the
budget comparison, deposits, checks, journal entries, receivables, bank statements and
reconciliations, often scanned). When one reaches the inbox from a board member or
management, the portal keeps it (intake), Hunter reads its figures (extract), the code
maps the spending to the association's own adopted budget and checks the bank, the
reconciliations, the payments and the trend across months (checks), and the treasurer
gets one email with what needs a look and a drafted question to management for each
(review). Nothing is ever sent to management, owners or anyone but the treasurer.

The rules that keep it safe and generic:

- Numbers come from code, words from the model. The model reads figures off the report
  and writes the take; every total, pace, variance and flag is worked out here.
- No owner's name, unit or balance leaves the report: pages that list owners one by one
  are cut out before the model reads it, and only their totals lines are kept.
- It knows nothing about one manager's software: any report with the usual sections is
  read, and the budget is whatever the board adopted, read from its documents.
"""
