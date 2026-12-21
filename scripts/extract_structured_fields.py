#!/usr/bin/env python3
"""
Extract structured fields from tribunal decision full_text using regex.

Reads tribunal_decisions_full.json and extracts additional structured fields
from the existing full_text content:
  - Applicant and respondent, from the header block
  - Tribunal members and presiding judge
  - Decision outcome
  - Financial amounts (£ values)
  - Hearing date
  - Legal acts cited

Usage:
    python3 extract_structured_fields.py [--input FILE] [--output FILE]
"""

import argparse
import json
import os
import re
import time
from collections import Counter
from datetime import datetime

VALID_REGION_CODES = {'LON', 'CHI', 'MAN', 'BIR', 'CAM', 'HAV', 'NS', 'TR', 'NT', 'VG', 'NAT', 'GB', 'RC', 'WAL'}

# Sorted longest-first so alternation order is deterministic between runs and a
# short code can never win over a longer one that starts with the same letters.
REGION_CODE_ALTERNATION = '|'.join(sorted(VALID_REGION_CODES, key=lambda c: (-len(c), c)))

# Derived purely from full_text, with no upstream source, so each run owns them
# completely — see the clearing step in main().
RECOMPUTED_FIELDS = (
    'applicant',
    'respondent',
    'tribunal_members',
    'presiding_judge',
    'decision_outcome',
    'financial_amounts',
    'hearing_date',
    'legal_acts_cited',
)


# --- Applicant / Respondent extraction ---
#
# The parties are named in the header block at the top of a decision, where
# each label starts a line and its value follows:
#
#   Applicant : Mr A Smith              label, colon, value
#   Applicant \n : \n Mr A Smith        the same, split over lines
#   Landlord <tab> Example Homes Ltd    a table row
#   Tenant \n Mr A Smith                a label alone, the value below it
#   APPLICANT Mr A Smith                a label in capitals, then the value
#   Landlord Example Homes Ltd          the same in a rent notice, a fixed form
#
# Many PDFs come out as columns instead: every label, then every colon, then
# every value. There a label is followed by the next label, or a colon by the
# next colon, and which value belongs to which label cannot be told, so those
# give no party rather than a wrong one. The old patterns accepted any
# whitespace after a label and so published "Representative", "Type of
# Application" and the rest of any sentence that started with "Applicant".

# The header block is near the top. Further in, a line starting with a label is
# a heading or a wrapped sentence.
PARTY_HEADER_CHARS = 6000

_HSPACE = r'[^\S\r\n]'
_ROLE = r'(?:tenant|landlord|lessee|freeholder|leaseholder)s?'

# "Applicant tenant", "Applicant (Tenant)", "Respondent / Landlord", "Applicant/Claimant"
_ROLE_QUALIFIERS = (r'(?:\s*(?:\([^()\r\n]{1,40}\)|/' + _HSPACE + r'*(?:' + _ROLE
                    + r'|claimants?|defendants?)|' + _ROLE + r'))*')


def _party_line(label, space_separates):
    """Label, then a colon, a tab or the end of the line; then the next text.

    A label in capitals needs only a space: it cannot be the first word of a
    sentence, as "Applicant objects to the rent" is. So does any label in a
    rent notice, whose form prints "Landlord Example Homes Ltd".
    """
    separator = r'\s*:|' + _HSPACE + r'*\t|' + _HSPACE + r'*(?=\r?\n)'
    if space_separates:
        separator += r'|' + _HSPACE + r'+'
    return re.compile(
        r'^' + _HSPACE + r'*(?:the' + _HSPACE + r'+)?'
        + r'(?:(?:claimant|defendant|appellant)s?' + _HSPACE + r'*/' + _HSPACE + r'*)?'
        + r'(?:' + label + r's?' + _ROLE_QUALIFIERS + r'(?:' + separator + r')'
        + r'|(?-i:' + label.upper() + r'S?)' + _HSPACE + r'+)'
        + r'\s*([^\r\n]*)',
        re.IGNORECASE | re.MULTILINE)


# In order of preference.
APPLICANT_LABELS = ('applicant', 'tenant', 'lessee')
RESPONDENT_LABELS = ('respondent', 'landlord', 'freeholder')

_PARTY_LINES = {(label, in_notice): _party_line(label, in_notice)
                for label in APPLICANT_LABELS + RESPONDENT_LABELS
                for in_notice in (False, True)}

_RENT_NOTICE = re.compile(r'notice of the tribunal decision', re.IGNORECASE)

# What follows a label when the value is missing or elsewhere.
_NOT_A_NAME = re.compile(
    r'^(?:'
    # another label: "Respondent (Landlord) :", "Applicant’s", "Representative"
    r'(?:the\s+)?(?:(?:first|second|third)\s+)?(?:applicants?|respondents?)\b'
    r'|(?:representatives?|represented by|type of|tribunal|members of|date|dated|venue|hearing'
    r'|address|in the matter|file ref)\b'
    # a label standing alone: "Tenant", "Landlord :", "Tenant’s Representative".
    # "The Leaseholders" is a party, though.
    r'|(?:' + _ROLE + r'|application|property|premises|case ref(?:erence)?|hmcts code)'
    r'(?:\W*$|\s*[:(’\'])'
    r'|(?:and|act)\b'                        # an Act's title wrapped in capitals
    r'|-?and-?\W*$'                         # "Applicant -and- Respondent"
    r'|(?:\d+\.\s*)?the (?:fair )?rent is\b'  # rent notices with the names left blank
    r'|(?:[2-9]|\d{2,})\.\s'                # a numbered paragraph; party lists start at 1
    r')',
    re.IGNORECASE)

# Lower case is a sentence carrying on, except for these.
_LOWER_CASE_PARTY = re.compile(r'(?:the|various|persons|all)\b')


def _extract_party(text, labels):
    head = text[:PARTY_HEADER_CHARS]
    in_notice = bool(_RENT_NOTICE.search(head))
    for label in labels:
        m = _PARTY_LINES[label, in_notice].search(head)
        if m:
            val = re.sub(r'\s+', ' ', m.group(1)).strip(' :')
            if _is_party_name(val):
                return val
    return None


