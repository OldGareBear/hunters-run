"""Management's monthly financial report, and what automations can do with it.

A management company sends the board a monthly financial report (a PDF: cash balances, the
budget comparison, deposits, checks, journal entries, receivables, bank statements and
reconciliations, often scanned). When an automation that's on waits for one or reads one,
and a report reaches the inbox from a board member or management, the portal keeps it
(intake) and Hunter reads its figures (extract, reports). The code then maps the lines to
the association's own adopted budget and checks the bank, the reconciliations, the
payments and the trend across months (calculate, checks). An automation reads the report
and these calculations as records (sources), like any other: the monthly finance review
is one, emailing the Treasurer.

The rules that keep it safe and generic:

- Numbers come from code, words from the model. The model reads figures off the report
  and the adopted budget; every total, pace, variance and finding is worked out here, and
  an automation's line may state only amounts the calculation holds.
- No owner's name, unit or balance leaves the report: pages that list owners one by one
  are cut out before the model reads it, and only their totals lines are kept.
- Board only: an automation that reaches management can't read any of it.
- It knows nothing about one manager's software: any report with the usual sections is
  read, and the budget is whatever the board adopted, read from its documents.
"""
