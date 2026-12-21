#!/usr/bin/env python3
"""Unit tests for the extraction regexes.

Deliberately dependency-free so it runs anywhere with `python3 scripts/test_extraction.py`.

Most of these are regression tests. Each one corresponds to a defect that
reached the published site: a group(0)/group(1) slip that prefixed 598 outcomes
with "The tribunal The tribunal", a missing negative lookbehind that invented
2,882 citations of a "Leasehold Reform Act 2002" that does not exist, a money
pattern that read £10.5 as £10, and a date parser that emitted three
incompatible formats including "31 November".
"""

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import extract_structured_fields as E  # noqa: E402


class TestParties(unittest.TestCase):
    """Applicant and respondent come from the header block at the top of a
    decision. The layouts below are copied from real decisions, with the
    names replaced.

    The old patterns accepted any whitespace after a label, so a header
    extracted from a PDF as columns gave "Representative" or "Type of
    Application" as a party, and a label word in prose gave the rest of the
    sentence. Thousands of published records carried such values.
    """

    def parties(self, text):
        return E.extract_applicant(text), E.extract_respondent(text)

    def test_label_colon_and_value_on_one_line(self):
        text = ("Case Reference : LON/00AA/LSC/2025/0001\r\n"
                "Applicant : Mr A Example\r\n"
                "Representative : None\r\n"
                "Respondent : Example Homes Limited\r\n"
                "Type of Application : Service charges\r\n")
        self.assertEqual(self.parties(text), ("Mr A Example", "Example Homes Limited"))

    def test_label_colon_and_value_on_separate_lines(self):
        text = ("Applicant\r\n\t\r\n:\t\r\nMs B Example\r\n\r\n\r\n"
                "Representative\r\n\t \r\n  :\t\r\nExample LLP\r\n\r\n"
                "Respondent\r\n\t\r\n:\t\r\nExample Marina Ltd\r\n\r\n")
        self.assertEqual(self.parties(text), ("Ms B Example", "Example Marina Ltd"))

    def test_label_alone_on_its_line_with_the_name_below(self):
        text = ("Property \r\n59 Example Way, Hayes \r\n \r\n"
                "Tenant \r\n \r\nMs C Example \r\n \r\n"
                "Tenant’s Representative \r\nNone \r\n \r\n"
                "Landlord \r\nExample Estates Ltd \r\n")
        self.assertEqual(self.parties(text), ("Ms C Example", "Example Estates Ltd"))

    def test_label_and_name_in_a_table_row(self):
        text = "Landlord\tExample Housing Trust\r\n\r\n\r\nTenant\t\r\nMs D Example\r\n"
        self.assertEqual(self.parties(text), ("Ms D Example", "Example Housing Trust"))

    def test_a_role_after_the_label_is_not_part_of_the_name(self):
        text = ("Applicant tenant : Mr E Example\r\n\r\n"
                "Respondent (Landlord) : Example Places Limited\r\n")
        self.assertEqual(self.parties(text), ("Mr E Example", "Example Places Limited"))

    def test_the_leaseholders_as_a_party_are_kept(self):
        # A bare role is a label; "The Leaseholders" is how dispensation
        # applications name the respondents.
        text = "Applicant : Example Management Ltd\r\nRespondent : The Leaseholders\r\n"
        self.assertEqual(self.parties(text), ("Example Management Ltd", "The Leaseholders"))

    def test_a_case_transferred_from_the_county_court(self):
        text = ("Applicant/Claimant\r\n\t:\tExample Court Management Company Limited\r\n\r\n"
                "Representative\r\n\t:\tMs M Example (Counsel)\r\n\r\n"
                "Respondent/Defendant\r\n\t\r\n:\t\r\nMs N Example\r\n"
                "Representative\t:\tIn person\r\n")
        self.assertEqual(self.parties(text),
                         ("Example Court Management Company Limited", "Ms N Example"))

    def test_a_label_in_capitals_with_the_name_after_it(self):
        # Wales decisions. In capitals the label cannot be the start of a
        # sentence, so no colon is needed.
        text = ("TRIBUNAL Mr A Chair\nMs B Member FRICS\n"
                "APPLICANTS Mrs P Example and Mr R Example\n"
                "RESPONDENT The County Council of Example\n"
                "RESPONDENT REPRESENTATIVE Mr Q Example (Solicitor)\n")
        self.assertEqual(self.parties(text),
                         ("Mrs P Example and Mr R Example", "The County Council of Example"))

    def test_an_act_title_wrapped_in_capitals_is_not_a_party(self):
        text = ("IN THE MATTER OF AN APPLICATION UNDER THE\n"
                "LANDLORD AND TENANT ACT 1985\n"
                "AND SECTION 20C OF THE LANDLORD AND\n"
                "TENANT ACT 1985\n")
        self.assertEqual(self.parties(text), (None, None))

    def test_a_label_cut_short_or_run_on_is_not_a_party(self):
        text = "Applicant : Type of\nRespondent : Respondent landlord’s representative\n"
        self.assertEqual(self.parties(text), (None, None))

    def test_a_representative_is_not_the_party(self):
        text = "APPLICANT REPRESENTATIVE Mr S Example (Counsel)\nRESPONDENT Example Ltd\n"
        self.assertIsNone(E.extract_applicant(text))

    def test_a_rent_notice_puts_label_and_name_on_one_line(self):
        text = ("First-tier Tribunal – Property Chamber File Ref No. BIR/00AA/F77/2023/0001\r\n"
                "Notice of the Tribunal Decision\r\nRent Act 1977 Schedule 11\r\n"
                "Address of Premises The Tribunal members were\r\n"
                "Flat A, 20 Example Road, Birmingham\r\nMr V Example FRICS\r\n"
                "Landlord Example Housing Trust\r\nTenant Miss K Example\r\n"
                "1. The fair rent is £100 Per Week\r\n")
        self.assertEqual(self.parties(text), ("Miss K Example", "Example Housing Trust"))

    def test_outside_a_rent_notice_a_label_and_words_are_prose(self):
        text = ("Tenant Fees Act 2019 applies to the deposit.\r\n"
                "Landlord Licensing Schemes are run by the council.\r\n")
        self.assertEqual(self.parties(text), (None, None))

    def test_appellant_before_the_label(self):
        text = "Appellant/applicant\t:\tMr T Example\r\nRepresentative\r\n\t:\tMr U Example\r\n"
        self.assertEqual(E.extract_applicant(text), "Mr T Example")

    def test_claimant_before_the_label(self):
        text = ("On transfer from the County Court, claim number B00XX000\n"
                "Claimant/Applicant: EXAMPLE RESIDENTIAL LIMITED\n"
                "Defendant/Respondent: MR. R EXAMPLE\n")
        self.assertEqual(self.parties(text), ("EXAMPLE RESIDENTIAL LIMITED", "MR. R EXAMPLE"))

    def test_columns_of_labels_give_no_party(self):
        # Every label, then every colon, then every value: which value belongs
        # to which label cannot be told, so neither party is read.
        text = ("Case Reference \r\nProperty \r\nApplicants \r\nRepresentative \r\n"
                "Respondents \r\nRepresentative \r\nType of Application \r\n"
                ": \r\n: \r\n: \r\n: \r\n: \r\n: \r\n: \r\n"
                "LON/00AA/HMF/2025/0002 \r\nFlat 1, Example Villa \r\n(1) \r\n(2) \r\n"
                "Ann Example, \r\nBob Example \r\n")
        self.assertEqual(self.parties(text), (None, None))

    def test_a_heading_after_the_colon_is_not_a_name(self):
        text = ("Applicant (Tenant) \r\n: \r\n: \r\n: \r\n"
                "Respondent (Landlord) : \r\nType of application \r\nTribunal members \r\n"
                ": \r\n: \r\nCAM/00AA/MNR/2025/0003 \r\n")
        self.assertEqual(self.parties(text), (None, None))

    def test_a_fair_rent_notice_with_the_names_left_blank(self):
        text = ("Notice of the Tribunal Decision \r\nRent Act 1977 Schedule 11 \r\n"
                "Landlord \r\nTenant \r\n1. The fair rent is \r\n£200 per week \r\n")
        self.assertEqual(self.parties(text), (None, None))

    def test_names_given_before_their_labels_are_not_guessed(self):
        text = ("B E T W E E N:\nEXAMPLE HOMES LIMITED\nApplicant\n-and-\n"
                "MR L EXAMPLE\nRespondent\n____________________\nDECISION\n")
        self.assertEqual(self.parties(text), (None, None))

    def test_a_sentence_carrying_on_is_not_a_name(self):
        text = "made on behalf of the\r\nApplicant\r\nwho did not attend the hearing.\r\n"
        self.assertIsNone(E.extract_applicant(text))

    def test_a_party_mentioned_in_prose_is_not_a_name(self):
        text = ("The tribunal considered the written submissions.\r\n"
                "The Applicant objects to the rent set by the rent officer.\r\n"
                "Respondent said nothing further.\r\n")
        self.assertEqual(self.parties(text), (None, None))

    def test_a_numbered_paragraph_is_not_a_name(self):
        text = "made on behalf of the\r\nApplicant \r\n19. Also on 15 April the landlord replied.\r\n"
        self.assertIsNone(E.extract_applicant(text))

    def test_a_numbered_list_of_parties_is_kept(self):
        text = "Applicants : (1) Mr F Example\r\n(2) Ms G Example\r\nRespondent : 1. Example Ltd\r\n"
        self.assertEqual(self.parties(text), ("(1) Mr F Example", "1. Example Ltd"))

    def test_only_the_header_is_read(self):
        # A label at the start of a line far into the reasons is a heading or
        # a wrapped sentence, not the header block.
        body = "The tribunal finds the works were reasonably incurred. " * 150
        text = ("FIRST-TIER TRIBUNAL\r\n" + body +
                "\r\nApplicant \r\nTYPED ANNOTATIONS TO THE DRAFT LEASE\r\n")
        self.assertIsNone(E.extract_applicant(text))


