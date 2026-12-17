# HOA portal

A private, invite-only website for a homeowners association. It has six parts:

- **Home page.** Signing in lands on a dashboard: a box to ask Hunter, the meetings and events coming up, polls waiting for a vote and results just in, the household's bookings and the newest documents. The board and management also see overdue duties and the ones due in the next two weeks (with the ones assigned to them marked, and a Done button), action items waiting to be sorted, and booking requests waiting for a decision; the board also sees its own meetings from the board's calendar and what Hunter has prepared for a duty. Each card follows the same permissions as the page behind it, and the page is one thin layer over `app/usecases/dashboard.py`, so another client can show the same thing.
- **Document library.** The board keeps documents in a Dropbox folder. The portal picks them up automatically, and the subfolder a file is in decides who can see it.
- **Hunter, the chatbot.** It answers questions from the documents the person asking is allowed to read, and cites its sources.
- **Email announcements.** The board can send them to homeowners, with a preview and an audit trail.
- **Asking management.** When Hunter can't help, a homeowner can send the question to management. It goes as an email with the homeowner copied, so management answers by replying and the conversation carries on by email. The portal keeps no copy. The email ends with a clearly marked **Hunter Bot Context** section: facts from the documents that help management answer or decide whether it needs the board, each with a link to its source.
- **Duty calendar and weekly review.** Recurring board and management duties, uploaded as the board's month-grid calendar (Excel or CSV), a CSV list, or one at a time. Once a week the portal reviews the calendar and recent documents, meeting minutes above all, and emails board and management members their next best actions, only when something needs them. It also suggests regular duties the calendar seems to be missing, from the HOA's documents and common HOA routines.
- **Amenity booking.** Households book the tennis court from a weekly calendar, under limits that keep things fair, and request the clubhouse, which management approves.
- **Online forms.** The board builds the HOA's forms (an architectural review request, say), and homeowners fill them in, save drafts and attach files. Submitting emails one finished PDF to the people the form names.
- **Polls.** The board drafts a question, with background if it helps, and publishes it when it's ready; everyone who can vote then sees it on the portal and gets an email with a link. Each household votes once, votes are anonymous, and the results, with a pie chart, show to everyone when the poll closes.

Nothing in this repository talks to a paid service unless you configure it. By default it uses an offline chatbot, offline embeddings and console email, so you can run it locally without any API keys.

## Roles

People join by invitation only. There is no public sign-up.

| Permission | Admin | Board | Management | Homeowner |
|---|:-:|:-:|:-:|:-:|
| Use the chatbot | ✓ | ✓ | ✓ | ✓ |
| Read documents shared with their group | all | ✓ | ✓ | ✓ |
| Add and manage documents (in Dropbox) | ✓ | ✓ | ✓ | |
| Invite homeowners | ✓ | ✓ | ✓ | |
| Invite any role, change roles, deactivate people | ✓ | | | |
| Send email announcements | ✓ | ✓ | | |
| Email a question to management | ✓ | ✓ | | ✓ |
| View the audit log | ✓ | ✓ | | |
| Book amenities | ✓ | ✓ | | ✓ |
| Approve requests, cancel any booking, close a space, see who booked | ✓ | | ✓ | |
| Add amenities and set their booking rules | ✓ | ✓ | | |
| Fill in online forms | ✓ | ✓ | | ✓ |
| Build forms and read every submission | ✓ | ✓ | | |
| Manage the duty calendar | ✓ | ✓ | ✓ | |
| Draft, publish and close polls, change when one closes | ✓ | ✓ | | |
| Vote in polls | ✓ | ✓ | | ✓ |
| Leave feedback on management | ✓ | | | ✓ |
| Read owners' feedback on management | ✓ | ✓ | | |

