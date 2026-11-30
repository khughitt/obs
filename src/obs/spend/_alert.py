"""The spend producer's desktop alert: one critical `notify-send`, bounded, reporting its failure."""

import subprocess


def send(title: str, body: str, *, timeout_s: float, run=subprocess.run) -> str | None:
    """Send one critical desktop alert within `timeout_s`; None on success, else the error text
    (missing binary, non-zero exit, timeout). The caller keeps a failed alert pending."""
    argv = ["notify-send", "--app-name=obs-spend", "--urgency=critical", title, body]
    try:
        done = run(argv, timeout=timeout_s, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                   errors="replace", check=False)
    except FileNotFoundError as error:
        return f"notify-send not found: {error}"
    except subprocess.TimeoutExpired:
        # No duration: a send that hangs every cycle records the same error each time.
        return "notify-send timed out"
    except OSError as error:
        return f"notify-send failed to start: {error}"
    if done.returncode != 0:
        detail = (done.stderr or done.stdout or "").strip()
        return f"notify-send exit {done.returncode}: {detail}" if detail else f"notify-send exit {done.returncode}"
    return None
