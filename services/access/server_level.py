"""The server level (spec #63, Compatibility Hold): one whole number.

Raise it by one in the same change that makes clients depend on something new in the server. The
release tool (deploy/release.py assemble) reads this line from the released commit and writes it
into every public manifest as `requires_server`; a server whose own level is lower does not offer
that release until it is upgraded. Keep the assignment on one line, as it is: the release tool
reads it from the file's text.
"""

SERVER_LEVEL = 1
