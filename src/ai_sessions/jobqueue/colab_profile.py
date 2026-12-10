"""Run google-colab-cli under a named account profile.

Usage: python colab_profile.py PROFILE <colab args...>

Run it with the colab tool's own Python (it imports ``colab_cli``, not ai_sessions), as
``colab_provider.cli_argv(PROFILE)`` does. Each profile keeps its own OAuth token
(Windows Credential Manager entry ``google-colab-cli:PROFILE``) and its own session
state file (``~/.config/colab-cli/sessions-PROFILE.json``). Profile ``default`` is the
plain ``colab`` sign-in. Signing a profile in: run this with ``PROFILE usage`` once and
finish the browser sign-in; no token passes through ai-sessions.

A copy lives at C:/Users/vandy/tools/colab-profile for use by hand; keep them alike.
"""

import os
import sys


def main(argv=None) -> int:
    argv = list(sys.argv if argv is None else argv)
    if len(argv) < 2:
        sys.exit(__doc__)
    import colab_cli.auth as auth
    from colab_cli.cli import main as colab_main

    profile = argv.pop(1)
    if profile != "default":
        auth.KEYRING_SERVICE_NAME = f"google-colab-cli:{profile}"
        state = os.path.expanduser(f"~/.config/colab-cli/sessions-{profile}.json")
        argv[1:1] = ["--config", state]
    sys.argv = argv
    return colab_main()


if __name__ == "__main__":
    sys.exit(main())