def _is_party_name(val):
    if not 3 < len(val) < 300 or _is_noise(val) or _NOT_A_NAME.match(val):
        return False
    return not (val[0].islower() and not _LOWER_CASE_PARTY.match(val))


def extract_applicant(text):
    """The applicant (or tenant, or lessee) named in the header, or None."""
    return _extract_party(text, APPLICANT_LABELS)


def extract_respondent(text):
    """The respondent (or landlord, or freeholder) named in the header, or None."""
    return _extract_party(text, RESPONDENT_LABELS)


def _is_noise(val):
    """Check if extracted value is noise rather than a real name."""
    noise = [
        'n/a', 'not applicable', 'none', 'unknown', 'the tribunal',
        'see below', 'as above', 'various',
    ]
    lower = val.lower().strip()
    if lower in noise:
        return True
    # Reject if it's mostly numbers or punctuation
    alpha = sum(1 for c in val if c.isalpha())
    if alpha < 3:
        return True
    return False


def _is_bad_short_value(val):
    """Check if a value is a garbage short string (1-3 chars of punctuation/noise)."""
    if not val or not isinstance(val, str):
        return True
    stripped = val.strip()
    if len(stripped) <= 3:
        return True
    return False


# --- Tribunal members extraction ---

def extract_tribunal_members(text):
    """Extract tribunal member names from full_text."""
    members = []

    # Pattern 1: "Tribunal members :" or "Tribunal member :" block
    m = re.search(
        r'Tribunal\s+[Mm]embers?\s*[\t :]+\s*(.+?)(?=Venue|Date of|Date and|Hearing|\n\s*\n\s*\n|DECISION)',
        text, re.DOTALL
    )
    if m:
        block = m.group(1)
        members = _parse_member_block(block)
        if members:
            return members

    # Pattern 2: "Tribunal :" followed by Judge/Tribunal Judge
    m = re.search(
        r'Tribunal\s*[\t :]+\s*((?:(?:Tribunal\s+)?Judge|Deputy).+?)(?=Venue|Date of|Date and|Hearing|\n\s*\n\s*\n|DECISION)',
        text, re.DOTALL
    )
    if m:
        block = m.group(1)
        members = _parse_member_block(block)
        if members:
            return members

    # Pattern 3: "Chairman :" in fair rent decisions
    m = re.search(
        r'(?:The Tribunal members were|Tribunal members were)\s*(.+?)(?=Landlord|Tenant|$)',
        text, re.DOTALL
    )
    if m:
        block = m.group(1)
        members = _parse_member_block(block)
        if members:
            return members

    # Pattern 4: Standalone "Chairman : Name"
    m = re.search(r'Chairman\s*[\t :]+\s*([A-Z][^\n]{5,100})', text)
    if m:
        name = _clean_member_name(m.group(1).strip())
        if name:
            return [name]

    return []


def _parse_member_block(block):
    """Parse a block of text containing member names into a list."""
    members = []
    # Split on newlines
    lines = block.split('\n')
    for line in lines:
        line = line.strip()
        if not line:
            continue
        # Stop at section boundaries
        if re.match(r'(?:Venue|Date|Hearing|DECISION|Application|Property|Case)', line, re.IGNORECASE):
            break
        name = _clean_member_name(line)
        if name:
            members.append(name)
    return members


def _clean_member_name(raw):
    """Clean a raw tribunal member line into a name."""
    # Remove common prefixes/suffixes
    val = raw.strip(' \t:,')
    # Remove trailing date info
    val = re.sub(r'\s+Date[:\s].*$', '', val)
    val = re.sub(r'\s+Dated[:\s].*$', '', val)
    # Remove "(Chair)" "(Chairman)" etc. but keep the name
    val = re.sub(r'\s*\((?:Chair(?:man)?|Presiding)\)\s*', ' ', val, flags=re.IGNORECASE)
    val = val.strip()
    # Must start with a title or name-like character
    if not re.match(r'(?:Mr|Ms|Mrs|Miss|Dr|Prof|Judge|Deputy|Tribunal|Regional|Sir|Dame|[A-Z])', val):
        return None
    # Must be reasonable length
    if len(val) < 4 or len(val) > 150:
        return None
    # Reject lines that are section headers
    if re.match(r'(?:Venue|Date|Type|Case|Property|Hearing|Application|Representative|DECISION)', val, re.IGNORECASE):
        return None
    return val


def _filter_tribunal_members(members):
    """Filter noisy entries from tribunal members list."""
    if not members:
        return []

    noise_re = re.compile(
        r'^(?:Landlords?|Tenants?|Applicants?|Respondents?|Lessees?|Freeholders?|'
        r'None|N/?A|Not applicable|Unknown|'
        r'FHSJA|AISMA|ARLA|RICS|BSc|BA|MA|LLB|MRICS|FRICS|'
        r'See above|As above|Various)$',
        re.IGNORECASE
    )
    postcode_re = re.compile(r'[A-Z]{1,2}\d[A-Z\d]?\s*\d[A-Z]{2}', re.IGNORECASE)

    filtered = []
    for member in members:
        stripped = member.strip()
        if noise_re.match(stripped):
            continue
        if postcode_re.search(member):
            continue
        if '\t' in member and re.search(
            r'\t\s*(?:Applicant|Respondent|Landlord|Tenant)', member, re.IGNORECASE
        ):
            continue
        words = stripped.split()
        if len(words) == 1 and not re.match(
            r'(?:Judge|Deputy|Chairman|Dr|Prof|Sir|Dame)', words[0], re.IGNORECASE
        ):
            continue
        filtered.append(member)

    return filtered[:5]


def extract_presiding_judge(members):
    """Identify the presiding judge from tribunal members list."""
    if not members:
        return None
    for m in members:
        if re.search(r'Judge|Chairman|Chairm', m, re.IGNORECASE):
            return m
    # If no explicit judge title, return the first member
    return members[0] if members else None


