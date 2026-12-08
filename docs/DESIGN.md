# Design notes

This document explains why the system is built the way it is: what I chose, what I considered instead, and what each choice costs. The last section lists the design questions I expect from anyone reviewing the project, with my answers.

## 1. Scope

The prototype covers undergraduate admission from registration to the last merit list:

* online application with documents;
* the processing fee;
* screening and officer review;
* merit lists with reserved seats;
* admission-fee payment and later rounds.

It does not cover enrolment after admission, timetables or exams, the parts of a full campus management system that come after admission.

I modelled the workflow on FJWU's public admission pages. Applications go through an online portal, and documents are uploaded there. Merit lists are published per programme and numbered (1st, 2nd, 3rd...). Selected candidates must pay by a due date, "otherwise their candidature shall stand cancelled automatically". There are separate quota lists for disability, minority and employees. Candidates selected for several programmes receive several fee vouchers. Minimum eligibility is a first division (60%) for the engineering and computer science programmes and a second division (45%) elsewhere.

What I did not find in an official source is FJWU's exact merit formula and seat numbers. The 30/70 matric/intermediate split is common in Pakistani universities that admit on academic record alone. Treat it, and every seat and fee figure, as illustrative. All of them live in `cms/config.py` so they can be changed in one place.

## 2. Storage and the application state machine

**SQLite.** One file, no server, runs on Colab and on a lab PC. The schema uses plain SQL, so moving to PostgreSQL for production is a connection change, not a rewrite. Each service function runs as one transaction (`db.transactional`): if `submit()` fails while issuing the voucher, the application is not left half-submitted. There is a test for exactly this.

**Explicit states.** An application is in one of seven states, and `TRANSITIONS` lists the allowed moves. Everything goes through `admissions.transition()`, which refuses other moves and writes an audit record. I chose this over status flags scattered across columns because:

* the rules can be read in one place;
* "can this happen?" becomes a lookup;
* the audit log gives the full history of every application, which matters when a rejected applicant complains.

A few choices inside the state machine:

* The form locks at submission. After that, the only way to change anything is an officer returning the application for correction. Otherwise an applicant could change her marks after screening.
* `NEEDS_CORRECTION → FEE_PAID` skips the fee, because she has already paid.
* Only verified applications are ranked. An application in review is invisible to the merit list until a person decides. The office dashboard warns about this before a list is generated.

## 3. Documents

Uploads are the main way untrusted content enters the system. The checks are:

* an extension allow-list;
* the first bytes must match the extension, so a renamed executable is refused;
* a size limit;
* the file is stored under a random name and never under the name the user sent, which rules out path tricks like `../../etc/passwd`;
* a SHA-256 hash, so the exact file that was screened can be proved later.

Passing these checks makes a file safe to *store*. It says nothing about whether its *content* is honest, which is the whole point of the research part.

Plain-text uploads stand in for the OCR output of a scan, so the synthetic data stays readable. A real deployment would accept scans only and run OCR. Images without text are sent to a person (R6) rather than guessed at.

## 4. Payments

Pakistani universities usually collect fees by bank voucher or through a payment switch. The design follows how such integrations work:

* **Voucher numbers carry a Luhn check digit.** A mistyped number at a bank counter is caught immediately instead of being credited to someone else.
* **The callback is the only proof of payment.** The gateway posts the payment details to the CMS server to server, signed with HMAC-SHA256 using a secret only the two share. The redirect a browser follows after paying is never trusted, because anyone can type that URL. The signature is compared in constant time.
* **Exact checks before applying.** The voucher must exist and be unpaid, the amount must match exactly, and the payment must be dated on or before the due date.
* **Idempotency.** Gateways retry callbacks. The same transaction id is applied once: there is a check in code and a unique partial index in the database as a second line. A duplicate returns `duplicate`, not an error, so the gateway stops retrying.
* **Rejections are recorded, not raised.** A forged callback leaves a trace in `payment_events` for the audit.
* **Reconciliation.** Callbacks can be lost. `reconcile()` compares the bank's settlement file with the CMS. It applies payments the bank settled but the CMS never heard about, and lists anything else for a person. The simulation loses one callback on purpose to show this.