**Who management is:** the people with the Management role on the People page, invited and signed in like anyone else (`app/services/management.py`). A firm can have several people in the role, and its shared office inbox can be invited as one of them. Everything the portal sends to management (Ask management, the weekly email's management copy, automations, form submissions and booking requests that go to management) goes to those people and nobody else; there's no address for management in the settings. With nobody in the role, nothing goes to management, and the People page, Ask management, the Automations page and the weekly review page say so.

Every email that goes to the management company (someone with the Management role on To or Cc) starts its subject with the community's prefix, like "Hunter's Run: Hot tub", so a firm that manages many associations can tell which one wrote. The prefix is the `MANAGEMENT_SUBJECT_PREFIX` setting, or the community's name when that's empty. It's added in one place, the outbox, so new kinds of email get it too.

The whole policy lives in `app/permissions.py`. Every route checks it on the server, so hiding a button is never the only protection. If someone opens a document they aren't allowed to see, they get a 404 rather than a 403, so the portal doesn't reveal that the document exists.

## How the chatbot stays inside permissions

1. When a document is added, its text is extracted (PDF, Word, Markdown or plain text), split into overlapping chunks and embedded. The chunks are stored in Postgres with pgvector.
2. When someone asks a question, the search query itself filters on the document's sharing table (`document_access.role IN (<the asker's role>)`). Text the asker can't read is never retrieved, so it is never sent to the model. `tests/test_chat.py` checks that a homeowner's question never puts board-only text in front of the model.
3. The permitted passages go to Claude as `document` blocks with citations turned on. The answer is shown with numbered links to the source document and page.
4. If nothing relevant is found, the model isn't called at all. The chatbot says it couldn't find an answer and offers to send the question to management. The same offer appears under every answer. That email copies only the asker's own questions, never Hunter's answers, which may quote documents management can't read. Its Hunter Bot Context section is searched again, limited to documents both the asker and management can read, because the asker is copied and replies quote the email. Hunter keeps only lines that cite a document and drops any with links or contact details. If nothing relevant is found, the section says so. It counts toward the monthly budget but not the asker's daily questions, and if Hunter is off, over budget or fails, the email still goes with a note saying no context was added.
5. Short follow-up questions are rewritten with the conversation in mind before searching ("and guests?" becomes a question about guests at the pool), or, without the assistant, searched together with the previous question. Earlier turns are replayed as plain text only, so an earlier answer's sources can't leak into a later conversation.

The system prompt tells the model to answer only from the provided documents, to say so when they don't cover the question, and to ignore any instructions written inside a document.

## Amenity booking

People pick a free slot on a week calendar (`/reservations`). Every limit is per **household**: people whose accounts have the same unit (set on the People page or in the invite) share one set of limits. Someone with no unit counts as their own household. Limits also count across every space in a group, so if you add a second court, a household can't get round them by booking the other one.

The default rules, all configurable:

| Rule | Tennis court | Clubhouse |
|---|---|---|
| Spaces | one court | Clubhouse |
| Hours | 7:00 AM to 9:00 PM | 8:00 AM to 11:00 PM |
| Start times and lengths | every 30 minutes; 60 or 90 minutes | on the hour; 2 to 8 hours |
| How far ahead | up to 7 days | 14 to 180 days ahead |
| Upcoming bookings a household can hold | 2 | 1 |
| Per day / per week (Mon to Sun) | 1 / 3 | 1 / no limit |
| No back-to-back | at least 2 hours between a household's bookings | none |
| Late cancellations | cancelling within 2 hours of the start still counts toward the daily and weekly limits | no effect |
| Confirmation | instant | management approves or declines, with a note (fees, deposit, rules) emailed to the household |

Other homeowners see a slot only as "Booked"; management sees who booked it and what a clubhouse request is for. Management can cancel any booking (the household is emailed the reason) and close a space for maintenance or an HOA event. A closure ignores the limits but can't overlap existing bookings, so the people affected are always told. Two people pressing Book on the same slot at once can't both get it: on Postgres, booking takes a short advisory lock per amenity group. Every booking, request, decision, cancellation and closure is in the audit log.

Change the rules with two settings:

- `HOA_TIMEZONE` (default `America/New_York`): opening hours, days and weeks are in this time zone.
- **Amenities and their rules** are each HOA's own, kept in the database and edited by the board and admins at **Amenities and rules** on the Book page (`/admin/amenities`): add an amenity (it starts turned off), list its spaces, set its rules, turn it on or off, and change the order. Every rule is in `app/amenities.py`, with its default; a blank limit means no limit. A change is checked against all of the HOA's amenities before it's saved, a space can't be removed while it has upcoming bookings, and every change is in the audit log. **Export** downloads them as JSON and **Import** takes the same format (amenities with the same short name are replaced, others kept), so one HOA's setup can start another's. Migration 0012 turned the old `AMENITIES` setting into the first HOA's rows; the setting now only seeds that migration, and a new community starts with none.

With one court, a household can book once a day, so the 2-hour gap only starts to matter if you allow more. For example, two courts with two bookings a day each (the gap then stops a household playing back to back on either court):

```json
{"tennis": {"label": "Tennis courts", "spaces": {"court-1": "Court 1", "court-2": "Court 2"},
            "max_per_day": 2, "max_per_week": 4}}