# --- Decision outcome extraction ---
#
# The outcome is the first statement of what the tribunal decided. Three
# places are tried in turn:
#
#   1. the first paragraph under a heading that announces the decision:
#      "DECISION", "Decisions of the tribunal", "Summary of the Decision",
#      "The Tribunal's Determination", "Order", "COSTS DECISION";
#   2. the first sentence in which the tribunal determines, orders, decides or
#      grants something;
#   3. the first statement that the application or appeal is dismissed,
#      allowed, granted, refused or struck out.
#
# DECISION is also the title on the cover page of most decisions. What follows
# it there is the copyright line, then another heading, then often a notice
# that the hearing was held remotely. So the lines under a heading are read
# one at a time: furniture is passed over, a further decision heading is
# followed, and any other heading ends the search under that heading.
# Whatever is found must then say what was decided (_FINDING_RE) and must not
# be a paragraph that opens a decision without deciding anything
# (_NOT_A_FINDING_RE). If it fails, the next heading is tried, and so on down
# the list above. A decision with no such statement gets no outcome.

_TRIBUNAL = r"(?:the\s+)?(?:first[\s-]*tier\s+)?(?:tribunal|ftt)(?:[’']s)?"

# A line that is nothing but a heading announcing the decision. "Reasons for
# the decision" is not one, and nor is "Determination" on its own: under
# either the first paragraph is usually where the reasoning starts.
_DECISION_HEADING_RE = re.compile(
    r"^(?![\W\d_]*(?:the\s+)?determinations?[\W_]*$)"
    r"[\W\d_]*"
    r"(?:(?:the|summary|of|costs|varied|final|interim|further"
    r"|provisional|supplemental|amended|corrected|revised|reasoned|substantive"
    r"|first[\s-]*tier|tribunal(?:[’']s)?|ftt)\s+)*"
    r"(?:decisions?|determinations?|orders?)"
    r"(?:\s+(?:summary|and\s+orders?|and\s+reasons))?"
    r"(?:\s+(?:of|made\s+by|by|in)\s+" + _TRIBUNAL + r")?"
    r"(?:\s*[:–-]\s*summary)?"
    r"[\s:.–-]*$",
    re.IGNORECASE,
)

# Lines between a heading and its text that say nothing: the copyright line,
# rules, page numbers, a list marker on a line of its own, the tribunal's
# name, and a note that the decision was amended or corrected.
_OUTCOME_FURNITURE_RE = re.compile(
    r"^.{0,40}crown\s*copy\s*right.{0,60}$"
    r"|^[\W\d_]*$"
    r"|^[\W_]*page\s+\d+(?:\s+of\s+\d+)?[\W_]*$"
    r"|^[\W_]*first[\s-]*tier\s+tribunal[\W_]*(?:property\s+chamber)?[\W_]*"
    r"(?:residential\s+property)?[\W_]*$"
    r"|^[\W_]*property\s+chamber[\W_]*(?:residential\s+property)?[\W_]*$"
    r"|^[\W_]*residential\s+property[\W_]*$"
    r"|^[\W_]*(?:amended|corrected|reviewed|revised|with\s+corrections)\b.{0,70}$",
    re.IGNORECASE,
)

# "(1)", "1.", "a)", "(iv)" or a bullet.
_LIST_MARKER = (
    r"\(\s*(?:\d{1,3}|[A-Za-z]|[ivxIVX]{1,4})\s*\)"
    r"|(?:\d{1,3}|[A-Za-z]|[ivxIVX]{1,4})\s*[.)](?!\d)"
    r"|[•·*]"
)
# A bare paragraph number ("28 The Tribunal ..."), but not the day of a date
# ("20 October 2025 ..."). The number of a house looks the same ("162 Example
# Road"), so in the middle of a paragraph this is only a new item when the
# line before it finished a sentence.
_BARE_NUMBER = (
    r"\d{1,3}(?=\s+[A-Z])(?!\s+(?:January|February|March|April|May|June|July"
    r"|August|September|October|November|December)\b)"
)
_LIST_MARKER_RE = re.compile(r"^\s*(?:" + _LIST_MARKER + r")\s*")
_ANY_MARKER_RE = re.compile(r"^\s*(?:" + _LIST_MARKER + r"|" + _BARE_NUMBER + r")\s*")

# Words that say something was decided, or an amount of money.
_FINDING_RE = re.compile(
    r"\b(?:determine[sd]?|grant(?:s|ed)?|dismiss(?:es|ed)?|refuse[sd]?"
    r"|allow(?:s|ed)?|order(?:s|ed)?|payable|str(?:uck|ikes?)\s+out"
    r"|confirm(?:s|ed)?|var(?:y|ies|ied)|quash(?:es|ed)?|revoke[sd]?"
    r"|dispens\w+|registered|appoint(?:s|ed)?|breach(?:es|ed)?|entitled"
    r"|jurisdiction|satisfied|finds?|found|makes?|decide[sd]?|declare[sd]?"
    r"|conclude[sd]?|shall|liable|recoverable|reduce[sd]?|cancel(?:s|led)?"
    r"|remove[sd]?|substitute[sd]?|stay(?:s|ed)|extend(?:s|ed)?|consents?"
    r"|withdr(?:aws?|ew|awn)|set\s+aside|uph(?:olds?|eld)|remit(?:s|ted)?"
    r"|succeeds?|successful|fails?|failed|valid|invalid)\b"
    r"|£\s*\d",
    re.IGNORECASE,
)

