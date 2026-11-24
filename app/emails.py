"""The two email patterns the app uses, in one place. (app/parsing/masking/masking.py keeps its own on purpose: a PDF can draw
"name " and "@site.com" as two pieces, so it allows spaces around the @.)"""
import re

# Is this whole value an email address? (what a recruiter typed, what the parser read)
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")

# The email addresses written in a text. The lookbehind starts a match only where a run of address characters starts, so a
# long run is scanned once, not once per position (which would be quadratic).
FIND_EMAIL = re.compile(r"(?<![A-Za-z0-9._%+\-])[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,}")
