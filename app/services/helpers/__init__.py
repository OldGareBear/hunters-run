"""Hunter's head start on a duty: a built-in recipe prepares one due date for the board.

A duty can name a recipe ("Draft next year's budget"). When a board member presses the
button on the duty's page, Hunter reads what the recipe reads, writes what it proposes as
items (a spreadsheet to download, an email to the board, questions only the board can
answer) and stops. It never marks the duty done, sends nothing and changes nothing
outside the portal: each email waits for a board member to read it and press Send.

Numbers come from code, words from the model: a recipe has the model read and write, and
its own code checks the figures, adds them up and builds the files.

- recipes.py: the recipes there are, and what each reads and proposes.
- budget.py: "Draft next year's budget".
- sheet.py: the budget's spreadsheet, built from its checked lines.
- runs.py: running a head start (once, in the background) and the model it asks.

The use cases in app/usecases/head_starts.py start one and act on its items.
"""
