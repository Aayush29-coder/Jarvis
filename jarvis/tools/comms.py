import email
from email.header import decode_header
from email.message import EmailMessage
import imaplib
import os
from pathlib import Path
import shutil
import smtplib
import sqlite3
import tempfile
import time
from typing import Any, Dict, List
import xml.etree.ElementTree as ET


def _parse_toast_xml(raw_payload: Any) -> tuple[str, str]:
    """Extracts sender/title and message body from Windows WPN toast XML payload."""
    if not raw_payload:
        return "", ""
    try:
        xml_text = (
            raw_payload.decode("utf-8", errors="ignore")
            if isinstance(raw_payload, (bytes, bytearray))
            else str(raw_payload)
        )
        start = xml_text.find("<")
        if start == -1:
            return "", xml_text.strip()
        root = ET.fromstring(xml_text[start:])
        texts = [
            (el.text or "").strip()
            for el in root.iter()
            if el.tag.lower().endswith("text") and (el.text or "").strip()
        ]
        if not texts:
            return "", ""
        if len(texts) == 1:
            return texts[0], ""
        return texts[0], " — ".join(texts[1:])
    except Exception:
        return "", ""


def _friendly_source(handler_id: str) -> str:
    low = (handler_id or "").lower()
    if "yourphone" in low or "phonelink" in low:
        return "Phone Link"
    if "whatsapp" in low:
        return "WhatsApp"
    if "chrome" in low or "msedge" in low:
        return "Browser"
    if "outlook" in low or "mail" in low:
        return "Mail"
    if "teams" in low:
        return "Teams"
    if "discord" in low:
        return "Discord"
    parts = [p for p in handler_id.replace("!", ".").split(".") if p]
    return parts[-1][:24] if parts else "Windows"


def fetch_wpn_notifications(
    wpn_db_path: str,
    since_id: int = 0,
    limit: int = 10,
    min_filetime: int = 0,
) -> List[Dict[str, Any]]:
    """Reads recent Windows notifications safely from a temp copy of wpndatabase.db."""
    expanded = Path(os.path.expandvars(wpn_db_path))
    if not expanded.exists():
        return []

    tmp_dir = Path(tempfile.gettempdir()) / "jarvis_wpn_cache"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    tmp_db = tmp_dir / "wpn_copy.db"

    try:
        shutil.copy2(expanded, tmp_db)
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(expanded) + suffix)
            if sidecar.exists():
                try:
                    shutil.copy2(sidecar, Path(str(tmp_db) + suffix))
                except Exception:
                    pass
    except Exception:
        return []

    items: List[Dict[str, Any]] = []
    conn = None
    try:
        conn = sqlite3.connect(f"file:{tmp_db}?mode=ro", uri=True, timeout=1.5)
        cur = conn.cursor()
        sql = (
            "SELECT n.Id, COALESCE(h.PrimaryId, ''), n.Payload, COALESCE(n.ArrivalTime, 0) "
            "FROM Notification n "
            "LEFT JOIN NotificationHandler h ON n.HandlerId = h.RecordId "
            "WHERE n.Id > ? AND COALESCE(n.ArrivalTime, 0) >= ? "
            "ORDER BY n.Id DESC LIMIT ?"
        )
        cur.execute(sql, (int(since_id), int(min_filetime), int(limit)))
        for row in cur.fetchall():
            nid, handler_id, payload, arrival_ft = row
            sender, msg = _parse_toast_xml(payload)
            if not sender and not msg:
                continue
            items.append(
                {
                    "id": int(nid),
                    "source": _friendly_source(str(handler_id or "")),
                    "sender": sender,
                    "message": msg,
                    "arrival_time": int(arrival_ft or 0),
                }
            )
    except Exception:
        return []
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass
    return items


def _decode_mime(value: str) -> str:
    if not value:
        return ""
    parts = decode_header(value)
    out: List[str] = []
    for chunk, enc in parts:
        if isinstance(chunk, bytes):
            out.append(chunk.decode(enc or "utf-8", errors="ignore"))
        else:
            out.append(str(chunk))
    return "".join(out).strip()


