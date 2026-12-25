"""PII masking. Tools return masked contact details unless an admin asks otherwise."""


def mask_email(email: str) -> str:
    local, _, domain = email.partition("@")
    if not domain:
        return "***"
    return f"{local[:1]}***@{domain}"


def mask_phone(phone: str) -> str:
    digits = [c for c in phone if c.isdigit()]
    if len(digits) < 4:
        return "***"
    return f"+216 ** *** {''.join(digits[-3:])}"


def mask_address(address: str, city: str) -> str:
    return f"*** {city}"