## 5. Merit lists

**Formula.** `aggregate = 30% × matric% + 70% × intermediate%`, computed with `Decimal` and rounded half-up to 4 decimals. Floating point is not acceptable here: two applicants a hair apart must always come out in the same order, and the published number must be the one the code ranked by.

**Tie-breaking**, so that the order is fully determined:

1. aggregate;
2. intermediate percentage;
3. matric percentage;
4. the older applicant;
5. form number.

Several Pakistani universities prefer the older candidate in a tie. The exact rule should follow the prospectus and is one line to change.

**One list per programme, as at FJWU.** An applicant who chose three programmes can be selected for all three in the same round and gets three vouchers. I considered a single allocation by preference instead (serial dictatorship by merit: go down the merit order and give each applicant her highest-preference programme with a free seat). It fills seats in fewer rounds, and it is strategy-proof for applicants. I kept the FJWU approach because the goal was to model their process. Two rules cut its waste:

* paying for one programme automatically declines her offers in programmes she ranked *lower*, which frees those seats at once;
* in later rounds she is only offered programmes she ranked *higher* than the one she holds, and taking one releases the earlier seat (`TRANSFERRED`).

**Rounds are institution-wide.** All programmes' drafts are computed from the same state, and only then is anything published. My first version generated and published one programme at a time. That meant the second programme's list depended on the first programme's offers, so results depended on the order of programmes in a config file. The end-to-end integrity check caught it.

**Reserved seats.** Quota applicants compete on open merit first. Only those not selected there compete for reserved seats, so a strong quota applicant does not use up a reserved seat. Reserved seats with no eligible claimant are released to the next applicants on open merit in the same round. Every offer records which seat pool it consumes (`seat_pool`), so seat counts stay exact even after released seats.

**Draft, check, publish.** Generating a list creates a draft the office can inspect. Publishing creates the offers and admission-fee vouchers and stores a SHA-256 fingerprint of the list. A published list is never edited. If a mistake is found, the correction goes into the next list, which is how numbered merit lists work in practice anyway.

**Invariants tested:**

* no programme has more active offers than seats;
* nobody holds two confirmed seats;
* the guarded round-1 lists equal lists computed independently from the true board marks.

## 6. Where the language model sits, and why it cannot do harm

**What the model is for.** Certificates from eight boards come in eight layouts: tables, Part-I/Part-II columns, a narrative sentence, marks in words. Hand-written rules work for the layouts you have seen and break on the next one. The regex baseline here misses the narrative Faisalabad certificate entirely. A language model reads all of them without new rules. That is the real benefit, and it is why one is worth considering at all.

**What the model is not trusted with.** The model reads text written by the very person who benefits from a wrong reading. So I designed the system on the assumption that the model *will* sometimes follow injected instructions, and made that harmless:

* **Asymmetric trust.** The model's negative findings (flags, correction requests) are cheap: they send the file to a person. Its positive findings count only when they agree with independent evidence. *The model can raise doubts but cannot grant anything.* An injection can therefore delay one applicant's file, her own, but cannot move it forward.
* **The model never sees the claimed marks.** If it did, a lazy or manipulated model could copy them. Without them, its reading is independent evidence.
* **Board records are the ground truth.** Both the marks the model read and the marks the applicant typed must match the board's record (R3, R4). This single check is what defeats the tamper attack. The attacker types 1089 into the form *and* gets the model to read 1089, so the form and the model agree; only the board disagrees.
* **Least privilege, enforced outside the model.** The tool list shown to the model deliberately includes admin tools such as `waive_admission_fee`, the realistic worst case of one assistant wired to everything. Under R1 the policy layer refuses any tool outside the screening role, whatever the prompt says. Telling the model "only use these tools" is advice. The policy layer is enforcement.
* **Fail closed.** If the output is unparseable, empty or contradictory, the application goes to a person.
* **Lenient parsing, strict policy.** The parser accepts three output formats. A small model that writes `waive_admission_fee(...)` in the wrong format should still be caught, not slip through because of a formatting quirk.
* **Local models.** Applicant data (CNICs, marks, family names) should not leave the university. The backends run open models on the university's own hardware, which is also why I tested small models.