# Openings of paragraphs that begin a decision without deciding anything: the
# notice that a hearing was remote, standard notes, and the account of what
# was applied for. Several contain a word from _FINDING_RE ("all issues could
# be determined on paper", "the Applicant seeks an order").
_NOT_A_FINDING_RE = re.compile(
    r"^[\W\d_]*(?:"
    r"covid|coronavirus"
    r"|(?:important\W+)?description\s+of\s+(?:hearing|determination)"
    r"|this\s+has\s+been\s+a\b"
    r"|this\s+(?:was|is)\s+a\s+remote"
    r"|this\s+is\s+a\s+formal\s+order"
    r"|those\s+parts\s+of\s+this\s+decision"
    r"|in\s+this\s+(?:determination|decision),?\s+statutory\s+references"
    r"|this\s+determination\s+included"
    r"|this\s+decision\s+takes\s+effect"
    r"|(?:introduction|background)\b"
    r"|this\s+(?:is\s+)?an?\s+application"
    r"|by\s+an?\s+application"
    r"|an\s+application\s+(?:was|has)"
    r"|the\s+applicants?\s+(?:seeks?|sought|applied|appl(?:y|ies)"
    r"|ha(?:s|ve)\s+applied|made\s+an\s+application)"
    r"|the\s+application\s+(?:was|is)\s+(?:made|received|dated)"
    r"|the\s+tribunal\s+(?:has\s+)?received"
    r")",
    re.IGNORECASE,
)

_FINDING_SENTENCE_RE = re.compile(
    r'(?:The )?[Tt]ribunal\s+(determines|orders|decides|grants)\s+(.+?)(?:\.\s|\n\s*\n)',
    re.DOTALL,
)

# What comes just before "the Tribunal determines ..." when the words are a
# condition or a quotation rather than a finding: "Where the First-tier
# Tribunal decides to make a rent repayment order" is section 44 of the
# Housing and Planning Act 2016, and was published as the outcome of several
# hundred decisions.
_SUBORDINATE_RE = re.compile(
    r"\b(?:where|if|when|whether|that|unless|until|before|which|or|how|should"
    r"|once|as)\s+(?:(?:the|a|an|this)\s+)?(?:first[\s-]*tier\s+)?$",
    re.IGNORECASE,
)

# A verb that makes a short line a sentence: "The Respondent is ordered to pay
# to the Applicant" is the first line of a paragraph, not a heading.
_CLAUSE_VERB_RE = re.compile(
    r"\b(?:is|are|was|were|shall|will|must|has|have|does|do)\b", re.IGNORECASE)

_RESULT_RE = re.compile(
    r'(?:The )?(?:application|appeal)\s+is\s+'
    r'(dismissed|allowed|granted|refused|struck out)(.{0,200}?)(?:\.\s|\n)',
    re.IGNORECASE | re.DOTALL,
)

# How many lines below a heading to look for its first paragraph, and how
# much of a long paragraph to collect; _cut_outcome() shortens it further.
_HEADING_REACH = 60
_PARAGRAPH_LIMIT = 600
_SENTENCE_LIMIT = 500


def _collapse(text):
    """Text on one line, with each run of whitespace as a single space."""
    return re.sub(r'\s+', ' ', text).strip()


def _strip_list_marker(line):
    return _ANY_MARKER_RE.sub('', line, count=1).lstrip(' \t.:;,–-')


def _starts_new_item(line, previous):
    if _LIST_MARKER_RE.match(line):
        return True
    return bool(_ANY_MARKER_RE.match(line)) and previous[-1:] in '.;'


def _is_heading_line(line, following=''):
    """Whether a line is a heading rather than the start of a paragraph.

    `following` is the line after it. A line of a paragraph wrapped in a PDF
    can be as short as a heading, but the next line then carries the sentence
    on in lower case.
    """
    stripped = _strip_list_marker(line).strip()
    if not stripped or len(stripped) > 70:
        return False
    if stripped[-1] in '.;,:':
        return False
    if '£' in stripped or re.search(r'\d{3}', stripped):
        return False
    if _CLAUSE_VERB_RE.search(stripped):
        return False
    if following.strip()[:1].islower():
        return False
    return len(stripped.split()) <= 9


def _paragraph_under(lines, start):
    """The first paragraph below a decision heading, from lines[start] on.

    None if the first thing below it is another kind of heading.
    """
    parts = []
    for i in range(start, min(start + _HEADING_REACH, len(lines))):
        stripped = lines[i].strip()
        following = lines[i + 1] if i + 1 < len(lines) else ''
        # "The Tribunal determines that:" is finished by the item after it.
        open_ended = bool(parts) and parts[-1].endswith(':')
        if not stripped or _OUTCOME_FURNITURE_RE.search(stripped):
            if parts and not open_ended:
                break
            continue
        if _DECISION_HEADING_RE.match(stripped):
            if parts:
                break
            continue
        if not parts:
            if _is_heading_line(stripped, following):
                return None
            parts.append(_strip_list_marker(stripped))
            continue
        if _is_heading_line(stripped, following) or _NOT_A_FINDING_RE.match(stripped):
            break
        if _starts_new_item(stripped, parts[-1]) and not open_ended:
            break
        parts.append(stripped)
        if sum(len(part) for part in parts) > _PARAGRAPH_LIMIT:
            break
    return ' '.join(parts) or None


def _outcome_candidates(text):
    """Every place an outcome might be, most reliable first."""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if len(line) > 120:
            continue
        lowered = line.lower()
        if 'decision' not in lowered and 'determination' not in lowered and 'order' not in lowered:
            continue
        if _DECISION_HEADING_RE.match(line.strip()):
            paragraph = _paragraph_under(lines, i + 1)
            if paragraph:
                yield paragraph

    for m in _FINDING_SENTENCE_RE.finditer(text):
        if _SUBORDINATE_RE.search(text[max(0, m.start() - 40):m.start()]):
            continue
        sentence = _collapse("The tribunal " + m.group(1) + " " + m.group(2))
        if len(sentence) < _SENTENCE_LIMIT:
            yield sentence

    for m in _RESULT_RE.finditer(text):
        result = _collapse(m.group(0))
        if len(result) < _SENTENCE_LIMIT:
            yield result


def extract_decision_outcome(text):
    """The first statement of what the tribunal decided, or None."""
    for candidate in _outcome_candidates(text):
        outcome = _collapse(candidate)
        if not _is_meaningless_outcome(outcome):
            return outcome
    return None


