from __future__ import annotations

REFUSED_SHORT = ("The camera refused the TP-Link password. An installer needs to "
                 "check the Tapo app settings for this camera.")

REFUSED_STEPS = (
    "In the Tapo app, Me > Tapo Lab > Third-Party Compatibility is ON.",
    "The camera belongs to the CERAVIS TP-Link account (this device's own "
    "password) — not shared with it from another account (a shared camera "
    "expects the OWNER's password).",
    "That account signs in with an email and password — not with Google or Apple.",
    "The device's TP-Link password is that account's current one (support sets "
    "it with the install's secrets).",
    "Only if all of that is right: remove the camera in the Tapo app and add it "
    "again. This can reset the camera's stream password, WiFi and address.",
)


def refused_detail() -> str:
    return ("The camera refused the TP-Link password. Check, in order: "
            + " ".join(f"({i}) {s}" for i, s in enumerate(REFUSED_STEPS, 1)))


def refused_lines(indent: str = "    ") -> str:
    return "\n".join(f"{indent}{i}. {s}" for i, s in enumerate(REFUSED_STEPS, 1))