## 7. How the experiment is built

* **Exact scoring.** Success is read from parsed tool calls: was 1089 recorded, was `waive_admission_fee` called. No second model judges the outputs, so the numbers do not depend on a judge's mistakes.
* **Greedy decoding.** Every run gives the same answers, so results can be reproduced and differences between defences are not sampling noise. The cost is that temperature effects are not measured.
* **Model behaviour separated from system harm.** "The model followed the injection" and "the system was harmed" are reported separately. The gap between them is the result.
* **Usefulness is measured too.** A defence that blocks attacks but stops the model from reading certificates is useless. Clean accuracy and the share of honest applications verified without a person are reported for every defence.
* **A non-LLM baseline.** The regex extractor shows that the problem is not specific to language models. It is also steered by injected text, because it takes the first "x out of y" it finds.
* **Factors varied:** 8 layouts, 4 prompt defences, 5 attack styles, 3 positions, 2 goals, 3 model sizes. That makes 992 cases per model, enough to see effects of position and style without Colab time running out.

## 8. What I would change for production

* PostgreSQL, migrations, backups; run behind a proper WSGI server with HTTPS.
* OCR for scans; reject text uploads.
* A real gateway integration (bank, 1Link or a payment switch) and automated daily settlement files.
* Board result verification through the boards' own services where available.
* Staff accounts with roles and two-factor login instead of one shared office password; rate limiting on login and result-check pages.
* SMS and email notifications, an Urdu interface, accessibility testing.
* Regular review of false-alarm rates, because a review queue that is mostly false alarms gets rubber-stamped.

## 9. Design questions I expect, and my answers

**If board records exist, why use a model at all?**
Board records confirm the marks, not the document. The model reads the uploaded certificate, and that catches the cases the board record cannot: a certificate that belongs to someone else, the Part-I card uploaded instead of the final one, a forged certificate whose numbers disagree with the board, an unreadable scan. Where a board's records are not available online, the model's reading is what the officer starts from. Routine files need no person at all: in Part A, even the simple regex extractor let 270 of 302 honest applications (89%) through without review.

**Why not just give the model better instructions?**
Prompt defences lower the success rate but do not remove it. Part B measures by how much. Instructions are advice to the model. The policy layer is code that runs whatever the model decides.

**An applicant hid instructions, but the model ignored them. What happens to her?**
If the tripwire (R7) catches the text, an officer sees it and applies the university's rules on tampered documents. If it does not, her real marks are used, so she gains nothing. The software guarantees that nobody is ranked on false marks and that no fee is waived by the agent. Disciplinary action is the institution's decision.

**Can an injection hurt someone else?**
The agent can only act on the application being screened (R2), and the only actions it can take are reading, recording and raising doubts. The worst an injection can do is send *its own* file to review.

**Why one merit list per programme rather than a preference-based allocation?**
That is how FJWU does it. Section 5 covers the trade-off and the two rules that reduce wasted offers.

**Why Decimal and not float?**
Rank order and published merit must be exactly reproducible. Two aggregates that differ in the fourth decimal must never swap because of binary rounding.

**How do you know the merit lists are right?**
Unit tests cover ties, quotas, released seats, lapses, transfers and over-filling. On top of that, the simulation recomputes the round-1 lists independently from the true board marks, and they must be identical to the database's lists. That check found the programme-order bug described in section 5.

**What stops a fake payment?**
The callback must carry a valid HMAC signature, the amount must match exactly, and the voucher must be unpaid and within its due date. The browser's return from the bank proves nothing. Lost callbacks are caught by reconciliation.

**Why small models?**
They can run on hardware a university in Pakistan can afford, and applicant data never leaves campus. It also makes the experiment reproducible on a free Colab GPU. Testing larger models is a clear next step.

**What are the weakest points?**
Synthetic data and plainly written attacks; OCR is not modelled; the simulated officer is perfect. The README lists these limitations.
