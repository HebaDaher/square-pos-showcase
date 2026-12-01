"""Sends the website's emails (confirm your email, reset your password) through Resend
(resend.com, free plan: 3,000 emails/month). The API key comes from the RESEND_API_KEY
environment variable. In tests / local development (MAIL_DEV=1) emails are kept in OUTBOX
instead of being sent."""
import logging

import requests

from . import config

log = logging.getLogger("mail")
OUTBOX = []          # (to, subject, text) — only used when MAIL_DEV=1


class MailError(Exception):
    pass


def send(to, subject, text, html=None):
    if config.MAIL_DEV:
        OUTBOX.append((to, subject, text))
        log.info("MAIL_DEV: email to %s kept in outbox (%s)", to, subject)
        return
    try:
        r = requests.post(config.RESEND_API_URL, timeout=20,
                          headers={"Authorization": f"Bearer {config.RESEND_API_KEY}"},
                          json={"from": config.MAIL_FROM, "to": [to], "subject": subject, "text": text,
                                **({"html": html} if html else {})})
    except requests.RequestException as e:
        raise MailError("The email service could not be reached. Please try again in a minute.") from e
    if r.status_code >= 300:
        log.error("Resend refused the email (%s): %s", r.status_code, r.text[:300])
        raise MailError("The email could not be sent. Please try again later.")


def button_html(intro, link, label, outro=""):
    return (f'<div style="font-family:Arial,sans-serif;font-size:15px;color:#222;max-width:520px">'
            f'<p>{intro}</p><p><a href="{link}" style="display:inline-block;background:#1f6feb;color:#fff;'
            f'padding:11px 18px;border-radius:8px;text-decoration:none;font-weight:bold">{label}</a></p>'
            f'<p style="color:#666;font-size:13px">{outro}</p>'
            f'<p style="color:#999;font-size:12px">{config.WORKBOOK_NAME}</p></div>')
