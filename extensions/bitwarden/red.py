"""Red actions: a login with a vault item, and one value given to one command.

Both cards are built from the index (the item's name, username and sites),
never from the caller's words, except the reason, which is shown as theirs.
See lib/bitwarden_login.py.
"""
import bitwarden_login

KINDS = {
    "bitwarden.login": (bitwarden_login.render_login, bitwarden_login.perform_login),
    "bitwarden.use": (bitwarden_login.render_use, bitwarden_login.perform_use),
}