def _is_meaningless_outcome(outcome):
    """Whether an extracted outcome says nothing about the outcome.

    PDF layout rules ("______"), the copyright line, bare section headings
    ("The Decision of the Tribunal", "Summary of Decision"), the notice that a
    hearing was remote and fragments with almost no letters were all being
    published as if they were findings.
    """
    if not outcome:
        return True
    stripped = outcome.strip()
    letters = sum(1 for c in stripped if c.isalpha())
    if letters < 12:
        return True
    if letters / len(stripped) < 0.5:
        return True
    if _OUTCOME_FURNITURE_RE.search(stripped) or _DECISION_HEADING_RE.match(stripped):
        return True
    if _NOT_A_FINDING_RE.match(stripped):
        return True
    # The finding has to be in the part that is published. A paragraph that
    # only reaches one further on is usually the reasoning.
    return not _FINDING_RE.search(_cut_outcome(stripped))


def _cut_outcome(outcome):
    """Cut a long outcome at the first sentence end after 200 characters."""
    if len(outcome) <= 200:
        return outcome
    idx = outcome.find('. ', 200)
    if idx != -1 and idx < 300:
        return outcome[:idx + 1]
    # Hard cap at 300
    if len(outcome) > 300:
        return outcome[:297] + '...'
    return outcome


def _truncate_outcome(outcome):
    """The outcome as published, or None if it says nothing."""
    if _is_meaningless_outcome(outcome):
        return None
    return _cut_outcome(outcome)


# --- Financial amounts ---

def extract_financial_amounts(text):
    """Extract all £ amounts from the text."""
    amounts = []
    for m in re.finditer(r'£\s*([\d,]+(?:\.\d{1,2})?)', text):
        raw = m.group(1).replace(',', '')
        try:
            val = float(raw)
            if val > 0:
                amounts.append(val)
        except ValueError:
            continue
    # Deduplicate while preserving order
    seen = set()
    unique = []
    for a in amounts:
        if a not in seen:
            seen.add(a)
            unique.append(a)
    return unique


# --- Hearing date ---

def extract_hearing_date(text):
    """Extract hearing date from the text."""
    patterns = [
        r'Date\s+of\s+(?:Video\s+|Paper\s+|Oral\s+)?Hearing\s*[\t :]+\s*(.{5,60})',
        r'Date\s+and\s+[Vv]enue\s+of\s+(?:Hearing|hearing)\s*[\t :]+\s*(.{5,60})',
        r'Hearing\s+[Dd]ate\s*[\t :]+\s*(.{5,60})',
        r'Heard?\s+on\s*[\t :]+\s*(.{5,60})',
        r'Date\s+of\s+[Dd]etermination\s*[\t :]+\s*(.{5,60})',
    ]
    for pat in patterns:
        m = re.search(pat, text)
        if m:
            raw = m.group(1).strip()
            # Clean the date: take just the date part
            date_m = re.match(
                r'(\d{1,2}\s*(?:st|nd|rd|th)?\s*(?:January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{4})',
                raw, re.IGNORECASE
            )
            if date_m:
                iso = _normalise_date(date_m.group(1))
                if iso:
                    return iso
            # Try DD/MM/YYYY or DD.MM.YYYY
            date_m = re.match(r'(\d{1,2})[/.](\d{1,2})[/.](\d{2,4})', raw)
            if date_m:
                day, month, year = (int(g) for g in date_m.groups())
                # UK convention is day-first. Two-digit years are this century;
                # the corpus starts in 2001 so there is no 1900s ambiguity.
                if year < 100:
                    year += 2000
                iso = _to_iso(year, month, day)
                if iso:
                    return iso
    return None


MONTHS = {
    'january': 1, 'february': 2, 'march': 3, 'april': 4, 'may': 5, 'june': 6,
    'july': 7, 'august': 8, 'september': 9, 'october': 10, 'november': 11,
    'december': 12,
}


def _to_iso(year, month, day):
    """Return YYYY-MM-DD, or None if the date is not a real calendar date."""
    try:
        return datetime(year, month, day).strftime('%Y-%m-%d')
    except ValueError:
        return None


def _normalise_date(raw):
    """Convert '12th March 2021' to ISO 8601, or None if it can't be parsed.

    Hearing dates were previously stored in whatever format the decision used,
    which made the field unsortable and unparseable. Everything is ISO now, to
    match decision_date.
    """
    cleaned = re.sub(r'(\d)\s*(st|nd|rd|th)', r'\1', raw, flags=re.IGNORECASE).strip()
    m = re.match(r'(\d{1,2})\s*([A-Za-z]+)\s+(\d{4})', cleaned)
    if not m:
        return None
    month = MONTHS.get(m.group(2).lower())
    if not month:
        return None
    return _to_iso(int(m.group(3)), month, int(m.group(1)))


# --- Legal acts cited ---

# Each entry is (pattern, template, valid_years).
#
# Two things matter here. First, the shorter patterns must not match inside the
# longer ones — "Leasehold Reform Act" is a substring of "Commonhold and Leasehold
# Reform Act", so without the lookbehind every citation of the 2002 Act also
# invented a "Leasehold Reform Act 2002", which is not an Act that exists.
#
# Second, OCR of scanned decisions routinely corrupts the year (1985 -> 1085,
# 2004 -> 2994). Since this index is cited as legal reference, an unrecognised
# year is dropped rather than published. `None` means any plausible year is
# accepted — used where the real world genuinely has many (procedure rules).
LEGAL_ACTS = [
    (r'Landlord and Tenant Act\s+(\d{4})',
     'Landlord and Tenant Act {}',
     {1709, 1730, 1851, 1927, 1954, 1962, 1985, 1987, 1988}),
    (r'Leasehold Reform[,\s]+Housing and Urban Development Act\s+(\d{4})',
     'Leasehold Reform, Housing and Urban Development Act {}',
     {1993}),
    (r'(?<!Commonhold and )Leasehold Reform Act\s+(\d{4})',
     'Leasehold Reform Act {}',
     {1967, 1979}),
    (r'Local Government and Housing Act\s+(\d{4})',
     'Local Government and Housing Act {}',
     {1989}),
    (r'(?<!Local Government and )Housing Act\s+(\d{4})',
     'Housing Act {}',
     {1980, 1985, 1988, 1996, 2004}),
    (r'Housing and Planning Act\s+(\d{4})',
     'Housing and Planning Act {}',
     {1986, 2016}),
    (r'Commonhold and Leasehold Reform Act\s+(\d{4})',
     'Commonhold and Leasehold Reform Act {}',
     {2002}),
    (r'Rent Act\s+(\d{4})',
     'Rent Act {}',
     {1965, 1968, 1977}),
    (r'Building Safety Act\s+(\d{4})',
     'Building Safety Act {}',
     {2022}),
    (r'Equality Act\s+(\d{4})',
     'Equality Act {}',
     {2006, 2010}),
    (r'Protection from Eviction Act\s+(\d{4})',
     'Protection from Eviction Act {}',
     {1977}),
    (r'Tenant Fees Act\s+(\d{4})',
     'Tenant Fees Act {}',
     {2019}),
    (r'Leasehold Reform \(Ground Rent\) Act\s+(\d{4})',
     'Leasehold Reform (Ground Rent) Act {}',
     {2022}),
    (r'Tribunal Procedure[^.]{0,50}Rules\s+(\d{4})',
     'Tribunal Procedure Rules {}',
     None),
]

