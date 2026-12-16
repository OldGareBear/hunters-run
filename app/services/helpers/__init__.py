"""Hunter's head start on a duty: a skill prepares one due date of a duty.

A skill ("Draft next year's budget") is something any automation tied to a duty can use
(app/services/duty_automations.py). When the automation starts, by its trigger or a
board member's Run now, Hunter reads what the skill reads, writes what it proposes as
items (a spreadsheet to download, an email, questions only the board can answer) and
stops. It never marks the duty done and changes nothing outside the portal; its emails
wait for a board member's Send unless the automation is set to do it for them.

Numbers come from code, words from the model: a skill has the model read and write, and
its own code checks the figures, adds them up and builds the files.

- skills.py: the skills there are, and what each reads and proposes.
- budget.py: "Draft next year's budget".
- sheet.py: the budget's spreadsheet, built from its checked lines.
- runs.py: running a head start (once, in the background) and the model it asks.

The use cases in app/usecases/head_starts.py start one and act on its items.
"""