def register_tools(jarvis) -> List:
    wpn_path = jarvis.config.get("watchdog", {}).get(
        "wpn_db_path",
        r"%LOCALAPPDATA%\Microsoft\Windows\Notifications\wpndatabase.db",
    )
    gmail_cfg = jarvis.config.get("gmail", {})

    def check_recent_notifications(limit: int = 5) -> Dict[str, Any]:
        """Reads the latest Windows and Phone Link notifications."""
        lim = max(1, min(15, int(limit)))
        items = fetch_wpn_notifications(wpn_path, since_id=0, limit=lim)
        return {"count": len(items), "notifications": items}

    def handle_incoming_call(action: str = "answer", sms_reply: str = "") -> Dict[str, Any]:
        """Answers, declines, or sends an SMS reply to an incoming Windows Phone Link call.

        Args:
            action: 'answer' (accept call), 'decline' (reject call), or 'reply' (decline with SMS message).
            sms_reply: Optional text message to send when action is 'reply'.
        """
        act = action.strip().lower()
        smart_click = jarvis.tool_registry.get("smart_click_ui")
        dictate = jarvis.tool_registry.get("dictate_text")

        if not smart_click:
            return {"error": "UI click tool unavailable."}

        if act in ("answer", "accept", "pick up", "pickup"):
            for label in ("Accept", "Answer", "Accept call"):
                res = smart_click(label)
                if res.get("status") == "clicked":
                    return {"status": "call_answered", "button": label}
            return {"status": "not_found", "message": "Could not find an active Accept/Answer button on screen."}

        if act in ("decline", "reject", "end", "hangup", "hang up"):
            for label in ("Decline", "Reject", "End call", "Dismiss"):
                res = smart_click(label)
                if res.get("status") == "clicked":
                    return {"status": "call_declined", "button": label}
            return {"status": "not_found", "message": "Could not find an active Decline/End button on screen."}

        if act == "reply":
            for label in ("Reply with message", "Send a message", "Message"):
                res = smart_click(label)
                if res.get("status") == "clicked":
                    time.sleep(0.3)
                    if sms_reply.strip() and dictate:
                        dictate(text=sms_reply.strip(), press_enter=True)
                    return {"status": "replied", "sms_reply": sms_reply}
            return {"status": "not_found", "message": "Could not find a reply button on the Phone Link popup."}

        return {"error": f"Unknown call action '{action}'. Use 'answer', 'decline', or 'reply'."}

    def send_email(to_email: str, subject: str, body: str) -> Dict[str, Any]:
        """Sends an email via Gmail SMTP using credentials stored in the DPAPI vault."""
        from jarvis.core.behavioral_router import validate_tool_call_targets
        from jarvis.security.secrets_manager import get_secret

        target_err = validate_tool_call_targets(
            "send_email",
            {"to_email": to_email, "subject": subject, "body": body},
        )
        if target_err:
            return {"error": target_err}

        user_email = str(gmail_cfg.get("email", "")).strip()
        app_pw = get_secret("gmail_app_password").strip()
        if not user_email or not app_pw:
            return {"error": "Gmail email/app_password is not configured."}

        try:
            msg = EmailMessage()
            msg["From"] = user_email
            msg["To"] = to_email.strip()
            msg["Subject"] = subject.strip()
            msg.set_content(body)
            with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=10) as smtp:
                smtp.login(user_email, app_pw)
                smtp.send_message(msg)
            return {"status": "sent", "to": to_email, "subject": subject}
        except Exception as exc:
            return {"error": f"Failed to send email: {exc}"}

    def read_recent_emails(limit: int = 5, unread_only: bool = True) -> Dict[str, Any]:
        """Fetches recent emails from Gmail IMAP using credentials stored in the DPAPI vault."""
        from jarvis.security.secrets_manager import get_secret

        user_email = str(gmail_cfg.get("email", "")).strip()
        app_pw = get_secret("gmail_app_password").strip()
        if not user_email or not app_pw:
            return {"error": "Gmail email/app_password is not configured."}

        lim = max(1, min(10, int(limit)))
        try:
            with imaplib.IMAP4_SSL("imap.gmail.com", 993) as imap:
                imap.login(user_email, app_pw)
                imap.select("INBOX")
                criteria = "UNSEEN" if unread_only else "ALL"
                status, data = imap.search(None, criteria)
                if status != "OK" or not data or not data[0]:
                    return {"count": 0, "emails": []}
                ids = data[0].split()[-lim:]
                emails_out: List[Dict[str, str]] = []
                for eid in reversed(ids):
                    st, msg_data = imap.fetch(eid, "(RFC822.HEADER)")
                    if st != "OK" or not msg_data or not isinstance(msg_data[0], tuple):
                        continue
                    parsed = email.message_from_bytes(msg_data[0][1])
                    emails_out.append(
                        {
                            "from": _decode_mime(parsed.get("From", "")),
                            "subject": _decode_mime(parsed.get("Subject", "")),
                            "date": str(parsed.get("Date", "")),
                        }
                    )
                return {"count": len(emails_out), "emails": emails_out}
        except Exception as exc:
            return {"error": f"Failed to read emails: {exc}"}

    return [check_recent_notifications, handle_incoming_call, send_email, read_recent_emails]
