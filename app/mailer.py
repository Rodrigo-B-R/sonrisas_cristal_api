"""Sends emails (only the "forgot password" code for now) through SMTP.

Without SMTP_HOST nothing is sent: a warning is logged (never the code), so the API still runs
in development. It is called as a background task, after the answer has gone out, so the time
the email takes cannot tell anyone whether the account exists.
"""

import logging
import smtplib
import ssl
from email.message import EmailMessage

from app.config import settings
from app.logging_config import error_log, security_event


def send_reset_code(user_id: int, to_address: str, name: str, code: str) -> None:
    if not settings.smtp_host:
        security_event("password_reset_email_not_sent", user_id=user_id, reason="smtp_not_configured")
        return

    message = EmailMessage()
    message["Subject"] = "Sonrisas de Cristal: código para cambiar tu contraseña"
    message["From"] = settings.smtp_from or settings.smtp_user
    message["To"] = to_address
    message.set_content(
        f"Hola, {name}:\n\n"
        f"Tu código para cambiar la contraseña es: {code}\n\n"
        f"Vence en {settings.password_reset_code_minutes} minutos y solo sirve una vez.\n"
        "Si no lo pediste, ignora este correo: tu contraseña sigue igual.\n"
    )

    try:
        with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=15) as server:
            if settings.smtp_starttls:
                server.starttls(context=ssl.create_default_context())  # verifies the server certificate
            if settings.smtp_user:
                server.login(settings.smtp_user, settings.smtp_password)
            server.send_message(message)
    except (OSError, smtplib.SMTPException) as error:
        # Only the kind of error: the message could contain the server's answer, never needed here
        error_log.error("password_reset_email_failed", extra={"fields": {"user_id": user_id, "error": type(error).__name__}})
        return
    security_event("password_reset_email_sent", level=logging.INFO, user_id=user_id)