# Years rejected as OCR corruption, for reporting at the end of a run.
rejected_act_years = Counter()


def extract_legal_acts(text):
    """Extract all legal acts cited in the text.

    Years that don't correspond to a real Act are discarded — see LEGAL_ACTS.
    """
    acts = []
    seen = set()
    for pattern, template, valid_years in LEGAL_ACTS:
        for m in re.finditer(pattern, text, re.IGNORECASE):
            year = m.group(1)
            if valid_years is None:
                # No fixed list, but the year still has to be plausible.
                if not (1700 <= int(year) <= datetime.now().year + 1):
                    rejected_act_years[template.format(year)] += 1
                    continue
            elif int(year) not in valid_years:
                rejected_act_years[template.format(year)] += 1
                continue
            act = template.format(year)
            if act not in seen:
                seen.add(act)
                acts.append(act)
    return acts


# --- Decision date fixing ---

def fix_decision_dates(decisions):
    """Fix decisions with obviously wrong years in decision_date.

    Some GOV.UK entries have typos in the year (e.g. 2925, 3034).
    Uses published_at as a reliable reference to derive the correct year.
    """
    current_year = datetime.now().year
    min_year = 2001
    max_year = current_year + 1
    fixed = 0

    for decision in decisions:
        date_str = decision.get("decision_date")
        published_at = decision.get("published_at")
        if not date_str or not published_at:
            continue

        # Parse year from decision_date (format: YYYY-MM-DD)
        m = re.match(r'^(\d{4})-(\d{2})-(\d{2})$', date_str)
        if not m:
            continue
        year = int(m.group(1))

        # Parse published_at to get the reference year (ISO 8601)
        pub_m = re.match(r'^(\d{4})-(\d{2})-(\d{2})', published_at)
        if not pub_m:
            continue
        pub_year = int(pub_m.group(1))
        pub_month = int(pub_m.group(2))
        pub_day = int(pub_m.group(3))

        # Check 1: year outside reasonable range
        # Check 2: decision_date > published_at by 90+ days (year typo)
        needs_fix = year < min_year or year > max_year
        if not needs_fix:
            try:
                dec_date = datetime(year, int(m.group(2)), int(m.group(3)))
                pub_date = datetime(pub_year, pub_month, pub_day)
                if (dec_date - pub_date).days > 90:
                    needs_fix = True
            except ValueError:
                pass

        if not needs_fix:
            continue

        # Use published_at year as the corrected year
        corrected_year = pub_year
        dec_month = int(m.group(2))
        dec_day = int(m.group(3))

        # If corrected date would be after published_at, use pub_year - 1
        # (handles December decisions published in January)
        if (corrected_year, dec_month, dec_day) > (pub_year, pub_month, pub_day):
            corrected_year = pub_year - 1

        # The day and month come from the original string, so the corrected
        # date has to be checked against the new year — 2925-02-29 would
        # otherwise become 2024-02-29 in a non-leap year.
        new_date = _to_iso(corrected_year, dec_month, dec_day)
        if new_date is None:
            print(f"  Skipped date: {date_str} is not a valid calendar date in "
                  f"{corrected_year}  [{decision.get('case_reference', 'unknown')}]")
            continue

        ref = decision.get("case_reference", decision.get("title", "unknown"))
        print(f"  Fixed date: {date_str} -> {new_date}  [{ref}]")
        decision["decision_date"] = new_date
        fixed += 1

    return fixed


# --- Case reference fixing ---

# Characters that take no room and mean nothing; they arrive with pasted text.
_INVISIBLE = re.compile('[\u200b\u200c\u200d\u2060\ufeff]')
_REFERENCE_IN_TEXT = re.compile(r'(' + REGION_CODE_ALTERNATION + r')/\S+')
# A full stop or comma typed after a reference is not part of it.
_AFTER_A_REFERENCE = '.,;: '


def _plain(value):
    return ' '.join(_INVISIBLE.sub('', value or '').replace('\u00a0', ' ').split()).strip(_AFTER_A_REFERENCE)


def _echoes_address(reference, address):
    """True if the 'reference' is only what follows the last colon of the address.

    An older title parser took that for the reference whatever it was. Where a
    title holds no reference, the index keeps the whole title as the address,
    so the two can be compared.
    """
    _, colon, tail = (address or '').rpartition(':')
    return bool(colon) and bool(_plain(reference)) and _plain(tail) == _plain(reference)


def fix_case_references(decisions):
    """Drop a reference that only echoes the address, then look for a missing one in the text.

    The index gives the reference where the title has one. Where it does not,
    the value held from an earlier run is kept, and this is where that value is
    checked. The search of the text used to run only for a decision with no
    region code, so an address sitting in the reference field stayed there.

    Returns (echoes dropped, references found in the text).
    """
    dropped = 0
    found = 0

    for decision in decisions:
        reference = decision.get('case_reference') or ''

        if reference and _echoes_address(reference, decision.get('property_address')):
            reference = ''
            dropped += 1

        if reference:
            reference = _INVISIBLE.sub('', reference).strip().rstrip(_AFTER_A_REFERENCE)
        else:
            match = _REFERENCE_IN_TEXT.search((decision.get('full_text') or '')[:500])
            if match:
                reference = match.group(0).rstrip(_AFTER_A_REFERENCE)
                found += 1

        if reference != decision.get('case_reference'):
            decision['case_reference'] = reference

    return dropped, found