class TestPartiesAreRecomputed(unittest.TestCase):
    """Stage 3 used to fill applicant and respondent only when they were
    empty, so a wrong value from an earlier run was kept for good."""

    def test_an_earlier_wrong_value_is_replaced_or_cleared(self):
        header = ("FIRST-TIER TRIBUNAL PROPERTY CHAMBER (RESIDENTIAL PROPERTY)\r\n"
                  "Case Reference : LON/00AA/LSC/2025/0004\r\n")
        decisions = [
            {"url": "https://example.test/named",
             "full_text": header + "Applicant : Mr H Example\r\nRespondent : Example Freeholds Ltd\r\n",
             "applicant": "Representative", "respondent": "Type of Application"},
            {"url": "https://example.test/columns",
             "full_text": header + "Applicant \r\nRespondent \r\n: \r\n: \r\nMr J Example\r\n",
             "applicant": "Respondent", "respondent": ": Mr J Example"},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "decisions.json"
            path.write_text(json.dumps({"metadata": {}, "decisions": decisions}))
            with mock.patch.object(sys, "argv", ["extract_structured_fields.py", "--input", str(path)]), \
                 contextlib.redirect_stdout(io.StringIO()):
                E.main()
            named, columns = json.loads(path.read_text())["decisions"]

        self.assertEqual((named["applicant"], named["respondent"]),
                         ("Mr H Example", "Example Freeholds Ltd"))
        self.assertNotIn("applicant", columns)
        self.assertNotIn("respondent", columns)


class TestFieldsDoNotOutliveTheirText(unittest.TestCase):
    """A decision with no text was passed over before its fields were cleared,
    so what had been read from text no longer held stayed on the record. The
    enricher drops a decision's text when its PDF is replaced. If the new PDF
    is a scan, the parties named in the old one went on being published."""

    READ_EARLIER = {
        "applicant": "Mr H Example", "respondent": "Example Freeholds Ltd",
        "tribunal_members": ["Judge A Example"], "presiding_judge": "Judge A Example",
        "decision_outcome": "The application is dismissed.", "financial_amounts": [100.0],
        "hearing_date": "2025-01-01", "legal_acts_cited": ["Housing Act 2004"],
    }

    def test_a_decision_with_no_text_keeps_nothing_that_was_read_from_text(self):
        for text in ("", None, "1 Example Road, London E1 1AA"):
            with self.subTest(text=text), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "decisions.json"
                held = {"url": "https://example.test/replaced", "full_text": text,
                        "property_address": "1 Example Road, London E1 1AA",
                        "case_reference": "LON/00AA/LSC/2025/0004", **self.READ_EARLIER}
                path.write_text(json.dumps({"metadata": {}, "decisions": [held]}))
                with mock.patch.object(sys, "argv", ["extract_structured_fields.py", "--input", str(path)]), \
                     contextlib.redirect_stdout(io.StringIO()):
                    E.main()
                decision, = json.loads(path.read_text())["decisions"]

                self.assertEqual(sorted(self.READ_EARLIER), sorted(E.RECOMPUTED_FIELDS))
                self.assertEqual([f for f in E.RECOMPUTED_FIELDS if f in decision], [])
                # What GOV.UK's index gives is not read from the text, and stays.
                self.assertEqual(decision["case_reference"], "LON/00AA/LSC/2025/0004")
                self.assertEqual(decision["property_address"], "1 Example Road, London E1 1AA")


class TestDecisionOutcome(unittest.TestCase):
    def test_does_not_duplicate_the_tribunal_prefix(self):
        text = "The tribunal determines that the service charge is payable.  Next."
        outcome = E.extract_decision_outcome(text)
        self.assertEqual(outcome, "The tribunal determines that the service charge is payable")
        self.assertNotIn("The tribunal The tribunal", outcome)

    def test_keeps_the_verb(self):
        text = "The tribunal orders that the landlord repay 4,500 pounds to the tenant.  Next."
        self.assertIn("orders", E.extract_decision_outcome(text))

    def test_rejects_layout_rules(self):
        self.assertIsNone(E._truncate_outcome("_________________________________"))

    def test_rejects_bare_headings(self):
        self.assertIsNone(E._truncate_outcome("The Decision of the Tribunal"))

    def test_keeps_a_real_finding(self):
        finding = "The application is dismissed because the notice was invalid"
        self.assertEqual(E._truncate_outcome(finding), finding)

    # The layouts below are copied from real decisions, with the details
    # changed. The first pattern used to take whatever followed the word
    # DECISION, which on most decisions is the title on the cover page, so the
    # "outcome" was the copyright line under it, or the next heading, or the
    # notice that the hearing was held remotely. More than a fifth of the
    # published outcomes were one of those.

    def outcome(self, text):
        return E._truncate_outcome(E.extract_decision_outcome(text))

    def test_reads_past_the_copyright_line_on_the_cover_page(self):
        text = (
            "Date of Decision               :\t 5 December 2023\r\n\r\n"
            "_______________________________________________\r\n\r\n"
            "DECISION\r\n\r\n\r\n\r\n\r\n© CROWN COPYRIGHT 2023\r\n\r\n"
            "ORDER\r\n"
            "1.\tThe Tribunal determines that the price payable for the freehold is £1,275.\r\n"
            "2.\tThe Tribunal makes no order for costs.\r\n"
        )
        self.assertEqual(
            self.outcome(text),
            "The Tribunal determines that the price payable for the freehold is £1,275.")

    def test_reads_the_finding_under_a_summary_heading(self):
        text = (
            "Date of decision \t: \t19 November 2022\r\n\r\n\r\n\r\n"
            "DECISION  \r\n\r\n\r\n\r\n© CROWN COPYRIGHT   \r\n \r\n\r\n\r\n"
            "Summary of the Decision of the Tribunal  \r\n\r\n"
            "The Tribunal determines that there has been a breach of clause 3.16 of the lease.\r\n\r\n"
            "Background\r\n\r\n"
            "1. The Applicant is the freeholder of the building.\r\n"
        )
        self.assertEqual(
            self.outcome(text),
            "The Tribunal determines that there has been a breach of clause 3.16 of the lease.")

    def test_leaves_the_heading_and_the_item_number_out(self):
        text = (
            "DECISION\n\n\n"
            "Decisions of the tribunal\n"
            "(1)\tThe tribunal determines that the sum of £1,530.16 is payable by the Respondent.\n"
            "(2)\tThe tribunal makes no order under section 20C.\n"
        )
        self.assertEqual(
            self.outcome(text),
            "The tribunal determines that the sum of £1,530.16 is payable by the Respondent.")

    def test_skips_the_notice_that_the_hearing_was_remote(self):
        text = (
            "DECISION\n\n© CROWN COPYRIGHT 2021\n\n"
            "Covid-19 pandemic: description of hearing\n\n"
            "This has been a remote hearing on the papers which has not been objected to by "
            "the parties. A face to face hearing was not held because all issues could be "
            "determined on paper.\n\n"
            "Decisions of the tribunal\n\n"
            "(1) The tribunal grants dispensation from the consultation requirements.\n"
        )
        self.assertEqual(
            self.outcome(text),
            "The tribunal grants dispensation from the consultation requirements.")

    def test_a_remote_hearing_notice_joined_to_its_heading_is_skipped(self):
        text = (
            "DECISION\n\n"
            "Covid-19 pandemic: description of hearing: This has been a remote hearing on the "
            "papers. All issues could be determined on paper.\n\n"
            "Decision of the tribunal\n"
            "The application is refused.\n"
        )
        self.assertEqual(self.outcome(text), "The application is refused.")

    def test_reads_the_decision_section_when_the_title_is_followed_by_background(self):
        text = (
            "DECISION\n\n"
            "Background\n\n"
            "1. On 20 October 2025 the Landlord served a notice proposing a new rent of £725 "
            "per calendar month.\n\n"
            "Decision\n\n"
            "20. Therefore, the Tribunal determines the market rent at £504 per calendar month.\n"
        )
        self.assertEqual(
            self.outcome(text),
            "Therefore, the Tribunal determines the market rent at £504 per calendar month.")

    def test_reads_a_second_title_when_the_first_has_only_the_copyright_line(self):
        text = (
            "DECISION\n\n\n\nCROWN COPYRIGHT\n2023\n \n"
            "DECISION\n\n"
            "The Tribunal has determined the questions arising under the Mobile Homes Act 1983.\n\n"
            " THE PARTIES\n"
        )
        self.assertEqual(
            self.outcome(text),
            "The Tribunal has determined the questions arising under the Mobile Homes Act 1983.")

    def test_a_lead_in_takes_the_item_that_follows_it(self):
        text = (
            "DECISION\n\n"
            "The Tribunal determines that:\n\n"
            "(1) The service charges for 2021 are payable in full.\n\n"
            "(2) No order is made under section 20C.\n"
        )
        self.assertEqual(
            self.outcome(text),
            "The Tribunal determines that: (1) The service charges for 2021 are payable in full.")

    def test_a_paragraph_number_without_a_full_stop_is_left_out(self):
        text = (
            "Decision\n"
            "28 The Tribunal is satisfied that the Property should have been licensed.\n"
        )
        self.assertEqual(
            self.outcome(text),
            "The Tribunal is satisfied that the Property should have been licensed.")

    def test_reads_the_finding_under_a_costs_decision_title(self):
        text = (
            "Date of Decision\t:\t10th April 2025\r\n\r\n\r\n"
            "COSTS DECISION\r\n\r\n"
            "(1)\tThe Respondent shall reimburse the Applicant his Tribunal fees totalling £330.\r\n"
            "(2)\tThe Respondent shall pay the Applicant’s further costs.\r\n"
        )
        self.assertEqual(
            self.outcome(text),
            "The Respondent shall reimburse the Applicant his Tribunal fees totalling £330.")

    def test_a_short_first_line_of_a_wrapped_paragraph_is_not_a_heading(self):
        text = (
            "DECISION\n\n"
            "The Respondent is ordered to pay to the Applicant\n"
            "the sum of £2,400 within 28 days.\n"
        )
        self.assertEqual(
            self.outcome(text),
            "The Respondent is ordered to pay to the Applicant the sum of £2,400 within 28 days.")

    def test_keeps_findings_that_do_not_name_the_tribunal(self):
        for finding in (
            "The insurance costs incurred by the Respondent are recoverable from the Applicants.",
            "The Respondents’ contributions towards the annual management fee are reduced by 60%.",
            "Example Properties Limited is substituted as Respondent in place of Example Services Limited.",
            "The Final Notices issued by the Respondent to each of the Applicants are cancelled.",
            "The Respondent shall remove the fence erected on the Applicant’s pitch.",
            "By consent, the cases are stayed until 14th December 2021.",
        ):
            with self.subTest(finding=finding):
                self.assertEqual(self.outcome("DECISION\n\n" + finding + "\n"), finding)

    def test_wide_spacing_does_not_hide_a_finding(self):
        # The length limit is on the sentence as published, after runs of
        # spaces and tabs from a PDF table have been collapsed.
        text = (
            "The Applicant has been successful and the Tribunal orders that the Respondent"
            + " \t" * 300 + "should pay the fees of £341.  Next."
        )
        self.assertEqual(
            self.outcome(text),
            "The tribunal orders that the Respondent should pay the fees of £341")

    def test_an_address_number_does_not_end_the_paragraph(self):
        text = (
            "DECISION\n"
            "16 We therefore confirm the Rent Officer’s determination that the fair rent for\n"
            "162 Example Road, Maesteg is £64.00 pw.\n\n"
            "DATED this 10th day of December 2013\n"
        )
        self.assertEqual(
            self.outcome(text),
            "We therefore confirm the Rent Officer’s determination that the fair rent for "
            "162 Example Road, Maesteg is £64.00 pw.")

    def test_keeps_a_finding_in_the_first_person(self):
        text = "DECISION\n\nWe confirm the improvement notice.\n"
        self.assertEqual(self.outcome(text), "We confirm the improvement notice.")

    def test_the_reasons_are_not_the_outcome(self):
        # Under "Determination" alone, or "Reasons for the decision", the
        # first paragraph is usually where the reasoning starts.
        for heading in ("Determination", "REASONS FOR THE DECISION"):
            with self.subTest(heading=heading):
                text = (
                    heading + "\n\n"
                    "Initially, the Tribunal had difficulty identifying what the Applicant "
                    "was challenging and found the evidence unclear.\n"
                )
                self.assertIsNone(self.outcome(text))

    def test_the_tribunals_determination_is_a_decision_heading(self):
        text = (
            "The Tribunal’s Determination\n\n"
            "The premium payable for the new lease is £65,353.\n"
        )
        self.assertEqual(self.outcome(text), "The premium payable for the new lease is £65,353.")

    def test_a_finding_far_into_a_paragraph_does_not_make_it_an_outcome(self):
        text = (
            "DECISION\n\n"
            + "The Property is a mid terraced dwelling with three bedrooms. " * 4
            + "The Tribunal found it to be in fair repair.\n"
        )
        self.assertIsNone(self.outcome(text))

    def test_a_wrapped_first_line_without_a_verb_is_not_a_heading(self):
        text = (
            "Date of Decision 6 December 2018\n"
            "DECISION\n"
            "The Tribunal refuses dispensation from the consultation\n"
            "requirements of S.20 Landlord and Tenant Act 1985.\n"
            "1\n\n"
            "1. This is an application for dispensation.\n"
        )
        self.assertEqual(
            self.outcome(text),
            "The Tribunal refuses dispensation from the consultation requirements of S.20 "
            "Landlord and Tenant Act 1985.")

    def test_keeps_a_finding_whose_verb_ends_a_long_sentence(self):
        finding = (
            "The appeal against the financial penalty notice issued on 17th March 2022 "
            "against Example Co Ltd (“A1”) in relation to 25 Example Mansions, 1 Example "
            "Road South, London E11 1ZZ (“the property”), a flat on the second floor of a "
            "purpose-built block, is dismissed."
        )
        self.assertGreater(len(finding), 200)
        text = (
            "DECISION\n\n\n"
            "Decision of the tribunal \n"
            "(1)\t" + finding + " Example Co Ltd is ordered to pay £15,000.\n"
            "(2)\tThe second appeal is allowed.\n"
        )
        self.assertEqual(self.outcome(text), finding)

    def test_stops_at_the_remote_hearing_notice_after_a_finding(self):
        text = (
            "DECISION\n\n"
            "The market rent as at 11 February 2022 is £1250 per month.\n"
            "This has been a remote hearing which has been consented to by the parties.\n"
        )
        self.assertEqual(
            self.outcome(text), "The market rent as at 11 February 2022 is £1250 per month.")

    def test_a_paragraph_describing_the_application_is_not_an_outcome(self):
        text = (
            "DECISION\n\n"
            "This is an application for the determination of a new pitch fee under the "
            "Mobile Homes Act 1983.\n\n"
            "The pitch is on a protected site.\n"
        )
        self.assertIsNone(self.outcome(text))

    def test_a_paragraph_of_reasoning_under_a_decision_heading_is_not_an_outcome(self):
        text = (
            "DECISION\n\n"
            "27. The Tribunal reaches its decision on the evidence adduced by the Applicant "
            "and its own knowledge and experience.\n"
        )
        self.assertIsNone(self.outcome(text))

    def test_a_cover_page_with_no_finding_gives_no_outcome(self):
        text = (
            "DECISION\n\n\n\n© CROWN COPYRIGHT 2020\n\n\n"
            "Facts\n\n"
            "On 3rd December 2019 I directed that the Respondent must prepare a Statement of Case.\n"
        )
        self.assertIsNone(self.outcome(text))

    def test_a_quoted_statute_is_not_a_finding(self):
        text = (
            "Section 44 sets out the amount of the order:\n"
            "(1) Where the First-tier Tribunal decides to make a rent repayment order under "
            "section 43 in favour of a tenant, the amount is to be determined in accordance "
            "with this section.\n\n"
            "The Tribunal orders the Respondent to repay £2,400 to the Applicant.  Next."
        )
        self.assertEqual(
            self.outcome(text),
            "The tribunal orders the Respondent to repay £2,400 to the Applicant")

    def test_a_condition_is_not_a_finding(self):
        text = (
            "If the Tribunal decides there is not a good reason, the application will be "
            "struck out. The Applicant asks that the Tribunal determines a lower rent.  Next."
        )
        self.assertIsNone(self.outcome(text))

    def test_rejects_what_is_not_a_finding(self):
        for value in (
            "© CROWN COPYRIGHT 2024",
            "© Crown Copyright 2020 Reasons for decision",
            "Summary of Decision",
            "Decisions of the tribunal",
            "The tribunal’s summary decision",
            "Description of hearing",
            "Covid-19 pandemic: description of hearing",
            "The Application",
            "Introduction",
            "This is a formal order of the Tribunal which must be complied with by the parties.",
            "This has been a remote determination on the papers which the parties are taken "
            "to have consented to. All issues could be determined on paper.",
            "Introduction This is an application for the determination of service charges.",
            "The Applicant seeks an order for the appointment of a manager.",
        ):
            with self.subTest(value=value):
                self.assertIsNone(E._truncate_outcome(value))


class TestLegalActs(unittest.TestCase):
    def setUp(self):
        E.rejected_act_years.clear()

    def test_commonhold_act_does_not_invent_a_leasehold_reform_act(self):
        acts = E.extract_legal_acts("under the Commonhold and Leasehold Reform Act 2002")
        self.assertIn("Commonhold and Leasehold Reform Act 2002", acts)
        self.assertNotIn("Leasehold Reform Act 2002", acts)

    def test_local_government_act_does_not_invent_a_housing_act(self):
        acts = E.extract_legal_acts("Schedule 10 to the Local Government and Housing Act 1989")
        self.assertIn("Local Government and Housing Act 1989", acts)
        self.assertNotIn("Housing Act 1989", acts)

    def test_real_leasehold_reform_act_still_matches(self):
        self.assertIn("Leasehold Reform Act 1967",
                      E.extract_legal_acts("section 9 of the Leasehold Reform Act 1967"))

    def test_ocr_corrupted_years_are_dropped(self):
        for corrupt in ("Landlord and Tenant Act 1085", "Housing Act 2994",
                        "Landlord and Tenant Act 1298"):
            self.assertEqual(E.extract_legal_acts(corrupt), [], corrupt)

    def test_dropped_years_are_reported(self):
        E.extract_legal_acts("Housing Act 2994")
        self.assertEqual(E.rejected_act_years["Housing Act 2994"], 1)

    def test_multiple_acts_in_one_document(self):
        acts = E.extract_legal_acts(
            "the Landlord and Tenant Act 1985 and the Housing Act 2004 and the Rent Act 1977")
        self.assertEqual(
            set(acts),
            {"Landlord and Tenant Act 1985", "Housing Act 2004", "Rent Act 1977"})


class TestFinancialAmounts(unittest.TestCase):
    def test_single_decimal_place_is_not_truncated(self):
        self.assertEqual(E.extract_financial_amounts("£10.5"), [10.5])

    def test_space_after_the_sign(self):
        self.assertEqual(E.extract_financial_amounts("£ 500"), [500.0])

    def test_thousands_separators(self):
        self.assertEqual(E.extract_financial_amounts("£1,234.56"), [1234.56])

    def test_deduplicates_preserving_order(self):
        self.assertEqual(E.extract_financial_amounts("£20 then £10 then £20"), [20.0, 10.0])


class TestDates(unittest.TestCase):
    def test_hearing_date_is_iso(self):
        self.assertEqual(E.extract_hearing_date("Date of Hearing :  12th March 2021\n"),
                         "2021-03-12")

    def test_numeric_hearing_date_is_iso_and_day_first(self):
        self.assertEqual(E.extract_hearing_date("Hearing Date:  10/5/19\n"), "2019-05-10")

    def test_ordinal_without_a_space(self):
        self.assertEqual(E._normalise_date("12thMarch 2021"), "2021-03-12")

    def test_uppercase_ordinal(self):
        self.assertEqual(E._normalise_date("12TH MARCH 2021"), "2021-03-12")

    def test_impossible_date_is_rejected(self):
        self.assertIsNone(E._normalise_date("31 November 2023"))
        self.assertIsNone(E._to_iso(2024, 2, 30))

    def test_valid_leap_day(self):
        self.assertEqual(E._to_iso(2024, 2, 29), "2024-02-29")


class TestDecisionDateRepair(unittest.TestCase):
    def test_typo_year_is_corrected_from_published_at(self):
        decisions = [{"decision_date": "2925-03-13", "published_at": "2025-03-20T10:00:00Z"}]
        self.assertEqual(E.fix_decision_dates(decisions), 1)
        self.assertEqual(decisions[0]["decision_date"], "2025-03-13")

    def test_correction_producing_an_impossible_date_is_skipped(self):
        # 29 February is real in 2924 (divisible by 4) but not in 2023.
        decisions = [{"decision_date": "2924-02-29", "published_at": "2023-03-05T10:00:00Z"}]
        self.assertEqual(E.fix_decision_dates(decisions), 0)
        self.assertEqual(decisions[0]["decision_date"], "2924-02-29")

    def test_a_sane_date_is_left_alone(self):
        decisions = [{"decision_date": "2024-06-01", "published_at": "2024-06-10T10:00:00Z"}]
        self.assertEqual(E.fix_decision_dates(decisions), 0)
        self.assertEqual(decisions[0]["decision_date"], "2024-06-01")


class TestRegionCodes(unittest.TestCase):
    def test_alternation_is_deterministic(self):
        # A set's iteration order varies between interpreter runs, which made
        # the compiled pattern — and the regex cache key — unstable.
        self.assertEqual(E.REGION_CODE_ALTERNATION,
                         '|'.join(sorted(E.VALID_REGION_CODES, key=lambda c: (-len(c), c))))

    def test_longer_codes_sort_first(self):
        codes = E.REGION_CODE_ALTERNATION.split('|')
        self.assertGreaterEqual(len(codes[0]), len(codes[-1]))


class TestCaseReferenceRepair(unittest.TestCase):
    """Where a title holds no reference, the index gives none and the one held
    from an earlier run is kept. An older title parser took whatever followed
    the last colon, so for a few decisions the value held is the end of the
    address. The text was never searched for the real one, because a value was
    already there."""

    TEXT = ("FIRST-TIER TRIBUNAL PROPERTY CHAMBER\n"
            "Case reference : LON/00AB/LSC/2026/0001\n"
            "Property : 1 Example Road, London E1 1AA\n")

    def repair(self, **fields):
        decision = {"region_code": "LON", "full_text": self.TEXT, **fields}
        counts = E.fix_case_references([decision])
        return decision, counts

    def test_the_end_of_the_address_is_not_a_reference(self):
        decision, counts = self.repair(
            case_reference="1 Example Road, London E1 1AA",
            property_address="1 Example Road, London E1 1AA: 1 Example Road, London E1 1AA",
            full_text="")
        self.assertEqual(decision["case_reference"], "")
        self.assertEqual(counts, (1, 0))

    def test_the_real_reference_is_then_found_in_the_text(self):
        # The region was already known, and the search used to run only when
        # it was not.
        decision, counts = self.repair(
            case_reference="London E1 1AA",
            property_address="Flats 1-4: 1 Example Road: London E1 1AA")
        self.assertEqual(decision["case_reference"], "LON/00AB/LSC/2026/0001")
        self.assertEqual(counts, (1, 1))

    def test_characters_that_cannot_be_seen_do_not_hide_an_echo(self):
        decision, _ = self.repair(
            case_reference="\u200b1 Example Road, London E1 1AA\u200b",
            property_address="Example House: 1 Example Road, London E1 1AA")
        self.assertEqual(decision["case_reference"], "LON/00AB/LSC/2026/0001")

    def test_a_missing_reference_is_found_in_the_text(self):
        decision, counts = self.repair(case_reference="",
                                       property_address="1 Example Road, London E1 1AA")
        self.assertEqual(decision["case_reference"], "LON/00AB/LSC/2026/0001")
        self.assertEqual(counts, (0, 1))

    def test_a_full_stop_after_a_reference_in_the_text_is_not_part_of_it(self):
        decision, _ = self.repair(
            case_reference="", property_address="1 Example Road",
            full_text="Case reference LON/00AB/LSC/2026/0001. The Tribunal decides")
        self.assertEqual(decision["case_reference"], "LON/00AB/LSC/2026/0001")

    def test_a_full_stop_held_after_a_reference_is_removed(self):
        decision, _ = self.repair(case_reference="LON/00AB/LSC/2026/0001.",
                                  property_address="1 Example Road, London E1 1AA")
        self.assertEqual(decision["case_reference"], "LON/00AB/LSC/2026/0001")

    def test_characters_that_cannot_be_seen_are_taken_out_of_a_reference(self):
        decision, _ = self.repair(case_reference="LON/00AB/LSC/2026/0001\u200b",
                                  property_address="1 Example Road, London E1 1AA")
        self.assertEqual(decision["case_reference"], "LON/00AB/LSC/2026/0001")

    def test_a_reference_is_left_alone(self):
        for held in ("LON/00AB/LSC/2026/0099", "LC-2023-000710",
                     "LON/00AB/LSC/2026/0001 & LON/00AB/LVM/2026/0011", "MAN/00AB/F77/2024/0650 (Revised)"):
            with self.subTest(held=held):
                decision, counts = self.repair(case_reference=held,
                                               property_address="1 Example Road, London E1 1AA")
                self.assertEqual(decision["case_reference"], held)
                self.assertEqual(counts, (0, 0))

    def test_a_reference_is_kept_when_the_address_merely_has_a_colon(self):
        decision, _ = self.repair(case_reference="LON/00AB/LSC/2026/0099",
                                  property_address="Flat 2: The Annexe, 1 Example Road")
        self.assertEqual(decision["case_reference"], "LON/00AB/LSC/2026/0099")

    def test_no_text_and_no_reference_stays_empty(self):
        decision, counts = self.repair(case_reference="", property_address="1 Example Road",
                                       full_text="")
        self.assertEqual(decision["case_reference"], "")
        self.assertEqual(counts, (0, 0))

    def test_the_region_is_then_read_from_the_reference_found(self):
        decision = {"case_reference": "", "region_code": "",
                    "property_address": "1 Example Road, London E1 1AA", "full_text": self.TEXT}
        E.fix_case_references([decision])
        E.fix_missing_region_codes([decision])
        self.assertEqual(decision["region_code"], "LON")
        self.assertEqual(decision["case_reference"], "LON/00AB/LSC/2026/0001")


if __name__ == "__main__":
    unittest.main(verbosity=2)
