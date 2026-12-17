"""Low-severity security findings: a key's trust ceiling (SEC-006), message ids that
can't forge log lines (SEC-010), and card and Aadhaar numbers in more shapes (AI-007)."""

import pytest
from test_screening_gaps import NEW, bearer, client, llm  # noqa: F401  (fixtures)

from memory_layer.auth import authenticate, create_key
from memory_layer.memory.models import ExtractedFact, Extraction
from memory_layer.memory.sensitive import SensitiveDataPolicy, screen_text, verhoeff_check_digit
from memory_layer.storage.postgres import PostgresSession


def capped_key(conn, ceiling):
    made = create_key(
        PostgresSession(conn),
        name=f"mailbot-{ceiling}",
        role="agent",
        user_prefix="acme:",
        actor="t",
        trust_ceiling=ceiling,
    )
    return {"Authorization": f"Bearer {made.key}"}


def trusts(conn):
    return sorted(
        conn.execute(
            "SELECT m.status, p.trust FROM memories m JOIN provenance p ON p.memory_id = m.id"
        ).fetchall()
    )


def said(text):
    return [{"id": "m1", "role": "user", "content": text}]


def test_a_capped_key_cant_store_the_users_own_words(client, conn, llm):  # noqa: F811
    llm.queue(
        Extraction(
            facts=[
                ExtractedFact(text="User lives in Pune.", confidence=0.9, source_message_id="m1")
            ]
        ),
        NEW,
    )

    sent = client.post(
        "/memories/add",
        json={"user_id": "acme:asha", "messages": said("I live in Pune.")},
        headers=capped_key(conn, "external"),
    )

    assert sent.status_code == 200, sent.text
    assert trusts(conn) == [("unconfirmed", "external")]  # held, not "the user said"


def test_a_capped_key_cant_import_the_users_own_words(client, conn, llm):  # noqa: F811
    llm.queue(
        Extraction(
            facts=[
                ExtractedFact(
                    text="User lives in Goa.", confidence=0.9, source_message_id="gmail:thread-1#m1"
                )
            ]
        ),
        NEW,
    )

    sent = client.post(
        "/imports",
        json={
            "user_id": "acme:asha",
            "source_id": "gmail:thread-1",
            "kind": "email",
            "version": "1",
            "messages": said("I live in Goa."),
        },
        headers=capped_key(conn, "agent"),
    )

    assert sent.status_code == 200, sent.text
    assert trusts(conn) == [("active", "agent")]


def test_without_a_ceiling_the_callers_word_is_taken(client, conn, llm):  # noqa: F811
    llm.queue(
        Extraction(
            facts=[
                ExtractedFact(text="User lives in Pune.", confidence=0.9, source_message_id="m1")
            ]
        ),
        NEW,
    )
    headers = bearer(conn, "bot", prefix="acme:")

    client.post(
        "/memories/add", json={"user_id": "acme:asha", "messages": said("Pune.")}, headers=headers
    )

    assert trusts(conn) == [("active", "user")]


def test_the_ceiling_is_kept_with_the_key(conn):
    session = PostgresSession(conn)
    made = create_key(
        session, name="k", role="agent", user_prefix="acme:", actor="t", trust_ceiling="agent"
    )

    principal = authenticate(session, made.key)
    assert principal is not None and principal.trust_ceiling == "agent"
    with pytest.raises(ValueError):
        create_key(
            session,
            name="k2",
            role="agent",
            user_prefix="acme:",
            actor="t",
            trust_ceiling="derived",
        )  # type: ignore[arg-type]


@pytest.mark.parametrize("message_id", ["m1\nERROR forged line", "m1\r", "m\x1b[31m", ""])
def test_a_message_id_cant_carry_control_characters(client, conn, message_id):  # noqa: F811
    sent = client.post(
        "/memories/add",
        json={
            "user_id": "acme:asha",
            "messages": [{"id": message_id, "role": "user", "content": "hi"}],
        },
        headers=bearer(conn, "ops"),
    )

    assert sent.status_code == 422


AADHAAR = "23456789012" + verhoeff_check_digit("23456789012")


@pytest.mark.parametrize(
    "text",
    [
        "card 4111.1111.1111.1111",
        "card 4111/1111/1111/1111",
        "card 4111_1111_1111_1111",
        "card ４１１１１１１１１１１１１１１１",  # noqa: RUF001  (fullwidth, on purpose)
        f"aadhaar {AADHAAR[:4]}.{AADHAAR[4:8]}.{AADHAAR[8:]}",
        f"aadhaar {AADHAAR[:4]}/{AADHAAR[4:8]}/{AADHAAR[8:]}",
    ],
)
def test_numbers_typed_with_other_separators_are_cut_out(text):
    screened = screen_text(text, SensitiveDataPolicy())

    assert sum(screened.removed.values()) == 1, screened.text


@pytest.mark.parametrize(
    "text",
    [
        "version 1.2.3.4.5.6.7.8.9.10.11.12.13",
        "on 2023.05.08 at 10.30",
        "ip 192.168.100.200",
        "invoice 4111111111111112",  # fails Luhn
        "order 7111.1111.1111.1111",  # no card network starts with 7
    ],
)
def test_lookalikes_are_left_alone(text):
    assert screen_text(text, SensitiveDataPolicy()).text == text