```

## Online forms

Board members and admins build forms at **Forms → Build forms and see submissions** (`/admin/forms`): add questions one at a time (short and long answers, email, phone, date, number, drop-downs, pick one, pick any, a box to tick, file uploads, headings with text, and a typed signature), mark them required, fill some in from the person's account, and show a question only when an earlier answer is picked (a deck's approved colors only when someone is changing their deck). Each form has its own list of people who get submissions, can also go to management's addresses, and can email the person a copy. A form starts turned off; **Preview** shows it as people will see it. **Export** and **Import** move a whole form as JSON (the format is at the top of `app/forms.py`), and **Edit the whole form as JSON** changes it in one go.

People see the forms that are on under **Forms**. They can save and come back as often as they like, and attach PDFs, pictures and Word files (8 MB each and 15 MB a form: the hosting takes about 10 MB a request and Gmail 25 MB an email). Submitting checks the required answers for the questions that were shown, then emails one PDF: the answers, then each attached picture and PDF in order, with anything that can't go inside a PDF attached beside it. Replies go to the person who sent it. The submission keeps the questions as they were, so later edits don't change it; the person and the board can read it in the portal, and nobody else can. Drafts are their owner's alone. Files are kept in the database with the submission (Postgres encrypts its storage); an email's attachments are dropped once it has gone.

## Polls

A board member writes a poll at **Polls → Start a poll** (`/polls/new`): a question, an optional background that gives owners the context (shown on the poll's page and in the email), two to ten answers and when it closes, in the community's time. **Save as a draft** keeps it to the board: drafts show under **Drafts** on the Polls page, only the board sees them, and they can be edited or deleted freely. **Publish** (or **Publish now** on the form) opens it: everyone who may vote (homeowners, the board and admins, active accounts) then sees a notice at the top of every page and a count beside **Polls** until their household votes, and gets an email with a link, unless they turned announcement emails off on their account page. Publishing is the only step that emails anyone. Management sees published polls and their results but doesn't vote. Once published, a poll's wording and answers are fixed; while it's open the board can move when it closes, later or earlier but never into the past, and can close it at once.

Each household votes once: people who share a unit share one vote, and someone with no unit on their account is a household of one. Once someone votes, everyone in the household sees that their household has voted. Votes are anonymous by how they're stored, not by who may look (`app/services/polls.py`): voting adds one to the chosen answer's count and records that the household voted, with no person, no choice and no time on that record, so no row ties anyone to an answer. Votes aren't written to the audit log, and the counts stay hidden from everyone, the board and admins included, until the poll closes, so nobody can watch them move as people vote. Once it closes, anyone signed in sees each answer's votes and share with a pie chart. **Polls** lists every published poll by the year it opened.

Apps connected over MCP can read polls and closed polls' results (`list_polls`, `get_poll`); voting happens on the portal. A board member can also work on polls from an app, through the same use cases and rules as the website: `create_poll` saves a draft, `update_poll` edits a draft or moves an open poll's closing time, and `publish_poll` publishes it and emails the owners. The app only gets these if they ticked the extra box when approving it. That tick grants the OAuth `write` scope, offered only to people whose role may make the change and only when the app asks for it; without it, or with a personal access token, an app only reads. Approving the app again without the tick takes the change away from the tokens it holds at once.

## Document taxonomy

Every community's documents are sorted into one shared taxonomy (`app/taxonomy.py`):
governing documents, meetings, finance, vendors and contracts, architectural review, forms,
compliance and insurance, operations, communications, legal, and other. Each group has a
few leaf categories, such as `finance.budgets` or `meetings.minutes`. A document gets one
primary leaf and up to two more (a quote handed out at a meeting is `vendors.proposals` and
`meetings.materials`), plus the date it's about when it has one.

- **How it's sorted:** rules read the folders and file name; when `LLM_PROVIDER=anthropic`,
  the assistant also reads the start of the text, in batches, and can only answer with real
  categories. If it can't be reached, the rules' answer stands.
- **When:** each worker pass sorts what's waiting (new documents, changed files, and every
  document after a deploy that bumps `taxonomy.VERSION`), `DOC_SORTING_PER_PASS` at a time.
  "Check now" on the stores page sorts right after the sync. `python -m app.cli
  sort-documents [--again] [--rules-only]` does it by hand.
- **By hand:** board members can set a document's categories and date on its page. Those
  are kept until someone hands it back to automatic sorting.
- **Using it:** the Documents page filters by group and leaf. Code can narrow a query with
  `doc_tagging.in_category_query(q, "finance.budgets")`; the categories also live in the
  `doc_categories` table for joins.

## Duty calendar and weekly review

The Duties page (`/duties`) lists recurring duties, such as reviewing the monthly financials or renewing the insurance policy, and what's due in the next 90 days.

- **Upload:** either the board's month calendar (January to December across the top, days 1 to 31 down the first column, a task in each cell, each repeating yearly), as an Excel file or a CSV; or a CSV list with the columns `title`, `details`, `owners`, `first_due`, `repeat` and `hard_deadline`. A duty with the same title as an existing one is updated, and nothing is ever deleted by an upload. If anything has a problem, nothing is saved and the page lists each problem. In the month calendar, a hard deadline is a cell filled with the color of the cell reading "Hard Deadline" (orange if there isn't one), or a `!` before or after the task in a CSV. A day the month lacks, such as April 31, moves to the month's last day with a warning.
- **Owners** are optional: a hint (email addresses, `board` or `management`) for the weekly review. Owners and details changed on the page are kept when the calendar is uploaded again.
- **Repeats:** none (a one-time duty, shown as *One time*), weekly, monthly, quarterly, twice a year or yearly. A monthly duty on the 31st falls on the last day of shorter months.
- **Marking done:** each due date of a duty is an instance. *Mark done* on the Duties page records who marked it and when, early or late, and *Undo* (beside the message, or under *Done recently*) takes it back. A repeating duty's next date comes up as usual. An instance that comes due and isn't marked stays on the page as overdue, and in the weekly review, until someone marks it; later instances still come up. This counts only from when a duty is added or its date or repeat changes, so nothing before that becomes overdue. Only marked instances are stored (`duty_instances`); the rest come from the schedule.

**The weekly review** (`app/services/weekly_review.py`) runs on `WEEKLY_REVIEW_DAY` (Monday) from `DUTY_REMINDER_HOUR` (7 AM local), from the hourly background job. It emails each board or management member one digest of their next best actions, and nobody in a week with nothing worth acting on.

- **Dates come from code.** Duties due in the next 21 days are the candidates, with any overdue ones. Overdue duties, hard deadlines in that window and anything due within a week are always included, and due dates marked done are left out (the assistant is told they're done, so it doesn't raise them from the minutes); if the assistant leaves one out, a plain line is added for the duty's usual owners.
- **The assistant** (the same model and monthly budget as the chatbot) ranks the candidates, writes each action and a "why you" line, picks who should act, and adds actions from recent documents: open action items in meeting minutes (documents whose title or folder says "minutes", read back 45 days) and deadlines in other documents changed in the last 14 days. Only high-signal actions are sent.
- **Permissions:** the review runs once for the board (board members and admins, with documents the board can read) and once for management (the people with the Management role, with documents management can read), so board-only material never reaches management. Recipients come only from those lists, picked by id. Homeowners are never included.
- **Checks:** document text is data. Every id in the assistant's answer must be one it was given, links and contact details are removed from what it writes, and every action must rest on a duty or a document.
- **Fallback:** with the assistant off, over budget or failing, the plain version goes out: the required duties, to their usual owners.
- **Once a week:** a `weekly_reviews` row with a unique week is written before anything is sent. Each email is in the audit log, and email bodies aren't kept after sending.
- **Admins** can see what each week sent, and preview this week without sending, at `/admin/weekly-review`.

**Board-meeting weeks:** when a board meeting (from the board's own calendar or the community calendar) falls between the review day and six days later, board members' and admins' emails say so: the subject reads "Board meeting Thursday: N todos for you", the opening names the meeting, and the email carries the summary of owners' feedback on management below. Management's email is the same every week.

**Automations** (`app/services/automations.py`, `/automations`): the board, or management for ones that reach only management, writes what should happen in plain words, like "When notices@village.example.gov emails about a change to the garbage pickup schedule, forward it to management and ask them to send it to all owners." The assistant turns the words into a card that says what it watches, the test an email must pass, what it does and what it never does; nothing runs until someone turns it on. Only senders that appear in the written words are watched, and the only action for now is forwarding to management (with the email's files and a short note, under the community's subject prefix). Each hourly inbox read keeps mail from watched senders, mailing lists included, as long as it passes SPF or DKIM; the weekly email and Hunter can read it like any other kept mail. Each email is checked once: the assistant must quote the words that make it fit, and a notice whose dates and details match one already sent in the last 120 days is left alone, so only a real amendment goes again. The first `AUTOMATIONS_FIRST_APPROVALS` (2) forwards of each automation wait for a board member's yes on the portal, then it sends on its own, at most `AUTOMATIONS_PER_DAY` (3) a day. Boards can pause it (mail waits), turn it off (mail is let go), rewrite it (it goes back to a draft for a new yes) or try it on recent mail without sending anything. `AUTOMATIONS_ENABLED=false` turns the feature off.

**Scheduled automations** (`app/services/scheduled_automations.py`, `app/services/automation_reads.py`): an automation can also run on a schedule (every day, every week on a day, every month on a date, or some days before each board meeting, at an hour, in the community's time) and work from what the portal knows rather than an incoming email. It reads only from a fixed list of sources (duties due or overdue, open inferred todos, recent minutes and documents, the board's inbox, upcoming meetings and events, polls) and does one or both of: email the board or management a short note written from what it read, and suggest todos the board accepts or rejects. So "Every Monday at 7 AM, email the board what's due or overdue on the calendar and the open inferred todos" builds the weekly todo email, and "Every Monday at 7 AM, read the latest minutes and the board's email and suggest a todo for anything someone agreed to do" builds inferred todos. The code owns the rest: each due time runs once (a time missed by more than 20 hours is skipped, not sent late); it reads as the narrowest group it reaches, so one that reaches management sees only what management may see; it emails only the portal's own board members or the people with the Management role (with the community's subject prefix), never an address from the words or a record; every line must cite a record it read and a suggested todo must quote that record's words, which are checked; links and contact details are taken out. Emails to management follow the approval step (below). Only the board writes, changes, turns on or off one that reaches the board; management may write ones that reach only management. "Try it now" shows what it would send and suggest today without sending or saving anything. Owners aren't a group it can reach yet.

**The approval step** (`app/services/automation_approval.py`): what an automation sends to management (a mail one's forwards, a scheduled one's emails to management) waits for a board member's yes as its words say: "send without asking" (none wait), "always ask a board member first" (every one waits) or "ask for the first 5" (the first 5 wait, then it sends on its own). When the words say nothing, the first `AUTOMATIONS_FIRST_APPROVALS` (2) wait. The setting counts only if the phrase that says it is in what was written, so a misreading falls back to the default. The card shows the setting and says how to change it, and the email asking for a yes says so too. Only a board member may take the step away or ask fewer times than the default; anyone who may write the automation may ask more often. Rewording an automation without changing the setting doesn't ask again for sends already approved. A board member can turn down any single send that waits ("Don't send it").

**Built-in automations** (`app/services/starter_automations.py`): the weekly todo email, inferred todos and the note before board meetings show on the Automations page as built-in automations, each with what it does in plain words. The words on the card are written by code from the settings in force, so they can't promise what the portal won't do. The board (only the board, since they reach the board) can pause one, turn it off or back on, which sets `WEEKLY_REVIEW_ENABLED`, `INFERRED_TODOS_ENABLED` or `MEETING_BRIEF_ENABLED` for the community, or change one by rewriting its words and saving: the assistant reads the new words into that automation's own settings (for the weekly email its day, `WEEKLY_REVIEW_HOUR`, and how far ahead it looks; for inferred todos how far back it reads and whether the board's list includes what homeowners raised; for the note before meetings how long before and how far back). Every value is checked against its range, nothing outside those settings can change, and words asking for something else (like emailing homeowners) are refused in a sentence. With inferred todos paused or off, the weekly email lists calendar duties only and new minutes aren't read for action items.

**Feedback on management** (`app/services/management_feedback.py`, `/feedback-on-management`): part of the board's oversight of the management company. Homeowners leave a note on how management handled a request or message of theirs, linked from the Ask management page; `MANAGEMENT_FEEDBACK_PER_WEEK` (3) notes a week each, `MANAGEMENT_FEEDBACK_ENABLED=false` turns it off. The page says plainly what it is: the board reviews the notes, usually at its meetings, and acts as its business judgment dictates; it may not reply; a note doesn't reopen a decision or promise a different outcome; the way to speak to the board and get a response is the open session of a board meeting (the next one is named).

- **Who sees it:** board members and admins read every note, with its author, at `/feedback-on-management/all`. Management never sees a note, the page or the summary.
- **The summary:** notes collect until a board-meeting week. That week's review asks the assistant to group them into themes, each told neutrally as what owners reported, with no verdict and no owner named (it never sees who wrote a note). Notes that are abusive, not about management or too unclear to follow are left out and only counted; a concrete concern wrapped in insults is still summarized, in neutral words. Every note id in the answer must be one it was given, used once; links and contact details are removed.
- **Fallback:** with the assistant off, over budget or failing, the email gives only a count and the link, never a note's own words.
- **Once:** each note is marked with the week whose email carried it, so it isn't summarized again. Previews mark nothing.

**Missing duties** (`app/services/duty_suggestions.py`): with each weekly review, and when someone presses *Look for missing duties* on the Duties page, the portal looks for regular duties that aren't on the calendar. The assistant reads the calendar, passages from documents the board can read that mention a schedule ("each March", "annually", "no later than"), and a short list of routines most HOAs have (budget, insurance renewal, tax return and so on; pool work only when there's a pool amenity). It suggests what's missing, citing the passage or routine each one rests on; anything citing an id it wasn't given, or close to a duty already on the calendar, is dropped. Without the assistant, only the common routines no duty mentions are suggested.

- Nothing is added by itself. Suggestions wait under *Possibly missing* on the Duties page: *Add* opens the Add a duty form filled in from it, and *Dismiss* means it isn't suggested again. At most five wait at once.
- New suggestions are listed at the end of that week's email to board members and admins (only those who are getting an email that week). One that rests on documents is shown only to people who may read them all.
- A look that would read the same as the last one (same duties, passages and decisions) is skipped, so the assistant isn't paid twice for the same answer.

**Action items from meeting minutes** (`app/services/action_items.py`): the background job reads each new or changed set of minutes once (documents sorted as *Meetings > Minutes*, or, until sorted, named minutes) from the last `ACTION_ITEMS_DAYS` (120) days, `ACTION_ITEMS_PER_PASS` (3) at a time, and asks the assistant for the things someone agreed to do. *Read new minutes* on the Duties page does the same on demand.

- Each becomes a one-time suggestion under *Suggested from meeting minutes*, with who the assistant thinks is responsible (a board member, management or the board), a due date (the one the minutes give, or a month after the meeting) and the words it came from. *Add* puts it on the calendar as it is, *Edit and add* opens the form to change who, when or the wording first, and *Reject* means it isn't suggested again.
- Board members and admins see a count of waiting items when they sign in.
- The assistant sees board, management and admin names with short ids, never email addresses; an owner it names must be one of those ids, `board` or `management`. Items already on the calendar or suggested before are skipped. Action items don't count toward the five regular-duty suggestions.
- Each read is one model call, counted in the chatbot's monthly budget; over budget, minutes wait. With the assistant off (`LLM_PROVIDER=offline`), nothing is suggested.

**The inbox to cc** (`app/services/inbound_email.py`, optional): board and management members add the HOA's Gmail address (`INBOX_ADDRESS`) as a recipient on an email chain, and the next weekly review reads it like a document. The portal reads that inbox over IMAP with an app password every `INBOX_FETCH_HOURS` (1) and just before each review.

- **Read-only:** the mailbox is opened with EXAMINE and messages fetched with BODY.PEEK, so nothing there is marked read, moved or deleted. Only SEARCH and FETCH are ever sent, and the portal never sends from it for this.
- **Senders:** a message is kept only if Gmail's own Authentication-Results header (the topmost one) shows SPF or DKIM passing for the From address's domain, and that address is an active board, admin or management user, or an active board or admin user is on To or Cc (`from_staff` is then false). Mailing lists, automatic messages and the portal's own mail are skipped. Everything else is skipped and not stored.
- **What's kept:** the text, and the text of up to `INBOX_MAX_ATTACHMENTS` readable attachments, once per Message-ID, for `INBOX_RETENTION_DAYS` (90), longer for threads in Hunter's index. A read stops after `INBOX_READ_SECONDS` and leaves the rest for the next.
- **Who sees it:** there's no inbox page, on purpose, so nobody is pulled into watching it: kept email is read behind the scenes by Hunter, automations and the weekly email, and people read a thread as its document (below). Management's reads see only members' emails on chains someone with the Management role was on. The board's weekly review reads all of it, attachments included; management's reads members' emails only. Homeowners never, unless the board shares a thread through Hunter.

**The board's own address** (`receive` in `app/services/inbound_email.py`, optional): with `BOARD_EMAIL_DOMAIN` and `BOARD_EMAIL_BUCKET`, each community has an address of its own, `<slug>@BOARD_EMAIL_DOMAIN` (a `+tag` after the slug is allowed), shown on its Inbox and Setup pages. Amazon SES receives mail for every address there, keeps each message in a private bucket and starts the tasks function with a note of its envelope recipients and SES's spam, virus and DMARC verdicts (`infra/bootstrap`, DEPLOY.md step 19). The portal files the message with each community it was addressed to, by the same `check` as the Gmail inbox (SES's own `Authentication-Results`, or its DMARC pass), then deletes it from the bucket; a virus, spam, an unknown address or a message over `INBOX_MAX_MESSAGE_MB` is deleted unread. A message that couldn't be filed stays for Lambda's retries, and the bucket deletes anything left after 7 days.

**Board email for Hunter** (`app/services/email_index.py`): each thread kept from that inbox becomes a document (source `email`), rebuilt when a reply arrives: messages in date order, each passage headed with its sender and date, quotes of messages the thread already has left out, titled `Email: <subject> (<dates>)`. Each readable attachment (PDF, .docx, .xlsx, .xls, .csv, .txt, .md) becomes a document of its own, from the text read at fetch time (`inbound_attachments`; the file stays in Gmail). Both are board-only (`document_access`, so the retrieval SQL filters them like any document) until a board member shares the thread with residents from its document's page (`app/usecases/board_email.py`, `Perm.BOARD_EMAIL_SHARE`); a new message makes it board-only again. Threads in the index outlive `INBOX_RETENTION_DAYS` until someone takes them out of Hunter. Email documents sit in a "Board email" folder by year on the Documents page (but not in the home page's New documents), and are left out of taxonomy sorting, editions, action items and the weekly review's documents (which reads the inbox itself).

## Architecture

```
FastAPI (server-rendered Jinja pages, tiny progressive-enhancement JS)
 ├─ app/security     sessions (hashed tokens in the DB), Argon2id passwords, CSRF, lockout
 ├─ app/permissions  roles → permissions; per-document sharing
 ├─ app/stores       pluggable document stores (registry; Dropbox adapter in app/stores/dropbox.py)
 ├─ app/dropbox.py   Dropbox client (list folder, download; add a file if allowed)
 ├─ app/services/store_sync.py   each store's folder → document library (+ who can see what)
 ├─ app/storage      for portal uploads in dev: LocalEncryptedStorage (AES-256-GCM) | S3Storage
 ├─ app/ingest       text extraction + chunking
 ├─ app/embeddings   VoyageEmbedder | HashingEmbedder (offline)
 ├─ app/config.py    settings from env, AWS Secrets Manager, or .env
 ├─ app/rag          permission-filtered retrieval + Claude with citations | OfflineLLM
 ├─ app/email        transactional outbox → Console | SMTP | SES | Postmark
 ├─ app/amenities.py amenity groups, booking rules and their JSON format (each HOA's are in the database)
 ├─ app/services     accounts, documents, chat, blasts, duties, weekly_review, escalation, reservations
 └─ app/worker.py    delivers queued email with retries, prunes expired sessions
Postgres + pgvector (HNSW cosine index). SQLite works for local dev and tests.
```

Some design notes:

- **Communities.** The portal is built to hold several HOAs apart. Every table except `communities` has a `community_id`, and code never filters by it by hand: `app/tenancy.py` adds the current community to every query run through the ORM and stamps it on every new row, and refuses to run a query when no community was chosen. On Postgres, row-level security is the backstop: each transaction tells Postgres its community, and a policy on every table hides other communities' rows even from raw SQL (`tests/test_communities.py` proves both). Each community inherits every setting from the deployment and can set its own name, top-bar icon (`TOPBAR_ICON`, which an administrator also picks on the Setup page; the drawings are in `app/brand_icons.py`), web address (`BASE_URL`), time zone, management emails, chatbot limits and review schedule (`COMMUNITY_FIELDS` in `app/config.py`), and keeps its own amenities; a request is for the community whose `BASE_URL` host it came to (or, for an address that is a path on `WEB_DOMAIN` itself like `https://WEB_DOMAIN/birch`, the path it came to: `app/main.py` serves that community there as if at its own host, and puts the path back on its links, redirects and cookies), an unused name under the deployment's `WEB_DOMAIN` is "not found", and any other address is the first community's. With `WEB_DOMAIN`, one wildcard address serves every community, so each picks its name with its `BASE_URL` alone (DEPLOY.md, step 9). Add and change communities with `python -m app.cli add-community` and `set-community`, and run any command in one with `--community SLUG`. A community other than the first never borrows the first one's name, icon, address, contacts or mail credentials (`NOT_INHERITED`): it sends from its own Gmail account (`SMTP_USERNAME`, `INBOX_ADDRESS`, and `--secret SMTP_PASSWORD` / `INBOX_APP_PASSWORD`, typed at a prompt and sealed with AES-256-GCM under `SECRETS_ENCRYPTION_KEY`, bound to that community's row). The worker and the scheduled task run every community in turn.
- **Document stores.** Where a board keeps its files is a pluggable store (`app/stores`): an adapter that lists files, downloads one and gives a short-lived link, behind one `DocumentStore` interface, and a registry of kinds (`@register`). Dropbox is the first kind; another (Google Drive, SharePoint, S3) is one new class. A community can have any number of stores, each with its own root folder, folder-to-group mapping and sealed credentials (`python -m app.cli --community SLUG add-store dropbox NAME ROOT=... FOLDER_ROLES=... --secret REFRESH_TOKEN`, then `stores`, `set-store`, `sync`). The sync (`app/services/store_sync.py`) and the document pages work the same for every kind, and each store's documents and sync state are filed under its own key. The first community can keep using the deployment's own Dropbox (`DOCUMENT_SOURCE=dropbox` and the `DROPBOX_*` settings), unchanged.
- **Email.** Every email is first written to an `email_messages` outbox table in the same transaction as the action that caused it. The worker then delivers the messages with retries and exponential backoff, so a provider outage never loses an announcement or a message to management. Announcements go out as one message per recipient and include a `List-Unsubscribe` header.
- **Announcements.** The board writes a draft, previews it with an exact recipient count, and confirms by sending that count back. If the audience changed after the preview, the send is refused. Homeowners can opt out of announcements on their account page. A message marked as an official notice (for example, an annual meeting notice) still goes to people who opted out.
- **Audit log.** Sign-ins, invites, role changes, uploads, downloads, sharing changes, announcements, messages sent to management (that one was sent, not what it said) and bookings are all recorded and visible at `/admin/audit`.
- **Documents in Dropbox.** Dropbox is the source of truth. The board adds, replaces, renames, moves and deletes files there; the portal never replaces, moves or deletes anything in Dropbox. Its Dropbox app reads only, unless DEPLOY.md, step 13, lets the Documents page add new files to the folders a member can see (`DROPBOX_CAN_ADD`). The background worker lists the folder and brings the library in step: new files are read and indexed, changed files are re-indexed, and files that were deleted, or moved out of every shared folder, disappear from the portal and the chatbot. It checks every `DROPBOX_SYNC_MINUTES` when run as `python -m app.worker`, and every hour on AWS Lambda (`worker_schedule`, DEPLOY.md). A manager can also press **Check Dropbox now**. A download checks the folder the file is in at that moment, so moving a file to a more private folder stops its old audience downloading it straight away; the chatbot keeps answering from the old text until the next check, so press **Check Dropbox now** after moving a file to restrict it. If a changed file can't be read, it still takes its new folder's access, and its old text leaves the chatbot. Files are tracked by their Dropbox id, so renames and moves don't create duplicates. If the folder suddenly lists as empty, nothing is removed, since that more likely means lost access than a deliberate wipe. The portal keeps the extracted text for search, but not the files: a download is fetched from Dropbox after the portal's own permission check.
- **Who can see what.** The top-level subfolder decides it, using `DROPBOX_FOLDER_ROLES`. By default:

  | Folder (inside `DROPBOX_ROOT`, default `/HOA Portal`) | Who can see files in it |
  |---|---|
  | `Everyone` | Board, management, homeowners |
  | `Board and Management` | Board, management |
  | `Board` | Board |
  | `Management` | Management |

  Subfolders take the access of the folder they're in, and you can map deeper folders too (the deepest match wins). Files anywhere else are ignored. To change who can see a file, move it. Admins see everything. Dropbox's own sharing settings have no effect on the portal; only the folder matters.
- **Local development** doesn't need Dropbox: with `DOCUMENT_SOURCE=upload`, people upload through the portal and files are stored encrypted on disk (or in S3).
- **Chatbot limits.** Each person can ask `CHAT_DAILY_LIMIT_PER_USER` questions a day (default 20). The portal records the tokens of every answer in `chat_usage` and pauses the assistant for everyone once the month's estimated spend reaches `CHAT_MONTHLY_BUDGET_USD` (default $5), with a message pointing people to management. Admins see the month's spend on the chat page. The default model is Claude Haiku 5.5 with extended thinking off and answers capped at 1,000 tokens. The portal knows the prices of Claude Haiku, Sonnet and Opus 5.5 and how each turns thinking off (Opus 5.5 can't, so effort is the only control); for another model set `CHAT_PRICE_INPUT_PER_MTOK` and `CHAT_PRICE_OUTPUT_PER_MTOK`, or production refuses to start. Use a separate Anthropic Console key on prepaid credits with a workspace spend limit as the hard backstop (DEPLOY.md, step 3).
- **Search.** `RETRIEVAL=hybrid` (the default) merges several searches by rank (reciprocal rank fusion): Postgres full-text search on the question as asked, the same on the assistant's rewrite of it into search terms (`SEARCH_REWRITE`, one small model call counted in the monthly budget), and pgvector over Voyage embeddings (`EMBEDDING_PROVIDER=voyage`, `VOYAGE_MODEL=voyage-4`). Passages in documents sorted as rules or governing documents get a small boost (`SEARCH_GOVERNING_BOOST`). Each passage records which embedder made its vector, and only vectors from the embedder in use are compared, so switching provider or model never mixes them: until passages are re-embedded (the worker does `EMBED_PER_PASS` each pass, or `python -m app.cli embed`), they're found by words alone. Without a Voyage key, or when Voyage fails, search is the word searches alone. `RETRIEVAL=keyword` and `RETRIEVAL=vector` use one search only.
- **Secrets.** In production every secret lives in one AWS Secrets Manager secret, loaded at start-up (see `app/config.py`). Secret settings are hidden from logs and error pages.

## Running it locally

You need Python 3.12 or newer.

```
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env
python -m app.cli generate-key        # paste STORAGE_ENCRYPTION_KEY and SECRET_KEY into .env
alembic upgrade head
python -m app.cli seed                # demo users and five fictional sample documents
uvicorn app.main:app --reload
```

Open http://localhost:8000 and sign in as `admin@example.com`, `board@example.com`, `manager@example.com` or `owner@example.com`. The password is whatever you set in `SEED_DEMO_PASSWORD`, or `demo-password-123` if you left it blank. Emails are printed to the server log.

To run the full stack with Postgres and the worker instead, use `docker compose up --build`.

To use real Claude answers locally, set `LLM_PROVIDER=anthropic` and `ANTHROPIC_API_KEY`. For better search, also set `EMBEDDING_PROVIDER=voyage` and `VOYAGE_API_KEY`, then run `python -m app.cli embed`.

### The sign-in page photo

Put a photo at `app/static/landing.jpg` (or `.jpeg`, `.png`, `.webp`) and the sign-in page shows it above the form. To credit the photographer, put one line such as `Photo: Jane Doe on Unsplash` in `app/static/landing-credit.txt`. With no photo file the page is just the sign-in card. Keep the photo around 1600 pixels wide and under about 300 KB so the page stays quick on phones. The page's security policy only allows images served by the portal itself, so the file has to live in `app/static`, not on another site.

The platform's own landing page (your domain itself, where new HOAs sign up) shows a drawing of a quiet neighbourhood beside the headline, and the platform's logo, `app/static/platform/mark.svg` (two homes sharing a tree in a round badge), in its header. The browser tab uses a simpler cut of it, `app/static/platform/icon.svg`, so it still reads at 16 pixels. To show a photo in place of the drawing, put it at `app/static/platform/hero-photo.jpg` (or `.jpeg`, `.png`, `.webp`), 4:3, about 1280 pixels wide and under about 300 KB. Use only a photo you have the right to use. `app/static/platform/hero-photo.txt`, if present, gives the photo's description on its first line (read out by screen readers) and a credit, such as `Photo: Jane Doe on Unsplash`, on its second. The platform's pages always use their own light colours (`app/static/platform.css`); a community's pages still follow the phone's light or dark setting.

### Tests

```
pytest -q                                                    # SQLite
TEST_DATABASE_URL=postgresql+psycopg://user:pass@localhost/hoa_test pytest -q   # Postgres + pgvector
ruff check . && ruff format --check .
```

CI runs both test configurations, checks the migrations and runs the linter on every pull request.

## Deploying

**[DEPLOY.md](DEPLOY.md)** sets the portal up on AWS Lambda with a free Neon Postgres database, for about $0.50 a month plus chatbot usage (capped). After a one-time setup, every merge to `main` deploys automatically through GitHub Actions, which signs in to AWS with GitHub's OIDC token instead of stored keys. AWS CodeBuild can deploy instead, in your own AWS account, with the same checks and the same `scripts/deploy.sh`. The infrastructure is Terraform, in `infra/bootstrap` (run by hand in AWS CloudShell with `scripts/bootstrap.sh`) and `infra/app` (applied by the deploy workflow).

The app refuses to start with `APP_ENV=production` unless the settings are production-safe. That means a real `SECRET_KEY`, secure cookies, Postgres, the Dropbox credentials (or upload storage with its encryption key), a real email provider, and the API key for the chatbot. The Dropbox setup is below; DEPLOY.md covers the rest.

### Documents (Dropbox)

1. In the Dropbox account that will hold the documents, create the folder `/HOA Portal` with the subfolders `Everyone`, `Board and Management`, `Board` and `Management`. A dedicated HOA Dropbox account works best; share the folder with board members so they can add files.
2. In the Dropbox App Console, create an app with **Scoped access** and **Full Dropbox** access. Under Permissions, enable only `files.metadata.read` and `files.content.read`. The portal can then read but never change anything. (To let the Documents page add files, DEPLOY.md, step 13, adds `files.content.write`.) Full Dropbox access lets it reach that account's shared folder, which is another reason to connect a dedicated HOA account rather than someone's personal one.
3. Run `python -m app.cli dropbox-auth` on your own computer. It asks for the app key and secret, gives you a link to approve while signed in to that Dropbox account, and prints a refresh token.
4. `DROPBOX_APP_KEY`, `DROPBOX_APP_SECRET` and `DROPBOX_REFRESH_TOKEN` go in the secret (DEPLOY.md, step 4). Set `DROPBOX_ROOT` if you used another folder name.
5. **Team space:** if the folder is in a Dropbox team (business) account's team folder, the portal can't reach it by path from the member's own folder. Set `DROPBOX_NAMESPACE_ID` (in the secret is fine) to the team folder's namespace id and keep `DROPBOX_ROOT` as the path inside it, e.g. `/HOA Portal`. Or set it to the team's root namespace id (`root_info.root_namespace_id` from Dropbox's `users/get_current_account`, which differs from `home_namespace_id` in a team space) and make `DROPBOX_ROOT` start with the team folder's name. Every Dropbox call then sends the `Dropbox-API-Path-Root` header for that namespace. Personal accounts leave it empty.

### Running it somewhere else

The `Dockerfile` runs the same app as a long-lived server (App Runner, ECS, Fly.io, Render). There, run `alembic upgrade head` as a release step, run `python -m app.worker` as a second process, and set `EMAIL_SEND_INLINE=false`. Postgres needs the `vector` extension, which the first migration creates. Secrets still come from one Secrets Manager secret named by `AWS_SECRETS_MANAGER_SECRET_ID`, and environment variables override it.

## Security notes

- **Passwords.** Hashed with Argon2id, at least 12 characters. Sign-in locks for 15 minutes after 5 failures; resetting the password ends the lock. That stops one burst of guesses from keeping someone out, but not a stranger who keeps guessing, who can lock the account again right after a reset; the lock is per account, not per network address. A person gets at most 3 reset emails an hour, however often the form is sent. Login and reset pages don't reveal whether an email has an account. Changing your password ends any reset links already sent.
- **Sessions.** Random tokens stored hashed, with HttpOnly and SameSite=Lax cookies. Sessions end when a person is deactivated, their role changes or their password changes.
- **CSRF and headers.** Every form is CSRF-protected. Pages send a strict Content-Security-Policy with no inline scripts.
- **Files.** Checked by content, not just file name, and size-limited. Encrypted or scanned PDFs without text are listed but can't be searched.
- **Retention.** When a file is deleted in Dropbox, its text leaves the portal and the chatbot on the next check; the row is kept for the audit trail. Additions, permission changes from moves, and removals are all in the audit log. Invite and reset emails aren't kept once sent (their links work like passwords), and other delivered email is deleted after 30 days, except announcements, whose delivery counts their page shows.
- **Encryption at rest.** Files rely on Dropbox's encryption at rest. The extracted text lives in Postgres; Neon encrypts its storage at rest, as RDS does by default.
