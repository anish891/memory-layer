from datetime import timedelta

from fakes import message

from memory_layer_gmail.parse import html_to_text, new_text, parse_message


def test_a_message_keeps_sender_recipients_offset_and_plain_text_only():
    parsed = parse_message(
        message("m1", "Asha@Example.com", "Please update my address.", to="a@acme.com, b@acme.com")
    )

    assert parsed.sender == "asha@example.com"
    assert parsed.recipients == {"a@acme.com", "b@acme.com"}
    assert parsed.sent_at is not None
    assert parsed.sent_at.utcoffset() == timedelta(hours=5, minutes=30)
    assert parsed.text == "Please update my address."  # the attachment is ignored


def test_html_only_messages_become_text_without_the_quoted_part():
    html = (
        "<div>Hi,<br>my plan is <b>Pro</b> now.</div><style>p{}</style>"
        '<div class="gmail_quote">On Mon, Support wrote: old stuff</div>'
    )

    text = parse_message(message("m1", "a@x.com", html, html=True)).text

    assert text == "Hi,\nmy plan is Pro now."
    assert "old stuff" not in html_to_text(html)


def test_replies_lose_quoted_mail_and_signatures():
    reply = (
        "Yes, Friday works.\n\n-- \nAsha K\n+91 98200 12345\n\n"
        "On Tue, 14 Mar 2023 at 10:30, Support <support@acme.com>\nwrote:\n> Can we call Friday?"
    )
    outlook = "Thanks!\n\n-----Original Message-----\nFrom: Support\nSent: Monday"

    assert new_text(reply) == "Yes, Friday works."
    assert new_text(outlook) == "Thanks!"
    assert new_text("Fine.\n> quoted line\nThanks") == "Fine.\nThanks"


def test_a_missing_or_bad_date_falls_back_to_gmails_time():
    raw = message("m1", "a@x.com", "Hi", date="not a date")

    assert parse_message(raw).sent_at is not None
