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


if __name__ == "__main__":
    unittest.main(verbosity=2)