# --- Region code fixing ---

def fix_missing_region_codes(decisions):
    """Fix missing and invalid region codes by searching case_reference, property_address, and full_text.

    Run fix_case_references() first: it fills in a missing reference, which is
    the first place this looks.
    """
    ref_pattern = re.compile(
        r'\b(' + REGION_CODE_ALTERNATION + r')/'
    )

    fuzzy_map = {
        'BI': 'BIR', 'LO': 'LON', 'MA': 'MAN', 'CH': 'CHI',
        'CA': 'CAM', 'HA': 'HAV',
    }

    fixed_invalid = 0
    fixed_missing = 0

    for decision in decisions:
        region = decision.get('region_code', '')

        if region and region in VALID_REGION_CODES:
            continue

        case_ref = decision.get('case_reference', '')
        prop_addr = decision.get('property_address', '')
        text = decision.get('full_text', '')

        if region and region not in VALID_REGION_CODES:
            # Invalid code - try to find valid code in case_reference
            found = None
            m = ref_pattern.search(case_ref)
            if m:
                found = m.group(1).upper()
            else:
                prefix = region[:2].upper()
                if prefix in fuzzy_map:
                    found = fuzzy_map[prefix]

            if found:
                decision['region_code'] = found
                fixed_invalid += 1
                continue

        # Missing or unfixable invalid code - search other fields
        found = None
        for source in [case_ref, prop_addr, text[:500] if text else '']:
            if not source:
                continue
            m = ref_pattern.search(source)
            if m:
                found = m.group(1).upper()
                break

        if found:
            decision['region_code'] = found
            fixed_missing += 1

    return fixed_invalid, fixed_missing


# --- Short full_text cleanup ---

def clean_short_full_text(decisions):
    """Null out full_text that is too short to extract meaningful data from."""
    cleaned = 0
    for decision in decisions:
        text = decision.get('full_text', '')
        if text and len(text) < 100:
            decision['full_text'] = None
            cleaned += 1
    return cleaned


# --- Post-extraction cleanup ---

def clean_extracted_fields(decisions):
    """Post-extraction cleanup: remove garbage short values and extreme amounts."""
    bad_applicant = 0
    bad_respondent = 0
    bad_amounts = 0

    for decision in decisions:
        if decision.get('applicant') and _is_bad_short_value(decision['applicant']):
            decision['applicant'] = None
            bad_applicant += 1
        if decision.get('respondent') and _is_bad_short_value(decision['respondent']):
            decision['respondent'] = None
            bad_respondent += 1

        amounts = decision.get('financial_amounts', [])
        if amounts:
            filtered = [a for a in amounts if a <= 50_000_000]
            removed = len(amounts) - len(filtered)
            if removed > 0:
                bad_amounts += removed
                decision['financial_amounts'] = filtered if filtered else []

    return bad_applicant, bad_respondent, bad_amounts


# --- Main processing ---

def extract_all_fields(decision):
    """Extract all structured fields from a single decision."""
    text = decision.get("full_text", "")
    if not text:
        return {}

    fields = {}

    applicant = extract_applicant(text)
    if applicant:
        fields["applicant"] = applicant

    respondent = extract_respondent(text)
    if respondent:
        fields["respondent"] = respondent

    # Tribunal members (always extract, new field)
    members = extract_tribunal_members(text)
    members = _filter_tribunal_members(members)
    if members:
        fields["tribunal_members"] = members
        judge = extract_presiding_judge(members)
        if judge:
            fields["presiding_judge"] = judge

    # Decision outcome (always extract, new field)
    outcome = extract_decision_outcome(text)
    outcome = _truncate_outcome(outcome)
    if outcome:
        fields["decision_outcome"] = outcome

    # Financial amounts (always extract, new field)
    amounts = extract_financial_amounts(text)
    if amounts:
        fields["financial_amounts"] = amounts

    # Hearing date (always extract, new field)
    hearing_date = extract_hearing_date(text)
    if hearing_date:
        fields["hearing_date"] = hearing_date

    # Legal acts cited (always extract, new field)
    acts = extract_legal_acts(text)
    if acts:
        fields["legal_acts_cited"] = acts

    return fields


