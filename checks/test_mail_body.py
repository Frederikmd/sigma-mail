import unittest
from datetime import datetime, timezone
from email.message import EmailMessage

from sigma_mail.gmail_imap import decode_message


class MailBodyChecks(unittest.TestCase):
    def decoded(self, message):
        return decode_message(
            "1:1", message.as_bytes(), datetime.now(timezone.utc), False, False
        ).body

    def test_html_fallback_keeps_visible_text_and_ignores_non_body_parts(self):
        message = EmailMessage()
        message.set_content(" \t")
        message.add_alternative(
            "<head>ignore head</head><p>Hello&nbsp;<b>world</b></p>"
            "<script>ignore script</script><style>ignore style</style>"
            "<template>ignore template</template><p>See you.</p>",
            subtype="html",
        )
        message.add_attachment("ignore attachment", filename="note.txt")
        forwarded = EmailMessage()
        forwarded.set_content("ignore forwarded")
        message.add_attachment(forwarded, disposition="inline")
        self.assertEqual(
            " ".join(self.decoded(message).split()), "Hello world See you."
        )

    def test_plain_alternative_wins_and_related_uses_designated_root(self):
        message = EmailMessage()
        message.set_content("First line\nSecond line")
        message.add_alternative(
            "<p>Not the selected representation</p>", subtype="html"
        )
        self.assertEqual(self.decoded(message), "First line\nSecond line\n")

        related = EmailMessage()
        related.make_related()
        related.set_param("start", "<root@example.org>")
        related.add_related(
            "<p>Resource</p>", subtype="html", cid="<resource@example.org>"
        )
        related.add_related(
            "<p>Visible root</p>", subtype="html", cid="<root@example.org>"
        )
        self.assertEqual(self.decoded(related).strip(), "Visible root")