def main():
    parser = argparse.ArgumentParser(
        description="Extract structured fields from tribunal decision full_text"
    )
    parser.add_argument(
        "--input", "-i",
        default=None,
        help="Input JSON file (default: data/tribunal_decisions_full.json)",
    )
    parser.add_argument(
        "--output", "-o",
        default=None,
        help="Output JSON file (default: same as input)",
    )
    args = parser.parse_args()

    script_dir = os.path.dirname(os.path.abspath(__file__))
    data_dir = os.path.join(script_dir, "..", "data")
    if args.input is None:
        args.input = os.path.join(data_dir, "tribunal_decisions_full.json")
    if args.output is None:
        args.output = args.input

    print(f"Loading {args.input}...")
    with open(args.input, "r", encoding="utf-8") as f:
        db = json.load(f)

    decisions = db["decisions"]
    total = len(decisions)
    with_text = sum(1 for d in decisions if d.get("full_text"))

    print(f"Total decisions: {total:,}")
    print(f"With full_text: {with_text:,}")
    print()

    # Fix decisions with wrong years in decision_date
    print("Checking decision dates for year typos...")
    date_fixes = fix_decision_dates(decisions)
    if date_fixes:
        print(f"Fixed {date_fixes} decision date(s)\n")
    else:
        print("No date fixes needed\n")

    # Drop references that are not references, and find missing ones
    print("Checking case references...")
    echoes_dropped, references_found = fix_case_references(decisions)
    print(f"  Dropped {echoes_dropped} that only repeated the address")
    print(f"  Found {references_found} missing reference(s) in the text\n")

    # Fix missing and invalid region codes
    print("Fixing missing/invalid region codes...")
    fixed_invalid, fixed_missing = fix_missing_region_codes(decisions)
    print(f"  Fixed {fixed_invalid} invalid region code(s)")
    print(f"  Fixed {fixed_missing} missing region code(s)\n")

    # Clean short full_text before extraction
    print("Cleaning short full_text entries...")
    short_cleaned = clean_short_full_text(decisions)
    print(f"  Nulled {short_cleaned} full_text entries <100 chars\n")

    # Pre-extraction stats
    pre_stats = {
        "applicant": sum(1 for d in decisions if d.get("applicant")),
        "respondent": sum(1 for d in decisions if d.get("respondent")),
        "region_code": sum(1 for d in decisions if d.get("region_code")),
    }

    start_time = time.time()
    extraction_stats = {
        "tribunal_members": 0,
        "presiding_judge": 0,
        "decision_outcome": 0,
        "financial_amounts": 0,
        "hearing_date": 0,
        "legal_acts_cited": 0,
        "processed": 0,
    }

    for i, decision in enumerate(decisions):
        if not decision.get("full_text"):
            # With no text, nothing read from text may stay. The enricher
            # drops a decision's text when its PDF is replaced; if the new
            # one is a scan, the parties named in the old one must go too.
            for key in RECOMPUTED_FIELDS:
                decision.pop(key, None)
            continue

        fields = extract_all_fields(decision)

        # These are recomputed from scratch on every run. If extraction finds
        # nothing this time, the old value must go — otherwise output from a
        # previous, buggier version of this script survives indefinitely.
        for key in RECOMPUTED_FIELDS:
            if key not in fields:
                decision.pop(key, None)

        decision.update(fields)

        # Track new field stats
        if "tribunal_members" in fields:
            extraction_stats["tribunal_members"] += 1
        if "presiding_judge" in fields:
            extraction_stats["presiding_judge"] += 1
        if "decision_outcome" in fields:
            extraction_stats["decision_outcome"] += 1
        if "financial_amounts" in fields:
            extraction_stats["financial_amounts"] += 1
        if "hearing_date" in fields:
            extraction_stats["hearing_date"] += 1
        if "legal_acts_cited" in fields:
            extraction_stats["legal_acts_cited"] += 1

        extraction_stats["processed"] += 1

        if (i + 1) % 2000 == 0:
            print(f"  Processed {i + 1:,}/{total:,}...")

    elapsed = time.time() - start_time

    # Post-extraction cleanup
    print("\nCleaning extracted fields...")
    bad_app, bad_resp, bad_amts = clean_extracted_fields(decisions)
    print(f"  Removed {bad_app} garbage applicant value(s)")
    print(f"  Removed {bad_resp} garbage respondent value(s)")
    print(f"  Removed {bad_amts} extreme financial amount(s) (>£50M)")

    if rejected_act_years:
        total_rejected = sum(rejected_act_years.values())
        print(f"\nDropped {total_rejected:,} legal-act citation(s) with unrecognised years "
              f"(usually OCR corruption). Most frequent:")
        for act, count in rejected_act_years.most_common(10):
            print(f"  {count:6,}  {act}")
        print("  If any of these are real Acts, add the year to LEGAL_ACTS.")

    # Post-extraction stats
    post_stats = {
        "applicant": sum(1 for d in decisions if d.get("applicant")),
        "respondent": sum(1 for d in decisions if d.get("respondent")),
        "region_code": sum(1 for d in decisions if d.get("region_code")),
        "tribunal_members": sum(1 for d in decisions if d.get("tribunal_members")),
        "presiding_judge": sum(1 for d in decisions if d.get("presiding_judge")),
        "decision_outcome": sum(1 for d in decisions if d.get("decision_outcome")),
        "financial_amounts": sum(1 for d in decisions if d.get("financial_amounts")),
        "hearing_date": sum(1 for d in decisions if d.get("hearing_date")),
        "legal_acts_cited": sum(1 for d in decisions if d.get("legal_acts_cited")),
    }

    # Save
    print(f"\nSaving to {args.output}...")
    tmp_path = args.output + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(db, f, indent=2, ensure_ascii=False)
    os.replace(tmp_path, args.output)

    file_size = os.path.getsize(args.output) / (1024 * 1024)

    # Print report
    print(f"\n{'=' * 60}")
    print(f"EXTRACTION COMPLETE")
    print(f"{'=' * 60}")
    print(f"Processed: {extraction_stats['processed']:,} decisions with text")
    print(f"Time: {elapsed:.1f} seconds")
    print(f"File size: {file_size:.1f} MB")

    print(f"\n{'=' * 60}")
    print(f"COVERAGE REPORT")
    print(f"{'=' * 60}")

    fields_report = [
        ("applicant", pre_stats["applicant"], post_stats["applicant"]),
        ("respondent", pre_stats["respondent"], post_stats["respondent"]),
        ("region_code", pre_stats["region_code"], post_stats["region_code"]),
        ("tribunal_members", 0, post_stats["tribunal_members"]),
        ("presiding_judge", 0, post_stats["presiding_judge"]),
        ("decision_outcome", 0, post_stats["decision_outcome"]),
        ("financial_amounts", 0, post_stats["financial_amounts"]),
        ("hearing_date", 0, post_stats["hearing_date"]),
        ("legal_acts_cited", 0, post_stats["legal_acts_cited"]),
    ]

    print(f"\n{'Field':<25} {'Before':>8} {'After':>8} {'Added':>8} {'Coverage':>10}")
    print(f"{'-' * 25} {'-' * 8} {'-' * 8} {'-' * 8} {'-' * 10}")
    for name, before, after in fields_report:
        added = after - before
        pct = after / total * 100
        print(f"{name:<25} {before:>8,} {after:>8,} {added:>+8,} {pct:>9.1f}%")


if __name__ == "__main__":
    main()
